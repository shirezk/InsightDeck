"""质量门槛、噪声判定与质量分（F-17）。"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Sequence

from ..models import (
    Comment,
    Note,
    Outcome,
    QualityComponents,
    QualityGate,
    QualityReport,
)
from ..utils import parse_iso
from .anonymize import content_hash

ADS_RE = re.compile(r"(加[Vv微]|加我|私信我?|代购|优惠券|领券|扫码)")


def _strip_emoji_punct(text: str) -> str:
    return "".join(
        ch for ch in text if unicodedata.category(ch)[0] not in ("P", "S", "Z", "C")
    ).strip()


def is_noise_comment(text: str, noise_keywords: Sequence[str]) -> bool:
    """判定噪声评论：过短、纯符号/重复、命中噪声词典或广告特征。"""
    content = (text or "").strip()
    if not content:
        return True
    core = _strip_emoji_punct(content)
    if len(core) < 5:
        return True
    if len(set(core)) <= 2:
        return True
    lowered = content.lower()
    for keyword in noise_keywords:
        kw = str(keyword).strip().lower()
        if kw and (lowered == kw or (len(content) <= 12 and kw in lowered)):
            return True
    if ADS_RE.search(content):
        return True
    return False


def _valid_ratio(count: int, target: int) -> float:
    if target <= 0:
        return 100.0
    return min(100.0, 100.0 * count / target)


def evaluate_quality(
    notes: Sequence[Note],
    comments: Sequence[Comment],
    gate: QualityGate,
    *,
    invalid_ratio: float = 0.0,
    comments_enabled: bool = True,
    now: datetime | None = None,
) -> QualityReport:
    """按 PRD 公式计算质量分并给出源级结论；会就地更新评论的 is_noise 标记。"""
    now = now or datetime.now(timezone.utc)
    notes_list = list(notes)
    comments_list = list(comments)
    keywords = gate.noise_keywords

    noise_count = 0
    hashes: list[str] = []
    for comment in comments_list:
        flag = is_noise_comment(comment.content, keywords)
        comment.is_noise = 1 if flag else 0
        if flag:
            noise_count += 1
        if not comment.content_hash:
            comment.content_hash = content_hash(comment.content)
        hashes.append(comment.content_hash)

    # 重复计数：同一内容哈希出现多次时，超出首条的条数计入重复
    seen: dict[str, int] = {}
    for h in hashes:
        seen[h] = seen.get(h, 0) + 1
    duplicate_count = sum(count - 1 for count in seen.values() if count > 1)

    total_comments = len(comments_list)
    valid_comments = total_comments - noise_count
    effective_hashes: set[str] = set()
    for comment in comments_list:
        if comment.is_noise:
            continue
        core = _strip_emoji_punct(comment.content)
        if len(core) >= 5:
            effective_hashes.add(comment.content_hash)
    effective_comments = len(effective_hashes)

    noise_ratio = round(noise_count / total_comments, 4) if total_comments else 0.0
    duplicate_ratio = round(duplicate_count / total_comments, 4) if total_comments else 0.0

    # 新鲜度：有日期的条目中近 365 天占比；全部无日期时按中性 50 分
    dated_total = 0
    recent_total = 0
    cutoff = now - timedelta(days=365)
    for note in notes_list:
        dt = parse_iso(note.published_at)
        if dt is not None:
            dated_total += 1
            if cutoff <= dt <= now + timedelta(days=1):
                recent_total += 1
    for comment in comments_list:
        dt = parse_iso(comment.created_at)
        if dt is not None:
            dated_total += 1
            if cutoff <= dt <= now + timedelta(days=1):
                recent_total += 1
    if dated_total > 0:
        freshness = round(100.0 * recent_total / dated_total, 1)
        stale = (recent_total / dated_total) < 0.10
    else:
        freshness = 50.0
        stale = False

    completeness = round(_valid_ratio(len(notes_list), gate.min_notes), 1)
    if comments_enabled:
        comment_volume = round(_valid_ratio(valid_comments, gate.min_total_comments), 1)
        effective_text = round(100.0 * effective_comments / total_comments, 1) if total_comments else 0.0
    else:
        comment_volume = 100.0
        effective_text = 100.0

    score = round(
        0.40 * completeness
        + 0.25 * comment_volume
        + 0.20 * effective_text
        + 0.15 * freshness,
        1,
    )

    reasons: list[str] = []
    schema_invalid = invalid_ratio > 0.10
    if schema_invalid:
        reasons.append("schema_invalid")

    notes_missing = len(notes_list) == 0
    comments_missing = comments_enabled and total_comments == 0
    empty_result = notes_missing or comments_missing
    usable = (len(notes_list) > 0) or (comments_enabled and total_comments > 0)

    ratio = (valid_comments / len(notes_list)) if notes_list else 0.0
    insufficient = False
    if len(notes_list) < gate.min_notes:
        insufficient = True
    if comments_enabled:
        if valid_comments < gate.min_total_comments:
            insufficient = True
        if notes_list and ratio < gate.min_comments_ratio:
            insufficient = True
    if insufficient:
        reasons.append("insufficient")

    noise_high = comments_enabled and noise_ratio > gate.max_noise_ratio
    duplicate_high = comments_enabled and duplicate_ratio > gate.max_duplicate_ratio
    if noise_high:
        reasons.append("noise_high")
    if duplicate_high:
        reasons.append("duplicate_high")

    low_score = score < gate.min_quality_score
    if low_score:
        reasons.append("low_score")
    if stale:
        reasons.append("stale")
    if empty_result:
        reasons.append("empty_result")

    task_goal_met = (
        usable
        and not empty_result
        and not schema_invalid
        and not insufficient
        and not noise_high
        and not duplicate_high
        and not low_score
    )

    # 源级结论
    error_type: str | None = None
    if schema_invalid:
        error_type = "SCHEMA_INVALID"
    elif empty_result:
        error_type = "EMPTY_RESULT"

    if empty_result:
        outcome = Outcome.PARTIAL if usable else Outcome.FAILED
    elif schema_invalid:
        outcome = Outcome.PARTIAL if usable else Outcome.FAILED
    elif insufficient or noise_high or duplicate_high or low_score:
        outcome = Outcome.PARTIAL
    else:
        outcome = Outcome.SUCCESS

    if schema_invalid:
        breaker_action = "failure"
    elif empty_result or noise_high or duplicate_high:
        breaker_action = "soft_failure"
    elif outcome == Outcome.SUCCESS:
        breaker_action = "success"
    else:
        breaker_action = "none"

    return QualityReport(
        score=score,
        components=QualityComponents(
            completeness=completeness,
            comment_volume=comment_volume,
            effective_text=effective_text,
            freshness=freshness,
        ),
        stale=stale,
        duplicate_ratio=duplicate_ratio,
        noise_ratio=noise_ratio,
        invalid_ratio=round(float(invalid_ratio), 4),
        notes_count=len(notes_list),
        comments_count=total_comments,
        valid_comments=valid_comments,
        effective_comments=effective_comments,
        outcome=outcome,
        breaker_action=breaker_action,
        error_type=error_type,
        task_goal_met=task_goal_met,
        usable=usable,
        comments_enabled=comments_enabled,
        reasons=reasons,
    )
