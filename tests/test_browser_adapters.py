"""知乎 / 抖音适配器映射、健康状态与错误测试。"""

from __future__ import annotations

import asyncio

import pytest

from xhs_insight.adapters.douyin import DouyinAdapter
from xhs_insight.adapters.weibo import WeiboAdapter
from xhs_insight.adapters.zhihu import ZhihuAdapter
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


def _source(source_id: str, platform: str) -> SourceConfig:
    return SourceConfig(
        id=source_id,
        type="mcp",
        platform=platform,
        transport="stdio",
        command=["python", "-m", f"xhs_insight.adapters.{platform}_mcp_server"],
        tools_allowlist=["search_content", "get_comments", "session_status", "login_start", "login_status"],
        timeout_s=30,
    )


def test_zhihu_adapter_search_mapping_and_invalid_items() -> None:
    client = FakeMCPClient(
        ["search_content", "get_comments", "session_status"],
        {
            "search_content": {
                "items": [
                    {
                        "id": "200",
                        "type": "answer",
                        "question_id": "100",
                        "title": "人体工学椅怎么选",
                        "content": "<p>后仰休息时腰托悬空，坐久了很难受</p>",
                        "author": "Alice",
                        "url": "https://www.zhihu.com/question/100/answer/200",
                        "published_at": "2026-12-16T09:00:00+08:00",
                        "voteup_count": 10,
                        "comment_count": 2,
                    },
                    {
                        "id": "200",
                        "type": "answer",
                        "question_id": "100",
                        "title": "重复条目",
                        "content": "重复内容",
                    },
                    {
                        "id": "201",
                        "type": "answer",
                        "question_id": "101",
                        "title": "空正文",
                        "content": "",
                    },
                    {
                        "id": "300",
                        "type": "article",
                        "title": "办公椅避坑",
                        "content": "预算有限时难辨卖点与真伪优惠",
                        "author": {"name": "Bob"},
                        "url": "https://evil.example.com/x",
                    },
                    {"id": "400", "type": "video", "title": "不支持类型", "content": "x"},
                ]
            }
        },
    )
    adapter = ZhihuAdapter(_source("zhihu_free", "zhihu"), _normalizer(), client)
    notes = asyncio.run(adapter.search_notes("人体工学椅", limit=5))
    assert len(notes) == 2
    first = notes[0]
    assert first.note_id == "zhihu:answer:200"
    assert first.platform == "zhihu"
    assert first.content_type == "answer"
    assert "<p>" not in first.content and "腰托悬空" in first.content
    assert first.author_hash and first.author_hash != "Alice"
    assert first.liked == 10 and first.commented == 2
    assert first.url == "https://www.zhihu.com/question/100/answer/200"
    second = notes[1]
    assert second.note_id == "zhihu:article:300"
    assert second.content_type == "article"
    assert second.url == "https://zhuanlan.zhihu.com/p/300"
    args = client.calls[0][1]
    assert args == {"keyword": "人体工学椅", "limit": 5, "page": 1}
    assert adapter.stats.raw_notes == 5
    assert adapter.stats.invalid_notes == 2


def test_zhihu_adapter_comments_pagination_and_limit_zero() -> None:
    pages = {
        1: {
            "items": [
                {"id": "zhihu:comment:1", "content": "评论一", "author": "A", "like_count": 3},
                {"id": "2", "content": "评论二", "author": "B", "like_count": 1},
            ],
            "page": 1,
            "has_more": True,
        },
        2: {
            "items": [
                {"id": "2", "content": "评论二", "author": "B", "like_count": 1},
                {"id": "3", "content": "评论三", "author": "C", "like_count": 0},
                {"id": "4", "content": "", "author": "D"},
            ],
            "page": 2,
            "has_more": False,
        },
    }

    def responder(args):
        return pages[int(args.get("page") or 1)]

    client = FakeMCPClient(["get_comments"], {"get_comments": responder})
    adapter = ZhihuAdapter(_source("zhihu_free", "zhihu"), _normalizer(), client)
    comments = asyncio.run(adapter.get_comments("zhihu:answer:200", limit=25))
    assert [item.comment_id for item in comments] == [
        "zhihu:comment:1",
        "zhihu:comment:2",
        "zhihu:comment:3",
    ]
    assert [item.note_id for item in comments] == ["zhihu:answer:200"] * 3
    assert comments[0].like_count == 3
    assert [call[1]["page"] for call in client.calls] == [1, 2]
    assert adapter.stats.invalid_comments == 1

    client2 = FakeMCPClient(["get_comments"], {"get_comments": pages[1]})
    adapter2 = ZhihuAdapter(_source("zhihu_free", "zhihu"), _normalizer(), client2)
    assert asyncio.run(adapter2.get_comments("zhihu:answer:200", limit=0)) == []
    assert client2.calls == []


