"""每源独立的熔断器，状态持久化到 SQLite（F-12）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from ..storage.sqlite import Database
from ..utils import parse_iso, to_iso
from .clock import Clock
from .errors import ErrorType, policy_for


@dataclass
class GateDecision:
    allowed: bool
    reason: str  # ok | breaker_probe | breaker_open
    probe: bool = False


class CircuitBreaker:
    def __init__(self, db: Database, cfg: Any, clock: Clock) -> None:
        self.db = db
        self.cfg = cfg
        self.clock = clock

    # ---------- helpers ----------

    def _ensure(self, conn, source_id: str, now_s: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO source_health (source_id, updated_at) VALUES (?, ?)",
            (source_id, now_s),
        )

    @staticmethod
    def _row(conn, source_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM source_health WHERE source_id = ?", (source_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def _cooldown_s(self, kind: str) -> int:
        if kind == "rate_limit":
            return int(getattr(self.cfg, "open_duration_rate_limit_s", 900))
        if kind == "auth":
            return int(getattr(self.cfg, "open_duration_auth_s", 3600))
        return int(getattr(self.cfg, "open_duration_s", 300))

    def _apply_failure(
        self,
        conn,
        source_id: str,
        error_type: ErrorType | str,
        now,
        now_s: str,
    ) -> None:
        policy = policy_for(error_type)
        cooldown = self._cooldown_s(policy.cooldown_kind)
        conn.execute(
            "INSERT INTO breaker_events (source_id, event, error_type, detail, created_at) "
            "VALUES (?, 'FAILURE', ?, ?, ?)",
            (source_id, str(getattr(error_type, "value", error_type)), None, now_s),
        )
        row = self._row(conn, source_id)
        assert row is not None
        prev_state = row["state"]
        consecutive = int(row["consecutive_failures"]) + 1
        window_s = int(getattr(self.cfg, "failure_window_s", 60))
        window_start = to_iso(now - timedelta(seconds=window_s))
        window_failures = conn.execute(
            "SELECT COUNT(*) AS c FROM breaker_events "
            "WHERE source_id = ? AND event = 'FAILURE' AND created_at >= ?",
            (source_id, window_start),
        ).fetchone()["c"]
        failure_threshold = int(getattr(self.cfg, "failure_threshold", 3))
        failure_window = int(getattr(self.cfg, "failure_window", 5))

        should_open = prev_state != "CLOSED" or (
            consecutive >= failure_threshold or int(window_failures) >= failure_window
        )
        if should_open:
            next_probe = to_iso(now + timedelta(seconds=cooldown))
            manual = 1 if policy.manual_reset else 0
            conn.execute(
                "UPDATE source_health SET state = 'OPEN', consecutive_failures = ?, "
                "consecutive_soft_failures = 0, half_open_successes = 0, opened_at = ?, "
                "next_probe_at = ?, manual_reset_required = ?, last_error = ?, "
                "last_error_type = ?, updated_at = ? WHERE source_id = ?",
                (
                    consecutive,
                    now_s,
                    next_probe,
                    manual,
                    f"{getattr(error_type, 'value', error_type)}",
                    str(getattr(error_type, "value", error_type)),
                    now_s,
                    source_id,
                ),
            )
            if prev_state != "OPEN":
                conn.execute(
                    "INSERT INTO breaker_events (source_id, event, error_type, detail, created_at) "
                    "VALUES (?, 'STATE_CHANGE', ?, ?, ?)",
                    (
                        source_id,
                        str(getattr(error_type, "value", error_type)),
                        f"{prev_state} -> OPEN",
                        now_s,
                    ),
                )
        else:
            conn.execute(
                "UPDATE source_health SET consecutive_failures = ?, last_error = ?, "
                "last_error_type = ?, updated_at = ? WHERE source_id = ?",
                (
                    consecutive,
                    str(getattr(error_type, "value", error_type)),
                    str(getattr(error_type, "value", error_type)),
                    now_s,
                    source_id,
                ),
            )

    # ---------- public API ----------

    def ensure_source(self, source_id: str) -> None:
        with self.db.transaction() as conn:
            self._ensure(conn, source_id, to_iso(self.clock.now()))

    def ensure_sources(self, source_ids: list[str]) -> None:
        now_s = to_iso(self.clock.now())
        with self.db.transaction() as conn:
            for source_id in source_ids:
                self._ensure(conn, source_id, now_s)

    def may_call(self, source_id: str) -> GateDecision:
        now = self.clock.now()
        now_s = to_iso(now)
        with self.db.transaction() as conn:
            self._ensure(conn, source_id, now_s)
            row = self._row(conn, source_id)
            assert row is not None
            state = row["state"]
            if state == "CLOSED":
                return GateDecision(True, "ok")
            if state == "OPEN":
                if row["manual_reset_required"]:
                    return GateDecision(False, "breaker_open")
                next_probe = parse_iso(row["next_probe_at"])
                if next_probe is not None and next_probe <= now:
                    conn.execute(
                        "UPDATE source_health SET state = 'HALF_OPEN', "
                        "half_open_successes = 0, updated_at = ? WHERE source_id = ?",
                        (now_s, source_id),
                    )
                    conn.execute(
                        "INSERT INTO breaker_events (source_id, event, detail, created_at) "
                        "VALUES (?, 'STATE_CHANGE', 'OPEN -> HALF_OPEN', ?)",
                        (source_id, now_s),
                    )
                    return GateDecision(True, "breaker_probe", True)
                return GateDecision(False, "breaker_open")
            # HALF_OPEN：单任务串行，天然满足一次只允许 1 个试探
            return GateDecision(True, "breaker_probe", True)

    def record_success(self, source_id: str) -> None:
        now_s = to_iso(self.clock.now())
        success_threshold = int(getattr(self.cfg, "success_threshold", 2))
        with self.db.transaction() as conn:
            self._ensure(conn, source_id, now_s)
            row = self._row(conn, source_id)
            assert row is not None
            if row["state"] == "HALF_OPEN":
                successes = int(row["half_open_successes"]) + 1
                if successes >= success_threshold:
                    conn.execute(
                        "UPDATE source_health SET state = 'CLOSED', consecutive_failures = 0, "
                        "consecutive_soft_failures = 0, half_open_successes = 0, opened_at = NULL, "
                        "next_probe_at = NULL, manual_reset_required = 0, last_success_at = ?, "
                        "updated_at = ? WHERE source_id = ?",
                        (now_s, now_s, source_id),
                    )
                    conn.execute(
                        "INSERT INTO breaker_events (source_id, event, detail, created_at) "
                        "VALUES (?, 'STATE_CHANGE', 'HALF_OPEN -> CLOSED', ?)",
                        (source_id, now_s),
                    )
                else:
                    conn.execute(
                        "UPDATE source_health SET half_open_successes = ?, last_success_at = ?, "
                        "updated_at = ? WHERE source_id = ?",
                        (successes, now_s, now_s, source_id),
                    )
                conn.execute(
                    "INSERT INTO breaker_events (source_id, event, created_at) "
                    "VALUES (?, 'SUCCESS', ?)",
                    (source_id, now_s),
                )
            else:
                conn.execute(
                    "UPDATE source_health SET consecutive_failures = 0, "
                    "consecutive_soft_failures = 0, last_success_at = ?, updated_at = ? "
                    "WHERE source_id = ?",
                    (now_s, now_s, source_id),
                )
                conn.execute(
                    "INSERT INTO breaker_events (source_id, event, created_at) "
                    "VALUES (?, 'SUCCESS', ?)",
                    (source_id, now_s),
                )

    def record_failure(self, source_id: str, error_type: ErrorType | str, detail: str = "") -> None:
        now = self.clock.now()
        now_s = to_iso(now)
        with self.db.transaction() as conn:
            self._ensure(conn, source_id, now_s)
            self._apply_failure(conn, source_id, error_type, now, now_s)

    def record_soft_failure(self, source_id: str, error_type: ErrorType | str = ErrorType.EMPTY_RESULT) -> None:
        now = self.clock.now()
        now_s = to_iso(now)
        with self.db.transaction() as conn:
            self._ensure(conn, source_id, now_s)
            row = self._row(conn, source_id)
            assert row is not None
            soft = int(row["consecutive_soft_failures"]) + 1
            conn.execute(
                "INSERT INTO breaker_events (source_id, event, error_type, created_at) "
                "VALUES (?, 'SOFT_FAILURE', ?, ?)",
                (source_id, str(getattr(error_type, "value", error_type)), now_s),
            )
            if soft >= 2:
                # 连续 2 次软失败记 1 次熔断失败
                self._apply_failure(conn, source_id, ErrorType.EMPTY_RESULT, now, now_s)
            else:
                conn.execute(
                    "UPDATE source_health SET consecutive_soft_failures = ?, updated_at = ? "
                    "WHERE source_id = ?",
                    (soft, now_s, source_id),
                )

    def reset(self, source_id: str) -> dict[str, Any]:
        now_s = to_iso(self.clock.now())
        with self.db.transaction() as conn:
            self._ensure(conn, source_id, now_s)
            conn.execute(
                "UPDATE source_health SET state = 'CLOSED', consecutive_failures = 0, "
                "consecutive_soft_failures = 0, half_open_successes = 0, opened_at = NULL, "
                "next_probe_at = NULL, manual_reset_required = 0, last_error = NULL, "
                "last_error_type = NULL, updated_at = ? WHERE source_id = ?",
                (now_s, source_id),
            )
            conn.execute(
                "INSERT INTO breaker_events (source_id, event, detail, created_at) "
                "VALUES (?, 'RESET', 'manual reset', ?)",
                (source_id, now_s),
            )
        return self.snapshot(source_id)

    def snapshot(self, source_id: str) -> dict[str, Any]:
        with self.db.connection() as conn:
            row = self._row(conn, source_id)
        if row is None:
            row = {
                "source_id": source_id,
                "state": "CLOSED",
                "consecutive_failures": 0,
                "consecutive_soft_failures": 0,
                "half_open_successes": 0,
                "opened_at": None,
                "next_probe_at": None,
                "last_error": None,
                "last_error_type": None,
                "last_success_at": None,
                "last_request_at": None,
                "manual_reset_required": 0,
                "updated_at": None,
            }
        return row
