"""OpenAny 网关评论兜底测试：搜索缺 xsec_token 时按 noteId 获取评论。"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from xhs_insight.adapters.mcp_client import MCPClient
from xhs_insight.adapters.openany import OpenAnyAdapter
from xhs_insight.config import SourceConfig
from xhs_insight.pipeline.normalize import Normalizer
from xhs_insight.resilience.errors import AdapterError, ErrorType


def _cfg(**overrides) -> SourceConfig:
    data = dict(
        id="openany_xhs",
        type="mcp",
        enabled=True,
        priority=0,
        transport="stdio",
        command=["x"],
        env={"OPENANY_API_KEY": "fake-key"},
        tools_allowlist=["search_notes", "get_comments", "get_tool_info"],
        timeout_s=10,
        gateway_comments_enabled=True,
        gateway_comments_max_pages=1,
    )
    data.update(overrides)
    return SourceConfig(**data)


def _gateway_response(comments: list[dict], *, has_more: bool = False, next_cursor: str | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "status": 200,
            "body": {
                "costUsd": 0.01,
                "output": {
                    "data": {
                        "comments": comments,
                        "hasMore": has_more,
                        "nextCursor": next_cursor,
                    },
                    "found": True,
                },
            },
        },
    )


def test_gateway_comments_parsed_and_normalized() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return _gateway_response(
            [
                {
                    "commentId": "c_1001",
                    "text": "宠物托运报价从三百到一千二都有，问了三家中介没说清包含什么。",
                    "likeCount": 12,
                    "createdUtc": 1763000000,
                    "nickname": "测试用户甲",
                },
                {
                    "commentId": "c_1002",
                    "text": "晕车药根本喂不进去，掰开嘴塞还被咬了一口。",
                    "likeCount": 6,
                    "createdUtc": 1763000000,
                    "nickname": "测试用户乙",
                },
            ]
        )

    cfg = _cfg()
    adapter = OpenAnyAdapter(
        cfg,
        Normalizer("salt", ["互粉互关"]),
        MCPClient(cfg),
        http_transport=httpx.MockTransport(handler),
    )
    comments = asyncio.run(adapter.get_comments("6b20c6fe000000001202bf5d", 10))
    assert len(comments) == 2
    assert comments[0].comment_id == "c_1001"
    assert comments[0].note_id == "6b20c6fe000000001202bf5d"
    assert comments[0].like_count == 12
    assert "宠物托运报价" in comments[0].content
    assert comments[1].comment_id == "c_1002"
    assert seen["url"] == "https://api.openany.si/v1/agent-apis/anyapi/v1/run/rednote.note_comments"
    assert seen["auth"] == "Bearer fake-key"
    assert seen["body"] == {"noteId": "6b20c6fe000000001202bf5d"}
    assert adapter.stats.raw_comments == 2


def test_gateway_comments_respects_max_pages_and_cursor() -> None:
    requests_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests_bodies.append(body)
        if "cursor" not in body:
            return _gateway_response(
                [{"commentId": "c1", "text": "第一条真实评论，描述宠物出行困扰。", "likeCount": 3}],
                has_more=True,
                next_cursor="cursor-2",
            )
        return _gateway_response(
            [
                {"commentId": "c2", "text": "第二条真实评论，描述托运价格不透明。", "likeCount": 2},
                {"commentId": "c3", "text": "第三条真实评论，描述酒店宠物友好问题。", "likeCount": 1},
            ],
            has_more=True,
            next_cursor="cursor-3",
        )

    cfg = _cfg(gateway_comments_max_pages=2)
    adapter = OpenAnyAdapter(
        cfg,
        Normalizer("salt", []),
        MCPClient(cfg),
        http_transport=httpx.MockTransport(handler),
    )
    comments = asyncio.run(adapter.get_comments("6b20c6fe000000001202bf5d", 20))
    assert [c.comment_id for c in comments] == ["c1", "c2", "c3"]
    assert len(requests_bodies) == 2
    assert requests_bodies[1]["cursor"] == "cursor-2"


def test_gateway_comments_insufficient_balance_maps_to_quota() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": {"code": "INSUFFICIENT_BALANCE", "message": "Available balance is below the fixed call price"}})

    cfg = _cfg()
    adapter = OpenAnyAdapter(
        cfg,
        Normalizer("salt", []),
        MCPClient(cfg),
        http_transport=httpx.MockTransport(handler),
    )
    with pytest.raises(AdapterError) as exc:
        asyncio.run(adapter.get_comments("6b20c6fe000000001202bf5d", 10))
    assert exc.value.error_type == ErrorType.QUOTA_EXCEEDED
