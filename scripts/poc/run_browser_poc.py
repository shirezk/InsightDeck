# -*- coding: utf-8 -*-
r"""知乎 / 抖音本地浏览器源 POC 验证脚本（阶段 0 与 4.3）。

前提：本机 Web 服务已启动、对应数据源已在“数据源健康”页启用并完成浏览器窗口登录。
脚本通过本机 HTTP API 发起小样本 collect 任务，记录笔记数、评论数、质量分、
数据源尝试结果与错误码，并输出 JSON 记录；默认完成后删除临时任务。

遇到 AUTH_REQUIRED / CAPTCHA_REQUIRED / POLICY_BLOCKED 会立即停止剩余重复轮次，
避免继续访问平台。

用法示例：
    .\.venv\Scripts\python.exe scripts\poc\run_browser_poc.py --platform zhihu --keyword "人体工学椅"
    .\.venv\Scripts\python.exe scripts\poc\run_browser_poc.py --platform douyin --keyword "人体工学椅" --keep-task
    # 按方案 4.3 做两个长尾关键词各 3 次验收
    .\.venv\Scripts\python.exe scripts\poc\run_browser_poc.py --platform zhihu --keywords "人体工学椅,升降桌" --repeat 3
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

DEFAULT_API = "http://127.0.0.1:8000"
TERMINAL = {
    "collected",
    "needs_manual_input",
    "report_ready",
    "partial_report",
    "failed",
    "analyzed",
}
STOP_ERROR_TYPES = {"AUTH_REQUIRED", "CAPTCHA_REQUIRED", "POLICY_BLOCKED"}


def _api(client: httpx.Client, base: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
    return client.request(method, f"{base}{path}", timeout=kwargs.pop("timeout", 30.0), **kwargs)


def _source_status(client: httpx.Client, base: str, platform: str, source_id: str) -> dict[str, Any]:
    response = _api(client, base, "GET", "/api/health/login-status", params={"refresh": 1}, timeout=60.0)
    response.raise_for_status()
    rows = response.json().get("sources", [])
    for row in rows:
        if row.get("source_id") == source_id or row.get("platform") == platform and row.get("type") != "manual":
            return row
    return {}


def _wait_task(client: httpx.Client, base: str, task_id: str, timeout_s: float) -> dict[str, Any]:
    deadline = time.time() + timeout_s
    last: dict[str, Any] = {}
    while time.time() < deadline:
        response = _api(client, base, "GET", f"/api/tasks/{task_id}")
        response.raise_for_status()
        last = response.json()
        status = str((last.get("task") or {}).get("status") or "")
        if status in TERMINAL:
            return last
        time.sleep(1.5)
    return last


def _collect_issues(
    status: str,
    notes_count: int,
    comments_count: int,
    max_notes: int,
    max_total_comments: int,
    attempts: list[dict[str, Any]],
    error_summary: str = "",
) -> list[str]:
    issues: list[str] = []
    if status != "collected":
        detail = f"（{error_summary}）" if error_summary else ""
        issues.append(f"任务终态不是 collected：{status}{detail}")
    if notes_count < min(10, max_notes):
        issues.append(f"有效笔记数 {notes_count} 少于预期 {min(10, max_notes)}")
    if comments_count <= 0 and max_total_comments > 0:
        issues.append("未获取到评论")
    for attempt in attempts:
        if attempt.get("outcome") != "success":
            issues.append(
                f"{attempt.get('source_id')} 尝试结果 {attempt.get('outcome')}："
                f"{attempt.get('error_type') or ''} {attempt.get('error_detail') or ''}".strip()
            )
    return issues


def _run_once(
    client: httpx.Client,
    base: str,
    args: argparse.Namespace,
    platform: str,
    keyword: str,
    run_index: int,
) -> dict[str, Any]:
    payload = {
        "keyword": keyword,
        "platforms": [platform],
        "demo": False,
        "mode": "collect",
        "max_notes": max(1, min(args.max_notes, 100)),
        "max_comments_per_note": max(0, min(args.comments_per_note, 100)),
        "max_total_comments": max(0, min(args.max_total_comments, 2000)),
        "refresh": True,
    }
    started = time.time()
    created = _api(client, base, "POST", "/api/tasks", json=payload)
    if created.status_code >= 400:
        return {
            "keyword": keyword,
            "run": run_index,
            "request": payload,
            "status": "create_failed",
            "issues": [f"创建任务失败：{created.status_code} {created.text[:300]}"],
            "elapsed_s": round(time.time() - started, 1),
        }
    task_id = str((created.json() or {}).get("task_id") or "")
    if not task_id:
        return {
            "keyword": keyword,
            "run": run_index,
            "request": payload,
            "status": "create_failed",
            "issues": [f"创建任务响应缺少 task_id：{created.text[:300]}"],
            "elapsed_s": round(time.time() - started, 1),
        }
    print(f"[{platform}] {keyword} #{run_index} 临时任务：{task_id}")
    result = _wait_task(client, base, task_id, args.timeout_s)
    task = result.get("task") or {}
    attempts = result.get("attempts") or []
    platform_stats = result.get("platform_stats") or task.get("platform_stats") or []
    elapsed_s = round(time.time() - started, 1)
    status = str(task.get("status") or "unknown")
    notes_count = int(task.get("notes_count") or 0)
    comments_count = int(task.get("comments_count") or 0)
    quality_score = task.get("quality_score")
    issues = _collect_issues(
        status,
        notes_count,
        comments_count,
        payload["max_notes"],
        payload["max_total_comments"],
        attempts,
        str(task.get("error_summary") or ""),
    )
    deleted: bool | None = None
    if not args.keep_task:
        deleted_resp = _api(client, base, "DELETE", f"/api/tasks/{task_id}")
        deleted = deleted_resp.status_code < 400
        print(
            f"临时任务已清理：{deleted_resp.status_code}"
            if deleted
            else f"删除任务失败：{deleted_resp.status_code}"
        )
    else:
        print(f"已保留任务：{base}/tasks/{task_id}")
    return {
        "keyword": keyword,
        "run": run_index,
        "request": payload,
        "task_id": task_id,
        "status": status,
        "notes_count": notes_count,
        "comments_count": comments_count,
        "quality_score": quality_score,
        "elapsed_s": elapsed_s,
        "platform_stats": platform_stats,
        "attempts": attempts,
        "issues": issues,
        "deleted": deleted,
    }


def _should_stop(run: dict[str, Any]) -> str:
    if run.get("status") == "create_failed":
        return "CREATE_FAILED"
    for attempt in run.get("attempts") or []:
        error_type = str(attempt.get("error_type") or "").upper()
        if error_type in STOP_ERROR_TYPES:
            return error_type
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="知乎/抖音本地浏览器源 POC 验证")
    parser.add_argument("--platform", choices=["zhihu", "douyin"], required=True)
    parser.add_argument("--keyword", default="人体工学椅")
    parser.add_argument("--keywords", default="", help="逗号分隔的多个关键词；提供时覆盖 --keyword")
    parser.add_argument("--repeat", type=int, default=1, help="每个关键词运行次数（4.3 验收设为 3）")
    parser.add_argument("--max-notes", type=int, default=10)
    parser.add_argument("--comments-per-note", type=int, default=5)
    parser.add_argument("--max-total-comments", type=int, default=50)
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--timeout-s", type=float, default=420.0)
    parser.add_argument("--keep-task", action="store_true", help="验证完成后保留任务（默认删除）")
    parser.add_argument("--output-dir", default="data/poc_records")
    args = parser.parse_args()

    keywords = [item.strip() for item in (args.keywords or "").split(",") if item.strip()] or [args.keyword]
    repeat = max(1, int(args.repeat))
    base = args.api.rstrip("/")
    source_id = f"{args.platform}_free"
    started_at = datetime.now().astimezone()
    started = time.time()

    with httpx.Client(trust_env=False) as client:
        try:
            health = _api(client, base, "GET", "/healthz")
            health.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            print(f"无法连接本机服务 {base}: {exc}", file=sys.stderr)
            return 2

        source = _source_status(client, base, args.platform, source_id)
        print(f"数据源状态：{source.get('source_id') or source_id} -> {source.get('status')} / {source.get('label')}")
        detail = str(source.get("detail") or "")
        if detail:
            print(f"详情：{detail}")
        if source.get("status") != "ok":
            print(
                "请先打开健康页启用该数据源并点击“扫码登录”在浏览器窗口内完成登录，再运行本脚本。",
                file=sys.stderr,
            )
            return 2

        runs: list[dict[str, Any]] = []
        aborted_reason = ""
        for keyword in keywords:
            for run_index in range(1, repeat + 1):
                run = _run_once(client, base, args, args.platform, keyword, run_index)
                runs.append(run)
                stop_reason = _should_stop(run)
                if stop_reason:
                    aborted_reason = f"{keyword} #{run_index} 触发 {stop_reason}，已停止剩余轮次"
                    break
            if aborted_reason:
                break

        elapsed_s = round(time.time() - started, 1)
        error_codes = sorted(
            {
                str(attempt.get("error_type") or "")
                for run in runs
                for attempt in run.get("attempts") or []
                if attempt.get("error_type")
            }
        )
        captcha_events = sum(
            1
            for run in runs
            for attempt in run.get("attempts") or []
            if str(attempt.get("error_type") or "").upper() == "CAPTCHA_REQUIRED"
        )
        failed_runs = sum(1 for run in runs if run.get("issues"))
        summary = {
            "total_runs": len(runs),
            "passed_runs": len(runs) - failed_runs,
            "failed_runs": failed_runs,
            "captcha_events": captcha_events,
            "error_codes": error_codes,
            "aborted_reason": aborted_reason,
            "total_elapsed_s": elapsed_s,
        }
        record = {
            "checked_at": started_at.isoformat(timespec="seconds"),
            "platform": args.platform,
            "source_id": source_id,
            "api": base,
            "source_status_before": source,
            "keywords": keywords,
            "repeat": repeat,
            "request_defaults": {
                "max_notes": args.max_notes,
                "comments_per_note": args.comments_per_note,
                "max_total_comments": args.max_total_comments,
            },
            "runs": runs,
            "summary": summary,
            "note": "登录保持需重启服务后再次运行本脚本，健康状态仍返回 ok 即通过。",
        }

        output_dir = Path(args.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        out_path = output_dir / f"{args.platform}-poc-{started_at.strftime('%Y%m%d-%H%M%S')}.json"
        out_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

        print("--- POC 汇总 ---")
        print(json.dumps({**summary, "runs": [
            {
                "keyword": run.get("keyword"),
                "run": run.get("run"),
                "status": run.get("status"),
                "notes_count": run.get("notes_count"),
                "comments_count": run.get("comments_count"),
                "quality_score": run.get("quality_score"),
                "elapsed_s": run.get("elapsed_s"),
                "issues": run.get("issues"),
            }
            for run in runs
        ], "record": str(out_path)}, ensure_ascii=False, indent=2))
        return 0 if failed_runs == 0 and not aborted_reason else 1


if __name__ == "__main__":
    raise SystemExit(main())
