"""选购对比模板（buying_compare）测试：对象匹配、维度门槛、跨平台口径、场景与降级。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from tests.conftest import FIXTURE_SOURCES, make_runtime
from xhs_insight.llm import client as llm_client_module
from xhs_insight.models import CollectRequest, Comment, Note


def _compare_corpus() -> tuple[list[Note], list[Comment]]:
    note_specs = [
        ("n1", "xiaohongshu", "品牌A 洗地机使用体验", "清洁力强，性价比高，适合小户型", 999999),
        ("n2", "xiaohongshu", "品牌A 洗地机", "安装简单，操作方便，价格1999元，小户型很合适", 120),
        ("n3", "bilibili", "品牌A 洗地机测评", "续航一般，噪音偏大，做工扎实", 888888),
        ("n4", "bilibili", "品牌A 洗地机", "售后客服响应慢，价格偏贵", 30),
        ("n5", "xiaohongshu", "品牌B 洗地机使用体验", "吸力一般，但价格便宜，适合小户型", 777777),
        ("n6", "xiaohongshu", "品牌B 洗地机", "安装麻烦，说明书复杂，水箱容量大", 80),
        ("n7", "bilibili", "品牌B 洗地机测评", "质量一般，噪音大，售后保修短", 666666),
        ("n8", "bilibili", "品牌B 洗地机", "外观好看，价格1299元，适合小户型日常清洁", 40),
        ("n9", "xiaohongshu", "其他记录一", "没有提到目标对象的通用内容一", 10),
        ("n10", "xiaohongshu", "其他记录二", "没有提到目标对象的通用内容二", 10),
        ("n11", "bilibili", "其他记录三", "没有提到目标对象的通用内容三", 10),
        ("n12", "bilibili", "其他记录四", "没有提到目标对象的通用内容四", 10),
    ]
    notes = [
        Note(
            note_id=nid,
            source="demo",
            platform=platform,
            title=title,
            content=content,
            liked=liked,
            content_hash=f"h-{nid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for nid, platform, title, content, liked in note_specs
    ]
    comment_specs = [
        ("c1", "n1", "xiaohongshu", "品牌A清洁力确实强，小户型够用"),
        ("c2", "n2", "xiaohongshu", "品牌A安装简单，价格1999元有点贵"),
        ("c3", "n3", "bilibili", "品牌A噪音偏大，续航也一般"),
        ("c4", "n4", "bilibili", "品牌A售后客服回复慢"),
        ("c5", "n5", "xiaohongshu", "品牌B价格便宜，小户型用着还行"),
        ("c6", "n6", "xiaohongshu", "品牌B安装麻烦，说明书写得复杂"),
        ("c7", "n7", "bilibili", "品牌B噪音大，质量一般"),
        ("c8", "n8", "bilibili", "品牌B外观好看，价格1299元"),
        ("c9", "n1", "xiaohongshu", "品牌A小户型清洁很方便，推荐"),
        ("c10", "n5", "xiaohongshu", "品牌B小户型也够用，就是吸力一般"),
        ("c11", "n2", "xiaohongshu", "品牌A用了一周，整体满意"),
        ("c12", "n6", "xiaohongshu", "品牌B客服态度一般"),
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


def _compare_payload() -> dict:
    return {
        "chunk_id": "chunk-01",
        "items": [
            {
                "target": "品牌A",
                "dimension": "产品特性",
                "sentiment": "positive",
                "summary": "清洁力强，适合小户型",
                "scenario": "小户型",
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "清洁力强，性价比高，适合小户型"),
                    _ev("comment", "xiaohongshu", "c1", "品牌A清洁力确实强，小户型够用"),
                    _ev("comment", "xiaohongshu", "c9", "品牌A小户型清洁很方便，推荐"),
                ],
            },
            {
                "target": "品牌A",
                "dimension": "价格",
                "sentiment": "mixed",
                "summary": "价格1999元，部分用户觉得偏贵",
                "price_text": "1999元",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "价格1999元"),
                    _ev("comment", "xiaohongshu", "c2", "价格1999元有点贵"),
                ],
            },
            {
                "target": "品牌A",
                "dimension": "易用性",
                "sentiment": "positive",
                "summary": "安装操作简单",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "安装简单，操作方便"),
                    _ev("comment", "xiaohongshu", "c2", "品牌A安装简单"),
                ],
            },
            {
                "target": "品牌A",
                "dimension": "售后",
                "sentiment": "negative",
                "summary": "客服响应慢",
                "evidence": [
                    _ev("note", "bilibili", "n4", "售后客服响应慢"),
                    _ev("comment", "bilibili", "c4", "品牌A售后客服回复慢"),
                ],
            },
            {
                "target": "品牌B",
                "dimension": "产品特性",
                "sentiment": "negative",
                "summary": "吸力表现一般",
                "scenario": "小户型",
                "evidence": [
                    _ev("note", "xiaohongshu", "n5", "吸力一般，但价格便宜"),
                    _ev("comment", "xiaohongshu", "c10", "就是吸力一般"),
                ],
            },
            {
                "target": "品牌B",
                "dimension": "价格",
                "sentiment": "positive",
                "summary": "价格便宜",
                "price_text": "1299元",
                "evidence": [
                    _ev("note", "bilibili", "n8", "价格1299元"),
                    _ev("comment", "xiaohongshu", "c5", "品牌B价格便宜"),
                ],
            },
            {
                "target": "品牌B",
                "dimension": "易用性",
                "sentiment": "negative",
                "summary": "安装麻烦，说明书复杂",
                "evidence": [
                    _ev("note", "xiaohongshu", "n6", "安装麻烦，说明书复杂"),
                    _ev("comment", "xiaohongshu", "c6", "品牌B安装麻烦"),
                ],
            },
            {
                "target": "品牌B",
                "dimension": "售后",
                "sentiment": "negative",
                "summary": "保修期短",
                "evidence": [
                    _ev("note", "bilibili", "n7", "售后保修短"),
                    _ev("comment", "xiaohongshu", "c12", "品牌B客服态度一般"),
                ],
            },
            {
                "target": "品牌B",
                "dimension": "外观",
                "sentiment": "positive",
                "summary": "外观好看",
                "evidence": [
                    _ev("note", "bilibili", "n8", "外观好看"),
                    _ev("comment", "bilibili", "c8", "品牌B外观好看"),
                ],
            },
        ],
        "decisions": [
            {
                "question": "品牌A 和 品牌B 的滤芯更换成本差多少？",
                "target": "",
                "dimension": "售后",
                "evidence": [_ev("comment", "xiaohongshu", "c12", "品牌B客服态度一般")],
            }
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

    async def aclose(self) -> None:
        return None


def _install_fake_llm(monkeypatch, responses) -> dict:
    holder: dict = {}

    def factory(*args, **kwargs):
        return _FakeLLM(responses, holder, **kwargs)

    monkeypatch.setattr(llm_client_module, "LLMClient", factory)
    return holder


def _create_compare_task(
    tmp_path: Path,
    *,
    task_id: str = "task-compare",
    targets: list[str] | None = None,
    scenario: list[str] | None = None,
    budget_min: float | None = 1000,
    budget_max: float | None = 3000,
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    corpus_notes, corpus_comments = _compare_corpus()
    notes = notes if notes is not None else corpus_notes
    comments = comments if comments is not None else corpus_comments
    template_params: dict = {
        "targets": targets if targets is not None else ["品牌A", "品牌B"],
        "scenario": scenario if scenario is not None else ["小户型"],
    }
    if budget_min is not None:
        template_params["budget_min"] = budget_min
    if budget_max is not None:
        template_params["budget_max"] = budget_max
    request = CollectRequest(
        keyword="洗地机",
        template_id="buying_compare",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword="洗地机",
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="buying_compare",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes, comments)
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request


def _run_compare(runtime, task_id: str = "task-compare") -> tuple[str, dict]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"])


def test_buying_compare_overview_dimensions_scenarios_decisions(tmp_path, monkeypatch) -> None:
    holder = _install_fake_llm(monkeypatch, [_compare_payload()])
    runtime, _request = _create_compare_task(tmp_path)
    status, doc = _run_compare(runtime)
    assert status == "report_ready"
    assert doc["template_id"] == "buying_compare"
    assert doc["template_name"] == "选购对比报告"
    assert doc["template_params"]["targets"] == ["品牌A", "品牌B"]
    assert doc["template_params"]["budget_min"] == 1000
    assert doc["template_params"]["budget_max"] == 3000
    payload = doc["template_payload"]
    sections = {section["key"]: section for section in payload["sections"]}
    assert set(sections) == {"overview", "dimensions", "scenarios", "decisions"}
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["included_targets"] == ["品牌A", "品牌B"]
    assert metrics["insufficient_targets"] == []
    assert metrics["invalid_evidence_count"] == 0
    assert holder["client"].kwargs["template_id"] == "buying_compare"
    assert holder["client"].kwargs["prompt_version"] == "buying_compare-2026.12-v1"

    overview = {item["title"]: item for item in sections["overview"]["items"]}
    assert set(overview) == {"品牌A", "品牌B"}
    assert overview["品牌A"]["payload"]["sample_insufficient"] is False
    assert overview["品牌A"]["payload"]["matched_notes"] == 4
    assert overview["品牌A"]["payload"]["matched_comments"] == 6
    assert overview["品牌B"]["payload"]["matched_notes"] == 4
    assert overview["品牌B"]["payload"]["matched_comments"] == 6
    assert overview["品牌B"]["payload"]["dimensions"]["外观"]["comparable"] is False
    assert overview["品牌A"]["evidence"]

    dimension_titles = [item["title"] for item in sections["dimensions"]["items"]]
    assert set(dimension_titles) == {"产品特性", "价格", "易用性", "售后"}
    # 仅品牌B有样本的“外观”不进入横向对比
    assert "外观" not in dimension_titles
    assert "外观" in metrics["exclusive_dimensions"]
    price_item = next(
        item for item in sections["dimensions"]["items"] if item["title"] == "价格"
    )
    assert price_item["payload"]["targets"]["品牌A"]["price_texts"] == ["1999元"]
    assert price_item["payload"]["targets"]["品牌B"]["price_texts"] == ["1299元"]
    assert price_item["payload"]["targets"]["品牌A"]["tendency"] == "mixed"
    assert price_item["payload"]["targets"]["品牌B"]["tendency"] == "positive"
    assert len(price_item["evidence"]) >= 2

    scenarios = sections["scenarios"]["items"]
    assert len(scenarios) == 1
    assert "小户型" in scenarios[0]["title"]
    assert set(scenarios[0]["payload"]["recommended_targets"]) == {"品牌A", "品牌B"}
    assert scenarios[0]["evidence"]

    decisions = sections["decisions"]["items"]
    assert 3 <= len(decisions) <= 5
    assert all(item["evidence"] for item in decisions)
    assert any("滤芯更换成本" in item["title"] for item in decisions)

    # 跨平台互动不相加：不出现原始点赞/播放合计，也不输出相关字段
    serialized = json.dumps(doc, ensure_ascii=False)
    assert "999999" not in serialized
    assert "888888" not in serialized
    assert "total_likes" not in serialized
    assert "点赞合计" not in serialized
    assert metrics["cross_platform_raw_interaction_summed"] is False
    assert any("不把不同平台" in item for item in doc["limitations"])

    # 标签映射：对象、维度、场景
    tags = runtime.repo.list_corpus_tags("task-compare", template_id="buying_compare")
    tag_pairs = {(row["tag_type"], row["tag_value"]) for row in tags}
    assert ("object", "品牌A") in tag_pairs
    assert ("object", "品牌B") in tag_pairs
    assert ("dimension", "价格") in tag_pairs
    assert ("scenario", "小户型") in tag_pairs

    findings = runtime.repo.list_report_findings("task-compare", template_id="buying_compare")
    assert findings
    assert any(row["section_key"] == "dimensions" for row in findings)
    assert "品牌A" in doc["summary"] and "品牌B" in doc["summary"]
    markdown = runtime.repo.get_report("task-compare")["markdown"]
    assert "总览对比表" in markdown
    assert "逐维度对比" in markdown
    assert "购前问题" in markdown


def test_buying_compare_object_without_samples_marked_insufficient(tmp_path, monkeypatch) -> None:
    payload = _compare_payload()
    payload["items"].append(
        {
            "target": "品牌C",
            "dimension": "价格",
            "sentiment": "positive",
            "summary": "不该出现的补写结论",
            "evidence": [_ev("note", "xiaohongshu", "n1", "清洁力强")],
        }
    )
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_compare_task(
        tmp_path, targets=["品牌A", "品牌C"]
    )
    status, doc = _run_compare(runtime)
    assert status == "partial_report"
    assert doc["status"] == "partial"
    payload_sections = {s["key"]: s for s in doc["template_payload"]["sections"]}
    overview = {item["title"]: item for item in payload_sections["overview"]["items"]}
    assert set(overview) == {"品牌A", "品牌C"}
    assert overview["品牌A"]["payload"]["sample_insufficient"] is False
    assert overview["品牌C"]["payload"]["sample_insufficient"] is True
    assert overview["品牌C"]["payload"]["matched_notes"] == 0
    assert overview["品牌C"]["evidence"] == []
    assert "样本不足" in overview["品牌C"]["summary"]
    assert "不该出现的补写结论" not in json.dumps(doc, ensure_ascii=False)
    assert payload_sections["dimensions"]["items"] == []
    metrics = doc["template_payload"]["metrics"]
    assert metrics["insufficient_targets"] == ["品牌C"]
    assert metrics["object_threshold_met"] is False
    assert any("品牌C" in item and "样本不足" in item for item in doc["limitations"])


def test_buying_compare_dimension_threshold_requires_two_objects(tmp_path, monkeypatch) -> None:
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "target": "品牌A",
                "dimension": "产品特性",
                "sentiment": "positive",
                "summary": "清洁力强",
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "清洁力强"),
                    _ev("comment", "xiaohongshu", "c1", "品牌A清洁力确实强"),
                ],
            },
            {
                "target": "品牌B",
                "dimension": "产品特性",
                "sentiment": "negative",
                "summary": "吸力一般",
                "evidence": [
                    _ev("note", "xiaohongshu", "n5", "吸力一般"),
                    _ev("comment", "xiaohongshu", "c10", "就是吸力一般"),
                ],
            },
            {
                "target": "品牌B",
                "dimension": "外观",
                "sentiment": "positive",
                "summary": "外观好看",
                "evidence": [
                    _ev("note", "bilibili", "n8", "外观好看"),
                    _ev("comment", "bilibili", "c8", "品牌B外观好看"),
                ],
            },
        ],
        "decisions": [],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_compare_task(tmp_path)
    status, doc = _run_compare(runtime)
    assert status == "report_ready"
    sections = {s["key"]: s for s in doc["template_payload"]["sections"]}
    dimension_titles = [item["title"] for item in sections["dimensions"]["items"]]
    assert dimension_titles == ["产品特性"]
    metrics = doc["template_payload"]["metrics"]
    assert "外观" in metrics["exclusive_dimensions"]
    assert any("外观" in item and "未进入横向对比表" in item for item in doc["limitations"])
    overview = {item["title"]: item for item in sections["overview"]["items"]}
    assert overview["品牌B"]["payload"]["dimensions"]["外观"]["comparable"] is False
    assert "外观" in overview["品牌B"]["payload"]["dimensions"]


def test_buying_compare_drops_invalid_items_and_forged_evidence(tmp_path, monkeypatch) -> None:
    payload = _compare_payload()
    payload["items"].extend(
        [
            {
                "target": "品牌A",
                "dimension": "价格",
                "sentiment": "positive",
                "summary": "伪造价格结论",
                "evidence": [_ev("comment", "xiaohongshu", "ghost", "不存在的原文")],
            },
            {
                "target": "品牌B",
                "dimension": "质量与耐用",
                "sentiment": "negative",
                "summary": "引文不匹配结论",
                "evidence": [_ev("note", "xiaohongshu", "n1", "完全错误的引文")],
            },
            "broken-item",
        ]
    )
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_compare_task(tmp_path)
    status, doc = _run_compare(runtime)
    assert status == "report_ready"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["invalid_evidence_count"] == 2
    assert metrics["dropped_items"] >= 3
    serialized = json.dumps(doc, ensure_ascii=False)
    assert "伪造价格结论" not in serialized
    assert "引文不匹配结论" not in serialized
    assert "不存在的原文" not in serialized


def test_buying_compare_global_sample_insufficient_returns_partial(tmp_path, monkeypatch) -> None:
    notes, _comments = _compare_corpus()
    _install_fake_llm(monkeypatch, [_compare_payload()])
    runtime, _request = _create_compare_task(tmp_path, notes=notes[:2], comments=[])
    status, doc = _run_compare(runtime)
    assert status == "partial_report"
    assert doc["status"] == "partial"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["threshold_met"] is False
    assert metrics["included_targets"] == []
    missing = [item["message"] for item in metrics["missing_thresholds"]]
    assert any("有效笔记数未达门槛" in message for message in missing)
    assert any("有效评论数未达门槛" in message for message in missing)
    assert "对比对象样本不足" in doc["summary"]
    sections = {s["key"]: s for s in doc["template_payload"]["sections"]}
    assert sections["dimensions"]["items"] == []
    assert all(item["payload"]["sample_insufficient"] for item in sections["overview"]["items"])


def test_buying_compare_llm_unavailable_uses_rule_fallback(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime, _request = _create_compare_task(tmp_path)
    status, doc = _run_compare(runtime)
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert metrics["included_targets"] == ["品牌A", "品牌B"]
    findings = runtime.repo.list_report_findings("task-compare", template_id="buying_compare")
    assert findings
    assert any("规则降级抽取" in item for item in doc["limitations"])
    sections = {s["key"]: s for s in doc["template_payload"]["sections"]}
    assert sections["overview"]["items"]
    assert all(item["evidence"] for item in sections["overview"]["items"])


def test_buying_compare_invalid_targets_degrade_without_crashing(tmp_path, monkeypatch) -> None:
    _install_fake_llm(monkeypatch, [_compare_payload()])
    runtime, _request = _create_compare_task(tmp_path, targets=["品牌A"])
    status = asyncio.run(runtime.orchestrator.analyze_task("task-compare"))
    assert status == "partial_report"
    report = runtime.repo.get_report("task-compare")
    assert report is not None
    assert report["template_id"] == "buying_compare"
    doc = json.loads(report["json"])
    assert doc["template_id"] == "buying_compare"
    assert doc["status"] == "partial"
