"""时间预算。"""

from __future__ import annotations

from datetime import datetime, timedelta

from .clock import Clock


class Deadline:
    """以绝对到期时间表示的截止窗口。"""

    def __init__(self, clock: Clock, seconds: float) -> None:
        self.clock = clock
        self.started = clock.now()
        self.expires: datetime = self.started + timedelta(seconds=max(0.0, seconds))

    @classmethod
    def from_expiry(cls, clock: Clock, expires: datetime) -> "Deadline":
        obj = cls.__new__(cls)
        obj.clock = clock
        obj.started = clock.now()
        obj.expires = expires
        return obj

    def remaining(self) -> float:
        return max(0.0, (self.expires - self.clock.now()).total_seconds())

    def expired(self) -> bool:
        return self.remaining() <= 0

    def capped(self, seconds: float) -> "Deadline":
        """在现有截止时间上叠加一个更短的窗口。"""
        candidate = self.clock.now() + timedelta(seconds=max(0.0, seconds))
        return Deadline.from_expiry(self.clock, min(self.expires, candidate))
