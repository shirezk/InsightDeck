"""阶段 B2 B站 / 微博免费 MCP 适配器测试（使用假 MCP 客户端，不访问外部网络）。"""

from __future__ import annotations

import asyncio
import json

import pytest

from xhs_insight.adapters.bilibili import BilibiliAdapter
from xhs_insight.adapters.mcp_client import MCPClient
from xhs_insight.adapters.weibo import WeiboAdapter
from xhs_insight.config import SourceConfig
from xhs_insight.pipeline.normalize import Normalizer
from xhs_insight.resilience.errors import AdapterError, ErrorType


class FakeMCPClient:
    def __init__(self, tool_names, responses):
        self.tool_names = list(tool_names)
        self.responses = responses
        self.calls = []
        self.closed = False

    async def connect(self):
        return None

    async def call_tool(self, name, arguments, timeout_s):
        self.calls.append((name, arguments))
        value = self.responses.get(name)
        if isinstance(value, Exception):
            raise value
        if callable(value):
            return value(arguments)
        return value

    async def call_tool_result(self, name, arguments, timeout_s):
        return await self.call_tool(name, arguments, timeout_s), []

    async def close(self):
        self.closed = True


def _normalizer() -> Normalizer:
    return Normalizer("test-salt", ["互粉", "打卡"])


def test_bilibili_adapter_search_comments_and_allowlist() -> None:
    client = FakeMCPClient(
        ["bili_search", "bili_comments", "bili_subtitle", "bili_check_credential", "bili_reply"],
        {
            "bili_check_credential": {"logged_in": True, "username": "测试用户"},
            "bili_search": {
                "keyword": "宠物出行",
                "count": 2,
                "videos": [
                    {
                        "bvid": "BV1TEST0001",
                        "aid": 1001,
                        "title": '<em class="keyword">宠物出行</em>避坑指南',
                        "author": "铲屎官UP",
                        "play": 25990,
                        "review": 173,
                        "danmaku": 80,
                        "duration": "05:20",
                        "description": "带狗坐高铁的完整流程与踩坑记录",
                    },
                    {
                        "bvid": "BV1TEST0002",
                        "aid": 1002,
                        "title": "宠物托运价格实测",
                        "author": "搬家日记",
                        "play": 8600,
                        "review": 54,
                        "danmaku": 20,
                        "description": "三家宠物托运报价对比",
                    },
                ],
            },
            "bili_comments": {
                "bvid": "BV1TEST0001",
                "count": 2,
                "comments": [
                    {
                        "rpid": 5001,
                        "user": "路过的猫奴",
                        "content": "带猫坐高铁完全不知道该办哪些证明，教程太少了",
                        "like": 128,
                        "time": 1700000000,
                        "top_replies": [
                            {"user": "热心网友", "content": "先打电话问车站检疫要求，别白跑", "like": 12}
                        ],
                    },
                    {
                        "rpid": 5002,
                        "user": "阿黄",
                        "content": "宠物托运费用不透明，问了三家价格都不一样",
                        "like": 66,
                        "time": 1700000100,
                    },
                ],
            },
            "bili_subtitle": {"bvid": "BV1TEST0001", "text": "宠物出行前要准备检疫证明和航空箱"},
        },
    )
    cfg = SourceConfig(
        id="bilibili_free",
        type="mcp",
        platform="bilibili",
        transport="stdio",
        command=["python", "fake.py"],
        tools_allowlist=["bili_search", "bili_comments", "bili_subtitle", "bili_check_credential"],
    )
    adapter = BilibiliAdapter(cfg, _normalizer(), client)

    async def scenario():
        health = await adapter.health_check()
        assert health.status == "ok"
        notes = await adapter.search_notes("宠物出行", 2)
        assert len(notes) == 2
        first = notes[0]
        assert first.platform == "bilibili"
        assert first.content_type == "video"
        assert first.note_id == "BV1TEST0001"
        assert first.title == "宠物出行避坑指南"
        assert first.liked == 25990
        assert first.commented == 173
        assert first.url == "https://www.bilibili.com/video/BV1TEST0001"

        comments = await adapter.get_comments("BV1TEST0001", 5)
        assert [c.comment_id for c in comments] == ["5001", "5001_reply_1", "5002"]
        assert all(c.platform == "bilibili" for c in comments)
        assert comments[0].like_count == 128
        assert comments[0].created_at == "2023-11-14T22:13:20Z"

        transcript = await adapter.get_transcript("BV1TEST0001")
        assert transcript == "宠物出行前要准备检疫证明和航空箱"

        # 写工具不在白名单，即使服务器暴露也必须拒绝
        with pytest.raises(AdapterError) as exc_info:
            await adapter._call("bili_reply", {"text": "x"})
        assert exc_info.value.error_type == ErrorType.POLICY_BLOCKED

        await adapter.close()
        assert client.closed is True

    asyncio.run(scenario())


