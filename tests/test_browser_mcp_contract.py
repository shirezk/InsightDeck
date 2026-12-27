"""知乎 / 抖音本地 MCP stdio 契约测试：工具清单、参数校验与错误结构。"""

from __future__ import annotations

import asyncio
import sys

import pytest

from xhs_insight.adapters.mcp_client import MCPClient
from xhs_insight.config import SourceConfig
from xhs_insight.resilience.errors import AdapterError, ErrorType


def _client(platform: str) -> MCPClient:
    return MCPClient(
        SourceConfig(
            id=f"{platform}_free",
            type="mcp",
            platform=platform,
            transport="stdio",
            command=["python", "-m", f"xhs_insight.adapters.{platform}_mcp_server"],
            tools_allowlist=[
                "search_content",
                "get_comments",
                "session_status",
                "login_start",
                "login_status",
            ],
            timeout_s=10,
        ),
        connect_timeout=8.0,
    )


@pytest.mark.parametrize("platform", ["zhihu", "douyin"])
def test_browser_mcp_server_exposes_exact_readonly_tools(platform: str) -> None:
    async def run() -> None:
        client = _client(platform)
        try:
            await client.connect()
            assert set(client.tool_names) == {
                "search_content",
                "get_comments",
                "session_status",
                "login_start",
                "login_status",
            }
            assert not any(
                word in name
                for name in client.tool_names
                for word in ("post", "publish", "like", "follow", "comment_add", "send")
            )
            with pytest.raises(AdapterError):
                await client.call_tool("search_content", {}, 5.0)
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["zhihu", "douyin"])
def test_browser_mcp_server_returns_structured_errors_for_invalid_arguments(platform: str) -> None:
    async def run() -> None:
        client = _client(platform)
        valid_id = "zhihu:answer:123" if platform == "zhihu" else "douyin:7300000000000000000"
        cases = [
            ("search_content", {"keyword": "   ", "limit": 1, "page": 1}),
            ("search_content", {"keyword": "测试", "limit": 0, "page": 1}),
            ("search_content", {"keyword": "测试", "limit": 5, "page": 0}),
            ("get_comments", {"content_id": "bad id", "limit": 5, "page": 1}),
            ("get_comments", {"content_id": valid_id, "limit": 0, "page": 1}),
        ]
        try:
            await client.connect()
            for name, arguments in cases:
                with pytest.raises(AdapterError) as exc_info:
                    await client.call_tool(name, arguments, 5.0)
                assert exc_info.value.error_type == ErrorType.SCHEMA_INVALID
        finally:
            await client.close()

    asyncio.run(run())


def test_browser_mcp_lifespan_closes_worker_on_shutdown() -> None:
    from xhs_insight.adapters import douyin_mcp_server, zhihu_mcp_server

    class FakeWorker:
        def __init__(self) -> None:
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    async def run(module) -> None:
        worker = FakeWorker()
        module._worker = worker
        try:
            async with module._lifespan(None):
                assert worker.closed is False
            assert worker.closed is True
        finally:
            module._worker = None

    asyncio.run(run(zhihu_mcp_server))
    asyncio.run(run(douyin_mcp_server))


def test_zhihu_douyin_modules_importable_without_playwright() -> None:
    from xhs_insight.adapters import douyin_mcp_server, zhihu_mcp_server

    assert zhihu_mcp_server._tool_names() == [
        "get_comments",
        "login_start",
        "login_status",
        "search_content",
        "session_status",
    ]
    assert douyin_mcp_server._tool_names() == [
        "get_comments",
        "login_start",
        "login_status",
        "search_content",
        "session_status",
    ]
