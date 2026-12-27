"""模板公共流水线测试：证据校验、确定性聚合工具、模板结果模型与默认痛点分派。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx

from tests.conftest import FIXTURE_SOURCES, default_request, make_runtime
from xhs_insight.analysis_templates import default_registry
from xhs_insight.config import (
    FallbackModelConfig,
    LLMConfig,
    ModelEndpointConfig,
    StageMaxTokensConfig,
    TemperatureConfig,
)
from xhs_insight.llm.client import LLMClient
from xhs_insight.models import (
    Comment,
    CorpusTag,
    Evidence,
    Note,
    ReportLLMInfo,
    ReportStats,
    ReportStatus,
    TemplateItem,
    TemplateResult,
    TemplateSection,
)
from xhs_insight.pipeline.report import build_document
from xhs_insight.pipeline.template_support import (
    EvidenceIndex,
    check_thresholds,
    count_independent_evidence,
    merge_entries,
    merge_frequency,
    normalize_merge_key,
    platform_coverage,
    platform_distribution,
    rank_items,
    validate_evidence,
    validate_template_items,
    validate_template_result_evidence,
    weighted_score,
)
from xhs_insight.resilience.clock import FakeClock
from xhs_insight.storage.repository import Repository
from xhs_insight.storage.sqlite import Database


def _corpus() -> tuple[list[Note], list[Comment]]:
    notes = [
        Note(
            note_id="xhs-n1",
            source="demo_xhs",
            platform="xiaohongshu",
            title="人体工学椅避雷",
            content="网布偏硬，腰托位置不合适",
            transcript="视频里提到座深太浅",
            content_hash="hn1",
            collected_at="2026-12-21T00:00:00Z",
        ),
        Note(
            note_id="bili-n1",
            source="demo_bili",
            platform="bilibili",
            title="人体工学椅横评",
            content="安装难度高，说明书看不懂",
            content_hash="hn2",
            collected_at="2026-12-21T00:00:00Z",
        ),
        Note(
            note_id="same-id",
            source="demo_xhs",
            platform="xiaohongshu",
            title="同 ID 笔记",
            content="小红书版本的正文",
            content_hash="hn3",
            collected_at="2026-12-21T00:00:00Z",
        ),
        Note(
            note_id="same-id",
            source="demo_bili",
            platform="bilibili",
            title="同 ID 笔记",
            content="B站版本的正文",
            content_hash="hn4",
            collected_at="2026-12-21T00:00:00Z",
        ),
    ]
    comments = [
        Comment(
            comment_id="c-1",
            note_id="xhs-n1",
            source="demo_xhs",
            platform="xiaohongshu",
            content="座深太浅，坐久了腰酸",
            content_hash="hc1",
            collected_at="2026-12-21T00:00:00Z",
        ),
        Comment(
            comment_id="c-noise",
            note_id="xhs-n1",
            source="demo_xhs",
            platform="xiaohongshu",
            content="互粉互关打卡",
            is_noise=1,
            content_hash="hc2",
            collected_at="2026-12-21T00:00:00Z",
        ),
        Comment(
            comment_id="same-id",
            note_id="bili-n1",
            source="demo_bili",
            platform="bilibili",
            content="B站评论说安装很难",
            content_hash="hc3",
            collected_at="2026-12-21T00:00:00Z",
        ),
    ]
    return notes, comments


def test_evidence_validator_drops_invalid_mismatched_and_duplicate_evidence() -> None:
    notes, comments = _corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    assert ("note", "xiaohongshu", "xhs-n1") in index.entries
    assert ("comment", "xiaohongshu", "c-noise") not in index.entries

    evidence = [
        # 有效：评论原文匹配
        Evidence(type="comment", id="c-1", quote="座深太浅，坐久了腰酸", platform="xiaohongshu"),
        # 有效：笔记标题+正文+字幕均可匹配
        Evidence(type="note", id="xhs-n1", quote="腰托位置不合适", platform="xiaohongshu"),
        # 重复：与第一条相同（空白与大小写归一化后一致）
        Evidence(type="comment", id="c-1", quote=" 座深太浅， 坐久了腰酸 ", platform="xiaohongshu"),
        # 无效：原文 ID 不存在
        Evidence(type="comment", id="not-exist", quote="座深太浅", platform="xiaohongshu"),
        # 无效：平台与原文不符（c-1 属于小红书）
        Evidence(type="comment", id="c-1", quote="座深太浅", platform="bilibili"),
        # 无效：引文与原文不匹配
        Evidence(type="comment", id="c-1", quote="完全不存在的一句话", platform="xiaohongshu"),
        # 无效：引文过短
        Evidence(type="comment", id="c-1", quote="座", platform="xiaohongshu"),
        # 无效：内容类型不合法
        {"type": "video", "platform": "xiaohongshu", "id": "c-1", "quote": "座深太浅"},
        # 无效：平台缺失
        {"type": "comment", "platform": "", "id": "c-1", "quote": "座深太浅"},
        # 无效：原文 ID 缺失
        {"type": "comment", "platform": "xiaohongshu", "id": "", "quote": "座深太浅"},
        # 无效：噪声评论不进入索引
        Evidence(type="comment", id="c-noise", quote="互粉互关", platform="xiaohongshu"),
    ]
    result = validate_evidence(evidence, index)
    assert result.total == len(evidence)
    assert len(result.kept) == 2
    assert result.duplicates == 1
    assert result.invalid_count == 8
    reasons = [item["reason"] for item in result.invalid]
    assert reasons.count("id_not_found") == 2  # 不存在 ID + 噪声评论
    assert "platform_mismatch" in reasons
    assert "quote_mismatch" in reasons
    assert "quote_too_short" in reasons
    assert "invalid_type" in reasons
    assert "platform_missing" in reasons
    assert "id_missing" in reasons
    assert result.kept[0].quote == "座深太浅，坐久了腰酸"
    assert all(item.platform == "xiaohongshu" for item in result.kept)

    # 同名 ID 在不同平台可分别匹配，平台错误会被识别为 platform_mismatch
    cross = validate_evidence(
        [
            Evidence(type="note", id="same-id", quote="B站版本的正文", platform="bilibili"),
            Evidence(type="note", id="same-id", quote="B站版本的正文", platform="xiaohongshu"),
            Evidence(type="comment", id="same-id", quote="B站评论说安装很难", platform="bilibili"),
        ],
        index,
    )
    assert len(cross.kept) == 2
    assert cross.invalid[0]["reason"] == "quote_mismatch"
    assert cross.kept[0].platform == "bilibili"


def test_template_items_drop_conclusions_without_valid_evidence() -> None:
    notes, comments = _corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    items = [
        {
            "item_key": "risk-valid",
            "item_type": "pitfall",
            "title": "尺寸不适配",
            "evidence": [
                {"type": "comment", "id": "c-1", "quote": "座深太浅", "platform": "xiaohongshu"}
            ],
        },
        {
            "item_key": "risk-fake",
            "item_type": "pitfall",
            "title": "伪造引用",
            "evidence": [
                {"type": "comment", "id": "ghost", "quote": "不存在的原文", "platform": "xiaohongshu"}
            ],
        },
        {
            "item_key": "risk-duplicate",
            "item_type": "pitfall",
            "title": "重复证据",
            "evidence": [
                {"type": "comment", "id": "c-1", "quote": "座深太浅", "platform": "xiaohongshu"},
                {"type": "comment", "id": "c-1", "quote": "座深太浅", "platform": "xiaohongshu"},
            ],
        },
        {"item_key": "risk-empty", "item_type": "pitfall", "title": "无证据", "evidence": []},
    ]
    validated = validate_template_items(items, index, min_evidence=1)
    assert [item["item_key"] for item in validated.items] == ["risk-valid", "risk-duplicate"]
    assert validated.stats.total == 4
    assert validated.stats.valid == 2
    assert validated.stats.invalid == 1
    assert validated.stats.duplicates == 1
    assert validated.stats.dropped_items == 2
    assert validated.stats.invalid_evidence_count == 1
    # 重复证据在条目内被去重为一条
    duplicate_item = validated.items[1]
    assert len(duplicate_item["evidence"]) == 1

    result = TemplateResult(
        template_id="pitfall",
        version="1.0",
        summary="",
        sections=[
            TemplateSection(
                key="pitfalls",
                title="雷点排行",
                items=[
                    TemplateItem(
                        item_key="risk-valid",
                        item_type="pitfall",
                        title="尺寸不适配",
                        evidence=[
                            Evidence(
                                type="comment",
                                id="c-1",
                                quote="座深太浅",
                                platform="xiaohongshu",
                            )
                        ],
                    ),
                    TemplateItem(
                        item_key="risk-fake",
                        item_type="pitfall",
                        title="伪造引用",
                        evidence=[
                            Evidence(
                                type="comment",
                                id="ghost",
                                quote="不存在",
                                platform="xiaohongshu",
                            )
                        ],
                    ),
                ],
            )
        ],
    )
    updated, stats = validate_template_result_evidence(
        result, index, min_evidence_per_item=1
    )
    assert [item.item_key for item in updated.sections[0].items] == ["risk-valid"]
    assert updated.metrics["invalid_evidence_count"] == 1
    assert updated.metrics["dropped_items"] == 1
    assert stats.invalid == 1


def test_deterministic_aggregation_helpers() -> None:
    assert normalize_merge_key(" 质量  缺陷 ") == normalize_merge_key("质量缺陷")
    assert normalize_merge_key("ＡＢＣ") == "abc"

    merged = merge_frequency(
        ["尺寸不适配", "尺寸 不适配", "售后困难", "物流慢", "售后困难"]
    )
    assert merged == [
        {"label": "尺寸不适配", "key": "尺寸不适配", "count": 2},
        {"label": "售后困难", "key": "售后困难", "count": 2},
        {"label": "物流慢", "key": "物流慢", "count": 1},
    ]
    aliased = merge_frequency(["质量差", "质量缺陷", "质量 缺陷"], aliases={"质量差": "质量缺陷"})
    assert len(aliased) == 1
    assert aliased[0]["count"] == 3
    assert aliased[0]["key"] == "质量缺陷"

    entries = [
        {"name": "尺寸不适配", "severity": 3},
        {"name": "尺寸 不适配", "severity": 5},
        {"name": "售后困难", "severity": 2},
    ]
    groups = merge_entries(
        entries,
        key_fn=lambda item: item["name"],
        label_fn=lambda item: item["name"],
    )
    assert [(group.label, group.count) for group in groups] == [
        ("尺寸不适配", 2),
        ("售后困难", 1),
    ]
    assert groups[0].entries[1]["severity"] == 5

    evidence = [
        Evidence(type="comment", id="c-1", quote="座深太浅", platform="xiaohongshu"),
        Evidence(type="comment", id="c-1", quote="腰托太硬", platform="xiaohongshu"),
        Evidence(type="comment", id="c-2", quote="价格偏高", platform="bilibili"),
        Evidence(type="note", id="n-1", quote="标题", platform="bilibili"),
    ]
    distribution = platform_distribution(evidence)
    assert distribution == {"bilibili": 2, "xiaohongshu": 1}
    assert count_independent_evidence(evidence) == 3
    assert platform_coverage(distribution, 2) == 1.0
    assert platform_coverage({"xiaohongshu": 3}, 2) == 0.5
    assert platform_coverage({}, 2) == 0.0

    ranked = rank_items(
        [
            {"title": "B 项", "score": 80.0, "frequency": 2},
            {"title": "A 项", "score": 80.0, "frequency": 2},
            {"title": "C 项", "score": 90.0, "frequency": 1},
            {"title": "D 项", "score": 80.0, "frequency": 2},
        ]
    )
    # 同分同频按标题升序，再按原始顺序
    assert [item["title"] for item in ranked] == ["C 项", "A 项", "B 项", "D 项"]
    assert [item["title"] for item in rank_items(ranked, limit=2)] == ["C 项", "A 项"]

    values = {"frequency": 80.0, "severity": 60.0, "platform": 100.0, "evidence": 50.0}
    weights = {"frequency": 0.35, "severity": 0.30, "platform": 0.20, "evidence": 0.15}
    # 80*0.35 + 60*0.3 + 100*0.2 + 50*0.15 = 28 + 18 + 20 + 7.5 = 73.5
    assert weighted_score(values, weights) == 73.5
    assert weighted_score({"frequency": 50.0}, {"frequency": 0.35, "severity": 0.30}) == 50.0
    assert weighted_score({}, weights) == 0.0


def test_threshold_checks_report_missing_items_deterministically() -> None:
    thresholds = default_registry().require("pitfall").thresholds
    low = check_thresholds(thresholds, {"notes": 4, "comments": 20})
    assert low.met is False
    assert [item["key"] for item in low.missing] == ["notes"]
    assert low.missing[0]["required"] == 10
    assert low.missing[0]["actual"] == 4
    assert "有效笔记数未达门槛：当前 4，要求至少 10" in low.reasons

    ok = check_thresholds(thresholds, {"notes": 10, "comments": 10})
    assert ok.met is True
    assert ok.missing == []

    # 单条证据门槛 min_evidence_per_item 不参与整体门槛比较
    only_item_gate = check_thresholds({"min_evidence_per_item": 2}, {"notes": 0})
    assert only_item_gate.met is True

    compare = default_registry().require("buying_compare").thresholds
    object_check = check_thresholds(compare, {"notes": 12, "comments": 12, "object_notes": 1})
    assert object_check.met is False
    assert [item["key"] for item in object_check.missing] == ["object_notes"]
    assert "对比对象匹配笔记数未达门槛" in object_check.missing[0]["message"]


def test_report_document_template_fields_are_backward_compatible() -> None:
    template_result = TemplateResult(
        template_id="pitfall",
        version="1.0",
        summary="样本中尺寸不适配较集中",
        sections=[
            TemplateSection(
                key="pitfalls",
                title="雷点排行",
                items=[TemplateItem(item_key="risk-1", title="尺寸不适配", frequency=2)],
            )
        ],
        metrics={"invalid_evidence_count": 1},
        limitations=["样本有限"],
    )
    doc = build_document(
        task={"id": "task-tpl", "keyword": "人体工学椅"},
        status=ReportStatus.COMPLETE,
        pain_points=[],
        opportunities=[],
        summary=template_result.summary,
        stats=ReportStats(notes=12, comments=30, quality_score=88.0),
        attempts=[],
        limitations=template_result.limitations,
        llm=ReportLLMInfo(),
        generated_at="2026-12-21T12:00:00+08:00",
        prompt_version="pitfall-2026.12-v1",
        template_id="pitfall",
        template_name="避雷与踩坑报告",
        template_version="1.0",
        template_params={"brands": ["某品牌"]},
        template_payload=template_result.to_payload(),
    )
    data = doc.model_dump(mode="json")
    assert data["schema_version"] == "1.2"
    assert data["template_id"] == "pitfall"
    assert data["template_name"] == "避雷与踩坑报告"
    assert data["template_version"] == "1.0"
    assert data["template_params"] == {"brands": ["某品牌"]}
    assert data["template_payload"]["sections"][0]["key"] == "pitfalls"
    assert data["template_payload"]["sections"][0]["items"][0]["item_key"] == "risk-1"
    assert data["template_payload"]["metrics"] == {"invalid_evidence_count": 1}

    legacy = build_document(
        task={"id": "task-old", "keyword": "宠物出行"},
        status=ReportStatus.COMPLETE,
        pain_points=[],
        opportunities=[],
        summary="旧摘要",
        stats=ReportStats(notes=10, comments=100, quality_score=80.0),
        attempts=[],
        limitations=[],
        llm=ReportLLMInfo(),
        generated_at="2026-12-21T12:00:00+08:00",
        prompt_version="2026.12-v1",
    )
    legacy_data = legacy.model_dump(mode="json")
    assert legacy_data["schema_version"] == "1.1"
    assert legacy_data["template_id"] == "pain_point"
    assert legacy_data["template_payload"]["sections"] == []


def test_default_task_uses_pain_point_template_strategy(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    request = default_request(runtime.settings, keyword="宠物 出行", demo_mode=True)
    task = runtime.orchestrator.prepare_task(request, mode="run")
    assert task["template_id"] == "pain_point"
    assert task["template_version"] == "1.0"
    assert task["template_params_json"] == "{}"
    assert task["corpus_task_id"] is None

    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "report_ready"

    final = runtime.repo.get_task(task["id"])
    assert final["template_id"] == "pain_point"
    points = runtime.repo.list_pain_points(task["id"])
    assert len(points) >= 5

    report = runtime.repo.get_report(task["id"])
    assert report is not None
    assert report["template_id"] == "pain_point"
    assert report["template_version"] == "1.0"
    assert report["template_params_json"] == "{}"
    assert report["prompt_version"] == "2026.12-v1"
    doc = json.loads(report["json"])
    assert doc["schema_version"] == "1.1"
    assert doc["template_id"] == "pain_point"
    assert doc["template_name"] == "痛点与机会报告"
    assert doc["template_payload"]["sections"] == []
    assert len(doc["pain_points"]) == len(points)
    assert len(doc["opportunities"]) == 3


def test_missing_llm_key_partial_report_keeps_template_fields(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    request = default_request(runtime.settings, keyword="宠物 出行")
    task = runtime.orchestrator.prepare_task(request, mode="run")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "partial_report"
    final = runtime.repo.get_task(task["id"])
    assert final["template_id"] == "pain_point"
    report = runtime.repo.get_report(task["id"])
    assert report is not None and report["status"] == "partial"
    assert report["template_id"] == "pain_point"
    doc = json.loads(report["json"])
    assert doc["template_id"] == "pain_point"
    assert doc["template_name"] == "痛点与机会报告"
    assert doc["template_payload"]["sections"] == []
    assert any("模型分析未完成" in item for item in doc["limitations"])
    assert doc["pain_points"] == []


def test_llm_client_records_template_id_and_prompt_version(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_LLM_KEY", "key")
    runtime = make_runtime(tmp_path)
    repo: Repository = runtime.repo
    assert isinstance(repo.db, Database)
    repo.create_task(
        task_id="task-pitfall",
        keyword="人体工学椅",
        mode="run",
        status="collected",
        params_json="{}",
        template_id="pitfall",
    )
    cfg = LLMConfig(
        primary=ModelEndpointConfig(
            model="fake-model",
            base_url="https://llm.local",
            api_key_env="TEST_LLM_KEY",
        ),
        fallback=FallbackModelConfig(
            enabled=False,
            model="fallback-model",
            base_url="",
            api_key_env="TEST_FB_KEY",
        ),
        timeout_s=5.0,
        max_retries=0,
        input_token_budget=10000,
        output_token_budget=1000,
        max_calls=3,
        max_repairs=1,
        temperature=TemperatureConfig(),
        stage_max_tokens=StageMaxTokensConfig(),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    client = LLMClient(
        task_id="task-pitfall",
        cfg=cfg,
        repo=repo,
        clock=FakeClock(datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc)),
        http_transport=httpx.MockTransport(handler),
        template_id="pitfall",
        prompt_version="pitfall-2026.12-v1",
    )

    async def run() -> dict:
        result = await client.complete_json(stage="extract", system="sys", user="user")
        await client.aclose()
        return result

    assert asyncio.run(run()) == {"ok": True}
    assert client.prompt_version == "pitfall-2026.12-v1"
    calls = repo.list_llm_calls("task-pitfall")
    assert len(calls) == 1
    assert calls[0]["template_id"] == "pitfall"
    # 未显式指定模板的记录保持 pain_point 默认值
    repo.insert_llm_call(
        task_id="task-pitfall",
        stage="extract",
        chunk_index=1,
        model="fake-model",
        is_fallback=0,
        attempt=1,
        prompt_tokens=1,
        completion_tokens=1,
        latency_ms=1,
        status="ok",
    )
    assert repo.list_llm_calls("task-pitfall")[-1]["template_id"] == "pain_point"
    # 模板标签模型可直接序列化写入 repository
    tag = CorpusTag(
        platform="xiaohongshu",
        content_type="comment",
        content_id="c-1",
        template_id="pitfall",
        tag_type="risk_type",
        tag_value="尺寸/适配",
    )
    assert repo.replace_corpus_tags("task-pitfall", "pitfall", [tag]) == 1
