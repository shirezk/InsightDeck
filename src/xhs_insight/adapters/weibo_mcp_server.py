"""本地微博 MCP 服务包装器（基于 MIT 许可的 mcp-server-weibo 访客接口爬虫）。

上游 mcp-server-weibo 自带 fastmcp 依赖；为了复用项目已有的 MCP SDK 并避免
版本冲突，这里用项目 SDK 暴露同样的只读工具。通过 stdio 运行：

    python -m xhs_insight.adapters.weibo_mcp_server
"""

from __future__ import annotations

import json
from typing import Any

try:  # MCP SDK v2
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # pragma: no cover - MCP SDK v1
    from mcp.server.fastmcp import FastMCP

from mcp_server_weibo.weibo import WeiboCrawler

from ..weibo_login import weibo_cookie_file

mcp = FastMCP("weibo")
_crawler: WeiboCrawler | None = None


def _get_crawler() -> WeiboCrawler:
    global _crawler
    if _crawler is None:
        # 读取扫码登录保存的本机会话：已登录时可翻页；无会话/失效时上游会自动回退访客 Cookie
        _crawler = WeiboCrawler(
            cookie_file=weibo_cookie_file(),
            load_persisted_session=True,
        )
    return _crawler


def _dump(items: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in items or []:
        if hasattr(item, "model_dump"):
            result.append(item.model_dump(mode="json"))
        elif isinstance(item, dict):
            result.append(item)
    return result


@mcp.tool()
async def search_content(keyword: str, limit: int = 15, page: int = 1) -> str:
    """按关键词搜索微博内容（只读）。"""
    items = await _get_crawler().search_content(keyword, limit, page)
    return json.dumps(_dump(items), ensure_ascii=False)


@mcp.tool()
async def get_comments(feed_id: str, page: int = 1) -> str:
    """获取指定微博的评论（只读）。"""
    items = await _get_crawler().get_comments(str(feed_id), page)
    return json.dumps(_dump(items), ensure_ascii=False)


@mcp.tool()
async def get_trendings(limit: int = 15) -> str:
    """获取微博热搜榜（只读）。"""
    items = await _get_crawler().get_trendings(limit)
    return json.dumps(_dump(items), ensure_ascii=False)


@mcp.tool()
async def search_topics(keyword: str, limit: int = 15, page: int = 1) -> str:
    """按关键词搜索微博话题（只读）。"""
    items = await _get_crawler().search_topics(keyword, limit, page)
    return json.dumps(_dump(items), ensure_ascii=False)


@mcp.tool()
async def session_status() -> str:
    """检查本机保存的微博扫码登录会话是否仍然有效（只读）。"""
    session = await _get_crawler().get_session()
    return json.dumps(
        {
            "logged_in": bool(session),
            "uid": str((session or {}).get("uid") or ""),
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
