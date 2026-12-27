"""基于 SQLite 固定窗口的限流器（F-13），重启后计数保持。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..storage.sqlite import Database
from ..utils import parse_iso, to_iso
from .clock import Clock


class RateLimiter:
    def __init__(self, db: Database, rate_cfg: Any, clock: Clock) -> None:
        self.db = db
        self.cfg = rate_cfg
        self.clock = clock

    @staticmethod
    def _window_starts(now: datetime) -> dict[str, str]:
        minute = now.replace(second=0, microsecond=0)
        hour = minute.replace(minute=0)
        day = hour.replace(hour=0)
        return {"minute": to_iso(minute), "hour": to_iso(hour), "day": to_iso(day)}

    def _check_and_consume(self, source_id: str) -> tuple[bool, float | None]:
        """返回 (是否允许, 需等待秒数)。None 表示窗口已满，应跳过该源。"""
        now = self.clock.now()
        now_s = to_iso(now)
        windows = self._window_starts(now)
        limits = {
            "minute": int(getattr(self.cfg, "max_requests_per_minute", 8)),
            "hour": int(getattr(self.cfg, "max_requests_per_hour", 60)),
            "day": int(getattr(self.cfg, "max_requests_per_day", 200)),
        }
        min_interval_ms = int(getattr(self.cfg, "min_interval_ms", 1500))

        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO source_health (source_id, updated_at) VALUES (?, ?)",
                (source_id, now_s),
            )
            row = conn.execute(
                "SELECT last_request_at FROM source_health WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            last = parse_iso(row["last_request_at"] if row else None)
            if last is not None:
                elapsed_ms = (now - last).total_seconds() * 1000.0
                if elapsed_ms < min_interval_ms:
                    return False, max(0.05, (min_interval_ms - elapsed_ms) / 1000.0 + 0.02)
            for window_type, window_start in windows.items():
                count_row = conn.execute(
                    "SELECT count FROM rate_limit_counters WHERE source_id = ? "
                    "AND window_type = ? AND window_start = ?",
                    (source_id, window_type, window_start),
                ).fetchone()
                if count_row is not None and int(count_row["count"]) >= limits[window_type]:
                    return False, None
            for window_type, window_start in windows.items():
                conn.execute(
                    "INSERT INTO rate_limit_counters (source_id, window_type, window_start, count) "
                    "VALUES (?, ?, ?, 1) ON CONFLICT(source_id, window_type, window_start) "
                    "DO UPDATE SET count = count + 1",
                    (source_id, window_type, window_start),
                )
            conn.execute(
                "UPDATE source_health SET last_request_at = ? WHERE source_id = ?",
                (now_s, source_id),
            )
        return True, None

    def try_acquire(self, source_id: str) -> bool:
        """检查三个窗口与最小间隔，全部通过则原子预占一次请求。"""
        return self._check_and_consume(source_id)[0]

    async def acquire(
        self,
        source_id: str,
        clock: Clock,
        deadline: Any | None = None,
        max_wait_s: float = 6.0,
    ) -> bool:
        """同源请求最小间隔内自动等待；窗口耗尽或等待超出预算时返回 False。"""
        for _ in range(3):
            allowed, wait_s = self._check_and_consume(source_id)
            if allowed:
                return True
            if wait_s is None or wait_s > max_wait_s:
                return False
            if deadline is not None and wait_s >= deadline.remaining():
                return False
            await clock.sleep(wait_s)
        return False

    def reset(self, source_id: str | None = None) -> int:
        """清零指定源的本地限流窗口与最近请求时间；source_id 为 None 时作用于全部源。"""
        with self.db.transaction() as conn:
            if source_id is None:
                cur = conn.execute("DELETE FROM rate_limit_counters")
                conn.execute("UPDATE source_health SET last_request_at = NULL")
            else:
                cur = conn.execute(
                    "DELETE FROM rate_limit_counters WHERE source_id = ?", (source_id,)
                )
                conn.execute(
                    "UPDATE source_health SET last_request_at = NULL WHERE source_id = ?",
                    (source_id,),
                )
            return int(cur.rowcount or 0)

    def usage(self, source_id: str) -> dict[str, int]:
        now = self.clock.now()
        windows = self._window_starts(now)
        out: dict[str, int] = {}
        with self.db.connection() as conn:
            for window_type, window_start in windows.items():
                row = conn.execute(
                    "SELECT count FROM rate_limit_counters WHERE source_id = ? "
                    "AND window_type = ? AND window_start = ?",
                    (source_id, window_type, window_start),
                ).fetchone()
                out[window_type] = int(row["count"]) if row else 0
        return out
