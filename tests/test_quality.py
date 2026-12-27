from datetime import datetime, timedelta, timezone

from xhs_insight.models import Comment, Note, Outcome, QualityGate
from xhs_insight.pipeline.anonymize import content_hash
from xhs_insight.pipeline.quality import evaluate_quality, is_noise_comment

NOW = datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)
GATE = QualityGate()


def make_notes(count: int, *, days_ago: int = 10) -> list[Note]:
    published = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [
        Note(
            note_id=f"n{i}",
            source="test",
            title=f"标题 {i}",
            content=f"正文内容 {i}",
            content_hash=content_hash(f"正文内容 {i}"),
            published_at=published,
            liked=i,
        )
        for i in range(count)
    ]


def make_comments(count: int, *, note_count: int = 10, days_ago: int = 10) -> list[Comment]:
    created = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    comments: list[Comment] = []
    for i in range(count):
        content = f"这是第 {i} 条真实的用户评论，描述了具体的困扰和体验。"
        comments.append(
            Comment(
                comment_id=f"c{i}",
                note_id=f"n{i % note_count}",
                source="test",
                content=content,
                like_count=i,
                created_at=created,
                content_hash=content_hash(content),
            )
        )
    return comments


def test_good_sample_passes_and_scores_high() -> None:
    notes = make_notes(12)
    comments = make_comments(110)
    verdict = evaluate_quality(notes, comments, GATE, now=NOW)
    assert verdict.task_goal_met is True
    assert verdict.outcome == Outcome.SUCCESS
    assert verdict.breaker_action == "success"
    assert verdict.score >= 90
    assert verdict.components.completeness == 100.0
    assert verdict.components.comment_volume == 100.0
    assert verdict.components.freshness == 100.0
    assert verdict.stale is False
    assert sum(1 for c in comments if c.is_noise) == 0


def test_empty_result_is_soft_failure() -> None:
    verdict = evaluate_quality(make_notes(10), [], GATE, now=NOW)
    assert verdict.usable is True  # 有笔记但缺评论
    assert verdict.outcome == Outcome.PARTIAL
    assert verdict.breaker_action == "soft_failure"
    assert verdict.error_type == "EMPTY_RESULT"
    assert "empty_result" in verdict.reasons

    empty = evaluate_quality([], [], GATE, now=NOW)
    assert empty.outcome == Outcome.FAILED
    assert empty.usable is False
    assert empty.breaker_action == "soft_failure"


def test_insufficient_counts_partial_without_breaker_failure() -> None:
    verdict = evaluate_quality(make_notes(3), make_comments(10, note_count=3), GATE, now=NOW)
    assert verdict.outcome == Outcome.PARTIAL
    assert verdict.breaker_action == "none"
    assert verdict.task_goal_met is False
    assert "insufficient" in verdict.reasons


def test_noise_and_duplicates_thresholds() -> None:
    notes = make_notes(10)
    comments = make_comments(100)
    # 60 条噪声（短文本）
    for i in range(60):
        comments[i].content = "111"
        comments[i].content_hash = content_hash("111")
    verdict = evaluate_quality(notes, comments, GATE, now=NOW)
    assert verdict.noise_ratio >= 0.5
    assert "noise_high" in verdict.reasons
    assert verdict.breaker_action == "soft_failure"
    assert verdict.task_goal_met is False

    duplicate_comments = make_comments(100)
    for i in range(60):
        duplicate_comments[i].content = duplicate_comments[0].content
        duplicate_comments[i].content_hash = duplicate_comments[0].content_hash
    duplicate = evaluate_quality(notes, duplicate_comments, GATE, now=NOW)
    assert duplicate.duplicate_ratio > 0.5
    assert "duplicate_high" in duplicate.reasons


def test_stale_sample_and_unknown_dates() -> None:
    old_notes = make_notes(10, days_ago=800)
    old_comments = make_comments(100, days_ago=800)
    stale = evaluate_quality(old_notes, old_comments, GATE, now=NOW)
    assert stale.stale is True
    assert stale.components.freshness == 0.0
    assert "stale" in stale.reasons

    unknown_notes = [
        Note(note_id=f"u{i}", source="t", title=f"t{i}", content=f"c{i}", content_hash=content_hash(f"c{i}"))
        for i in range(10)
    ]
    unknown_comments = [
        Comment(comment_id=f"uc{i}", note_id=f"u{i % 10}", source="t", content=f"这是第 {i} 条真实评论内容，信息充分。", content_hash=content_hash(f"这是第 {i} 条真实评论内容，信息充分。"))
        for i in range(100)
    ]
    unknown = evaluate_quality(unknown_notes, unknown_comments, GATE, now=NOW)
    assert unknown.components.freshness == 50.0
    assert unknown.stale is False


def test_comments_disabled_uses_neutral_scores() -> None:
    notes = make_notes(10)
    verdict = evaluate_quality(notes, [], GATE, comments_enabled=False, now=NOW)
    assert verdict.components.comment_volume == 100.0
    assert verdict.components.effective_text == 100.0
    assert verdict.task_goal_met is True
    assert "empty_result" not in verdict.reasons


def test_schema_invalid_ratio_counts_as_failure() -> None:
    verdict = evaluate_quality(make_notes(10), make_comments(100), GATE, invalid_ratio=0.2, now=NOW)
    assert verdict.error_type == "SCHEMA_INVALID"
    assert verdict.breaker_action == "failure"
    assert verdict.outcome == Outcome.PARTIAL
    assert verdict.task_goal_met is False


def test_noise_detection_rules() -> None:
    keywords = GATE.noise_keywords
    assert is_noise_comment("互粉互关", keywords)
    assert is_noise_comment("打卡", keywords)
    assert is_noise_comment("111", keywords)
    assert is_noise_comment("哈哈哈哈哈", keywords)
    assert is_noise_comment("加V了解更多优惠", keywords)
    assert not is_noise_comment("带狗坐高铁不让进车厢，只能办托运排队两个小时。", keywords)
