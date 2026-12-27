"""功能需求与 VOC（voc）测试：四类需求、显式意愿、单需求观察、OR 门槛与降级。"""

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


def _voc_corpus() -> tuple[list[Note], list[Comment]]:
    note_specs = [
        ("n1", "xiaohongshu", "洗地机快充体验", "必须支持快充，现在充电太慢"),
        ("n2", "xiaohongshu", "洗地机烘干讨论", "希望增加烘干功能，南边太潮"),
        ("n3", "xiaohongshu", "洗地机收纳", "偶尔需要收纳支架，占地方"),
        ("n4", "xiaohongshu", "洗地机价格", "太贵了，质量还差"),
        ("n5", "xiaohongshu", "洗地机噪音", "希望增加静音模式"),
        ("n6", "xiaohongshu", "洗地机自清洁", "希望增加自清洁功能"),
        ("n7", "xiaohongshu", "洗地机日常", "整体用着还行，没什么特别想说的"),
        ("n8", "bilibili", "洗地机续航", "希望续航更长，充电次数少一点"),
        ("n9", "xiaohongshu", "洗地机拖地", "希望增加拖把配件"),
        ("n10", "xiaohongshu", "洗地机噪音反馈", "每天都用，运行声音可以接受"),
        ("n11", "bilibili", "洗地机对比", "希望增加烘干功能，烘干很重要"),
        ("n12", "zhihu", "洗地机安装", "希望安装更简单"),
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
        ("c1", "n1", "xiaohongshu", "必须支持快充，充电太慢"),
        ("c2", "n2", "xiaohongshu", "希望增加烘干功能"),
        ("c3", "n3", "xiaohongshu", "偶尔需要收纳支架"),
        ("c4", "n4", "xiaohongshu", "太贵了，质量还差"),
        ("c5", "n6", "xiaohongshu", "希望增加自清洁功能"),
        ("c6", "n11", "bilibili", "希望增加烘干功能"),
        ("c7", "n1", "xiaohongshu", "这价格太贵了"),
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


def _voc_payload() -> dict:
    return {
        "chunk_id": "chunk-01",
        "items": [
            {
                "need": "必须支持快充",
                "need_type": "must_have",
                "topic": "快充",
                "scenario": "充电",
                "persona": "通勤用户",
                "current_alternative": "慢充",
                "complaint": "充电太慢",
                "willingness": "strong",
                "urgency": "high",
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "必须支持快充，现在充电太慢"),
                    _ev("comment", "xiaohongshu", "c1", "必须支持快充，充电太慢"),
                ],
            },
            {
                "need": "希望增加烘干功能",
                "need_type": "nice_to_have",
                "topic": "烘干",
                "scenario": "南方潮湿",
                "complaint": "拖完不容易干",
                "willingness": "strong",
                "urgency": "medium",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "希望增加烘干功能，南边太潮"),
                    _ev("comment", "xiaohongshu", "c2", "希望增加烘干功能"),
                    _ev("comment", "bilibili", "c6", "希望增加烘干功能"),
                ],
            },
            {
                "need": "收纳支架",
                "need_type": "must_have",
                "topic": "收纳",
                "willingness": "strong",
                "urgency": "low",
                "evidence": [
                    _ev("note", "xiaohongshu", "n3", "偶尔需要收纳支架，占地方"),
                    _ev("comment", "xiaohongshu", "c3", "偶尔需要收纳支架"),
                ],
            },
            {
                "need": "太贵了，质量还差",
                "need_type": "must_have",
                "topic": "价格与质量",
                "complaint": "太贵了，质量还差",
                "willingness": "strong",
                "urgency": "low",
                "evidence": [
                    _ev("note", "xiaohongshu", "n4", "太贵了，质量还差"),
                    _ev("comment", "xiaohongshu", "c4", "太贵了，质量还差"),
                ],
            },
            {
                "need": "希望增加自清洁功能",
                "need_type": "must_have",
                "topic": "自清洁",
                "willingness": "strong",
                "urgency": "medium",
                "evidence": [
                    _ev("note", "xiaohongshu", "n6", "希望增加自清洁功能"),
                    _ev("comment", "xiaohongshu", "c5", "希望增加自清洁功能"),
                ],
            },
            {
                "need": "希望增加静音模式",
                "need_type": "nice_to_have",
                "topic": "噪音",
                "willingness": "medium",
                "urgency": "medium",
                "evidence": [_ev("note", "xiaohongshu", "n5", "希望增加静音模式")],
            },
            {
                "need": "伪造需求",
                "need_type": "must_have",
                "evidence": [_ev("comment", "xiaohongshu", "ghost", "根本不存在的评论")],
            },
            {
                "need": "引文不匹配需求",
                "need_type": "nice_to_have",
                "evidence": [_ev("note", "xiaohongshu", "n1", "完全错误的引文")],
            },
            "broken-item",
        ]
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


