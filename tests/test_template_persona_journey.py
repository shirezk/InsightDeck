"""用户画像与购买路径（persona_journey）测试：敏感属性过滤、单画像观察、笔记门槛、降级与报告。"""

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


def _persona_corpus() -> tuple[list[Note], list[Comment]]:
    note_specs = [
        (
            "n1",
            "xiaohongshu",
            "学生党宿舍人体工学椅",
            "学生党宿舍用，预算有限，看重性价比，希望坐着舒服",
        ),
        (
            "n2",
            "xiaohongshu",
            "上班族办公久坐记录",
            "上班族办公久坐，之前用过旧椅子，这次换了这款，最看重腰托和价格",
        ),
        (
            "n3",
            "bilibili",
            "小户型居家体验",
            "小户型放在卧室，担心占地方，看了测评说质量不错，价格有点贵",
        ),
        (
            "n4",
            "xiaohongshu",
            "送礼记录",
            "准备送给爸妈当礼物，希望实用，预算一千左右",
        ),
        (
            "n5",
            "bilibili",
            "学生宿舍对比",
            "学生宿舍用，对比了其他品牌，最后买了这款平替",
        ),
        (
            "n6",
            "xiaohongshu",
            "办公午休体验",
            "办公室午休用，腰疼缓解不少，很舒服",
        ),
        (
            "n7",
            "xiaohongshu",
            "新手选购",
            "新手第一次买，主要看品牌口碑和售后保修，担心安装麻烦",
        ),
        (
            "n8",
            "bilibili",
            "通勤使用",
            "每天通勤地铁上用，之前买过便宜的容易坏，这次想买个耐用的",
        ),
        (
            "n9",
            "xiaohongshu",
            "居家学习",
            "在卧室学习用，预算不高，看了实拍测评，觉得颜值也重要",
        ),
        (
            "n10",
            "bilibili",
            "送礼预算",
            "送礼给朋友，纠结要不要买贵一点的，担心不值",
        ),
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
        ("c1", "n1", "xiaohongshu", "学生党用着不错，性价比高"),
        ("c2", "n2", "xiaohongshu", "上班族久坐确实需要腰托"),
        ("c3", "n3", "bilibili", "小户型真的要注意尺寸"),
        ("c4", "n7", "xiaohongshu", "新手建议先看售后保修"),
        ("c5", "n9", "xiaohongshu", "卧室学习用很合适"),
        ("c6", "n10", "bilibili", "送礼还是买实用一点好"),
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


def _persona_payload() -> dict:
    return {
        "chunk_id": "chunk-01",
        "items": [
            {
                "entity_type": "persona",
                "label": "上班族",
                "persona": "上班族",
                "scenario": "办公久坐",
                "detail": "25岁女性，月薪过万，办公久坐人群",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "上班族办公久坐"),
                    _ev("comment", "xiaohongshu", "c2", "上班族久坐确实需要腰托"),
                ],
            },
            {
                "entity_type": "persona",
                "label": "25岁女性月薪过万",
                "persona": "25岁女性月薪过万",
                "scenario": "居家/小户型",
                "detail": "小户型租房人群",
                "evidence": [
                    _ev("note", "bilibili", "n3", "小户型放在卧室"),
                    _ev("comment", "bilibili", "c3", "小户型真的要注意尺寸"),
                ],
            },
            {
                "entity_type": "persona",
                "label": "新手",
                "persona": "新手",
                "scenario": "",
                "detail": "第一次选购的新手",
                "evidence": [
                    _ev("note", "xiaohongshu", "n7", "新手第一次买"),
                ],
            },
            {
                "entity_type": "scenario",
                "label": "办公久坐",
                "persona": "上班族",
                "scenario": "办公久坐",
                "detail": "办公与午休场景",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "办公久坐"),
                    _ev("note", "xiaohongshu", "n6", "办公室午休用"),
                    _ev("comment", "xiaohongshu", "c2", "上班族久坐确实需要腰托"),
                ],
            },
            {
                "entity_type": "scenario",
                "label": "居家/小户型",
                "persona": "",
                "scenario": "居家/小户型",
                "detail": "小户型卧室使用",
                "evidence": [
                    _ev("note", "bilibili", "n3", "小户型放在卧室"),
                    _ev("comment", "bilibili", "c3", "小户型真的要注意尺寸"),
                ],
            },
            {
                "entity_type": "scenario",
                "label": "通勤出行",
                "persona": "",
                "scenario": "通勤出行",
                "detail": "通勤地铁使用",
                "evidence": [
                    _ev("note", "bilibili", "n8", "每天通勤地铁上用"),
                ],
            },
            {
                "entity_type": "motivation",
                "label": "改善体验与健康",
                "persona": "",
                "scenario": "办公久坐",
                "detail": "希望缓解腰疼、坐得舒服",
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "希望坐着舒服"),
                    _ev("note", "xiaohongshu", "n6", "腰疼缓解不少，很舒服"),
                ],
            },
            {
                "entity_type": "decision_factor",
                "label": "价格与预算",
                "persona": "",
                "scenario": "",
                "detail": "预算和性价比是主要考虑",
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "预算有限，看重性价比"),
                    _ev("note", "xiaohongshu", "n2", "最看重腰托和价格"),
                    _ev("note", "xiaohongshu", "n4", "预算一千左右"),
                ],
            },
            {
                "entity_type": "decision_factor",
                "label": "售后与保修",
                "persona": "新手",
                "scenario": "",
                "detail": "关注售后保修",
                "evidence": [
                    _ev("note", "xiaohongshu", "n7", "主要看品牌口碑和售后保修"),
                    _ev("comment", "xiaohongshu", "c4", "新手建议先看售后保修"),
                ],
            },
            {
                "entity_type": "alternative",
                "label": "原有替代/旧款",
                "persona": "",
                "scenario": "",
                "detail": "之前用过旧椅或便宜款",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "之前用过旧椅子"),
                    _ev("note", "bilibili", "n8", "之前买过便宜的容易坏"),
                ],
            },
            {
                "entity_type": "barrier",
                "label": "价格门槛",
                "persona": "",
                "scenario": "",
                "detail": "价格偏贵或担心不值",
                "evidence": [
                    _ev("note", "bilibili", "n3", "价格有点贵"),
                    _ev("note", "bilibili", "n10", "担心不值"),
                ],
            },
            {
                "entity_type": "barrier",
                "label": "使用门槛",
                "persona": "新手",
                "scenario": "",
                "detail": "担心安装麻烦",
                "evidence": [
                    _ev("note", "xiaohongshu", "n7", "担心安装麻烦"),
                ],
            },
            {
                "entity_type": "persona",
                "label": "伪造画像",
                "detail": "不应出现",
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "完全不存在的引文"),
                    _ev("comment", "xiaohongshu", "ghost", "不存在的评论"),
                ],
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


