"""本地知乎 MCP 服务包装器（只读 + 浏览器窗口登录）。

通过 stdio 运行：

    python -m xhs_insight.adapters.zhihu_mcp_server

工具：
- search_content / get_comments：只读采集
- session_status / login_start / login_status：本机登录态检查与登录窗口
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

try:  # MCP SDK v2
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # pragma: no cover - MCP SDK v1
    from mcp.server.fastmcp import FastMCP

from ..config import SourceConfig, load_settings
from .browser_worker import SCHEMA_INVALID, BrowserWorkerError, error_payload
from .zhihu_worker import ZhihuWorker

_worker: ZhihuWorker | None = None


@asynccontextmanager
async def _lifespan(_server: Any):
    """MCP 会话结束或 stdio 关闭时释放浏览器上下文与 Profile 锁。"""
    try:
        yield {}
    finally:
        worker = _worker
        if worker is not None:
            await worker.close()


mcp = FastMCP("zhihu", lifespan=_lifespan)


def _get_worker() -> ZhihuWorker:
    global _worker
    if _worker is None:
        source: SourceConfig | None = None
        try:
            settings = load_settings()
            source = settings.source("zhihu_free")
        except Exception:  # noqa: BLE001
            source = None
        if source is None:
            source = SourceConfig(id="zhihu_free", type="mcp", platform="zhihu")
        _worker = ZhihuWorker(source)
    return _worker


def _error_json(exc: BaseException) -> str:
    if isinstance(exc, BrowserWorkerError):
        return json.dumps(error_payload(exc.code, exc.message), ensure_ascii=False)
    return json.dumps(
        error_payload(SCHEMA_INVALID, f"知乎 worker 异常：{type(exc).__name__}"),
        ensure_ascii=False,
    )


@mcp.tool()
async def search_content(keyword: str, limit: int = 15, page: int = 1) -> str:
    """按关键词搜索知乎内容（只读）。"""
    try:
        result = await _get_worker().search_content(keyword, limit=limit, page=page)
        return json.dumps(result, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
async def get_comments(content_id: str, limit: int = 20, page: int = 1) -> str:
    """获取指定知乎回答/文章的评论（只读）。"""
    try:
        result = await _get_worker().get_comments(content_id, limit=limit, page=page)
        return json.dumps(result, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
async def session_status() -> str:
    """检查本机知乎浏览器 Profile 是否处于已登录状态（只读）。"""
    try:
        result = await _get_worker().session_status()
        return json.dumps(result, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
async def login_start() -> str:
    """打开可见浏览器登录窗口（不读取、不回显任何凭据）。"""
    try:
        result = await _get_worker().login_start()
        return json.dumps(result, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
async def login_status() -> str:
    """查询浏览器登录窗口的登录状态。"""
    try:
        result = await _get_worker().login_status()
        return json.dumps(result, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return json.dumps(
            {
                "status": "error",
                "logged_in": False,
                "message": (
                    exc.message if isinstance(exc, BrowserWorkerError) else f"知乎登录状态检查失败：{type(exc).__name__}"
                ),
            },
            ensure_ascii=False,
        )


def _tool_names() -> list[str]:
    return ["get_comments", "login_start", "login_status", "search_content", "session_status"]


if __name__ == "__main__":
    mcp.run(transport="stdio")
