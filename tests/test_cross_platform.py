"""阶段 C1 跨平台分析测试：广度权重、平台差异矩阵、共识/平台特有痛点。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from tests.conftest import default_request, make_runtime
from xhs_insight.models import (
    ClusterItem,
    Comment,
    Evidence,
    Note,
    PainPoint,
)
from xhs_insight.pipeline.analyze import AnalysisOutcome, score_and_rank
from xhs_insight.pipeline.report import (
    build_corpus_usage,
    build_document,
    build_platform_matrix,
    format_corpus_usage_text,
    normalize_report_doc,
    render_markdown,
)
from xhs_insight.models import ReportLLMInfo, ReportStats, ReportStatus

MULTI_SOURCES = [
    {"id": "demo_xhs", "type": "fixture", "enabled": True, "priority": 0, "platform": "xiaohongshu"},
    {"id": "demo_bili", "type": "fixture", "enabled": True, "priority": 1, "platform": "bilibili"},
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]


def _ev(platform: str, item_id: str, kind: str = "comment") -> Evidence:
    return Evidence(
        type=kind,
        id=item_id,
        quote="带宠物出行真的太折腾了",
        platform=platform,
    )


def test_score_and_rank_adds_platform_breadth_weight_for_multi_platform() -> None:
    consensus = ClusterItem(
        title="跨平台共识痛点",
        intensity=3,
        solution_gap=3,
        evidence=[_ev("xiaohongshu", "c1"), _ev("bilibili", "c2")],
    )
    single = ClusterItem(
        title="单平台痛点",
        intensity=3,
        solution_gap=3,
        evidence=[_ev("xiaohongshu", "c3"), _ev("xiaohongshu", "c4")],
    )
    points = score_and_rank([consensus, single], platform_count=2)
    by_title = {point.title: point for point in points}
    consensus_point = by_title["跨平台共识痛点"]
    single_point = by_title["单平台痛点"]
    assert consensus_point.platform_scope == "consensus"
    assert consensus_point.platform_distribution == {"xiaohongshu": 1, "bilibili": 1}
    assert single_point.platform_scope == "platform_specific"
    assert single_point.platform_distribution == {"xiaohongshu": 2}
    # 两者频次/强度/解决缺口一致：广度权重带来 0.12 × (1.0 - 0.5) × 100 = 6.0 分差
    assert consensus_point.opportunity_score - single_point.opportunity_score == 6.0

    single_mode_points = score_and_rank([consensus], platform_count=1)
    only = single_mode_points[0]
    assert only.platform_scope == "single_platform"
    # 单平台保持原 PRD 公式：0.40×100 + 0.25×60 + 0.35×60 = 76.0
    assert only.opportunity_score == 76.0


def test_platform_matrix_and_markdown_render() -> None:
    pain_points = [
        PainPoint(
            rank=1,
            title="带宠乘车规则不透明",
            intensity=4,
            solution_gap=4,
            opportunity_score=82.0,
            platform_distribution={"xiaohongshu": 2, "bilibili": 1},
            platform_scope="consensus",
            evidence=[
                _ev("xiaohongshu", "xhs-c1"),
                _ev("xiaohongshu", "xhs-c2"),
                _ev("bilibili", "bili-c1"),
            ],
        ),
        PainPoint(
            rank=2,
            title="B站独有的视频攻略太长",
            intensity=3,
            solution_gap=3,
            opportunity_score=70.0,
            platform_distribution={"bilibili": 2},
            platform_scope="platform_specific",
            evidence=[_ev("bilibili", "bili-c3"), _ev("bilibili", "bili-c4")],
        ),
    ]
    platform_stats = [
        {"platform": "xiaohongshu", "label": "小红书", "status": "ok", "notes": 14, "comments": 50, "effective_comments": 40, "quality_score": 90.0},
        {"platform": "bilibili", "label": "B站", "status": "ok", "notes": 14, "comments": 50, "effective_comments": 40, "quality_score": 88.0},
    ]
    matrix, summary = build_platform_matrix(pain_points, platform_stats)
    assert summary["multi_platform"] is True
    assert summary["platforms"] == ["xiaohongshu", "bilibili"]
    assert summary["consensus_count"] == 1
    assert summary["platform_specific_count"] == 1
    assert summary["platform_specific"][0] == {
        "rank": 2,
        "title": "B站独有的视频攻略太长",
        "platform": "bilibili",
    }
    first_row = matrix[0]
    assert first_row["platform_counts"] == {"xiaohongshu": 2, "bilibili": 1}
    assert first_row["scope"] == "consensus"
    assert first_row["platform_shares"]["xiaohongshu"] == 0.667
    assert first_row["dominant_platform"] == "xiaohongshu"
    assert "小红书（67%）" in first_row["platform_interpretation"]
    assert "B站 1 条讨论较少" in first_row["platform_interpretation"]
    assert "整体痛感强度 4/5" in first_row["platform_interpretation"]
    assert matrix[1]["scope"] == "platform_specific"
    assert "仅在B站出现" in matrix[1]["platform_interpretation"]

    doc = build_document(
        task={"id": "task-1", "keyword": "宠物出行"},
        status=ReportStatus.COMPLETE,
        pain_points=pain_points,
        opportunities=[],
        summary="摘要",
        stats=ReportStats(notes=28, comments=100, quality_score=88.0),
        attempts=[],
        limitations=[],
        llm=ReportLLMInfo(),
        generated_at="2026-12-16T12:00:00+08:00",
        platform_stats=platform_stats,
        platform_matrix=matrix,
        cross_platform_summary=summary,
    )
    assert doc.schema_version == "1.1"
    assert doc.cross_platform_summary["consensus_count"] == 1
    markdown = render_markdown(doc)
    assert "## 平台分解" in markdown
    assert "跨平台共识痛点：" in markdown
    assert "平台特有痛点：" in markdown
    assert "平台差异矩阵：" in markdown
    assert "| 痛点 | 小红书 | B站 | 范围 | 差异解读 |" in markdown
    assert (
        "| #1 带宠乘车规则不透明 | 2（67%） | 1（33%） | 跨平台共识 | 证据主要集中于小红书（67%），B站 1 条讨论较少；整体痛感强度 4/5 |"
        in markdown
    )
    assert "平台特有" in markdown


def test_build_corpus_usage_reports_analyzed_vs_collected() -> None:
    usage = build_corpus_usage(
        {
            "notes_count": 250,
            "comments_count": 2715,
            "analysis_notes_used": 250,
            "analysis_comments_used": 722,
            "analysis_chunks": 4,
            "analysis_chunk_limit": 100,
            "analysis_chunk_token_budget": 40000,
            "truncated": 1,
        }
    )
    assert usage["recorded"] is True
    assert usage["note_coverage_pct"] == 100.0
    assert usage["comment_coverage_pct"] == 26.6
    text = format_corpus_usage_text(usage)
    assert "250/250 篇笔记（100.0%）" in text
    assert "722/2715 条评论（26.6%）" in text
    assert "实际分块 4 块 / 上限 100 块" in text
    assert "存在语料截断" in text
    assert build_corpus_usage({"notes_count": 10, "comments_count": 20})["recorded"] is False


def test_normalize_backfills_template_platform_matrix_from_topics() -> None:
    doc = {
        "template_id": "reputation",
        "platform_stats": [
            {"platform": "xiaohongshu", "label": "小红书", "status": "ok"},
            {"platform": "bilibili", "label": "B站", "status": "ok"},
        ],
        "template_payload": {
            "sections": [
                {
                    "key": "summary_topics",
                    "title": "口碑概览",
                    "items": [
                        {
                            "item_key": "topic-price",
                            "title": "价格感知",
                            "payload": {
                                "dimension": "价格感知",
                                "topic": "整体售价偏高",
                                "platform_distribution": {"xiaohongshu": 2, "bilibili": 1},
                            },
                        },
                        {
                            "item_key": "topic-logistics",
                            "title": "物流",
                            "payload": {
                                "dimension": "物流",
                                "topic": "包装破损",
                                "platform_distribution": {"bilibili": 1},
                            },
                        },
                    ],
                }
            ]
        },
    }
    normalized = normalize_report_doc(doc)
    summary = normalized["cross_platform_summary"]
    assert summary["multi_platform"] is True
    assert summary["consensus_count"] == 1
    assert summary["platform_specific_count"] == 1
    assert summary["consensus"][0]["title"] == "价格感知：整体售价偏高"
    assert summary["platform_specific"][0] == {
        "rank": 2,
        "title": "物流：包装破损",
        "platform": "bilibili",
    }
    assert normalized["platform_matrix"][0]["scope"] == "consensus"


def test_cross_platform_report_pipeline_persists_scope(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime = make_runtime(tmp_path, sources=MULTI_SOURCES)
    settings = runtime.settings
    request = default_request(
        settings,
        keyword="宠物出行",
        platforms=["xiaohongshu", "bilibili"],
    )
    task = runtime.orchestrator.prepare_task(request, mode="run")
    task_id = task["id"]
    notes = [
        Note(
            note_id="xhs-n1",
            source="demo_xhs",
            platform="xiaohongshu",
            title="小红书笔记",
            content="带宠物坐高铁要办托运手续，流程不透明",
            content_hash="xhs-h1",
            collected_at="2026-12-16T00:00:00Z",
        ),
        Note(
            note_id="bili-n1",
            source="demo_bili",
            platform="bilibili",
            title="B站视频",
            content="视频讲了宠物出行托运攻略",
            content_type="video",
            content_hash="bili-h1",
            collected_at="2026-12-16T00:00:00Z",
        ),
    ]
    comments = [
        Comment(
            comment_id="xhs-c1",
            note_id="xhs-n1",
            source="demo_xhs",
            platform="xiaohongshu",
            content="带狗坐高铁只能托运，规则一点都不透明，希望有人整理流程",
            content_hash="xhs-ch1",
            collected_at="2026-12-16T00:00:00Z",
        ),
        Comment(
            comment_id="xhs-c2",
            note_id="xhs-n1",
            source="demo_xhs",
            platform="xiaohongshu",
            content="宠物托运价格区间太大了，问了三家都不一样",
            content_hash="xhs-ch2",
            collected_at="2026-12-16T00:00:00Z",
        ),
        Comment(
            comment_id="bili-c1",
            note_id="bili-n1",
            source="demo_bili",
            platform="bilibili",
            content="视频太长没有重点，宠物出行流程还是没讲清楚",
            content_hash="bili-ch1",
            collected_at="2026-12-16T00:00:00Z",
        ),
    ]
    repo = runtime.repo
    repo.save_notes_comments(task_id, notes, comments)
    repo.update_task(task_id, status="collected")

    async def fake_analysis_run(**kwargs):
        return AnalysisOutcome(
            pain_points=[
                PainPoint(
                    rank=1,
                    title="带宠乘车规则不透明",
                    description="多个平台都在抱怨托运和乘车规则不清晰",
                    frequency=2,
                    intensity=4,
                    solution_gap=4,
                    opportunity_score=86.0,
                    platform_distribution={"xiaohongshu": 1, "bilibili": 1},
                    platform_scope="consensus",
                    evidence=[
                        _ev("xiaohongshu", "xhs-c1"),
                        _ev("bilibili", "bili-c1"),
                    ],
                ),
                PainPoint(
                    rank=2,
                    title="托运价格不透明",
                    description="价格差异大",
                    frequency=1,
                    intensity=3,
                    solution_gap=4,
                    opportunity_score=72.0,
                    platform_distribution={"xiaohongshu": 1},
                    platform_scope="platform_specific",
                    evidence=[_ev("xiaohongshu", "xhs-c2")],
                ),
            ],
            models_used=["fake-model"],
            demo_mode=False,
        )

    async def fake_writer(*args, **kwargs):
        return None, True

    runtime.orchestrator.analyzer.run = fake_analysis_run  # type: ignore[method-assign]
    runtime.orchestrator._run_writer = fake_writer  # type: ignore[method-assign]
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    assert status == "partial_report"

    stored_points = repo.list_pain_points(task_id)
    assert [point.platform_scope for point in stored_points] == ["consensus", "platform_specific"]
    assert stored_points[0].platform_distribution == {"xiaohongshu": 1, "bilibili": 1}

    report = repo.get_report(task_id)
    assert report is not None
    doc = json.loads(report["json"])
    assert doc["platform_matrix"]
    summary = doc["cross_platform_summary"]
    assert summary["multi_platform"] is True
    assert summary["consensus_count"] == 1
    assert summary["platform_specific_count"] == 1
    assert doc["pain_points"][0]["platform_scope"] == "consensus"
    assert "跨平台共识痛点" in report["markdown"]
    assert "平台特有痛点" in report["markdown"]
    assert "平台差异矩阵" in report["markdown"]

    # 平台统计包含两个平台，且证据按平台可追溯
    assert {row["platform"] for row in doc["platform_stats"]} == {"xiaohongshu", "bilibili"}
    assert doc["pain_points"][0]["evidence"][1]["platform"] == "bilibili"
