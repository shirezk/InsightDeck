"""舆情监控与异动预警（monitoring）测试：快照、确定性对比、缺历史降级与导出。"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from tests.conftest import FIXTURE_SOURCES, make_runtime, make_settings
from xhs_insight.llm import client as llm_client_module
from xhs_insight.models import CollectRequest, Comment, Note
from xhs_insight.pipeline.report import collect_report_warnings
from xhs_insight.pipeline.template_support import EvidenceIndex, validate_evidence
from xhs_insight.utils import dumps_json
from xhs_insight.web.app import create_app

DEFAULT_MONITORING_PARAMS = {
    "compare_mode": "previous_success",
    "compare_window": 1,
    "min_samples": 10,
}


def _ev(item_type: str, platform: str, item_id: str, quote: str) -> dict:
    return {"type": item_type, "platform": platform, "id": item_id, "quote": quote}


def _monitoring_corpus(period: int) -> tuple[list[Note], list[Comment]]:
    """两期语料：第二期新增 B站 样本、新增价格/安全主题并提升售后负面样本。"""
    if period == 1:
        note_specs = [
            ("n1", "xiaohongshu", "售后问题记录", "售后客服态度差，一直推诿"),
            ("n2", "xiaohongshu", "质量体验", "质量做工不错，用了两周"),
            ("n3", "xiaohongshu", "做工记录", "质量还可以，做工扎实"),
            ("n4", "xiaohongshu", "物流记录", "物流很快，包装完好"),
            ("n5", "xiaohongshu", "体验记录", "整体体验中规中矩"),
            ("n6", "xiaohongshu", "日常记录", "日常记录一下使用情况"),
        ]
        comment_specs = [
            ("c1", "n1", "xiaohongshu", "售后太差了，没人管"),
            ("c2", "n2", "xiaohongshu", "包装还行"),
            ("c3", "n3", "xiaohongshu", "做工可以"),
            ("c4", "n4", "xiaohongshu", "物流正常"),
            ("c5", "n5", "xiaohongshu", "随便看看"),
            ("c6", "n6", "xiaohongshu", "记录一下"),
        ]
    else:
        note_specs = [
            ("n1", "xiaohongshu", "售后问题记录", "售后客服态度差，一直推诿"),
            ("n2", "xiaohongshu", "质量体验", "质量做工不错，用了两周"),
            ("n3", "xiaohongshu", "价格记录", "价格太贵了，性价比不行"),
            ("n4", "bilibili", "安全记录", "安全没有隐患，使用正常"),
            ("n5", "bilibili", "售后反馈", "售后仍然很差"),
            ("n6", "bilibili", "日常记录", "日常记录一下使用情况"),
        ]
        comment_specs = [
            ("c1", "n1", "xiaohongshu", "售后太差了，没人管"),
            ("c2", "n2", "xiaohongshu", "做工可以"),
            ("c3", "n3", "xiaohongshu", "价格太贵了"),
            ("c4", "n4", "bilibili", "安全正常"),
            ("c5", "n5", "bilibili", "售后差评"),
            ("c6", "n6", "bilibili", "记录一下"),
        ]
    notes = [
        Note(
            note_id=nid,
            source="demo",
            platform=platform,
            title=title,
            content=content,
            content_hash=f"h-{period}-{nid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for nid, platform, title, content in note_specs
    ]
    comments = [
        Comment(
            comment_id=cid,
            note_id=nid,
            source="demo",
            platform=platform,
            content=content,
            content_hash=f"hc-{period}-{cid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for cid, nid, platform, content in comment_specs
    ]
    return notes, comments


def _monitoring_payload_v1() -> dict:
    return {
        "chunk_id": "chunk-01",
        "topics": [
            {
                "topic": "售后服务",
                "sentiment": "negative",
                "evidence": [_ev("comment", "xiaohongshu", "c1", "售后太差了")],
            },
            {
                "topic": "售后服务",
                "sentiment": "neutral",
                "evidence": [_ev("note", "xiaohongshu", "n1", "售后客服态度差")],
            },
            {
                "topic": "质量与做工",
                "sentiment": "neutral",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "质量做工不错"),
                    _ev("note", "xiaohongshu", "n3", "质量还可以"),
                ],
            },
            {
                "topic": "物流与发货",
                "sentiment": "neutral",
                "evidence": [_ev("note", "xiaohongshu", "n4", "物流很快")],
            },
        ],
    }


def _monitoring_payload_v2() -> dict:
    return {
        "chunk_id": "chunk-01",
        "topics": [
            {
                "topic": "售后服务",
                "sentiment": "negative",
                "evidence": [
                    _ev("comment", "xiaohongshu", "c1", "售后太差了"),
                    _ev("note", "bilibili", "n5", "售后仍然很差"),
                    _ev("comment", "bilibili", "c5", "售后差评"),
                ],
            },
            {
                "topic": "售后服务",
                "sentiment": "neutral",
                "evidence": [_ev("note", "xiaohongshu", "n1", "售后客服态度差")],
            },
            {
                "topic": "质量与做工",
                "sentiment": "neutral",
                "evidence": [_ev("note", "xiaohongshu", "n2", "质量做工不错")],
            },
            {
                "topic": "价格与性价比",
                "sentiment": "negative",
                "evidence": [
                    _ev("note", "xiaohongshu", "n3", "价格太贵了"),
                    _ev("comment", "xiaohongshu", "c3", "价格太贵了"),
                ],
            },
            {
                "topic": "安全与风险",
                "sentiment": "neutral",
                "evidence": [
                    _ev("note", "bilibili", "n4", "安全没有隐患"),
                    _ev("comment", "bilibili", "c4", "安全正常"),
                ],
            },
            {
                "topic": "虚假主题",
                "sentiment": "negative",
                "evidence": [_ev("note", "xiaohongshu", "ghost", "不存在的笔记")],
            },
            {
                "topic": "引文不符主题",
                "sentiment": "negative",
                "evidence": [_ev("note", "xiaohongshu", "n1", "完全不存在的引文")],
            },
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


def _create_monitoring_task(
    runtime,
    task_id: str,
    *,
    period: int,
    params: dict | None = None,
    keyword: str = "某品牌",
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
) -> CollectRequest:
    corpus_notes, corpus_comments = _monitoring_corpus(period)
    template_params = {**DEFAULT_MONITORING_PARAMS, **(params or {})}
    request = CollectRequest(
        keyword=keyword,
        template_id="monitoring",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword=keyword,
        mode="run",
        status="collected",
        params_json=dumps_json(request.model_dump(mode="json")),
        template_id="monitoring",
        template_version="1.0",
        template_params_json=dumps_json(template_params),
    )
    runtime.repo.save_notes_comments(
        task_id,
        notes if notes is not None else corpus_notes,
        comments if comments is not None else corpus_comments,
    )
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return request


def _create_monitoring_rule(
    repo,
    rule_id: str = "rule-monitoring",
    *,
    params: dict | None = None,
    keyword: str = "某品牌",
) -> dict:
    template_params = {**DEFAULT_MONITORING_PARAMS, **(params or {})}
    return repo.create_watch_rule(
        rule_id=rule_id,
        name="舆情监控规则",
        keyword=keyword,
        params_json=dumps_json(
            {"mode": "run", "max_notes": 10, "max_comments_per_note": 10, "max_total_comments": 100}
        ),
        interval_minutes=60,
        enabled=True,
        next_run_at="2026-12-22T00:00:00Z",
        template_id="monitoring",
        template_params_json=dumps_json(template_params),
    )


def _run_task(runtime, task_id: str) -> tuple[str, dict, str]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"]), report["markdown"]


def _setup_two_periods(tmp_path: Path, monkeypatch):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    repo = runtime.repo
    rule = _create_monitoring_rule(repo)
    _create_monitoring_task(runtime, "task-mon-1", period=1)
    repo.insert_watch_rule_run(
        rule_id=rule["id"],
        task_id="task-mon-1",
        run_at="2026-12-20T00:00:00Z",
        status="succeeded",
    )
    _install_fake_llm(monkeypatch, [_monitoring_payload_v1()])
    status1, doc1, md1 = _run_task(runtime, "task-mon-1")

    _create_monitoring_task(runtime, "task-mon-2", period=2)
    repo.insert_watch_rule_run(
        rule_id=rule["id"],
        task_id="task-mon-2",
        run_at="2026-12-21T00:00:00Z",
        status="running",
    )
    _install_fake_llm(monkeypatch, [_monitoring_payload_v2()])
    status2, doc2, md2 = _run_task(runtime, "task-mon-2")
    return runtime, rule, (status1, doc1, md1), (status2, doc2, md2)


def test_monitoring_first_period_is_baseline_without_changes(tmp_path, monkeypatch) -> None:
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    repo = runtime.repo
    rule = _create_monitoring_rule(repo)
    _create_monitoring_task(runtime, "task-base-1", period=1)
    repo.insert_watch_rule_run(
        rule_id=rule["id"],
        task_id="task-base-1",
        run_at="2026-12-20T00:00:00Z",
        status="running",
    )
    holder = _install_fake_llm(monkeypatch, [_monitoring_payload_v1()])
    status, doc, markdown = _run_task(runtime, "task-base-1")

    # 首期无上期成功快照：降级为 partial，仅输出基线统计与快照，不输出涨跌结论
    assert status == "partial_report"
    assert doc["template_id"] == "monitoring"
    assert doc["template_name"] == "舆情监控与异动预警"
    assert doc["status"] == "partial"
    assert doc["prompt_version"] == "monitoring-2026.12-v1"
    assert holder["client"].kwargs["template_id"] == "monitoring"
    assert holder["client"].kwargs["prompt_version"] == "monitoring-2026.12-v1"
    prompt = holder["client"].calls[0]["system"]
    assert "舆情监控" in prompt and "不要编造" in prompt
    assert "不得补充原文没有" in prompt

    metrics = doc["template_payload"]["metrics"]
    assert metrics["threshold_met"] is False
    assert metrics["comparable"] is False
    assert metrics["baseline"] is True
    assert metrics["baseline_reason"] == "no_previous"
    assert metrics["samples"] == 12
    assert metrics["previous_samples"] == 0
    assert any(
        "上期成功快照" in str(item.get("message")) for item in metrics["missing_thresholds"]
    )
    assert "不输出涨跌结论" in doc["summary"]

    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert list(sections) == [
        "overview_changes",
        "new_topics",
        "rising_negative",
        "platform_changes",
    ]
    assert len(sections["overview_changes"]["items"]) == 1
    overview = sections["overview_changes"]["items"][0]
    assert overview["item_type"] == "overview"
    assert overview["payload"]["baseline"] is True
    assert overview["payload"]["new_topic_count"] == 0
    assert overview["payload"]["current_topic_count"] == 3
    assert sections["new_topics"]["items"] == []
    assert sections["rising_negative"]["items"] == []
    assert sections["platform_changes"]["items"] == []
    assert "新增主题「" not in markdown
    assert "负面主题「" not in markdown
    assert "基线快照" in markdown or "基线" in doc["summary"]

    # 当前期快照写入 metrics.snapshot，供下期读取；不保存原文长文
    snapshot = metrics["snapshot"]
    assert snapshot["sample_count"] == 12
    assert snapshot["notes"] == 6 and snapshot["comments"] == 6
    assert snapshot["platforms"] == ["xiaohongshu"]
    topic_map = {row["key"]: row for row in snapshot["topics"]}
    assert "售后服务" in topic_map
    service = topic_map["售后服务"]
    assert service["count"] == 2
    assert service["negative_count"] == 1
    assert service["platform_distribution"] == {"xiaohongshu": 2}
    for row in snapshot["topics"]:
        assert {"key", "topic", "count", "negative_count", "platform_distribution", "sample_count"} <= set(row)
    serialized_snapshot = json.dumps(snapshot, ensure_ascii=False)
    assert "售后太差了" not in serialized_snapshot
    assert "售后客服态度差" not in serialized_snapshot

    # 缺失平台明确列出抖音
    assert "douyin" in metrics["missing_platforms"]
    assert "抖音" in metrics["missing_platform_labels"]

    warnings = collect_report_warnings(doc)
    assert any("基线" in warning or "上期成功快照" in warning for warning in warnings)
    assert any("抖音" in warning for warning in warnings)
    assert any("不自动对外发送" in warning for warning in warnings)
    assert not any("集中雷点" in warning for warning in warnings)


def test_monitoring_second_period_deterministic_diff_and_evidence(tmp_path, monkeypatch) -> None:
    runtime, rule, first, second = _setup_two_periods(tmp_path, monkeypatch)
    status1, doc1, _md1 = first
    status2, doc2, markdown = second
    assert status1 == "partial_report"
    assert status2 == "report_ready"
    doc1_snapshot = doc1["template_payload"]["metrics"]["snapshot"]
    assert doc1_snapshot["sample_count"] == 12

    assert doc2["template_id"] == "monitoring"
    assert doc2["status"] == "complete"
    assert doc2["template_name"] == "舆情监控与异动预警"
    metrics = doc2["template_payload"]["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["comparable"] is True
    assert metrics["baseline"] is False
    assert metrics["missing_thresholds"] == []
    assert metrics["watch_rule_id"] == rule["id"]
    assert metrics["previous_task_id"] == "task-mon-1"
    assert metrics["current_samples"] == 12
    assert metrics["previous_samples"] == 12
    assert metrics["new_topic_count"] == 2
    assert metrics["disappeared_topic_count"] == 1
    assert metrics["rising_topic_count"] == 1
    assert metrics["falling_topic_count"] == 1
    assert metrics["rising_negative_count"] == 2
    assert metrics["platform_change_count"] == 2
    assert metrics["invalid_evidence_count"] == 2
    assert metrics["dropped_items"] >= 2
    assert metrics["fallback_used"] is False
    assert metrics["llm_degraded"] is False
    assert metrics["platform_sample_counts"] == {"bilibili": 6, "xiaohongshu": 6}
    assert metrics["disappeared_topics"] == [
        {"key": "物流与发货".casefold(), "topic": "物流与发货", "previous_count": 1}
    ]

    sections = {section["key"]: section for section in doc2["template_payload"]["sections"]}
    assert list(sections) == [
        "overview_changes",
        "new_topics",
        "rising_negative",
        "platform_changes",
    ]
    overview_items = sections["overview_changes"]["items"]
    overview = overview_items[0]
    assert overview["payload"]["is_overview"] is True
    assert overview["payload"]["comparable"] is True
    assert overview["payload"]["new_topic_count"] == 2
    assert overview["payload"]["disappeared_topics"] == ["物流与发货"]
    assert overview["payload"]["platform_change_count"] == 2
    assert overview["payload"]["missing_platform_labels"] == ["抖音"]
    assert len(overview_items) == 3  # 概览统计 + 售后服务上升 + 质量与做工下降
    change_titles = {item["title"] for item in overview_items[1:]}
    assert change_titles == {"售后服务", "质量与做工"}
    service_change = next(item for item in overview_items[1:] if item["title"] == "售后服务")
    assert service_change["payload"]["change_type"] == "rising"
    assert service_change["payload"]["delta"] == 2
    assert service_change["payload"]["current_count"] == 4
    assert service_change["payload"]["previous_count"] == 2
    assert service_change["payload"]["change_rate"] == 1.0
    quality_change = next(item for item in overview_items[1:] if item["title"] == "质量与做工")
    assert quality_change["payload"]["change_type"] == "falling"
    assert quality_change["payload"]["delta"] == -1

    new_items = {item["title"]: item for item in sections["new_topics"]["items"]}
    assert set(new_items) == {"价格与性价比", "安全与风险"}
    assert "虚假主题" not in json.dumps(doc2, ensure_ascii=False)
    assert "引文不符主题" not in json.dumps(doc2, ensure_ascii=False)
    price = new_items["价格与性价比"]
    assert price["item_type"] == "new_topic"
    assert price["frequency"] == 2
    assert price["payload"]["current_count"] == 2
    assert price["payload"]["previous_count"] == 0
    assert price["payload"]["negative_count"] == 2
    assert price["payload"]["change_type"] == "new"

    rising_items = {item["title"]: item for item in sections["rising_negative"]["items"]}
    assert set(rising_items) == {"售后服务", "价格与性价比"}
    service_rise = rising_items["售后服务"]
    assert service_rise["item_type"] == "rising_negative"
    assert service_rise["frequency"] == 3
    assert service_rise["payload"]["negative_count"] == 3
    assert service_rise["payload"]["previous_negative_count"] == 1
    assert service_rise["payload"]["negative_delta"] == 2
    assert service_rise["payload"]["current_count"] == 4
    assert service_rise["payload"]["previous_count"] == 2

    platform_items = {item["payload"]["platform"]: item for item in sections["platform_changes"]["items"]}
    assert set(platform_items) == {"xiaohongshu", "bilibili"}
    bili = platform_items["bilibili"]
    assert bili["title"] == "平台变化：B站"
    assert bili["payload"]["platform_change_type"] == "new_platform"
    assert bili["payload"]["current_sample_count"] == 6
    assert bili["payload"]["previous_sample_count"] == 0
    xhs = platform_items["xiaohongshu"]
    assert xhs["payload"]["platform_change_type"] == "changed"
    assert xhs["payload"]["current_sample_count"] == 6
    assert xhs["payload"]["previous_sample_count"] == 12
    assert xhs["payload"]["delta"] == -6

    # 所有结论条目均带当前期有效证据，且不能回溯的条目已被剔除
    notes2, comments2 = _monitoring_corpus(2)
    index2 = EvidenceIndex.from_corpus(notes2, comments2)
    for key in ("new_topics", "rising_negative", "platform_changes"):
        for item in sections[key]["items"]:
            assert item["evidence"], item["title"]
            validation = validate_evidence(item["evidence"], index2)
            assert validation.invalid_count == 0
            assert len(validation.kept) == len(item["evidence"])

    # 标签：change_type / topic / platform
    tags = runtime.repo.list_corpus_tags("task-mon-2", template_id="monitoring")
    tag_pairs = {(row["tag_type"], row["tag_value"]) for row in tags}
    assert ("change_type", "新增主题") in tag_pairs
    assert ("change_type", "负面上升") in tag_pairs
    assert ("change_type", "平台变化") in tag_pairs
    assert ("topic", "售后服务") in tag_pairs
    assert ("topic", "价格与性价比") in tag_pairs
    assert ("platform", "小红书") in tag_pairs
    assert ("platform", "B站") in tag_pairs

    findings = runtime.repo.list_report_findings("task-mon-2", template_id="monitoring")
    assert {row["section_key"] for row in findings} == set(sections)
    assert any(row["title"] == "售后服务" for row in findings)

    # 快照保存当前期并可用于后续对比
    snapshot2 = metrics["snapshot"]
    assert snapshot2["task_id"] == "task-mon-2"
    assert snapshot2["sample_count"] == 12
    assert snapshot2["platform_sample_counts"] == {"bilibili": 6, "xiaohongshu": 6}
    topics2 = {row["key"]: row for row in snapshot2["topics"]}
    assert topics2["售后服务"]["count"] == 4
    assert topics2["售后服务"]["negative_count"] == 3
    assert "售后太差了" not in json.dumps(snapshot2, ensure_ascii=False)

    # 摘要与 Markdown
    assert "新增主题 2 个" in doc2["summary"]
    assert "负面上升主题 2 个" in doc2["summary"]
    assert "不自动对外发送" in doc2["summary"]
    for heading in ("本期概览与变化", "新增主题", "负面上升主题", "平台分布变化"):
        assert f"## {heading}" in markdown
    assert "新增主题「价格与性价比」" in markdown
    assert "负面主题「售后服务」" in markdown
    assert "平台变化：B站" in markdown
    assert "频次变化" in markdown
    assert "负面样本" in markdown
    assert "局限性与声明" in markdown


def test_monitoring_build_report_rebuilds_from_findings_and_report_json(tmp_path, monkeypatch) -> None:
    runtime, _rule, _first, _second = _setup_two_periods(tmp_path, monkeypatch)
    runtime.orchestrator._template_results.pop("task-mon-2", None)
    assert asyncio.run(runtime.orchestrator.report_task("task-mon-2")) == "report_ready"
    rebuilt = json.loads(runtime.repo.get_report("task-mon-2")["json"])
    # report_task 可能因任务已是 report_ready 而重新生成，验证结构仍完整
    assert rebuilt["template_id"] == "monitoring"
    sections = {section["key"]: section for section in rebuilt["template_payload"]["sections"]}
    assert list(sections) == [
        "overview_changes",
        "new_topics",
        "rising_negative",
        "platform_changes",
    ]
    assert sections["new_topics"]["items"]
    assert sections["rising_negative"]["items"]
    assert sections["platform_changes"]["items"]
    metrics = rebuilt["template_payload"]["metrics"]
    assert metrics["snapshot"]["task_id"] == "task-mon-2"
    assert metrics["comparable"] is True
    assert "不自动对外发送" in rebuilt["summary"]


def test_monitoring_missing_or_corrupt_previous_report_degrades(tmp_path, monkeypatch) -> None:
    # 上一期报告 JSON 损坏
    runtime = make_runtime(tmp_path / "corrupt", sources=FIXTURE_SOURCES)
    repo = runtime.repo
    rule = _create_monitoring_rule(repo)
    _create_monitoring_task(runtime, "task-prev-corrupt", period=1)
    repo.insert_watch_rule_run(
        rule_id=rule["id"],
        task_id="task-prev-corrupt",
        run_at="2026-12-19T00:00:00Z",
        status="succeeded",
    )
    repo.upsert_report(
        report_id="report-prev-corrupt",
        task_id="task-prev-corrupt",
        status="partial",
        markdown="# broken",
        json_text="{not-json",
        file_path_md=str(tmp_path / "corrupt" / "prev.md"),
        file_path_json=str(tmp_path / "corrupt" / "prev.json"),
        created_at="2026-12-19T00:00:00Z",
        template_id="monitoring",
        template_version="1.0",
        template_params_json="{}",
    )
    _create_monitoring_task(runtime, "task-cur-corrupt", period=2)
    repo.insert_watch_rule_run(
        rule_id=rule["id"],
        task_id="task-cur-corrupt",
        run_at="2026-12-21T00:00:00Z",
        status="running",
    )
    _install_fake_llm(monkeypatch, [_monitoring_payload_v2()])
    status, doc, _md = _run_task(runtime, "task-cur-corrupt")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["comparable"] is False
    assert metrics["baseline"] is True
    assert metrics["baseline_reason"] == "corrupt_report"
    assert metrics["threshold_met"] is False
    assert any("缺失或解析失败" in str(item.get("message")) for item in metrics["missing_thresholds"])
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["new_topics"]["items"] == []
    assert sections["rising_negative"]["items"] == []
    assert sections["platform_changes"]["items"] == []
    assert "不输出涨跌结论" in doc["summary"]
    # 当前期快照仍写入 metrics 供下期使用
    assert metrics["snapshot"]["task_id"] == "task-cur-corrupt"
    assert metrics["snapshot"]["topics"]

    # 上一期运行失败（无成功快照）
    runtime2 = make_runtime(tmp_path / "failed", sources=FIXTURE_SOURCES)
    repo2 = runtime2.repo
    rule2 = _create_monitoring_rule(repo2, rule_id="rule-failed")
    _create_monitoring_task(runtime2, "task-prev-failed", period=1)
    repo2.insert_watch_rule_run(
        rule_id=rule2["id"],
        task_id="task-prev-failed",
        run_at="2026-12-19T00:00:00Z",
        status="failed",
    )
    _create_monitoring_task(runtime2, "task-cur-failed", period=2)
    repo2.insert_watch_rule_run(
        rule_id=rule2["id"],
        task_id="task-cur-failed",
        run_at="2026-12-21T00:00:00Z",
        status="running",
    )
    _install_fake_llm(monkeypatch, [_monitoring_payload_v2()])
    status2, doc2, _md2 = _run_task(runtime2, "task-cur-failed")
    assert status2 == "partial_report"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["baseline"] is True
    assert metrics2["baseline_reason"] == "no_previous"
    assert any("上期成功快照" in str(item.get("message")) for item in metrics2["missing_thresholds"])

    # 非订阅任务（无规则关联）：仅输出基线统计
    runtime3 = make_runtime(tmp_path / "norule", sources=FIXTURE_SOURCES)
    _create_monitoring_task(runtime3, "task-norule", period=1)
    _install_fake_llm(monkeypatch, [_monitoring_payload_v1()])
    status3, doc3, _md3 = _run_task(runtime3, "task-norule")
    assert status3 == "partial_report"
    metrics3 = doc3["template_payload"]["metrics"]
    assert metrics3["baseline_reason"] == "no_rule"
    assert any("未关联订阅规则" in str(item.get("message")) for item in metrics3["missing_thresholds"])


def test_monitoring_insufficient_samples_partial_and_previous_insufficient(
    tmp_path, monkeypatch
) -> None:
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    repo = runtime.repo
    rule = _create_monitoring_rule(repo)
    _create_monitoring_task(runtime, "task-prev-ok", period=1)
    repo.insert_watch_rule_run(
        rule_id=rule["id"],
        task_id="task-prev-ok",
        run_at="2026-12-20T00:00:00Z",
        status="succeeded",
    )
    _install_fake_llm(monkeypatch, [_monitoring_payload_v1()])
    _run_task(runtime, "task-prev-ok")

    notes2, comments2 = _monitoring_corpus(2)
    _create_monitoring_task(
        runtime,
        "task-cur-small",
        period=2,
        notes=notes2[:3],
        comments=comments2[:2],
    )
    repo.insert_watch_rule_run(
        rule_id=rule["id"],
        task_id="task-cur-small",
        run_at="2026-12-21T00:00:00Z",
        status="running",
    )
    _install_fake_llm(monkeypatch, [_monitoring_payload_v2()])
    status, doc, markdown = _run_task(runtime, "task-cur-small")
    assert status == "partial_report"
    assert doc["status"] == "partial"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["threshold_met"] is False
    assert metrics["comparable"] is False
    assert metrics["baseline"] is False
    assert metrics["current_samples"] == 5
    assert metrics["previous_samples"] == 12
    assert any(
        "当前期有效样本数未达门槛" in str(item.get("message"))
        for item in metrics["missing_thresholds"]
    )
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["new_topics"]["items"] == []
    assert sections["rising_negative"]["items"] == []
    assert sections["platform_changes"]["items"] == []
    assert "不输出涨跌结论" in doc["summary"]
    assert "当前期有效样本数未达门槛" in markdown
    # 快照仍写入当前期
    assert metrics["snapshot"]["sample_count"] == 5

    # 上期样本不足：预置上期快照样本数 3
    runtime2 = make_runtime(tmp_path / "prev-small", sources=FIXTURE_SOURCES)
    repo2 = runtime2.repo
    rule2 = _create_monitoring_rule(repo2, rule_id="rule-prev-small")
    _create_monitoring_task(runtime2, "task-prev-small", period=1)
    repo2.insert_watch_rule_run(
        rule_id=rule2["id"],
        task_id="task-prev-small",
        run_at="2026-12-19T00:00:00Z",
        status="succeeded",
    )
    repo2.upsert_report(
        report_id="report-prev-small",
        task_id="task-prev-small",
        status="partial",
        markdown="# small",
        json_text=json.dumps(
            {
                "task_id": "task-prev-small",
                "template_id": "monitoring",
                "template_payload": {
                    "sections": [],
                    "metrics": {
                        "snapshot": {
                            "version": 1,
                            "task_id": "task-prev-small",
                            "sample_count": 3,
                            "notes": 3,
                            "comments": 0,
                            "platforms": ["xiaohongshu"],
                            "platform_sample_counts": {"xiaohongshu": 3},
                            "topics": [],
                        }
                    },
                },
            },
            ensure_ascii=False,
        ),
        file_path_md=str(tmp_path / "prev-small.md"),
        file_path_json=str(tmp_path / "prev-small.json"),
        created_at="2026-12-19T00:00:00Z",
        template_id="monitoring",
        template_version="1.0",
        template_params_json="{}",
    )
    _create_monitoring_task(runtime2, "task-cur-ok", period=2)
    repo2.insert_watch_rule_run(
        rule_id=rule2["id"],
        task_id="task-cur-ok",
        run_at="2026-12-21T00:00:00Z",
        status="running",
    )
    _install_fake_llm(monkeypatch, [_monitoring_payload_v2()])
    status2, doc2, _md2 = _run_task(runtime2, "task-cur-ok")
    assert status2 == "partial_report"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["comparable"] is False
    assert metrics2["current_samples"] == 12
    assert metrics2["previous_samples"] == 3
    assert any(
        "上期有效样本数未达门槛" in str(item.get("message"))
        for item in metrics2["missing_thresholds"]
    )
    sections2 = {section["key"]: section for section in doc2["template_payload"]["sections"]}
    assert sections2["new_topics"]["items"] == []


def test_monitoring_rule_fallback_when_llm_unavailable(tmp_path, monkeypatch) -> None:
    for env_name in ("DEEPSEEK_API_KEY", "MIMO_API_KEY", "MIMO_BASE_URL"):
        monkeypatch.delenv(env_name, raising=False)
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    _create_monitoring_task(runtime, "task-mon-fallback", period=2)
    status, doc, markdown = _run_task(runtime, "task-mon-fallback")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert metrics["fallback_entry_count"] > 0
    assert any("规则降级抽取" in item for item in doc["limitations"])
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["overview_changes"]["items"]
    snapshot = metrics["snapshot"]
    topic_keys = {row["key"] for row in snapshot["topics"]}
    assert "售后服务" in topic_keys
    assert "价格与性价比" in topic_keys
    # 规则降级的证据同样来自当前语料并通过校验
    notes2, comments2 = _monitoring_corpus(2)
    index2 = EvidenceIndex.from_corpus(notes2, comments2)
    for section in sections.values():
        for item in section["items"]:
            if item["evidence"]:
                validation = validate_evidence(item["evidence"], index2)
                assert validation.invalid_count == 0
    assert "规则降级" in markdown


def test_monitoring_report_page_share_and_exports(tmp_path, monkeypatch) -> None:
    runtime, _rule, _first, second = _setup_two_periods(tmp_path, monkeypatch)
    _status2, _doc2, _md2 = second
    app = create_app(runtime.settings)
    task_id = "task-mon-2"
    with TestClient(app) as client:
        page = client.get(f"/reports/{task_id}")
        assert page.status_code == 200
        html = page.text
        assert 'id="templateReportBody"' in html
        assert 'data-template-id="monitoring"' in html
        assert 'data-report-template="monitoring"' in html
        assert "舆情监控与异动预警" in html and "v1.0" in html
        assert "MONITORING ALERT REPORT" in html
        for heading in ("本期概览与变化", "新增主题", "负面上升主题", "平台分布变化"):
            assert heading in html, heading
        assert "新增主题「价格与性价比」" in html
        assert "负面主题「售后服务」" in html
        assert "平台变化：B站" in html
        assert "缺失平台" in html and "抖音" in html
        assert "data-evidence-toggle" in html
        assert 'data-feedback-verdict="useful"' in html
        assert 'data-feedback-verdict="useless"' in html
        assert "data-evidence-panel" in html
        assert "局限性与声明" in html
        assert "样本与来源" in html
        assert "平台分解" in html

        share = client.get(f"/reports/{task_id}/share")
        assert share.status_code == 200
        assert share.headers.get("x-robots-tag") == "noindex"
        assert "舆情监控与异动预警" in share.text
        assert "TEMPLATE REPORT" in share.text
        for heading in ("本期概览与变化", "新增主题", "负面上升主题", "平台分布变化"):
            assert f"<h2>{heading}</h2>" in share.text, heading
        assert "新增主题「价格与性价比」" in share.text

        md = client.get(f"/reports/{task_id}/download/md").text
        assert "# 某品牌 舆情监控与异动预警" in md
        assert "模板：舆情监控与异动预警 v1.0" in md
        for heading in ("本期概览与变化", "新增主题", "负面上升主题", "平台分布变化"):
            assert f"## {heading}" in md
        assert "新增主题「价格与性价比」" in md
        assert "频次变化" in md
        assert "负面样本" in md

        payload = json.loads(client.get(f"/reports/{task_id}/download/json").text)
        assert payload["template_id"] == "monitoring"
        assert payload["template_name"] == "舆情监控与异动预警"
        assert payload["template_version"] == "1.0"
        assert payload["prompt_version"] == "monitoring-2026.12-v1"
        assert payload["template_payload"]["metrics"]["snapshot"]["task_id"] == task_id
        assert {
            section["key"] for section in payload["template_payload"]["sections"]
        } == {"overview_changes", "new_topics", "rising_negative", "platform_changes"}

        csv_resp = client.get(f"/reports/{task_id}/download/csv")
        assert csv_resp.status_code == 200
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        assert rows[0][:4] == ["section", "item_type", "item_key", "title"]
        assert any(row[0] == "new_topics" and row[3] == "价格与性价比" for row in rows[1:])
        assert any(row[0] == "rising_negative" and row[3] == "售后服务" for row in rows[1:])
        assert any(row[0] == "platform_changes" for row in rows[1:])

        exported_html = client.get(f"/reports/{task_id}/download/html").text
        assert exported_html.startswith("<!DOCTYPE html>")
        assert "舆情监控与异动预警" in exported_html
        for heading in ("本期概览与变化", "新增主题", "负面上升主题", "平台分布变化"):
            assert f"<h2>{heading}</h2>" in exported_html
        assert "新增主题「价格与性价比」" in exported_html

        package = client.get(f"/reports/{task_id}/download/package")
        assert package.status_code == 200
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            names = set(archive.namelist())
            assert names == {"report.md", "report.json", "monitoring.csv", "report.html"}
            assert "舆情监控与异动预警" in archive.read("report.md").decode("utf-8")
            packaged = json.loads(archive.read("report.json").decode("utf-8"))
            assert packaged["template_id"] == "monitoring"

        # 报告中心模板筛选可按 monitoring 筛选
        reports_html = client.get("/reports", params={"template_id": "monitoring"}).text
        assert 'value="monitoring"' in reports_html
        assert "某品牌" in reports_html
