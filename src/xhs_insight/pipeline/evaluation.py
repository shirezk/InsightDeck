"""人工黄金集离线评估：按归一化标题与别名做确定性匹配，不调用 LLM。"""

from __future__ import annotations

import re
from typing import Any

# 归一化时去掉空白与中英文标点，避免“排队 / 等位”这类格式差异影响匹配
NORMALIZE_STRIP_RE = re.compile(
    r"[\s\u3000,，。.、;；:：!！?？\-—_/\\|()（）\[\]【】\"'“”‘’·~`<>《》]+"
)


def normalize_eval_text(text: Any) -> str:
    return NORMALIZE_STRIP_RE.sub("", str(text or "").lower())


def _term_matches(title: str, term: str) -> bool:
    if not title or not term:
        return False
    if title == term:
        return True
    if len(title) < 2 or len(term) < 2:
        return False
    return term in title or title in term


def evaluate_report_against_golden(
    pain_titles: list[str],
    golden_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """把一份报告的痛点标题与同一关键词的黄金集条目匹配。

    覆盖度 = 命中黄金条目数 / 黄金条目总数；
    精确度 = 命中黄金条目的报告痛点数 / 报告痛点总数。
    """
    titles = [str(title).strip() for title in pain_titles if str(title or "").strip()]
    prepared: list[tuple[dict[str, Any], list[str]]] = []
    for item in golden_items:
        terms: list[str] = []
        title_norm = normalize_eval_text(item.get("title"))
        if title_norm:
            terms.append(title_norm)
        for alias in item.get("aliases") or []:
            alias_norm = normalize_eval_text(alias)
            if alias_norm and alias_norm not in terms:
                terms.append(alias_norm)
        prepared.append((item, terms))

    matched_indexes: set[int] = set()
    matched_pain_titles: list[str] = []
    extra_pain_titles: list[str] = []
    for raw_title in titles:
        normalized = normalize_eval_text(raw_title)
        hit = False
        for index, (_, terms) in enumerate(prepared):
            if any(_term_matches(normalized, term) for term in terms):
                matched_indexes.add(index)
                hit = True
        if hit:
            matched_pain_titles.append(raw_title)
        else:
            extra_pain_titles.append(raw_title)

    golden_total = len(golden_items)
    matched_golden = [
        str(item.get("title") or "")
        for index, (item, _) in enumerate(prepared)
        if index in matched_indexes
    ]
    missed_golden = [
        str(item.get("title") or "")
        for index, (item, _) in enumerate(prepared)
        if index not in matched_indexes
    ]
    report_total = len(titles)
    report_matched = len(matched_pain_titles)
    return {
        "golden_total": golden_total,
        "golden_matched": len(matched_golden),
        "report_total": report_total,
        "report_matched": report_matched,
        "coverage_pct": round(100.0 * len(matched_golden) / golden_total, 1) if golden_total else 0.0,
        "precision_pct": round(100.0 * report_matched / report_total, 1) if report_total else 0.0,
        "matched_golden": matched_golden,
        "missed_golden": missed_golden,
        "matched_pain_titles": matched_pain_titles,
        "extra_pain_titles": extra_pain_titles,
    }


def summarize_evaluations(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按提示词版本汇总评估结果，便于做提示词回归对比。"""
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        version = str(row.get("prompt_version") or "未记录")
        entry = groups.setdefault(
            version,
            {
                "version": version,
                "report_count": 0,
                "coverage_sum": 0.0,
                "precision_sum": 0.0,
                "golden_matched": 0,
                "golden_total": 0,
            },
        )
        entry["report_count"] += 1
        entry["coverage_sum"] += float(row.get("coverage_pct") or 0)
        entry["precision_sum"] += float(row.get("precision_pct") or 0)
        entry["golden_matched"] += int(row.get("golden_matched") or 0)
        entry["golden_total"] += int(row.get("golden_total") or 0)
    summary: list[dict[str, Any]] = []
    for entry in groups.values():
        count = entry["report_count"]
        summary.append(
            {
                "version": entry["version"],
                "report_count": count,
                "avg_coverage_pct": round(entry["coverage_sum"] / count, 1) if count else 0.0,
                "avg_precision_pct": round(entry["precision_sum"] / count, 1) if count else 0.0,
                "golden_matched": entry["golden_matched"],
                "golden_total": entry["golden_total"],
            }
        )
    summary.sort(key=lambda item: item["version"], reverse=True)
    return summary