def _create_persona_task(
    tmp_path: Path,
    *,
    task_id: str = "task-persona",
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
    params: dict | None = None,
):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    corpus_notes, corpus_comments = _persona_corpus()
    notes = notes if notes is not None else corpus_notes
    comments = comments if comments is not None else corpus_comments
    template_params: dict = {
        "category": "人体工学椅",
        "scenarios": ["办公久坐", "小户型", "不存在的场景"],
        **(params or {}),
    }
    request = CollectRequest(
        keyword="人体工学椅",
        template_id="persona_journey",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword="人体工学椅",
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="persona_journey",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes, comments)
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request


def _run_persona(runtime, task_id: str = "task-persona") -> tuple[str, dict]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"])


def test_persona_journey_sensitive_filter_observation_and_tags(tmp_path, monkeypatch) -> None:
    holder = _install_fake_llm(monkeypatch, [_persona_payload()])
    runtime, _request = _create_persona_task(tmp_path)
    status, doc = _run_persona(runtime)

    assert status == "report_ready"
    assert doc["template_id"] == "persona_journey"
    assert doc["template_name"] == "用户画像与购买路径"
    assert doc["status"] == "complete"
    assert doc["prompt_version"] == "persona_journey-2026.12-v1"
    assert doc["template_params"]["category"] == "人体工学椅"
    assert holder["client"].kwargs["template_id"] == "persona_journey"
    assert holder["client"].kwargs["prompt_version"] == "persona_journey-2026.12-v1"
    prompt = holder["client"].calls[0]["system"]
    assert "年龄" in prompt and "性别" in prompt and "收入" in prompt
    assert "未标注人群" in prompt

    payload = doc["template_payload"]
    sections = {section["key"]: section for section in payload["sections"]}
    assert list(sections) == [
        "personas",
        "scenarios",
        "motivations",
        "decision_factors",
        "alternatives",
        "barriers",
    ]
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["missing_thresholds"] == []
    assert metrics["invalid_evidence_count"] == 2
    assert metrics["dropped_items"] >= 2
    assert metrics["sensitive_filtered_count"] >= 2
    assert metrics["unspecified_persona_count"] == 1
    assert metrics["no_personas"] is False
    assert metrics["fallback_used"] is False
    assert metrics["matched_scenarios"] == ["办公久坐", "小户型"]
    assert metrics["unmatched_scenarios"] == ["不存在的场景"]

    persona_items = {item["title"]: item for item in sections["personas"]["items"]}
    assert set(persona_items) == {"上班族", "未标注人群", "新手"}
    office = persona_items["上班族"]
    assert office["payload"]["in_main_rank"] is True
    assert office["payload"]["declared_identity"] is True
    assert office["frequency"] == 2
    # 原文未出现的人口属性被移除，但原文出现的“办公久坐”保留
    assert "办公久坐人群" in office["payload"]["detail"]
    assert "25岁" not in office["payload"]["detail"]
    unspecified = persona_items["未标注人群"]
    assert unspecified["payload"]["unspecified"] is True
    assert unspecified["payload"]["declared_identity"] is False
    assert unspecified["payload"]["in_main_rank"] is True
    assert unspecified["frequency"] == 2
    newbie = persona_items["新手"]
    assert newbie["payload"]["in_main_rank"] is False
    assert newbie["payload"]["observation"] is True
    assert "样本观察" in newbie["tags"]
    assert "观察" in newbie["summary"]
    for item in sections["personas"]["items"]:
        assert not ({"age", "gender", "income"} & set(item["payload"]))
        assert item["evidence"]

    # 敏感推断不得出现在报告 JSON / Markdown / 摘要中
    serialized = json.dumps(doc, ensure_ascii=False)
    for forbidden in ("25岁", "女性", "月薪", "年龄", "性别", "收入", "宝妈"):
        assert forbidden not in serialized, forbidden
    markdown = runtime.repo.get_report("task-persona")["markdown"]
    for forbidden in ("25岁", "女性", "月薪", "年龄", "性别", "收入"):
        assert forbidden not in markdown, forbidden
    assert "未标注人群" in doc["summary"]
    assert any("未标注人群" in item and "人口属性" in item for item in doc["limitations"])
    assert any("不存在的场景" in item for item in doc["limitations"])
    warnings = collect_report_warnings(doc)
    assert any("已过滤" in warning for warning in warnings)
    assert any("不存在的场景" in warning for warning in warnings)
    assert not any("集中雷点" in warning for warning in warnings)

    # 其他 section 的主排行与观察条目
    scenario_items = {item["title"]: item for item in sections["scenarios"]["items"]}
    assert scenario_items["办公久坐"]["payload"]["in_main_rank"] is True
    assert scenario_items["居家/小户型"]["payload"]["in_main_rank"] is True
    assert scenario_items["通勤出行"]["payload"]["observation"] is True
    motivation_titles = {item["title"] for item in sections["motivations"]["items"]}
    assert "改善体验与健康" in motivation_titles
    decision = {item["title"]: item for item in sections["decision_factors"]["items"]}
    assert decision["价格与预算"]["payload"]["in_main_rank"] is True
    assert decision["售后与保修"]["payload"]["in_main_rank"] is True
    assert any(item["title"] == "原有替代/旧款" for item in sections["alternatives"]["items"])
    barrier = {item["title"]: item for item in sections["barriers"]["items"]}
    assert barrier["价格门槛"]["payload"]["in_main_rank"] is True
    assert barrier["使用门槛"]["payload"]["observation"] is True

    # 标签映射
    tags = runtime.repo.list_corpus_tags("task-persona", template_id="persona_journey")
    tag_types = {row["tag_type"] for row in tags}
    assert {
        "persona",
        "scenario",
        "motivation",
        "decision_factor",
        "alternative",
        "barrier",
    } <= tag_types
    tag_pairs = {(row["tag_type"], row["tag_value"]) for row in tags}
    assert ("persona", "上班族") in tag_pairs
    assert ("persona", "未标注人群") in tag_pairs
    assert ("scenario", "办公久坐") in tag_pairs
    assert ("decision_factor", "价格与预算") in tag_pairs

    findings = runtime.repo.list_report_findings(
        "task-persona", template_id="persona_journey"
    )
    assert findings
    assert {row["section_key"] for row in findings} == set(sections)
    for heading in ("人群画像", "使用场景", "购买动机", "决策因素", "替代方案", "主要障碍"):
        assert heading in markdown
    assert "伪造画像" not in serialized
    assert "完全不存在的引文" not in serialized


