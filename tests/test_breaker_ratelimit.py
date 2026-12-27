from datetime import datetime, timezone

from xhs_insight.resilience.breaker import CircuitBreaker
from xhs_insight.resilience.errors import ErrorType
from xhs_insight.resilience.clock import FakeClock
from xhs_insight.resilience.rate_limit import RateLimiter
from xhs_insight.storage.repository import Repository
from xhs_insight.storage.sqlite import Database

START = datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)


def make_deps(tmp_path):
    db = Database(tmp_path / "test.db")
    db.migrate()
    repo = Repository(db)
    clock = FakeClock(START)
    return db, repo, clock


def make_breaker(tmp_path):
    from xhs_insight.config import BreakerConfig

    db, repo, clock = make_deps(tmp_path)
    cfg = BreakerConfig()
    return CircuitBreaker(db, cfg, clock), clock, db


def test_breaker_opens_after_consecutive_failures_and_recovers(tmp_path) -> None:
    breaker, clock, _db = make_breaker(tmp_path)
    source = "openany_xhs"
    for _ in range(2):
        breaker.record_failure(source, ErrorType.TIMEOUT)
    assert breaker.may_call(source).allowed is True
    breaker.record_failure(source, ErrorType.TIMEOUT)
    snap = breaker.snapshot(source)
    assert snap["state"] == "OPEN"
    assert snap["consecutive_failures"] == 3
    decision = breaker.may_call(source)
    assert decision.allowed is False
    assert decision.reason == "breaker_open"

    # 冷却到期后半开
    clock.advance(301)
    probe = breaker.may_call(source)
    assert probe.allowed is True and probe.probe is True
    assert breaker.snapshot(source)["state"] == "HALF_OPEN"
    breaker.record_success(source)
    assert breaker.snapshot(source)["state"] == "HALF_OPEN"
    breaker.record_success(source)
    snap = breaker.snapshot(source)
    assert snap["state"] == "CLOSED"
    assert snap["consecutive_failures"] == 0


def test_half_open_failure_reopens_and_persists(tmp_path) -> None:
    breaker, clock, db = make_breaker(tmp_path)
    source = "openany_xhs"
    for _ in range(3):
        breaker.record_failure(source, ErrorType.NETWORK_ERROR)
    clock.advance(301)
    assert breaker.may_call(source).allowed is True
    breaker.record_failure(source, ErrorType.NETWORK_ERROR)
    assert breaker.snapshot(source)["state"] == "OPEN"
    # 重新加载后状态保持
    from xhs_insight.config import BreakerConfig

    reloaded = CircuitBreaker(db, BreakerConfig(), clock)
    assert reloaded.snapshot(source)["state"] == "OPEN"


def test_auth_failure_requires_manual_reset(tmp_path) -> None:
    breaker, clock, _db = make_breaker(tmp_path)
    source = "xpzouying_xhs"
    breaker.record_failure(source, ErrorType.AUTH_REQUIRED)
    breaker.record_failure(source, ErrorType.AUTH_REQUIRED)
    breaker.record_failure(source, ErrorType.AUTH_REQUIRED)
    snap = breaker.snapshot(source)
    assert snap["state"] == "OPEN"
    assert snap["manual_reset_required"] == 1
    clock.advance(7200)
    decision = breaker.may_call(source)
    assert decision.allowed is False
    reset = breaker.reset(source)
    assert reset["state"] == "CLOSED"
    assert reset["manual_reset_required"] == 0
    assert breaker.may_call(source).allowed is True


def test_two_soft_failures_count_as_one_breaker_failure(tmp_path) -> None:
    breaker, _clock, _db = make_breaker(tmp_path)
    source = "openany_xhs"
    breaker.record_soft_failure(source, ErrorType.EMPTY_RESULT)
    snap = breaker.snapshot(source)
    assert snap["consecutive_failures"] == 0
    assert snap["consecutive_soft_failures"] == 1
    breaker.record_soft_failure(source, ErrorType.EMPTY_RESULT)
    snap = breaker.snapshot(source)
    assert snap["consecutive_failures"] == 1
    assert snap["state"] == "CLOSED"


def test_rate_limiter_min_interval_and_windows(tmp_path) -> None:
    from xhs_insight.config import PerSourceRateLimit

    db, _repo, clock = make_deps(tmp_path)
    cfg = PerSourceRateLimit(
        max_requests_per_minute=12,
        max_requests_per_hour=120,
        max_requests_per_day=400,
    )
    limiter = RateLimiter(db, cfg, clock)
    source = "openany_xhs"
    assert limiter.try_acquire(source) is True
    # 间隔不足
    assert limiter.try_acquire(source) is False
    clock.advance(2)
    for _ in range(11):
        clock.advance(2)
        assert limiter.try_acquire(source) is True
    # 已满 12 次/分钟
    clock.advance(2)
    assert limiter.try_acquire(source) is False
    usage = limiter.usage(source)
    assert usage["minute"] == 12
    # 跨到下一分钟可继续
    clock.advance(45)
    assert limiter.try_acquire(source) is True
    # 新实例读取持久化计数
    new_limiter = RateLimiter(db, cfg, clock)
    assert new_limiter.usage(source)["minute"] == 1

    # 手动清零：分钟/小时/天窗口与最近请求时间全部重置，立即允许再次请求
    cleared = limiter.reset(source)
    assert cleared >= 3
    assert limiter.usage(source) == {"minute": 0, "hour": 0, "day": 0}
    assert limiter.try_acquire(source) is True
