"""阶段 C2 视频字幕 / 转写进入语料与证据校验测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from tests.conftest import default_request, make_runtime
from xhs_insight.adapters.base import AdapterFetchStats
from xhs_insight.config import SourceConfig
from xhs_insight.models import Comment, Evidence, Note
from xhs_insight.pipeline.corpus import build_corpus, verify_evidence
from xhs_insight.pipeline.demo_analyzer import DemoRuleExtractor
from xhs_insight.resilience.budget import Deadline


def test_transcript_enters_corpus_and_supports_evidence_verification() -> None:
    note = Note(
        note_id="BV1TRANSCRIPT",
        source="bilibili_free",
        platform="bilibili",
        title="带宠出行实测",
        content="视频简介里只写了大概",
        content_type="video",
        transcript="这次带宠物出行最深的感受是托运价格太乱，问了五家报价都不一样，希望有人整理清楚流程。",
        content_hash="transcript-hash",
        collected_at="2026-12-16T00:00:00Z",
    )
    comment = Comment(
        comment_id="c1",
        note_id=note.note_id,
        source="bilibili_free",
        platform="bilibili",
        content="确实，宠物托运费用完全不透明",
        content_hash="comment-hash",
        collected_at="2026-12-16T00:00:00Z",
    )
    corpus = build_corpus([note], [comment], chunk_token_budget=10000, max_chunks=5)
    assert not corpus.truncated
    key = ("note", "bilibili", note.note_id)
    assert key in corpus.text_lookup
    assert "托运价格太乱" in corpus.text_lookup[key]
    assert "视频字幕/转写" in corpus.chunks[0].text

    kept, total, passed = verify_evidence(
        [
            Evidence(
                type="note",
                id=note.note_id,
                quote="托运价格太乱，问了五家报价都不一样",
                platform="bilibili",
            )
        ],
        corpus.text_lookup,
    )
    assert (total, passed) == (1, 1)
    assert kept[0].platform == "bilibili"

    # 演示规则抽取器也能从字幕文本中抽取痛点并保留平台
    extractor = DemoRuleExtractor("宠物出行")
    result = extractor.extract(corpus.chunks[0])
    assert result.items
    assert any(item.evidence[0].platform == "bilibili" for item in result.items)
    for item in result.items:
        verified, _, count = verify_evidence(item.evidence, corpus.text_lookup)
        assert count >= 1 and verified


def test_fetch_source_collects_transcripts_only_when_enabled(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)

    class StubTranscriptAdapter:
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
                    content_type="video",
                    content_hash="h1",
                    collected_at="2026-12-16T00:00:00Z",
                ),
                Note(
                    note_id="v2",
                    source="stub_bili",
                    platform="bilibili",
                    title="视频二",
                    content="简介二",
                    content_type="video",
                    content_hash="h2",
                    collected_at="2026-12-16T00:00:00Z",
                ),
            ]

        async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
            return []

        async def get_transcript(self, note_id: str) -> str | None:
            self.transcript_calls.append(note_id)
            if note_id == "v1":
                return "视频字幕：宠物托运一定要提前问清楚报价包含什么，电话 13800138000 谨防中介。"
            return None

    request = default_request(
        runtime.settings,
        keyword="宠物出行",
        max_notes=2,
        max_comments_per_note=0,
        max_total_comments=0,
    )
    deadline = Deadline(runtime.clock, 60)

    enabled_src = SourceConfig(
        id="stub_bili",
        type="fixture",
        platform="bilibili",
        fetch_transcripts=True,
        transcript_max_notes=1,
    )
    adapter = StubTranscriptAdapter()
    notes, _comments, _stats = asyncio.run(
        runtime.orchestrator._fetch_source(adapter, enabled_src, request, deadline, is_fixture=True)
    )
    assert adapter.transcript_calls == ["v1"]
    assert notes[0].transcript is not None
    assert "宠物托运一定要提前问清楚报价" in notes[0].transcript
    assert "13800138000" not in notes[0].transcript  # 转写同样经过脱敏
    assert notes[1].transcript is None

    disabled_src = SourceConfig(
        id="stub_bili",
        type="fixture",
        platform="bilibili",
        fetch_transcripts=False,
    )
    adapter2 = StubTranscriptAdapter()
    notes2, _comments2, _stats2 = asyncio.run(
        runtime.orchestrator._fetch_source(
            adapter2, disabled_src, request, Deadline(runtime.clock, 60), is_fixture=True
        )
    )
    assert adapter2.transcript_calls == []
    assert all(note.transcript is None for note in notes2)


def test_manual_import_accepts_transcript_and_content_type(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    task = runtime.orchestrator.prepare_task(
        default_request(runtime.settings, keyword="宠物出行"), mode="run"
    )
    runtime.repo.update_task(
        task["id"],
        status="needs_manual_input",
        degraded=1,
        fallback_reason="ALL_SOURCES_FAILED",
    )
    payload = {
        "notes": [
            {
                "note_id": "v_manual_1",
                "title": "带宠出行视频",
                "content": "视频简介",
                "content_type": "video",
                "transcript": "字幕内容：带宠物坐高铁需要提前办理检疫证明，很多车站流程不透明。",
            }
        ],
        "comments": [],
    }
    result = runtime.orchestrator.import_data(
        task_id=task["id"],
        filename="video.json",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        fmt="auto",
    )
    assert result.notes_imported == 1
    notes = runtime.repo.load_notes(task["id"])
    assert notes[0].platform == "manual"
    assert notes[0].content_type == "video"
    assert notes[0].transcript and "检疫证明" in notes[0].transcript
