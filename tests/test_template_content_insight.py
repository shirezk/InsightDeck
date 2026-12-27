"""内容选题与爆款拆解（content_insight）测试：同平台互动、字幕缺失、结构抽取、门槛与降级。"""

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


def _content_corpus() -> tuple[list[Note], list[Comment]]:
    note_specs = [
        ("n1", "xiaohongshu", "人体工学椅避雷！别买这几款", "避雷劝退，踩雷了，不推荐", "note", None, 500, 100, 50),
        ("n2", "xiaohongshu", "人体工学椅避雷记录", "避雷，别买，踩雷了", "note", None, 10, 2, 1),
        ("n3", "xiaohongshu", "人体工学椅测评分享", "实测体验，用了三个月，推荐", "note", None, 300, 80, 30),
        ("n4", "xiaohongshu", "人体工学椅测评记录", "实测测评，体验不错，推荐", "note", None, 20, 5, 2),
        ("n5", "bilibili", "人体工学椅对比：哪款好", "对比两款，实测后更推荐这款", "video", None, 10000, 200, 100),
        ("n6", "bilibili", "人体工学椅对比视频", "对比测评，实测推荐", "video", "字幕内容：对比两款，实测后推荐", 50, 10, 5),
        ("n7", "xiaohongshu", "人体工学椅选购清单", "清单合集，整理了几款，推荐", "note", None, 80, 20, 10),
        ("n8", "xiaohongshu", "人体工学椅安装教程", "教程攻略，怎么安装，步骤简单，实测", "note", None, 60, 15, 8),
        ("n9", "bilibili", "人体工学椅避坑指南", "避坑防坑，实测体验", "video", "字幕：避坑防坑", 40, 8, 3),
        ("n10", "xiaohongshu", "人体工学椅价格讨论", "价格有点贵，性价比一般，多少钱", "note", None, 30, 6, 4),
        ("n11", "xiaohongshu", "人体工学椅真实体验", "使用了三个月，真实感受，推荐", "note", None, 25, 5, 2),
        ("n12", "zhihu", "人体工学椅怎么选？", "如何选择，教程攻略，对比", "answer", None, 5, 1, 1),
    ]
    notes = [
        Note(
            note_id=nid,
            source="demo",
            platform=platform,
            title=title,
            content=content,
            content_type=content_type,
            transcript=transcript,
            liked=liked,
            collected=collected,
            commented=commented,
            content_hash=f"h-{nid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for nid, platform, title, content, content_type, transcript, liked, collected, commented in note_specs
    ]
    comment_specs = [
        ("c1", "n1", "xiaohongshu", "这款适合小户型吗？", 20),
        ("c2", "n3", "xiaohongshu", "这款适合小户型吗？", 15),
        ("c3", "n8", "xiaohongshu", "怎么安装？需要工具吗？", 8),
        ("c4", "n8", "xiaohongshu", "怎么安装？步骤复杂吗？", 6),
        ("c5", "n5", "bilibili", "哪个更适合久坐？", 12),
    ]
    comments = [
        Comment(
            comment_id=cid,
            note_id=nid,
            source="demo",
            platform=platform,
            content=content,
            like_count=like_count,
            content_hash=f"hc-{cid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for cid, nid, platform, content, like_count in comment_specs
    ]
    return notes, comments


def _ev(item_type: str, platform: str, item_id: str, quote: str) -> dict:
    return {"type": item_type, "platform": platform, "id": item_id, "quote": quote}


def _content_payload() -> dict:
    return {
        "chunk_id": "chunk-01",
        "items": [
            {
                "angle": "避雷劝退",
                "title_pattern": "避雷",
                "structure": {
                    "opening": "疑问式开头",
                    "comparison_object": "",
                    "verification": "实际使用体验",
                    "conclusion": "避雷/不推荐",
                },
                "interaction_note": "同平台内互动较高",
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "人体工学椅避雷！别买这几款"),
                    _ev("note", "xiaohongshu", "n2", "人体工学椅避雷记录"),
                ],
            },
            {
                "angle": "真实测评参考",
                "title_pattern": "测评",
                "structure": {
                    "opening": "陈述式开头",
                    "comparison_object": "一款产品",
                    "verification": "长期使用实测",
                    "conclusion": "推荐倾向",
                },
                "evidence": [
                    _ev("note", "xiaohongshu", "n3", "人体工学椅测评分享"),
                    _ev("note", "xiaohongshu", "n4", "人体工学椅测评记录"),
                ],
            },
            {
                "angle": "多款对比选购",
                "title_pattern": "对比",
                "structure": {
                    "opening": "陈述式开头",
                    "comparison_object": "两款产品",
                    "verification": "实测对比",
                    "conclusion": "推荐倾向",
                },
                "evidence": [
                    _ev("note", "bilibili", "n5", "人体工学椅对比：哪款好"),
                    _ev("note", "bilibili", "n6", "人体工学椅对比视频"),
                ],
            },
            {
                "angle": "单条观察角度",
                "title_pattern": "清单",
                "structure": {
                    "opening": "陈述式开头",
                    "comparison_object": "",
                    "verification": "要点整理",
                    "conclusion": "中性分享",
                },
                "evidence": [_ev("note", "xiaohongshu", "n7", "人体工学椅选购清单")],
            },
            {
                "angle": "伪造角度",
                "title_pattern": "避雷",
                "evidence": [_ev("comment", "xiaohongshu", "ghost", "根本不存在的评论")],
            },
            {
                "angle": "引文不匹配角度",
                "title_pattern": "测评",
                "evidence": [_ev("note", "xiaohongshu", "n1", "完全错误的引文")],
            },
            "broken-item",
        ],
        "comment_questions": [
            {
                "question": "这款适合小户型吗？",
                "evidence": [
                    _ev("comment", "xiaohongshu", "c1", "这款适合小户型吗？"),
                    _ev("comment", "xiaohongshu", "c2", "这款适合小户型吗？"),
                ],
            },
            {
                "question": "怎么安装？需要工具吗？",
                "evidence": [_ev("comment", "xiaohongshu", "c3", "怎么安装？需要工具吗？")],
            },
            {
                "question": "伪造问题？",
                "evidence": [_ev("comment", "xiaohongshu", "c3", "完全错误的引文")],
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


def _create_content_task(
    tmp_path: Path,
    *,
    task_id: str = "task-content",
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
    params: dict | None = None,
):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    corpus_notes, corpus_comments = _content_corpus()
    notes = notes if notes is not None else corpus_notes
    comments = comments if comments is not None else corpus_comments
    template_params: dict = {
        "content_types": ["图文", "视频", "测评", "不存在类型"],
        "focus": "小户型",
        **(params or {}),
    }
    request = CollectRequest(
        keyword="人体工学椅",
        template_id="content_insight",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword="人体工学椅",
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="content_insight",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes, comments)
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request


def _run_content(runtime, task_id: str = "task-content") -> tuple[str, dict]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"])


def test_content_insight_extraction_same_platform_interaction_and_tags(
    tmp_path, monkeypatch
) -> None:
    holder = _install_fake_llm(monkeypatch, [_content_payload()])
    runtime, _request = _create_content_task(tmp_path)
    status, doc = _run_content(runtime)

    assert status == "report_ready"
    assert doc["template_id"] == "content_insight"
    assert doc["template_name"] == "内容选题与爆款拆解"
    assert doc["status"] == "complete"
    assert doc["prompt_version"] == "content_insight-2026.12-v1"
    assert holder["client"].kwargs["template_id"] == "content_insight"
    assert holder["client"].kwargs["prompt_version"] == "content_insight-2026.12-v1"
    prompt = holder["client"].calls[0]["system"]
    assert "同平台" in prompt and "不得把不同平台互动相加" in prompt
    assert "小红书" in prompt and "B站" in prompt

    payload = doc["template_payload"]
    sections = {section["key"]: section for section in payload["sections"]}
    assert list(sections) == [
        "angles",
        "title_patterns",
        "structures",
        "comment_questions",
        "platform_notes",
    ]
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["missing_thresholds"] == []
    assert metrics["cross_platform_raw_interaction_summed"] is False
    assert metrics["interaction_comparison_scope"] == "same_platform_only"
    assert metrics["missing_transcript_notes"] == 1
    assert metrics["missing_transcript_note_ids"] == ["n5"]
    assert metrics["invalid_evidence_count"] == 3
    assert metrics["dropped_items"] >= 3
    assert metrics["fallback_used"] is False
    assert metrics["matched_content_types"] == ["图文", "视频", "测评"]
    assert metrics["unmatched_content_types"] == ["不存在类型"]

    angle_items = {item["title"]: item for item in sections["angles"]["items"]}
    assert angle_items["避雷劝退"]["payload"]["in_main_rank"] is True
    assert angle_items["避雷劝退"]["frequency"] == 2
    assert angle_items["多款对比选购"]["payload"]["in_main_rank"] is True
    assert angle_items["单条观察角度"]["payload"]["observation"] is True
    assert "样本观察" in angle_items["单条观察角度"]["summary"]
    # 同平台互动：避雷角度只含小红书互动，多款对比只含 B 站互动，不跨平台相加
    xhs_interaction = angle_items["避雷劝退"]["payload"]["interaction_by_platform"]
    bili_interaction = angle_items["多款对比选购"]["payload"]["interaction_by_platform"]
    assert set(xhs_interaction) == {"xiaohongshu"}
    assert set(bili_interaction) == {"bilibili"}
    assert xhs_interaction["xiaohongshu"]["avg_liked"] == 255.0
    assert xhs_interaction["xiaohongshu"]["avg_collected"] == 51.0
    assert xhs_interaction["xiaohongshu"]["avg_commented"] == 25.5
    assert bili_interaction["bilibili"]["avg_liked"] == 5025.0
    assert "total_engagement" not in angle_items["避雷劝退"]["payload"]
    # 平台内排序只在本平台内计算
    assert metrics["platform_rankings"]["xiaohongshu"][0]["note_id"] == "n1"
    assert metrics["platform_rankings"]["bilibili"][0]["note_id"] == "n5"
    assert metrics["platform_rankings"]["xiaohongshu"][0]["rank"] == 1

    pattern_items = {item["title"]: item for item in sections["title_patterns"]["items"]}
    assert pattern_items["避雷"]["frequency"] == 2
    assert pattern_items["避雷"]["payload"]["in_main_rank"] is True
    assert pattern_items["对比"]["payload"]["in_main_rank"] is True
    assert pattern_items["清单"]["payload"]["observation"] is True
    for item in sections["title_patterns"]["items"]:
        for example in item["payload"].get("title_examples") or []:
            assert len(example) <= 30

    structure_items = sections["structures"]["items"]
    assert structure_items
    assert any(
        item["payload"]["structure"]["opening"] == "疑问式开头"
        and item["payload"]["structure"]["conclusion"] == "避雷/不推荐"
        for item in structure_items
    )
    assert all(item["evidence"] for item in structure_items)

    question_items = {item["title"]: item for item in sections["comment_questions"]["items"]}
    assert question_items["这款适合小户型吗？"]["payload"]["in_main_rank"] is True
    assert question_items["这款适合小户型吗？"]["frequency"] == 2
    assert question_items["怎么安装？需要工具吗？"]["payload"]["observation"] is True

    platform_items = {item["payload"]["platform"]: item for item in sections["platform_notes"]["items"]}
    assert {"xiaohongshu", "bilibili", "zhihu"} <= set(platform_items)
    assert platform_items["bilibili"]["payload"]["missing_transcript_count"] == 1
    assert "测评" in platform_items["xiaohongshu"]["payload"]["top_title_patterns"]
    assert platform_items["xiaohongshu"]["payload"]["top_notes"][0]["note_id"] == "n1"
    assert "不跨平台相加" in platform_items["xiaohongshu"]["payload"]["interaction_summary"]
    assert platform_items["zhihu"]["payload"]["observation"] is True

    # 证据全部可回溯到真实语料
    notes, comments = _content_corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    all_items = [item for section in sections.values() for item in section["items"]]
    for item in all_items:
        assert item["evidence"], item["title"]
        validation = validate_evidence(item["evidence"], index)
        assert validation.invalid_count == 0
        assert len(validation.kept) == len(item["evidence"])

    serialized = json.dumps(doc, ensure_ascii=False)
    assert "伪造角度" not in serialized
    assert "根本不存在的评论" not in serialized
    assert "完全错误的引文" not in serialized
    assert any("同平台内比较" in item and "不跨平台相加" in item for item in doc["limitations"])
    assert any("缺少字幕" in item and "1 篇" in item for item in doc["limitations"])
    assert any("不复制原文长段文案" in item for item in doc["limitations"])
    assert any("不存在类型" in item for item in doc["limitations"])

    warnings = collect_report_warnings(doc)
    assert any("同平台内比较" in warning for warning in warnings)
    assert any("缺少字幕" in warning for warning in warnings)
    assert any("不存在类型" in warning for warning in warnings)
    assert not any("集中雷点" in warning for warning in warnings)

    tags = runtime.repo.list_corpus_tags("task-content", template_id="content_insight")
    tag_types = {row["tag_type"] for row in tags}
    assert {"angle", "title_pattern", "structure", "comment_question", "platform"} <= tag_types
    tag_pairs = {(row["tag_type"], row["tag_value"]) for row in tags}
    assert ("angle", "避雷劝退") in tag_pairs
    assert ("title_pattern", "避雷") in tag_pairs
    assert ("platform", "小红书") in tag_pairs
    assert ("platform", "B站") in tag_pairs
    assert ("comment_question", "这款适合小户型吗？") in tag_pairs

    findings = runtime.repo.list_report_findings("task-content", template_id="content_insight")
    assert findings
    assert {row["section_key"] for row in findings} == set(sections)
    markdown = runtime.repo.get_report("task-content")["markdown"]
    for heading in ("选题角度", "标题模式", "内容结构", "评论区问题", "平台差异"):
        assert f"## {heading}" in markdown
    assert "同平台互动" in markdown
    assert "内容结构" in markdown


def test_content_insight_note_threshold_partial(tmp_path, monkeypatch) -> None:
    notes, comments = _content_corpus()
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "angle": "避雷劝退",
                "title_pattern": "避雷",
                "structure": {
                    "opening": "疑问式开头",
                    "comparison_object": "",
                    "verification": "实际使用体验",
                    "conclusion": "避雷/不推荐",
                },
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "人体工学椅避雷！别买这几款"),
                    _ev("note", "xiaohongshu", "n2", "人体工学椅避雷记录"),
                ],
            }
        ],
        "comment_questions": [
            {
                "question": "这款适合小户型吗？",
                "evidence": [
                    _ev("comment", "xiaohongshu", "c1", "这款适合小户型吗？"),
                    _ev("comment", "xiaohongshu", "c2", "这款适合小户型吗？"),
                ],
            }
        ],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_content_task(
        tmp_path,
        task_id="task-content-partial",
        notes=notes[:3],
        comments=comments[:2],
    )
    status, doc = _run_content(runtime, "task-content-partial")
    assert status == "partial_report"
    assert doc["status"] == "partial"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["threshold_met"] is False
    missing = [item["message"] for item in metrics["missing_thresholds"]]
    assert any("有效笔记数未达门槛" in message for message in missing)
    items = [
        item
        for section in doc["template_payload"]["sections"]
        for item in section["items"]
    ]
    assert items
    assert all(item["payload"]["observation"] is True for item in items)
    assert all(item["payload"]["in_main_rank"] is False for item in items)
    assert "样本量未达到内容选题门槛" in doc["summary"]
    markdown = runtime.repo.get_report("task-content-partial")["markdown"]
    assert "样本观察" in markdown
    assert "有效笔记数未达门槛" in markdown


