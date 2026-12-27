"""可注入时钟，便于测试冷却、窗口与退避。"""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...

    async def sleep(self, seconds: float) -> None: ...

    def random(self) -> float: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    async def sleep(self, seconds: float) -> None:
        if seconds > 0:
            await asyncio.sleep(seconds)

    def random(self) -> float:
        return random.random()


class FakeClock:
    """测试时钟：睡眠会推进内部时间，随机数可按队列注入。"""

    def __init__(
        self,
        start: datetime | None = None,
        random_values: list[float] | None = None,
    ) -> None:
        self._now = start or datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)
        self._random_values = list(random_values or [])
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self._now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if seconds > 0:
            self._now = self._now + timedelta(seconds=seconds)

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)

    def random(self) -> float:
        if self._random_values:
            return self._random_values.pop(0)
        return 0.0
