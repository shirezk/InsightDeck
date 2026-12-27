"""品类与竞品格局（category_landscape）测试：别名合并、原文价格分档、卖点与对比组合、OR 门槛与降级。"""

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


def _category_corpus() -> tuple[list[Note], list[Comment]]:
    note_specs = [
        ("n1", "xiaohongshu", "某品牌A和某品牌B对比哪个好", "某品牌A和某品牌B对比，某品牌A性价比高，到手1999元"),
        ("n2", "xiaohongshu", "小A和小B使用体验", "小A和小B对比，小A坐感舒服，小B价格899元，性价比高"),
        ("n3", "bilibili", "某品牌B深度测评", "某品牌B价格899元，坐感舒服，性价比高"),
        ("n4", "xiaohongshu", "某品牌A开箱", "某品牌A到手￥1899，做工扎实，颜值好看"),
        ("n5", "xiaohongshu", "小A真实体验", "小A性价比高，坐感舒服，到手2599元"),
        ("n6", "bilibili", "某品牌B和某品牌A怎么选", "某品牌B和某品牌A怎么选，小B价格899元，小A更舒服"),
    ]
    note_specs += [
        (
            f"n{index}",
            "xiaohongshu" if index % 2 else "weibo",
            f"人体工学椅日常记录 {index}",
            f"今天记录一下使用情况 {index}，没有特别提到品牌",
        )
        for index in range(7, 23)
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
        ("c1", "n1", "xiaohongshu", "某品牌A性价比高"),
        ("c2", "n2", "xiaohongshu", "小A坐感舒服"),
        ("c3", "n3", "bilibili", "某品牌B性价比高"),
        ("c4", "n4", "xiaohongshu", "某品牌A做工扎实"),
        ("c5", "n6", "bilibili", "某品牌B和某品牌A怎么选"),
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


def _category_payload() -> dict:
    return {
        "chunk_id": "chunk-01",
        "brands": [
            {
                "name": "某品牌A（小A）",
                "aliases": ["小A"],
                "evidence": [_ev("note", "xiaohongshu", "n1", "某品牌A和某品牌B对比")],
            },
            {
                "name": "某品牌B",
                "aliases": ["小B"],
                "evidence": [_ev("note", "bilibili", "n3", "某品牌B深度测评")],
            },
            {
                "name": "伪造品牌",
                "aliases": [],
                "evidence": [_ev("note", "xiaohongshu", "ghost", "不存在的笔记")],
            },
            "broken-brand",
        ],
        "prices": [
            {
                "price_text": "1999元",
                "brand": "某品牌A",
                "evidence": [_ev("note", "xiaohongshu", "n1", "到手1999元")],
            },
            {
                "price_text": "9999元",
                "brand": "某品牌A",
                "evidence": [_ev("note", "xiaohongshu", "n1", "某品牌A和某品牌B对比")],
            },
            {
                "price_text": "2599元",
                "evidence": [_ev("note", "xiaohongshu", "ghost", "不存在的价格")],
            },
        ],
        "selling_points": [
            {
                "point": "性价比高",
                "brands": ["某品牌A", "某品牌B"],
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "某品牌A性价比高"),
                    _ev("note", "xiaohongshu", "n2", "性价比高"),
                    _ev("note", "xiaohongshu", "n5", "小A性价比高"),
                ],
            },
            {
                "point": "坐感舒适",
                "brands": ["某品牌A", "某品牌B"],
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "小A坐感舒服"),
                    _ev("note", "bilibili", "n3", "坐感舒服"),
                    _ev("note", "xiaohongshu", "n5", "坐感舒服"),
                ],
            },
            {
                "point": "做工扎实",
                "brands": ["某品牌A"],
                "evidence": [_ev("note", "xiaohongshu", "n4", "做工扎实")],
            },
            {
                "point": "伪造卖点",
                "evidence": [_ev("note", "xiaohongshu", "ghost", "不存在的卖点")],
            },
        ],
        "comparisons": [
            {
                "brands": ["某品牌A", "某品牌B"],
                "evidence": [_ev("note", "xiaohongshu", "n1", "某品牌A和某品牌B对比")],
            },
            {
                "brands": ["某品牌A", "某品牌B"],
                "evidence": [_ev("note", "xiaohongshu", "ghost", "不存在的对比")],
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


def _create_category_task(
    tmp_path: Path,
    *,
    task_id: str = "task-category",
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
    params: dict | None = None,
):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    corpus_notes, corpus_comments = _category_corpus()
    notes = notes if notes is not None else corpus_notes
    comments = comments if comments is not None else corpus_comments
    template_params: dict = {
        "category": "人体工学椅",
        "brands": ["某品牌A（小A）", "某品牌B（小B）", "某品牌Z"],
        **(params or {}),
    }
    request = CollectRequest(
        keyword="人体工学椅",
        template_id="category_landscape",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword="人体工学椅",
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="category_landscape",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes, comments)
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request


def _run_category(runtime, task_id: str = "task-category") -> tuple[str, dict]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"])


def test_category_landscape_alias_price_bands_selling_points_and_pair(
    tmp_path, monkeypatch
) -> None:
    holder = _install_fake_llm(monkeypatch, [_category_payload()])
    runtime, _request = _create_category_task(tmp_path)
    status, doc = _run_category(runtime)

    assert status == "report_ready"
    assert doc["template_id"] == "category_landscape"
    assert doc["template_name"] == "品类与竞品格局"
    assert doc["status"] == "complete"
    assert doc["prompt_version"] == "category_landscape-2026.12-v1"
    assert holder["client"].kwargs["template_id"] == "category_landscape"
    assert holder["client"].kwargs["prompt_version"] == "category_landscape-2026.12-v1"
    prompt = holder["client"].calls[0]["system"]
    assert "不得推算官方价格" in prompt
    assert "同一条原文" in prompt

    payload = doc["template_payload"]
    sections = {section["key"]: section for section in payload["sections"]}
    assert list(sections) == ["brands", "price_bands", "selling_points", "comparisons"]
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["threshold_rule"] == "notes_or_comments"
    assert metrics["notes_threshold_met"] is True
    assert metrics["comments_threshold_met"] is False  # 5 条评论不足 30，笔记满足 OR
    assert metrics["missing_thresholds"] == []
    assert metrics["invalid_evidence_count"] == 4
    assert metrics["dropped_items"] >= 4
    assert metrics["fallback_used"] is False
    assert metrics["llm_price_mismatch_count"] == 1
    assert metrics["price_source"] == "original_text_only"
    assert metrics["official_price_inferred"] is False
    assert metrics["market_share_disclaimer"] == "样本内讨论，不代表市场份额"
    assert "不代表市场份额" in metrics["sample_only_disclaimer"]
    assert metrics["brand_alias_merge"]["某品牌A"] == ["小A"]
    assert metrics["brand_alias_merge"]["某品牌B"] == ["小B"]
    assert metrics["missing_brands"] == ["某品牌Z"]
    assert metrics["brand_status"]["某品牌A"]["included"] is True
    assert metrics["brand_status"]["某品牌Z"]["included"] is False
    assert metrics["brand_count"] == 2
    assert metrics["discovered_from_corpus"] is False

    brand_items = {item["title"]: item for item in sections["brands"]["items"]}
    assert set(brand_items) == {"某品牌A", "某品牌B"}
    brand_a = brand_items["某品牌A"]
    assert brand_a["frequency"] >= 5
    assert brand_a["payload"]["in_main_rank"] is True
    assert "小A" in brand_a["payload"]["aliases"]
    assert any("别名" in item and "小A" in item for item in doc["limitations"])
    brand_b = brand_items["某品牌B"]
    assert "小B" in brand_b["payload"]["aliases"]
    assert brand_b["payload"]["market_share_disclaimer"] == "样本内讨论，不代表市场份额"
    assert any("某品牌Z" in item and "未找到" in item for item in doc["limitations"])

    price_items = {item["title"]: item for item in sections["price_bands"]["items"]}
    assert {"600–999 元", "1000–1999 元", "2000–3999 元"} <= set(price_items)
    mid = price_items["600–999 元"]
    assert mid["frequency"] == 3  # n2、n3、n6 的 899 元
    assert mid["payload"]["in_main_rank"] is True
    assert "899元" in mid["payload"]["price_expression_texts"]
    assert mid["payload"]["price_source"] == "original_text_only"
    assert mid["payload"]["official_price_inferred"] is False
    higher = price_items["1000–1999 元"]
    assert higher["frequency"] == 2  # n1 的 1999 元与 n4 的 ￥1899
    assert any("1899" in text for text in higher["payload"]["price_expression_texts"])
    top = price_items["2000–3999 元"]
    assert top["frequency"] == 1
    assert top["payload"]["observation"] is True
    serialized = json.dumps(doc, ensure_ascii=False)
    assert "9999" not in serialized  # 模型编造的价格未出现在原文，被剔除
    assert "2799" not in serialized
    assert any("未推算或引用官方价格" in item for item in doc["limitations"])

    selling_items = {item["title"]: item for item in sections["selling_points"]["items"]}
    assert {"性价比高", "坐感舒适", "做工扎实"} <= set(selling_items)
    assert selling_items["性价比高"]["frequency"] == 3
    assert selling_items["性价比高"]["payload"]["in_main_rank"] is True
    assert "某品牌A" in selling_items["性价比高"]["payload"]["brands"]
    assert selling_items["坐感舒适"]["frequency"] == 3
    assert selling_items["做工扎实"]["frequency"] == 1
    assert selling_items["做工扎实"]["payload"]["observation"] is True

    comparison_items = {item["title"]: item for item in sections["comparisons"]["items"]}
    assert "某品牌A × 某品牌B" in comparison_items
    pair = comparison_items["某品牌A × 某品牌B"]
    assert pair["frequency"] >= 3  # n1、n2、n6 及评论 c5 同条共现
    assert pair["payload"]["cooccurrence_count"] == pair["frequency"]
    assert pair["payload"]["in_main_rank"] is True
    assert pair["payload"]["brands"] == ["某品牌A", "某品牌B"]

    notes, comments = _category_corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    all_items = [item for section in sections.values() for item in section["items"]]
    for item in all_items:
        assert item["evidence"], item["title"]
        validation = validate_evidence(item["evidence"], index)
        assert validation.invalid_count == 0
        assert len(validation.kept) == len(item["evidence"])

    assert "伪造品牌" not in serialized
    assert "不存在的笔记" not in serialized
    assert "9999元" not in serialized
    assert any("不代表市场份额" in item for item in doc["limitations"])
    assert "不代表市场份额" in doc["summary"]
    assert any("仅展示原文出现的价格表达" in item for item in doc["limitations"])
    assert any("同一条内容中同时出现" in item for item in doc["limitations"])

    warnings = collect_report_warnings(doc)
    assert any("某品牌Z" in warning for warning in warnings)
    assert any("不代表市场份额" in warning for warning in warnings)
    assert not any("集中雷点" in warning for warning in warnings)

    tags = runtime.repo.list_corpus_tags("task-category", template_id="category_landscape")
    tag_types = {row["tag_type"] for row in tags}
    assert {"brand", "price_band", "selling_point", "compare_pair"} <= tag_types
    tag_pairs = {(row["tag_type"], row["tag_value"]) for row in tags}
    assert ("brand", "某品牌A") in tag_pairs
    assert ("price_band", "600–999 元") in tag_pairs
    assert ("selling_point", "性价比高") in tag_pairs
    assert ("compare_pair", "某品牌A × 某品牌B") in tag_pairs

    findings = runtime.repo.list_report_findings(
        "task-category", template_id="category_landscape"
    )
    assert findings
    assert {row["section_key"] for row in findings} == set(sections)
    markdown = runtime.repo.get_report("task-category")["markdown"]
    for heading in ("品牌提及分布", "价位带", "卖点矩阵", "常见对比组合"):
        assert f"## {heading}" in markdown
    assert "不代表市场份额" in markdown
    assert "原文价格表达" in markdown


def test_category_landscape_or_threshold_and_partial(tmp_path, monkeypatch) -> None:
    notes, _comments = _category_corpus()
    threshold_comments = [
        Comment(
            comment_id=f"x{index}",
            note_id="n1",
            source="demo",
            platform="xiaohongshu",
            content="某品牌A性价比高，到手1999元，第 %d 条" % index,
            content_hash=f"hcx-{index}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for index in range(1, 31)
    ]
    empty_payload = {
        "chunk_id": "chunk-01",
        "brands": [],
        "prices": [],
        "selling_points": [],
        "comparisons": [],
    }
    _install_fake_llm(monkeypatch, [empty_payload])
    runtime, _request = _create_category_task(
        tmp_path,
        task_id="task-category-comments",
        notes=notes[:5],
        comments=threshold_comments,
    )
    status, doc = _run_category(runtime, "task-category-comments")
    metrics = doc["template_payload"]["metrics"]
    # 笔记不足 20，但有效评论达到 30，按 OR 规则满足门槛
    assert metrics["notes_threshold_met"] is False
    assert metrics["comments_threshold_met"] is True
    assert metrics["threshold_met"] is True
    assert metrics["missing_thresholds"] == []
    assert status == "report_ready"
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["brands"]["items"]
    assert sections["price_bands"]["items"]

    runtime2, _request2 = _create_category_task(
        tmp_path / "partial",
        task_id="task-category-partial",
        notes=notes[:3],
        comments=_category_corpus()[1][:3],
    )
    partial_payload = {
        "chunk_id": "chunk-01",
        "brands": [],
        "prices": [],
        "selling_points": [
            {
                "point": "性价比高",
                "brands": ["某品牌A"],
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "某品牌A性价比高"),
                    _ev("note", "xiaohongshu", "n2", "性价比高"),
                ],
            }
        ],
        "comparisons": [],
    }
    _install_fake_llm(monkeypatch, [partial_payload])
    status2, doc2 = _run_category(runtime2, "task-category-partial")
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
    assert "样本量未达到品类与竞品格局门槛" in doc2["summary"]
    assert "不代表市场份额" in doc2["summary"]
    markdown = runtime2.repo.get_report("task-category-partial")["markdown"]
    assert "样本观察" in markdown
    assert "有效笔记数未达门槛" in markdown


def test_category_landscape_invalid_llm_and_no_key_fallback_with_discovery(
    tmp_path, monkeypatch
) -> None:
    from xhs_insight.llm.client import LLMOutputError

    _install_fake_llm(monkeypatch, [LLMOutputError("bad json", raw_text="{")])
    runtime, _request = _create_category_task(tmp_path, task_id="task-category-invalid")
    status, doc = _run_category(runtime, "task-category-invalid")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert metrics["fallback_entry_count"] > 0
    assert any("规则降级抽取" in item for item in doc["limitations"])
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["brands"]["items"]
    assert sections["price_bands"]["items"]
    assert sections["selling_points"]["items"]
    assert sections["comparisons"]["items"]
    notes, comments = _category_corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    all_items = [item for section in sections.values() for item in section["items"]]
    for item in all_items:
        assert item["evidence"]
        validation = validate_evidence(item["evidence"], index)
        assert validation.invalid_count == 0
        assert len(validation.kept) == len(item["evidence"])
    assert any("不代表市场份额" in item for item in doc["limitations"])

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime2, _request2 = _create_category_task(
        tmp_path / "no-key",
        task_id="task-category-nokey",
        params={"category": "人体工学椅", "brands": []},
    )
    status2, doc2 = _run_category(runtime2, "task-category-nokey")
    assert status2 == "partial_report"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["fallback_used"] is True
    assert metrics2["fallback_entry_count"] > 0
    assert metrics2["discovered_from_corpus"] is True
    assert any("高频名称自动抽取" in item for item in doc2["limitations"])
    sections2 = {section["key"]: section for section in doc2["template_payload"]["sections"]}
    brand_titles = {item["title"] for item in sections2["brands"]["items"]}
    assert {"某品牌A", "某品牌B"} <= brand_titles
    assert sections2["selling_points"]["items"]
    all_items2 = [item for section in sections2.values() for item in section["items"]]
    assert all(item["evidence"] for item in all_items2)
    for item in all_items2:
        validation = validate_evidence(item["evidence"], index)
        assert validation.invalid_count == 0
    assert runtime2.repo.list_corpus_tags(
        "task-category-nokey", template_id="category_landscape"
    )


def test_category_landscape_build_report_rebuilds_from_findings(tmp_path, monkeypatch) -> None:
    _install_fake_llm(monkeypatch, [_category_payload()])
    runtime, _request = _create_category_task(tmp_path, task_id="task-category-rebuild")
    status, doc = _run_category(runtime, "task-category-rebuild")
    assert status == "report_ready"
    runtime.orchestrator._template_results.pop("task-category-rebuild", None)
    assert (
        asyncio.run(runtime.orchestrator.report_task("task-category-rebuild"))
        == "report_ready"
    )
    rebuilt = json.loads(runtime.repo.get_report("task-category-rebuild")["json"])
    sections = {section["key"]: section for section in rebuilt["template_payload"]["sections"]}
    assert list(sections) == ["brands", "price_bands", "selling_points", "comparisons"]
    assert sections["brands"]["items"]
    assert sections["price_bands"]["items"]
    assert sections["comparisons"]["items"]
    assert "不代表市场份额" in rebuilt["summary"]
    assert any("不代表市场份额" in item for item in rebuilt["limitations"])
