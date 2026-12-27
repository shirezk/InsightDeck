"""第三方网页补充的 SQLite 缓存与执行追踪。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from ..storage.sqlite import Database
from ..utils import loads_json, to_iso


def _now_utc(clock: Any) -> datetime:
    value = clock.now()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def url_hash(url: str) -> str:
    return hashlib.sha1(str(url or "").encode("utf-8")).hexdigest()


class WebSupplementCacheRepo:
    """封装搜索缓存、抓取缓存、追踪记录和当日费用统计。"""

    def __init__(self, db: Database, clock: Any) -> None:
        self.db = db
        self.clock = clock

    # ---------- Search cache ----------

    def get_search_cache(self, cache_key: str) -> list[dict[str, Any]] | None:
        now = _now_utc(self.clock)
        now_iso = to_iso(now)
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT id, payload_json FROM web_search_cache WHERE cache_key=? AND expires_at > ?",
                (cache_key, now_iso),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE web_search_cache SET hit_count=hit_count+1 WHERE id=?",
                (row["id"],),
            )
        payload = loads_json(row["payload_json"], [])
        if not isinstance(payload, list):
            return None
        return [item for item in payload if isinstance(item, dict)]

    def set_search_cache(
        self,
        *,
        provider: str,
        cache_key: str,
        query: str,
        query_kind: str,
        count: int,
        need_content: bool,
        payload: list[dict[str, Any]],
        ttl_s: int,
    ) -> None:
        now = _now_utc(self.clock)
        expires = now + timedelta(seconds=max(60, int(ttl_s)))
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO web_search_cache("
                "provider, cache_key, query, query_kind, count, need_content, payload_json, fetched_at, expires_at"
                ") VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(cache_key) DO UPDATE SET "
                "payload_json=excluded.payload_json, fetched_at=excluded.fetched_at, expires_at=excluded.expires_at",
                (
                    provider,
                    cache_key,
                    query,
                    query_kind,
                    int(count),
                    1 if need_content else 0,
                    json.dumps(payload, ensure_ascii=False),
                    to_iso(now),
                    to_iso(expires),
                ),
            )

    # ---------- Fetch cache ----------

    def get_fetch_cache(self, url: str) -> dict[str, Any] | None:
        now = _now_utc(self.clock)
        key = url_hash(url)
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT id, title, content_md FROM web_fetch_cache WHERE url_hash=? AND expires_at > ?",
                (key, to_iso(now)),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE web_fetch_cache SET hit_count=hit_count+1 WHERE id=?",
                (row["id"],),
            )
        return {"url": url, "title": row["title"] or "", "content": row["content_md"] or ""}

    def set_fetch_cache(
        self,
        *,
        provider: str,
        url: str,
        title: str,
        content: str,
        ttl_s: int,
    ) -> None:
        now = _now_utc(self.clock)
        expires = now + timedelta(seconds=max(60, int(ttl_s)))
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO web_fetch_cache("
                "provider, url_hash, url, title, content_md, fetched_at, expires_at"
                ") VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(url_hash) DO UPDATE SET "
                "title=excluded.title, content_md=excluded.content_md, fetched_at=excluded.fetched_at, expires_at=excluded.expires_at",
                (
                    provider,
                    url_hash(url),
                    url,
                    title,
                    content,
                    to_iso(now),
                    to_iso(expires),
                ),
            )

    # ---------- Traces / spend ----------

    def record_trace(
        self,
        *,
        task_id: str,
        template_id: str,
        entity_key: str,
        request_kind: str,
        query_kind: str,
        query_text: str,
        provider: str,
        status: str,
        error_code: str = "",
        result_count: int = 0,
        kept_count: int = 0,
        latency_ms: int = 0,
        cache_hit: bool = False,
        cost_cny: float = 0.0,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO web_supplement_traces("
                "task_id, template_id, entity_key, request_kind, query_kind, query_text, provider, "
                "status, error_code, result_count, kept_count, latency_ms, cache_hit, cost_cny, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    template_id,
                    entity_key[:200],
                    request_kind,
                    query_kind[:40],
                    query_text[:1000],
                    provider,
                    status,
                    error_code[:80],
                    int(result_count),
                    int(kept_count),
                    int(latency_ms),
                    1 if cache_hit else 0,
                    float(cost_cny),
                    to_iso(_now_utc(self.clock)),
                ),
            )

    def daily_spend_cny(self) -> float:
        today = _now_utc(self.clock).strftime("%Y-%m-%d")
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_cny), 0) AS total FROM web_supplement_traces "
                "WHERE created_at LIKE ?",
                (f"{today}%",),
            ).fetchone()
        return float(row["total"] or 0.0) if row is not None else 0.0

    def list_task_traces(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM web_supplement_traces WHERE task_id=? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
        return [dict(row) for row in rows]


__all__ = ["WebSupplementCacheRepo", "url_hash"]
