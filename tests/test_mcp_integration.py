"""MCP stdio 集成测试：使用假 MCP Server 验证 MCPClient 与 OpenAnyAdapter。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from xhs_insight.adapters.mcp_client import MCPClient, _is_loopback_url  # noqa: E402
from xhs_insight.adapters.openany import OpenAnyAdapter  # noqa: E402
from xhs_insight.config import SourceConfig  # noqa: E402
from xhs_insight.pipeline.normalize import Normalizer  # noqa: E402
from xhs_insight.resilience.clock import FakeClock  # noqa: E402

FAKE_SERVER = Path(__file__).resolve().parent / "fakes" / "fake_mcp_server.py"


def _source_config() -> SourceConfig:
    return SourceConfig(
        id="openany_xhs",
        type="mcp",
        enabled=True,
        priority=0,
        transport="stdio",
        command=[sys.executable, str(FAKE_SERVER)],
        env={"OPENANY_API_KEY": "fake-key"},
        tools_allowlist=["search_notes", "get_comments", "get_tool_info"],
        timeout_s=15,
        max_total_cost_usd_per_call=0.5,
    )


def test_loopback_mcp_url_detection() -> None:
    assert _is_loopback_url("http://127.0.0.1:18060/mcp")
    assert _is_loopback_url("http://localhost:8000/mcp")
    assert _is_loopback_url("http://[::1]:8000/mcp")
    assert not _is_loopback_url("https://mcp.example.com/mcp")


def test_extract_images_from_mcp_tool_result() -> None:
    from types import SimpleNamespace

    result = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text="请扫码"),
            SimpleNamespace(type="image", mimeType="image/png", data="QUJD"),
            {"type": "image", "mime_type": "image/jpeg", "data": "REVG"},
            {"type": "text", "text": "ignored"},
        ]
    )
    assert MCPClient._extract_images(result) == [
        {"mime_type": "image/png", "data": "QUJD"},
        {"mime_type": "image/jpeg", "data": "REVG"},
    ]


def test_mcp_client_lists_tools_and_calls_tool() -> None:
    cfg = SourceConfig(
        id="fake_mcp",
        type="mcp",
        enabled=True,
        priority=0,
        transport="stdio",
        command=[sys.executable, str(FAKE_SERVER)],
        tools_allowlist=["search_notes"],
    )
    client = MCPClient(cfg)

    async def run():
        await client.connect()
        try:
            assert "search_notes" in client.tool_names
            assert "get_comments" in client.tool_names
            contract = await client.call_tool("get_tool_info", {"tool_name": "search_notes"}, 10)
            assert contract["tool_name"] == "search_notes"
            payload = await client.call_tool("search_notes", {"query": "宠物 出行"}, 10)
            assert payload["notes"][0]["noteId"] == "64f0a1b2c3d4e5f6a7b8c9d0"
        finally:
            await client.close()

    asyncio.run(run())


def test_openany_adapter_normalizes_and_masks() -> None:
    cfg = _source_config()
    normalizer = Normalizer("test-salt", ["互粉互关"])
    client = MCPClient(cfg)
    adapter = OpenAnyAdapter(cfg, normalizer, client)

    async def run():
        try:
            notes = await adapter.search_notes("宠物 出行", 10)
            assert len(notes) == 1
            note = notes[0]
            assert note.note_id == "64f0a1b2c3d4e5f6a7b8c9d0"
            assert note.source == "openany_xhs"
            assert "宠物 出行" in note.title
            assert note.author_hash and len(note.author_hash) == 64
            assert "xsec_token" not in (note.url or "")
            assert note.url == "https://www.xiaohongshu.com/explore/64f0a1b2c3d4e5f6a7b8c9d0"
            comments = await adapter.get_comments(note.note_id, 10)
            assert len(comments) == 2
            assert comments[0].comment_id == "c_1001"
            assert comments[0].note_id == note.note_id
            assert comments[0].like_count == 12
            assert adapter.stats.raw_notes == 1
            assert adapter.stats.raw_comments == 2
        finally:
            await adapter.close()

    asyncio.run(run())
