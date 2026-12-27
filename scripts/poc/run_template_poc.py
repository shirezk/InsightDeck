# -*- coding: utf-8 -*-
r"""模板化分析真实 POC 验证脚本（阶段 0–1：pitfall / buying_compare / 复用分析）。

前提：本机 Web 服务已启动（默认 http://127.0.0.1:8000），对应平台已完成本地登录。
脚本流程：
1. 检查服务健康与数据源登录状态；
2. 新建 pitfall 真实采集分析任务并等待终态；
3. 从真实采集语料中挑选出现频次最高的 2 个品牌作为 buying_compare 的 targets；
4. 通过 POST /api/tasks/{id}/analyses 复用已有语料创建 buying_compare 子任务（不重新采集）；
5. 通过 POST /api/tasks（携带 reuse_task_id）复用同一语料创建不同参数的 pitfall 子任务；
6. 校验每个任务的报告页、MD/HTML/JSON/CSV/ZIP 导出、证据原文 ID 与引文匹配、
   主结论证据覆盖率、跨平台互动口径、标签筛选与 finding-feedback；
7. 将脱敏后的复核记录写入 data/poc_records/。

用法示例：
    .\.venv\Scripts\python.exe scripts\poc\run_template_poc.py --keyword "人体工学椅" --platforms zhihu
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sqlite3
import sys
import time
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_API = "http://127.0.0.1:8000"
DEFAULT_DB = ROOT / "dist" / "xhs-insight" / "data" / "xhs_insight.db"
DEFAULT_OUTPUT_DIR = ROOT / "data" / "poc_records"
TERMINAL = {"report_ready", "partial_report", "failed", "needs_manual_input"}

BRAND_CANDIDATES = (
    "西昊",
    "保友",
    "赫曼米勒",
    "冈村",
    "永艺",
    "黑白调",
    "歌德利",
    "网易严选",
    "京东京造",
    "京造",
    "得力",
    "习格",
    "傲风",
    "迪锐克斯",
    "享耀家",
    "联友",
    "达宝利",
    "普格瑞斯",
    "乐歌",
    "宜家",
    "阿卡丁",
    "安德斯特",
    "座为",
    "恒林",
    "西昊M57",
    "黑白调P1",
    "黑白调E3",
    "永艺沃克",
    "保友金豪",
    "网易严选小蛮腰",
)


def normalize_for_match(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", "", normalized).casefold()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def api(client: httpx.Client, base: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
    return client.request(method, f"{base}{path}", timeout=kwargs.pop("timeout", 60.0), **kwargs)


def wait_task(client: httpx.Client, base: str, task_id: str, timeout_s: float, label: str) -> tuple[dict[str, Any], float]:
    start = time.time()
    last: dict[str, Any] = {}
    while time.time() - start < timeout_s:
        resp = api(client, base, "GET", f"/api/tasks/{task_id}")
        resp.raise_for_status()
        last = resp.json()
        status = str((last.get("task") or {}).get("status") or "")
        if status in TERMINAL:
            return last, round(time.time() - start, 1)
        time.sleep(2.0)
    status = str((last.get("task") or {}).get("status") or "")
    raise TimeoutError(f"{label} 任务 {task_id} 未在 {timeout_s}s 内进入终态，最后状态：{status}")


def _sanitize_attempts(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = (
        "id",
        "source_id",
        "platform",
        "attempt_order",
        "outcome",
        "error_type",
        "error_detail",
        "notes_valid",
        "comments_valid",
        "quality_score",
        "latency_ms",
        "started_at",
        "finished_at",
    )
    rows = []
    for attempt in attempts or []:
        row = {key: attempt.get(key) for key in keys if key in attempt}
        if row.get("error_detail"):
            row["error_detail"] = str(row["error_detail"])[:240]
        rows.append(row)
    return rows


def task_record(client: httpx.Client, base: str, task_id: str, elapsed_s: float) -> dict[str, Any]:
    resp = api(client, base, "GET", f"/api/tasks/{task_id}")
    resp.raise_for_status()
    data = resp.json()
    task = data.get("task") or {}
    return {
        "task_id": task_id,
        "status": task.get("status"),
        "status_label": task.get("status_label"),
        "template_id": data.get("template_id"),
        "template_name": data.get("template_name"),
        "template_version": data.get("template_version"),
        "template_params": data.get("template_params"),
        "result_label": data.get("result_label"),
        "corpus_task_id": data.get("corpus_task_id"),
        "notes_count": task.get("notes_count"),
        "comments_count": task.get("comments_count"),
        "quality_score": task.get("quality_score"),
        "platforms": task.get("platforms"),
        "platform_stats": task.get("platform_stats") or [],
        "attempts": _sanitize_attempts(data.get("attempts") or []),
        "error_summary": task.get("error_summary"),
        "fallback_reason": task.get("fallback_reason"),
        "report_status": data.get("report_status"),
        "elapsed_s": elapsed_s,
        "linked_reports_count": len(data.get("linked_reports") or []),
    }


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(f"数据库不存在：{db_path}")
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def load_corpus(db_path: Path, task_id: str) -> dict[str, Any]:
    conn = _connect_readonly(db_path)
    try:
        notes = conn.execute(
            "SELECT platform, note_id, title, content, COALESCE(transcript, '') AS transcript "
            "FROM notes WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        comments = conn.execute(
            "SELECT platform, comment_id, content, is_noise FROM comments WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        task_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        attempts_count = conn.execute(
            "SELECT COUNT(*) AS c FROM source_attempts WHERE task_id = ?", (task_id,)
        ).fetchone()["c"]
    finally:
        conn.close()
    index: dict[tuple[str, str, str], str] = {}
    texts: list[str] = []
    for note in notes:
        platform = (note["platform"] or "xiaohongshu").strip().lower()
        text = "\n".join(part for part in (note["title"], note["content"], note["transcript"]) if part)
        index[("note", platform, note["note_id"])] = text.strip()
        texts.append(text)
    for comment in comments:
        platform = (comment["platform"] or "xiaohongshu").strip().lower()
        if int(comment["is_noise"] or 0):
            continue
        text = (comment["content"] or "").strip()
        index[("comment", platform, comment["comment_id"])] = text
        texts.append(text)
    task_dict = dict(task_row) if task_row is not None else {}
    return {
        "index": index,
        "texts": texts,
        "notes_total": len(notes),
        "comments_total": len(comments),
        "effective_comments": sum(1 for c in comments if not int(c["is_noise"] or 0)),
        "task": task_dict,
        "attempts_count": attempts_count,
    }


def detect_targets(corpus: dict[str, Any]) -> dict[str, Any]:
    joined = "\n".join(normalize_for_match(text) for text in corpus["texts"])
    counts: dict[str, int] = {}
    for brand in BRAND_CANDIDATES:
        norm = normalize_for_match(brand)
        if not norm:
            continue
        count = joined.count(norm)
        if count > 0:
            counts[brand] = count
    # 同一品牌的长名会被短名重复命中时只保留较短名（如 西昊M57 与 西昊）
    for brand in list(counts):
        for short in BRAND_CANDIDATES:
            if short != brand and len(short) < len(brand) and short in brand and short in counts:
                counts.pop(brand, None)
                break
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return {"counts": dict(ordered), "top": [name for name, _ in ordered]}


def _walk_evidence(node: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "evidence" and isinstance(value, list):
                for entry in value:
                    if isinstance(entry, dict) and {"type", "platform", "id", "quote"} <= set(entry):
                        out.append(
                            {
                                "type": str(entry.get("type") or ""),
                                "platform": str(entry.get("platform") or ""),
                                "id": str(entry.get("id") or ""),
                                "quote": str(entry.get("quote") or ""),
                            }
                        )
            _walk_evidence(value, out)
    elif isinstance(node, list):
        for item in node:
            _walk_evidence(item, out)


def validate_report_evidence(doc: dict[str, Any], corpus: dict[str, Any]) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    _walk_evidence(doc, entries)
    index = corpus["index"]
    invalid_missing_id = 0
    invalid_platform = 0
    quote_mismatch = 0
    quote_too_short = 0
    valid = 0
    seen_valid: set[tuple[str, str, str, str]] = set()
    samples: list[dict[str, Any]] = []
    invalid_samples: list[dict[str, Any]] = []
    for entry in entries:
        item_type = entry["type"].strip().lower()
        platform = entry["platform"].strip().lower()
        item_id = entry["id"].strip()
        quote = entry["quote"].strip()
        key = (item_type, platform, item_id)
        source = index.get(key)
        reason = ""
        if not item_id:
            reason = "id_missing"
        elif source is None:
            same_id = [k for k in index if k[0] == item_type and k[2] == item_id]
            reason = "platform_mismatch" if same_id else "id_not_found"
            if reason == "platform_mismatch":
                invalid_platform += 1
            else:
                invalid_missing_id += 1
        else:
            norm_quote = normalize_for_match(quote)
            if len(norm_quote) < 2:
                reason = "quote_too_short"
                quote_too_short += 1
            elif norm_quote not in normalize_for_match(source):
                reason = "quote_mismatch"
                quote_mismatch += 1
        if reason:
            if len(invalid_samples) < 5:
                invalid_samples.append(
                    {"reason": reason, "type": item_type, "platform": platform, "id": item_id[:40]}
                )
            continue
        valid += 1
        dedupe = (item_type, platform, item_id, normalize_for_match(quote))
        seen_valid.add(dedupe)
        if len(samples) < 5:
            samples.append(
                {
                    "type": item_type,
                    "platform": platform,
                    "id": item_id[:60],
                    "quote_length": len(quote),
                }
            )
    return {
        "total_evidence_entries": len(entries),
        "valid_entries": valid,
        "unique_valid_evidence": len(seen_valid),
        "invalid_evidence_count": invalid_missing_id + invalid_platform + quote_mismatch + quote_too_short,
        "missing_original_id_count": invalid_missing_id,
        "platform_mismatch_count": invalid_platform,
        "quote_mismatch_count": quote_mismatch,
        "quote_too_short_count": quote_too_short,
        "samples": samples,
        "invalid_samples": invalid_samples,
    }


def _section(doc: dict[str, Any], key: str) -> dict[str, Any]:
    for section in (doc.get("template_payload") or {}).get("sections") or []:
        if isinstance(section, dict) and section.get("key") == key:
            return section
    return {}


def main_conclusion_coverage(doc: dict[str, Any], corpus: dict[str, Any]) -> dict[str, Any]:
    template_id = str(doc.get("template_id") or "")
    index = corpus["index"]
    items: list[tuple[str, dict[str, Any]]] = []
    if template_id == "pitfall":
        for item in _section(doc, "pitfalls").get("items") or []:
            if item.get("item_type") == "pitfall":
                items.append(("pitfalls", item))
    elif template_id == "buying_compare":
        for item in _section(doc, "overview").get("items") or []:
            payload = item.get("payload") or {}
            if not payload.get("sample_insufficient"):
                items.append(("overview", item))
        for item in _section(doc, "dimensions").get("items") or []:
            items.append(("dimensions", item))
    covered = 0
    uncovered: list[str] = []
    for section_key, item in items:
        evidence = item.get("evidence") or []
        valid = 0
        for ev in evidence:
            if not isinstance(ev, dict):
                continue
            key = (
                str(ev.get("type") or "").strip().lower(),
                str(ev.get("platform") or "").strip().lower(),
                str(ev.get("id") or "").strip(),
            )
            source = index.get(key)
            if source is None:
                continue
            quote = normalize_for_match(str(ev.get("quote") or ""))
            if len(quote) >= 2 and quote in normalize_for_match(source):
                valid += 1
        if valid > 0:
            covered += 1
        else:
            uncovered.append(f"{section_key}:{item.get('item_key') or item.get('title')}")
    total = len(items)
    return {
        "main_conclusion_total": total,
        "main_conclusion_with_valid_evidence": covered,
        "main_conclusion_coverage": round(covered / total, 4) if total else 1.0,
        "uncovered_main_conclusions": uncovered[:10],
    }


def template_specific_checks(doc: dict[str, Any]) -> dict[str, Any]:
    template_id = str(doc.get("template_id") or "")
    payload = doc.get("template_payload") or {}
    metrics = payload.get("metrics") or {}
    limitations = payload.get("limitations") or doc.get("limitations") or []
    suspension = None
    for key in metrics:
        lowered = str(key).lower()
        if any(token in lowered for token in ("liked", "like_count", "play", "view", "collect", "favorite")):
            if any(token in lowered for token in ("sum", "total", "cross")):
                suspension = key
                break
    result: dict[str, Any] = {
        "degraded": bool(doc.get("degraded")),
        "fallback_reason": doc.get("fallback_reason"),
        "llm_degraded": bool((doc.get("llm") or {}).get("degraded")),
        "cross_platform_raw_interaction_summed_flag": metrics.get(
            "cross_platform_raw_interaction_summed", None
        ),
        "cross_platform_raw_interaction_summed_key": suspension,
        "cross_platform_raw_interaction_summed_count": 1 if suspension else 0,
        "limitations_count": len(limitations),
    }
    if template_id == "pitfall":
        pitfall_items = [
            item
            for item in _section(doc, "pitfalls").get("items") or []
            if item.get("item_type") == "pitfall"
        ]
        tiers = {"main": 0, "individual": 0, "observation": 0}
        weak_main: list[str] = []
        for item in pitfall_items:
            tier = str((item.get("payload") or {}).get("tier") or "")
            if tier in tiers:
                tiers[tier] += 1
            if tier == "main" and int((item.get("payload") or {}).get("independent_evidence_count") or 0) < 2:
                weak_main.append(str(item.get("title") or ""))
        result.update(
            {
                "pitfall_tiers": tiers,
                "main_items_below_two_independent_evidence": len(weak_main),
                "reverse_sample_count": len(
                    [
                        item
                        for item in _section(doc, "pitfalls").get("items") or []
                        if item.get("item_type") == "reverse_sample"
                    ]
                ),
                "no_negative_samples": metrics.get("no_negative_samples"),
                "invalid_evidence_count_metric": metrics.get("invalid_evidence_count"),
                "dropped_items_metric": metrics.get("dropped_items"),
                "fallback_used_metric": metrics.get("fallback_used"),
            }
        )
    elif template_id == "buying_compare":
        overview = []
        for item in _section(doc, "overview").get("items") or []:
            payload_i = item.get("payload") or {}
            overview.append(
                {
                    "target": payload_i.get("target") or item.get("title"),
                    "sample_insufficient": bool(payload_i.get("sample_insufficient")),
                    "matched_notes": payload_i.get("matched_notes"),
                    "matched_comments": payload_i.get("matched_comments"),
                    "comparable_dimensions": payload_i.get("comparable_dimensions") or [],
                    "evidence_count": len(item.get("evidence") or []),
                }
            )
        result.update(
            {
                "overview_objects": overview,
                "dimension_count": len(_section(doc, "dimensions").get("items") or []),
                "scenario_count": len(_section(doc, "scenarios").get("items") or []),
                "decision_count": len(_section(doc, "decisions").get("items") or []),
                "cross_platform_disclaimer_present": any("不把不同平台" in str(text) for text in limitations),
            }
        )
    return result


def verify_exports(
    client: httpx.Client, base: str, task_id: str, doc: dict[str, Any], template_name: str
) -> dict[str, Any]:
    section_titles = [
        str(section.get("title") or "")
        for section in (doc.get("template_payload") or {}).get("sections") or []
        if isinstance(section, dict) and section.get("title")
    ]
    template_id = str(doc.get("template_id") or "")
    expected_csv_columns = {
        "pitfall": {"risk_type", "title", "tier", "severity", "evidence_count", "score"},
        "buying_compare": {"target", "dimension", "tendency", "comparable", "evidence_count"},
    }.get(template_id, set())
    checks: dict[str, Any] = {}
    raw: dict[str, bytes] = {}
    for fmt in ("md", "html", "json", "csv", "package"):
        resp = api(client, base, "GET", f"/reports/{task_id}/download/{fmt}")
        item: dict[str, Any] = {
            "http_status": resp.status_code,
            "bytes": len(resp.content),
            "content_disposition": bool(resp.headers.get("content-disposition")),
        }
        raw[fmt] = resp.content
        if fmt == "md":
            text = resp.content.decode("utf-8-sig", errors="replace")
            item["contains_template_name"] = template_name in text
            item["contains_section_heading"] = any(title in text for title in section_titles)
        elif fmt == "html":
            text = resp.content.decode("utf-8-sig", errors="replace")
            item["contains_template_name"] = template_name in text
            item["contains_section_heading"] = any(title in text for title in section_titles)
            item["has_html_shell"] = "<html" in text.lower()
        elif fmt == "json":
            try:
                data = json.loads(resp.content.decode("utf-8-sig"))
                item["template_id"] = data.get("template_id")
                item["template_version"] = data.get("template_version")
                item["has_template_payload"] = isinstance(data.get("template_payload"), dict)
                item["template_id_matches"] = data.get("template_id") == template_id
            except Exception as exc:  # noqa: BLE001
                item["parse_error"] = str(exc)
        elif fmt == "csv":
            text = resp.content.decode("utf-8-sig", errors="replace")
            reader = csv.reader(io.StringIO(text))
            rows = list(reader)
            header = rows[0] if rows else []
            item["header_columns"] = header
            item["row_count"] = max(len(rows) - 1, 0)
            item["expected_columns_present"] = expected_csv_columns <= set(header)
        elif fmt == "package":
            try:
                with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
                    names = archive.namelist()
                    item["files"] = [{"name": name, "bytes": archive.getinfo(name).file_size} for name in names]
                    item["has_md_html_json_csv"] = all(
                        any(name.lower().endswith(ext) for name in names)
                        for ext in (".md", ".html", ".json", ".csv")
                    )
                    md_names = [name for name in names if name.lower().endswith(".md")]
                    if md_names:
                        md_text = archive.read(md_names[0]).decode("utf-8-sig", errors="replace")
                        item["md_contains_template_name"] = template_name in md_text
            except Exception as exc:  # noqa: BLE001
                item["parse_error"] = str(exc)
        checks[fmt] = item
    return checks


def verify_report(
    client: httpx.Client,
    base: str,
    db_path: Path,
    task: dict[str, Any],
    corpus: dict[str, Any],
) -> dict[str, Any]:
    task_id = task["task_id"]
    page = api(client, base, "GET", f"/reports/{task_id}")
    html = page.text
    doc_resp = api(client, base, "GET", f"/reports/{task_id}/download/json")
    doc_resp.raise_for_status()
    doc = json.loads(doc_resp.content.decode("utf-8-sig"))
    template_name = str(doc.get("template_name") or task.get("template_name") or "")
    sections = (doc.get("template_payload") or {}).get("sections") or []
    item_total = sum(len(section.get("items") or []) for section in sections if isinstance(section, dict))
    doc_checks = {
        "http_status": page.status_code,
        "has_template_report_body": 'id="templateReportBody"' in html,
        "contains_template_name": template_name in html,
        "has_evidence_toggle_dom": "data-evidence-toggle=" in html,
        "has_feedback_dom": "data-feedback-verdict=" in html,
        "has_reanalyze_entry": "data-report-reanalyze" in html and f"/tasks/{task_id}?reanalyze=1" in html,
        "has_export_links": all(
            f"/reports/{task_id}/download/{fmt}" in html for fmt in ("md", "html", "json", "csv", "package")
        ),
    }
    conn = _connect_readonly(db_path)
    try:
        findings_count = conn.execute(
            "SELECT COUNT(*) AS c FROM report_findings WHERE task_id = ?", (task_id,)
        ).fetchone()["c"]
        tags_rows = conn.execute(
            "SELECT tag_type, tag_value, COUNT(*) AS c FROM corpus_tags WHERE task_id = ? "
            "GROUP BY tag_type, tag_value ORDER BY c DESC",
            (task_id,),
        ).fetchall()
    finally:
        conn.close()
    tag_resp = api(client, base, "GET", f"/api/tasks/{task_id}/tags")
    tags_json = tag_resp.json().get("tags") if tag_resp.status_code == 200 else []
    return {
        "report_doc_summary": {
            "schema_version": doc.get("schema_version"),
            "template_id": doc.get("template_id"),
            "template_name": template_name,
            "template_version": doc.get("template_version"),
            "template_params": doc.get("template_params"),
            "prompt_version": doc.get("prompt_version"),
            "status": doc.get("status"),
            "degraded": doc.get("degraded"),
            "fallback_reason": doc.get("fallback_reason"),
            "summary": str(doc.get("summary") or "")[:300],
            "sections": [
                {
                    "key": section.get("key"),
                    "title": section.get("title"),
                    "items": len(section.get("items") or []),
                }
                for section in sections
                if isinstance(section, dict)
            ],
            "sections_count": len(sections),
            "items_count": item_total,
            "findings_db_count": findings_count,
            "metrics": {
                key: (doc.get("template_payload") or {}).get("metrics", {}).get(key)
                for key in (
                    "notes",
                    "comments",
                    "platforms",
                    "threshold_met",
                    "missing_thresholds",
                    "invalid_evidence_count",
                    "dropped_items",
                    "raw_evidence_count",
                    "llm_degraded",
                    "fallback_used",
                    "failed_chunks",
                    "successful_chunks",
                    "budget_truncated",
                    "main_count",
                    "individual_count",
                    "reverse_count",
                    "no_negative_samples",
                    "group_count",
                )
                if key in ((doc.get("template_payload") or {}).get("metrics") or {})
            },
            "limitations": list(doc.get("limitations") or [])[:10],
            "llm": {
                "models_used": (doc.get("llm") or {}).get("models_used"),
                "calls": (doc.get("llm") or {}).get("calls"),
                "degraded": (doc.get("llm") or {}).get("degraded"),
                "fallback_used": (doc.get("llm") or {}).get("fallback_used"),
            },
        },
        "page_checks": doc_checks,
        "evidence_validation": validate_report_evidence(doc, corpus),
        "main_conclusion_coverage": main_conclusion_coverage(doc, corpus),
        "template_checks": template_specific_checks(doc),
        "exports": verify_exports(client, base, task_id, doc, template_name),
        "tags": {
            "api_status": tag_resp.status_code,
            "api_count": len(tags_json or []),
            "db_types": [
                {"tag_type": row["tag_type"], "values": None, "count": row["c"]}
                for row in tags_rows[:10]
            ],
            "db_total": sum(row["c"] for row in tags_rows),
        },
    }


def verify_reuse_without_collection(
    db_path: Path, source: dict[str, Any], child: dict[str, Any], child_elapsed: float, source_elapsed: float
) -> dict[str, Any]:
    conn = _connect_readonly(db_path)
    try:
        source_row = conn.execute(
            "SELECT id, notes_count, comments_count, cache_key FROM tasks WHERE id = ?",
            (source["task_id"],),
        ).fetchone()
        child_row = conn.execute(
            "SELECT id, notes_count, comments_count, cache_key, corpus_task_id FROM tasks WHERE id = ?",
            (child["task_id"],),
        ).fetchone()
        source_attempts = conn.execute(
            "SELECT source_id, started_at, finished_at, outcome FROM source_attempts WHERE task_id = ? ORDER BY id",
            (source["task_id"],),
        ).fetchall()
        child_attempts = conn.execute(
            "SELECT source_id, started_at, finished_at, outcome FROM source_attempts WHERE task_id = ? ORDER BY id",
            (child["task_id"],),
        ).fetchall()
    finally:
        conn.close()
    child_attempt_list = [tuple(row) for row in child_attempts]
    source_attempt_list = [tuple(row) for row in source_attempts]
    child_dict = dict(child_row) if child_row is not None else {}
    source_dict = dict(source_row) if source_row is not None else {}
    return {
        "source_task_id": source["task_id"],
        "child_task_id": child["task_id"],
        "child_corpus_task_id": child_dict.get("corpus_task_id"),
        "corpus_task_points_to_source": child_dict.get("corpus_task_id") == source["task_id"],
        "child_cache_key_empty": not bool(child_dict.get("cache_key")),
        "notes_match_source": child_dict.get("notes_count") == source_dict.get("notes_count"),
        "comments_match_source": child_dict.get("comments_count") == source_dict.get("comments_count"),
        "attempts_copied_not_collected": child_attempt_list == source_attempt_list,
        "attempts_count": {"source": len(source_attempt_list), "child": len(child_attempt_list)},
        "elapsed_s": {"source_collect_and_analyze": source_elapsed, "child_reuse_analyze": child_elapsed},
    }


def verify_tag_filter(client: httpx.Client, base: str, db_path: Path, task_id: str) -> dict[str, Any]:
    tags_resp = api(client, base, "GET", f"/api/tasks/{task_id}/tags")
    tags = tags_resp.json().get("tags") or []
    if not tags:
        return {"status": "skipped", "reason": "任务无标签"}
    # 优先选择注释/维度类标签
    preferred = next(
        (row for row in tags if str(row.get("tag_type")) in ("dimension", "risk_type")),
        tags[0],
    )
    tag_type = str(preferred.get("tag_type") or "")
    tag_value = str(preferred.get("tag_value") or "")
    conn = _connect_readonly(db_path)
    try:
        rows = conn.execute(
            "SELECT platform, content_type, content_id FROM corpus_tags "
            "WHERE task_id = ? AND tag_type = ? AND tag_value = ?",
            (task_id, tag_type, tag_value),
        ).fetchall()
    finally:
        conn.close()
    expected_notes = {(r["platform"], r["content_id"]) for r in rows if r["content_type"] == "note"}
    expected_comments = {(r["platform"], r["content_id"]) for r in rows if r["content_type"] == "comment"}
    # 同平台标签筛选
    params = {"tag_type": tag_type, "tag_value": tag_value}
    page = api(client, base, "GET", f"/tasks/{task_id}/data", params=params)
    html = page.text
    rendered_notes = set(re.findall(r'<article class="source-item" id="note-([^"]+)"', html))
    rendered_comments = set(re.findall(r'<article class="source-item" id="comment-([^"]+)"', html))
    # 非法标签参数回退：不应泄漏筛选后的子集（页面应显示无匹配或忽略）
    invalid = api(
        client,
        base,
        "GET",
        f"/tasks/{task_id}/data",
        params={"tag_type": "not-a-tag", "tag_value": "不存在"},
    )
    return {
        "task_id": task_id,
        "tag_type": tag_type,
        "tag_value": tag_value,
        "http_status": page.status_code,
        "has_tag_filter_control": 'id="dataTagFilter"' in html,
        "selected_tag_preserved": f'value="{tag_type}"' in html and tag_value in html,
        "expected_note_ids": len(expected_notes),
        "expected_comment_ids": len(expected_comments),
        "rendered_note_ids": len(rendered_notes),
        "rendered_comment_ids": len(rendered_comments),
        "all_tagged_notes_rendered": {cid for _, cid in expected_notes} <= rendered_notes,
        "all_tagged_comments_rendered": {cid for _, cid in expected_comments} <= rendered_comments,
        "invalid_filter_http_status": invalid.status_code,
        "invalid_filter_falls_back_to_unfiltered": (
            invalid.status_code == 200 and "没有匹配的笔记" not in invalid.text
        ),
    }


def verify_finding_feedback(client: httpx.Client, base: str, db_path: Path, task_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    item_key = ""
    for section in (doc.get("template_payload") or {}).get("sections") or []:
        for item in section.get("items") or []:
            if item.get("item_key") and item.get("item_type") not in ("object_summary",):
                item_key = str(item["item_key"])
                break
        if item_key:
            break
    if not item_key:
        return {"status": "skipped", "reason": "报告无可用条目"}
    post_resp = api(
        client,
        base,
        "POST",
        f"/api/tasks/{task_id}/finding-feedback",
        json={"item_key": item_key, "verdict": "useful"},
    )
    conn = _connect_readonly(db_path)
    try:
        after_post = conn.execute(
            "SELECT item_key, verdict, template_id FROM report_finding_feedback WHERE task_id = ? AND item_key = ?",
            (task_id, item_key),
        ).fetchone()
    finally:
        conn.close()
    delete_resp = api(
        client, base, "DELETE", f"/api/tasks/{task_id}/finding-feedback/{item_key}"
    )
    conn = _connect_readonly(db_path)
    try:
        after_delete = conn.execute(
            "SELECT COUNT(*) AS c FROM report_finding_feedback WHERE task_id = ? AND item_key = ?",
            (task_id, item_key),
        ).fetchone()["c"]
    finally:
        conn.close()
    return {
        "task_id": task_id,
        "item_key": item_key,
        "post_status": post_resp.status_code,
        "post_body": post_resp.json() if post_resp.status_code < 400 else None,
        "db_after_post": dict(after_post) if after_post is not None else None,
        "delete_status": delete_resp.status_code,
        "db_after_delete_count": after_delete,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="模板化分析真实 POC 验证脚本")
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--keyword", default="人体工学椅")
    parser.add_argument("--platforms", default="zhihu")
    parser.add_argument("--max-notes", type=int, default=30)
    parser.add_argument("--max-comments-per-note", type=int, default=10)
    parser.add_argument("--max-total-comments", type=int, default=150)
    parser.add_argument("--targets", default="", help="buying_compare 对比对象，逗号分隔；默认从真实语料自动挑选")
    parser.add_argument("--timeout", type=float, default=1200.0)
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    args = parser.parse_args()

    base = args.api.rstrip("/")
    db_path = Path(args.db)
    platforms = [item.strip().lower() for item in args.platforms.split(",") if item.strip()]
    targets_override = [item.strip() for item in args.targets.split(",") if item.strip()]

    record: dict[str, Any] = {
        "checked_at": now_iso(),
        "kind": "templates-poc",
        "api": base,
        "keyword": args.keyword,
        "platforms_requested": platforms,
        "request_defaults": {
            "max_notes": args.max_notes,
            "max_comments_per_note": args.max_comments_per_note,
            "max_total_comments": args.max_total_comments,
            "demo": False,
        },
        "task_roles": {},
        "reuse_verification": {},
        "tag_filter_check": {},
        "finding_feedback_check": {},
        "summary": {},
        "issues": [],
    }
    started = time.time()
    with httpx.Client() as client:
        health = api(client, base, "GET", "/healthz", timeout=15)
        record["service_health"] = {"http_status": health.status_code, "body": health.json()}
        if health.status_code != 200:
            print("服务 healthz 异常，中止", file=sys.stderr)
            return 2
        login_resp = api(
            client, base, "GET", "/api/health/login-status", params={"refresh": 1}, timeout=180
        )
        record["source_status_before"] = {
            "http_status": login_resp.status_code,
            "sources": [
                {
                    "source_id": row.get("source_id"),
                    "platform": row.get("platform"),
                    "enabled": row.get("enabled"),
                    "type": row.get("type"),
                    "status": row.get("status"),
                    "label": row.get("label"),
                }
                for row in (login_resp.json().get("sources") or [])
                if row.get("platform") in ("zhihu", "xiaohongshu", "bilibili", "weibo", "douyin")
                and row.get("type") != "fixture"
            ],
        }
        templates_resp = api(client, base, "GET", "/api/templates")
        record["templates"] = [
            {
                "template_id": row.get("template_id"),
                "name": row.get("name"),
                "version": row.get("version"),
                "supports_demo": row.get("supports_demo"),
                "result_label": row.get("result_label"),
            }
            for row in (templates_resp.json().get("templates") or [])
        ]

        # 1) 真实采集 + pitfall
        print(f"[1/4] 创建 pitfall 任务：keyword={args.keyword} platforms={platforms} ...", flush=True)
        create_pitfall = {
            "keyword": args.keyword,
            "mode": "run",
            "max_notes": args.max_notes,
            "max_comments_per_note": args.max_comments_per_note,
            "max_total_comments": args.max_total_comments,
            "refresh": True,
            "demo": False,
            "platforms": platforms,
            "template_id": "pitfall",
            "template_params": {},
        }
        pitfall_start = time.time()
        resp = api(client, base, "POST", "/api/tasks", json=create_pitfall)
        record["pitfall_create"] = {"http_status": resp.status_code}
        if resp.status_code not in (200, 201, 202):
            record["pitfall_create"]["body"] = resp.text[:500]
            print("创建 pitfall 任务失败：", resp.status_code, resp.text[:500], file=sys.stderr)
            return 3
        pitfall_id = resp.json()["task_id"]
        record["pitfall_create"]["task_id"] = pitfall_id
        wait_task(client, base, pitfall_id, args.timeout, "pitfall")
        pitfall_task = task_record(client, base, pitfall_id, round(time.time() - pitfall_start, 1))
        record["task_roles"]["pitfall"] = pitfall_task
        print(
            f"      pitfall 完成：status={pitfall_task['status']} notes={pitfall_task['notes_count']} "
            f"comments={pitfall_task['comments_count']} quality={pitfall_task['quality_score']} "
            f"elapsed={pitfall_task['elapsed_s']}s",
            flush=True,
        )
        source_corpus = load_corpus(db_path, pitfall_id)
        record["corpus"] = {
            "source_task_id": pitfall_id,
            "notes": source_corpus["notes_total"],
            "comments": source_corpus["comments_total"],
            "effective_comments": source_corpus["effective_comments"],
        }

        # 2) 选择 buying_compare 对比对象
        detection = detect_targets(source_corpus)
        record["target_detection"] = {
            "candidate_counts": dict(list(detection["counts"].items())[:12]),
            "selected_targets": [],
        }
        if targets_override:
            chosen_targets = targets_override
        else:
            chosen_targets = detection["top"][:2]
        if len(chosen_targets) < 2:
            record["issues"].append(
                f"真实语料中仅识别到 {len(chosen_targets)} 个对比对象候选（{chosen_targets}），无法创建 buying_compare"
            )
            print("警告：对比对象候选不足：", detection["counts"], file=sys.stderr)
            return 4
        record["target_detection"]["selected_targets"] = chosen_targets
        print(f"[2/4] buying_compare targets={chosen_targets} ...", flush=True)

        # 3) 复用分析（buying_compare）
        reuse_start = time.time()
        resp = api(
            client,
            base,
            "POST",
            f"/api/tasks/{pitfall_id}/analyses",
            json={"template_id": "buying_compare", "template_params": {"targets": chosen_targets}},
        )
        record["buying_compare_create"] = {
            "endpoint": f"POST /api/tasks/{pitfall_id}/analyses",
            "http_status": resp.status_code,
            "body": resp.json() if resp.status_code < 400 else resp.text[:500],
        }
        if resp.status_code not in (200, 201, 202):
            record["issues"].append(f"buying_compare 复用创建失败：HTTP {resp.status_code}")
            print("创建 buying_compare 复用任务失败：", resp.status_code, resp.text[:500], file=sys.stderr)
            return 5
        compare_id = resp.json()["task_id"]
        wait_task(client, base, compare_id, args.timeout, "buying_compare")
        compare_task = task_record(client, base, compare_id, round(time.time() - reuse_start, 1))
        record["task_roles"]["buying_compare"] = compare_task
        print(
            f"      buying_compare 完成：status={compare_task['status']} notes={compare_task['notes_count']} "
            f"comments={compare_task['comments_count']} elapsed={compare_task['elapsed_s']}s",
            flush=True,
        )
        record["reuse_verification"]["buying_compare"] = verify_reuse_without_collection(
            db_path,
            record["task_roles"]["pitfall"],
            compare_task,
            compare_task["elapsed_s"],
            pitfall_task["elapsed_s"],
        )

        # 4) 复用分析（POST /api/tasks + reuse_task_id，pitfall 不同参数）
        print("[3/4] 复用创建 pitfall（不同参数）...", flush=True)
        reuse_again_start = time.time()
        reuse_payload = {
            "keyword": args.keyword,
            "mode": "run",
            "max_notes": args.max_notes,
            "max_comments_per_note": args.max_comments_per_note,
            "max_total_comments": args.max_total_comments,
            "demo": False,
            "platforms": platforms,
            "template_id": "pitfall",
            "template_params": {"brands": [chosen_targets[0]], "scenario": []},
            "reuse_task_id": pitfall_id,
        }
        resp = api(client, base, "POST", "/api/tasks", json=reuse_payload)
        record["reuse_pitfall_create"] = {
            "endpoint": "POST /api/tasks (reuse_task_id)",
            "http_status": resp.status_code,
            "body": resp.json() if resp.status_code < 400 else resp.text[:500],
        }
        if resp.status_code in (200, 201, 202):
            reuse_id = resp.json()["task_id"]
            wait_task(client, base, reuse_id, args.timeout, "reuse_pitfall")
            reuse_task = task_record(client, base, reuse_id, round(time.time() - reuse_again_start, 1))
            record["task_roles"]["reuse_pitfall"] = reuse_task
            print(
                f"      reuse_pitfall 完成：status={reuse_task['status']} notes={reuse_task['notes_count']} "
                f"elapsed={reuse_task['elapsed_s']}s",
                flush=True,
            )
            record["reuse_verification"]["reuse_pitfall"] = verify_reuse_without_collection(
                db_path,
                record["task_roles"]["pitfall"],
                reuse_task,
                reuse_task["elapsed_s"],
                pitfall_task["elapsed_s"],
            )
        else:
            record["issues"].append(f"reuse_task_id 复用创建失败：HTTP {resp.status_code}")

        # 5) 报告、导出、证据校验
        print("[4/4] 校验报告、导出、证据、标签与反馈 ...", flush=True)
        compare_doc: dict[str, Any] = {}
        for role, task in record["task_roles"].items():
            corpus = load_corpus(db_path, task["task_id"])
            result = verify_report(client, base, db_path, task, corpus)
            task["report"] = result
            if role == "buying_compare":
                doc_resp = api(client, base, "GET", f"/reports/{task['task_id']}/download/json")
                compare_doc = json.loads(doc_resp.content.decode("utf-8-sig"))
            else:
                doc_resp = api(client, base, "GET", f"/reports/{task['task_id']}/download/json")
                task["_doc"] = json.loads(doc_resp.content.decode("utf-8-sig"))

        # 关联报告
        linked_resp = api(client, base, "GET", f"/api/tasks/{pitfall_id}/reports")
        linked = linked_resp.json().get("reports") if linked_resp.status_code == 200 else []
        record["linked_reports"] = {
            "source_task_id": pitfall_id,
            "http_status": linked_resp.status_code,
            "count": len(linked or []),
            "reports": [
                {
                    "task_id": row.get("task_id") or row.get("report_task_id"),
                    "template_id": row.get("template_id"),
                    "template_name": row.get("template_name"),
                    "template_version": row.get("template_version"),
                    "status": row.get("status"),
                    "quality_score": row.get("quality_score"),
                    "generated_at": row.get("generated_at") or row.get("created_at"),
                }
                for row in (linked or [])
            ],
        }
        linked_ids = {str(row.get("task_id") or row.get("report_task_id")) for row in (linked or [])}
        record["linked_reports"]["contains_all_child_tasks"] = {
            "pitfall": pitfall_id in linked_ids,
            "buying_compare": compare_id in linked_ids,
            "reuse_pitfall": record["task_roles"].get("reuse_pitfall", {}).get("task_id") in linked_ids,
        }

        # 标签筛选与 finding-feedback（使用 buying_compare 报告）
        record["tag_filter_check"] = verify_tag_filter(client, base, db_path, compare_id)
        record["finding_feedback_check"] = verify_finding_feedback(
            client, base, db_path, compare_id, compare_doc
        )

        # 汇总
        report_results = {
            role: task["report"] for role, task in record["task_roles"].items() if task.get("report")
        }
        evidence_totals = {
            "total_evidence_entries": sum(
                r["evidence_validation"]["total_evidence_entries"] for r in report_results.values()
            ),
            "invalid_evidence_count": sum(
                r["evidence_validation"]["invalid_evidence_count"] for r in report_results.values()
            ),
            "missing_original_id_count": sum(
                r["evidence_validation"]["missing_original_id_count"] for r in report_results.values()
            ),
            "quote_mismatch_count": sum(
                r["evidence_validation"]["quote_mismatch_count"] for r in report_results.values()
            ),
        }
        coverage_values = [
            r["main_conclusion_coverage"]["main_conclusion_coverage"]
            for r in report_results.values()
            if r["main_conclusion_coverage"]["main_conclusion_total"] > 0
        ]
        missing_platforms = []
        for role, task in record["task_roles"].items():
            if role != "pitfall":
                continue
            for stat in task.get("platform_stats") or []:
                if stat.get("status") != "ok":
                    missing_platforms.append(
                        {
                            "platform": stat.get("platform"),
                            "status": stat.get("status"),
                            "error": stat.get("error"),
                        }
                    )
            for attempt in task.get("attempts") or []:
                if attempt.get("outcome") != "success":
                    entry = {
                        "platform": attempt.get("platform") or attempt.get("source_id"),
                        "outcome": attempt.get("outcome"),
                        "error_type": attempt.get("error_type"),
                    }
                    if entry not in missing_platforms:
                        missing_platforms.append(entry)
        degraded_tasks = [
            role
            for role, task in record["task_roles"].items()
            if (task.get("report") or {}).get("report_doc_summary", {}).get("degraded")
            or (task.get("report") or {}).get("template_checks", {}).get("llm_degraded")
        ]
        min_coverage = min(coverage_values) if coverage_values else 1.0
        summary = {
            "main_conclusion_evidence_coverage_min": min_coverage,
            "evidence": evidence_totals,
            "missing_platforms": missing_platforms,
            "degraded_or_llm_degraded_tasks": degraded_tasks,
            "cross_platform_raw_interaction_summed_count": sum(
                r["template_checks"].get("cross_platform_raw_interaction_summed_count", 0)
                for r in report_results.values()
            ),
            "reuse_without_collection_all_ok": all(
                bool(item.get("corpus_task_points_to_source"))
                and bool(item.get("child_cache_key_empty"))
                and bool(item.get("attempts_copied_not_collected"))
                and bool(item.get("notes_match_source"))
                for item in record["reuse_verification"].values()
            ),
            "export_all_ok": all(
                all(
                    export.get("http_status") == 200 and export.get("bytes", 0) > 0
                    for export in r["exports"].values()
                )
                for r in report_results.values()
            ),
            "report_pages_all_ok": all(
                r["page_checks"]["http_status"] == 200
                and r["page_checks"]["has_template_report_body"]
                and r["page_checks"]["contains_template_name"]
                for r in report_results.values()
            ),
            "total_elapsed_s": round(time.time() - started, 1),
        }
        summary["passed"] = bool(
            min_coverage >= 1.0
            and evidence_totals["missing_original_id_count"] == 0
            and evidence_totals["quote_mismatch_count"] == 0
            and summary["cross_platform_raw_interaction_summed_count"] == 0
            and summary["reuse_without_collection_all_ok"]
            and summary["export_all_ok"]
            and summary["report_pages_all_ok"]
        )
        record["summary"] = summary

        # 移除临时 _doc 字段
        for task in record["task_roles"].values():
            task.pop("_doc", None)

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = output_dir / f"templates-poc-{stamp}.json"
    out_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print("POC 记录已写入：", out_path)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
