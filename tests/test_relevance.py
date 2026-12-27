"""关键词相关性清洗测试：抖音等平台搜索结果中混入无关视频时的过滤行为。"""

from __future__ import annotations

from xhs_insight.models import Comment, Note
from xhs_insight.pipeline.relevance import (
    extract_core_terms,
    filter_relevant_corpus,
    filter_relevant_notes,
    text_matches_keyword,
)


def _note(note_id: str, platform: str, title: str, content: str = "") -> Note:
    return Note(
        note_id=note_id,
        source=f"demo_{platform}",
        platform=platform,
        title=title,
        content=content,
        content_hash=f"h-{note_id}",
    )


def test_extract_core_terms_strips_gift_target_and_generic_suffix() -> None:
    assert extract_core_terms("送女生香水品牌") == ["香水"]
    assert extract_core_terms("送人的礼物") == ["礼物"]
    assert "圣诞" in extract_core_terms("圣诞礼物")
    assert extract_core_terms("宠物 出行") == ["宠物", "出行"]
    assert extract_core_terms("推荐") == []


def test_filter_relevant_notes_drops_unrelated_douyin_style_results() -> None:
    notes = [
        _note("perfume-1", "douyin", "香水博主的礼物清单 #香水 #范思哲"),
        _note("music-1", "douyin", "你们要的《白日梦醒》来了！#粤语歌"),
        _note("perfume-2", "douyin", "送女朋友的五款香水推荐"),
    ]
    kept, dropped = filter_relevant_notes("送女生香水品牌", notes)
    assert [item.note_id for item in kept] == ["perfume-1", "perfume-2"]
    assert dropped == 1
    assert text_matches_keyword("送女生香水品牌", "这款男士香水留香持久")
    assert not text_matches_keyword("送女生香水品牌", "陈小春演唱会现场")


def test_filter_relevant_corpus_keeps_all_when_no_keyword_match() -> None:
    notes = [_note("n1", "xiaohongshu", "带狗打车被拒载", "宠物出行规则不透明")]
    comments = [Comment(comment_id="c1", note_id="n1", source="demo", platform="xiaohongshu", content="宠物托运乱")]
    kept_notes, kept_comments, dropped_notes, dropped_comments = filter_relevant_corpus(
        "测试关键词", notes, comments
    )
    assert kept_notes == notes and kept_comments == comments
    assert dropped_notes == 0 and dropped_comments == 0


def test_filter_relevant_corpus_platform_scope_and_comment_cleanup() -> None:
    notes = [
        _note("dy-good", "douyin", "香水礼物清单 #香水"),
        _note("dy-noise", "douyin", "粤语歌翻唱合集"),
        _note("xhs-other", "xiaohongshu", "日常送礼灵感合集"),  # 非抖音平台不做关键词清洗
    ]
    comments = [
        Comment(comment_id="c1", note_id="dy-good", source="demo", platform="douyin", content="香水好闻"),
        Comment(comment_id="c2", note_id="dy-noise", source="demo", platform="douyin", content="这首歌唱得好"),
        Comment(comment_id="c3", note_id="xhs-other", source="demo", platform="xiaohongshu", content="送礼参考"),
    ]
    kept_notes, kept_comments, dropped_notes, dropped_comments = filter_relevant_corpus(
        "送女生香水品牌", notes, comments, platforms=("douyin",)
    )
    assert [item.note_id for item in kept_notes] == ["dy-good", "xhs-other"]
    assert [item.comment_id for item in kept_comments] == ["c1", "c3"]
    assert dropped_notes == 1
    assert dropped_comments == 1
