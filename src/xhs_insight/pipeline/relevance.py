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


_COMPANY_SUFFIXES = (
    "股份有限公司",
    "有限责任公司",
    "有限公司",
    "集团公司",
    "集团",
    "公司",
)
_COMPANY_INDUSTRY_SUFFIXES = (
    "信息技术",
    "信息科技",
    "网络科技",
    "网络技术",
    "电子商务",
    "科技",
    "网络",
    "技术",
    "咨询",
    "文化传媒",
    "传媒",
    "信息",
)


def _strip_company_suffix(term: str) -> list[str]:
    """从公司名中剥离常见法定后缀/行业词，生成用于匹配的简称（仅 ≥2 字）。"""
    variants: list[str] = []
    text = term.strip()
    for suffix in _COMPANY_SUFFIXES:
        if text.endswith(suffix) and len(text) - len(suffix) >= 2:
            short = text[: -len(suffix)]
            if short not in variants:
                variants.append(short)
            text = short
            break
    changed = True
    while changed:
        changed = False
        for suffix in _COMPANY_INDUSTRY_SUFFIXES:
            if text.endswith(suffix) and len(text) - len(suffix) >= 2:
                text = text[: -len(suffix)]
                changed = True
                break
    if text and text not in variants:
        variants.append(text)
    return variants


def company_terms(company_name: Any, aliases: Sequence[Any] | None = None) -> list[str]:
    """公司实体匹配词：公司名、别名及其去后缀简称（统一归一化）。"""
    raw_values = [company_name, *(aliases or [])]
    terms: list[str] = []
    for raw in raw_values:
        normalized = normalize_text(raw)
        if len(normalized) < 2:
            continue
        candidates = [normalized, *_strip_company_suffix(normalized)]
        for candidate in candidates:
            if len(candidate) >= 2 and candidate not in terms:
                terms.append(candidate)
    return terms


def company_search_keywords(
    company_name: Any,
    aliases: Sequence[Any] | None = None,
    *,
    job_role: Any = "",
    existing_keyword: Any = "",
    limit: int = 4,
) -> list[str]:
    """确定性生成公司口碑采集/检索关键词，受 limit 限制避免放大请求数。"""
    base = " ".join(str(company_name or "").split())
    if not base:
        base = " ".join(str(existing_keyword or "").split())
    if not base:
        return []
    candidates: list[str] = [base]
    for raw in aliases or []:
        alias = " ".join(str(raw or "").split())
        if alias and alias not in candidates:
            candidates.append(alias)
        if len(candidates) >= max(2, int(limit) - 1):
            break
    role = " ".join(str(job_role or "").split())
    if role:
        role_query = f"{base} {role}"
        if role_query not in candidates:
            candidates.append(role_query)
    existing = " ".join(str(existing_keyword or "").split())
    if existing and existing not in candidates:
        candidates.append(existing)
    max_items = max(1, int(limit))
    return candidates[:max_items]


def filter_company_corpus(
    notes: Sequence[Note],
    comments: Sequence[Comment],
    *,
    company_name: Any,
    aliases: Sequence[Any] | None = None,
) -> tuple[list[Note], list[Comment], dict[str, Any]]:
    """按公司名/别名过滤公开笔记与评论；无一命中时保留全量并标记待人工核对。

    - 命中公司名/别名的笔记保留其全部评论；
    - 笔记正文未命中但评论命中时，保留该笔记及评论作为上下文；
    - 未命中任何公司词的笔记及其评论剔除，避免同名/无关讨论混入报告。
    """
    notes_list = list(notes)
    comments_list = list(comments)
    terms = company_terms(company_name, aliases)
    stats: dict[str, Any] = {
        "terms": terms,
        "total_notes": len(notes_list),
        "total_comments": len(comments_list),
        "matched_notes": 0,
        "matched_comments": 0,
        "dropped_notes": 0,
        "dropped_comments": 0,
        "applied": False,
        "no_entity_match": False,
    }
    if not notes_list and not comments_list:
        return notes_list, comments_list, stats
    if not terms:
        return notes_list, comments_list, stats

    comments_by_note: dict[tuple[str, str], list[Comment]] = {}
    for comment in comments_list:
        platform = (comment.platform or "xiaohongshu").strip().lower()
        comments_by_note.setdefault((platform, comment.note_id), []).append(comment)

    kept_notes: list[Note] = []
    for note in notes_list:
        note_platform = (note.platform or "xiaohongshu").strip().lower()
        note_text = note_relevance_text(note)
        note_hit = any(term in note_text for term in terms)
        note_comments = comments_by_note.get((note_platform, note.note_id), [])
        comment_hit = any(
            any(term in normalize_text(comment.content) for term in terms)
            for comment in note_comments
        )
        if note_hit or comment_hit:
            kept_notes.append(note)

    if not kept_notes and not any(
        any(term in normalize_text(comment.content) for term in terms)
        for comment in comments_list
    ):
        stats["no_entity_match"] = True
        return notes_list, comments_list, stats

    kept_comments: list[Comment] = []
    for note in kept_notes:
        platform = (note.platform or "xiaohongshu").strip().lower()
        kept_comments.extend(comments_by_note.get((platform, note.note_id), []))
    if not kept_notes:
        kept_comments = [
            comment
            for comment in comments_list
            if any(term in normalize_text(comment.content) for term in terms)
        ]
    # 保留输入顺序
    kept_comment_ids = {id(comment) for comment in kept_comments}
    kept_comments = [comment for comment in comments_list if id(comment) in kept_comment_ids]
    stats["matched_notes"] = len(kept_notes)
    stats["matched_comments"] = len(kept_comments)
    stats["dropped_notes"] = len(notes_list) - len(kept_notes)
    stats["dropped_comments"] = len(comments_list) - len(kept_comments)
    stats["applied"] = bool(stats["dropped_notes"] or stats["dropped_comments"])
    return kept_notes, kept_comments, stats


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