def test_bilibili_adapter_requires_login_for_comments() -> None:
    client = FakeMCPClient(
        ["bili_check_credential", "bili_comments"],
        {
            "bili_check_credential": {
                "logged_in": False,
                "message": "未登录，请调用 bili_login 进行扫码登录",
            },
            "bili_comments": AdapterError("未登录B站！请先调用 bili_login", ErrorType.AUTH_REQUIRED),
        },
    )
    cfg = SourceConfig(
        id="bilibili_free",
        type="mcp",
        platform="bilibili",
        transport="stdio",
        command=["python", "fake.py"],
        tools_allowlist=["bili_check_credential", "bili_comments"],
    )
    adapter = BilibiliAdapter(cfg, _normalizer(), client)

    async def scenario():
        health = await adapter.health_check()
        assert health.status == "auth_required"
        # 未登录时跳过评论但保留搜索结果，让平台质量门槛标记降级
        assert await adapter.get_comments("BV1TEST0001", 3) == []
        assert adapter._comments_unavailable is True

    asyncio.run(scenario())


def test_bilibili_adapter_skips_comments_when_sdk_hides_auth_error() -> None:
    client = FakeMCPClient(
        ["bili_check_credential", "bili_comments"],
        {
            "bili_check_credential": {
                "logged_in": False,
                "message": "未登录，请调用 bili_login 进行扫码登录",
            },
            "bili_comments": AdapterError(
                "Error executing tool bili_comments", ErrorType.SCHEMA_INVALID
            ),
        },
    )
    cfg = SourceConfig(
        id="bilibili_free",
        type="mcp",
        platform="bilibili",
        transport="stdio",
        command=["python", "fake.py"],
        tools_allowlist=["bili_check_credential", "bili_comments"],
    )
    adapter = BilibiliAdapter(cfg, _normalizer(), client)

    async def scenario():
        assert await adapter.get_comments("BV1TEST0001", 3) == []
        assert adapter._comments_unavailable is True

    asyncio.run(scenario())