def _create_voc_task(
    tmp_path: Path,
    *,
    task_id: str = "task-voc",
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
    params: dict | None = None,
):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    corpus_notes, corpus_comments = _voc_corpus()
    notes = notes if notes is not None else corpus_notes
    comments = comments if comments is not None else corpus_comments
    template_params: dict = {
        "product": "某型号洗地机",
        "need_topics": ["快充", "烘干", "噪音", "不存在的主题"],
        **(params or {}),
    }
    request = CollectRequest(
        keyword="洗地机",
        template_id="voc",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword="洗地机",
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="voc",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes, comments)
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request


def _run_voc(runtime, task_id: str = "task-voc") -> tuple[str, dict]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"])


def test_voc_four_types_explicit_willingness_priority_and_tags(tmp_path, monkeypatch) -> None:
    holder = _install_fake_llm(monkeypatch, [_voc_payload()])
    runtime, _request = _create_voc_task(tmp_path)
    status, doc = _run_voc(runtime)

    assert status == "report_ready"
    assert doc["template_id"] == "voc"
    assert doc["template_name"] == "功能需求与 VOC 报告"
    assert doc["status"] == "complete"
    assert doc["prompt_version"] == "voc-2026.12-v1"
    assert holder["client"].kwargs["template_id"] == "voc"
    assert holder["client"].kwargs["prompt_version"] == "voc-2026.12-v1"
    prompt = holder["client"].calls[0]["system"]
    assert "显式表达" in prompt and "不得根据语气臆测" in prompt
    assert "must_have" in prompt and "complaints" in prompt

    payload = doc["template_payload"]
    sections = {section["key"]: section for section in payload["sections"]}
    assert list(sections) == ["must_have", "nice_to_have", "small_needs", "complaints"]
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["threshold_rule"] == "notes_or_comments"
    assert metrics["notes_threshold_met"] is True
    assert metrics["comments_threshold_met"] is False  # 7 条评论不足 15，但笔记满足 OR
    assert metrics["missing_thresholds"] == []
    assert metrics["invalid_evidence_count"] == 2
    assert metrics["dropped_items"] >= 2
    assert metrics["fallback_used"] is False
    assert metrics["need_count"] == 6
    assert metrics["main_count"] == 5
    assert metrics["observation_count"] == 1
    assert metrics["priority_weights"] == {
        "willingness": 0.45,
        "urgency": 0.25,
        "samples": 0.30,
    }
    assert metrics["matched_need_topics"] == ["快充", "烘干", "噪音"]
    assert metrics["unmatched_need_topics"] == ["不存在的主题"]

    must_items = {item["title"]: item for item in sections["must_have"]["items"]}
    assert set(must_items) == {"必须支持快充"}
    fast = must_items["必须支持快充"]
    assert fast["payload"]["in_main_rank"] is True
    assert fast["payload"]["willingness"] == "strong"
    assert fast["payload"]["willingness_explicit"] is True
    assert fast["payload"]["need_type"] == "must_have"
    assert fast["payload"]["priority_label"] == "高"
    assert 90.0 <= fast["score"] <= 100.0
    assert fast["score"] == fast["payload"]["priority_score"]
    assert fast["payload"]["scenarios"] == ["充电"]
    assert fast["payload"]["personas"] == ["通勤用户"]
    assert fast["payload"]["current_alternatives"] == ["慢充"]
    assert fast["payload"]["complaint_points"] == ["充电太慢"]

    nice_items = {item["title"]: item for item in sections["nice_to_have"]["items"]}
    assert {"希望增加烘干功能", "希望增加自清洁功能", "希望增加静音模式"} <= set(nice_items)
    dry = nice_items["希望增加烘干功能"]
    # 原文只出现“希望增加”，模型返回 strong 时按显式表达降为 medium
    assert dry["payload"]["willingness"] == "medium"
    assert dry["frequency"] == 3
    assert dry["payload"]["in_main_rank"] is True
    self_clean = nice_items["希望增加自清洁功能"]
    # 模型误标为 must_have，但原文只有“希望增加”，按原文显式表达归入加分项
    assert self_clean["payload"]["need_type"] == "nice_to_have"
    assert self_clean["payload"]["willingness"] == "medium"
    quiet = nice_items["希望增加静音模式"]
    assert quiet["frequency"] == 1
    assert quiet["payload"]["observation"] is True
    assert "样本观察" in quiet["summary"]

    small_items = {item["title"]: item for item in sections["small_needs"]["items"]}
    storage = small_items["收纳支架"]
    assert storage["payload"]["need_type"] == "small_needs"
    assert storage["payload"]["willingness"] == "weak"
    assert storage["payload"]["in_main_rank"] is True

    complaint_items = {item["title"]: item for item in sections["complaints"]["items"]}
    complaint = complaint_items["太贵了，质量还差"]
    assert complaint["payload"]["need_type"] == "complaints"
    assert complaint["payload"]["willingness"] == "none"
    assert complaint["payload"]["willingness_explicit"] is False
    assert complaint["payload"]["willingness_label"] == "未明确表达"
    assert complaint["payload"]["in_main_rank"] is True
    assert complaint["score"] < dry["score"]

    notes, comments = _voc_corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    all_items = [item for section in sections.values() for item in section["items"]]
    for item in all_items:
        assert item["evidence"], item["title"]
        validation = validate_evidence(item["evidence"], index)
        assert validation.invalid_count == 0
        assert len(validation.kept) == len(item["evidence"])
        assert item["payload"]["score_weights"] == metrics["priority_weights"]

    serialized = json.dumps(doc, ensure_ascii=False)
    assert "伪造需求" not in serialized
    assert "根本不存在的评论" not in serialized
    assert "完全错误的引文" not in serialized
    assert any("原文显式表达" in item and "没有提到" in item for item in doc["limitations"])
    assert any("固定权重" in item for item in doc["limitations"])
    assert any("不存在的主题" in item for item in doc["limitations"])

    warnings = collect_report_warnings(doc)
    assert any("不存在的主题" in warning for warning in warnings)
    assert not any("集中雷点" in warning for warning in warnings)

    tags = runtime.repo.list_corpus_tags("task-voc", template_id="voc")
    tag_types = {row["tag_type"] for row in tags}
    assert {"need_type", "priority", "product", "topic"} <= tag_types
    tag_pairs = {(row["tag_type"], row["tag_value"]) for row in tags}
    assert ("need_type", "必须具备") in tag_pairs
    assert ("need_type", "加分项") in tag_pairs
    assert ("need_type", "小众需求") in tag_pairs
    assert ("need_type", "抱怨但无明确请求") in tag_pairs
    assert ("priority", "高优先级") in tag_pairs
    assert ("product", "某型号洗地机") in tag_pairs
    assert ("topic", "快充") in tag_pairs
    assert ("topic", "烘干") in tag_pairs

    findings = runtime.repo.list_report_findings("task-voc", template_id="voc")
    assert findings
    assert {row["section_key"] for row in findings} == set(sections)
    markdown = runtime.repo.get_report("task-voc")["markdown"]
    for heading in ("必须具备", "加分项", "小众需求", "抱怨但无明确请求"):
        assert f"## {heading}" in markdown
    assert "意愿强度" in markdown
    assert "需求优先级" in markdown


