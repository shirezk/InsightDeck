"""知乎 / 抖音 worker 解析函数夹具测试（不启动浏览器）。"""

from __future__ import annotations

import json

from xhs_insight.adapters import douyin_worker as dy
from xhs_insight.adapters import zhihu_worker as zh


def test_zhihu_search_parse_dom_and_initial_data() -> None:
    html = """
    <div class="SearchResult-Card">
      <h2><a href="/question/100/answer/200">人体工学椅怎么选</a></h2>
      <div class="RichContent">后仰休息时腰托悬空，坐久了很难受</div>
      <a href="/people/alice">Alice</a>
      <button>128 赞同</button><button>32 条评论</button>
      <time datetime="2026-12-16T09:00:00+08:00"></time>
    </div>
    <div class="SearchResult-Card">
      <h2><a href="https://zhuanlan.zhihu.com/p/300">办公椅避坑记录</a></h2>
      <div class="RichContent">预算有限时难辨卖点与真伪优惠</div>
      <a href="/people/bob">Bob</a>
      <button>1.2 万 赞同</button>
      <time datetime="2026-12-15T10:00:00+08:00"></time>
    </div>
    <a href="/question/999/answer/888"></a>
    """
    items = zh.parse_search_html(html, limit=5)
    assert len(items) == 2
    first = items[0]
    assert first["id"] == "200"
    assert first["type"] == "answer"
    assert first["question_id"] == "100"
    assert first["title"] == "人体工学椅怎么选"
    assert "腰托悬空" in first["content"]
    assert first["author"] == "Alice"
    assert first["voteup_count"] == 128
    assert first["comment_count"] == 32
    assert first["url"] == "https://www.zhihu.com/question/100/answer/200"
    second = items[1]
    assert second["type"] == "article"
    assert second["id"] == "300"
    assert second["voteup_count"] == 12000
    assert second["comment_count"] == 0
    assert second["url"] == "https://zhuanlan.zhihu.com/p/300"

    initial = {
        "initialState": {
            "entities": {
                "answers": {
                    "201": {
                        "id": 201,
                        "content": "<p>头枕顶不到脖子</p>",
                        "question": {"id": 101, "title": "小个子怎么选椅子"},
                        "author": {"name": "Carol"},
                        "voteupCount": 12,
                        "commentCount": 3,
                        "createdTime": 1765900000,
                    }
                },
                "articles": {
                    "301": {
                        "id": 301,
                        "title": "椅子实测",
                        "content": "实测了三把椅子",
                        "author": {"name": "Dave"},
                        "voteupCount": 7,
                        "commentCount": 1,
                    }
                },
            }
        }
    }
    html2 = f'<script id="js-initialData" type="application/json">{json.dumps(initial)}</script>'
    items2 = zh.parse_search_html(html2, limit=5)
    assert {item["id"] for item in items2} == {"201", "301"}
    answer = next(item for item in items2 if item["id"] == "201")
    assert answer["question_id"] == "101"
    assert answer["title"] == "小个子怎么选椅子"
    assert answer["content"] == "头枕顶不到脖子"
    assert answer["author"] == "Carol"
    assert answer["published_at"] == 1765900000


def test_zhihu_search_parse_real_style_content_item_card() -> None:
    html = """
    <div class="Card SearchResult-Card">
      <div class="List-item">
        <div class="ContentItem AnswerItem">
          <h2 class="ContentItem-title">
            <a href="/question/632175805/answer/2049883094770004137">为什么千元的人体工学椅还没有客厅沙发舒服？</a>
          </h2>
          <div class="RichContent">
            <span>护之喵：</span>我得出一个结论：人体工学椅就是个智商税，当我自己肌肉用力坐正坐直的时候，其实不需要这种极度定制化的支撑...阅读全文
          </div>
          <button>阅读全文​</button>
          <button>​
赞同 84</button>
          <button>​
6 条评论</button>
          <time>06-15</time>
        </div>
      </div>
    </div>
    """
    items = zh.parse_search_html(html, limit=5)
    assert len(items) == 1
    item = items[0]
    assert item["id"] == "2049883094770004137"
    assert item["type"] == "answer"
    assert item["question_id"] == "632175805"
    assert item["title"] == "为什么千元的人体工学椅还没有客厅沙发舒服？"
    assert "我得出一个结论" in item["content"]
    assert "赞同 84" not in item["content"]
    assert "6 条评论" not in item["content"]
    assert "阅读全文" not in item["content"]
    assert item["voteup_count"] == 84
    assert item["comment_count"] == 6
    assert item["url"] == "https://www.zhihu.com/question/632175805/answer/2049883094770004137"


