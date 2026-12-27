"""SQLite 数据访问层。"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Iterable, Sequence

from ..models import Comment, Note, PainPoint
from ..utils import dumps_json, loads_json, now_iso, to_iso
from .sqlite import Database

TASK_UPDATABLE = {
    "status",
    "degraded",
    "sources_tried",
    "source_used",
    "fallback_reason",
    "notes_count",
    "comments_count",
    "quality_score",
    "quality_components_json",
    "stale",
    "truncated",
    "llm_degraded",
    "prompt_tokens",
    "completion_tokens",
    "error_summary",
    "finished_at",
    "cache_hit",
    "cached_from_task_id",
    "params_json",
    "cache_key",
    "source_policy",
    "platform_stats_json",
    "cancelled",
    "template_id",
    "template_version",
    "template_params_json",
    "corpus_task_id",
    "analysis_notes_used",
    "analysis_comments_used",
    "analysis_chunks",
    "analysis_chunk_limit",
    "analysis_chunk_token_budget",
    "analysis_mode",
    "analysis_plan_json",
    "analysis_plan_status",
    "analysis_estimated_cost",
    "analysis_actual_cost",
    "updated_at",
}

WATCH_RULE_UPDATABLE = {
    "name",
    "keyword",
    "params_json",
    "interval_minutes",
    "enabled",
    "next_run_at",
    "last_run_at",
    "last_task_id",
    "template_id",
    "template_params_json",
    "updated_at",
}

TERMINAL_STATUSES = (
    "report_ready",
    "partial_report",
    "collected",
    "needs_manual_input",
    "analyzed",
    "failed",
)


def _as_mapping(item: Any) -> dict[str, Any]:
    if hasattr(item, "model_dump"):
        return item.model_dump(mode="json")
    if isinstance(item, dict):
        return dict(item)
    raise TypeError(f"无法序列化的条目类型：{type(item).__name__}")


def _to_jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _to_jsonable(item) for key, item in value.items()}
    return value


def _finding_dedupe_key(item_type: str, title: str) -> str:
    normalized = re.sub(r"\s+", "", str(title or "")).casefold()
    return f"{item_type}:{normalized}"[:200] if normalized else item_type


class Repository:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ---------- tasks ----------

    def create_task(
        self,
        *,
        task_id: str,
        keyword: str,
        mode: str,
        status: str = "pending",
        params_json: str,
        cache_key: str | None = None,
        source_policy: str = "default",
        template_id: str = "pain_point",
        template_version: str = "1.0",
        template_params_json: str = "{}",
        corpus_task_id: str | None = None,
    ) -> dict[str, Any]:
        timestamp = now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO tasks (id, keyword, mode, status, params_json, cache_key, "
                "source_policy, template_id, template_version, template_params_json, "
                "corpus_task_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    keyword,
                    mode,
                    status,
                    params_json,
                    cache_key,
                    source_policy,
                    template_id or "pain_point",
                    template_version or "1.0",
                    template_params_json or "{}",
                    corpus_task_id,
                    timestamp,
                    timestamp,
                ),
            )
        task = self.get_task(task_id)
        assert task is not None
        return task

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row is not None else None

    def update_task(self, task_id: str, **fields: Any) -> None:
        updates = {k: v for k, v in fields.items() if k in TASK_UPDATABLE}
        if not updates:
            return
        if "updated_at" not in updates:
            updates["updated_at"] = now_iso()
        columns = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [task_id]
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE tasks SET {columns} WHERE id = ?", values)

    def list_tasks(
        self,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        keyword: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if keyword:
            clauses.append("keyword LIKE ?")
            params.append(f"%{keyword}%")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, offset])
        with self.db.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def list_keyword_library(self) -> list[dict[str, Any]]:
        """汇总历史任务中出现过的关键词、任务/报告数量与最近任务。"""
        with self.db.connection() as conn:
            task_rows = conn.execute(
                "SELECT id, keyword, status, created_at, cancelled, degraded FROM tasks "
                "ORDER BY created_at DESC, id DESC"
            ).fetchall()
            report_rows = conn.execute(
                "SELECT t.id, t.keyword, t.created_at FROM reports r "
                "JOIN tasks t ON t.id = r.task_id ORDER BY t.created_at DESC, t.id DESC"
            ).fetchall()
        entries: dict[str, dict[str, Any]] = {}
        for row in task_rows:
            keyword = str(row["keyword"] or "").strip()
            if not keyword:
                continue
            entry = entries.setdefault(
                keyword,
                {
                    "keyword": keyword,
                    "task_count": 0,
                    "report_count": 0,
                    "latest_task": None,
                    "latest_report_task_id": None,
                },
            )
            entry["task_count"] += 1
            if row["status"] in ("report_ready", "partial_report"):
                entry["report_count"] += 1
            if entry["latest_task"] is None:
                entry["latest_task"] = {
                    "id": row["id"],
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "cancelled": bool(row["cancelled"]),
                    "degraded": bool(row["degraded"]),
                }
        for row in report_rows:
            entry = entries.get(str(row["keyword"] or "").strip())
            if entry is not None and entry["latest_report_task_id"] is None:
                entry["latest_report_task_id"] = row["id"]
        return list(entries.values())

    def status_counts(self) -> dict[str, int]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM tasks GROUP BY status"
            ).fetchall()
        return {row["status"]: int(row["c"]) for row in rows}

    def recover_interrupted_tasks(self) -> int:
        """服务重启恢复：已采集到数据的任务回到待分析，保留样本；无数据的运行态任务标记失败。"""
        timestamp = now_iso()
        restart_error_marker = "服务重启导致任务中断%"
        with self.db.transaction() as conn:
            recovered = conn.execute(
                "UPDATE tasks SET status = 'collected', "
                "error_summary = ?, finished_at = NULL, updated_at = ? "
                "WHERE (status IN ('pending','collecting','analyzing') "
                "OR (status = 'failed' AND error_summary LIKE ?)) "
                "AND (notes_count > 0 OR comments_count > 0 "
                "OR EXISTS (SELECT 1 FROM notes n WHERE n.task_id = tasks.id) "
                "OR EXISTS (SELECT 1 FROM comments c WHERE c.task_id = tasks.id))",
                (
                    "服务重启时保留了已采集数据，可直接继续分析生成报告",
                    timestamp,
                    restart_error_marker,
                ),
            ).rowcount
            failed = conn.execute(
                "UPDATE tasks SET status = 'failed', error_summary = ?, "
                "finished_at = ?, updated_at = ? WHERE status IN ('pending','collecting','analyzing')",
                (
                    "服务重启导致任务中断，尚未采集到可用数据，请重新发起任务",
                    timestamp,
                    timestamp,
                ),
            ).rowcount
            return int(recovered or 0) + int(failed or 0)

    def dashboard_stats(self) -> dict[str, Any]:
        with self.db.connection() as conn:
            def scalar(sql: str, params: tuple = ()) -> Any:
                row = conn.execute(sql, params).fetchone()
                return row[0] if row else None

            total_tasks = int(scalar("SELECT COUNT(*) FROM tasks") or 0)
            total_reports = int(scalar("SELECT COUNT(*) FROM reports") or 0)
            run_tasks = int(scalar("SELECT COUNT(*) FROM tasks WHERE mode = 'run'") or 0)
            report_tasks = int(
                scalar("SELECT COUNT(*) FROM tasks WHERE status IN ('report_ready','partial_report')") or 0
            )
            avg_quality = scalar("SELECT AVG(quality_score) FROM tasks WHERE quality_score IS NOT NULL")
            degraded_tasks = int(
                scalar(
                    "SELECT COUNT(*) FROM tasks WHERE degraded = 1 AND status IN ("
                    "'collected','analyzed','report_ready','partial_report')"
                )
                or 0
            )
            auto_eligible = int(
                scalar(
                    "SELECT COUNT(*) FROM tasks WHERE source_used IS NOT NULL AND source_used != '' "
                    "AND source_used NOT LIKE '%manual_import%' AND status IN "
                    "('collected','analyzed','report_ready','partial_report')"
                )
                or 0
            )
            auto_ok = int(
                scalar(
                    "SELECT COUNT(*) FROM tasks WHERE source_used IS NOT NULL AND source_used != '' "
                    "AND source_used NOT LIKE '%manual_import%' AND degraded = 0 "
                    "AND COALESCE(quality_score, 0) >= 60 AND status IN "
                    "('collected','analyzed','report_ready','partial_report')"
                )
                or 0
            )
            cache_hits = int(scalar("SELECT COUNT(*) FROM tasks WHERE cache_hit = 1") or 0)
            notes_total = int(scalar("SELECT COUNT(*) FROM notes") or 0)
        return {
            "total_tasks": total_tasks,
            "total_reports": total_reports,
            "run_tasks": run_tasks,
            "report_tasks": report_tasks,
            "report_rate": round(report_tasks / run_tasks, 3) if run_tasks else None,
            "avg_quality": round(float(avg_quality), 1) if avg_quality is not None else None,
            "degraded_tasks": degraded_tasks,
            "auto_success_rate": round(auto_ok / auto_eligible, 3) if auto_eligible else None,
            "cache_hits": cache_hits,
            "notes_total": notes_total,
        }

    def delete_task(self, task_id: str) -> dict[str, Any]:
        """删除任务及其级联数据，返回需要清理的报告文件路径。"""
        with self.db.transaction() as conn:
            exists = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if exists is None:
                return {"deleted": False, "report_files": []}
            report = conn.execute(
                "SELECT file_path_md, file_path_json FROM reports WHERE task_id = ?", (task_id,)
            ).fetchone()
            files = [
                p
                for p in ((report["file_path_md"], report["file_path_json"]) if report else ())
                if p
            ]
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return {"deleted": True, "report_files": files}

    def list_linked_reports(self, task_id: str) -> list[dict[str, Any]]:
        """返回任务自身报告与 corpus_task_id 指向该任务的所有子分析任务报告。"""
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT r.task_id AS report_task_id, r.id AS report_id, r.status AS status, "
                "r.template_id AS template_id, COALESCE(rt.name, '') AS template_name, "
                "r.template_version AS template_version, r.template_params_json AS template_params_json, "
                "r.prompt_version AS prompt_version, r.created_at AS generated_at, "
                "t.keyword AS keyword, t.quality_score AS quality_score, "
                "t.corpus_task_id AS corpus_task_id, t.finished_at AS finished_at "
                "FROM reports r JOIN tasks t ON t.id = r.task_id "
                "LEFT JOIN report_templates rt ON rt.template_id = r.template_id "
                "AND rt.version = r.template_version "
                "WHERE r.task_id = ? OR t.corpus_task_id = ? "
                "ORDER BY CASE WHEN r.task_id = ? THEN 0 ELSE 1 END, r.created_at DESC, r.task_id DESC",
                (task_id, task_id, task_id),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["template_params"] = loads_json(item.pop("template_params_json", "{}"), {}) or {}
            item["is_self"] = item["report_task_id"] == task_id
            results.append(item)
        return results

    # ---------- watch rules ----------

    def create_watch_rule(
        self,
        *,
        rule_id: str,
        name: str,
        keyword: str,
        params_json: str,
        interval_minutes: int,
        enabled: bool,
        next_run_at: str,
        template_id: str = "pain_point",
        template_params_json: str = "{}",
    ) -> dict[str, Any]:
        timestamp = now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO watch_rules (id, name, keyword, params_json, interval_minutes, enabled, "
                "next_run_at, created_at, updated_at, template_id, template_params_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rule_id,
                    name,
                    keyword,
                    params_json,
                    interval_minutes,
                    1 if enabled else 0,
                    next_run_at,
                    timestamp,
                    timestamp,
                    template_id or "pain_point",
                    template_params_json or "{}",
                ),
            )
        rule = self.get_watch_rule(rule_id)
        assert rule is not None
        return rule

    def get_watch_rule(self, rule_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM watch_rules WHERE id = ?", (rule_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_watch_rules(self) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM watch_rules ORDER BY created_at DESC, id DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def list_due_watch_rules(self, now_iso_value: str) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM watch_rules WHERE enabled = 1 AND next_run_at <= ? "
                "ORDER BY next_run_at ASC, id ASC",
                (now_iso_value,),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_watch_rule(self, rule_id: str, **fields: Any) -> None:
        updates = {k: v for k, v in fields.items() if k in WATCH_RULE_UPDATABLE}
        if not updates:
            return
        if "enabled" in updates:
            updates["enabled"] = 1 if updates["enabled"] else 0
        if "updated_at" not in updates:
            updates["updated_at"] = now_iso()
        columns = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [rule_id]
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE watch_rules SET {columns} WHERE id = ?", values)

    def delete_watch_rule(self, rule_id: str) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM watch_rules WHERE id = ?", (rule_id,))
            return bool(cur.rowcount)

    def mark_watch_rule_run(
        self,
        rule_id: str,
        *,
        task_id: str,
        last_run_at: str,
        next_run_at: str,
    ) -> None:
        self.update_watch_rule(
            rule_id,
            last_run_at=last_run_at,
            last_task_id=task_id,
            next_run_at=next_run_at,
        )

    # ---------- reports / usage / storage ----------

    def list_report_tasks(
        self,
        *,
        keyword: str | None = None,
        exclude_task_id: str | None = None,
        before_created_at: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["1 = 1"]
        params: list[Any] = []
        if keyword:
            clauses.append("t.keyword = ?")
            params.append(keyword)
        if exclude_task_id:
            clauses.append("t.id != ?")
            params.append(exclude_task_id)
        if before_created_at:
            clauses.append("t.created_at < ?")
            params.append(before_created_at)
        params.append(limit)
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT r.id AS report_id, r.status AS report_status, "
                "r.created_at AS report_created_at, r.file_path_md, r.file_path_json, "
                "r.template_id AS report_template_id, r.template_version AS report_template_version, "
                "r.template_params_json AS report_template_params_json, "
                "r.prompt_version AS report_prompt_version, "
                "COALESCE(rt.name, '') AS report_template_name, t.* "
                "FROM reports r JOIN tasks t ON t.id = r.task_id "
                "LEFT JOIN report_templates rt ON rt.template_id = r.template_id "
                "AND rt.version = r.template_version "
                f"WHERE {' AND '.join(clauses)} ORDER BY t.created_at DESC, r.created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def usage_summary(self, days: int, now: datetime) -> dict[str, Any]:
        days = max(1, min(int(days), 90))
        start_date = (now - timedelta(days=days - 1)).date()
        start_key = start_date.isoformat()
        with self.db.connection() as conn:
            task_rows = conn.execute(
                "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS tasks, "
                "SUM(CASE WHEN status IN ('report_ready','partial_report') THEN 1 ELSE 0 END) AS reports, "
                "SUM(CASE WHEN cancelled = 1 THEN 1 ELSE 0 END) AS cancelled, "
                "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
                "COALESCE(SUM(completion_tokens), 0) AS completion_tokens "
                "FROM tasks WHERE substr(created_at, 1, 10) >= ? GROUP BY day",
                (start_key,),
            ).fetchall()
            llm_rows = conn.execute(
                "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS calls, "
                "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
                "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
                "COALESCE(SUM(cost_estimate), 0) AS cost_estimate, "
                "SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS failures "
                "FROM llm_calls WHERE substr(created_at, 1, 10) >= ? GROUP BY day",
                (start_key,),
            ).fetchall()
            model_rows = conn.execute(
                "SELECT model, stage, COUNT(*) AS calls, "
                "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
                "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
                "COALESCE(SUM(cost_estimate), 0) AS cost_estimate, "
                "SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS failures "
                "FROM llm_calls GROUP BY model, stage ORDER BY calls DESC"
            ).fetchall()
            totals = conn.execute(
                "SELECT COUNT(*) AS tasks, "
                "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
                "COALESCE(SUM(completion_tokens), 0) AS completion_tokens "
                "FROM tasks"
            ).fetchone()
            totals_llm = conn.execute(
                "SELECT COUNT(*) AS calls, "
                "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
                "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
                "COALESCE(SUM(cost_estimate), 0) AS cost_estimate, "
                "SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS failures FROM llm_calls"
            ).fetchone()
        task_map = {row["day"]: dict(row) for row in task_rows}
        llm_map = {row["day"]: dict(row) for row in llm_rows}
        day_list: list[dict[str, Any]] = []
        for offset in range(days - 1, -1, -1):
            key = (start_date + timedelta(days=offset)).isoformat()
            task_info = task_map.get(key, {})
            llm_info = llm_map.get(key, {})
            day_list.append(
                {
                    "day": key,
                    "tasks": int(task_info.get("tasks") or 0),
                    "reports": int(task_info.get("reports") or 0),
                    "cancelled": int(task_info.get("cancelled") or 0),
                    "calls": int(llm_info.get("calls") or 0),
                    "failures": int(llm_info.get("failures") or 0),
                    "prompt_tokens": int(llm_info.get("prompt_tokens") or task_info.get("prompt_tokens") or 0),
                    "completion_tokens": int(
                        llm_info.get("completion_tokens") or task_info.get("completion_tokens") or 0
                    ),
                    "cost_estimate": float(llm_info.get("cost_estimate") or 0),
                }
            )
        return {
            "days": day_list,
            "models": [dict(row) for row in model_rows],
            "totals": {
                "tasks": int(totals["tasks"] or 0),
                "prompt_tokens": int(totals_llm["prompt_tokens"] or totals["prompt_tokens"] or 0),
                "completion_tokens": int(
                    totals_llm["completion_tokens"] or totals["completion_tokens"] or 0
                ),
                "calls": int(totals_llm["calls"] or 0),
                "failures": int(totals_llm["failures"] or 0),
                "cost_estimate": float(totals_llm["cost_estimate"] or 0),
            },
        }

    def storage_stats(self) -> dict[str, Any]:
        tables = {
            "tasks": "tasks",
            "reports": "reports",
            "notes": "notes",
            "comments": "comments",
            "pain_points": "pain_points",
            "llm_calls": "llm_calls",
            "watch_rules": "watch_rules",
        }
        counts: dict[str, int] = {}
        with self.db.connection() as conn:
            for label, table in tables.items():
                counts[label] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        size_bytes = 0
        for suffix in ("", "-wal", "-shm"):
            candidate = self.db.path.parent / (self.db.path.name + suffix)
            if candidate.exists():
                size_bytes += candidate.stat().st_size
        return {"counts": counts, "db_path": str(self.db.path), "size_bytes": size_bytes}

    # ---------- cache ----------

    def get_cache(self, cache_key: str, now_iso_value: str | None = None) -> dict[str, Any] | None:
        now_iso_value = now_iso_value or now_iso()
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT c.*, t.status AS source_status FROM cache_entries c "
                "JOIN tasks t ON t.id = c.source_task_id "
                "WHERE c.cache_key = ? AND c.expires_at > ?",
                (cache_key, now_iso_value),
            ).fetchone()
        return dict(row) if row is not None else None

    def upsert_cache(
        self,
        *,
        cache_key: str,
        source_task_id: str,
        keyword: str,
        source_used: str,
        quality_score: float,
        created_at: str,
        expires_at: str,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO cache_entries (cache_key, source_task_id, keyword, source_used, "
                "quality_score, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET source_task_id = excluded.source_task_id, "
                "keyword = excluded.keyword, source_used = excluded.source_used, "
                "quality_score = excluded.quality_score, created_at = excluded.created_at, "
                "expires_at = excluded.expires_at",
                (cache_key, source_task_id, keyword, source_used, quality_score, created_at, expires_at),
            )

    def delete_cache(self, cache_key: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM cache_entries WHERE cache_key = ?", (cache_key,))

    # ---------- notes & comments ----------

    def save_notes_comments(
        self, task_id: str, notes: Sequence[Note], comments: Sequence[Comment]
    ) -> tuple[int, int]:
        inserted_notes = 0
        inserted_comments = 0
        with self.db.transaction() as conn:
            existing_notes = {
                (row["platform"], row["note_id"])
                for row in conn.execute(
                    "SELECT platform, note_id FROM notes WHERE task_id = ?", (task_id,)
                ).fetchall()
            }
            for note in notes:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO notes (task_id, platform, note_id, source, title, content, "
                    "content_truncated, content_type, transcript, url, author_hash, published_at, liked, "
                    "collected, commented, content_hash, collected_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        note.platform or "xiaohongshu",
                        note.note_id,
                        note.source,
                        note.title,
                        note.content,
                        note.content_truncated,
                        note.content_type or "note",
                        note.transcript,
                        note.url,
                        note.author_hash,
                        note.published_at,
                        note.liked,
                        note.collected,
                        note.commented,
                        note.content_hash,
                        note.collected_at,
                    ),
                )
                if cur.rowcount:
                    inserted_notes += 1
                existing_notes.add((note.platform or "xiaohongshu", note.note_id))
            for comment in comments:
                platform = comment.platform or "xiaohongshu"
                if (platform, comment.note_id) not in existing_notes:
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO comments (task_id, platform, comment_id, note_id, source, "
                    "content, like_count, created_at, content_hash, is_noise, collected_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        platform,
                        comment.comment_id,
                        comment.note_id,
                        comment.source,
                        comment.content,
                        comment.like_count,
                        comment.created_at,
                        comment.content_hash,
                        comment.is_noise,
                        comment.collected_at,
                    ),
                )
                if cur.rowcount:
                    inserted_comments += 1
        return inserted_notes, inserted_comments

    def load_notes(self, task_id: str) -> list[Note]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT platform, note_id, source, title, content, content_truncated, content_type, "
                "transcript, url, author_hash, published_at, liked, collected, commented, content_hash, "
                "collected_at FROM notes WHERE task_id = ? ORDER BY liked DESC, platform, note_id",
                (task_id,),
            ).fetchall()
        return [Note(**dict(row)) for row in rows]

    def load_comments(self, task_id: str) -> list[Comment]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT platform, comment_id, note_id, source, content, like_count, created_at, "
                "is_noise, content_hash, collected_at FROM comments WHERE task_id = ? "
                "ORDER BY like_count DESC, platform, comment_id",
                (task_id,),
            ).fetchall()
        return [Comment(**dict(row)) for row in rows]

    def count_task_data(self, task_id: str) -> tuple[int, int]:
        with self.db.connection() as conn:
            notes = conn.execute(
                "SELECT COUNT(*) AS c FROM notes WHERE task_id = ?", (task_id,)
            ).fetchone()["c"]
            comments = conn.execute(
                "SELECT COUNT(*) AS c FROM comments WHERE task_id = ?", (task_id,)
            ).fetchone()["c"]
        return int(notes), int(comments)

    @staticmethod
    def _copy_task_data_conn(
        conn: sqlite3.Connection, source_task_id: str, new_task_id: str
    ) -> tuple[int, int]:
        """在调用方事务内复制笔记与评论，保证与子任务创建同事务提交。"""
        cur_notes = conn.execute(
            "INSERT OR IGNORE INTO notes (task_id, platform, note_id, source, title, content, "
            "content_truncated, content_type, transcript, url, author_hash, published_at, liked, "
            "collected, commented, content_hash, collected_at) SELECT ?, platform, note_id, source, "
            "title, content, content_truncated, content_type, transcript, url, author_hash, "
            "published_at, liked, collected, commented, content_hash, collected_at "
            "FROM notes WHERE task_id = ?",
            (new_task_id, source_task_id),
        )
        cur_comments = conn.execute(
            "INSERT OR IGNORE INTO comments (task_id, platform, comment_id, note_id, source, content, "
            "like_count, created_at, content_hash, is_noise, collected_at) SELECT ?, platform, "
            "comment_id, note_id, source, content, like_count, created_at, content_hash, is_noise, "
            "collected_at FROM comments WHERE task_id = ?",
            (new_task_id, source_task_id),
        )
        return int(cur_notes.rowcount or 0), int(cur_comments.rowcount or 0)

    @staticmethod
    def _copy_task_attempts_conn(
        conn: sqlite3.Connection, source_task_id: str, new_task_id: str
    ) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(attempt_order), 0) AS m FROM source_attempts WHERE task_id = ?",
            (new_task_id,),
        ).fetchone()
        order = int(row["m"] or 0)
        rows = conn.execute(
            "SELECT * FROM source_attempts WHERE task_id = ? ORDER BY attempt_order, id",
            (source_task_id,),
        ).fetchall()
        copied = 0
        for item in rows:
            order += 1
            conn.execute(
                "INSERT INTO source_attempts (task_id, source_id, platform, attempt_order, started_at, "
                "finished_at, outcome, error_type, error_detail, notes_raw, comments_raw, notes_valid, "
                "comments_valid, quality_score, breaker_state_before, breaker_state_after, latency_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_task_id,
                    item["source_id"],
                    item["platform"],
                    order,
                    item["started_at"],
                    item["finished_at"],
                    item["outcome"],
                    item["error_type"],
                    item["error_detail"],
                    item["notes_raw"],
                    item["comments_raw"],
                    item["notes_valid"],
                    item["comments_valid"],
                    item["quality_score"],
                    item["breaker_state_before"],
                    item["breaker_state_after"],
                    item["latency_ms"],
                ),
            )
            copied += 1
        return copied

    def copy_task_data(self, source_task_id: str, new_task_id: str) -> tuple[int, int]:
        with self.db.transaction() as conn:
            return self._copy_task_data_conn(conn, source_task_id, new_task_id)

    def copy_task_attempts(self, source_task_id: str, new_task_id: str) -> int:
        """把来源任务的数据源尝试记录追加到目标任务，保持顺序。"""
        with self.db.transaction() as conn:
            return self._copy_task_attempts_conn(conn, source_task_id, new_task_id)

    def create_reuse_analysis_task(
        self,
        *,
        task_id: str,
        source_task_id: str,
        params_json: str,
        keyword: str | None = None,
        mode: str = "run",
        status: str = "pending",
        source_policy: str | None = None,
        template_id: str = "pain_point",
        template_version: str = "1.0",
        template_params_json: str = "{}",
    ) -> dict[str, Any]:
        """复用来源任务语料创建分析子任务：任务行、笔记、评论与来源尝试同一事务写入。

        子任务 cache_key 固定为空，不写缓存；来源任务不存在或没有笔记时回滚并抛出 ValueError。
        """
        timestamp = now_iso()
        with self.db.transaction() as conn:
            source = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (source_task_id,)
            ).fetchone()
            if source is None:
                raise ValueError("来源任务不存在")
            note_count = conn.execute(
                "SELECT COUNT(*) AS c FROM notes WHERE task_id = ?", (source_task_id,)
            ).fetchone()["c"]
            if not int(note_count or 0):
                raise ValueError("来源任务没有可复用的笔记")
            conn.execute(
                "INSERT INTO tasks (id, keyword, mode, status, params_json, cache_key, cache_hit, "
                "source_policy, degraded, sources_tried, source_used, fallback_reason, notes_count, "
                "comments_count, quality_score, quality_components_json, stale, truncated, template_id, "
                "template_version, template_params_json, corpus_task_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, NULL, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    keyword or source["keyword"],
                    mode,
                    status,
                    params_json,
                    source_policy or source["source_policy"] or "default",
                    int(source["degraded"] or 0),
                    source["sources_tried"] or "[]",
                    source["source_used"],
                    source["fallback_reason"] or "NONE",
                    int(source["notes_count"] or 0),
                    int(source["comments_count"] or 0),
                    source["quality_score"],
                    source["quality_components_json"],
                    int(source["stale"] or 0),
                    template_id or "pain_point",
                    template_version or "1.0",
                    template_params_json or "{}",
                    source_task_id,
                    timestamp,
                    timestamp,
                ),
            )
            notes_copied, comments_copied = self._copy_task_data_conn(
                conn, source_task_id, task_id
            )
            attempts_copied = self._copy_task_attempts_conn(conn, source_task_id, task_id)
        task = self.get_task(task_id)
        assert task is not None
        task["copied_notes"] = notes_copied
        task["copied_comments"] = comments_copied
        task["copied_attempts"] = attempts_copied
        return task

    def list_child_tasks(self, corpus_task_id: str) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE corpus_task_id = ? ORDER BY created_at ASC, id ASC",
                (corpus_task_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- attempts ----------

    def insert_attempt(
        self,
        *,
        task_id: str,
        source_id: str,
        attempt_order: int,
        started_at: str,
        finished_at: str | None,
        outcome: str,
        platform: str | None = None,
        error_type: str | None = None,
        error_detail: str | None = None,
        notes_raw: int = 0,
        comments_raw: int = 0,
        notes_valid: int = 0,
        comments_valid: int = 0,
        quality_score: float | None = None,
        breaker_state_before: str | None = None,
        breaker_state_after: str | None = None,
        latency_ms: int | None = None,
    ) -> int:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO source_attempts (task_id, source_id, platform, attempt_order, started_at, "
                "finished_at, outcome, error_type, error_detail, notes_raw, comments_raw, notes_valid, "
                "comments_valid, quality_score, breaker_state_before, breaker_state_after, latency_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    source_id,
                    platform or "",
                    attempt_order,
                    started_at,
                    finished_at,
                    outcome,
                    error_type,
                    error_detail,
                    notes_raw,
                    comments_raw,
                    notes_valid,
                    comments_valid,
                    quality_score,
                    breaker_state_before,
                    breaker_state_after,
                    latency_ms,
                ),
            )
            return int(cur.lastrowid or 0)

    def next_attempt_order(self, task_id: str) -> int:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt_order), 0) AS m FROM source_attempts WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return int(row["m"]) + 1

    def list_attempts(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM source_attempts WHERE task_id = ? ORDER BY attempt_order, id",
                (task_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_source_health(self) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT * FROM source_health ORDER BY source_id").fetchall()
        return [dict(row) for row in rows]

    # ---------- reports & pain points ----------

    @staticmethod
    def _upsert_report_conn(
        conn: sqlite3.Connection,
        *,
        report_id: str,
        task_id: str,
        status: str,
        markdown: str,
        json_text: str,
        file_path_md: str,
        file_path_json: str,
        created_at: str,
        template_id: str,
        template_version: str,
        template_params_json: str,
        prompt_version: str,
    ) -> None:
        conn.execute(
            "INSERT INTO reports (id, task_id, status, markdown, json, file_path_md, file_path_json, "
            "created_at, template_id, template_version, template_params_json, prompt_version) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET "
            "id = excluded.id, status = excluded.status, markdown = excluded.markdown, "
            "json = excluded.json, file_path_md = excluded.file_path_md, "
            "file_path_json = excluded.file_path_json, created_at = excluded.created_at, "
            "template_id = excluded.template_id, template_version = excluded.template_version, "
            "template_params_json = excluded.template_params_json, prompt_version = excluded.prompt_version",
            (
                report_id,
                task_id,
                status,
                markdown,
                json_text,
                file_path_md,
                file_path_json,
                created_at,
                template_id or "pain_point",
                template_version or "1.0",
                template_params_json or "{}",
                prompt_version or "",
            ),
        )
        # 同步写入历史版本表：同一任务多次生成报告时旧版本可追溯
        conn.execute(
            "INSERT OR REPLACE INTO report_history (report_id, task_id, status, markdown, json, "
            "file_path_md, file_path_json, created_at, template_id, template_version, "
            "template_params_json, prompt_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                report_id,
                task_id,
                status,
                markdown,
                json_text,
                file_path_md,
                file_path_json,
                created_at,
                template_id or "pain_point",
                template_version or "1.0",
                template_params_json or "{}",
                prompt_version or "",
            ),
        )

    def upsert_report(
        self,
        *,
        report_id: str,
        task_id: str,
        status: str,
        markdown: str,
        json_text: str,
        file_path_md: str,
        file_path_json: str,
        created_at: str,
        template_id: str = "pain_point",
        template_version: str = "1.0",
        template_params_json: str = "{}",
        prompt_version: str = "",
    ) -> None:
        with self.db.transaction() as conn:
            self._upsert_report_conn(
                conn,
                report_id=report_id,
                task_id=task_id,
                status=status,
                markdown=markdown,
                json_text=json_text,
                file_path_md=file_path_md,
                file_path_json=file_path_json,
                created_at=created_at,
                template_id=template_id,
                template_version=template_version,
                template_params_json=template_params_json,
                prompt_version=prompt_version,
            )

    def save_report_bundle(
        self,
        *,
        report_id: str,
        task_id: str,
        status: str,
        markdown: str,
        json_text: str,
        file_path_md: str,
        file_path_json: str,
        created_at: str,
        template_id: str = "pain_point",
        template_version: str = "1.0",
        template_params_json: str = "{}",
        prompt_version: str = "",
        findings: Sequence[Any] | None = None,
        tags: Sequence[Any] | None = None,
    ) -> None:
        """报告、findings 与 corpus_tags 同一事务保存；任一写入失败整体回滚。

        findings / tags 为 None 表示本次不修改对应数据；传入列表时先按 task_id + template_id
        删除旧数据再插入，避免重跑留下半份结果。
        """
        with self.db.transaction() as conn:
            self._upsert_report_conn(
                conn,
                report_id=report_id,
                task_id=task_id,
                status=status,
                markdown=markdown,
                json_text=json_text,
                file_path_md=file_path_md,
                file_path_json=file_path_json,
                created_at=created_at,
                template_id=template_id,
                template_version=template_version,
                template_params_json=template_params_json,
                prompt_version=prompt_version,
            )
            if findings is not None:
                self._replace_report_findings_conn(
                    conn,
                    task_id=task_id,
                    template_id=template_id,
                    template_version=template_version,
                    findings=findings,
                )
            if tags is not None:
                self._replace_corpus_tags_conn(
                    conn,
                    task_id=task_id,
                    template_id=template_id,
                    tags=tags,
                )

    def get_report(self, task_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM reports WHERE task_id = ?", (task_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_report_history(self, task_id: str) -> list[dict[str, Any]]:
        """列出任务的全部报告版本（含当前版本），按生成时间倒序。"""
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT report_id, task_id, status, created_at, template_id, template_version, "
                "prompt_version, LENGTH(json) AS size FROM report_history "
                "WHERE task_id = ? ORDER BY created_at DESC, rowid DESC",
                (task_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_report_version(self, task_id: str, report_id: str) -> dict[str, Any] | None:
        """按报告 ID 读取指定历史版本；找不到时返回 None。"""
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM report_history WHERE task_id = ? AND report_id = ?",
                (task_id, report_id),
            ).fetchone()
        return dict(row) if row is not None else None

    # ---------- company reputation facts ----------

    def get_company_facts(self, task_id: str) -> dict[str, Any] | None:
        """读取任务级公司工商事实与来源；未创建时返回 None。"""
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM task_company_facts WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                return None
            sources = conn.execute(
                "SELECT field_name, url, title, publisher, published_at, accessed_at, "
                "verification_status, note, created_at FROM task_company_fact_sources "
                "WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
        result = dict(row)
        result["shareholders"] = loads_json(result.pop("shareholders_json", "[]"), []) or []
        result["key_personnel"] = loads_json(result.pop("key_personnel_json", "[]"), []) or []
        result["risk_items"] = loads_json(result.pop("risk_items_json", "[]"), []) or []
        result["sources"] = [dict(item) for item in sources]
        return result

    def upsert_company_facts(
        self,
        task_id: str,
        payload: dict[str, Any],
        *,
        sources: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """保存/更新工商事实与来源；sources 为 None 时保留原有来源。"""
        from ..pipeline.company_facts import (
            COMPANY_FACT_FIELDS,
            normalize_fact_status,
            normalize_key_personnel,
            normalize_risk_items,
            normalize_shareholders,
            normalize_sources,
        )

        existing = self.get_company_facts(task_id) or {}
        timestamp = now_iso()
        facts: dict[str, str] = {}
        for key, _label in COMPANY_FACT_FIELDS:
            raw = payload.get(key, existing.get(key, ""))
            facts[key] = " ".join(str(raw or "").strip().split())[:300]
        company_name = " ".join(
            str(payload.get("company_name") or existing.get("company_name") or "").strip().split()
        )[:120]
        status = normalize_fact_status(
            payload.get("verification_status") or existing.get("verification_status"),
            "unverified",
        )
        query_mode = str(
            payload.get("query_mode") or existing.get("query_mode") or "off"
        ).strip()[:20] or "off"
        verified_at = payload.get("verified_at", existing.get("verified_at"))
        if status in ("user_verified", "official_verified") and not verified_at:
            verified_at = timestamp
        shareholders = normalize_shareholders(
            payload.get("shareholders", existing.get("shareholders", []))
        )
        key_personnel = normalize_key_personnel(
            payload.get("key_personnel", existing.get("key_personnel", []))
        )
        risk_items = normalize_risk_items(payload.get("risk_items", existing.get("risk_items", [])))
        source_rows = (
            normalize_sources(list(sources), accessed_at=timestamp)
            if sources is not None
            else None
        )
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO task_company_facts (task_id, company_name, unified_social_credit_code, "
                "company_type, legal_representative, registered_capital, paid_in_capital, "
                "establishment_date, business_status, registration_authority, registered_address, "
                "business_scope, shareholders_json, key_personnel_json, risk_items_json, "
                "social_insurance_count, verification_status, query_mode, verified_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET company_name = excluded.company_name, "
                "unified_social_credit_code = excluded.unified_social_credit_code, "
                "company_type = excluded.company_type, legal_representative = excluded.legal_representative, "
                "registered_capital = excluded.registered_capital, paid_in_capital = excluded.paid_in_capital, "
                "establishment_date = excluded.establishment_date, business_status = excluded.business_status, "
                "registration_authority = excluded.registration_authority, "
                "registered_address = excluded.registered_address, business_scope = excluded.business_scope, "
                "shareholders_json = excluded.shareholders_json, key_personnel_json = excluded.key_personnel_json, "
                "risk_items_json = excluded.risk_items_json, "
                "social_insurance_count = excluded.social_insurance_count, "
                "verification_status = excluded.verification_status, query_mode = excluded.query_mode, "
                "verified_at = excluded.verified_at, updated_at = excluded.updated_at",
                (
                    task_id,
                    company_name,
                    facts.get("unified_social_credit_code", ""),
                    facts.get("company_type", ""),
                    facts.get("legal_representative", ""),
                    facts.get("registered_capital", ""),
                    facts.get("paid_in_capital", ""),
                    facts.get("establishment_date", ""),
                    facts.get("business_status", ""),
                    facts.get("registration_authority", ""),
                    facts.get("registered_address", ""),
                    facts.get("business_scope", ""),
                    dumps_json(shareholders),
                    dumps_json(key_personnel),
                    dumps_json(risk_items),
                    facts.get("social_insurance_count", ""),
                    status,
                    query_mode,
                    verified_at,
                    existing.get("created_at") or timestamp,
                    timestamp,
                ),
            )
            if source_rows is not None:
                conn.execute(
                    "DELETE FROM task_company_fact_sources WHERE task_id = ?", (task_id,)
                )
                for source in source_rows:
                    conn.execute(
                        "INSERT INTO task_company_fact_sources (task_id, field_name, url, title, "
                        "publisher, published_at, accessed_at, verification_status, note, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            task_id,
                            source["field_name"],
                            source["url"],
                            source["title"],
                            source["publisher"],
                            source["published_at"],
                            source["accessed_at"] or timestamp,
                            source["verification_status"],
                            source["note"],
                            timestamp,
                        ),
                    )
        return self.get_company_facts(task_id) or {}

    def replace_pain_points(self, task_id: str, pain_points: Sequence[PainPoint]) -> None:
        timestamp = now_iso()
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM pain_points WHERE task_id = ?", (task_id,))
            for point in pain_points:
                conn.execute(
                    "INSERT INTO pain_points (task_id, rank, title, description, persona, scenario, "
                    "complaint, current_alternative, willingness_signal, frequency, intensity, "
                    "solution_gap, opportunity_score, evidence_json, platform_distribution_json, "
                    "platform_scope, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        point.rank,
                        point.title,
                        point.description,
                        point.persona,
                        point.scenario,
                        point.complaint,
                        point.current_alternative,
                        point.willingness_signal.value,
                        point.frequency,
                        point.intensity,
                        point.solution_gap,
                        point.opportunity_score,
                        dumps_json([item.model_dump(mode="json") for item in point.evidence]),
                        dumps_json(point.platform_distribution or {}),
                        point.platform_scope or "",
                        timestamp,
                    ),
                )

    def list_pain_points(self, task_id: str) -> list[PainPoint]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM pain_points WHERE task_id = ? ORDER BY rank", (task_id,)
            ).fetchall()
        points: list[PainPoint] = []
        for row in rows:
            data = dict(row)
            evidence = loads_json(data.pop("evidence_json"), []) or []
            distribution = loads_json(data.pop("platform_distribution_json", "{}"), {}) or {}
            points.append(
                PainPoint(
                    rank=int(data["rank"]),
                    title=data["title"],
                    description=data["description"] or "",
                    persona=data["persona"] or "",
                    scenario=data["scenario"] or "",
                    complaint=data["complaint"] or "",
                    current_alternative=data["current_alternative"] or "",
                    willingness_signal=data["willingness_signal"] or "none",
                    frequency=int(data["frequency"] or 0),
                    intensity=int(data["intensity"] or 1),
                    solution_gap=int(data["solution_gap"] or 1),
                    opportunity_score=float(data["opportunity_score"] or 0.0),
                    evidence=evidence,
                    platform_distribution={str(k): int(v) for k, v in distribution.items()},
                    platform_scope=str(data.get("platform_scope") or "unknown"),
                )
            )
        return points

    def delete_pain_points(self, task_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM pain_points WHERE task_id = ?", (task_id,))

    # ---------- report templates ----------

    WATCH_RULE_RUN_STATUSES = ("created", "running", "succeeded", "failed", "degraded")

    def upsert_report_template(
        self,
        *,
        template_id: str,
        version: str,
        name: str,
        description: str = "",
        priority: str = "P1",
        supports_demo: bool = False,
        result_label: str = "核心发现",
        input_schema_json: str,
        thresholds_json: str = "{}",
        prompt_version: str,
        output_schema_version: str,
        is_current: bool = True,
        enabled: bool = True,
        created_at: str | None = None,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        """写入模板版本快照；同版本重复同步时保留已有 enabled 状态。"""
        timestamp = now_iso()
        created = created_at or timestamp
        updated = updated_at or timestamp
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO report_templates (template_id, version, name, description, priority, "
                "is_current, enabled, supports_demo, result_label, input_schema_json, thresholds_json, "
                "prompt_version, output_schema_version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(template_id, version) DO UPDATE SET "
                "name = excluded.name, description = excluded.description, "
                "priority = excluded.priority, supports_demo = excluded.supports_demo, "
                "result_label = excluded.result_label, input_schema_json = excluded.input_schema_json, "
                "thresholds_json = excluded.thresholds_json, prompt_version = excluded.prompt_version, "
                "output_schema_version = excluded.output_schema_version, updated_at = excluded.updated_at",
                (
                    template_id,
                    version,
                    name,
                    description or "",
                    priority or "P1",
                    1 if is_current else 0,
                    1 if enabled else 0,
                    1 if supports_demo else 0,
                    result_label or "核心发现",
                    input_schema_json,
                    thresholds_json or "{}",
                    prompt_version,
                    output_schema_version,
                    created,
                    updated,
                ),
            )
            if is_current:
                conn.execute(
                    "UPDATE report_templates SET is_current = CASE WHEN version = ? THEN 1 ELSE 0 END, "
                    "updated_at = ? WHERE template_id = ?",
                    (version, updated, template_id),
                )
        row = self.get_report_template(template_id, version)
        assert row is not None
        return row

    def get_report_template(self, template_id: str, version: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM report_templates WHERE template_id = ? AND version = ?",
                (template_id, version),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_current_report_template(self, template_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM report_templates WHERE template_id = ? "
                "ORDER BY is_current DESC, updated_at DESC, version DESC LIMIT 1",
                (template_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_report_templates(
        self, *, include_disabled: bool = False, current_only: bool = True
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if current_only:
            clauses.append("is_current = 1")
        if not include_disabled:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM report_templates {where} ORDER BY priority, template_id, version",
            ).fetchall()
        return [dict(row) for row in rows]

    def set_report_template_enabled(
        self, template_id: str, enabled: bool, version: str | None = None
    ) -> bool:
        timestamp = now_iso()
        with self.db.transaction() as conn:
            if version:
                cur = conn.execute(
                    "UPDATE report_templates SET enabled = ?, updated_at = ? "
                    "WHERE template_id = ? AND version = ?",
                    (1 if enabled else 0, timestamp, template_id, version),
                )
            else:
                cur = conn.execute(
                    "UPDATE report_templates SET enabled = ?, updated_at = ? "
                    "WHERE template_id = ? AND is_current = 1",
                    (1 if enabled else 0, timestamp, template_id),
                )
            return bool(cur.rowcount)

    # ---------- report findings & corpus tags ----------

    @staticmethod
    def _replace_report_findings_conn(
        conn: sqlite3.Connection,
        *,
        task_id: str,
        template_id: str,
        template_version: str,
        findings: Sequence[Any],
    ) -> int:
        timestamp = now_iso()
        conn.execute(
            "DELETE FROM report_findings WHERE task_id = ? AND template_id = ?",
            (task_id, template_id),
        )
        deduped: dict[tuple[str, str], dict[str, Any]] = {}
        section_rank: dict[str, int] = {}
        for raw in findings:
            data = _as_mapping(raw)
            section_key = str(data.get("section_key") or "main")
            item_type = str(data.get("item_type") or "finding")
            item_key = str(data.get("item_key") or data.get("dedupe_key") or "").strip()
            title = str(data.get("title") or "").strip() or item_key or item_type
            dedupe_key = item_key or _finding_dedupe_key(item_type, title)
            next_rank = section_rank.get(section_key, 0) + 1
            rank = int(data.get("rank") or next_rank)
            section_rank[section_key] = max(section_rank.get(section_key, 0), rank)
            payload = data.get("payload")
            if not isinstance(payload, dict):
                payload = {} if payload is None else {"value": _to_jsonable(payload)}
            evidence = data.get("evidence") or []
            if not isinstance(evidence, list):
                evidence = [evidence]
            score = data.get("score")
            normalized = {
                "section_key": section_key,
                "item_type": item_type,
                "dedupe_key": dedupe_key,
                "rank": rank,
                "title": title[:300],
                "summary": str(data.get("summary") or ""),
                "entity": str(data.get("entity") or "") or None,
                "category": str(data.get("category") or "") or None,
                "severity": str(data.get("severity") or "") or None,
                "frequency": int(data.get("frequency") or 0),
                "score": float(score) if score is not None else None,
                "payload_json": dumps_json(_to_jsonable(payload)),
                "evidence_json": dumps_json(_to_jsonable(evidence)),
            }
            deduped[(section_key, dedupe_key)] = normalized
        for item in deduped.values():
            conn.execute(
                "INSERT INTO report_findings (task_id, template_id, template_version, section_key, "
                "item_type, dedupe_key, rank, title, summary, entity, category, severity, frequency, "
                "score, payload_json, evidence_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    template_id,
                    template_version or "1.0",
                    item["section_key"],
                    item["item_type"],
                    item["dedupe_key"],
                    item["rank"],
                    item["title"],
                    item["summary"],
                    item["entity"],
                    item["category"],
                    item["severity"],
                    item["frequency"],
                    item["score"],
                    item["payload_json"],
                    item["evidence_json"],
                    timestamp,
                ),
            )
        return len(deduped)

    def replace_report_findings(
        self,
        task_id: str,
        template_id: str,
        findings: Sequence[Any],
        *,
        template_version: str = "1.0",
    ) -> int:
        with self.db.transaction() as conn:
            return self._replace_report_findings_conn(
                conn,
                task_id=task_id,
                template_id=template_id,
                template_version=template_version,
                findings=findings,
            )

    def list_report_findings(
        self,
        task_id: str,
        *,
        template_id: str | None = None,
        section_key: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["task_id = ?"]
        params: list[Any] = [task_id]
        if template_id:
            clauses.append("template_id = ?")
            params.append(template_id)
        if section_key:
            clauses.append("section_key = ?")
            params.append(section_key)
        with self.db.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM report_findings WHERE {' AND '.join(clauses)} "
                "ORDER BY template_id, section_key, rank, id",
                params,
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["payload"] = loads_json(item.pop("payload_json", "{}"), {}) or {}
            evidence = loads_json(item.pop("evidence_json", "[]"), []) or []
            item["evidence"] = evidence if isinstance(evidence, list) else []
            item["item_key"] = item["dedupe_key"]
            results.append(item)
        return results

    @staticmethod
    def _replace_corpus_tags_conn(
        conn: sqlite3.Connection,
        *,
        task_id: str,
        template_id: str,
        tags: Sequence[Any],
    ) -> int:
        timestamp = now_iso()
        conn.execute(
            "DELETE FROM corpus_tags WHERE task_id = ? AND template_id = ?",
            (task_id, template_id),
        )
        rows: dict[tuple[str, str, str, str, str, str], tuple[Any, ...]] = {}
        for raw in tags:
            data = _as_mapping(raw)
            platform = str(data.get("platform") or "xiaohongshu").strip().lower() or "xiaohongshu"
            content_type = str(data.get("content_type") or "note")
            content_id = str(data.get("content_id") or "")
            tag_template = str(data.get("template_id") or template_id or "pain_point")
            tag_type = str(data.get("tag_type") or "")
            tag_value = str(data.get("tag_value") or "")
            key = (platform, content_type, content_id, tag_template, tag_type, tag_value)
            rows[key] = (
                task_id,
                *key,
                timestamp,
            )
        for values in rows.values():
            conn.execute(
                "INSERT INTO corpus_tags (task_id, platform, content_type, content_id, template_id, "
                "tag_type, tag_value, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )
        return len(rows)

    def replace_corpus_tags(
        self, task_id: str, template_id: str, tags: Sequence[Any]
    ) -> int:
        with self.db.transaction() as conn:
            return self._replace_corpus_tags_conn(
                conn, task_id=task_id, template_id=template_id, tags=tags
            )

    def list_corpus_tags(
        self,
        task_id: str,
        *,
        template_id: str | None = None,
        tag_type: str | None = None,
        tag_value: str | None = None,
    ) -> list[dict[str, Any]]:
        """按模板 / 标签类型聚合标签计数，供报告页与采集原文页筛选。"""
        clauses = ["task_id = ?"]
        params: list[Any] = [task_id]
        if template_id:
            clauses.append("template_id = ?")
            params.append(template_id)
        if tag_type:
            clauses.append("tag_type = ?")
            params.append(tag_type)
        if tag_value:
            clauses.append("tag_value = ?")
            params.append(tag_value)
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT template_id, tag_type, tag_value, COUNT(*) AS count FROM corpus_tags "
                f"WHERE {' AND '.join(clauses)} GROUP BY template_id, tag_type, tag_value "
                "ORDER BY template_id, tag_type, count DESC, tag_value",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def list_content_tags(
        self,
        task_id: str,
        *,
        template_id: str | None = None,
        tag_type: str | None = None,
        tag_value: str | None = None,
        platform: str | None = None,
        content_type: str | None = None,
        content_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["task_id = ?"]
        params: list[Any] = [task_id]
        for column, value in (
            ("template_id", template_id),
            ("tag_type", tag_type),
            ("tag_value", tag_value),
            ("platform", platform),
            ("content_type", content_type),
            ("content_id", content_id),
        ):
            if value:
                clauses.append(f"{column} = ?")
                params.append(value)
        with self.db.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM corpus_tags WHERE {' AND '.join(clauses)} "
                "ORDER BY platform, content_type, content_id, template_id, tag_type, tag_value",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- finding feedback ----------

    def upsert_finding_feedback(
        self,
        *,
        task_id: str,
        item_key: str,
        verdict: str,
        template_id: str = "pain_point",
        finding_id: int | None = None,
        prompt_version: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        timestamp = created_at or now_iso()
        with self.db.transaction() as conn:
            if finding_id is None:
                row = conn.execute(
                    "SELECT id FROM report_findings WHERE task_id = ? AND template_id = ? "
                    "AND dedupe_key = ? ORDER BY rank, id LIMIT 1",
                    (task_id, template_id, item_key),
                ).fetchone()
                if row is not None:
                    finding_id = int(row["id"])
            conn.execute(
                "INSERT INTO report_finding_feedback (task_id, finding_id, template_id, item_key, "
                "verdict, prompt_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(task_id, template_id, item_key) DO UPDATE SET "
                "finding_id = COALESCE(excluded.finding_id, report_finding_feedback.finding_id), "
                "verdict = excluded.verdict, prompt_version = excluded.prompt_version, "
                "updated_at = excluded.updated_at",
                (
                    task_id,
                    finding_id,
                    template_id or "pain_point",
                    item_key,
                    verdict,
                    prompt_version,
                    timestamp,
                    timestamp,
                ),
            )
            row = conn.execute(
                "SELECT * FROM report_finding_feedback WHERE task_id = ? AND template_id = ? "
                "AND item_key = ?",
                (task_id, template_id or "pain_point", item_key),
            ).fetchone()
        return dict(row)

    def delete_finding_feedback(
        self, task_id: str, item_key: str, template_id: str | None = None
    ) -> bool:
        with self.db.transaction() as conn:
            if template_id:
                cur = conn.execute(
                    "DELETE FROM report_finding_feedback WHERE task_id = ? AND template_id = ? "
                    "AND item_key = ?",
                    (task_id, template_id, item_key),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM report_finding_feedback WHERE task_id = ? AND item_key = ?",
                    (task_id, item_key),
                )
            return bool(cur.rowcount)

    def list_finding_feedback(
        self, task_id: str, *, template_id: str | None = None
    ) -> list[dict[str, Any]]:
        clauses = ["task_id = ?"]
        params: list[Any] = [task_id]
        if template_id:
            clauses.append("template_id = ?")
            params.append(template_id)
        with self.db.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM report_finding_feedback WHERE {' AND '.join(clauses)} "
                "ORDER BY id",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- watch rule runs ----------

    def insert_watch_rule_run(
        self,
        *,
        rule_id: str,
        task_id: str,
        run_at: str | None = None,
        status: str = "created",
    ) -> int:
        timestamp = run_at or now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO watch_rule_runs (rule_id, task_id, run_at, status) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(rule_id, task_id) DO UPDATE SET "
                "run_at = excluded.run_at, status = excluded.status",
                (rule_id, task_id, timestamp, status),
            )
            row = conn.execute(
                "SELECT id FROM watch_rule_runs WHERE rule_id = ? AND task_id = ?",
                (rule_id, task_id),
            ).fetchone()
            return int(row["id"])

    def update_watch_rule_run_status(
        self,
        *,
        task_id: str,
        status: str,
        rule_id: str | None = None,
    ) -> bool:
        with self.db.transaction() as conn:
            if rule_id:
                cur = conn.execute(
                    "UPDATE watch_rule_runs SET status = ? WHERE rule_id = ? AND task_id = ?",
                    (status, rule_id, task_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE watch_rule_runs SET status = ? WHERE task_id = ?",
                    (status, task_id),
                )
            return bool(cur.rowcount)

    def list_watch_rule_runs(self, rule_id: str, limit: int = 5) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM watch_rule_runs WHERE rule_id = ? ORDER BY run_at DESC, id DESC LIMIT ?",
                (rule_id, max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_latest_successful_watch_run(
        self, rule_id: str, *, exclude_task_id: str | None = None
    ) -> dict[str, Any] | None:
        clauses = ["rule_id = ?", "status IN ('succeeded','degraded')"]
        params: list[Any] = [rule_id]
        if exclude_task_id:
            clauses.append("task_id != ?")
            params.append(exclude_task_id)
        with self.db.connection() as conn:
            row = conn.execute(
                f"SELECT * FROM watch_rule_runs WHERE {' AND '.join(clauses)} "
                "ORDER BY run_at DESC, id DESC LIMIT 1",
                params,
            ).fetchone()
        return dict(row) if row is not None else None

    def get_watch_rule_run_by_task(self, task_id: str) -> dict[str, Any] | None:
        """按任务查询 watch_rule_runs 记录（监控模板定位所属规则）。"""
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM watch_rule_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_watch_rule_for_task(self, task_id: str) -> dict[str, Any] | None:
        """按任务联表查询所属订阅规则与运行记录（缺省返回 None）。"""
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT wr.id AS run_id, wr.rule_id AS rule_id, wr.task_id AS task_id, "
                "wr.run_at AS run_at, wr.status AS run_status, "
                "r.name AS rule_name, r.keyword AS keyword, r.template_id AS template_id, "
                "r.template_params_json AS template_params_json "
                "FROM watch_rule_runs wr JOIN watch_rules r ON r.id = wr.rule_id "
                "WHERE wr.task_id = ? ORDER BY wr.id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    # ---------- llm calls ----------

    def insert_llm_call(
        self,
        *,
        task_id: str,
        stage: str,
        chunk_index: int | None,
        model: str,
        is_fallback: int,
        attempt: int,
        prompt_tokens: int,
        completion_tokens: int,
        latency_ms: int | None,
        status: str,
        error_detail: str | None = None,
        cost_estimate: float | None = None,
        created_at: str | None = None,
        template_id: str = "pain_point",
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int | None = None,
        pricing_period: str | None = None,
        pricing_snapshot_json: str | None = None,
    ) -> int:
        hit_tokens = max(0, int(cache_hit_tokens or 0))
        if cache_miss_tokens is None:
            miss_tokens = max(0, int(prompt_tokens or 0) - hit_tokens)
        else:
            miss_tokens = max(0, int(cache_miss_tokens or 0))
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO llm_calls (task_id, stage, chunk_index, model, is_fallback, attempt, "
                "prompt_tokens, completion_tokens, latency_ms, status, error_detail, cost_estimate, "
                "created_at, template_id, cache_hit_tokens, cache_miss_tokens, pricing_period, "
                "pricing_snapshot_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    stage,
                    chunk_index,
                    model,
                    is_fallback,
                    attempt,
                    prompt_tokens,
                    completion_tokens,
                    latency_ms,
                    status,
                    error_detail,
                    cost_estimate,
                    created_at or now_iso(),
                    template_id or "pain_point",
                    hit_tokens,
                    miss_tokens,
                    pricing_period,
                    pricing_snapshot_json,
                ),
            )
            return int(cur.lastrowid or 0)

    def delete_llm_calls(self, task_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM llm_calls WHERE task_id = ?", (task_id,))

    def list_llm_calls(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM llm_calls WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def llm_usage(self, task_id: str) -> dict[str, Any]:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
                "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
                "COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens, "
                "COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens, "
                "COALESCE(SUM(CASE WHEN is_fallback = 1 THEN 1 ELSE 0 END), 0) AS fallback_calls, "
                "COALESCE(SUM(cost_estimate), 0) AS cost_estimate, "
                "GROUP_CONCAT(DISTINCT model) AS models FROM llm_calls WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        data = dict(row)
        data["models"] = [m for m in (data.get("models") or "").split(",") if m]
        return data

    # ---------- pain feedback ----------

    def upsert_pain_feedback(
        self,
        *,
        task_id: str,
        pain_rank: int,
        pain_title: str,
        verdict: str,
        prompt_version: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        timestamp = created_at or now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO pain_feedback "
                "(task_id, pain_rank, pain_title, verdict, prompt_version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(task_id, pain_rank) DO UPDATE SET "
                "pain_title = excluded.pain_title, verdict = excluded.verdict, "
                "prompt_version = excluded.prompt_version, updated_at = excluded.updated_at",
                (
                    task_id,
                    int(pain_rank),
                    (pain_title or "")[:200],
                    verdict,
                    prompt_version,
                    timestamp,
                    timestamp,
                ),
            )
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM pain_feedback WHERE task_id = ? AND pain_rank = ?",
                (task_id, int(pain_rank)),
            ).fetchone()
        return dict(row)

    def delete_pain_feedback(self, task_id: str, pain_rank: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM pain_feedback WHERE task_id = ? AND pain_rank = ?",
                (task_id, int(pain_rank)),
            )
        return bool(cur.rowcount)

    def list_pain_feedback(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM pain_feedback WHERE task_id = ? ORDER BY pain_rank",
                (task_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- source overrides ----------

    def list_source_overrides(self) -> dict[str, dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT * FROM source_overrides").fetchall()
        return {str(row["source_id"]): dict(row) for row in rows}

    def upsert_source_override(
        self,
        *,
        source_id: str,
        enabled: bool,
        priority: int,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        timestamp = updated_at or now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO source_overrides (source_id, enabled, priority, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(source_id) DO UPDATE SET "
                "enabled = excluded.enabled, priority = excluded.priority, updated_at = excluded.updated_at",
                (source_id, 1 if enabled else 0, int(priority), timestamp),
            )
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM source_overrides WHERE source_id = ?", (source_id,)
            ).fetchone()
        return dict(row)

    def get_resilience_override(self) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT payload_json FROM resilience_overrides WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        data = loads_json(row["payload_json"], {})
        return data if isinstance(data, dict) else None

    def save_resilience_override(
        self, payload: dict[str, Any], updated_at: str | None = None
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO resilience_overrides (id, payload_json, updated_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "payload_json = excluded.payload_json, updated_at = excluded.updated_at",
                (dumps_json(payload), updated_at or now_iso()),
            )

    def get_llm_override(self) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT payload_json FROM llm_overrides WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        data = loads_json(row["payload_json"], {})
        return data if isinstance(data, dict) else None

    def save_llm_override(
        self, payload: dict[str, Any], updated_at: str | None = None
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO llm_overrides (id, payload_json, updated_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "payload_json = excluded.payload_json, updated_at = excluded.updated_at",
                (dumps_json(payload), updated_at or now_iso()),
            )

    def get_web_supplement_override(self) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT payload_json FROM web_supplement_overrides WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        data = loads_json(row["payload_json"], {})
        return data if isinstance(data, dict) else None

    def save_web_supplement_override(
        self, payload: dict[str, Any], updated_at: str | None = None
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO web_supplement_overrides (id, payload_json, updated_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "payload_json = excluded.payload_json, updated_at = excluded.updated_at",
                (dumps_json(payload), updated_at or now_iso()),
            )

    def pain_feedback_summary(self) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT COALESCE(prompt_version, '') AS prompt_version, verdict, COUNT(*) AS count "
                "FROM pain_feedback GROUP BY COALESCE(prompt_version, ''), verdict "
                "ORDER BY prompt_version DESC, verdict"
            ).fetchall()
        return [dict(row) for row in rows]

    def list_pain_feedback_all(self) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT f.*, t.keyword AS keyword FROM pain_feedback f "
                "LEFT JOIN tasks t ON t.id = f.task_id "
                "ORDER BY f.updated_at DESC, f.id DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- golden set ----------

    @staticmethod
    def _golden_item(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        raw_aliases = item.pop("aliases_json", "[]")
        aliases = loads_json(raw_aliases, [])
        if not isinstance(aliases, list):
            aliases = []
        item["aliases"] = [str(alias) for alias in aliases if str(alias).strip()]
        return item

    def list_golden_items(self, keyword: str | None = None) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            if keyword:
                rows = conn.execute(
                    "SELECT * FROM golden_pain_points WHERE keyword = ? ORDER BY id",
                    (keyword,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM golden_pain_points ORDER BY keyword, id"
                ).fetchall()
        return [self._golden_item(row) for row in rows]

    def upsert_golden_item(
        self,
        *,
        keyword: str,
        title: str,
        aliases: list[str] | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        alias_list = [str(alias).strip() for alias in (aliases or []) if str(alias).strip()]
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM golden_pain_points WHERE keyword = ? AND title = ?",
                (keyword, title),
            ).fetchone()
            if existing is not None:
                item_id = int(existing["id"])
                conn.execute(
                    "UPDATE golden_pain_points SET aliases_json = ? WHERE id = ?",
                    (dumps_json(alias_list), item_id),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO golden_pain_points (keyword, title, aliases_json, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (keyword, title, dumps_json(alias_list), created_at or now_iso()),
                )
                item_id = int(cur.lastrowid or 0)
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM golden_pain_points WHERE id = ?", (item_id,)
            ).fetchone()
        return self._golden_item(row)

    def delete_golden_item(self, item_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM golden_pain_points WHERE id = ?", (int(item_id),))
        return bool(cur.rowcount)

    # ---------- manual imports ----------

    def insert_manual_import(
        self,
        *,
        task_id: str,
        file_name: str | None,
        file_hash: str | None,
        file_format: str,
        rows_total: int,
        notes_imported: int,
        comments_imported: int,
        rows_duplicate: int,
        rows_rejected: int,
        error_summary: str | None,
    ) -> int:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO manual_imports (task_id, file_name, file_hash, format, rows_total, "
                "notes_imported, comments_imported, rows_duplicate, rows_rejected, error_summary, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    file_name,
                    file_hash,
                    file_format,
                    rows_total,
                    notes_imported,
                    comments_imported,
                    rows_duplicate,
                    rows_rejected,
                    error_summary,
                    now_iso(),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_manual_imports(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM manual_imports WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- purge ----------

    def purge_older_than(self, days: int, now: datetime) -> dict[str, Any]:
        cutoff = to_iso(now - timedelta(days=max(0, days)))
        now_s = to_iso(now)
        placeholders = ",".join("?" for _ in TERMINAL_STATUSES)
        report_files: list[str] = []
        with self.db.transaction() as conn:
            rows = conn.execute(
                f"SELECT id FROM tasks WHERE status IN ({placeholders}) AND updated_at < ?",
                (*TERMINAL_STATUSES, cutoff),
            ).fetchall()
            task_ids = [row["id"] for row in rows]
            for task_id in task_ids:
                report = conn.execute(
                    "SELECT file_path_md, file_path_json FROM reports WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if report:
                    report_files.extend(
                        [p for p in (report["file_path_md"], report["file_path_json"]) if p]
                    )
            conn.execute("DELETE FROM cache_entries WHERE expires_at < ?", (now_s,))
            for task_id in task_ids:
                conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            rate_cutoff = to_iso(now - timedelta(hours=48))
            conn.execute("DELETE FROM rate_limit_counters WHERE window_start < ?", (rate_cutoff,))
            breaker_cutoff = to_iso(now - timedelta(days=30))
            conn.execute("DELETE FROM breaker_events WHERE created_at < ?", (breaker_cutoff,))
        return {"tasks_deleted": len(task_ids), "report_files": report_files}


def row_to_task(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    task = dict(row)
    task["sources_tried_list"] = loads_json(task.get("sources_tried"), []) or []
    task["quality_components"] = loads_json(task.get("quality_components_json"), {}) or {}
    task["params"] = loads_json(task.get("params_json"), {}) or {}
    task["template_params"] = loads_json(task.get("template_params_json"), {}) or {}
    return task


def pretty_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)