def test_content_insight_invalid_llm_and_no_key_rule_fallback(tmp_path, monkeypatch) -> None:
    from xhs_insight.llm.client import LLMOutputError

    _install_fake_llm(monkeypatch, [LLMOutputError("bad json", raw_text="{")])
    runtime, _request = _create_content_task(tmp_path, task_id="task-content-invalid")
    status, doc = _run_content(runtime, "task-content-invalid")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert metrics["fallback_entry_count"] > 0
    assert any("规则降级抽取" in item for item in doc["limitations"])
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["angles"]["items"]
    assert sections["title_patterns"]["items"]
    assert sections["structures"]["items"]
    assert sections["comment_questions"]["items"]
    assert sections["platform_notes"]["items"]
    notes, comments = _content_corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    all_items = [item for section in sections.values() for item in section["items"]]
    for item in all_items:
        assert item["evidence"]
        validation = validate_evidence(item["evidence"], index)
        assert len(validation.kept) == len(item["evidence"])
        assert validation.invalid_count == 0

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime2, _request2 = _create_content_task(
        tmp_path / "no-key", task_id="task-content-nokey"
    )
    status2, doc2 = _run_content(runtime2, "task-content-nokey")
    assert status2 == "partial_report"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["fallback_used"] is True
    assert metrics2["fallback_entry_count"] > 0
    sections2 = {section["key"]: section for section in doc2["template_payload"]["sections"]}
    assert sections2["angles"]["items"]
    assert sections2["comment_questions"]["items"]
    all_items2 = [item for section in sections2.values() for item in section["items"]]
    assert all(item["evidence"] for item in all_items2)
    for item in all_items2:
        validation = validate_evidence(item["evidence"], index)
        assert validation.invalid_count == 0
    assert runtime2.repo.list_corpus_tags(
        "task-content-nokey", template_id="content_insight"
    )


def test_content_insight_build_report_rebuilds_from_findings(tmp_path, monkeypatch) -> None:
    _install_fake_llm(monkeypatch, [_content_payload()])
    runtime, _request = _create_content_task(tmp_path, task_id="task-content-rebuild")
    status, doc = _run_content(runtime, "task-content-rebuild")
    assert status == "report_ready"
    runtime.orchestrator._template_results.pop("task-content-rebuild", None)
    assert (
        asyncio.run(runtime.orchestrator.report_task("task-content-rebuild"))
        == "report_ready"
    )
    rebuilt = json.loads(runtime.repo.get_report("task-content-rebuild")["json"])
    sections = {section["key"]: section for section in rebuilt["template_payload"]["sections"]}
    assert list(sections) == [
        "angles",
        "title_patterns",
        "structures",
        "comment_questions",
        "platform_notes",
    ]
    assert sections["angles"]["items"]
    assert sections["title_patterns"]["items"]
    assert sections["comment_questions"]["items"]
    assert "同平台" in rebuilt["summary"]