def test_zhihu_detail_and_comments_parsing() -> None:
    detail_html = """
    <html><head><meta property="og:title" content="人体工学椅怎么选"></head>
    <body>
      <h1>人体工学椅怎么选</h1>
      <div class="RichContent-inner">完整回答正文：腰托悬空、价格不透明、小个子头枕顶不到脖子。</div>
      <div class="AuthorInfo-name">Alice</div>
      <button>256 赞同</button><button>48 条评论</button>
      <time datetime="2026-12-16T09:00:00+08:00"></time>
    </body></html>
    """
    item = {"id": "200", "type": "answer", "title": "旧标题", "content": "摘要"}
    updated = zh.parse_detail_html(detail_html, item)
    assert updated["title"] == "人体工学椅怎么选"
    assert "完整回答正文" in updated["content"]
    assert updated["author"] == "Alice"
    assert updated["voteup_count"] == 256
    assert updated["comment_count"] == 48
    assert updated["published_at"] == "2026-12-16T09:00:00+08:00"
    assert item["content"] == "摘要"

    payload = {
        "data": [
            {
                "id": 11,
                "content": "<p>腰托确实悬空</p>",
                "like_count": 5,
                "created_time": 1765900000,
                "author": {"member": {"name": "Bob"}},
            },
            {"id": 12, "content": "", "like_count": 1},
        ],
        "paging": {"is_end": False},
    }
    comments, has_more = zh.parse_comments_payload(payload)
    assert has_more is True
    assert len(comments) == 1
    assert comments[0]["id"] == "11"
    assert comments[0]["content"] == "腰托确实悬空"
    assert comments[0]["author"] == "Bob"
    assert comments[0]["like_count"] == 5
    assert comments[0]["created_at"] == 1765900000

    comments_html = """
    <div class="CommentItemV2" data-id="c-1">
      <a href="/people/bob">Bob</a>
      <div class="CommentContent">腰托确实悬空</div>
      <button>5 赞同</button>
      <time datetime="2026-12-16T10:00:00+08:00"></time>
    </div>
    """
    html_comments = zh.parse_comments_html(comments_html, "zhihu:answer:200")
    assert len(html_comments) == 1
    assert html_comments[0]["id"] == "c-1"
    assert html_comments[0]["author"] == "Bob"
    assert html_comments[0]["content"] == "腰托确实悬空"
    assert html_comments[0]["like_count"] == 5
    assert html_comments[0]["created_at"] == "2026-12-16T10:00:00+08:00"


def test_zhihu_comments_expand_nested_replies_without_overwriting() -> None:
    payload = {
        "data": [
            {
                "id": 21,
                "content": "<p>主评论：腰托确实悬空</p>",
                "like_count": 4,
                "created_time": 1765900000,
                "author": {"member": {"name": "甲"}},
                "child_comments": [
                    {
                        "id": 22,
                        "content": "<p>回复一：我也有同感</p>",
                        "like_count": 2,
                        "created_time": 1765900100,
                        "author": {"member": {"name": "乙"}},
                    },
                    {
                        "id": 21,
                        "content": "<p>同 ID 回复也不能覆盖主评论</p>",
                        "like_count": 1,
                        "author": {"member": {"name": "丙"}},
                        "children": [
                            {
                                "id": 25,
                                "content": "<p>二级回复</p>",
                                "author": {"member": {"name": "戊"}},
                            }
                        ],
                    },
                ],
            },
            {
                "id": 23,
                "content": "",
                "replies": {"only": {"id": 24, "content": "空父评论下的回复", "author": {"name": "丁"}}},
            },
        ],
        "paging": {"is_end": True},
    }
    comments, has_more = zh.parse_comments_payload(payload)
    assert has_more is False
    ids = [item["id"] for item in comments]
    assert ids == [
        "21",
        "21:reply-22",
        "21:reply-21",
        "21:reply-21:reply-25",
        "23:reply-24",
    ]
    assert len(set(ids)) == len(ids)
    by_id = {item["id"]: item for item in comments}
    assert by_id["21"]["content"] == "主评论：腰托确实悬空"
    assert by_id["21"]["author"] == "甲"
    assert by_id["21"]["like_count"] == 4
    reply = by_id["21:reply-22"]
    assert reply["content"] == "回复一：我也有同感"
    assert reply["author"] == "乙"
    assert reply["like_count"] == 2
    assert reply["created_at"] == 1765900100
    assert by_id["23:reply-24"]["content"] == "空父评论下的回复"

    nested_html = """
    <div class="CommentItemV2" data-id="c-1">
      <a href="/people/bob">Bob</a>
      <div class="CommentContent">主评论</div>
      <button>5 赞同</button>
      <div class="CommentItemV2" data-id="c-2">
        <a href="/people/alice">Alice</a>
        <div class="CommentContent">嵌套回复</div>
        <button>2 赞同</button>
      </div>
    </div>
    """
    html_comments = zh.parse_comments_html(nested_html, "zhihu:answer:200")
    assert {item["id"] for item in html_comments} == {"c-1", "c-2"}
    html_by_id = {item["id"]: item for item in html_comments}
    assert html_by_id["c-1"]["content"] == "主评论"
    assert html_by_id["c-2"]["content"] == "嵌套回复"


