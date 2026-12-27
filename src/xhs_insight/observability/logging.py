"""结构化 JSONL 事件日志（F-28）。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import Settings
from ..utils import now_iso


class EventLogger:
    """把关键事件追加到 data/logs/xhs-insight-YYYYMMDD.jsonl，不写入原始文本。"""

    def __init__(self, settings: Settings) -> None:
        self.logs_dir: Path = settings.data_dir_path / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    def log(self, event: str, **fields: Any) -> None:
        record = {"ts": now_iso(), "event": event}
        record.update(fields)
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        path = self.logs_dir / f"xhs-insight-{day}.jsonl"
        try:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass

    def recent(self, limit: int = 100, event: str | None = None) -> list[dict[str, Any]]:
        """返回最近事件日志（新的在前），可选按事件名过滤。"""
        limit = max(1, min(int(limit), 500))
        event_filter = (event or "").strip()
        rows: list[dict[str, Any]] = []
        files = sorted(self.logs_dir.glob("xhs-insight-*.jsonl"), reverse=True)
        for path in files:
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                name = str(record.get("event") or "")
                if event_filter and name != event_filter:
                    continue
                detail_pairs = [
                    f"{key}={value}"
                    for key, value in record.items()
                    if key not in ("ts", "event") and value not in (None, "")
                ]
                rows.append(
                    {
                        "ts": record.get("ts"),
                        "event": name,
                        "detail": "; ".join(detail_pairs)[:300],
                    }
                )
                if len(rows) >= limit:
                    return rows
        return rows