def test_persona_journey_note_threshold_partial(tmp_path, monkeypatch) -> None:
    notes, _comments = _persona_corpus()
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "entity_type": "persona",
                "label": "上班族",
                "persona": "上班族",
                "scenario": "办公久坐",
                "detail": "办公久坐人群",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "上班族办公久坐"),
                ],
            },
            {
                "entity_type": "scenario",
                "label": "办公久坐",
                "persona": "上班族",
                "scenario": "办公久坐",
                "detail": "办公久坐",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "办公久坐"),
                ],
            },
        ],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_persona_task(
        tmp_path,
        task_id="task-persona-partial",
        notes=notes[:3],
        comments=[],
    )
    status, doc = _run_persona(runtime, "task-persona-partial")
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
    assert "样本量未达到用户画像与购买路径门槛" in doc["summary"]
    markdown = runtime.repo.get_report("task-persona-partial")["markdown"]
    assert "样本观察" in markdown
    assert "有效笔记数未达门槛" in markdown


def test_persona_journey_invalid_llm_and_no_key_rule_fallback(tmp_path, monkeypatch) -> None:
    from xhs_insight.llm.client import LLMOutputError

    _install_fake_llm(monkeypatch, [LLMOutputError("bad json", raw_text="{")])
    runtime, _request = _create_persona_task(tmp_path, task_id="task-persona-invalid")
    status, doc = _run_persona(runtime, "task-persona-invalid")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert any("规则降级抽取" in item for item in doc["limitations"])
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["personas"]["items"]

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime2, _request2 = _create_persona_task(
        tmp_path / "no-key", task_id="task-persona-nokey"
    )
    status2, doc2 = _run_persona(runtime2, "task-persona-nokey")
    assert status2 == "partial_report"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["fallback_used"] is True
    assert metrics2["fallback_entry_count"] > 0
    sections2 = {section["key"]: section for section in doc2["template_payload"]["sections"]}
    all_items = [item for section in sections2.values() for item in section["items"]]
    assert all_items
    assert all(item["evidence"] for item in all_items)
    # 无明确身份词的样本归为未标注人群，且不出现原文未提供的人口属性
    assert any(
        item["title"] == "未标注人群" for item in sections2["personas"]["items"]
    )
    serialized = json.dumps(doc2, ensure_ascii=False)
    for forbidden in ("25岁", "女性", "月薪", "年龄", "性别", "收入"):
        assert forbidden not in serialized, forbidden
    for item in all_items:
        assert not ({"age", "gender", "income"} & set(item["payload"]))
    notes, comments = _persona_corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    for item in all_items:
        result = validate_evidence(item["evidence"], index)
        assert len(result.kept) == len(item["evidence"])
        assert result.invalid_count == 0
    assert runtime2.repo.list_corpus_tags(
        "task-persona-nokey", template_id="persona_journey"
    )


def test_persona_journey_build_report_rebuilds_from_findings(tmp_path, monkeypatch) -> None:
    _install_fake_llm(monkeypatch, [_persona_payload()])
    runtime, _request = _create_persona_task(tmp_path, task_id="task-persona-rebuild")
    status, doc = _run_persona(runtime, "task-persona-rebuild")
    assert status == "report_ready"
    runtime.orchestrator._template_results.pop("task-persona-rebuild", None)
    assert (
        asyncio.run(runtime.orchestrator.report_task("task-persona-rebuild"))
        == "report_ready"
    )
    rebuilt = json.loads(runtime.repo.get_report("task-persona-rebuild")["json"])
    sections = {section["key"]: section for section in rebuilt["template_payload"]["sections"]}
    assert set(sections) == {
        "personas",
        "scenarios",
        "motivations",
        "decision_factors",
        "alternatives",
        "barriers",
    }
    assert sections["personas"]["items"]
    assert sections["decision_factors"]["items"]
