"""DeepSeek 网页搜索与抓取补充层测试。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from xhs_insight.config import WebSupplementConfig
from xhs_insight.enrichment.cache import WebSupplementCacheRepo
from xhs_insight.enrichment.client import DeepSeekWebClient
from xhs_insight.enrichment.filters import (
    extract_cny_prices,
    filter_web_results,
    infer_platform_from_url,
)
from xhs_insight.enrichment.handlers import HANDLERS, handle_monitoring, handle_pain_point
from xhs_insight.enrichment.models import (
    WebApiError,
    WebFetchResult,
    WebSearchQuery,
    WebSearchResult,
)
from xhs_insight.enrichment.service import WebSupplementSession
from xhs_insight.models import TemplateItem, TemplateResult, TemplateSection
from xhs_insight.pipeline import report as report_module
from xhs_insight.resilience.clock import SystemClock
from xhs_insight.storage.sqlite import Database


def _body(request: httpx.Request) -> dict:
    return json.loads(request.content.decode("utf-8"))


# ---------------------------------------------------------------------------
# Config defaults confirmed by product
# ---------------------------------------------------------------------------


def test_web_supplement_confirmed_defaults() -> None:
    config = WebSupplementConfig()
    assert config.enabled is False
    assert config.max_queries_per_task == 20
    assert config.daily_budget_cny == 50.0
    assert config.authoritative_authority == 3
    assert config.template_config("recommendation").enabled is True
    assert config.template_config("monitoring").cache_ttl_s == 10800


# ---------------------------------------------------------------------------
# Client contract
# ---------------------------------------------------------------------------


def test_client_search_and_fetch_contract() -> None:
    seen: list[tuple[str, dict, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = _body(request)
        seen.append((request.url.path, payload, request.headers.get("authorization", "")))
        if request.url.path.endswith("/tools/search"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "香奈儿五号香水价格",
                            "url": "https://example.com/perfume",
                            "snippet": "香奈儿五号香水参考价 1099 元",
                            "summary": "香奈儿五号香水经典花香调，参考价 1099 元。",
                            "content": "",
                            "site_name": "Example",
                            "date": "2026-11-20T00:00:00+00:00",
                            "authority": 3,
                            "rerank_score": 2.2,
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"title": "页面标题", "content": "# 正文\n价格 999 元"})

    async def run() -> None:
        client = DeepSeekWebClient(
            api_key="test-key",
            base_url="https://api.deepseek.com",
            transport=httpx.MockTransport(handler),
        )
        try:
            results = await client.search(
                "香奈儿五号香水 价格", count=5, need_content=False, ori_question="送女生香水"
            )
            assert len(results) == 1
            assert results[0].authority == 3
            assert results[0].rerank_score == pytest.approx(2.2)
            page = await client.fetch("https://example.com/perfume")
            assert page.title == "页面标题"
            assert "999" in page.content
        finally:
            await client.aclose()

    asyncio.run(run())
    search_path, search_payload, auth = seen[0]
    assert search_path == "/v1/tools/search"
    assert search_payload["query"] == "香奈儿五号香水 价格"
    assert search_payload["count"] == 5
    assert search_payload["need_content"] is False
    assert search_payload["ori_question"] == "送女生香水"
    assert auth == "Bearer test-key"
    assert seen[1][0] == "/v1/tools/fetch"
    assert seen[1][1] == {"url": "https://example.com/perfume"}


def test_client_retries_rate_limit_but_not_billing_error() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"message": "slow down"}})
        return httpx.Response(200, json={"results": []})

    async def no_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async def run_retry() -> None:
        client = DeepSeekWebClient(
            api_key="test-key",
            retry_max=2,
            transport=httpx.MockTransport(handler),
            sleep=no_sleep,
            jitter=lambda: 0.0,
        )
        try:
            results = await client.search("测试")
            assert results == []
        finally:
            await client.aclose()

    asyncio.run(run_retry())
    assert len(calls) == 2
    assert sleeps == [0.6]

    billing_calls: list[int] = []

    def billing_handler(request: httpx.Request) -> httpx.Response:
        billing_calls.append(1)
        return httpx.Response(402, json={"error": {"message": "余额不足"}})

    async def run_billing() -> None:
        client = DeepSeekWebClient(
            api_key="test-key",
            retry_max=2,
            transport=httpx.MockTransport(billing_handler),
            sleep=no_sleep,
        )
        try:
            with pytest.raises(WebApiError) as exc_info:
                await client.search("测试")
            assert exc_info.value.code == "billing_insufficient"
            assert exc_info.value.status_code == 402
            with pytest.raises(WebApiError) as fetch_exc:
                await client.fetch("ftp://example.com/x")
            assert fetch_exc.value.code == "invalid_request"
        finally:
            await client.aclose()

    asyncio.run(run_billing())
    assert len(billing_calls) == 1


# ---------------------------------------------------------------------------
# Filters / helpers
# ---------------------------------------------------------------------------


def test_filters_drop_low_quality_ads_and_duplicate_domains() -> None:
    results = [
        WebSearchResult(
            title="香奈儿五号香水 价格",
            url="https://example.com/1",
            summary="香奈儿五号香水 1099 元",
            authority=3,
            rerank_score=2.2,
            date="2026-12-01T00:00:00+00:00",
        ),
        WebSearchResult(
            title="香奈儿五号香水 优惠券",
            url="https://ads.example.com/2",
            summary="领券低价直达",
            authority=3,
            rerank_score=2.0,
        ),
        WebSearchResult(
            title="香奈儿五号香水 另一页",
            url="https://example.com/2",
            summary="香奈儿五号香水介绍",
            authority=3,
            rerank_score=1.9,
        ),
        WebSearchResult(
            title="完全无关内容",
            url="https://other.com/3",
            summary="音乐视频",
            authority=3,
            rerank_score=2.0,
        ),
        WebSearchResult(
            title="低权威结果",
            url="https://low.com/4",
            summary="香奈儿五号香水",
            authority=1,
            rerank_score=2.0,
        ),
    ]
    filtered = filter_web_results(
        results,
        entity="香奈儿五号香水",
        min_rerank_score=1.5,
        min_authority=2,
        max_per_domain=1,
        now=datetime(2026, 12, 24, tzinfo=timezone.utc),
    )
    assert [item.url for item in filtered] == ["https://example.com/1"]
    assert extract_cny_prices("参考价 329 元，套装 ¥420，50ml") == [329.0, 420.0]
    assert infer_platform_from_url("https://www.xiaohongshu.com/explore/1") == "xiaohongshu"


# ---------------------------------------------------------------------------
# Session budget / cache
# ---------------------------------------------------------------------------


class StubClient:
    def __init__(self) -> None:
        self.search_calls = 0
        self.fetch_calls = 0

    async def search(self, query: str, **kwargs):
        self.search_calls += 1
        return [
            WebSearchResult(
                title=f"{query} 结果",
                url=f"https://example.com/{self.search_calls}",
                summary=f"{query} 参考价 199 元，评价不错",
                authority=3,
                rerank_score=2.0,
                date="2026-12-01T00:00:00+00:00",
                site_name="Example",
            )
        ]

    async def fetch(self, url: str) -> WebFetchResult:
        self.fetch_calls += 1
        return WebFetchResult(url=url, title="详情", content="详情正文 199 元")


def test_session_enforces_budget_cache_and_traces(tmp_path) -> None:
    db = Database(tmp_path / "test.db")
    db.migrate()
    clock = SystemClock()
    cache = WebSupplementCacheRepo(db, clock)
    config = WebSupplementConfig(
        enabled=True,
        max_queries_per_task=2,
        max_fetch_per_task=1,
        daily_budget_cny=50,
    )
    template_cfg = config.template_config("recommendation")

    async def run() -> None:
        client = StubClient()
        session = WebSupplementSession(
            task_id="task-1",
            template_id="recommendation",
            ori_question="送女生香水",
            config=config,
            template_cfg=template_cfg,
            cache=cache,
            client=client,
            clock=clock,
        )
        query = WebSearchQuery(kind="price", query="香奈儿五号香水 价格", require_entity="香奈儿五号香水")
        first = await session.search(query)
        second = await session.search(query)  # 命中缓存，不增加外部调用
        third = await session.search(
            WebSearchQuery(kind="review", query="香奈儿五号香水 评价")
        )  # 预算内第二次外部调用
        fourth = await session.search(
            WebSearchQuery(kind="review", query="香奈儿五号香水 测评")
        )  # 超过单任务上限被跳过
        assert len(first) == 1
        assert len(second) == 1
        assert len(third) == 1
        assert fourth == []
        assert client.search_calls == 2
        assert session.query_count == 2
        assert session.cache_hit_count == 1
        assert session.budget_exhausted is True

        page = await session.fetch(
            entity_key="香奈儿五号香水", kind="price", url="https://example.com/p"
        )
        assert page is not None and "199" in page.content
        second_page = await session.fetch(
            entity_key="香奈儿五号香水", kind="price", url="https://example.com/p"
        )
        assert second_page is not None
        assert client.fetch_calls == 1
        assert session.fetch_cache_hit_count == 1

        # 新会话验证搜索缓存跨会话复用
        client2 = StubClient()
        session2 = WebSupplementSession(
            task_id="task-2",
            template_id="recommendation",
            ori_question="送女生香水",
            config=config,
            template_cfg=template_cfg,
            cache=cache,
            client=client2,
            clock=clock,
        )
        cached = await session2.search(query)
        assert len(cached) == 1
        assert client2.search_calls == 0
        assert session2.cache_hit_count == 1
        assert cache.daily_spend_cny() > 0
        traces = cache.list_task_traces("task-1")
        assert any(row["status"] == "cached" for row in traces)
        assert any(row["error_code"] == "query_budget_exhausted" for row in traces)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Template handlers smoke + per-template rules
# ---------------------------------------------------------------------------


def _fake_results(query: WebSearchQuery) -> list[WebSearchResult]:
    entity = query.require_entity or ""
    title_base = f"{entity or query.query[:20]} 官方 测评"
    if query.kind in ("price", "price_spec", "official_price"):
        summary = f"{entity or '商品'} 参考价 ¥199 元，规格 50ml"
    elif query.kind == "industry_report":
        summary = "2026 行业报告 样本 1200 份 调研显示市场增长，品牌排名前列"
    elif query.kind == "news":
        summary = "官方通报 召回 风险 投诉"
    elif query.kind == "review":
        summary = f"{entity or '产品'} 很好用，值得推荐，留香持久"
    else:
        summary = f"{entity or ''} 官方 说明 支持 功能 用户调研 报告，样本 500 份"
    return [
        WebSearchResult(
            title=title_base,
            url="https://example.com/a",
            snippet=summary[:100],
            summary=summary,
            authority=3,
            rerank_score=2.1,
            date="2026-12-01T00:00:00+00:00",
            site_name="Example",
        ),
        WebSearchResult(
            title=f"{title_base} 二",
            url="https://example.org/b",
            snippet=summary[:100],
            summary=summary,
            authority=3,
            rerank_score=1.9,
            date="2026-12-02T00:00:00+00:00",
            site_name="Official",
        ),
    ]


class StubSession:
    def __init__(self) -> None:
        self.calls: list[WebSearchQuery] = []
        self.fetches: list[dict] = []
        self.config = SimpleNamespace(min_authority=2, authoritative_authority=3)
        self.clock = SimpleNamespace(now=lambda: datetime(2026, 12, 24, tzinfo=timezone.utc))

    async def search(self, query: WebSearchQuery) -> list[WebSearchResult]:
        self.calls.append(query)
        return _fake_results(query)

    async def fetch(self, **kwargs):
        self.fetches.append(kwargs)
        return None


def _item(title: str, payload: dict | None = None) -> TemplateItem:
    return TemplateItem(title=title, payload=payload or {})


def _result(*sections: tuple[str, list[TemplateItem]]) -> TemplateResult:
    return TemplateResult(
        template_id="test",
        sections=[
            TemplateSection(key=key, title=key, items=items) for key, items in sections
        ],
        metrics={},
    )


@pytest.mark.parametrize(
    "template_id,ctx,result",
    [
        (
            "pitfall",
            SimpleNamespace(request=SimpleNamespace(keyword="香水"), params={"brands": ["香奈儿"]}),
            _result(
                ("pitfalls", [_item("假货风险", {"pitfall": "假货风险"})]),
                ("checks", [_item("确认正品渠道", {"question": "确认正品渠道"})]),
            ),
        ),
        (
            "buying_compare",
            SimpleNamespace(request=SimpleNamespace(keyword="香水"), params={"targets": ["香水A"]}),
            _result(("overview", [_item("香水A", {"target": "香水A"})])),
        ),
        (
            "reputation",
            SimpleNamespace(request=SimpleNamespace(keyword="香奈儿"), params={"brands": ["香奈儿"]}),
            _result(),
        ),
        (
            "faq",
            SimpleNamespace(request=SimpleNamespace(keyword="香水"), params={"product": "香奈儿五号香水"}),
            _result(("pre_purchase", [_item("适合敏感肌吗", {"question": "适合敏感肌吗"})])),
        ),
        (
            "persona_journey",
            SimpleNamespace(request=SimpleNamespace(keyword="香水"), params={"category": "香水"}),
            _result(("personas", [_item("学生党", {"label": "学生党"})])),
        ),
        (
            "content_insight",
            SimpleNamespace(request=SimpleNamespace(keyword="香水"), params={}),
            _result(("angles", [_item("避坑指南", {"angle": "避坑指南"})])),
        ),
        (
            "recommendation",
            SimpleNamespace(
                request=SimpleNamespace(keyword="送女生香水品牌"),
                params={"recipients": ["送女生"], "budget_min": 100, "budget_max": 300},
            ),
            _result(
                (
                    "top_picks",
                    [
                        _item(
                            "香奈儿五号香水",
                            {
                                "item_name": "香奈儿五号香水",
                                "budget_match": "unknown",
                                "price_source": "original_text_only",
                            },
                        )
                    ],
                )
            ),
        ),
        (
            "voc",
            SimpleNamespace(request=SimpleNamespace(keyword="香水"), params={"product": "香奈儿五号香水"}),
            _result(("must_have", [_item("留香持久", {"need": "留香持久"})])),
        ),
        (
            "category_landscape",
            SimpleNamespace(request=SimpleNamespace(keyword="香水"), params={"category": "香水"}),
            _result(("brands", [_item("香奈儿", {"brand": "香奈儿"})])),
        ),
        (
            "monitoring",
            SimpleNamespace(
                request=SimpleNamespace(keyword="香奈儿"),
                params={"compare_window": 7},
            ),
            _result(("new_topics", [_item("过敏争议", {"topic": "过敏争议"})])),
        ),
    ],
)
def test_all_template_handlers_produce_supplement(template_id, ctx, result) -> None:
    session = StubSession()
    cfg = WebSupplementConfig().template_config(template_id)
    outcome = asyncio.run(HANDLERS[template_id](ctx, result, session, cfg))
    assert outcome.entries, f"{template_id} should produce supplement entries"
    assert any(query.query for query in session.calls)
    if template_id == "recommendation":
        assert session.calls[0].kind == "price"
        item = result.sections[0].items[0]
        assert item.payload["budget_match"] == "within_budget"
        assert item.payload["budget_match_source"] == "third_party_reference"
        assert result.metrics["budget_matched_count"] == 1
        assert outcome.entries[0].third_party["price"]["min"] == 199.0


def test_pain_point_handler_produces_entries() -> None:
    session = StubSession()
    ctx = SimpleNamespace(request=SimpleNamespace(keyword="香水"), params={})
    points = [SimpleNamespace(title="香味不持久", rank=1)]
    opportunities = [{"title": "留香测评内容方向"}]
    cfg = WebSupplementConfig().template_config("pain_point")
    outcome = asyncio.run(handle_pain_point(ctx, None, points, opportunities, session, cfg))
    assert len(outcome.entries) >= 1
    assert outcome.entries[0].entity_type == "pain_point"
    assert outcome.entries[0].target_rank == 1


def test_monitoring_no_change_skips_external_search() -> None:
    session = StubSession()
    ctx = SimpleNamespace(request=SimpleNamespace(keyword="香水"), params={"compare_window": 7})
    result = _result()  # 没有任何新增主题或负面上升主题
    cfg = WebSupplementConfig().template_config("monitoring")
    outcome = asyncio.run(handle_monitoring(ctx, result, session, cfg))
    assert outcome.entries == []
    assert session.calls == []


# ---------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------


def test_third_party_report_rendering_escapes_and_shows_sources() -> None:
    data = {
        "template_id": "recommendation",
        "template_payload": {"sections": [], "metrics": {}, "limitations": []},
        "limitations": [],
        "web_supplement": {
            "provider": "deepseek_search",
            "enabled": True,
            "status": "ok",
            "entities": [
                {
                    "entity_key": "香奈儿五号香水",
                    "entity_label": "香奈儿五号香水",
                    "entity_type": "item",
                    "target_rank": 1,
                    "third_party": {
                        "price": {
                            "text": "¥199",
                            "site_name": "Example",
                            "published_at": "2026-12-01T00:00:00+00:00",
                            "quote": "参考价 199 元",
                            "url": "https://example.com/a",
                        },
                        "reviews": [
                            {
                                "label": "positive",
                                "summary": "很好用 <script>alert(1)</script>",
                                "url": "javascript:alert(1)",
                                "site_name": "Example",
                            }
                        ],
                        "warnings": ["第三方信息仅供参考"],
                    },
                }
            ],
            "warnings": [],
        },
    }
    lines: list[str] = []
    report_module._append_third_party_markdown(data, lines)
    text = "\n".join(lines)
    assert "第三方网页补充（外部参考）" in text
    assert "¥199" in text
    assert "https://example.com/a" in text
    assert "javascript:" not in text

    html = report_module._third_party_html_section(data)
    assert "第三方参考价" in html
    assert "¥199" in html
    assert "&lt;script&gt;" in html
    assert "javascript:" not in html
    assert 'rel="noopener noreferrer"' in html
    view = report_module.template_report_view(data)
    assert view["web_supplement"]["entities"][0]["entity_label"] == "香奈儿五号香水"


def test_service_enrich_outcome_updates_findings_and_remembered_state(tmp_path) -> None:
    from xhs_insight.config import Settings
    from xhs_insight.orchestrator import Orchestrator
    from xhs_insight.pipeline.analyze import AnalysisOutcome
    from xhs_insight.storage.repository import Repository

    settings = Settings.model_validate(
        {
            "app": {
                "data_dir": str(tmp_path / "data"),
                "reports_dir": str(tmp_path / "reports"),
            },
            "storage": {"sqlite_path": str(tmp_path / "data" / "xhs_insight.db")},
            "web_supplement": {
                "enabled": True,
                "templates": {"recommendation": {"enabled": True}},
            },
        }
    )
    settings.base_dir = tmp_path
    settings.ensure_dirs()
    db = Database(settings.sqlite_path)
    db.migrate()
    repo = Repository(db)
    orchestrator = Orchestrator(settings, db, repo, SystemClock())
    orchestrator.web_supplement.client_factory = lambda _cfg: StubClient()
    ctx = SimpleNamespace(
        orchestrator=orchestrator,
        definition=SimpleNamespace(template_id="recommendation"),
        request=SimpleNamespace(keyword="送女生香水品牌"),
        params={"budget_min": 100, "budget_max": 300},
        task_id="task-web-service",
    )
    result = TemplateResult(
        template_id="recommendation",
        sections=[
            TemplateSection(
                key="top_picks",
                title="推荐清单",
                items=[
                    TemplateItem(
                        item_key="item-1",
                        title="香奈儿五号香水",
                        payload={
                            "item_name": "香奈儿五号香水",
                            "budget_match": "unknown",
                            "price_source": "original_text_only",
                        },
                    )
                ],
            )
        ],
        metrics={"threshold_met": True},
    )
    from xhs_insight.pipeline.templates.common import findings_from_template_result

    findings = findings_from_template_result(result)
    outcome = AnalysisOutcome(findings=findings, tags=[], template_result=result)
    asyncio.run(orchestrator.web_supplement.enrich_outcome(ctx, outcome))

    summary = result.metrics["web_supplement"]
    assert summary["status"] == "ok"
    assert summary["query_count"] == 2
    assert len(summary["entities"]) == 1
    entry = summary["entities"][0]
    assert entry["entity_key"] == "香奈儿五号香水"
    assert entry["third_party"]["price"]["min"] == 199.0
    item_payload = result.sections[0].items[0].payload
    assert item_payload["budget_match"] == "within_budget"
    assert item_payload["budget_match_source"] == "third_party_reference"
    assert "third_party" in item_payload
    assert any("第三方网页信息" in item for item in result.limitations)
    assert any(
        finding["payload"].get("third_party")
        for finding in outcome.findings
        if finding["item_key"] == "item-1"
    )
    state = orchestrator._template_results["task-web-service"]
    assert state["findings"][0]["payload"]["third_party"]["price"]["min"] == 199.0


def test_service_disabled_by_default_leaves_outcome_untouched(tmp_path) -> None:
    from xhs_insight.config import Settings
    from xhs_insight.orchestrator import Orchestrator
    from xhs_insight.pipeline.analyze import AnalysisOutcome
    from xhs_insight.storage.repository import Repository

    settings = Settings.model_validate(
        {
            "app": {
                "data_dir": str(tmp_path / "data"),
                "reports_dir": str(tmp_path / "reports"),
            },
            "storage": {"sqlite_path": str(tmp_path / "data" / "xhs_insight.db")},
        }
    )
    settings.base_dir = tmp_path
    settings.ensure_dirs()
    db = Database(settings.sqlite_path)
    db.migrate()
    orchestrator = Orchestrator(settings, db, Repository(db), SystemClock())
    ctx = SimpleNamespace(
        orchestrator=orchestrator,
        definition=SimpleNamespace(template_id="recommendation"),
        request=SimpleNamespace(keyword="香水"),
        params={},
        task_id="task-web-off",
    )
    result = TemplateResult(template_id="recommendation", sections=[], metrics={})
    outcome = AnalysisOutcome(findings=[], tags=[], template_result=result)
    asyncio.run(orchestrator.web_supplement.enrich_outcome(ctx, outcome))
    assert "web_supplement" not in result.metrics


def test_report_page_renders_third_party_section(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from tests.conftest import make_settings
    from xhs_insight.web.app import create_app

    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    task_id = "task-third-party-page"
    repo.create_task(
        task_id=task_id,
        keyword="送女生香水品牌",
        mode="run",
        status="report_ready",
        params_json="{}",
        template_id="recommendation",
        template_version="1.0",
        template_params_json="{}",
    )
    doc = {
        "report_id": "report-tp-1",
        "task_id": task_id,
        "template_id": "recommendation",
        "template_name": "好物与礼物推荐",
        "template_version": "1.0",
        "template_params": {},
        "keyword": "送女生香水品牌",
        "generated_at": "2026-12-24T00:00:00+00:00",
        "status": "complete",
        "summary": "测试摘要",
        "stats": {
            "notes": 10,
            "comments": 20,
            "effective_comments": 20,
            "quality_score": 80,
        },
        "template_payload": {
            "sections": [
                {
                    "key": "top_picks",
                    "title": "推荐清单",
                    "items": [
                        {
                            "item_key": "item-1",
                            "item_type": "recommendation",
                            "title": "香奈儿五号香水",
                            "summary": "平台样本摘要",
                            "payload": {
                                "is_recommendation": True,
                                "item_name": "香奈儿五号香水",
                                "budget_match": "within_budget",
                                "budget_match_label": "参考价：在预算内",
                            },
                            "evidence": [],
                        }
                    ],
                }
            ],
            "metrics": {},
            "limitations": [],
        },
        "web_supplement": {
            "provider": "deepseek_search",
            "enabled": True,
            "status": "ok",
            "entities": [
                {
                    "entity_key": "香奈儿五号香水",
                    "entity_label": "香奈儿五号香水",
                    "entity_type": "item",
                    "target_rank": 1,
                    "third_party": {
                        "price": {
                            "text": "¥1099",
                            "site_name": "Example",
                            "url": "https://example.com/a",
                            "quote": "参考价 1099 元",
                        },
                        "reviews": [
                            {
                                "label": "positive",
                                "summary": "留香持久 <script>alert(1)</script>",
                                "site_name": "Example",
                                "url": "https://example.com/b",
                            }
                        ],
                        "warnings": ["第三方信息仅供参考"],
                    },
                }
            ],
            "warnings": [],
        },
        "limitations": ["第三方网页信息来自公开网页检索，仅供补充参考。"],
        "disclaimer": "本报告由 AI 辅助分析。",
    }
    repo.upsert_report(
        report_id="report-tp-1",
        task_id=task_id,
        status="complete",
        markdown="# 报告",
        json_text=json.dumps(doc, ensure_ascii=False),
        file_path_md=str(tmp_path / "r.md"),
        file_path_json=str(tmp_path / "r.json"),
        created_at="2026-12-24T00:00:00+00:00",
        template_id="recommendation",
    )
    with TestClient(app) as client:
        response = client.get(f"/reports/{task_id}")
    assert response.status_code == 200
    html = response.text
    assert "第三方网页补充（外部参考）" in html
    assert "第三方参考价" in html
    assert "¥1099" in html
    assert "查看来源" in html
    assert "&lt;script&gt;" in html
    assert "<script>alert(1)</script>" not in html


def test_web_supplement_settings_page_and_api_persistence(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from tests.conftest import make_settings
    from xhs_insight.web.app import create_app

    settings = make_settings(tmp_path)
    app = create_app(settings)
    payload = {
        "enabled": True,
        "max_queries_per_task": 12,
        "max_fetch_per_task": 3,
        "daily_budget_cny": 25,
        "task_budget_s": 30,
        "default_count": 4,
        "min_rerank_score": 1.2,
        "min_authority": 2,
        "authoritative_authority": 3,
        "templates": {
            "recommendation": True,
            "monitoring": False,
            "pitfall": True,
            "buying_compare": True,
            "reputation": True,
            "faq": True,
            "persona_journey": True,
            "content_insight": True,
            "voc": True,
            "category_landscape": True,
            "pain_point": True,
        },
    }
    with TestClient(app) as client:
        page = client.get("/data")
        assert page.status_code == 200
        html = page.text
        assert "网页搜索与抓取补充配置" in html
        assert 'id="webEnabled"' in html
        assert 'id="webMaxQueries"' in html
        assert 'id="webDailyBudget"' in html
        assert 'id="webSupplementForm"' in html
        assert 'data-web-template="recommendation"' in html
        assert "单任务查询上限" in html

        saved = client.post("/api/settings/web-supplement", json=payload)
        assert saved.status_code == 200
        body = saved.json()
        assert body["settings"]["enabled"] is True
        assert body["settings"]["max_queries_per_task"] == 12

        current = client.get("/api/settings/web-supplement").json()
        assert current["settings"]["daily_budget_cny"] == 25.0
        assert current["settings"]["templates"]["monitoring"] is False
        assert current["status"]["api_key_configured"] in (True, False)

        refreshed = client.get("/data")
        assert "已开启" in refreshed.text
        assert "单任务查询上限 12 次" in refreshed.text

        invalid = client.post(
            "/api/settings/web-supplement",
            json={**payload, "min_authority": 4, "authoritative_authority": 2},
        )
        assert invalid.status_code == 400
        assert "权威来源门槛" in invalid.text or "权威来源门槛" in invalid.json().get("detail", "")

    # 重启/新建设置对象后从数据库覆盖恢复
    settings2 = make_settings(tmp_path)
    app2 = create_app(settings2)
    assert settings2.web_supplement.enabled is True
    assert settings2.web_supplement.max_queries_per_task == 12
    assert settings2.web_supplement.daily_budget_cny == 25.0
    assert settings2.web_supplement.template_config("monitoring").enabled is False
    with TestClient(app2) as client:
        current = client.get("/api/settings/web-supplement").json()
        assert current["settings"]["max_queries_per_task"] == 12
        assert current["settings"]["templates"]["monitoring"] is False
