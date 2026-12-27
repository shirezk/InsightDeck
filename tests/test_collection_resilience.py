"""采集阶段本地限流、平台质量门槛与微博时间解析测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from tests.conftest import default_request, make_runtime
from xhs_insight.adapters.base import AdapterFetchStats
from xhs_insight.config import SourceConfig
from xhs_insight.models import Comment, Note, PlatformQuota
from xhs_insight.pipeline.normalize import Normalizer, to_utc_iso
from xhs_insight.resilience.budget import Deadline


def test_partial_results_kept_when_local_rate_limit_hits_during_comments(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)

    class AllowFirstCalls:
        def __init__(self, allowed: int) -> None:
            self.allowed = allowed
            self.calls = 0

        async def acquire(self, source_id, clock, deadline=None, max_wait_s: float = 6.0) -> bool:
            self.calls += 1
            return self.calls <= self.allowed

    class StubAdapter:
        source_id = "stub_bili"
        stats = AdapterFetchStats()

        def __init__(self) -> None:
            self.transcript_calls: list[str] = []

        async def search_notes(self, keyword: str, limit: int) -> list[Note]:
            return [
                Note(
                    note_id="v1",
                    source="stub_bili",
                    platform="bilibili",
                    title="视频一",
                    content="简介一",
                    content_hash="h1",
                    collected_at="2026-12-17T00:00:00Z",
                ),
                Note(
                    note_id="v2",
                    source="stub_bili",
                    platform="bilibili",
                    title="视频二",
                    content="简介二",
                    content_hash="h2",
                    collected_at="2026-12-17T00:00:00Z",
                ),
            ]

        async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
            return [
                Comment(
                    comment_id=f"c-{note_id}",
                    note_id=note_id,
                    source="stub_bili",
                    platform="bilibili",
                    content="这是一条足够长的真实评论内容",
                    content_hash=f"hc-{note_id}",
                    collected_at="2026-12-17T00:00:00Z",
                )
            ]

        async def get_transcript(self, note_id: str) -> str | None:
            self.transcript_calls.append(note_id)
            return "字幕"

    # 允许 1 次搜索 + 1 条笔记的评论，第二条评论触及本地限流
    runtime.orchestrator.rate_limiter = AllowFirstCalls(2)
    adapter = StubAdapter()
    source = SourceConfig(
        id="stub_bili",
        type="mcp",
        platform="bilibili",
        transport="stdio",
        command=["python", "fake.py"],
        fetch_transcripts=True,
        transcript_max_notes=2,
    )
    request = default_request(
        runtime.settings,
        keyword="测试",
        max_notes=2,
        max_comments_per_note=5,
        max_total_comments=10,
    )
    notes, comments, _stats = asyncio.run(
        runtime.orchestrator._fetch_source(
            adapter, source, request, Deadline(runtime.clock, 60), is_fixture=False
        )
    )
    # 触及限流时不再丢弃已经拿到的搜索结果与评论
    assert [note.note_id for note in notes] == ["v1", "v2"]
    assert [comment.comment_id for comment in comments] == ["c-v1"]
    assert adapter.transcript_calls == []


def test_weibo_platform_quality_gate_defaults_and_quota_precedence(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    rate = runtime.settings.resilience.rate_limit.per_source
    assert rate.max_requests_per_minute == 60
    assert rate.max_requests_per_hour == 240
    assert rate.max_requests_per_day == 800
    override = runtime.settings.platform_quality_gates["weibo"]
    assert override.min_notes == 3
    assert override.min_total_comments == 30

    request = default_request(runtime.settings, keyword="独立开发 推广")
    scoped, gate = runtime.orchestrator._scoped_request(request, "weibo")
    assert gate.min_notes == 3
    assert gate.min_total_comments == 30
    assert gate.max_noise_ratio == runtime.settings.quality_gate.max_noise_ratio
    assert scoped.quality_gate.min_notes == 3

    # 请求级平台配额优先级高于配置默认值
    custom_request = default_request(
        runtime.settings,
        keyword="独立开发 推广",
        platform_quotas={"weibo": PlatformQuota(min_notes=5, min_total_comments=20)},
    )
    scoped_custom, gate_custom = runtime.orchestrator._scoped_request(custom_request, "weibo")
    assert gate_custom.min_notes == 5
    assert gate_custom.min_total_comments == 20
    assert scoped_custom.quality_gate.min_total_comments == 20


def test_weibo_quality_gate_passes_with_small_sample_and_fresh_dates(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    request = default_request(runtime.settings, keyword="独立开发 推广")
    _scoped, gate = runtime.orchestrator._scoped_request(request, "weibo")
    notes = [
        Note(
            note_id=f"w{i}",
            source="weibo_free",
            platform="weibo",
            title=f"微博内容 {i}",
            content="关于独立开发推广的真实讨论内容",
            published_at="2026-12-16T00:00:00Z",
            content_hash=f"n{i}",
            collected_at="2026-12-17T00:00:00Z",
        )
        for i in range(3)
    ]
    comments = [
        Comment(
            comment_id=f"c{i}",
            note_id=f"w{i % 3}",
            source="weibo_free",
            platform="weibo",
            content=f"这是一条有信息量的微博评论内容编号 {i}",
            created_at="2026-12-16T00:00:00Z",
            content_hash=f"ch{i}",
            collected_at="2026-12-17T00:00:00Z",
        )
        for i in range(40)
    ]
    from xhs_insight.pipeline.quality import evaluate_quality

    verdict = evaluate_quality(notes, comments, gate, now=runtime.clock.now())
    assert "insufficient" not in verdict.reasons
    assert "stale" not in verdict.reasons
    assert verdict.task_goal_met is True
    assert verdict.outcome.value == "success"


def test_weibo_twitter_style_timestamps_are_parsed() -> None:
    assert to_utc_iso("Mon Nov 10 00:46:16 +0800 2025") == "2025-11-09T16:46:16Z"
    assert to_utc_iso("Thu Dec 10 19:12:13 +0800 2026") == "2026-12-10T11:12:13Z"
    normalizer = Normalizer("test-salt", [])
    note = normalizer.finalize_note(
        source="weibo_free",
        platform="weibo",
        note_id="5231233730872448",
        title="独立开发推广",
        content="内容",
        published_at="Mon Nov 10 00:46:16 +0800 2025",
    )
    assert note is not None
    assert note.published_at == "2025-11-09T16:46:16Z"
