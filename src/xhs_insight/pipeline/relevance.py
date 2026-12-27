"""关键词相关性清洗：过滤明显跑题的搜索结果，避免噪声挤占分析语料。

多平台搜索页（尤其是抖音）在结果不足或滚动加载后，会混入与关键词无关的推荐视频；
该模块仅基于标题/正文/字幕做确定性筛选，并在无一命中时保留全部，避免误杀测试或少数关键词。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Sequence

from ..models import Comment, Note

_SPLIT_RE = re.compile(r"[\s,，、;；/|+&]+")
_CJK_RE = re.compile(r"^[\u4e00-\u9fff]+$")

# 送礼对象前缀：去掉“送女生/送男友/给朋友”等，留下真正的主题词
_GIFT_PREFIX_RE = re.compile(
    r"^(?:想买|想找|想送|求推荐|求|给|送|适合)+(?:"
    r"女朋友|男朋友|女盆友|男盆友|女友|男友|女生|男生|闺蜜|朋友|老婆|老公|媳妇|"
    r"爸妈|父母|妈妈|爸爸|长辈|老人|孩子|小孩|儿童|宝宝|学生|同学|同事|对方|人|她|他"
    r")+"
)
# 句中出现的送礼对象（例如“圣诞节送女朋友礼物”）
_GIFT_INFIX_RE = re.compile(
    r"(?:送|给)(?:女朋友|男朋友|女盆友|男盆友|女友|男友|女生|男生|闺蜜|朋友|老婆|老公|"
    r"媳妇|爸妈|父母|妈妈|爸爸|长辈|老人|孩子|小孩|儿童|宝宝|学生|同学|同事|对方|人|她|他)"
)
_GENERIC_SUFFIXES = (
    "排行榜",
    "排行",
    "排名",
    "品牌",
    "牌子",
    "推荐",
    "清单",
    "好物",
    "测评",
    "攻略",
    "分享",
    "价格",
    "多少钱",
    "有哪些",
    "哪些",
    "哪个",
    "哪款",
    "哪种",
    "什么",
    "怎么选",
    "怎么",
    "值不值得",
    "值得买",
    "推荐一下",
    "求推荐",
    "好用吗",
    "好用",
    "大全",
    "合集",
    "种草",
    "避雷",
    "踩坑",
    "怎么样",
    "哪个好",
    "哪款好",
    "最新",
    "热门",
)


def normalize_text(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")).lower())


def _clean_token(raw_token: str) -> str:
    token = unicodedata.normalize("NFKC", raw_token).strip().lower()
    token = token.strip("？！?!。.:：\"'“”()（）[]【】")
    if not token:
        return ""
    if not re.search(r"[\u4e00-\u9fff]", token):
        return token
    token = _GIFT_INFIX_RE.sub("", token)
    for _ in range(4):
        updated = _GIFT_PREFIX_RE.sub("", token).lstrip("的之")
        if updated == token:
            break
        token = updated
    changed = True
    while changed:
        changed = False
        for suffix in _GENERIC_SUFFIXES:
            if token.endswith(suffix) and (
                token == suffix or len(token) - len(suffix) >= 2
            ):
                token = token[: -len(suffix)]
                changed = True
                break
    return token


def extract_core_terms(keyword: str) -> list[str]:
    """从关键词提取用于匹配的主题词；长中文主题同时展开为二元词覆盖简称写法。"""
    normalized = unicodedata.normalize("NFKC", str(keyword or "")).strip().lower()
    if not normalized:
        return []
    terms: list[str] = []
    for raw_token in _SPLIT_RE.split(normalized):
        token = _clean_token(raw_token)
        if len(token) < 2:
            continue
        if _CJK_RE.fullmatch(token):
            terms.append(token)
            if len(token) > 2:
                terms.extend(token[i : i + 2] for i in range(len(token) - 1))
        else:
            terms.append(token)
            # 中英混合词（如“YSL香水”）同时保留英文片段与中文片段
            parts = re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}", token)
            if len(parts) > 1:
                terms.extend(parts)
    result: list[str] = []
    seen: set[str] = set()
    for term in terms:
        if term and term not in seen:
            seen.add(term)
            result.append(term)
    return result


def note_relevance_text(note: Note) -> str:
    return normalize_text(
        " ".join(
            str(part)
            for part in (
                getattr(note, "title", ""),
                getattr(note, "content", ""),
                getattr(note, "transcript", "") or "",
            )
            if part
        )
    )


def text_matches_keyword(keyword: str, text: str) -> bool:
    terms = extract_core_terms(keyword)
    if not terms:
        return True
    normalized = normalize_text(text)
    if not normalized:
        return False
    return any(term in normalized for term in terms)


def filter_relevant_notes(keyword: str, notes: Sequence[Note]) -> tuple[list[Note], int]:
    """返回 (保留笔记, 剔除数量)；无核心词或无任何命中时保留全部（防误杀）。"""
    all_notes = list(notes)
    if not all_notes or not extract_core_terms(keyword):
        return all_notes, 0
    kept = [note for note in all_notes if text_matches_keyword(keyword, note_relevance_text(note))]
    if not kept:
        return all_notes, 0
    return kept, len(all_notes) - len(kept)


def filter_relevant_corpus(
    keyword: str,
    notes: Sequence[Note],
    comments: Sequence[Comment],
    *,
    platforms: Sequence[str] | None = None,
) -> tuple[list[Note], list[Comment], int, int]:
    """按笔记相关性清洗语料，同时剔除被淘汰笔记下的评论。

    platforms 非空时只清洗指定平台（如抖音），其余平台保持原样。
    """
    notes_list = list(notes)
    comments_list = list(comments)
    if platforms:
        target = {str(item or "").strip().lower() for item in platforms if str(item or "").strip()}
        in_scope = [
            note
            for note in notes_list
            if (note.platform or "xiaohongshu").lower() in target
        ]
        if not in_scope:
            return notes_list, comments_list, 0, 0
        kept_scope, dropped_notes = filter_relevant_notes(keyword, in_scope)
        if dropped_notes <= 0:
            return notes_list, comments_list, 0, 0
        kept_keys = {
            (note.platform or "xiaohongshu", note.note_id) for note in kept_scope
        }
        kept_notes = [
            note
            for note in notes_list
            if (note.platform or "xiaohongshu").lower() not in target
            or (note.platform or "xiaohongshu", note.note_id) in kept_keys
        ]
        dropped_keys = {
            (note.platform or "xiaohongshu", note.note_id)
            for note in in_scope
            if (note.platform or "xiaohongshu", note.note_id) not in kept_keys
        }
        kept_comments = [
            comment
            for comment in comments_list
            if (comment.platform or "xiaohongshu", comment.note_id) not in dropped_keys
        ]
        return kept_notes, kept_comments, dropped_notes, len(comments_list) - len(kept_comments)

    kept_notes, dropped_notes = filter_relevant_notes(keyword, notes_list)
    if dropped_notes <= 0:
        return notes_list, comments_list, 0, 0
    kept_keys = {
        (note.platform or "xiaohongshu", note.note_id) for note in kept_notes
    }
    kept_comments = [
        comment
        for comment in comments_list
        if (comment.platform or "xiaohongshu", comment.note_id) in kept_keys
    ]
    return kept_notes, kept_comments, dropped_notes, len(comments_list) - len(kept_comments)
