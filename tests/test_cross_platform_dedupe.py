"""跨平台重复内容去重测试：保留首次来源，避免重复计数。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from tests.conftest import default_request, make_runtime
from xhs_insight.models import Comment, Note

MULTI_SOURCES = [
    {"id": "demo_xhs", "type": "fixture", "enabled": True, "priority": 0, "platform": "xiaohongshu"},
    {"id": "demo_bili", "type": "fixture", "enabled": True, "priority": 1, "platform": "bilibili"},
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]


def _note(platform: str, source: str, note_id: str) -> Note:
    return Note(
        note_id=note_id,
        source=source,
        platform=platform,
        title="跨平台重复标题",
        content="这是一段完全相同的正文内容，用于验证跨平台去重保留首次来源并避免重复计数。",
        content_hash=f"hash-{platform}",
        author_hash="author-hash",
        collected_at="2026-12-17T00:00:00Z",
    )


def _comment(platform: str, source: str, note_id: str, comment_id: str) -> Comment:
    return Comment(
        comment_id=comment_id,
        note_id=note_id,
        source=source,
        platform=platform,
        content="跨平台重复评论内容用于验证去重时评论不会重复计数",
        content_hash=f"chash-{platform}",
        collected_at="2026-12-17T00:00:00Z",
    )


def test_cross_platform_duplicate_note_keeps_first_platform(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, sources=MULTI_SOURCES)
    task = runtime.orchestrator.prepare_task(
        default_request(
            runtime.settings,
            keyword="去重 测试",
            platforms=["xiaohongshu", "bilibili"],
        ),
        mode="collect",
    )
    added_first = runtime.orchestrator._save_with_dedupe(
        task["id"],
        [_note("xiaohongshu", "demo_xhs", "xhs-1")],
        [_comment("xiaohongshu", "demo_xhs", "xhs-1", "xhs-c1")],
    )
    assert added_first == (1, 1)

    added_second = runtime.orchestrator._save_with_dedupe(
        task["id"],
        [_note("bilibili", "demo_bili", "bili-1")],
        [_comment("bilibili", "demo_bili", "bili-1", "bili-c1")],
    )
    assert added_second == (0, 0)

    notes = runtime.repo.load_notes(task["id"])
    assert len(notes) == 1
    assert notes[0].platform == "xiaohongshu"
    assert notes[0].note_id == "xhs-1"
    comments = runtime.repo.load_comments(task["id"])
    assert len(comments) == 1
    assert comments[0].platform == "xiaohongshu"
    logs = runtime.orchestrator.logger.recent(limit=20, event="cross_platform_dedupe")
    assert any(task["id"] in (entry.get("detail") or "") for entry in logs)


def test_fixture_platforms_are_not_false_duplicates(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, sources=MULTI_SOURCES)
    request = default_request(
        runtime.settings,
        keyword="宠物 出行",
        platforms=["xiaohongshu", "bilibili"],
    )
    task = runtime.orchestrator.prepare_task(request, mode="collect")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "collected"
    notes = runtime.repo.load_notes(task["id"])
    assert {note.platform for note in notes} == {"xiaohongshu", "bilibili"}
    stats = {
        row["platform"]: row
        for row in json.loads(
            runtime.repo.get_task(task["id"])["platform_stats_json"]
        )
    }
    assert stats["xiaohongshu"]["notes"] == 14
    assert stats["bilibili"]["notes"] == 14
