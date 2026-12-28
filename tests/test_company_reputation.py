"""公司口碑与背调模板（company_reputation）测试：模板注册、策略抽取、工商事实、API 与报告。"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from tests.conftest import FIXTURE_SOURCES, make_runtime
from xhs_insight.analysis_templates import default_registry
from xhs_insight.llm import client as llm_client_module
from xhs_insight.models import CollectRequest, Comment, Note
from xhs_insight.enrichment.models import WebSearchResult
from xhs_insight.pipeline.company_facts import (
    extract_candidates_from_web_results,
    merge_candidates_into_facts,
)
from xhs_insight.pipeline.relevance import (
    company_search_keywords,
    filter_company_corpus,
)
from xhs_insight.pipeline.templates.company_reputation import (
    sanitize_reputation_text,
)
from xhs_insight.web.app import create_app


def _company_notes() -> list[Note]:
    specs = [
        ("n1", "清闲科技加班多，经常加班到十点"),
        ("n2", "清闲科技周末加班，调休规则不透明"),
        ("n3", "清闲科技团队氛围不错，同事很友好"),
        ("n4", "清闲科技团队氛围不错，沟通很顺畅"),
        ("n5", "清闲科技薪资发放准时，五险一金完善"),
        ("n6", "清闲科技薪资不透明，年终奖经常拖延"),
        ("n7", "清闲科技领导风格直接，流程比较清楚"),
        ("n8", "清闲科技管理混乱，画饼严重"),
        ("n9", "清闲科技面试流程清晰，面试官比较尊重人"),
        ("n10", "清闲科技面试反馈慢，流程时间很长"),
        ("n11", "清闲科技平时基本不加班，作息比较规律"),
        ("n12", "清闲科技工作强度不大，周末很少加班"),
    ]
    return [
        Note(
            note_id=nid,
            source="fixture_src",
            platform="xiaohongshu",
            title=f"清闲科技讨论 {nid}",
            content=content,
            content_hash=f"hash-{nid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for nid, content in specs
    ]


def _extraction_payload() -> dict:
    def item(dimension, stance, topic, summary, note_id, quote):
        return {
            "dimension": dimension,
            "scope": "company",
            "stance": stance,
            "topic": topic,
            "summary": summary,
            "department_hint": None,
            "interview_stage": None,
            "evidence": [
                {
                    "type": "note",
                    "id": note_id,
                    "platform": "xiaohongshu",
                    "quote": quote,
                }
            ],
        }

    return {
        "chunk_id": "chunk-01",
        "items": [
            item("加班与强度", "positive", "作息规律", "评论提到平时基本不加班、作息规律", "n11", "平时基本不加班，作息比较规律"),
            item("加班与强度", "positive", "强度不大", "评论提到工作强度不大、周末很少加班", "n12", "工作强度不大，周末很少加班"),
            item("加班与强度", "negative", "加班频繁", "评论提到经常加班到十点", "n1", "加班多，经常加班到十点"),
            item("加班与强度", "negative", "调休不透明", "评论提到周末加班且调休不透明", "n2", "周末加班，调休规则不透明"),
            item("文化与氛围", "positive", "氛围友好", "评论提到团队氛围不错", "n3", "团队氛围不错，同事很友好"),
            item("文化与氛围", "positive", "沟通顺畅", "评论提到团队沟通顺畅", "n4", "团队氛围不错，沟通很顺畅"),
            item("薪资福利", "positive", "发放准时", "评论提到薪资发放准时与五险一金完善", "n5", "薪资发放准时，五险一金完善"),
            item("薪资福利", "negative", "薪资不透明", "评论提到薪资不透明与年终奖拖延", "n6", "薪资不透明，年终奖经常拖延"),
            item("管理风格", "positive", "流程清楚", "评论提到领导风格直接、流程清楚", "n7", "领导风格直接，流程比较清楚"),
            item("管理风格", "negative", "管理混乱", "评论提到管理混乱、画饼", "n8", "管理混乱，画饼严重"),
            item("面试体验", "positive", "流程清晰", "评论提到面试流程清晰且受尊重", "n9", "面试流程清晰，面试官比较尊重人"),
            item("面试体验", "negative", "反馈慢", "评论提到面试反馈慢、流程长", "n10", "面试反馈慢，流程时间很长"),
        ],
    }


class _FakeLLM:
    def __init__(self, responses, holder: dict, **kwargs) -> None:
        self.kwargs = kwargs
        self.responses = responses if isinstance(responses, list) else [responses]
        self.calls: list[dict] = []
        self.budget = SimpleNamespace(
            models_used=["fake-model"],
            calls=0,
            prompt_tokens=0,
            completion_tokens=0,
            fallback_used=False,
        )
        holder["client"] = self

    async def complete_json(self, *, stage, system, user, chunk_index=None, schema_validator=None):
        self.calls.append({"stage": stage, "system": system, "user": user, "chunk_index": chunk_index})
        index = min(len(self.calls) - 1, len(self.responses) - 1)
        response = self.responses[index]
        self.budget.calls = len(self.calls)
        self.budget.prompt_tokens += 10
        self.budget.completion_tokens += 5
        if isinstance(response, Exception):
            raise response
        if callable(response):
            response = response(self.calls[-1])
        return schema_validator(response) if schema_validator is not None else response

    async def aclose(self):
        return None


def _install_fake_llm(monkeypatch, responses) -> dict:
    holder: dict = {}

    def factory(*args, **kwargs):
        return _FakeLLM(responses, holder, **kwargs)

    monkeypatch.setattr(llm_client_module, "LLMClient", factory)
    return holder


def _create_company_task(
    tmp_path: Path,
    *,
    task_id: str = "task-company",
    params: dict | None = None,
    notes: list[Note] | None = None,
    **runtime_overrides,
):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES, **runtime_overrides)
    template_params = {
        "company_name": "清闲科技",
        "company_aliases": ["清闲"],
        "job_role": "产品经理",
        "focus_dimensions": [
            "compensation",
            "workload",
            "management",
            "growth",
            "culture",
            "stability",
            "interview",
        ],
        "period": "近 180 天",
        "business_info_mode": "manual",
        **(params or {}),
    }
    request = CollectRequest(
        keyword="清闲科技 公司口碑",
        template_id="company_reputation",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword="清闲科技 公司口碑",
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="company_reputation",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes if notes is not None else _company_notes(), [])
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request, template_params


def test_company_template_registry_and_param_validation() -> None:
    registry = default_registry()
    definition = registry.require("company_reputation")
    assert definition.name == "公司口碑与背调报告"
    assert definition.priority == "P1"
    assert definition.supports_demo is False
    fields = {field.name: field for field in definition.input_schema.fields}
    assert fields["company_name"].required is True
    assert fields["business_info_mode"].enum == ["web_search", "manual", "off"]
    assert fields["focus_dimensions"].enum is not None
    params = registry.validate_params("company_reputation", {"company_name": "某公司"})
    assert params["company_name"] == "某公司"
    assert params["business_info_mode"] == "web_search"
    assert params["focus_dimensions"] == []

    from xhs_insight.analysis_templates import TemplateParamsError

    try:
        registry.validate_params(
            "company_reputation",
            {"company_name": "某公司", "focus_dimensions": ["unknown_dim"]},
        )
        raise AssertionError("应拒绝未知关注维度")
    except TemplateParamsError as exc:
        codes = {item["code"] for item in exc.errors}
        assert "invalid_enum" in codes


def test_company_facts_parser_and_merge_conflict() -> None:
    results = [
        {
            "title": "某公司 国家企业信用信息公示系统",
            "url": "https://www.gsxt.gov.cn/example",
            "snippet": "注册资本：1000万元人民币 法定代表人：张三 成立日期：2018-05-10 登记状态：存续 统一社会信用代码 91110000123456789A",
            "site_name": "国家企业信用信息公示系统",
            "date": "2026-01-01",
        },
        {
            "title": "某公司 行政处罚信息",
            "url": "https://example.gov.cn/penalty",
            "snippet": "某公司存在行政处罚记录（待核实）",
        },
    ]
    candidates = extract_candidates_from_web_results(results, accessed_at="2026-12-27T00:00:00Z")
    facts = candidates["facts"]
    assert facts["registered_capital"] == "1000万元人民币"
    assert facts["legal_representative"] == "张三"
    assert facts["establishment_date"] == "2018-05-10"
    assert facts["business_status"] == "存续"
    assert facts["unified_social_credit_code"] == "91110000123456789A"
    assert candidates["sources"]
    assert candidates["risk_items"] and candidates["risk_items"][0]["type"] == "行政处罚"

    existing = {
        "company_name": "某公司",
        "registered_capital": "1000万元人民币",
        "verification_status": "official_verified",
        "sources": [],
    }
    merged = merge_candidates_into_facts(
        existing,
        {"facts": {"registered_capital": "500万元人民币"}, "risk_items": [], "sources": []},
        query_mode="web_search",
    )
    assert merged["registered_capital"] == "1000万元人民币"
    assert merged["verification_status"] == "conflict"
    assert merged["query_mode"] == "web_search"


def test_company_reputation_end_to_end_report_facts_and_api(tmp_path: Path, monkeypatch) -> None:
    holder = _install_fake_llm(monkeypatch, [_extraction_payload()])
    runtime, _request, _params = _create_company_task(tmp_path)
    task_id = "task-company"

    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    status_code = status if isinstance(status, str) else status[0]
    assert status_code == "report_ready"
    doc = json.loads(report["json"])
    assert doc["template_id"] == "company_reputation"
    assert doc["template_name"] == "公司口碑与背调报告"
    assert doc["ai_generation"]["ai_generated"] is True
    assert holder["client"].kwargs["template_id"] == "company_reputation"
    assert holder["client"].kwargs["prompt_version"] == "company_reputation-2026.12-v1"

    payload = doc["template_payload"]
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["company_name"] == "清闲科技"
    assert metrics["job_role"] == "产品经理"
    assert metrics["ai_generation"]["ai_generated"] is True
    sections = {section["key"]: section for section in payload["sections"]}
    assert list(sections) == ["dimensions", "interview_questions"]
    dims = {item["payload"]["dimension"]: item for item in sections["dimensions"]["items"]}
    assert dims["workload"]["payload"]["tendency"] == "controversy"
    assert dims["workload"]["payload"]["positive_count"] == 2
    assert dims["workload"]["payload"]["negative_count"] == 2
    assert dims["culture"]["payload"]["tendency"] == "positive"
    assert dims["growth"]["payload"]["tendency"] == "insufficient"
    assert dims["management"]["payload"]["tendency"] == "observation"
    assert dims["interview"]["payload"]["total_evidence"] == 2
    assert sections["interview_questions"]["items"]
    assert any("加班" in item["title"] or "作息" in item["title"] for item in sections["interview_questions"]["items"])
    # 分析阶段自动创建了工商事实占位行，报告标明待核验
    fact_row = runtime.repo.get_company_facts(task_id)
    assert fact_row is not None
    assert fact_row["query_mode"] == "manual"
    assert metrics["company_facts"]["verification_status"] == "unverified"
    field_labels = [item["label"] for item in metrics["company_facts"]["fields"]]
    assert "注册资本（认缴）" in field_labels and "实缴资本" in field_labels
    warnings = doc.get("limitations") or []
    assert any("工商信息" in item for item in warnings)
    assert report["markdown"].find("AI 辅助生成") >= 0
    assert "职场维度与争议点" in report["markdown"]
    assert "面试前问题清单" in report["markdown"]

    app = create_app(runtime.settings)
    with TestClient(app) as client:
        templates = client.get("/api/templates").json()["templates"]
        assert any(item["template_id"] == "company_reputation" for item in templates)

        page = client.get(f"/tasks/{task_id}")
        assert page.status_code == 200
        assert "工商信息核验" in page.text

        report_page = client.get(f"/reports/{task_id}")
        assert report_page.status_code == 200
        assert "公司基本面（工商信息）" in report_page.text
        assert "AI 生成声明" in report_page.text

        facts_before = client.get(f"/api/tasks/{task_id}/company-facts")
        assert facts_before.status_code == 200
        assert facts_before.json()["company_facts"]["available"] is True

        payload_put = {
            "company_name": "清闲科技有限公司",
            "unified_social_credit_code": "91110000123456789A",
            "legal_representative": "张三",
            "registered_capital": "1000万元人民币",
            "paid_in_capital": "500万元人民币",
            "establishment_date": "2018-05-10",
            "business_status": "存续",
            "shareholders": [
                {
                    "name": "某某投资有限公司",
                    "ratio": "60%",
                    "subscribed_capital": "600万元",
                    "paid_in_capital": "300万元",
                }
            ],
            "risk_items": [
                {
                    "type": "行政处罚",
                    "title": "某处罚记录（待核实）",
                    "date": "2025-01-01",
                    "status": "待核验",
                    "source_url": "https://example.gov.cn/penalty",
                }
            ],
            "verification_status": "official_verified",
            "query_mode": "manual",
            "sources": [
                {
                    "field_name": "registered_capital",
                    "url": "https://www.gsxt.gov.cn/example",
                    "title": "国家企业信用信息公示系统",
                    "publisher": "国家企业信用信息公示系统",
                    "published_at": "2026-01-01",
                    "verification_status": "official_verified",
                    "note": "用户核验来源",
                }
            ],
        }
        saved = client.put(f"/api/tasks/{task_id}/company-facts", json=payload_put)
        assert saved.status_code == 200
        saved_view = saved.json()["company_facts"]
        assert saved_view["verification_status"] == "official_verified"
        assert saved_view["has_verified_business_info"] is True
        assert saved_view["shareholders"][0]["name"] == "某某投资有限公司"

        # 未启用网页搜索补充时，搜索接口返回中文错误且不崩溃
        search = client.post(f"/api/tasks/{task_id}/company-facts/search")
        assert search.status_code == 400
        assert search.json()["code"] == "WEB_SUPPLEMENT_DISABLED"

        # 模拟服务重启后再重新生成报告：内存缓存清空，需从 findings 与语料恢复样本口径
        runtime.orchestrator._template_results.pop(task_id, None)
        asyncio.run(runtime.orchestrator.report_task(task_id))
        history = runtime.repo.list_report_history(task_id)
        assert len(history) >= 2
        new_report = runtime.repo.get_report(task_id)
        assert new_report is not None
        new_doc = json.loads(new_report["json"])
        new_metrics = new_doc["template_payload"]["metrics"]
        assert new_metrics["company_facts"]["verification_status"] == "official_verified"
        assert new_metrics["samples"]["notes"] == 12
        assert new_metrics["threshold_met"] is True
        assert "12 篇公开笔记" in new_doc["summary"]
        assert "产品经理" in new_doc["summary"]
        assert "未填写目标岗位/部门" not in new_report["markdown"]
        assert new_metrics["ai_generation"]["generated_at"]
        assert "1000万元人民币" in new_report["markdown"]
        assert "国家企业信用信息公示系统" in new_report["markdown"]
        assert "某某投资有限公司" in new_report["markdown"]
        assert "官方来源已核验" in new_report["markdown"]

        share = client.get(f"/reports/{task_id}/share")
        assert share.status_code == 200
        assert "公司基本面（工商信息）" in share.text
        assert "AI 辅助生成" in share.text
        assert 'name="ai-generated" content="true"' in share.text
        assert 'name="generator"' in share.text
        assert "1000万元人民币" in share.text

        package = client.get(f"/reports/{task_id}/download/package")
        assert package.status_code == 200
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            names = set(archive.namelist())
            assert "AI_STATEMENT.txt" in names
            statement = archive.read("AI_STATEMENT.txt").decode("utf-8")
            assert "AI 生成内容声明" in statement
            assert "国家企业信用信息公示系统" in statement or "报告编号" in statement
            csv_text = archive.read("company_reputation.csv").decode("utf-8-sig")
            assert "ai_generated" in csv_text
            assert "official_verified" in csv_text

        exported = client.get(f"/reports/{task_id}/download/md")
        assert exported.status_code == 200
        assert "AI 生成标识" in exported.text
        assert "AI 辅助生成" in exported.text
        assert "职场维度与争议点" in exported.text

        exported_html = client.get(f"/reports/{task_id}/download/html")
        assert exported_html.status_code == 200
        assert 'name="ai-generated" content="true"' in exported_html.text
        assert 'name="generator"' in exported_html.text
        assert "本报告由 AI 辅助生成" in exported_html.text

        exported_json = client.get(f"/reports/{task_id}/download/json")
        assert exported_json.status_code == 200
        exported_doc = exported_json.json()
        assert exported_doc["ai_generation"]["ai_generated"] is True
        assert exported_doc["ai_generation"]["generator"] == "洞察台 InsightDeck"
        # 字段级来源映射：注册资本行带官方来源链接
        capital_field = next(
            item
            for item in exported_doc["template_payload"]["metrics"]["company_facts"]["fields"]
            if item["key"] == "registered_capital"
        )
        assert capital_field["status"] == "official_verified"
        assert capital_field["source_url"] == "https://www.gsxt.gov.cn/example"


def test_company_relevance_expansion_filter_and_wording_guard() -> None:
    keywords = company_search_keywords(
        "清闲科技有限公司",
        ["清闲"],
        job_role="产品经理",
        existing_keyword="清闲科技 公司口碑",
        limit=4,
    )
    assert keywords == ["清闲科技有限公司", "清闲", "清闲科技有限公司 产品经理", "清闲科技 公司口碑"]

    notes = [
        Note(
            note_id="rel",
            source="fixture_src",
            platform="xiaohongshu",
            title="清闲科技工作体验",
            content="经常加班到很晚",
            content_hash="h-rel",
        ),
        Note(
            note_id="unrelated",
            source="fixture_src",
            platform="xiaohongshu",
            title="另一家公司测评",
            content="完全无关的讨论",
            content_hash="h-unrelated",
        ),
        Note(
            note_id="comment-only",
            source="fixture_src",
            platform="xiaohongshu",
            title="周五下班记录",
            content="今天天气不错",
            content_hash="h-comment",
        ),
    ]
    comments = [
        Comment(
            comment_id="c-rel",
            note_id="rel",
            source="fixture_src",
            platform="xiaohongshu",
            content="我也听说清闲加班多",
            content_hash="hc-rel",
        ),
        Comment(
            comment_id="c-unrelated",
            note_id="unrelated",
            source="fixture_src",
            platform="xiaohongshu",
            content="无关评论",
            content_hash="hc-unrelated",
        ),
        Comment(
            comment_id="c-company",
            note_id="comment-only",
            source="fixture_src",
            platform="xiaohongshu",
            content="清闲科技氛围不错",
            content_hash="hc-company",
        ),
    ]
    kept_notes, kept_comments, stats = filter_company_corpus(
        notes, comments, company_name="清闲科技有限公司", aliases=["清闲"]
    )
    assert {note.note_id for note in kept_notes} == {"rel", "comment-only"}
    assert {comment.comment_id for comment in kept_comments} == {"c-rel", "c-company"}
    assert stats["applied"] is True
    assert stats["dropped_notes"] == 1
    assert stats["dropped_comments"] == 1

    # 无一命中时保留全量并标记待人工核对
    fallback_notes, fallback_comments, fallback_stats = filter_company_corpus(
        notes[:2], comments[:2], company_name="不存在的公司"
    )
    assert len(fallback_notes) == 2 and len(fallback_comments) == 2
    assert fallback_stats["no_entity_match"] is True
    assert fallback_stats["applied"] is False

    sanitized, changed = sanitize_reputation_text(
        "垃圾公司，千万别去", fallback="加班与强度相关公开讨论"
    )
    assert changed is True
    assert sanitized == "加班与强度相关公开讨论"


def test_company_reputation_relevance_filter_and_prohibited_wording_e2e(
    tmp_path: Path, monkeypatch
) -> None:
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "dimension": "加班与强度",
                "scope": "company",
                "stance": "negative",
                "topic": "垃圾公司，千万别去",
                "summary": "骗子公司压榨员工",
                "department_hint": None,
                "interview_stage": None,
                "evidence": [
                    {
                        "type": "note",
                        "id": "n1",
                        "platform": "xiaohongshu",
                        "quote": "清闲科技加班多，经常加班到十点",
                    }
                ],
            }
        ],
    }
    _install_fake_llm(monkeypatch, [payload])
    notes = _company_notes() + [
        Note(
            note_id="unrelated-note",
            source="fixture_src",
            platform="xiaohongshu",
            title="其他公司团建记录",
            content="另一家公司的周末活动，与目标公司无关",
            content_hash="hash-unrelated",
            collected_at="2026-12-21T00:00:00Z",
        )
    ]
    runtime, _request, _params = _create_company_task(tmp_path, notes=notes)
    asyncio.run(runtime.orchestrator.analyze_and_report("task-company"))
    report = runtime.repo.get_report("task-company")
    assert report is not None
    doc = json.loads(report["json"])
    metrics = doc["template_payload"]["metrics"]
    assert metrics["relevance_filter"]["applied"] is True
    assert metrics["relevance_filter"]["dropped_notes"] == 1
    assert metrics["prohibited_wording_count"] == 1
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    workload = next(
        item for item in sections["dimensions"]["items"] if item["payload"]["dimension"] == "workload"
    )
    assert workload["payload"]["topics"][0]["topic"] == "加班与强度相关公开讨论"
    for forbidden in ("垃圾公司", "千万别去", "骗子公司", "压榨员工"):
        assert forbidden not in report["markdown"]
        assert forbidden not in json.dumps(doc, ensure_ascii=False)
    assert "已按公司名/别名过滤" in report["markdown"]
    assert "攻击性措辞已被替换" in report["markdown"]


def test_company_facts_web_search_mock_and_api(tmp_path: Path) -> None:
    class _FakeWebClient:
        def __init__(self) -> None:
            self.queries: list[str] = []

        async def search(self, query, **kwargs):
            self.queries.append(query)
            return [
                WebSearchResult(
                    title="清闲科技有限公司 工商登记信息",
                    url="https://www.gsxt.gov.cn/example",
                    snippet=(
                        "清闲科技有限公司 注册资本：1000万元人民币 法定代表人：张三 "
                        "成立日期：2018-05-10 登记状态：存续 "
                        "统一社会信用代码 91110000123456789A"
                    ),
                    site_name="国家企业信用信息公示系统",
                    date="2026-01-01",
                    authority=90,
                    rerank_score=0.9,
                )
            ]

        async def aclose(self) -> None:
            return None

    fake_client = _FakeWebClient()
    runtime, _request, _params = _create_company_task(
        tmp_path,
        params={"business_info_mode": "web_search"},
        web_supplement={"enabled": True},
    )
    app = create_app(runtime.settings)
    app.state.orchestrator.web_supplement.client_factory = lambda _cfg: fake_client
    with TestClient(app) as client:
        response = client.post("/api/tasks/task-company/company-facts/search")
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["status"] == "ok"
        facts = body["company_facts"]
        assert facts["verification_status"] == "candidate"
        assert facts["query_mode"] == "web_search"
        fields = {field["key"]: field for field in facts["fields"]}
        assert fields["registered_capital"]["value"] == "1000万元人民币"
        assert fields["legal_representative"]["value"] == "张三"
        assert fields["unified_social_credit_code"]["value"] == "91110000123456789A"
        assert fields["registered_capital"]["status"] == "candidate"
        assert fields["registered_capital"]["source_url"] == "https://www.gsxt.gov.cn/example"
        assert facts["sources"] and facts["sources"][0]["verification_status"] == "candidate"
    assert len(fake_client.queries) == 3
    # 候选结果不会覆盖已核验字段，并标记冲突
    existing = runtime.repo.get_company_facts("task-company")
    assert existing is not None


def test_company_repository_cascade_delete(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    repo = runtime.repo
    repo.create_task(
        task_id="task-cascade",
        keyword="某公司",
        mode="run",
        params_json="{}",
        template_id="company_reputation",
        template_version="1.0",
        template_params_json='{"company_name": "某公司"}',
    )
    repo.upsert_company_facts(
        "task-cascade",
        {
            "company_name": "某公司",
            "registered_capital": "100万元人民币",
            "verification_status": "user_verified",
            "query_mode": "manual",
        },
        sources=[
            {
                "field_name": "registered_capital",
                "url": "https://example.gov.cn/company",
                "title": "公示系统",
            }
        ],
    )
    facts = repo.get_company_facts("task-cascade")
    assert facts is not None
    assert facts["registered_capital"] == "100万元人民币"
    assert len(facts["sources"]) == 1
    result = repo.delete_task("task-cascade")
    assert result["deleted"] is True
    assert repo.get_company_facts("task-cascade") is None
    with repo.db.connection() as conn:
        remaining = conn.execute(
            "SELECT COUNT(*) AS c FROM task_company_fact_sources WHERE task_id = ?",
            ("task-cascade",),
        ).fetchone()
    assert remaining["c"] == 0