def test_zhihu_login_and_block_detection() -> None:
    logged = '<header><img class="AppHeader-profileAvatar" src="x"></header>'
    guest = '<header><button>登录 / 注册</button></header>'
    assert zh.zhihu_logged_in_html(logged) is True
    assert zh.zhihu_logged_in_html(guest) is False


def test_zhihu_search_error_placeholder_detection() -> None:
    error_html = """
    <html><body>
      <div>似乎出了点问题</div>
      <div><button type="button">重新加载</button></div>
    </body></html>
    """
    results_html = """
    <div class="Card SearchResult-Card">
      <h2><a href="/question/100/answer/200">送女生香水怎么选</a></h2>
      <div class="RichContent">推荐祖玛珑英国梨与小苍兰，干净淡雅</div>
    </div>
    """
    assert zh.search_error_visible(error_html) is True
    assert zh.search_error_visible(results_html) is False
    assert (
        zh.search_error_visible(
            '<script>const msg = "似乎出了点问题";</script><body>正常搜索结果</body>'
        )
        is False
    )


def test_douyin_search_detail_and_comments_parsing() -> None:
    render = [
        {
            "aweme_list": [
                {
                    "aweme_id": "73002",
                    "desc": "腰托悬空真实体验",
                    "author": {"nickname": "小李"},
                    "statistics": {"digg_count": 2300, "comment_count": 45, "share_count": 12},
                    "create_time": 1765900000,
                }
            ]
        }
    ]
    html = f"""
    <div class="search-card">
      <h3>人体工学椅半年真实体验</h3>
      <a href="/video/73001">看视频</a>
      <a href="/user/abc">老王</a>
      <span>1.2万</span><span>86 评论</span>
    </div>
    <script id="RENDER_DATA" type="application/json">{json.dumps(render, ensure_ascii=False)}</script>
    """
    items = dy.parse_search_html(html, limit=5)
    by_id = {item["id"]: item for item in items}
    assert set(by_id) == {"73001", "73002"}
    dom = by_id["73001"]
    assert dom["title"] == "人体工学椅半年真实体验"
    assert dom["author"] == "老王"
    assert dom["content"] == "人体工学椅半年真实体验"
    assert dom["comment_count"] == 86
    assert dom["like_count"] == 12000
    embedded = by_id["73002"]
    assert embedded["content"] == "腰托悬空真实体验"
    assert embedded["author"] == "小李"
    assert embedded["like_count"] == 2300
    assert embedded["comment_count"] == 45
    assert embedded["share_count"] == 12
    assert embedded["published_at"] and embedded["published_at"].startswith("2025-12-")

    detail_html = f"""
    <script id="RENDER_DATA" type="application/json">{json.dumps(
        {"aweme_detail": {
            "aweme_id": "73002",
            "desc": "腰托悬空完整描述：后仰时腰托顶不到腰",
            "author": {"nickname": "小李"},
            "statistics": {"digg_count": 2500, "comment_count": 48},
        }}, ensure_ascii=False)}</script>
    """
    updated = dy.parse_detail_html(detail_html, embedded)
    assert "后仰时腰托顶不到腰" in updated["content"]
    assert updated["like_count"] == 2500
    assert updated["comment_count"] == 48

    payload = {
        "comments": [
            {
                "cid": "9001",
                "text": "腰托真的顶不到",
                "digg_count": 12,
                "create_time": 1765900000,
                "user": {"nickname": "小赵"},
            }
        ],
        "has_more": True,
    }
    comments, has_more = dy.parse_comments_payload(payload)
    assert has_more is True
    assert len(comments) == 1
    assert comments[0]["id"] == "9001"
    assert comments[0]["content"] == "腰托真的顶不到"
    assert comments[0]["author"] == "小赵"
    assert comments[0]["like_count"] == 12

    comments_html = """
    <div data-e2e="comment-item" data-cid="9002">
      <a href="/user/x">小钱</a>
      <span data-e2e="comment-level-1">后仰腰托悬空</span>
      <span>3</span>
    </div>
    """
    parsed = dy.parse_comments_html(comments_html, "douyin:73002")
    assert len(parsed) == 1
    assert parsed[0]["id"] == "9002"
    assert parsed[0]["content"] == "后仰腰托悬空"
    assert parsed[0]["author"] == "小钱"
    assert parsed[0]["like_count"] == 3


def test_douyin_login_detection() -> None:
    assert dy.cookies_logged_in([{"name": "sessionid", "value": "x"}]) is True
    assert dy.cookies_logged_in([{"name": "ttwid", "value": "x"}]) is False
    assert dy.cookies_logged_in([{"name": "passport_csrf_token", "value": "x"}]) is False
    assert dy.cookies_logged_in(
        [{"name": "ttwid", "value": "x"}, {"name": "passport_csrf_token", "value": "y"}]
    ) is False
    assert dy.douyin_logged_in_html("<div data-e2e='user-avatar'></div>") is True
    assert dy.douyin_logged_in_html("<button>登录</button>") is False