def test_douyin_adapter_search_and_comments_mapping() -> None:
    client = FakeMCPClient(
        ["search_content", "get_comments"],
        {
            "search_content": {
                "items": [
                    {
                        "id": "73002",
                        "title": "腰托悬空真实体验",
                        "content": "腰托悬空完整描述",
                        "author": "小李",
                        "url": "https://www.douyin.com/video/73002",
                        "published_at": "2026-12-16T09:00:00+08:00",
                        "like_count": 2300,
                        "comment_count": 45,
                        "share_count": 12,
                    },
                    {"id": "73003", "title": "", "content": "", "author": "空"},
                    {"id": "", "title": "无 ID", "content": "内容"},
                ]
            },
            "get_comments": {
                "items": [
                    {"id": "douyin:comment:9001", "content": "腰托真的顶不到", "author": "小赵", "like_count": 12},
                    {"id": "9002", "content": "价格不透明", "author": "小钱", "like_count": 2},
                ],
                "page": 1,
                "has_more": False,
            },
        },
    )
    adapter = DouyinAdapter(_source("douyin_free", "douyin"), _normalizer(), client)
    notes = asyncio.run(adapter.search_notes("人体工学椅", limit=5))
    assert len(notes) == 1
    note = notes[0]
    assert note.note_id == "douyin:73002"
    assert note.platform == "douyin"
    assert note.content_type == "video"
    assert note.title == "腰托悬空真实体验"
    assert note.content == "腰托悬空完整描述"
    assert note.liked == 2300 and note.commented == 45
    assert note.collected == 0
    assert note.author_hash and note.author_hash != "小李"
    assert note.url == "https://www.douyin.com/video/73002"
    assert adapter.stats.invalid_notes == 2

    comments = asyncio.run(adapter.get_comments("douyin:73002", limit=10))
    assert [item.comment_id for item in comments] == [
        "douyin:comment:9001",
        "douyin:comment:9002",
    ]
    assert comments[1].content == "价格不透明"
    assert comments[0].platform == "douyin"


def test_douyin_adapter_filters_unrelated_search_results() -> None:
    client = FakeMCPClient(
        ["search_content"],
        {
            "search_content": {
                "items": [
                    {
                        "id": "73010",
                        "title": "送女生香水清单 #香水",
                        "content": "送女生香水清单",
                        "author": "A",
                        "like_count": 10,
                    },
                    {
                        "id": "73011",
                        "title": "粤语歌翻唱合集",
                        "content": "陈小春演唱会现场",
                        "author": "B",
                        "like_count": 99999,
                    },
                    {
                        "id": "73012",
                        "title": "圣诞香水礼物推荐",
                        "content": "香水礼物推荐",
                        "author": "C",
                        "like_count": 20,
                    },
                ]
            }
        },
    )
    adapter = DouyinAdapter(_source("douyin_free", "douyin"), _normalizer(), client)
    notes = asyncio.run(adapter.search_notes("送女生香水品牌", limit=5))
    assert [note.note_id for note in notes] == ["douyin:73010", "douyin:73012"]


@pytest.mark.parametrize(
    "adapter_cls, platform",
    [(ZhihuAdapter, "zhihu"), (DouyinAdapter, "douyin")],
)
def test_browser_adapter_health_states(adapter_cls, platform: str) -> None:
    cfg = _source(f"{platform}_free", platform)
    guest = FakeMCPClient(
        ["session_status"],
        {"session_status": {"logged_in": False, "detail": "未登录或登录已失效：请在健康页打开登录窗口"}},
    )
    logged = FakeMCPClient(
        ["session_status"],
        {"session_status": {"logged_in": True, "detail": "已登录"}},
    )
    guest_health = asyncio.run(adapter_cls(cfg, _normalizer(), guest).health_check())
    logged_health = asyncio.run(adapter_cls(cfg, _normalizer(), logged).health_check())
    assert guest_health.status == "auth_required"
    assert "登录窗口" in (guest_health.detail or "")
    assert logged_health.status == "ok"
    assert "已登录" in (logged_health.detail or "")

    broken = FakeMCPClient([], {})
    broken.connect = lambda: (_ for _ in ()).throw(
        AdapterError("未安装 Playwright，请先安装浏览器依赖", ErrorType.SCHEMA_INVALID)
    )
    broken_health = asyncio.run(adapter_cls(cfg, _normalizer(), broken).health_check())
    assert broken_health.status == "unavailable"
    assert "Playwright" in (broken_health.detail or "")


def test_browser_adapter_propagates_error_types_and_allowlist() -> None:
    client = FakeMCPClient(
        ["search_content"],
        {"search_content": AdapterError("CAPTCHA_REQUIRED: 页面出现安全验证", ErrorType.CAPTCHA_REQUIRED)},
    )
    adapter = ZhihuAdapter(_source("zhihu_free", "zhihu"), _normalizer(), client)
    with pytest.raises(AdapterError) as exc_info:
        asyncio.run(adapter.search_notes("测试", limit=1))
    assert exc_info.value.error_type == ErrorType.CAPTCHA_REQUIRED

    cfg = _source("douyin_free", "douyin")
    cfg.tools_allowlist = ["session_status"]
    adapter2 = DouyinAdapter(cfg, _normalizer(), FakeMCPClient(["search_content"], {}))
    with pytest.raises(AdapterError) as exc_info2:
        asyncio.run(adapter2.search_notes("测试", limit=1))
    assert exc_info2.value.error_type == ErrorType.POLICY_BLOCKED


def test_weibo_adapter_health_reports_guest_vs_logged_in() -> None:
    cfg = SourceConfig(
        id="weibo_free",
        type="mcp",
        platform="weibo",
        transport="stdio",
        tools_allowlist=["session_status", "search_content"],
    )
    guest = WeiboAdapter(cfg, _normalizer(), FakeMCPClient(["session_status"], {"session_status": {"logged_in": False}}))
    logged = WeiboAdapter(cfg, _normalizer(), FakeMCPClient(["session_status"], {"session_status": {"logged_in": True}}))
    guest_health = asyncio.run(guest.health_check())
    logged_health = asyncio.run(logged.health_check())
    assert guest_health.status == "auth_required"
    assert "访客模式" in (guest_health.detail or "")
    assert logged_health.status == "ok"
    assert "已登录" in (logged_health.detail or "")
