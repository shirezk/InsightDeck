"""时间与序列化辅助函数。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return to_iso(utc_now())


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def display_time(value: str | None, tz_name: str = "Asia/Shanghai") -> str:
    dt = parse_iso(value)
    if dt is None:
        return "—"
    return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M")


def display_time_short(value: str | None, tz_name: str = "Asia/Shanghai") -> str:
    dt = parse_iso(value)
    if dt is None:
        return "—"
    return dt.astimezone(ZoneInfo(tz_name)).strftime("%m-%d %H:%M")


def date_bucket(now: datetime | None = None, tz_name: str = "Asia/Shanghai") -> str:
    dt = now or utc_now()
    return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d")


def dumps_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)


def loads_json(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default