def test_voc_threshold_or_rule_and_partial(tmp_path, monkeypatch) -> None:
    notes, _comments = _voc_corpus()
    threshold_comments = [
        Comment(
            comment_id=f"x{index}",
            note_id="n1",
            source="demo",
            platform="xiaohongshu",
            content="必须支持快充，第 %d 条反馈" % index,
            content_hash=f"hcx-{index}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for index in range(1, 16)
    ]
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "need": "必须支持快充",
                "need_type": "must_have",
                "topic": "快充",
                "willingness": "strong",
                "urgency": "high",
                "evidence": [
                    _ev("comment", "xiaohongshu", "x1", "必须支持快充，第 1 条反馈"),
                    _ev("comment", "xiaohongshu", "x2", "必须支持快充，第 2 条反馈"),
                ],
            }
        ],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_voc_task(
        tmp_path,
        task_id="task-voc-comments",
        notes=notes[:5],
        comments=threshold_comments,
    )
    status, doc = _run_voc(runtime, "task-voc-comments")
    metrics = doc["template_payload"]["metrics"]
    # 笔记不足 10，但有效评论达到 15，按 OR 规则满足门槛
    assert metrics["notes_threshold_met"] is False
    assert metrics["comments_threshold_met"] is True
    assert metrics["threshold_met"] is True
    assert metrics["missing_thresholds"] == []
    assert status == "report_ready"

    runtime2, _request2 = _create_voc_task(
        tmp_path / "partial",
        task_id="task-voc-partial",
        notes=notes[:3],
        comments=_voc_corpus()[1][:3],
    )
    partial_payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "need": "必须支持快充",
                "need_type": "must_have",
                "topic": "快充",
                "willingness": "strong",
                "urgency": "high",
                "evidence": [
                    _ev("comment", "xiaohongshu", "c1", "必须支持快充，充电太慢"),
                    _ev("comment", "xiaohongshu", "c2", "希望增加烘干功能"),
                ],
            }
        ],
    }
    _install_fake_llm(monkeypatch, [partial_payload])
    status2, doc2 = _run_voc(runtime2, "task-voc-partial")
    assert status2 == "partial_report"
    assert doc2["status"] == "partial"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["threshold_met"] is False
    missing_messages = [item["message"] for item in metrics2["missing_thresholds"]]
    assert any("有效笔记数未达门槛" in message for message in missing_messages)
    assert any("有效评论数未达门槛" in message for message in missing_messages)
    items = [
        item
        for section in doc2["template_payload"]["sections"]
        for item in section["items"]
    ]
    assert items
    assert all(item["payload"]["observation"] is True for item in items)
    assert all(item["payload"]["in_main_rank"] is False for item in items)
    assert "样本量未达到 VOC 门槛" in doc2["summary"]
    markdown = runtime2.repo.get_report("task-voc-partial")["markdown"]
    assert "样本观察" in markdown
    assert "有效笔记数未达门槛" in markdown