def test_weibo_adapter_search_comments_and_pagination() -> None:
    def comments_for_page(arguments):
        if arguments["page"] == 1:
            return [
                {
                    "id": 7001,
                    "text": "<b>宠物出行</b>酒店太难订了，写了宠物友好到店又拒收",
                    "created_at": "2026-12-15T10:00:00+08:00",
                    "source": "iPhone",
                    "user": {"id": 1, "screen_name": "带猫旅行"},
                    "like_count": 42,
                    "reply_count": 3,
                },
                {
                    "id": 7002,
                    "text": "宠物出行托运价格太乱了，问了三家三个价",
                    "created_at": "2026-12-15T11:00:00+08:00",
                    "source": "Android",
                    "user": {"id": 2, "screen_name": "阿柴"},
                },
            ]
        return [
            {
                "id": 7003,
                "text": "希望有人整理宠物出行避坑清单",
                "created_at": "2026-12-15T12:00:00+08:00",
                "user": {"screen_name": "小满"},
            }
        ]

    client = FakeMCPClient(
        ["search_content", "get_comments", "get_trendings"],
        {
            "get_trendings": [{"id": 1, "trending": 100, "description": "测试热搜", "url": ""}],
            "search_content": [
                {
                    "id": 5280843316601672,
                    "text": '<a href="https://m.weibo.cn/p/index">#宠物出行#</a> 带猫住酒店被拒了，太折腾',
                    "created_at": "2026-12-15T09:00:00+08:00",
                    "user": {"id": 10, "screen_name": "铲屎官日记"},
                    "comments_count": 12,
                    "attitudes_count": 1362,
                    "reposts_count": 88,
                },
                {
                    "id": 5280810116843411,
                    "text": "宠物出行经验分享：托运报价一定要提前问清楚包含什么",
                    "created_at": "2026-12-15T08:00:00+08:00",
                    "user": {"screen_name": "旅行喵"},
                    "comments_count": 5,
                    "attitudes_count": 200,
                    "reposts_count": 9,
                },
            ],
            "get_comments": comments_for_page,
        },
    )
    cfg = SourceConfig(
        id="weibo_free",
        type="mcp",
        platform="weibo",
        transport="stdio",
        command=["python", "-m", "fake"],
        tools_allowlist=["search_content", "get_comments", "get_trendings"],
    )
    adapter = WeiboAdapter(cfg, _normalizer(), client)

    async def scenario():
        health = await adapter.health_check()
        assert health.status == "ok"
        notes = await adapter.search_notes("宠物出行", 2)
        assert len(notes) == 2
        first = notes[0]
        assert first.platform == "weibo"
        assert first.content_type == "post"
        assert first.note_id == "5280843316601672"
        assert first.title.startswith("#宠物出行# 带猫住酒店")
        assert first.liked == 1362
        assert first.collected == 88
        assert first.commented == 12
        assert first.url == "https://m.weibo.cn/detail/5280843316601672"

        comments = await adapter.get_comments("5280843316601672", 25)
        assert [c.comment_id for c in comments] == ["7001", "7002", "7003"]
        assert all(c.platform == "weibo" for c in comments)
        assert comments[0].like_count == 42
        assert "<b>" not in comments[0].content

        calls = [name for name, _args in client.calls]
        assert calls.count("get_comments") == 2
        await adapter.close()
        assert client.closed is True

    asyncio.run(scenario())


def test_bilibili_adapter_skips_transcript_when_auth_missing() -> None:
    client = FakeMCPClient(
        ["bili_check_credential", "bili_subtitle"],
        {
            "bili_check_credential": {
                "logged_in": False,
                "message": "未登录，请调用 bili_login 进行扫码登录",
            },
            "bili_subtitle": AdapterError(
                "Error executing tool bili_subtitle", ErrorType.SCHEMA_INVALID
            ),
        },
    )
    cfg = SourceConfig(
        id="bilibili_free",
        type="mcp",
        platform="bilibili",
        transport="stdio",
        command=["python", "fake.py"],
        tools_allowlist=["bili_check_credential", "bili_subtitle"],
    )
    adapter = BilibiliAdapter(cfg, _normalizer(), client)

    async def scenario():
        assert await adapter.get_transcript("BV1TEST0001") is None
        assert adapter._transcript_unavailable is True
        assert await adapter.get_transcript("BV1TEST0002") is None
        assert len([name for name, _ in client.calls if name == "bili_subtitle"]) == 1

    asyncio.run(scenario())


def test_mcp_client_unwraps_sdk_v2_result_envelope() -> None:
    assert MCPClient._unwrap_result_payload({"result": json.dumps({"videos": []})}) == {"videos": []}
    assert MCPClient._unwrap_result_payload({"result": "[1, 2]"}) == [1, 2]
    assert MCPClient._unwrap_result_payload({"result": "普通文本"}) == {"_text": "普通文本"}
    assert MCPClient._unwrap_result_payload({"videos": []}) == {"videos": []}
