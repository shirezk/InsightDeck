"""假 MCP Server：验证 MCPClient / OpenAnyAdapter 的 stdio 集成（兼容 mcp 2.x）。"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("fake-xhs-mcp")
CONTRACTED: set[str] = set()


@mcp.tool()
def get_tool_info(tool_name: str) -> dict[str, Any]:
    """模拟 OpenAny 契约查询：必须先调用它，数据工具才能执行。"""
    CONTRACTED.add(tool_name)
    return {"tool_name": tool_name, "pricing": {"mode": "fixed", "price_micro_usd": "12000"}}


def _contract_error(tool_name: str) -> dict[str, Any] | None:
    if tool_name not in CONTRACTED:
        return {
            "error": {
                "code": "openany_core_contract_required",
                "message": "Read get_tool_info before executing.",
            }
        }
    return None


@mcp.tool()
def search_notes(query: str) -> dict[str, Any]:
    """返回一组假的笔记搜索结果。"""
    blocked = _contract_error("search_notes")
    if blocked:
        return blocked
    return {
        "notes": [
            {
                "noteId": "64f0a1b2c3d4e5f6a7b8c9d0",
                "title": f"{query} 真实体验记录",
                "description": "带宠物出行踩了很多坑，托运价格不透明，高铁也不让进车厢。",
                "authorNickname": "测试作者甲",
                "likeCount": 320,
                "collectCount": 88,
                "commentCount": 42,
                "createdUtc": 1763000000,
                "url": "https://www.xiaohongshu.com/explore/64f0a1b2c3d4e5f6a7b8c9d0?xsec_token=secret-token",
                "xsecToken": "secret-token",
            }
        ]
    }


@mcp.tool()
def get_comments(
    url: str | None = None,
    note_id: str | None = None,
    xsec_token: str | None = None,
    allow_fallback: bool = True,
    max_total_cost_usd: str | None = None,
) -> dict[str, Any]:
    """返回假的评论样本。"""
    blocked = _contract_error("get_comments")
    if blocked:
        return blocked
    return {
        "comments": [
            {
                "id": "c_1001",
                "content": "宠物托运报价从三百到一千二都有，问了三家中介没说清包含什么。",
                "likes": 12,
                "created_at": "2026-11-02",
                "user": {"nickname": "测试用户乙"},
            },
            {
                "id": "c_1002",
                "content": "晕车药根本喂不进去，掰开嘴塞还被咬了一口。",
                "likes": 6,
                "created_at": "2026-11-03",
                "user": {"nickname": "测试用户丙"},
            },
        ]
    }


if __name__ == "__main__":
    mcp.run("stdio")
