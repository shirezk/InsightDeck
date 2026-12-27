"""统一模型归一化：清洗、脱敏、截断、稳定 ID 与计数解析（F-15、F-18）。"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Sequence

from ..models import Comment, Note
from ..utils import to_iso
from .anonymize import content_hash, hash_author, mask_pii, stable_id
from .quality import is_noise_comment

NOTE_CONTENT_LIMIT = 4000
COMMENT_CONTENT_LIMIT = 1000
TRANSCRIPT_CONTENT_LIMIT = 8000


def parse_count(value: Any) -> int:
    """解析点赞/收藏等计数字段，兼容整数、数字字符串与“1.2万”写法。"""
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip().lower().replace(",", "")
    if not text:
        return 0
    multiplier = 1.0
    if text.endswith("万") or text.endswith("w"):
        multiplier = 10000.0
        text = text[:-1]
    elif text.endswith("千") or text.endswith("k"):
        multiplier = 1000.0
        text = text[:-1]
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return 0
    try:
        return max(0, int(float(match.group(0)) * multiplier))
    except ValueError:
        return 0


def to_utc_iso(value: Any) -> str | None:
    """把各种时间格式尽量转为 UTC ISO-8601；失败返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return to_iso(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        if seconds > 1e12:  # 毫秒
            seconds /= 1000.0
        if seconds <= 0:
            return None
        try:
            return to_iso(datetime.fromtimestamp(seconds, tz=timezone.utc))
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d{10,13}", text):
        return to_utc_iso(int(text))
    normalized = text.replace("Z", "+00:00") if text.endswith("Z") else text
    for candidate in (normalized, normalized.replace(" ", "T"), text.replace("/", "-")):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return to_iso(dt)
        except ValueError:
            continue
    # 微博等平台返回 Twitter 风格时间，如 "Mon Nov 10 00:46:16 +0800 2025"
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%a %b %d %H:%M:%S %Y"):
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return to_iso(dt)
        except ValueError:
            continue
    return None


class Normalizer:
    """把源数据整理为统一 Note / Comment；缺失关键字段时返回 None。"""

    def __init__(self, salt: str, noise_keywords: Sequence[str]) -> None:
        self.salt = salt
        self.noise_keywords = list(noise_keywords)

    def finalize_note(
        self,
        *,
        source: str,
        platform: str = "xiaohongshu",
        note_id: Any = None,
        title: Any = "",
        content: Any = "",
        content_type: str = "note",
        transcript: Any = None,
        url: Any = None,
        author: Any = None,
        author_hash: str | None = None,
        published_at: Any = None,
        liked: Any = 0,
        collected: Any = 0,
        commented: Any = 0,
        collected_at: str | None = None,
    ) -> Note | None:
        clean_title = mask_pii(str(title or "").strip()).strip()
        clean_content = mask_pii(str(content or "").strip()).strip()
        if not clean_title and not clean_content:
            return None
        if not clean_title:
            clean_title = clean_content[:30]
        truncated = 0
        if len(clean_content) > NOTE_CONTENT_LIMIT:
            clean_content = clean_content[:NOTE_CONTENT_LIMIT]
            truncated = 1
        clean_transcript: str | None = None
        if transcript is not None and str(transcript).strip():
            clean_transcript = mask_pii(str(transcript).strip()).strip()[:TRANSCRIPT_CONTENT_LIMIT]
        author_digest = author_hash or hash_author(
            str(author) if author is not None else None, self.salt
        )
        generated_id = str(note_id).strip() if note_id else stable_id(
            "note", clean_title, clean_content, author_digest or ""
        )
        from .anonymize import sanitize_url

        ago = collected_at or to_iso(datetime.now(timezone.utc))
        return Note(
            note_id=generated_id,
            source=source,
            platform=platform,
            title=clean_title,
            content=clean_content,
            content_truncated=truncated,
            content_type=content_type or "note",
            transcript=clean_transcript,
            url=sanitize_url(str(url) if url else None),
            author_hash=author_digest,
            published_at=to_utc_iso(published_at),
            liked=parse_count(liked),
            collected=parse_count(collected),
            commented=parse_count(commented),
            content_hash=content_hash(clean_content or clean_title),
            collected_at=ago,
        )

    def finalize_comment(
        self,
        *,
        source: str,
        platform: str = "xiaohongshu",
        note_id: str,
        comment_id: Any = None,
        content: Any = "",
        like_count: Any = 0,
        created_at: Any = None,
        author: Any = None,
        collected_at: str | None = None,
    ) -> Comment | None:
        clean_content = mask_pii(str(content or "").strip()).strip()
        if not clean_content:
            return None
        if len(clean_content) > COMMENT_CONTENT_LIMIT:
            clean_content = clean_content[:COMMENT_CONTENT_LIMIT]
        author_digest = hash_author(
            str(author) if author is not None else None, self.salt
        )
        generated_id = str(comment_id).strip() if comment_id else stable_id(
            "comment", note_id, clean_content, author_digest or ""
        )
        ago = collected_at or to_iso(datetime.now(timezone.utc))
        is_noise = 1 if is_noise_comment(clean_content, self.noise_keywords) else 0
        return Comment(
            comment_id=generated_id,
            note_id=note_id,
            source=source,
            platform=platform,
            content=clean_content,
            like_count=parse_count(like_count),
            created_at=to_utc_iso(created_at),
            is_noise=is_noise,
            content_hash=content_hash(clean_content),
            collected_at=ago,
        )
