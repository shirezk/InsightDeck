"""FAQ 与购前问题库（faq）测试：真实问题过滤、回答要点证据约束、官方政策限制、门槛与降级。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from tests.conftest import FIXTURE_SOURCES, make_runtime
from xhs_insight.llm import client as llm_client_module
from xhs_insight.models import CollectRequest, Comment, Note
from xhs_insight.pipeline.report import collect_report_warnings
from xhs_insight.pipeline.template_support import EvidenceIndex, validate_evidence


def _faq_corpus() -> tuple[list[Note], list[Comment]]:
    note_specs = [
        ("n1", "xiaohongshu", "某品牌A洗地机使用记录", "家用洗地机使用记录，整体以陈述为主"),
        ("n2", "xiaohongshu", "某品牌A洗地机安装说明", "安装与清洁是评论区常见讨论点"),
        ("n3", "bilibili", "某品牌A洗地机售后说明", "售后政策请以官方信息为准"),
        ("n4", "xiaohongshu", "某品牌A洗地机价格讨论", "价格与容量是常见关注点"),
    ]
    notes = [
        Note(
            note_id=nid,
            source="demo",
            platform=platform,
            title=title,
            content=content,
            content_hash=f"h-{nid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for nid, platform, title, content in note_specs
    ]
    comment_specs = [
        ("c1", "n1", "xiaohongshu", "这款适合小户型吗？"),
        ("c2", "n1", "xiaohongshu", "小户型用着合适吗，放进卧室会不会太占地方？"),
        ("c3", "n2", "xiaohongshu", "怎么安装？需要什么工具吗？"),
        ("c4", "n2", "xiaohongshu", "安装步骤复杂吗？"),
        ("c5", "n2", "xiaohongshu", "怎么清洁水箱和滤芯？"),
        ("c6", "n3", "bilibili", "保修多久？坏了怎么维修？"),
        ("c7", "n3", "bilibili", "保修期内坏了能免费维修吗？"),
        ("c8", "n3", "bilibili", "支持七天无理由退货吗？"),
        ("c9", "n4", "xiaohongshu", "这价格是不是智商税？"),
        ("c10", "n4", "xiaohongshu", "太贵了，是不是智商税？"),
        ("c11", "n1", "xiaohongshu", "我用了一周，觉得挺好用的。"),
        ("c12", "n2", "xiaohongshu", "我觉得安装很简单，半小时就装好了。"),
        ("c13", "n3", "bilibili", "客服态度很好，回复很快。"),
        ("c14", "n4", "xiaohongshu", "这个颜色好看吗？"),
        ("c15", "n4", "xiaohongshu", "水箱容量多大？"),
    ]
    comments = [
        Comment(
            comment_id=cid,
            note_id=nid,
            source="demo",
            platform=platform,
            content=content,
            content_hash=f"hc-{cid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for cid, nid, platform, content in comment_specs
    ]
    return notes, comments


def _ev(item_type: str, platform: str, item_id: str, quote: str) -> dict:
    return {"type": item_type, "platform": platform, "id": item_id, "quote": quote}


def _faq_payload() -> dict:
    return {
        "chunk_id": "chunk-01",
        "items": [
            {
                "question_type": "pre_purchase",
                "question": "这款适合小户型吗？",
                "answer_points": ["小户型也能放得下"],
                "cautions": [],
                "evidence": [
                    _ev("comment", "xiaohongshu", "c1", "这款适合小户型吗？"),
                    _ev("comment", "xiaohongshu", "c2", "小户型用着合适吗，放进卧室会不会太占地方？"),
                ],
            },
            {
                "question_type": "usage",
                "question": "怎么安装？需要什么工具吗？",
                "answer_points": [
                    "安装比较简单，半小时左右能装好",
                    "官方提供3年质保",
                ],
                "cautions": [],
                "evidence": [
                    _ev("comment", "xiaohongshu", "c3", "怎么安装？需要什么工具吗？"),
                    _ev("comment", "xiaohongshu", "c4", "安装步骤复杂吗？"),
                    _ev("comment", "xiaohongshu", "c12", "我觉得安装很简单，半小时就装好了。"),
                ],
            },
            {
                "question_type": "usage",
                "question": "怎么清洁水箱和滤芯？",
                "answer_points": [],
                "cautions": [],
                "evidence": [
                    _ev("comment", "xiaohongshu", "c5", "怎么清洁水箱和滤芯？"),
                ],
            },
            {
                "question_type": "after_sales",
                "question": "保修多久？坏了怎么维修？",
                "answer_points": [
                    "保修期内坏了可以维修",
                    "官方保修3年",
                ],
                "cautions": ["以官方信息为准"],
                "evidence": [
                    _ev("comment", "bilibili", "c6", "保修多久？坏了怎么维修？"),
                    _ev("comment", "bilibili", "c7", "保修期内坏了能免费维修吗？"),
                ],
            },
            {
                "question_type": "after_sales",
                "question": "支持七天无理由退货吗？",
                "answer_points": ["支持七天无理由"],
                "cautions": [],
                "evidence": [
                    _ev("comment", "bilibili", "c8", "支持七天无理由退货吗？"),
                ],
            },
            {
                "question_type": "objections",
                "question": "这价格是不是智商税？",
                "answer_points": [
                    "有用户认为价格偏高，担心是智商税",
                    "官方已经降价200元",
                ],
                "cautions": [],
                "evidence": [
                    _ev("comment", "xiaohongshu", "c9", "这价格是不是智商税？"),
                    _ev("comment", "xiaohongshu", "c10", "太贵了，是不是智商税？"),
                ],
            },
            {
                "question_type": "pre_purchase",
                "question": "这款耐用吗？",
                "answer_points": ["耐用"],
                "evidence": [
                    _ev("comment", "xiaohongshu", "c11", "我用了一周，觉得挺好用的。"),
                ],
            },
            {
                "question_type": "objections",
                "question": "伪造问题",
                "evidence": [_ev("comment", "xiaohongshu", "ghost", "不存在的评论")],
            },
            {
                "question_type": "usage",
                "question": "引文不匹配的问题？",
                "evidence": [_ev("comment", "xiaohongshu", "c1", "完全错误的引文")],
            },
            "broken-item",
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

    async def complete_json(
        self,
        *,
        stage: str,
        system: str,
        user: str,
        chunk_index: int | None = None,
        schema_validator=None,
    ):
        self.calls.append(
            {"stage": stage, "system": system, "user": user, "chunk_index": chunk_index}
        )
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

    async def aclose(self) -> None:
        return None


def _install_fake_llm(monkeypatch, responses) -> dict:
    holder: dict = {}

    def factory(*args, **kwargs):
        return _FakeLLM(responses, holder, **kwargs)

    monkeypatch.setattr(llm_client_module, "LLMClient", factory)
    return holder


def _create_faq_task(
    tmp_path: Path,
    *,
    task_id: str = "task-faq",
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
    params: dict | None = None,
):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    corpus_notes, corpus_comments = _faq_corpus()
    notes = notes if notes is not None else corpus_notes
    comments = comments if comments is not None else corpus_comments
    template_params: dict = {
        "product": "某品牌A洗地机",
        "topics": ["安装", "小户型"],
        **(params or {}),
    }
    request = CollectRequest(
        keyword="洗地机",
        template_id="faq",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword="洗地机",
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="faq",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes, comments)
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request


def _run_faq(runtime, task_id: str = "task-faq") -> tuple[str, dict]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"])


def test_faq_real_questions_policy_cautions_and_tags(tmp_path, monkeypatch) -> None:
    holder = _install_fake_llm(monkeypatch, [_faq_payload()])
    runtime, _request = _create_faq_task(tmp_path)
    status, doc = _run_faq(runtime)

    assert status == "report_ready"
    assert doc["template_id"] == "faq"
    assert doc["template_name"] == "FAQ 与购前问题库"
    assert doc["status"] == "complete"
    assert doc["prompt_version"] == "faq-2026.12-v1"
    assert doc["template_params"] == {
        "product": "某品牌A洗地机",
        "topics": ["安装", "小户型"],
    }
    assert holder["client"].kwargs["template_id"] == "faq"
    assert holder["client"].kwargs["prompt_version"] == "faq-2026.12-v1"
    prompt = holder["client"].calls[0]["system"]
    assert "以官方信息为准" in prompt and "不能编造" in prompt

    payload = doc["template_payload"]
    sections = {section["key"]: section for section in payload["sections"]}
    assert list(sections) == ["pre_purchase", "usage", "after_sales", "objections"]
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["missing_thresholds"] == []
    assert metrics["invalid_evidence_count"] == 2
    assert metrics["dropped_items"] >= 4  # 含伪造证据、陈述改问、引文不匹配、坏条目
    assert metrics["fallback_used"] is False
    assert metrics["policy_question_count"] >= 2

    pre_items = sections["pre_purchase"]["items"]
    assert [item["payload"]["question"] for item in pre_items] == ["这款适合小户型吗？"]
    pre_item = pre_items[0]
    assert pre_item["payload"]["in_main_rank"] is True
    assert pre_item["payload"]["question_type"] == "pre_purchase"
    assert pre_item["payload"]["question_type_label"] == "购前问题"
    assert pre_item["payload"]["answer_points"] == ["小户型也能放得下"]
    assert pre_item["frequency"] == 2
    assert pre_item["evidence"]

    usage_items = {item["title"]: item for item in sections["usage"]["items"]}
    assert "怎么安装？需要什么工具吗？" in usage_items
    install_item = usage_items["怎么安装？需要什么工具吗？"]
    assert install_item["payload"]["in_main_rank"] is True
    assert install_item["frequency"] == 3
    # 未出现在原文中的政策/数字型回答要点必须被剔除
    serialized = json.dumps(doc, ensure_ascii=False)
    assert "官方提供3年质保" not in serialized
    assert "官方保修3年" not in serialized
    assert "官方已经降价200元" not in serialized
    clean_item = usage_items["怎么清洁水箱和滤芯？"]
    assert clean_item["payload"]["in_main_rank"] is False
    assert clean_item["payload"]["observation"] is True
    assert "样本观察" in clean_item["tags"]

    after_items = {item["title"]: item for item in sections["after_sales"]["items"]}
    warranty = after_items["保修多久？坏了怎么维修？"]
    assert warranty["payload"]["in_main_rank"] is True
    assert warranty["payload"]["question_type"] == "after_sales"
    assert warranty["payload"]["official_info_disclaimer"] is True
    assert any("以官方信息为准" in caution for caution in warranty["payload"]["cautions"])
    assert warranty["payload"]["answer_points"] == ["保修期内坏了可以维修"]
    returns = after_items["支持七天无理由退货吗？"]
    assert returns["payload"]["in_main_rank"] is False
    assert any("以官方信息为准" in caution for caution in returns["payload"]["cautions"])

    objections = sections["objections"]["items"]
    assert [item["title"] for item in objections] == ["这价格是不是智商税？"]
    assert objections[0]["payload"]["in_main_rank"] is True
    assert objections[0]["frequency"] == 2
    assert objections[0]["payload"]["answer_points"] == ["有用户认为价格偏高，担心是智商税"]

    # 陈述句改写的问题、伪造证据问题都不应进入问题库
    all_titles = [
        item["title"] for section in sections.values() for item in section["items"]
    ]
    assert "这款耐用吗？" not in all_titles
    assert "伪造问题" not in all_titles
    assert "引文不匹配的问题？" not in all_titles
    assert "根本不存在的评论" not in serialized

    # 标签映射：问题类型、产品、话题、意图
    tags = runtime.repo.list_corpus_tags("task-faq", template_id="faq")
    tag_types = {row["tag_type"] for row in tags}
    assert {"question_type", "product", "topic", "question_intent"} <= tag_types
    tag_pairs = {(row["tag_type"], row["tag_value"]) for row in tags}
    assert ("question_type", "购前问题") in tag_pairs
    assert ("question_type", "使用问题") in tag_pairs
    assert ("question_type", "售后问题") in tag_pairs
    assert ("question_type", "主要异议") in tag_pairs
    assert ("product", "某品牌A洗地机") in tag_pairs
    assert ("topic", "安装") in tag_pairs
    assert ("topic", "小户型") in tag_pairs

    findings = runtime.repo.list_report_findings("task-faq", template_id="faq")
    assert findings
    assert {row["section_key"] for row in findings} == set(sections)
    markdown = runtime.repo.get_report("task-faq")["markdown"]
    for heading in ("购前问题", "使用问题", "售后问题", "主要异议"):
        assert heading in markdown
    assert "回答要点" in markdown
    assert "以官方信息为准" in markdown
    assert any("以官方信息为准" in item for item in doc["limitations"])
    assert any("不代表品牌官方政策" in item for item in doc["limitations"])
    warnings = collect_report_warnings(doc)
    assert not any("集中雷点" in warning for warning in warnings)
    assert not any("对比对象" in warning for warning in warnings)


def test_faq_comment_threshold_partial_and_observation(tmp_path, monkeypatch) -> None:
    notes, comments = _faq_corpus()
    _install_fake_llm(monkeypatch, [_faq_payload()])
    runtime, _request = _create_faq_task(
        tmp_path,
        task_id="task-faq-partial",
        notes=notes,
        comments=comments[:3],
    )
    status, doc = _run_faq(runtime, "task-faq-partial")
    assert status == "partial_report"
    assert doc["status"] == "partial"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["threshold_met"] is False
    missing = [item["message"] for item in metrics["missing_thresholds"]]
    assert any("有效评论数未达门槛" in message for message in missing)
    items = [
        item
        for section in doc["template_payload"]["sections"]
        for item in section["items"]
    ]
    assert items
    assert all(item["payload"]["observation"] is True for item in items)
    assert all(item["payload"]["in_main_rank"] is False for item in items)
    markdown = runtime.repo.get_report("task-faq-partial")["markdown"]
    assert "样本观察" in markdown
    assert "有效评论数未达门槛" in markdown


def test_faq_invalid_llm_output_and_no_key_degrade_to_rule_questions(tmp_path, monkeypatch) -> None:
    from xhs_insight.llm.client import LLMOutputError

    _install_fake_llm(monkeypatch, [LLMOutputError("bad json", raw_text="{")])
    runtime, _request = _create_faq_task(tmp_path, task_id="task-faq-invalid")
    status, doc = _run_faq(runtime, "task-faq-invalid")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert any("规则降级抽取" in item for item in doc["limitations"])
    assert any(
        item
        for section in doc["template_payload"]["sections"]
        for item in section["items"]
    )

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime2, _request2 = _create_faq_task(tmp_path / "no-key", task_id="task-faq-nokey")
    status2, doc2 = _run_faq(runtime2, "task-faq-nokey")
    assert status2 == "partial_report"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["fallback_used"] is True
    assert metrics2["fallback_entry_count"] > 0
    sections = {section["key"]: section for section in doc2["template_payload"]["sections"]}
    all_items = [item for section in sections.values() for item in section["items"]]
    assert all_items
    assert all(item["evidence"] for item in all_items)
    assert all(item["payload"]["answer_points"] for item in all_items)
    # 保修/退货类问题自动附加“以官方信息为准”
    policy_items = [
        item
        for item in all_items
        if item["payload"]["question_type"] == "after_sales"
    ]
    assert policy_items
    assert all(
        any("以官方信息为准" in caution for caution in item["payload"]["cautions"])
        for item in policy_items
    )
    assert any("以官方信息为准" in item for item in doc2["limitations"])
    # 降级抽取的引文必须能通过证据校验且来自原文
    notes, comments = _faq_corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    for item in all_items:
        result = validate_evidence(item["evidence"], index)
        assert len(result.kept) == len(item["evidence"])
        assert result.invalid_count == 0
    serialized = json.dumps(doc2, ensure_ascii=False)
    assert "官方保修3年" not in serialized
    assert "官方提供3年质保" not in serialized


def test_faq_build_report_rebuilds_from_persisted_findings(tmp_path, monkeypatch) -> None:
    _install_fake_llm(monkeypatch, [_faq_payload()])
    runtime, _request = _create_faq_task(tmp_path, task_id="task-faq-rebuild")
    status, doc = _run_faq(runtime, "task-faq-rebuild")
    assert status == "report_ready"
    runtime.orchestrator._template_results.pop("task-faq-rebuild", None)
    assert asyncio.run(runtime.orchestrator.report_task("task-faq-rebuild")) == "report_ready"
    rebuilt = json.loads(runtime.repo.get_report("task-faq-rebuild")["json"])
    sections = {section["key"]: section for section in rebuilt["template_payload"]["sections"]}
    assert set(sections) == {"pre_purchase", "usage", "after_sales", "objections"}
    assert sections["pre_purchase"]["items"]
    assert sections["after_sales"]["items"]
