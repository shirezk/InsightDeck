"""xpzouying/xiaohongshu-mcp v2.8.0 响应结构解析测试。"""

from __future__ import annotations

import asyncio

from xhs_insight.adapters.xpzouying import XpzouyingAdapter
from xhs_insight.config import SourceConfig
from xhs_insight.pipeline.normalize import Normalizer

NOTE_ID = "64f0a1b2c3d4e5f6a7b8c9d0"
NOTE_ID_2 = "64f0a1b2c3d4e5f6a7b8c9d1"
XSEC_TOKEN = "ABExampleXsecToken5678"
XSEC_TOKEN_2 = "ABExampleXsecToken9999"


class DummyMCPClient:
    def __init__(self) -> None:
        self.tool_names = ["check_login_status", "search_feeds", "get_feed_detail"]
        self.tools = {
            "search_feeds": {"properties": ["keyword", "filters"]},
            "get_feed_detail": {
                "properties": [
                    "feed_id",
                    "xsec_token",
                    "load_all_comments",
                    "limit",
                    "click_more_replies",
                ]
            },
        }
        self.calls: list[tuple[str, dict, float]] = []

    async def connect(self) -> None:
        return None

    def tool_properties(self, tool_name: str) -> list[str]:
        info = self.tools.get(tool_name)
        return list(info.get("properties") or []) if info else []

    def pick_param(self, tool_name: str, candidates: list[str], default: str) -> str:
        properties = self.tool_properties(tool_name)
        for candidate in candidates:
            if candidate in properties:
                return candidate
        return default

    async def call_tool(self, name: str, arguments: dict, timeout_s: float):
        self.calls.append((name, arguments, timeout_s))
        if name == "search_feeds":
            filters = arguments.get("filters") or {}
            if filters.get("sort_by") == "最多点赞":
                item = {
                    "id": NOTE_ID_2,
                    "xsecToken": XSEC_TOKEN_2,
                    "modelType": "note",
                    "noteCard": {
                        "type": "normal",
                        "displayTitle": "宠物友好民宿押金规则避坑",
                        "user": {"userId": "u3", "nickname": "旅行铲屎官"},
                        "interactInfo": {
                            "likedCount": "88",
                            "collectedCount": "9",
                            "commentCount": "12",
                        },
                    },
                }
            else:
                item = {
                    "id": NOTE_ID,
                    "xsecToken": XSEC_TOKEN,
                    "modelType": "note",
                    "noteCard": {
                        "type": "normal",
                        "displayTitle": "带狗打车被拒载三次的真实经历",
                        "user": {"userId": "u1", "nickname": "铲屎官甲"},
                        "interactInfo": {
                            "likedCount": "1.2万",
                            "collectedCount": "34",
                            "commentCount": "56",
                        },
                    },
                }
            return {"search": {"feeds": {"_value": [item]}}}
        if name == "get_feed_detail":
            return {
                "note": {"noteId": NOTE_ID, "title": "带狗打车被拒载三次的真实经历"},
                "comments": {
                    "list": [
                        {
                            "id": "cmt_1001",
                            "noteId": NOTE_ID,
                            "content": "宠物托运报价从三百到一千二都有，问了三家中介没说清包含什么。",
                            "likeCount": "12",
                            "createTime": 1763000000000,
                            "userInfo": {"userId": "u2", "nickname": "用户乙"},
                        }
                    ],
                    "cursor": "",
                    "hasMore": False,
                },
            }
        raise AssertionError(f"unexpected tool {name}")

    async def close(self) -> None:
        return None


def test_search_feeds_and_feed_detail_v28_parsing() -> None:
    cfg = SourceConfig(
        id="xpzouying_xhs",
        type="mcp",
        enabled=True,
        priority=1,
        transport="http",
        url="http://127.0.0.1:18060/mcp",
        tools_allowlist=["check_login_status", "search_feeds", "get_feed_detail"],
        timeout_s=10,
    )
    client = DummyMCPClient()
    adapter = XpzouyingAdapter(cfg, Normalizer("salt", []), client)  # type: ignore[arg-type]

    notes = asyncio.run(adapter.search_notes("宠物 出行", 1))
    assert len(notes) == 1
    note = notes[0]
    assert note.note_id == NOTE_ID
    assert note.title == "带狗打车被拒载三次的真实经历"
    assert note.liked == 12000
    assert note.collected == 34
    assert note.commented == 56
    assert client.calls[0][0] == "search_feeds"
    assert client.calls[0][1]["keyword"] == "宠物 出行"

    comments = asyncio.run(adapter.get_comments(NOTE_ID, 10))
    assert len(comments) == 1
    assert comments[0].comment_id == "cmt_1001"
    assert "宠物托运报价" in comments[0].content
    assert comments[0].like_count == 12
    assert comments[0].created_at is not None
    call_name, call_args, _ = client.calls[1]
    assert call_name == "get_feed_detail"
    assert call_args["feed_id"] == NOTE_ID
    assert call_args["xsec_token"] == XSEC_TOKEN
    assert call_args["load_all_comments"] is False
    assert adapter.stats.raw_comments == 1


