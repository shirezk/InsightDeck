"""适配器协议与请求统计（对应 PRD 8.2）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..models import Comment, HealthStatus, Note, SourceCapability


@dataclass
class AdapterFetchStats:
    raw_notes: int = 0
    invalid_notes: int = 0
    raw_comments: int = 0
    invalid_comments: int = 0

    @property
    def invalid_ratio(self) -> float:
        total = self.raw_notes + self.raw_comments
        invalid = self.invalid_notes + self.invalid_comments
        if total <= 0:
            return 0.0
        return min(1.0, invalid / total)


class CollectorAdapter(Protocol):
    source_id: str
    capability: SourceCapability
    stats: AdapterFetchStats

    async def health_check(self) -> HealthStatus: ...

    async def search_notes(self, keyword: str, limit: int) -> list[Note]: ...

    async def get_comments(self, note_id: str, limit: int) -> list[Comment]: ...

    async def close(self) -> None: ...