def test_voc_invalid_llm_and_no_key_rule_fallback(tmp_path, monkeypatch) -> None:
    from xhs_insight.llm.client import LLMOutputError

    _install_fake_llm(monkeypatch, [LLMOutputError("bad json", raw_text="{")])
    runtime, _request = _create_voc_task(tmp_path, task_id="task-voc-invalid")
    status, doc = _run_voc(runtime, "task-voc-invalid")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert metrics["fallback_entry_count"] > 0
    assert any("规则降级抽取" in item for item in doc["limitations"])
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["must_have"]["items"]
    assert sections["nice_to_have"]["items"]
    assert sections["small_needs"]["items"]
    assert sections["complaints"]["items"]
    notes, comments = _voc_corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    all_items = [item for section in sections.values() for item in section["items"]]
    for item in all_items:
        assert item["evidence"]
        validation = validate_evidence(item["evidence"], index)
        assert validation.invalid_count == 0
        assert len(validation.kept) == len(item["evidence"])
    complaint_items = sections["complaints"]["items"]
    assert all(
        item["payload"]["willingness"] == "none"
        and item["payload"]["willingness_explicit"] is False
        for item in complaint_items
    )

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime2, _request2 = _create_voc_task(tmp_path / "no-key", task_id="task-voc-nokey")
    status2, doc2 = _run_voc(runtime2, "task-voc-nokey")
    assert status2 == "partial_report"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["fallback_used"] is True
    assert metrics2["fallback_entry_count"] > 0
    sections2 = {section["key"]: section for section in doc2["template_payload"]["sections"]}
    assert sections2["must_have"]["items"]
    assert sections2["complaints"]["items"]
    all_items2 = [item for section in sections2.values() for item in section["items"]]
    assert all(item["evidence"] for item in all_items2)
    for item in all_items2:
        validation = validate_evidence(item["evidence"], index)
        assert validation.invalid_count == 0
    assert runtime2.repo.list_corpus_tags("task-voc-nokey", template_id="voc")


def test_voc_build_report_rebuilds_from_findings(tmp_path, monkeypatch) -> None:
    _install_fake_llm(monkeypatch, [_voc_payload()])
    runtime, _request = _create_voc_task(tmp_path, task_id="task-voc-rebuild")
    status, doc = _run_voc(runtime, "task-voc-rebuild")
    assert status == "report_ready"
    runtime.orchestrator._template_results.pop("task-voc-rebuild", None)
    assert (
        asyncio.run(runtime.orchestrator.report_task("task-voc-rebuild"))
        == "report_ready"
    )
    rebuilt = json.loads(runtime.repo.get_report("task-voc-rebuild")["json"])
    sections = {section["key"]: section for section in rebuilt["template_payload"]["sections"]}
    assert list(sections) == ["must_have", "nice_to_have", "small_needs", "complaints"]
    assert sections["must_have"]["items"]
    assert sections["complaints"]["items"]
    assert "显式表达" in rebuilt["summary"]