def test_search_expands_filter_variants_until_limit() -> None:
    cfg = SourceConfig(
        id="xpzouying_xhs",
        type="mcp",
        enabled=True,
        priority=1,
        transport="http",
        url="http://127.0.0.1:18060/mcp",
        tools_allowlist=["check_login_status", "search_feeds", "get_feed_detail"],
        timeout_s=10,
    )
    client = DummyMCPClient()
    adapter = XpzouyingAdapter(cfg, Normalizer("salt", []), client)  # type: ignore[arg-type]

    notes = asyncio.run(adapter.search_notes("宠物 出行", 2))
    assert [n.note_id for n in notes] == [NOTE_ID, NOTE_ID_2]
    search_calls = [c for c in client.calls if c[0] == "search_feeds"]
    assert len(search_calls) == 2
    assert "filters" not in search_calls[0][1]
    assert search_calls[1][1]["filters"] == {"sort_by": "最多点赞"}
    assert adapter._handles[NOTE_ID]["xsec_token"] == XSEC_TOKEN
    assert adapter._handles[NOTE_ID_2]["xsec_token"] == XSEC_TOKEN_2


def test_feed_detail_backfills_note_content_from_data_wrapper() -> None:
    class DetailClient(DummyMCPClient):
        async def call_tool(self, name: str, arguments: dict, timeout_s: float):
            self.calls.append((name, arguments, timeout_s))
            if name == "search_feeds":
                return {
                    "feeds": [
                        {
                            "id": NOTE_ID,
                            "xsecToken": XSEC_TOKEN,
                            "noteCard": {
                                "displayTitle": "想送瓶香水但不知道选啥",
                                "user": {"nickname": "小明"},
                                "interactInfo": {"likedCount": "3", "commentCount": "20"},
                            },
                        }
                    ],
                    "count": 1,
                }
            if name == "get_feed_detail":
                return {
                    "feed_id": NOTE_ID,
                    "data": {
                        "note": {
                            "noteId": NOTE_ID,
                            "title": "想送瓶香水但不知道选啥",
                            "desc": "之前送过兰蔻奇迹，我自己选了宝格丽白晶 #女士香水#",
                            "time": 1794654182000,
                            "user": {"nickname": "小明"},
                            "interactInfo": {"likedCount": "3", "commentCount": "20"},
                        },
                        "comments": {
                            "list": [
                                {
                                    "id": "cmt_2001",
                                    "content": "兰蔻奇迹很好闻",
                                    "likeCount": "1",
                                    "userInfo": {"nickname": "小红"},
                                }
                            ],
                            "hasMore": False,
                        },
                    },
                }
            raise AssertionError(f"unexpected tool {name}")

    cfg = SourceConfig(
        id="xpzouying_xhs",
        type="mcp",
        enabled=True,
        priority=1,
        transport="http",
        url="http://127.0.0.1:18060/mcp",
        tools_allowlist=["check_login_status", "search_feeds", "get_feed_detail"],
        timeout_s=10,
    )
    adapter = XpzouyingAdapter(cfg, Normalizer("salt", []), DetailClient())  # type: ignore[arg-type]
    notes = asyncio.run(adapter.search_notes("送女生香水品牌", 1))
    assert len(notes) == 1
    assert notes[0].content == ""
    comments = asyncio.run(adapter.get_comments(NOTE_ID, 10))
    assert [item.comment_id for item in comments] == ["cmt_2001"]
    assert "兰蔻奇迹" in notes[0].content
    assert "宝格丽白晶" in notes[0].content
    assert notes[0].published_at is not None
    assert notes[0].content_hash
