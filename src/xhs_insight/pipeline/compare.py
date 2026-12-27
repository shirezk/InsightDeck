"""跨报告痛点对比：按标题与描述语义重合度做确定性匹配。"""

from __future__ import annotations

import math
import re
from typing import Any

_HAN_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[a-zA-Z0-9]{2,}")
_STOP_TOKENS = {"用户", "问题", "痛点", "这个", "那个", "可以", "需要", "没有", "一个", "以及", "但是"}


def _tokens(text: str) -> set[str]:
    normalized = (text or "").lower()
    tokens: set[str] = set()
    for word in _WORD_RE.findall(normalized):
        tokens.add(word)
    for han_run in _HAN_RE.findall(normalized):
        if len(han_run) == 1:
            tokens.add(han_run)
            continue
        for index in range(len(han_run) - 1):
            tokens.add(han_run[index : index + 2])
    return {token for token in tokens if token and token not in _STOP_TOKENS}


def _cosine(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    overlap = len(left & right)
    if not overlap:
        return 0.0
    return overlap / math.sqrt(len(left) * len(right))


def pain_similarity(left: dict[str, Any], right: dict[str, Any]) -> float:
    """0-1 相似度，综合标题与描述，优先标题重合。"""
    lt = _tokens(str(left.get("title") or ""))
    rt = _tokens(str(right.get("title") or ""))
    ld = _tokens(f"{left.get('title') or ''} {left.get('description') or ''}")
    rd = _tokens(f"{right.get('title') or ''} {right.get('description') or ''}")
    title_score = _cosine(lt, rt)
    body_score = _cosine(ld, rd)
    return round(0.55 * title_score + 0.45 * body_score, 4)


def _point_view(point: dict[str, Any], side: str) -> dict[str, Any]:
    evidence = point.get("evidence") or []
    return {
        "title": str(point.get("title") or ""),
        "description": str(point.get("description") or ""),
        "rank": point.get("rank"),
        "opportunity_score": float(point.get("opportunity_score") or 0.0),
        "frequency": int(point.get("frequency") or 0),
        "intensity": int(point.get("intensity") or 0),
        "solution_gap": int(point.get("solution_gap") or 0),
        "evidence_count": len(evidence) if isinstance(evidence, list) else 0,
        "_side": side,
    }


def _strip_private(point: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in point.items() if not k.startswith("_")}


def compare_documents(
    left_doc: dict[str, Any],
    right_doc: dict[str, Any],
    *,
    left_meta: dict[str, Any] | None = None,
    right_meta: dict[str, Any] | None = None,
    threshold: float = 0.28,
) -> dict[str, Any]:
    """left 作为基线（较早），right 作为当前（较新），输出新增/消失/持续痛点。"""
    left_meta = left_meta or {}
    right_meta = right_meta or {}
    left_points = [_point_view(p, "left") for p in (left_doc.get("pain_points") or []) if isinstance(p, dict)]
    right_points = [
        _point_view(p, "right") for p in (right_doc.get("pain_points") or []) if isinstance(p, dict)
    ]

    candidates: list[tuple[float, int, int]] = []
    for li, lp in enumerate(left_points):
        for ri, rp in enumerate(right_points):
            score = pain_similarity(lp, rp)
            if score >= threshold:
                candidates.append((score, li, ri))
    candidates.sort(reverse=True)

    used_left: set[int] = set()
    used_right: set[int] = set()
    persistent: list[dict[str, Any]] = []
    for score, li, ri in candidates:
        if li in used_left or ri in used_right:
            continue
        used_left.add(li)
        used_right.add(ri)
        lp = left_points[li]
        rp = right_points[ri]
        score_delta = round(rp["opportunity_score"] - lp["opportunity_score"], 1)
        persistent.append(
            {
                "title": rp["title"],
                "previous_title": lp["title"],
                "similarity": score,
                "score_left": lp["opportunity_score"],
                "score_right": rp["opportunity_score"],
                "score_delta": score_delta,
                "frequency_left": lp["frequency"],
                "frequency_right": rp["frequency"],
                "frequency_delta": rp["frequency"] - lp["frequency"],
                "intensity_left": lp["intensity"],
                "intensity_right": rp["intensity"],
                "solution_gap_left": lp["solution_gap"],
                "solution_gap_right": rp["solution_gap"],
                "rank_left": lp["rank"],
                "rank_right": rp["rank"],
                "evidence_count": rp["evidence_count"],
            }
        )
    persistent.sort(key=lambda item: (-abs(item["score_delta"]), -item["score_right"]))

    new_points = [
        _strip_private(point) for index, point in enumerate(right_points) if index not in used_right
    ]
    removed_points = [
        _strip_private(point) for index, point in enumerate(left_points) if index not in used_left
    ]
    new_points.sort(key=lambda item: -item["opportunity_score"])
    removed_points.sort(key=lambda item: -item["opportunity_score"])

    return {
        "left": {
            "task_id": left_meta.get("task_id") or left_doc.get("task_id"),
            "keyword": left_meta.get("keyword") or left_doc.get("keyword"),
            "created_at": left_meta.get("created_at") or left_doc.get("generated_at"),
            "report_status": left_meta.get("report_status"),
            "prompt_version": left_doc.get("prompt_version") or "",
            "pain_points": len(left_points),
        },
        "right": {
            "task_id": right_meta.get("task_id") or right_doc.get("task_id"),
            "keyword": right_meta.get("keyword") or right_doc.get("keyword"),
            "created_at": right_meta.get("created_at") or right_doc.get("generated_at"),
            "report_status": right_meta.get("report_status"),
            "prompt_version": right_doc.get("prompt_version") or "",
            "pain_points": len(right_points),
        },
        "summary": {
            "new": len(new_points),
            "removed": len(removed_points),
            "persistent": len(persistent),
            "rising": sum(1 for item in persistent if item["score_delta"] > 0),
            "falling": sum(1 for item in persistent if item["score_delta"] < 0),
        },
        "new": new_points,
        "removed": removed_points,
        "persistent": persistent,
    }


def compare_report_tasks(repo: Any, left_task_id: str, right_task_id: str) -> dict[str, Any]:
    """从仓储读取两份报告与任务元信息并执行对比，参数非法时抛 ValueError。"""
    from ..utils import loads_json

    left_task = repo.get_task(left_task_id)
    right_task = repo.get_task(right_task_id)
    if left_task is None or right_task is None:
        raise ValueError("对比的任务不存在")
    left_report = repo.get_report(left_task_id)
    right_report = repo.get_report(right_task_id)
    if left_report is None or right_report is None:
        raise ValueError("对比的任务缺少报告")
    left_doc = loads_json(left_report["json"], {}) or {}
    right_doc = loads_json(right_report["json"], {}) or {}
    result = compare_documents(
        left_doc,
        right_doc,
        left_meta={
            "task_id": left_task["id"],
            "keyword": left_task["keyword"],
            "created_at": left_task.get("created_at"),
            "report_status": left_report.get("status"),
        },
        right_meta={
            "task_id": right_task["id"],
            "keyword": right_task["keyword"],
            "created_at": right_task.get("created_at"),
            "report_status": right_report.get("status"),
        },
    )
    return result


def list_report_keywords(repo: Any) -> list[dict[str, Any]]:
    """列出已有报告的关键词及报告数量（按最近报告排序）。"""
    rows = repo.list_report_tasks(limit=500)
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        keyword = str(row["keyword"])
        info = grouped.get(keyword)
        if info is None:
            grouped[keyword] = {
                "keyword": keyword,
                "reports": 1,
                "latest_task_id": row["id"],
                "latest_short_id": str(row["id"])[:8],
                "latest_report_created_at": row.get("report_created_at"),
            }
        else:
            info["reports"] += 1
    return list(grouped.values())


def build_trend_series(repo: Any, keyword: str, limit: int = 30) -> dict[str, Any]:
    """按时间正序汇总同一关键词多份报告的趋势与相邻对比摘要。"""
    from ..utils import loads_json

    rows = list(reversed(repo.list_report_tasks(keyword=keyword, limit=limit)))
    series: list[dict[str, Any]] = []
    previous: tuple[dict[str, Any], dict[str, Any]] | None = None
    for row in rows:
        report = repo.get_report(row["id"])
        if report is None:
            continue
        doc = loads_json(report["json"], {}) or {}
        entry: dict[str, Any] = {
            "task_id": row["id"],
            "short_id": str(row["id"])[:8],
            "keyword": row["keyword"],
            "report_created_at": row.get("report_created_at"),
            "created_at": row.get("created_at"),
            "report_status": row.get("report_status"),
            "quality_score": row.get("quality_score"),
            "pain_points": len(doc.get("pain_points") or []),
            "new": 0,
            "removed": 0,
            "persistent": 0,
            "rising": 0,
            "falling": 0,
            "previous_task_id": None,
            "new_titles": [],
            "removed_titles": [],
        }
        if previous is not None:
            prev_row, prev_doc = previous
            comparison = compare_documents(
                prev_doc,
                doc,
                left_meta={
                    "task_id": prev_row["id"],
                    "keyword": prev_row["keyword"],
                    "created_at": prev_row.get("created_at"),
                    "report_status": prev_row.get("report_status"),
                },
                right_meta={
                    "task_id": row["id"],
                    "keyword": row["keyword"],
                    "created_at": row.get("created_at"),
                    "report_status": row.get("report_status"),
                },
            )
            summary = comparison["summary"]
            entry.update(
                {
                    "previous_task_id": prev_row["id"],
                    "new": summary["new"],
                    "removed": summary["removed"],
                    "persistent": summary["persistent"],
                    "rising": summary["rising"],
                    "falling": summary["falling"],
                    "new_titles": [item["title"] for item in comparison["new"][:5]],
                    "removed_titles": [item["title"] for item in comparison["removed"][:5]],
                }
            )
        series.append(entry)
        previous = (row, doc)
    return {
        "keyword": keyword,
        "report_count": len(series),
        "points": series,
    }
