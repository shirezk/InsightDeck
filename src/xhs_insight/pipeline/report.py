"""报告组装、数字护栏、Markdown 渲染与文件写出（F-25、PRD 8.5）。"""

from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from ..config import Settings
from ..models import (
    Opportunity,
    PainPoint,
    ReportDocument,
    ReportLLMInfo,
    ReportStats,
    ReportStatus,
    ReportWriterResult,
    TemplatePayload,
    platform_label,
)
from .planner import build_analysis_plan_summary

ARABIC_DIGIT_RE = re.compile(r"[0-9０-９]")

FALLBACK_LABELS = {
    "NONE": "未降级",
    "PRIMARY_FAILED": "最高优先级数据源失败，使用备用源",
    "QUALITY_INSUFFICIENT": "多源合并后样本仍未达到质量门槛",
    "DEADLINE_REACHED": "采集总预算耗尽，提前结束采集",
    "MANUAL_IMPORT": "使用了人工导入数据",
    "ALL_SOURCES_FAILED": "所有自动源失败，转人工导入",
    "SINGLE_SOURCE_FAILED": "指定单源策略失败",
}

WILLINGNESS_LABELS = {
    "none": "无明显信号",
    "weak": "弱",
    "medium": "中",
    "strong": "强",
}

OUTCOME_LABELS = {
    "success": "成功",
    "partial": "部分有效",
    "failed": "失败",
    "skipped_breaker_open": "跳过（熔断）",
    "skipped_local_rate_limit": "跳过（本地限流）",
    "skipped_deadline": "跳过（超出预算）",
}


def has_arabic_digit(text: str | None) -> bool:
    return bool(ARABIC_DIGIT_RE.search(text or ""))


def compose_limitations(
    *,
    task: dict[str, Any],
    stats: ReportStats,
    demo_mode: bool,
    llm_degraded: bool,
    writer_failed: bool,
    budget_truncated: bool = False,
    failure_reason: str | None = None,
    platform_stats: list[dict[str, Any]] | None = None,
) -> list[str]:
    usage = build_corpus_usage(task, stats)
    if usage.get("recorded"):
        limits: list[str] = [
            f"本次采集 {stats.notes} 篇笔记与 {stats.comments} 条评论；"
            f"实际进入分析语料 {usage['analyzed_notes']} 篇笔记与 {usage['analyzed_comments']} 条评论，"
            "结论仅基于进入分析的样本，不代表全平台用户观点。"
        ]
    else:
        limits = [
            f"仅基于本次采集的 {stats.notes} 篇笔记与 {stats.comments} 条评论，不代表全平台用户观点。"
        ]
    if task.get("degraded"):
        reason = FALLBACK_LABELS.get(
            str(task.get("fallback_reason") or ""), str(task.get("fallback_reason") or "未知")
        )
        limits.append(
            f"本次采集发生了降级（{reason}），实际使用来源：{task.get('source_used') or '无'}。"
        )
    source_used = str(task.get("source_used") or "")
    if "manual_import" in source_used:
        limits.append("样本包含人工导入的数据，覆盖范围由导入内容决定。")
    if platform_stats and len(platform_stats) > 1:
        limits.append(
            "本次样本来自多个平台，各平台用户结构与互动指标语义不同，频次与机会分只做样本内比较，不能直接横向等同。"
        )
    for item in platform_stats or []:
        status = str(item.get("status") or "")
        if status != "ok":
            label = item.get("label") or platform_label(str(item.get("platform") or ""))
            note = "未获得有效样本" if status == "failed" else "样本未达到该平台质量门槛"
            detail = item.get("error")
            suffix = f"（{detail}）" if detail else ""
            limits.append(f"平台「{label}」本次采集降级：{note}{suffix}。")
    if stats.quality_score < 60:
        limits.append("样本质量分低于及格线，结论仅供参考，建议补充样本后重新分析。")
    if stats.stale or task.get("stale"):
        limits.append("样本中近期内容占比较低，可能存在时间陈旧问题。")
    if stats.truncated or budget_truncated:
        limits.append(
            "语料受分块上限、单块 token 预算或单篇笔记评论上限限制被截断，"
            "部分采集样本未进入分析；实际纳入数量见样本说明。"
        )
    if demo_mode:
        limits.append(
            "演示模式：数据来自本地合成的样例数据，分析由本地规则分析器生成，仅用于功能演示，不代表真实平台调研结论。"
        )
    if failure_reason:
        limits.append(f"模型分析未完成：{failure_reason}。以下仅展示采集统计、来源记录与匿名原文摘录。")
    elif llm_degraded or writer_failed:
        limits.append("分析阶段存在降级（部分语料块跳过、模型切换或输出校验回退），结论完整性可能受影响。")
    return limits


def build_platform_breakdown(pain_points: list[PainPoint]) -> list[dict[str, Any]]:
    """按证据来源平台统计每个痛点，用于报告中的平台分布展示。"""
    rows: list[dict[str, Any]] = []
    for point in pain_points:
        counts: dict[str, int] = {}
        for ev in point.evidence:
            platform = (ev.platform or "xiaohongshu").strip().lower()
            counts[platform] = counts.get(platform, 0) + 1
        rows.append(
            {
                "rank": point.rank,
                "title": point.title,
                "platforms": counts,
            }
        )
    return rows


def _normalize_label(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _normalize_platform_counts(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    counts: dict[str, int] = {}
    for key, value in raw.items():
        platform = str(key or "").strip().lower()
        if not platform:
            continue
        try:
            count = int(value)
        except (TypeError, ValueError):
            continue
        if count > 0:
            counts[platform] = counts.get(platform, 0) + count
    return counts


def _build_platform_matrix_from_rows(
    rows: list[dict[str, Any]],
    platform_stats: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    platform_names: list[str] = []
    for stat in platform_stats or []:
        platform = str(stat.get("platform") or "").strip().lower()
        if platform and platform not in platform_names:
            platform_names.append(platform)
    for row in rows:
        for platform in row.get("declared_platforms") or []:
            key = str(platform or "").strip().lower()
            if key and key not in platform_names:
                platform_names.append(key)
        for platform in row.get("platforms") or {}:
            key = str(platform or "").strip().lower()
            if key and key not in platform_names:
                platform_names.append(key)
    multi_platform = len(platform_names) > 1
    matrix: list[dict[str, Any]] = []
    consensus: list[dict[str, Any]] = []
    specific: list[dict[str, Any]] = []
    for row_data in rows:
        counts = {
            str(key).strip().lower(): int(value)
            for key, value in (row_data.get("platforms") or {}).items()
            if str(key).strip() and int(value or 0) > 0
        }
        total = sum(counts.values())
        used = [platform for platform in platform_names if counts.get(platform, 0) > 0]
        for platform in counts:
            if platform not in platform_names and platform not in used:
                used.append(platform)
        if multi_platform:
            scope = "consensus" if len(used) >= 2 else "platform_specific"
        else:
            scope = "single_platform"
        shares = {
            platform: round(counts.get(platform, 0) / total, 3) if total else 0.0
            for platform in used
        }
        ranked = sorted(
            used,
            key=lambda platform: (
                -counts.get(platform, 0),
                platform_names.index(platform) if platform in platform_names else len(platform_names),
                platform,
            ),
        )
        if not used:
            interpretation = "暂无平台证据"
        elif len(used) == 1:
            interpretation = f"仅在{platform_label(used[0])}出现（{counts.get(used[0], 0)} 条证据）"
        elif len(ranked) >= 2 and counts.get(ranked[0], 0) == counts.get(ranked[1], 0):
            tied = [platform for platform in ranked if counts.get(platform, 0) == counts.get(ranked[0], 0)]
            interpretation = (
                "跨平台分布均衡："
                + "、".join(f"{platform_label(platform)}各 {counts.get(platform, 0)} 条" for platform in tied)
            )
        else:
            top = ranked[0]
            top_share = counts.get(top, 0) / total if total else 0.0
            if top_share >= 0.65:
                others = "、".join(
                    f"{platform_label(platform)} {counts.get(platform, 0)} 条"
                    for platform in ranked[1:]
                )
                interpretation = (
                    f"证据主要集中于{platform_label(top)}（{round(top_share * 100)}%），"
                    + (f"{others}讨论较少" if others else "其他平台暂未出现")
                )
            else:
                parts = "、".join(
                    f"{platform_label(platform)} {round(counts.get(platform, 0) / total * 100)}%"
                    for platform in ranked
                )
                interpretation = f"多平台均有讨论：{parts}，{platform_label(top)}略高"
        intensity = row_data.get("intensity") or 0
        if intensity:
            interpretation += f"；整体痛感强度 {intensity}/5"
        rank = row_data.get("rank")
        title = row_data.get("title") or ""
        row = {
            "rank": rank,
            "title": title,
            "platform_counts": {platform: counts.get(platform, 0) for platform in platform_names},
            "platform_shares": shares,
            "platforms": used,
            "scope": scope,
            "dominant_platform": ranked[0] if ranked else "",
            "platform_interpretation": interpretation,
        }
        matrix.append(row)
        if scope == "consensus":
            consensus.append({"rank": rank, "title": title, "platforms": used})
        elif scope == "platform_specific":
            specific.append(
                {
                    "rank": rank,
                    "title": title,
                    "platform": used[0] if used else "",
                }
            )
    summary = {
        "platforms": platform_names,
        "multi_platform": multi_platform,
        "consensus": consensus,
        "platform_specific": specific,
        "consensus_count": len(consensus),
        "platform_specific_count": len(specific),
    }
    return matrix, summary


def build_platform_matrix(
    pain_points: list[PainPoint],
    platform_stats: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """生成痛点 × 平台差异矩阵与跨平台摘要（共识痛点 / 平台特有痛点）。"""
    rows: list[dict[str, Any]] = []
    for point in pain_points:
        counts: dict[str, int] = {}
        for ev in point.evidence:
            platform = (ev.platform or "xiaohongshu").strip().lower()
            counts[platform] = counts.get(platform, 0) + 1
        if not counts and point.platform_distribution:
            counts = {
                str(k).strip().lower(): int(v)
                for k, v in point.platform_distribution.items()
                if v
            }
        rows.append(
            {
                "rank": point.rank,
                "title": point.title,
                "platforms": counts,
                "declared_platforms": [
                    str(k).strip().lower() for k in (point.platform_distribution or {})
                ],
                "intensity": point.intensity,
            }
        )
    return _build_platform_matrix_from_rows(rows, platform_stats)


TEMPLATE_PLATFORM_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "reputation": ("summary_topics",),
    "pitfall": ("pitfalls",),
    "recommendation": ("top_picks",),
    "voc": ("must_have", "nice_to_have", "small_needs", "complaints"),
    "category_landscape": ("brands",),
    "faq": ("pre_purchase", "usage", "after_sales", "objections"),
    "persona_journey": ("personas",),
    "content_insight": ("angles",),
}


def build_template_platform_matrix(
    template_payload: Any,
    platform_stats: list[dict[str, Any]] | None = None,
    *,
    template_id: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """基于模板主条目生成平台差异矩阵；仅选取具有平台分布的主题条目。"""
    section_keys = TEMPLATE_PLATFORM_SECTION_KEYS.get(str(template_id or ""), ())
    if not section_keys:
        return [], {
            "platforms": [],
            "multi_platform": False,
            "consensus": [],
            "platform_specific": [],
            "consensus_count": 0,
            "platform_specific_count": 0,
        }
    sections = getattr(template_payload, "sections", None)
    if sections is None and isinstance(template_payload, dict):
        sections = template_payload.get("sections")
    section_map: dict[str, dict[str, Any]] = {}
    for section in sections or []:
        if hasattr(section, "model_dump"):
            section = section.model_dump(mode="json")
        if isinstance(section, dict):
            key = str(section.get("key") or "")
            if key and key not in section_map:
                section_map[key] = section
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for section_key in section_keys:
        section = section_map.get(section_key)
        if not section:
            continue
        for item in section.get("items") or []:
            if hasattr(item, "model_dump"):
                item = item.model_dump(mode="json")
            if not isinstance(item, dict):
                continue
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            counts = _normalize_platform_counts(payload.get("platform_distribution"))
            if not counts:
                continue
            title = str(item.get("title") or "").strip()
            dimension = str(payload.get("dimension") or "").strip()
            topic = str(payload.get("topic") or "").strip()
            if dimension and topic and _normalize_label(topic) != _normalize_label(dimension):
                if not title or _normalize_label(title) == _normalize_label(dimension):
                    title = f"{dimension}：{topic}"
            if not title:
                title = topic or str(item.get("category") or "").strip() or f"主题 {len(rows) + 1}"
            dedupe_key = str(item.get("item_key") or _normalize_label(title))
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            rows.append(
                {
                    "rank": len(rows) + 1,
                    "title": title,
                    "platforms": counts,
                    "declared_platforms": list(counts.keys()),
                }
            )
    return _build_platform_matrix_from_rows(rows, platform_stats)


def template_opportunities(keyword: str, pain_points: list[PainPoint]) -> list[Opportunity]:
    if not pain_points:
        return []

    def pick(index: int) -> PainPoint:
        return pain_points[min(index, len(pain_points) - 1)]

    p1, p2, p3 = pick(0), pick(1), pick(2)
    return [
        Opportunity(
            title=f"《{keyword}避坑实操指南》",
            target_persona=p1.persona or "第一次尝试的用户",
            rationale=f"对应机会分靠前的痛点「{p1.title}」，抱怨集中且证据充分。",
            content_angle="按场景整理规则、价格与真实流程，做成可直接收藏的对照清单",
            pain_ranks=[p1.rank],
        ),
        Opportunity(
            title=f"{keyword}方案对比与选择清单",
            target_persona=p2.persona or "正在比较方案的用户",
            rationale=f"承接痛点「{p2.title}」，帮助用户降低选择成本。",
            content_angle="把常见替代方案按价格、门槛与风险做横向对比",
            pain_ranks=[p2.rank],
        ),
        Opportunity(
            title=f"第一次做{keyword}前要弄明白的事",
            target_persona=p3.persona or "新手用户",
            rationale=f"围绕痛点「{p3.title}」，覆盖新手最容易被忽略的环节。",
            content_angle="用新手视角讲清流程、材料与常见踩坑点",
            pain_ranks=[p3.rank],
        ),
    ]


def apply_writer_output(
    result: ReportWriterResult | None, keyword: str, pain_points: list[PainPoint]
) -> tuple[str, dict[int, str], list[Opportunity], bool]:
    """应用数字护栏与数量约束；返回 (summary, 描述覆盖, 机会建议, writer_ok)。"""
    valid_ranks = {p.rank for p in pain_points}
    fallback_summary = (
        "以下按机会分从高到低整理本次样本中反复出现的痛点与匿名证据，供进一步验证与选题参考。"
    )
    if result is None:
        return fallback_summary, {}, template_opportunities(keyword, pain_points), False

    summary = (result.summary or "").strip()
    if len(summary) < 8 or has_arabic_digit(summary):
        summary = fallback_summary

    overrides: dict[int, str] = {}
    for rp in result.pain_points:
        if not (0 <= rp.cluster_index < len(pain_points)):
            continue
        description = (rp.description or "").strip()
        if not description or has_arabic_digit(description):
            continue
        target = pain_points[rp.cluster_index]
        overrides[target.rank] = description

    opportunities: list[Opportunity] = []
    valid_opps = len(result.opportunities) == 3
    for opp in result.opportunities:
        texts = [opp.title, opp.target_persona, opp.rationale, opp.content_angle]
        if (
            not (opp.title or "").strip()
            or any(has_arabic_digit(t) for t in texts)
            or not opp.pain_ranks
            or any(r not in valid_ranks for r in opp.pain_ranks)
        ):
            valid_opps = False
            break
        opportunities.append(
            Opportunity(
                title=opp.title.strip(),
                target_persona=opp.target_persona.strip(),
                rationale=opp.rationale.strip(),
                content_angle=opp.content_angle.strip(),
                pain_ranks=sorted(set(opp.pain_ranks)),
            )
        )
    writer_ok = valid_opps and len(opportunities) == 3
    if not writer_ok:
        opportunities = template_opportunities(keyword, pain_points)
    return summary, overrides, opportunities, writer_ok


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def build_corpus_usage(
    task: dict[str, Any],
    stats: ReportStats | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """汇总采集总量与实际进入分析语料的笔记/评论数量及覆盖率。"""
    collected_notes = int(task.get("notes_count") or 0)
    collected_comments = int(task.get("comments_count") or 0)
    analyzed_notes = _optional_int(task.get("analysis_notes_used"))
    analyzed_comments = _optional_int(task.get("analysis_comments_used"))
    recorded = analyzed_notes is not None and analyzed_comments is not None
    if isinstance(stats, ReportStats):
        truncated = bool(stats.truncated or task.get("truncated"))
    elif isinstance(stats, dict):
        truncated = bool(stats.get("truncated") or task.get("truncated"))
    else:
        truncated = bool(task.get("truncated"))

    def _pct(used: int, total: int) -> float | None:
        if total <= 0:
            return 0.0 if used <= 0 else None
        return round(used / total * 100, 1)

    notes_used_value = int(analyzed_notes or 0)
    comments_used_value = int(analyzed_comments or 0)
    return {
        "recorded": recorded,
        "collected_notes": collected_notes,
        "collected_comments": collected_comments,
        "analyzed_notes": notes_used_value,
        "analyzed_comments": comments_used_value,
        "note_coverage_pct": _pct(notes_used_value, collected_notes) if recorded else None,
        "comment_coverage_pct": _pct(comments_used_value, collected_comments) if recorded else None,
        "chunks": int(_optional_int(task.get("analysis_chunks")) or 0),
        "chunk_limit": int(_optional_int(task.get("analysis_chunk_limit")) or 0),
        "chunk_token_budget": int(_optional_int(task.get("analysis_chunk_token_budget")) or 0),
        "truncated": truncated,
    }


def format_corpus_usage_text(usage: Any) -> str:
    if not isinstance(usage, dict):
        usage = {}
    if not usage.get("recorded"):
        return "旧版本报告未记录实际进入分析的笔记/评论数"
    notes_pct = usage.get("note_coverage_pct")
    comments_pct = usage.get("comment_coverage_pct")
    text = (
        f"{usage.get('analyzed_notes', 0)}/{usage.get('collected_notes', 0)} 篇笔记"
        f"（{notes_pct if notes_pct is not None else '—'}%）、"
        f"{usage.get('analyzed_comments', 0)}/{usage.get('collected_comments', 0)} 条评论"
        f"（{comments_pct if comments_pct is not None else '—'}%）"
    )
    chunks = usage.get("chunks")
    if chunks:
        text += f"；实际分块 {chunks} 块"
        if usage.get("chunk_limit"):
            text += f" / 上限 {usage.get('chunk_limit')} 块"
        if usage.get("chunk_token_budget"):
            text += f"，单块 token 预算 {usage.get('chunk_token_budget')}"
    if usage.get("truncated"):
        text += "；存在语料截断"
    return text


def analysis_plan_markdown_rows(plan: Any) -> list[tuple[str, str]]:
    if not isinstance(plan, dict) or not plan:
        return []
    actual = plan.get("actual") if isinstance(plan.get("actual"), dict) else {}
    mode_label = f"{plan.get('label') or plan.get('mode') or '—'}（{plan.get('mode') or '—'}）"
    chunk_text = (
        f"计划 {plan.get('chunks', 0)} 块 / 预计 {plan.get('calls', 0)} 次调用；"
        f"实际 {actual.get('chunks', 0)} 块 / {actual.get('calls', 0)} 次调用"
    )
    if plan.get("truncated"):
        chunk_text += "（计划存在截断）"
    if plan.get("pricing_configured"):
        period_label = "空闲时段" if plan.get("pricing_period") == "off_peak" else "高峰时段"
        cur = plan.get("currency", "CNY")
        extra = ""
        if plan.get("off_peak_cost") is not None:
            extra += f"；空闲时段约 {cur} {plan.get('off_peak_cost')}"
        if plan.get("worst_case_cost") is not None:
            extra += f"；全未命中上限 {cur} {plan.get('worst_case_cost')}"
        cache_text = ""
        if actual.get("cache_hit_tokens") or actual.get("cache_miss_tokens"):
            cache_text = (
                f"（实际缓存命中 {actual.get('cache_hit_tokens', 0)} / "
                f"未命中 {actual.get('cache_miss_tokens', 0)} token）"
            )
        cost_text = (
            f"当前{period_label}预计 {cur} {plan.get('estimated_cost')}{extra}；"
            f"实际约 {cur} {actual.get('cost_estimate', 0)}{cache_text}"
        )
    else:
        cost_text = (
            f"未配置模型单价，仅统计 token：预计输入 {plan.get('input_tokens', 0)} / "
            f"输出 {plan.get('output_tokens', 0)}；实际输入 {actual.get('prompt_tokens', 0)} / "
            f"输出 {actual.get('completion_tokens', 0)}"
        )
    return [("分析方案", mode_label), ("分块与调用", chunk_text), ("费用估算", cost_text)]


def build_document(
    *,
    task: dict[str, Any],
    status: ReportStatus,
    pain_points: list[PainPoint],
    opportunities: list[Opportunity],
    summary: str,
    stats: ReportStats,
    attempts: list[dict[str, Any]],
    limitations: list[str],
    llm: ReportLLMInfo,
    generated_at: str,
    excerpts: list[dict[str, str]] | None = None,
    platform_stats: list[dict[str, Any]] | None = None,
    platform_breakdown: list[dict[str, Any]] | None = None,
    platform_matrix: list[dict[str, Any]] | None = None,
    cross_platform_summary: dict[str, Any] | None = None,
    prompt_version: str = "",
    template_id: str = "pain_point",
    template_name: str = "痛点与机会报告",
    template_version: str = "1.0",
    template_params: dict[str, Any] | None = None,
    template_payload: TemplatePayload | None = None,
    schema_version: str | None = None,
) -> ReportDocument:
    sources_tried = [
        {
            "source_id": item.get("source_id"),
            "platform": item.get("platform") or "",
            "outcome": item.get("outcome"),
            "error_type": item.get("error_type"),
            "notes_valid": int(item.get("notes_valid") or 0),
            "comments_valid": int(item.get("comments_valid") or 0),
            "latency_ms": item.get("latency_ms"),
        }
        for item in attempts
    ]
    if platform_matrix is None or cross_platform_summary is None:
        computed_matrix, computed_summary = build_platform_matrix(
            pain_points, platform_stats or []
        )
        if platform_matrix is None:
            platform_matrix = computed_matrix
        if cross_platform_summary is None:
            cross_platform_summary = computed_summary
    resolved_template_id = (template_id or "pain_point").strip() or "pain_point"
    if resolved_template_id != "pain_point" and template_payload is not None:
        template_matrix, template_summary = build_template_platform_matrix(
            template_payload, platform_stats or [], template_id=resolved_template_id
        )
        platform_matrix = template_matrix
        cross_platform_summary = template_summary
    if resolved_template_id != "pain_point" and template_name in ("", "痛点与机会报告"):
        from ..analysis_templates import default_registry

        definition = default_registry().get(resolved_template_id)
        if definition is not None:
            template_name = definition.name
            if not template_version or template_version == "1.0":
                template_version = definition.version
    if schema_version is None:
        # 旧痛点报告保持 1.1 结构；其他模板使用通用 1.2 结构
        schema_version = "1.1" if resolved_template_id == "pain_point" else "1.2"
    document = ReportDocument(
        schema_version=schema_version,
        report_id=str(uuid.uuid4()),
        task_id=task["id"],
        template_id=resolved_template_id,
        template_name=template_name or "痛点与机会报告",
        template_version=template_version or "1.0",
        template_params=dict(template_params or {}),
        keyword=task["keyword"],
        generated_at=generated_at,
        status=status,
        degraded=bool(task.get("degraded")),
        fallback_reason=str(task.get("fallback_reason") or "NONE"),
        source_used=str(task.get("source_used") or ""),
        sources_tried=sources_tried,
        platform_stats=platform_stats or [],
        platform_breakdown=platform_breakdown or build_platform_breakdown(pain_points),
        platform_matrix=platform_matrix or [],
        cross_platform_summary=cross_platform_summary or {},
        corpus_usage=build_corpus_usage(task, stats),
        analysis_plan=build_analysis_plan_summary(task, llm),
        stats=stats,
        summary=summary,
        excerpts=excerpts or [],
        pain_points=pain_points,
        opportunities=opportunities,
        template_payload=template_payload or TemplatePayload(),
        limitations=limitations,
        llm=llm,
        prompt_version=prompt_version,
    )
    if isinstance(template_payload, TemplatePayload):
        ai_info = (template_payload.metrics or {}).get("ai_generation")
        if isinstance(ai_info, dict):
            document.ai_generation = dict(ai_info)
    return document


def _cell(value: Any) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")


def _format_duration_ms(ms: Any) -> str:
    """把毫秒数统一显示为秒，供 Markdown/导出报告复用。"""
    if ms is None or ms == "":
        return "—"
    try:
        value = max(0, int(ms))
    except (TypeError, ValueError):
        return "—"
    seconds = value / 1000
    if seconds < 60:
        text = f"{seconds:.2f}".rstrip("0").rstrip(".")
        return f"{text} 秒"
    minutes, rem = divmod(int(round(seconds)), 60)
    return f"{minutes} 分 {rem} 秒"


def _doc_to_dict(doc: Any) -> dict[str, Any]:
    if isinstance(doc, dict):
        return dict(doc)
    if hasattr(doc, "model_dump"):
        return doc.model_dump(mode="json")
    return {}


def _template_id_of(doc: Any) -> str:
    if isinstance(doc, dict):
        value = doc.get("template_id")
    else:
        value = getattr(doc, "template_id", None)
    return str(value or "pain_point").strip() or "pain_point"


def _template_defaults(template_id: str) -> tuple[str, str]:
    from ..analysis_templates import default_registry

    definition = default_registry().get(template_id)
    if definition is not None:
        return definition.name, definition.version
    if template_id == "pain_point":
        return "痛点与机会报告", "1.0"
    return template_id, "1.0"


def _corpus_coverage_limitation(usage: dict[str, Any]) -> str:
    return (
        f"本次采集 {usage.get('collected_notes', 0)} 篇笔记与 {usage.get('collected_comments', 0)} 条评论；"
        f"实际进入分析语料 {usage.get('analyzed_notes', 0)} 篇笔记与 {usage.get('analyzed_comments', 0)} 条评论，"
        "结论仅基于进入分析的样本，不代表全平台用户观点。"
    )


TRUNCATED_CORPUS_LIMITATION = (
    "语料受分块上限、单块 token 预算或单篇笔记评论上限限制被截断，"
    "部分采集样本未进入分析；实际纳入数量见样本说明。"
)


def _refresh_corpus_limitations(items: Any, usage: dict[str, Any]) -> list[Any]:
    if not isinstance(items, list) or not usage.get("recorded"):
        return list(items) if isinstance(items, list) else []
    refreshed: list[Any] = []
    for item in items:
        text = str(item)
        if text.startswith("仅基于本次采集的") and "不代表全平台用户观点" in text:
            text = _corpus_coverage_limitation(usage)
        elif text.startswith("语料因分块上限或 token 预算被截断"):
            text = TRUNCATED_CORPUS_LIMITATION
        refreshed.append(text)
    return refreshed


def normalize_report_doc(
    doc: Any,
    *,
    fallback_template_id: str | None = None,
    task: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """补齐旧报告缺失的模板字段与 template_payload，保证旧报告可渲染与导出。"""
    data = _doc_to_dict(doc)
    template_id = str(
        data.get("template_id") or fallback_template_id or "pain_point"
    ).strip() or "pain_point"
    name_default, version_default = _template_defaults(template_id)
    data["template_id"] = template_id
    data["template_name"] = str(data.get("template_name") or name_default)
    data["template_version"] = str(data.get("template_version") or version_default)
    params = data.get("template_params")
    data["template_params"] = params if isinstance(params, dict) else {}
    payload = data.get("template_payload")
    if not isinstance(payload, dict):
        payload = {}
    sections = payload.get("sections")
    payload["sections"] = sections if isinstance(sections, list) else []
    metrics = payload.get("metrics")
    payload["metrics"] = metrics if isinstance(metrics, dict) else {}
    if template_id == "company_reputation":
        if not isinstance(data.get("ai_generation"), dict):
            data["ai_generation"] = {}
        if not data.get("ai_generation"):
            metric_ai = payload["metrics"].get("ai_generation")
            if isinstance(metric_ai, dict):
                data["ai_generation"] = dict(metric_ai)
    limits = payload.get("limitations")
    payload["limitations"] = limits if isinstance(limits, list) else []
    data["template_payload"] = payload
    data.setdefault("schema_version", "1.1" if template_id == "pain_point" else "1.2")
    data.setdefault("status", "complete")
    stats = data.get("stats")
    data["stats"] = stats if isinstance(stats, dict) else {}
    for key in ("platform_stats", "pain_points", "opportunities", "excerpts", "limitations"):
        if not isinstance(data.get(key), list):
            data[key] = []
    if template_id != "pain_point":
        template_matrix, template_summary = build_template_platform_matrix(
            payload, data.get("platform_stats") or [], template_id=template_id
        )
        data["platform_matrix"] = template_matrix
        data["cross_platform_summary"] = template_summary
    if task is not None:
        usage = build_corpus_usage(task, data.get("stats") or {})
        data["corpus_usage"] = usage
        data["limitations"] = _refresh_corpus_limitations(data.get("limitations"), usage)
        payload["limitations"] = _refresh_corpus_limitations(payload.get("limitations"), usage)
        plan_summary = build_analysis_plan_summary(task, data.get("llm") or {})
        if plan_summary:
            data["analysis_plan"] = plan_summary
    elif not isinstance(data.get("corpus_usage"), dict):
        data["corpus_usage"] = {}
    if not isinstance(data.get("analysis_plan"), dict):
        data["analysis_plan"] = {}
    if not data.get("disclaimer"):
        data["disclaimer"] = (
            "本报告由 AI 辅助分析，仅基于样本，不代表全平台；请在决策前核实原始信息。"
        )
    data.setdefault("prompt_version", "")
    llm = data.get("llm")
    data["llm"] = llm if isinstance(llm, dict) else {}
    return data


def collect_report_warnings(doc: Any) -> list[str]:
    """收集模板报告降级、门槛、证据剔除与平台缺失提示。"""
    data = normalize_report_doc(doc)
    template_id = str(data.get("template_id") or "pain_point")
    metrics = data["template_payload"]["metrics"]
    warnings: list[str] = []
    for item in metrics.get("missing_thresholds") or []:
        message = item.get("message") if isinstance(item, dict) else str(item)
        if message:
            warnings.append(str(message))
    status = str(data.get("status") or "complete")
    if status != "complete":
        warnings.append("报告为部分结果：样本未达模板门槛或分析存在降级，结论仅作观察参考。")
    invalid_count = int(metrics.get("invalid_evidence_count") or 0)
    if invalid_count > 0:
        warnings.append(
            f"已剔除无效或无法回溯原文的证据 {invalid_count} 条，相关条目不纳入主结果。"
        )
    if metrics.get("evidence_all_invalid"):
        warnings.append("模型抽取的条目均未通过证据校验，已全部剔除。")
    elif template_id == "pitfall" and metrics.get("no_negative_samples"):
        warnings.append("当前样本未发现集中雷点，未形成主排行结论。")
    elif template_id == "reputation":
        if metrics.get("no_positive_samples"):
            warnings.append("当前样本未发现正向口碑主题，未形成正向主题排行。")
        if metrics.get("no_negative_samples"):
            warnings.append("当前样本未发现负向口碑主题，未形成负向主题排行。")
        for dimension in metrics.get("uncovered_dimensions") or []:
            warnings.append(f"指定维度「{dimension}」在当前样本中未被覆盖，未生成对应结论。")
        for brand in metrics.get("missing_brands") or []:
            warnings.append(
                f"指定品牌/产品「{brand}」在当前样本中未找到直接相关讨论，未生成其口碑结论。"
            )
    elif template_id == "faq":
        if metrics.get("no_questions") and not metrics.get("evidence_all_invalid"):
            warnings.append("当前样本未发现原文明确提出的问题或疑问，未形成问题库条目。")
    elif template_id == "persona_journey":
        if metrics.get("no_personas") and not metrics.get("evidence_all_invalid"):
            warnings.append("当前样本未识别到可展示的人群画像与购买路径信息。")
        if int(metrics.get("sensitive_filtered_count") or 0) > 0:
            warnings.append(
                "已过滤模型返回的原文未出现人口属性描述，相关人群归为「未标注人群」。"
            )
        for scenario in metrics.get("unmatched_scenarios") or []:
            warnings.append(f"指定场景「{scenario}」在当前样本中未找到直接匹配样本。")
    elif template_id == "content_insight":
        if metrics.get("no_content_findings") and not metrics.get("evidence_all_invalid"):
            warnings.append("当前样本未提取到可展示的选题角度、标题模式或评论区问题。")
        if int(metrics.get("missing_transcript_notes") or 0) > 0:
            warnings.append(
                f"部分视频笔记缺少字幕（{metrics.get('missing_transcript_notes')} 篇），"
                "仅基于标题、正文与评论分析。"
            )
        for content_type in metrics.get("unmatched_content_types") or []:
            warnings.append(f"指定内容类型「{content_type}」在当前样本中未找到直接匹配。")
        if metrics.get("cross_platform_raw_interaction_summed") is False:
            warnings.append("互动数据仅在同平台内比较，不跨平台相加原始互动指标。")
    elif template_id == "voc":
        if metrics.get("no_needs") and not metrics.get("evidence_all_invalid"):
            warnings.append("当前样本未提取到明确的功能需求或抱怨表达。")
        for topic in metrics.get("unmatched_need_topics") or []:
            warnings.append(f"指定需求主题「{topic}」在当前样本中未找到直接匹配表达。")
    elif template_id == "category_landscape":
        if metrics.get("no_brands") and not metrics.get("evidence_all_invalid"):
            warnings.append("当前样本未识别到可展示的品牌实体，未生成品牌提及分布。")
        for brand in metrics.get("missing_brands") or []:
            warnings.append(
                f"指定品牌「{brand}」在当前样本中未找到直接提及，未生成其品牌条目。"
            )
        if metrics.get("no_price_bands"):
            warnings.append("当前样本未出现带单位的明确价格表达，未生成价位带。")
        if metrics.get("no_comparisons"):
            warnings.append("当前样本中未出现同一条内容同时提及两个已识别品牌的对比组合。")
        warnings.append("品牌提及量仅反映当前样本中的讨论，不代表市场份额。")
    elif template_id == "monitoring":
        if not metrics.get("comparable", True):
            if metrics.get("baseline"):
                warnings.append(
                    "缺少可对比的上期成功快照，本次仅输出基线统计与主题快照，不输出涨跌结论。"
                )
            else:
                warnings.append("对比期样本不足或不可比，本次不输出涨跌结论，仅作基础统计参考。")
        missing_platform_labels = list(metrics.get("missing_platform_labels") or [])
        for platform in missing_platform_labels:
            warnings.append(f"当前样本未覆盖平台「{platform}」，未覆盖不代表没有讨论。")
        if "抖音" not in "".join(str(item) for item in missing_platform_labels):
            uncovered = metrics.get("uncovered_platforms") or []
            if isinstance(uncovered, list) and "douyin" in uncovered:
                warnings.append("抖音平台当前未覆盖，样本中不包含抖音讨论。")
        warnings.append("监控报告仅反映同一规则样本快照的频次变化，不自动对外发送通知。")
    elif template_id == "recommendation":
        if metrics.get("no_items") and not metrics.get("evidence_all_invalid"):
            warnings.append("当前样本未提取到达到独立证据门槛的推荐好物，未形成推荐清单。")
        for recipient in metrics.get("unmatched_recipients") or []:
            warnings.append(
                f"指定对象「{recipient}」在当前样本中未找到匹配的推荐条目，未生成对应推荐。"
            )
        for occasion in metrics.get("unmatched_occasions") or []:
            warnings.append(
                f"指定场景/节日「{occasion}」在当前样本中未找到匹配的推荐条目，未生成对应推荐。"
            )
        if metrics.get("no_budget_match"):
            warnings.append("当前样本未找到落在指定预算区间内的推荐条目，请调整预算或自行核实价格。")
        if int(metrics.get("no_price_items_count") or 0) > 0:
            warnings.append(
                "部分或全部推荐条目未标注可解析的原文价格，预算分档需自行核实，以官方/实际页面为准。"
            )
        if int(metrics.get("dropped_price_texts") or 0) > 0:
            warnings.append(
                f"已剔除无法回溯原文的价格表达 {metrics.get('dropped_price_texts')} 条，相关价格不作为推荐依据。"
            )
        if int(metrics.get("below_threshold_count") or 0) > 0:
            warnings.append(
                f"有 {metrics.get('below_threshold_count')} 个推荐条目独立证据不足，未进入主推荐清单。"
            )
        warnings.append(
            "推荐结果仅基于本次样本与公开讨论，不代表所有产品或平台评价；价格、库存与活动以官方/实际页面为准。"
        )
    if template_id == "company_reputation":
        dimension_stats = metrics.get("dimension_stats") or []
        if (
            not any(int(item.get("total_evidence") or 0) for item in dimension_stats if isinstance(item, dict))
            and not metrics.get("evidence_all_invalid")
        ):
            warnings.append("当前公开样本未发现足够的公司相关职场讨论，报告仅呈现样本与工商信息状态。")
        facts_view = metrics.get("company_facts") if isinstance(metrics.get("company_facts"), dict) else {}
        if facts_view.get("available") and not facts_view.get("has_verified_business_info"):
            warnings.append(
                f"工商信息尚未人工核验（状态：{facts_view.get('verification_status_label') or '待核验'}），请核对官方公示后再参考。"
            )
        if not facts_view.get("available") and metrics.get("business_info_mode") != "off":
            warnings.append("尚未填写或查询工商信息，报告仅包含公开口碑样本。")
        if not metrics.get("job_role"):
            warnings.append("未填写目标岗位/部门，无法区分部门差异；大型公司建议补充后重新分析。")
    if template_id == "buying_compare":
        for target in metrics.get("insufficient_targets") or []:
            warnings.append(f"对比对象「{target}」样本不足，未进入对比表。")
    if metrics.get("fallback_used"):
        warnings.append("分析采用规则降级抽取，结论完整性可能受影响。")
    elif metrics.get("llm_degraded") or (data.get("llm") or {}).get("degraded"):
        warnings.append(
            "分析阶段存在降级（部分语料块跳过、模型切换或输出校验回退），结论完整性可能受影响。"
        )
    for item in data.get("platform_stats") or []:
        if not isinstance(item, dict):
            continue
        platform_status = str(item.get("status") or "")
        if platform_status and platform_status != "ok":
            label = item.get("label") or platform_label(str(item.get("platform") or ""))
            note = "未获得有效数据" if platform_status == "failed" else "未达到质量门槛"
            warnings.append(f"平台「{label}」本次样本{note}。")
    return list(dict.fromkeys(warnings))


def template_report_view(doc: Any) -> dict[str, Any]:
    """构造报告页 / 渲染器共用的模板内容视图。"""
    data = normalize_report_doc(doc)
    payload = data["template_payload"]
    sections = [sec for sec in payload.get("sections") or [] if isinstance(sec, dict)]
    sections_by_key: dict[str, dict[str, Any]] = {}
    for section in sections:
        key = str(section.get("key") or "")
        if key:
            sections_by_key[key] = section

    def section_items(key: str) -> list[dict[str, Any]]:
        section = sections_by_key.get(key) or {}
        items = section.get("items")
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]

    pitfalls_items = section_items("pitfalls")
    main: list[dict[str, Any]] = []
    individual: list[dict[str, Any]] = []
    observation: list[dict[str, Any]] = []
    reverse: list[dict[str, Any]] = []
    for item in pitfalls_items:
        item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        if item.get("item_type") == "reverse_sample" or item_payload.get("tier") == "reverse":
            reverse.append(item)
        elif item_payload.get("tier") == "individual":
            individual.append(item)
        elif item_payload.get("tier") == "observation" or item_payload.get("observation"):
            observation.append(item)
        else:
            main.append(item)

    overview_items = section_items("overview")
    dimension_items = section_items("dimensions")
    scenario_items = section_items("scenarios")
    decision_items = section_items("decisions")

    dim_names: list[str] = []
    for item in dimension_items:
        item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        name = item_payload.get("dimension") or item.get("category") or item.get("title")
        if name and name not in dim_names:
            dim_names.append(str(name))
    compare_rows: list[dict[str, Any]] = []
    for item in overview_items:
        item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        dims = (
            item_payload.get("dimensions")
            if isinstance(item_payload.get("dimensions"), dict)
            else {}
        )
        cells: list[dict[str, Any]] = []
        for dim in dim_names:
            detail = dims.get(dim) if isinstance(dims.get(dim), dict) else {}
            cells.append(
                {
                    "dimension": dim,
                    "summary": detail.get("summary") or "—",
                    "tendency": detail.get("tendency") or "",
                    "tendency_label": detail.get("tendency_label") or "",
                    "mention_count": detail.get("mention_count", 0),
                    "evidence_count": detail.get("evidence_count", 0),
                    "has_sample": bool(detail),
                }
            )
        compare_rows.append(
            {
                "target": item_payload.get("target") or item.get("title") or "",
                "item": item,
                "sample_insufficient": bool(item_payload.get("sample_insufficient")),
                "matched_notes": item_payload.get("matched_notes", 0),
                "matched_comments": item_payload.get("matched_comments", 0),
                "platform_counts": item_payload.get("platform_counts") or {},
                "cells": cells,
            }
        )
    return {
        "data": data,
        "template_id": data["template_id"],
        "template_name": data["template_name"],
        "template_version": data["template_version"],
        "template_params": data["template_params"],
        "sections": sections,
        "sections_by_key": sections_by_key,
        "metrics": payload.get("metrics") or {},
        "web_supplement": (
            data.get("web_supplement")
            if isinstance(data.get("web_supplement"), dict)
            else ((payload.get("metrics") or {}).get("web_supplement") or {})
        ),
        "warnings": collect_report_warnings(data),
        "pitfalls": {
            "main": main,
            "individual": individual,
            "observation": observation,
            "reverse": reverse,
        },
        "objects": section_items("objects"),
        "conditions": section_items("conditions"),
        "checks": section_items("checks"),
        "overview": overview_items,
        "dimensions": dimension_items,
        "scenarios": scenario_items,
        "decisions": decision_items,
        "compare_rows": compare_rows,
        "dimension_names": dim_names,
    }


def csv_export_filename(doc: Any) -> str:
    template_id = _template_id_of(doc)
    if template_id == "pitfall":
        return "pitfalls.csv"
    if template_id == "buying_compare":
        return "comparison.csv"
    if template_id == "reputation":
        return "reputation.csv"
    if template_id == "company_reputation":
        return "company_reputation.csv"
    if template_id == "faq":
        return "faq.csv"
    if template_id == "persona_journey":
        return "persona_journey.csv"
    if template_id == "content_insight":
        return "content_insight.csv"
    if template_id == "voc":
        return "voc.csv"
    if template_id == "category_landscape":
        return "category_landscape.csv"
    if template_id == "monitoring":
        return "monitoring.csv"
    if template_id == "recommendation":
        return "recommendation.csv"
    if template_id == "pain_point":
        return "pain_points.csv"
    return "findings.csv"


_THIRD_PARTY_LIST_LABELS = {
    "reviews": "第三方评价",
    "positive_themes": "外部正向主题",
    "negative_themes": "外部负向主题",
    "incidents": "外部事件",
    "official_responses": "官方回应",
    "context": "外部背景",
    "checks": "外部核实",
    "official_checks": "官方条款核对",
    "external_answers": "外部补充回答",
    "external_context": "外部研究背景",
    "references": "外部参考案例",
    "benchmarks": "外部对标",
    "external_risk_signals": "外部风险信号",
    "industry_reports": "行业报告",
    "brand_profile": "品牌外部资料",
    "external_signals": "外部公开信号",
}


def _iter_web_supplement_entities(data: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    payload = data.get("template_payload") if isinstance(data.get("template_payload"), dict) else {}
    metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
    info = data.get("web_supplement") if isinstance(data.get("web_supplement"), dict) else metrics.get("web_supplement")
    if not isinstance(info, dict):
        return {}, []
    entities = info.get("entities") if isinstance(info.get("entities"), list) else []
    return info, [item for item in entities if isinstance(item, dict) and isinstance(item.get("third_party"), dict)]


def _third_party_record_md(record: Any) -> str:
    if not isinstance(record, dict):
        return f"- {record}"
    label = record.get("label") or record.get("kind") or record.get("stance") or record.get("source_type") or ""
    summary = record.get("summary") or record.get("answer_points") or record.get("text") or record.get("quote") or record.get("title") or ""
    if isinstance(summary, list):
        summary = "；".join(str(item) for item in summary if item)
    summary_text = " ".join(str(summary).split())[:300]
    parts: list[str] = []
    if label:
        parts.append(f"{label}：")
    parts.append(summary_text)
    quote = record.get("quote")
    if quote and str(quote) not in summary_text:
        parts.append(f"原文：{quote}")
    meta = [
        str(value)
        for value in (record.get("site_name") or record.get("organization"), record.get("published_at"))
        if value
    ]
    if meta:
        parts.append(f"（{'，'.join(meta)}）")
    url = str(record.get("url") or "")
    if url.startswith(("http://", "https://")):
        parts.append(f"[来源]({url})")
    return "- " + " ".join(part for part in parts if part)


def _third_party_entity_md(entity: dict[str, Any]) -> list[str]:
    third = entity.get("third_party") if isinstance(entity.get("third_party"), dict) else {}
    label = str(entity.get("entity_label") or entity.get("entity_key") or "第三方参考")
    rank = entity.get("target_rank")
    prefix = ""
    if rank:
        prefix = f"#{rank} "
    lines = [f"### {prefix}{label}", ""]
    price = third.get("price")
    if isinstance(price, dict):
        meta = "，".join(
            str(value) for value in (price.get("site_name"), price.get("published_at")) if value
        )
        text = str(price.get("text") or "")
        quote = " ".join(str(price.get("quote") or "").split())[:180]
        url = str(price.get("url") or "")
        line = f"- 第三方参考价：{text}"
        if meta:
            line += f"（{meta}）"
        if quote:
            line += f" 原文：{quote}"
        if url.startswith(("http://", "https://")):
            line += f" [来源]({url})"
        lines.append(line + "（外部信息，以实际页面为准）")
    reference_budget = third.get("reference_budget_match")
    if isinstance(reference_budget, dict) and reference_budget.get("status") not in (None, "not_specified"):
        lines.append(f"- 参考价预算判断：{reference_budget.get('label') or reference_budget.get('status')}")
    price_band = third.get("price_band")
    if isinstance(price_band, dict) and price_band.get("label"):
        lines.append(f"- 第三方参考价带：{price_band.get('label')}（不进入样本价位带计数）")
    for field in (
        "reviews",
        "positive_themes",
        "negative_themes",
        "incidents",
        "official_responses",
        "context",
        "checks",
        "official_checks",
        "external_answers",
        "external_context",
        "references",
        "benchmarks",
        "external_risk_signals",
        "industry_reports",
        "brand_profile",
        "external_signals",
    ):
        records = third.get(field)
        if not isinstance(records, list) or not records:
            continue
        lines.append(f"- {_THIRD_PARTY_LIST_LABELS.get(field, field)}：")
        for record in records[:4]:
            lines.append("  " + _third_party_record_md(record))
    for key, value in third.items():
        if key in _THIRD_PARTY_LIST_LABELS or key in (
            "price",
            "price_band",
            "reference_budget_match",
            "warnings",
            "external_signal_count",
            "external_alert_level",
            "window_days",
            "note",
            "benchmark_status",
            "external_heat",
            "policy_reference",
        ):
            continue
        if isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            lines.append(f"- {key}：")
            for record in value[:3]:
                lines.append("  " + _third_party_record_md(record))
    extra_scalars = []
    for key, label in (("benchmark_status", "外部对标状态"), ("external_alert_level", "外部预警等级"), ("external_heat", "外部讨论热度")):
        if third.get(key):
            extra_scalars.append(f"{label}：{third.get(key)}")
    if third.get("external_signal_count") is not None:
        extra_scalars.append(f"外部信号数量：{third.get('external_signal_count')}")
    if extra_scalars:
        lines.append("- " + "；".join(extra_scalars))
    if third.get("note"):
        lines.append(f"- 说明：{third.get('note')}")
    for warning in third.get("warnings") or []:
        if warning:
            lines.append(f"- 提示：{warning}")
    lines.append("")
    return lines


def _append_third_party_markdown(data: dict[str, Any], lines: list[str]) -> None:
    info, entities = _iter_web_supplement_entities(data)
    if not entities:
        return
    lines.append("## 第三方网页补充（外部参考）")
    lines.append("")
    lines.append("以下信息来自公开网页检索，与平台样本证据分开，供补充参考，不代表平台原文结论。")
    lines.append("")
    for entity in entities:
        lines.extend(_third_party_entity_md(entity))
    for warning in info.get("warnings") or []:
        if warning and all(str(warning) not in line for line in lines[-20:]):
            lines.append(f"- 提示：{warning}")
    if info.get("warnings"):
        lines.append("")


def _third_party_record_html(record: Any) -> str:
    if not isinstance(record, dict):
        return f"<li>{_esc(record)}</li>"
    label = record.get("label") or record.get("kind") or record.get("stance") or record.get("source_type") or ""
    summary = record.get("summary") or record.get("answer_points") or record.get("text") or record.get("quote") or record.get("title") or ""
    if isinstance(summary, list):
        summary = "；".join(str(item) for item in summary if item)
    meta = "，".join(
        str(value) for value in (record.get("site_name") or record.get("organization"), record.get("published_at")) if value
    )
    parts = [f"<span>{_esc(label)}：</span>" if label else "", _esc(summary)]
    if meta:
        parts.append(f"<span class=\"tag\">{_esc(meta)}</span>")
    url = str(record.get("url") or "")
    if url.startswith(("http://", "https://")):
        parts.append(
            f'<a class="text-link" href="{_esc(url)}" target="_blank" rel="noopener noreferrer">查看来源</a>'
        )
    return f"<li>{''.join(parts)}</li>"


def _third_party_html_section(data: dict[str, Any]) -> str:
    info, entities = _iter_web_supplement_entities(data)
    if not entities:
        return ""
    parts = [
        "<h2>第三方网页补充（外部参考）</h2>",
        "<p class=\"muted\">以下信息来自公开网页检索，与平台样本证据分开，供补充参考，不代表平台原文结论。</p>",
    ]
    for entity in entities:
        third = entity.get("third_party") if isinstance(entity.get("third_party"), dict) else {}
        label = str(entity.get("entity_label") or entity.get("entity_key") or "第三方参考")
        rank = entity.get("target_rank")
        parts.append(f'<div class="pain third-party-card"><h3>{_esc(f"#{rank} " if rank else "")}{_esc(label)}</h3><ul>')
        price = third.get("price")
        if isinstance(price, dict):
            meta = "，".join(
                str(value) for value in (price.get("site_name"), price.get("published_at")) if value
            )
            url = str(price.get("url") or "")
            link = (
                f' <a class="text-link" href="{_esc(url)}" target="_blank" rel="noopener noreferrer">查看来源</a>'
                if url.startswith(("http://", "https://"))
                else ""
            )
            parts.append(
                f"<li><span>第三方参考价：</span>{_esc(price.get('text'))}"
                f"{_esc(f'（{meta}）' if meta else '')}{link}</li>"
            )
            if price.get("quote"):
                parts.append(f"<li>价格原文：{_esc(price.get('quote'))}</li>")
        reference_budget = third.get("reference_budget_match")
        if isinstance(reference_budget, dict) and reference_budget.get("status") not in (None, "not_specified"):
            parts.append(
                f"<li><span>参考价预算判断：</span>{_esc(reference_budget.get('label') or reference_budget.get('status'))}</li>"
            )
        if isinstance(third.get("price_band"), dict) and third.get("price_band", {}).get("label"):
            parts.append(
                f"<li><span>第三方参考价带：</span>{_esc(third.get('price_band', {}).get('label'))}（不进入样本价位带计数）</li>"
            )
        for field in (
            "reviews",
            "positive_themes",
            "negative_themes",
            "incidents",
            "official_responses",
            "context",
            "checks",
            "official_checks",
            "external_answers",
            "external_context",
            "references",
            "benchmarks",
            "external_risk_signals",
            "industry_reports",
            "brand_profile",
            "external_signals",
        ):
            records = third.get(field)
            if not isinstance(records, list) or not records:
                continue
            parts.append(f"<li><strong>{_esc(_THIRD_PARTY_LIST_LABELS.get(field, field))}</strong><ul>")
            for record in records[:4]:
                parts.append(_third_party_record_html(record))
            parts.append("</ul></li>")
        scalars = []
        for key, label_text in (("benchmark_status", "外部对标状态"), ("external_alert_level", "外部预警等级"), ("external_heat", "外部讨论热度")):
            if third.get(key):
                scalars.append(f"{label_text}：{third.get(key)}")
        if third.get("external_signal_count") is not None:
            scalars.append(f"外部信号数量：{third.get('external_signal_count')}")
        if scalars:
            parts.append(f"<li>{_esc('；'.join(scalars))}</li>")
        if third.get("note"):
            parts.append(f"<li>{_esc(third.get('note'))}</li>")
        for warning in third.get("warnings") or []:
            if warning:
                parts.append(f"<li class=\"muted\">{_esc(warning)}</li>")
        parts.append("</ul></div>")
    for warning in info.get("warnings") or []:
        if warning:
            parts.append(f"<p class=\"muted\">{_esc(warning)}</p>")
    return "\n".join(parts)


def _evidence_text(evidence: Any) -> str:
    items = evidence if isinstance(evidence, list) else []
    return " | ".join(
        f"[{platform_label(str(item.get('platform') or 'xiaohongshu'))}] "
        f"{str(item.get('type') or '')}:{str(item.get('id') or '')} {str(item.get('quote') or '')}"
        for item in items
        if isinstance(item, dict)
    )


def _platform_text(distribution: Any) -> str:
    if not isinstance(distribution, dict):
        return ""
    return "; ".join(
        f"{platform_label(str(platform))}:{count}"
        for platform, count in distribution.items()
        if count
    )


def render_markdown(doc: ReportDocument) -> str:
    if _template_id_of(doc) != "pain_point":
        return _render_template_markdown(doc)
    status_label = "完整报告" if doc.status == ReportStatus.COMPLETE else "统计型兜底报告"
    lines: list[str] = [f"# {doc.keyword} 痛点机会报告", ""]
    lines.append(f"- 任务 ID：`{doc.task_id}`")
    lines.append(f"- 生成时间：{doc.generated_at}")
    lines.append(f"- 报告状态：{status_label}")
    if doc.prompt_version:
        lines.append(f"- 提示词版本：{doc.prompt_version}")
    lines.append(f"- 数据来源：{doc.source_used or '无'}")
    lines.append(
        f"- 样本质量分：{doc.stats.quality_score}。状态：{'降级' if doc.degraded else '正常'}"
        f"（{FALLBACK_LABELS.get(doc.fallback_reason, doc.fallback_reason)}）"
    )
    lines.append("")

    lines.append("## 样本说明")
    lines.append("")
    lines.append("| 项目 | 数值 |")
    lines.append("|---|---|")
    lines.append(f"| 有效笔记数 | {doc.stats.notes} |")
    lines.append(f"| 评论总数 | {doc.stats.comments} |")
    lines.append(f"| 去重后有效评论 | {doc.stats.effective_comments} |")
    lines.append(
        f"| 实际进入分析语料 | {_cell(format_corpus_usage_text(doc.corpus_usage))} |"
    )
    for label, value in analysis_plan_markdown_rows(doc.analysis_plan):
        lines.append(f"| {_cell(label)} | {_cell(value)} |")
    lines.append(f"| 质量总分 | {doc.stats.quality_score} |")
    comp = doc.stats.quality_components or {}
    lines.append(
        "| 质量分项 | 完整性 {0}；评论量 {1}；有效文本 {2}；新鲜度 {3} |".format(
            comp.get("completeness", "—"),
            comp.get("comment_volume", "—"),
            comp.get("effective_text", "—"),
            comp.get("freshness", "—"),
        )
    )
    lines.append(f"| 重复率 / 噪声率 | {doc.stats.duplicate_ratio} / {doc.stats.noise_ratio} |")
    lines.append(f"| 内容陈旧 / 语料截断 | {'是' if doc.stats.stale else '否'} / {'是' if doc.stats.truncated else '否'} |")
    lines.append("")

    if doc.platform_stats:
        lines.append("## 平台分解")
        lines.append("")
        lines.append("| 平台 | 笔记 | 评论 | 有效评论 | 质量分 | 状态 |")
        lines.append("|---|---|---|---|---|---|")
        status_labels = {"ok": "达标", "degraded": "降级", "failed": "失败"}
        for item in doc.platform_stats:
            label = item.get("label") or platform_label(str(item.get("platform") or ""))
            lines.append(
                f"| {_cell(label)} | {_cell(item.get('notes', 0))} | {_cell(item.get('comments', 0))} "
                f"| {_cell(item.get('effective_comments', 0))} | {_cell(item.get('quality_score', 0))} "
                f"| {_cell(status_labels.get(str(item.get('status')), item.get('status')))} |"
            )
        if doc.platform_breakdown:
            lines.append("")
            lines.append("痛点证据的平台来源：")
            for row in doc.platform_breakdown:
                platforms = row.get("platforms") or {}
                detail = "、".join(f"{platform_label(str(key))} {value}" for key, value in platforms.items()) or "—"
                lines.append(f"- 痛点 #{row.get('rank')} {row.get('title')}：{detail}")
        summary = doc.cross_platform_summary or {}
        if summary.get("multi_platform"):
            consensus = summary.get("consensus") or []
            specific = summary.get("platform_specific") or []
            lines.append("")
            lines.append(
                "跨平台共识痛点："
                + ("、".join(f"#{item.get('rank')} {item.get('title')}" for item in consensus) or "无")
            )
            lines.append(
                "平台特有痛点："
                + (
                    "、".join(
                        f"#{item.get('rank')} {item.get('title')}（{platform_label(str(item.get('platform') or ''))}）"
                        for item in specific
                    )
                    or "无"
                )
            )
            if doc.platform_matrix:
                platform_names = summary.get("platforms") or []
                lines.append("")
                lines.append("平台差异矩阵：")
                header = "| 痛点 | " + " | ".join(
                    platform_label(str(platform)) for platform in platform_names
                ) + " | 范围 | 差异解读 |"
                divider = "|" + "---|" * (len(platform_names) + 3)
                lines.append(header)
                lines.append(divider)
                scope_labels = {"consensus": "跨平台共识", "platform_specific": "平台特有"}
                for row in doc.platform_matrix:
                    counts = row.get("platform_counts") or {}
                    shares = row.get("platform_shares") or {}
                    cells = []
                    for platform in platform_names:
                        count = counts.get(platform, 0)
                        share = shares.get(platform)
                        if count and share is not None:
                            cells.append(f"{count}（{round(float(share) * 100)}%）")
                        else:
                            cells.append(str(count))
                    lines.append(
                        f"| #{row.get('rank')} {_cell(row.get('title'))} | "
                        + " | ".join(cells)
                        + f" | {scope_labels.get(str(row.get('scope')), row.get('scope'))}"
                        + f" | {_cell(row.get('platform_interpretation') or '—')} |"
                    )
        lines.append("")

    if doc.summary:
        lines.append("## 核心结论")
        lines.append("")
        lines.append(doc.summary)
        lines.append("")

    lines.append("## 采集与降级记录")
    lines.append("")
    if doc.sources_tried:
        lines.append("| 数据源 | 平台 | 结果 | 错误类型 | 有效笔记 | 有效评论 | 耗时 |")
        lines.append("|---|---|---|---|---|---|---|")
        for item in doc.sources_tried:
            lines.append(
                f"| {_cell(item.get('source_id'))} | {_cell(platform_label(str(item.get('platform') or '')) if item.get('platform') else '—')} "
                f"| {_cell(OUTCOME_LABELS.get(str(item.get('outcome')), item.get('outcome')))} "
                f"| {_cell(item.get('error_type') or '—')} | {_cell(item.get('notes_valid', 0))} "
                f"| {_cell(item.get('comments_valid', 0))} | {_cell(_format_duration_ms(item.get('latency_ms')))} |"
            )
    else:
        lines.append("本次任务未记录数据源尝试（可能命中缓存或使用人工导入）。")
    lines.append("")

    lines.append("## 痛点排行榜")
    lines.append("")
    if doc.pain_points:
        for point in doc.pain_points:
            lines.append(f"### {point.rank}. {point.title}（机会分 {point.opportunity_score}）")
            lines.append("")
            if point.description:
                lines.append(point.description)
                lines.append("")
            lines.append(f"- 目标人群：{point.persona or '—'}")
            lines.append(f"- 使用场景：{point.scenario or '—'}")
            lines.append(f"- 现有替代：{point.current_alternative or '—'}")
            lines.append(f"- 核心抱怨：{point.complaint or '—'}")
            lines.append(
                f"- 需求信号：{WILLINGNESS_LABELS.get(point.willingness_signal.value, point.willingness_signal.value)}"
            )
            lines.append(
                f"- 频次：{point.frequency}；强度：{point.intensity}/5；解决缺口：{point.solution_gap}/5"
            )
            lines.append("- 匿名证据：")
            for ev in point.evidence:
                label = "评论" if ev.type == "comment" else "笔记"
                quote = " ".join(ev.quote.split())
                lines.append(f"  > {quote} —— {label}（{platform_label(ev.platform)}） `{ev.id}`")
            lines.append("")
    else:
        lines.append("本次未生成结构化痛点榜单。")
        lines.append("")

    if doc.excerpts:
        lines.append("## 匿名原文摘录")
        lines.append("")
        for index, item in enumerate(doc.excerpts, start=1):
            kind = "评论" if item.get("type") == "comment" else "笔记"
            quote = " ".join(str(item.get("quote") or "").split())
            likes = item.get("likes", "—")
            platform_part = f"（{platform_label(str(item.get('platform') or 'xiaohongshu'))}）" if item.get("platform") else ""
            lines.append(f"{index}. {kind}{platform_part} `{item.get('id')}`（点赞 {likes}）：{quote}")
        lines.append("")

    lines.append("## 机会与内容选题建议")
    lines.append("")
    if doc.opportunities:
        for index, opp in enumerate(doc.opportunities, start=1):
            lines.append(f"### 机会 {index}：{opp.title}")
            lines.append("")
            lines.append(f"- 目标人群：{opp.target_persona or '—'}")
            lines.append(f"- 理由：{opp.rationale or '—'}")
            lines.append(f"- 内容切入角度：{opp.content_angle or '—'}")
            ranks = "、".join(f"#{r}" for r in opp.pain_ranks)
            lines.append(f"- 关联痛点：{ranks or '—'}")
            lines.append("")
    else:
        lines.append("本次未生成机会与选题建议（统计型兜底报告不包含模型结论）。")
        lines.append("")

    _append_third_party_markdown(doc.model_dump(mode="json") if hasattr(doc, "model_dump") else dict(doc), lines)

    lines.append("## 局限性与声明")
    lines.append("")
    for item in doc.limitations:
        lines.append(f"- {item}")
    lines.append(f"- {doc.disclaimer}")
    lines.append("")

    lines.append("## 采集统计")
    lines.append("")
    lines.append("| 项目 | 数值 |")
    lines.append("|---|---|")
    lines.append(f"| LLM 模型 | {_cell('、'.join(doc.llm.models_used) or '未调用')} |")
    lines.append(f"| LLM 调用次数 | {doc.llm.calls} |")
    lines.append(f"| 输入 / 输出 token | {doc.llm.prompt_tokens} / {doc.llm.completion_tokens} |")
    lines.append(f"| 是否使用备用模型 | {'是' if doc.llm.fallback_used else '否'} |")
    lines.append(f"| 降级标记 | 采集：{'是' if doc.degraded else '否'}；分析：{'是' if doc.llm.degraded else '否'} |")
    lines.append("")
    lines.append(
        f"> 报告 {doc.report_id} · 任务 {doc.task_id} · 由 洞察台 InsightDeck 生成"
    )
    lines.append("")
    return "\n".join(lines)


def _render_company_reputation_csv(doc: dict[str, Any]) -> str:
    data = normalize_report_doc(doc)
    view = template_report_view(data)
    metrics = view.get("metrics") or {}
    facts = metrics.get("company_facts") if isinstance(metrics.get("company_facts"), dict) else {}
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "section",
            "item_type",
            "title",
            "summary",
            "dimension",
            "tendency",
            "positive_count",
            "negative_count",
            "positive_ratio",
            "total_evidence",
            "evidence_count",
            "ai_generated",
        ]
    )
    if facts.get("available"):
        for field in facts.get("fields") or []:
            if not isinstance(field, dict):
                continue
            writer.writerow(
                [
                    "company_facts",
                    "business_fact",
                    field.get("label") or "",
                    field.get("value") or "待核验/未填写",
                    field.get("key") or "",
                    facts.get("verification_status") or "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "true",
                ]
            )
    for section in view.get("sections") or []:
        if not isinstance(section, dict):
            continue
        for item in section.get("items") or []:
            if not isinstance(item, dict):
                continue
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            writer.writerow(
                [
                    section.get("key") or "",
                    item.get("item_type") or "",
                    item.get("title") or "",
                    item.get("summary") or "",
                    payload.get("dimension") or "",
                    payload.get("tendency") or "",
                    payload.get("positive_count", ""),
                    payload.get("negative_count", ""),
                    payload.get("positive_ratio", ""),
                    payload.get("total_evidence", item.get("frequency", "")),
                    len(item.get("evidence") or []),
                    "true",
                ]
            )
    return "\ufeff" + buffer.getvalue()


def render_csv(doc: dict[str, Any]) -> str:
    """按模板输出平铺 CSV（含 UTF-8 BOM，方便 Excel 直接打开）；pain_point 保持原列结构。"""
    template_id = _template_id_of(doc)
    if template_id == "company_reputation":
        return _render_company_reputation_csv(doc)
    if template_id == "pitfall":
        return _render_pitfall_csv(doc)
    if template_id == "buying_compare":
        return _render_compare_csv(doc)
    if template_id == "recommendation":
        return _render_recommendation_csv(doc)
    if template_id != "pain_point":
        return _render_generic_template_csv(doc)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "rank",
            "title",
            "description",
            "persona",
            "scenario",
            "complaint",
            "current_alternative",
            "willingness_signal",
            "frequency",
            "intensity",
            "solution_gap",
            "opportunity_score",
            "platform_scope",
            "platform_distribution",
            "evidence_count",
            "evidence",
        ]
    )
    for point in doc.get("pain_points") or []:
        if not isinstance(point, dict):
            continue
        distribution = point.get("platform_distribution") or {}
        distribution_text = "; ".join(
            f"{platform_label(str(platform))}:{count}"
            for platform, count in distribution.items()
            if count
        )
        evidence_items = point.get("evidence") or []
        evidence_text = " | ".join(
            f"[{platform_label(str(item.get('platform') or 'xiaohongshu'))}] "
            f"{str(item.get('type') or '')}:{str(item.get('id') or '')} {str(item.get('quote') or '')}"
            for item in evidence_items
            if isinstance(item, dict)
        )
        writer.writerow(
            [
                point.get("rank", ""),
                point.get("title", ""),
                point.get("description", ""),
                point.get("persona", ""),
                point.get("scenario", ""),
                point.get("complaint", ""),
                point.get("current_alternative", ""),
                point.get("willingness_signal", ""),
                point.get("frequency", 0),
                point.get("intensity", ""),
                point.get("solution_gap", ""),
                point.get("opportunity_score", ""),
                point.get("platform_scope", ""),
                distribution_text,
                len(evidence_items) if isinstance(evidence_items, list) else 0,
                evidence_text,
            ]
        )
    return "\ufeff" + buffer.getvalue()


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def render_html(doc: dict[str, Any]) -> str:
    """生成自带内联样式、可离线打开或打印为 PDF 的单文件 HTML 报告。"""
    if _template_id_of(doc) != "pain_point":
        return _render_template_html(doc)
    keyword = _esc(doc.get("keyword") or "")
    status = str(doc.get("status") or "complete")
    status_label = "完整报告" if status == "complete" else "统计型兜底报告"
    stats = doc.get("stats") or {}
    platform_stats = doc.get("platform_stats") or []
    matrix = doc.get("platform_matrix") or []
    summary = doc.get("cross_platform_summary") or {}
    parts: list[str] = [
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
        f"<title>{keyword} 痛点机会报告</title>",
        "<style>",
        "body{margin:0;background:#f3efe6;color:#1d1a15;font:15px/1.7 'PingFang SC','Microsoft YaHei',system-ui,sans-serif;}",
        ".sheet{max-width:920px;margin:28px auto;padding:44px 52px;background:#fbf8f2;border:1px solid #e0d6c6;border-radius:16px;}",
        "h1{font:700 32px/1.25 Georgia,'Songti SC',serif;margin:8px 0 4px;}",
        "h2{font:700 22px/1.3 Georgia,'Songti SC',serif;margin:30px 0 12px;padding-bottom:8px;border-bottom:1px solid #e0d6c6;}",
        "h3{font:700 18px/1.4 Georgia,'Songti SC',serif;margin:0 0 6px;}",
        ".kicker{font:600 11px/1.4 monospace;letter-spacing:.14em;color:#9c3320;text-transform:uppercase;}",
        ".meta{display:grid;grid-template-columns:repeat(2,1fr);gap:8px 24px;margin:20px 0;color:#6f6659;font-size:13px;}",
        ".meta strong{color:#1d1a15;}",
        ".pill{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;background:#e3ebe4;color:#3f5d4a;border:1px solid #c7d7ca;}",
        ".pill.amber{background:#f6ecd7;color:#9c6d1c;border-color:#e6d2a8;}",
        "table{width:100%;border-collapse:collapse;margin:10px 0 18px;font-size:13px;}",
        "th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #e0d6c6;vertical-align:top;}",
        "th{color:#6f6659;font-weight:600;background:#f3efe6;}",
        ".pain{padding:18px 20px;margin:14px 0;border:1px solid #e0d6c6;border-radius:12px;background:#f3efe6;}",
        ".score{display:inline-block;font:700 13px monospace;padding:2px 8px;border-radius:6px;background:#1d1a15;color:#fbf8f2;}",
        ".tag{display:inline-block;padding:2px 8px;margin:2px 6px 2px 0;border-radius:6px;background:#ece5d7;color:#3b342b;font-size:12px;}",
        "blockquote{margin:8px 0;padding:8px 12px;border-left:3px solid #c4462c;background:#fbf8f2;color:#3b342b;font-size:13px;}",
        "blockquote cite{display:block;margin-top:4px;color:#9a9082;font:11px monospace;font-style:normal;}",
        "ul{padding-left:20px;margin:8px 0;color:#6f6659;font-size:13px;}",
        ".summary{font-size:15px;color:#3b342b;background:#f3efe6;padding:14px 16px;border-radius:12px;}",
        "footer{margin-top:28px;padding-top:14px;border-top:1px solid #e0d6c6;color:#9a9082;font-size:12px;}",
        "@media print{body{background:#fff}.sheet{border:none;margin:0;max-width:none;padding:0}}",
        "</style></head><body><div class=\"sheet\">",
        f"<div class=\"kicker\">PAIN-POINT OPPORTUNITY REPORT</div>",
        f"<h1>{keyword} 痛点机会报告</h1>",
        f"<span class=\"pill {'amber' if status != 'complete' else ''}\">{_esc(status_label)}</span>",
        "<div class=\"meta\">",
        f"<div>生成时间：<strong>{_esc(doc.get('generated_at') or '—')}</strong></div>",
        f"<div>数据来源：<strong>{_esc(doc.get('source_used') or '—')}</strong></div>",
        f"<div>样本：<strong>{_esc(stats.get('notes', 0))} 篇笔记 / {_esc(stats.get('comments', 0))} 条评论</strong></div>",
        f"<div>实际进入分析语料：<strong>{_esc(format_corpus_usage_text(doc.get('corpus_usage')))}</strong></div>",
        *[
            f"<div>{_esc(label)}：<strong>{_esc(value)}</strong></div>"
            for label, value in analysis_plan_markdown_rows(doc.get("analysis_plan"))
        ],
        f"<div>质量分：<strong>{_esc(stats.get('quality_score', 0))}</strong></div>",
        f"<div>提示词版本：<strong>{_esc(doc.get('prompt_version') or '—')}</strong></div>",
        "</div>",
    ]
    if doc.get("summary"):
        parts.append(f"<div class=\"summary\">{_esc(doc.get('summary'))}</div>")

    parts.append("<h2>平台分解</h2>")
    if platform_stats:
        parts.append(
            "<table><thead><tr><th>平台</th><th>状态</th><th>笔记</th><th>评论</th>"
            "<th>有效评论</th><th>质量分</th><th>说明</th></tr></thead><tbody>"
        )
        status_map = {"ok": "达标", "degraded": "降级", "failed": "失败"}
        for item in platform_stats:
            if not isinstance(item, dict):
                continue
            label = item.get("label") or platform_label(str(item.get("platform") or ""))
            parts.append(
                "<tr>"
                f"<td><strong>{_esc(label)}</strong></td>"
                f"<td>{_esc(status_map.get(str(item.get('status')), item.get('status')))}</td>"
                f"<td>{_esc(item.get('notes', 0))}</td>"
                f"<td>{_esc(item.get('comments', 0))}</td>"
                f"<td>{_esc(item.get('effective_comments', 0))}</td>"
                f"<td>{_esc(item.get('quality_score', 0))}</td>"
                f"<td>{_esc(item.get('error') or '—')}</td>"
                "</tr>"
            )
        parts.append("</tbody></table>")
    else:
        parts.append("<p>本次任务没有平台统计。</p>")
    if summary.get("multi_platform"):
        consensus = summary.get("consensus") or []
        specific = summary.get("platform_specific") or []
        parts.append(
            "<p><strong>跨平台共识痛点：</strong>"
            + (
                _esc("、".join(f"#{item.get('rank')} {item.get('title')}" for item in consensus))
                or "无"
            )
            + "</p>"
        )
        parts.append(
            "<p><strong>平台特有痛点：</strong>"
            + (
                _esc(
                    "、".join(
                        f"#{item.get('rank')} {item.get('title')}（{platform_label(str(item.get('platform') or ''))}）"
                        for item in specific
                    )
                )
                or "无"
            )
            + "</p>"
        )
        if matrix:
            platform_names = summary.get("platforms") or []
            header = "<tr><th>痛点</th>" + "".join(
                f"<th>{_esc(platform_label(str(platform)))}</th>" for platform in platform_names
            ) + "<th>范围</th><th>差异解读</th></tr>"
            parts.append("<table><thead>" + header + "</thead><tbody>")
            scope_map = {"consensus": "跨平台共识", "platform_specific": "平台特有", "single_platform": "单平台"}
            for row in matrix:
                if not isinstance(row, dict):
                    continue
                counts = row.get("platform_counts") or {}
                shares = row.get("platform_shares") or {}
                cells = []
                for platform in platform_names:
                    count = counts.get(platform, 0)
                    if count:
                        share = round(float(shares.get(platform, 0)) * 100)
                        cells.append(f"<td>{count}（{share}%）</td>")
                    else:
                        cells.append("<td>—</td>")
                parts.append(
                    f"<tr><td><strong>#{_esc(row.get('rank'))} {_esc(row.get('title'))}</strong></td>"
                    + "".join(cells)
                    + f"<td>{_esc(scope_map.get(str(row.get('scope')), row.get('scope')))}</td>"
                    + f"<td>{_esc(row.get('platform_interpretation') or '—')}</td></tr>"
                )
            parts.append("</tbody></table>")

    pain_points = doc.get("pain_points") or []
    if pain_points:
        parts.append("<h2>痛点排行榜</h2>")
        for point in pain_points:
            if not isinstance(point, dict):
                continue
            parts.append(
                "<div class=\"pain\">"
                f"<h3>#{_esc(point.get('rank'))} {_esc(point.get('title'))} "
                f"<span class=\"score\">{_esc(point.get('opportunity_score'))}</span></h3>"
            )
            if point.get("description"):
                parts.append(f"<p>{_esc(point.get('description'))}</p>")
            tags = []
            if point.get("persona"):
                tags.append(f"人群：{point.get('persona')}")
            if point.get("scenario"):
                tags.append(f"场景：{point.get('scenario')}")
            tags.append(f"频次：{point.get('frequency')}")
            tags.append(f"强度：{point.get('intensity')}/5")
            tags.append(f"解决缺口：{point.get('solution_gap')}/5")
            if point.get("platform_scope") == "consensus":
                tags.append("跨平台共识")
            elif point.get("platform_scope") == "platform_specific":
                tags.append("平台特有")
            parts.append("".join(f"<span class=\"tag\">{_esc(tag)}</span>" for tag in tags))
            for ev in point.get("evidence") or []:
                if not isinstance(ev, dict):
                    continue
                kind = "评论" if ev.get("type") == "comment" else "笔记"
                parts.append(
                    f"<blockquote>{_esc(ev.get('quote'))}<cite>"
                    f"{_esc(platform_label(str(ev.get('platform') or 'xiaohongshu')))} · {kind} · {_esc(ev.get('id'))}"
                    "</cite></blockquote>"
                )
            parts.append("</div>")
    else:
        parts.append("<h2>痛点排行榜</h2><p>本次未生成结构化痛点榜单。</p>")

    excerpts = doc.get("excerpts") or []
    if excerpts:
        parts.append("<h2>匿名原文摘录</h2><ul>")
        for item in excerpts[:10]:
            if not isinstance(item, dict):
                continue
            kind = "评论" if item.get("type") == "comment" else "笔记"
            parts.append(
                f"<li>{_esc(platform_label(str(item.get('platform') or 'xiaohongshu')))} · {kind} "
                f"<code>{_esc(item.get('id'))}</code>（点赞 {_esc(item.get('likes', '—'))}）："
                f"{_esc(item.get('quote'))}</li>"
            )
        parts.append("</ul>")

    opportunities = doc.get("opportunities") or []
    if opportunities:
        parts.append("<h2>机会与内容选题建议</h2>")
        for index, opp in enumerate(opportunities, start=1):
            if not isinstance(opp, dict):
                continue
            parts.append(
                f"<div class=\"pain\"><h3>机会 {index}：{_esc(opp.get('title'))}</h3>"
                f"<p>{_esc(opp.get('rationale'))}</p>"
                f"<p class=\"tag\">目标人群：{_esc(opp.get('target_persona') or '—')}</p>"
                f"<p class=\"tag\">内容切入：{_esc(opp.get('content_angle') or '—')}</p></div>"
            )

    third_party_html = _third_party_html_section(doc)
    if third_party_html:
        parts.append(third_party_html)

    limitations = doc.get("limitations") or []
    parts.append("<h2>局限性与声明</h2><ul>")
    for item in limitations:
        parts.append(f"<li>{_esc(item)}</li>")
    parts.append(
        f"<li>{_esc(doc.get('disclaimer') or '本报告由 AI 辅助分析，仅基于样本，不代表全平台；请在决策前核实原始信息。')}</li>"
    )
    parts.append("</ul>")
    parts.append(
        f"<footer>报告 {_esc(doc.get('report_id') or '')} · 任务 {_esc(doc.get('task_id') or '')} · "
        "由 洞察台 InsightDeck 生成</footer>"
    )
    parts.append("</div></body></html>")
    return "\n".join(parts)


# ---------- 模板化报告渲染（pitfall / buying_compare / 通用新模板） ----------

def _md_evidence_lines(lines: list[str], item: dict[str, Any]) -> None:
    evidence = item.get("evidence") if isinstance(item.get("evidence"), list) else []
    if not evidence:
        lines.append("- 证据：证据不足")
        return
    lines.append("- 原文证据：")
    for ev in evidence:
        if not isinstance(ev, dict):
            continue
        kind = "评论" if ev.get("type") == "comment" else "笔记"
        quote = " ".join(str(ev.get("quote") or "").split())
        platform = platform_label(str(ev.get("platform") or "xiaohongshu"))
        lines.append(f"  > {quote} —— {kind}（{platform}） `{ev.get('id')}`")


def _render_pitfall_markdown_body(
    data: dict[str, Any], view: dict[str, Any], lines: list[str]
) -> None:
    pitfalls = view["pitfalls"]
    metrics = view["metrics"]
    lines.append("## 雷点排行")
    lines.append("")
    if pitfalls["main"]:
        for index, item in enumerate(pitfalls["main"], start=1):
            item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            score = item.get("score")
            score_text = str(score) if score is not None else "—"
            lines.append(
                f"### {index}. {item.get('title') or ''}"
                f"（{item_payload.get('risk_type') or item.get('category') or '其他'}，综合分 {score_text}）"
            )
            lines.append("")
            if item.get("summary"):
                lines.append(str(item["summary"]))
                lines.append("")
            lines.append(f"- 严重度：{item_payload.get('severity_label') or item.get('severity') or '—'}"
                         f"（均值 {item_payload.get('severity_mean', '—')} / 最高 {item_payload.get('severity_max', '—')}）")
            lines.append(
                f"- 频次：{item.get('frequency', 0)} 条独立证据；平台："
                f"{_platform_text(item_payload.get('platform_distribution')) or '—'}"
            )
            lines.append(
                f"- 涉及对象：{'、'.join(item_payload.get('objects') or []) or '—'}；"
                f"触发条件：{'、'.join(str(t.get('value') if isinstance(t, dict) else t) for t in (item_payload.get('triggers') or [])) or '—'}"
            )
            _md_evidence_lines(lines, item)
            lines.append("")
        if metrics.get("threshold_met") is False:
            lines.append("> 样本量未达完整门槛，以上仅作样本观察，不做严重度排序。")
            lines.append("")
    elif pitfalls["observation"]:
        lines.append("### 样本观察（样本量未达门槛）")
        lines.append("")
        for item in pitfalls["observation"]:
            lines.append(f"- {item.get('title') or ''}：{item.get('summary') or ''}")
            _md_evidence_lines(lines, item)
        lines.append("")
    else:
        if metrics.get("no_negative_samples"):
            lines.append("当前样本未发现集中雷点。")
        else:
            lines.append("本次样本未形成达到证据门槛的主排行雷点。")
        lines.append("")
    if pitfalls["individual"]:
        lines.append("### 个别提及")
        lines.append("")
        for item in pitfalls["individual"]:
            lines.append(f"- {item.get('title') or ''}：{item.get('summary') or ''}")
            _md_evidence_lines(lines, item)
        lines.append("")
    if pitfalls["reverse"]:
        lines.append("### 反向样本")
        lines.append("")
        for item in pitfalls["reverse"]:
            lines.append(f"- {item.get('title') or ''}：{item.get('summary') or ''}")
            _md_evidence_lines(lines, item)
        lines.append("")

    lines.append("## 对象分布")
    lines.append("")
    if view["objects"]:
        for item in view["objects"]:
            lines.append(f"### {item.get('title') or ''}")
            lines.append("")
            if item.get("summary"):
                lines.append(str(item["summary"]))
                lines.append("")
            _md_evidence_lines(lines, item)
            lines.append("")
    else:
        lines.append("本次未识别到可展示的对象分布。")
        lines.append("")

    lines.append("## 触发条件")
    lines.append("")
    if view["conditions"]:
        for item in view["conditions"]:
            lines.append(f"### {item.get('title') or ''}")
            lines.append("")
            if item.get("summary"):
                lines.append(str(item["summary"]))
                lines.append("")
            _md_evidence_lines(lines, item)
            lines.append("")
    else:
        lines.append("本次未发现出现 2 次及以上的触发条件。")
        lines.append("")

    lines.append("## 购前确认项")
    lines.append("")
    if view["checks"]:
        for index, item in enumerate(view["checks"], start=1):
            lines.append(f"{index}. {item.get('title') or ''}")
            if item.get("summary"):
                lines.append(f"   - {item.get('summary')}")
            lines.append("   - 证据：")
            for ev in item.get("evidence") or []:
                if not isinstance(ev, dict):
                    continue
                quote = " ".join(str(ev.get("quote") or "").split())
                kind = "评论" if ev.get("type") == "comment" else "笔记"
                lines.append(
                    f"     > {quote} —— {kind}（{platform_label(str(ev.get('platform') or 'xiaohongshu'))}） `{ev.get('id')}`"
                )
        lines.append("")
    else:
        lines.append("本次未生成购前确认项。")
        lines.append("")


def _render_compare_markdown_body(
    data: dict[str, Any], view: dict[str, Any], lines: list[str]
) -> None:
    rows = view["compare_rows"]
    dim_names = view["dimension_names"]
    lines.append("## 总览对比表")
    lines.append("")
    if rows:
        if dim_names:
            header = "| 对象 | 样本 | " + " | ".join(_cell(dim) for dim in dim_names) + " |"
            divider = "|---|---|" + "|".join("---" for _ in dim_names) + "|"
            lines.append(header)
            lines.append(divider)
            for row in rows:
                sample = (
                    "样本不足"
                    if row["sample_insufficient"]
                    else f"{row['matched_notes']} 篇笔记 / {row['matched_comments']} 条评论"
                )
                cells = []
                for cell in row["cells"]:
                    if cell["has_sample"]:
                        cells.append(
                            f"{cell['summary']}（{cell['tendency_label'] or '观察'}，{cell['mention_count']} 条证据）"
                        )
                    else:
                        cells.append("—")
                lines.append(
                    f"| {_cell(row['target'])} | {sample} | "
                    + " | ".join(_cell(text) for text in cells)
                    + " |"
                )
        else:
            lines.append("| 对象 | 样本 | 说明 |")
            lines.append("|---|---|---|")
            for row in rows:
                item = row["item"]
                sample = (
                    "样本不足"
                    if row["sample_insufficient"]
                    else f"{row['matched_notes']} 篇笔记 / {row['matched_comments']} 条评论"
                )
                lines.append(
                    f"| {_cell(row['target'])} | {sample} | {_cell(item.get('summary') or '—')} |"
                )
        lines.append("")
        lines.append("### 对象样本说明")
        lines.append("")
        for row in rows:
            item = row["item"]
            lines.append(f"- **{row['target']}**：{item.get('summary') or '—'}")
            if not row["sample_insufficient"] and item.get("evidence"):
                for ev in item.get("evidence") or []:
                    if not isinstance(ev, dict):
                        continue
                    quote = " ".join(str(ev.get("quote") or "").split())
                    lines.append(
                        f"  > {quote} —— {'评论' if ev.get('type') == 'comment' else '笔记'}"
                        f"（{platform_label(str(ev.get('platform') or 'xiaohongshu'))}） `{ev.get('id')}`"
                    )
        lines.append("")
    else:
        lines.append("本次没有可展示的对比对象。")
        lines.append("")

    lines.append("## 逐维度对比")
    lines.append("")
    if view["dimensions"]:
        for item in view["dimensions"]:
            item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            targets_payload = (
                item_payload.get("targets")
                if isinstance(item_payload.get("targets"), dict)
                else {}
            )
            lines.append(f"### {item.get('title') or item_payload.get('dimension') or ''}")
            lines.append("")
            if item.get("summary"):
                lines.append(str(item["summary"]))
                lines.append("")
            for target, detail in targets_payload.items():
                if not isinstance(detail, dict):
                    continue
                lines.append(
                    f"- **{target}**（{detail.get('tendency_label') or '观察'}，"
                    f"{detail.get('mention_count', 0)} 条独立证据）：{detail.get('summary') or '—'}"
                )
                pros = detail.get("pros") or []
                cons = detail.get("cons") or []
                if pros:
                    lines.append(f"  - 主要优点：{'；'.join(str(p) for p in pros[:3])}")
                if cons:
                    lines.append(f"  - 主要问题：{'；'.join(str(c) for c in cons[:3])}")
                if detail.get("price_texts"):
                    lines.append(f"  - 原文价格表达：{'；'.join(str(p) for p in detail.get('price_texts')[:3])}")
            _md_evidence_lines(lines, item)
            lines.append("")
    else:
        lines.append("当前样本尚未形成在两个及以上对象都有证据的对比维度。")
        lines.append("")

    lines.append("## 场景建议")
    lines.append("")
    if view["scenarios"]:
        for item in view["scenarios"]:
            lines.append(f"### {item.get('title') or ''}")
            lines.append("")
            if item.get("summary"):
                lines.append(str(item["summary"]))
                lines.append("")
            item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            recommendations = (
                item_payload.get("recommendations")
                if isinstance(item_payload.get("recommendations"), dict)
                else {}
            )
            for target, detail in recommendations.items():
                if isinstance(detail, dict):
                    lines.append(
                        f"- **{target}**（{detail.get('tendency_label') or '观察'}）：{detail.get('summary') or '—'}"
                    )
            _md_evidence_lines(lines, item)
            lines.append("")
    else:
        lines.append("没有明确的场景样本，本次未生成场景推荐。")
        lines.append("")

    lines.append("## 购前问题")
    lines.append("")
    if view["decisions"]:
        for index, item in enumerate(view["decisions"], start=1):
            lines.append(f"{index}. {item.get('title') or ''}")
            if item.get("summary"):
                lines.append(f"   - {item.get('summary')}")
            _md_evidence_lines(lines, item)
        lines.append("")
    else:
        lines.append("样本不足，本次未生成购前问题。")
        lines.append("")


_GENERIC_EMPTY_HINTS = {
    "pre_purchase": "当前样本未发现购前问题。",
    "usage": "当前样本未发现使用问题。",
    "after_sales": "当前样本未发现售后问题。",
    "objections": "当前样本未发现主要异议。",
    "personas": "当前样本未识别到可展示的人群画像。",
    "scenarios": "当前样本未形成可展示的使用场景。",
    "motivations": "当前样本未形成可展示的购买动机。",
    "decision_factors": "当前样本未形成可展示的决策因素。",
    "alternatives": "当前样本未形成可展示的替代方案。",
    "barriers": "当前样本未形成可展示的购买障碍。",
    "angles": "当前样本未提取到可展示的选题角度。",
    "title_patterns": "当前样本未提取到可展示的标题模式。",
    "structures": "当前样本未提取到可展示的内容结构。",
    "comment_questions": "当前样本未发现评论区高频问题。",
    "platform_notes": "当前样本未形成可展示的平台差异说明。",
    "must_have": "当前样本未提取到必须具备的功能需求。",
    "nice_to_have": "当前样本未提取到加分项需求。",
    "small_needs": "当前样本未提取到小众需求。",
    "complaints": "当前样本未提取到抱怨但无明确请求的表达。",
    "brands": "当前样本未识别到可展示的品牌实体。",
    "price_bands": "当前样本未出现带单位的明确价格表达。",
    "selling_points": "当前样本未识别到可展示的卖点表达。",
    "comparisons": "当前样本未出现同一条内容同时提及两个品牌的对比组合。",
    "overview_changes": "本次未生成舆情监控概览。",
    "new_topics": "本期未发现新增主题（需两期样本达标且存在基础上期快照）。",
    "rising_negative": "本期未发现负面样本上升的主题。",
    "platform_changes": "本期未发现平台样本分布变化，或当前平台缺少可展示证据。",
    "top_picks": "当前样本未形成达到独立证据门槛的推荐好物。",
    "by_recipient": "当前样本未形成可展示的对象/场景推荐分组。",
    "by_budget": "当前样本未形成可展示的预算分档推荐。",
    "shopping_tips": "当前样本未归纳出有原文证据支持的送礼建议与避坑提醒。",
}


def _generic_empty_hint(section_key: str, metrics: dict[str, Any]) -> str:
    if section_key == "by_recipient":
        unmatched_recipients = list(metrics.get("unmatched_recipients") or [])
        unmatched_occasions = list(metrics.get("unmatched_occasions") or [])
        if unmatched_recipients or unmatched_occasions:
            parts: list[str] = []
            if unmatched_recipients:
                parts.append("指定对象「" + "、".join(str(item) for item in unmatched_recipients) + "」")
            if unmatched_occasions:
                parts.append("指定场景/节日「" + "、".join(str(item) for item in unmatched_occasions) + "」")
            return "当前样本未找到与" + "、".join(parts) + "匹配的推荐条目，未生成对应分组。"
        if metrics.get("no_items"):
            return "当前样本未形成达到独立证据门槛的推荐好物，暂无对象/场景分组。"
    if section_key == "by_budget":
        if metrics.get("no_items"):
            return "当前样本未形成达到独立证据门槛的推荐好物，暂无预算分档。"
        if metrics.get("no_price_items"):
            return "当前样本的推荐条目未标注可解析的原文价格，已归入「未标注价格/需自行确认预算」。"
    if section_key == "top_picks" and metrics.get("no_items"):
        return "当前样本未形成达到独立证据门槛的推荐好物，未生成推荐清单。"
    if section_key == "positive_topics":
        if metrics.get("no_positive_samples"):
            return "当前样本未发现正向口碑主题（样本未覆盖的评价需另行核实）。"
        return "当前没有达到独立证据门槛的正向主题。"
    if section_key == "negative_topics":
        if metrics.get("no_negative_samples"):
            return "当前样本未发现负向口碑主题（样本未覆盖的反馈需另行核实）。"
        return "当前没有达到独立证据门槛的负向主题。"
    if section_key == "controversies":
        return "当前样本未出现同一主题正负独立样本并存的争议点。"
    if section_key == "platforms":
        return "本次未获得可展示的平台分布证据。"
    if section_key in _GENERIC_EMPTY_HINTS:
        return _GENERIC_EMPTY_HINTS[section_key]
    if metrics.get("threshold_met") is False:
        return "样本量未达到模板门槛，当前分区暂无主结论条目。"
    return "本分区暂无条目。"


def _md_generic_side_evidence(
    lines: list[str], label: str, evidence: Any
) -> None:
    items = [ev for ev in (evidence or []) if isinstance(ev, dict)]
    if not items:
        return
    lines.append(f"- {label}：")
    for ev in items:
        kind = "评论" if ev.get("type") == "comment" else "笔记"
        quote = " ".join(str(ev.get("quote") or "").split())
        platform = platform_label(str(ev.get("platform") or "xiaohongshu"))
        lines.append(f"  > {quote} —— {kind}（{platform}） `{ev.get('id')}`")


def _change_rate_text(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"，变化率 {round(float(value) * 100, 1)}%"
    return ""


def _delta_text(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = int(value) if float(value).is_integer() else float(value)
        return f"{number:+d}" if isinstance(number, int) else f"{number:+g}"
    return ""


def _md_generic_payload_lines(lines: list[str], payload: dict[str, Any]) -> None:
    dimension = payload.get("dimension")
    if dimension:
        lines.append(f"- 口碑维度：{dimension}")
    topic = payload.get("topic")
    if topic and topic != dimension:
        lines.append(f"- 主题：{topic}")
    if payload.get("is_shopping_tip") and payload.get("category"):
        lines.append(f"- 提醒类型：{payload.get('category')}")
    if payload.get("is_recommendation"):
        if payload.get("group_label"):
            lines.append(f"- 分组：{payload.get('group_label')}")
        if payload.get("suitable_for"):
            lines.append(
                "- 适合对象：" + "、".join(str(item) for item in payload.get("suitable_for") or [])
            )
        occasion_text = payload.get("occasion") or "、".join(
            str(item) for item in payload.get("occasions") or []
        )
        if occasion_text:
            lines.append(f"- 适用场景：{occasion_text}")
        price_text = payload.get("price_text") or ""
        price_texts = [str(item) for item in payload.get("price_texts") or [] if item]
        if price_text:
            price_line = f"- 原文价格：{price_text}"
            extra_prices = [text for text in price_texts if text != price_text]
            if extra_prices:
                price_line += f"（其他原文价格：{'、'.join(extra_prices[:4])}）"
            lines.append(price_line)
        elif payload.get("budget_band_label"):
            lines.append("- 原文价格：未标注")
        if payload.get("budget_band_label"):
            lines.append(f"- 预算档位：{payload.get('budget_band_label')}")
        if payload.get("budget_match") and payload.get("budget_match") != "not_specified":
            lines.append(f"- 预算匹配：{payload.get('budget_match_label')}")
        if payload.get("highlights"):
            lines.append("- 推荐亮点：")
            for highlight in payload.get("highlights") or []:
                lines.append(f"  - {highlight}")
        if payload.get("score_components"):
            components = payload.get("score_components") or {}
            component_text = "、".join(
                f"{key} {value}" for key, value in components.items()
            )
            lines.append(f"- 评分构成：{component_text}")
    if payload.get("change_label"):
        lines.append(f"- 变化类型：{payload.get('change_label')}")
    if payload.get("is_overview"):
        lines.append(
            f"- 样本对比：本期有效样本 {payload.get('current_samples', payload.get('samples', 0))} 条"
            f" · 上期 {payload.get('previous_samples', 0)} 条"
        )
        lines.append(
            f"- 主题统计：本期 {payload.get('current_topic_count', 0)} 个"
            f" · 新增 {payload.get('new_topic_count', 0)}"
            f" · 消失 {payload.get('disappeared_topic_count', 0)}"
            f" · 上升 {payload.get('rising_topic_count', 0)}"
            f" · 下降 {payload.get('falling_topic_count', 0)}"
            f" · 负面上升 {payload.get('rising_negative_count', 0)}"
            f" · 平台变化 {payload.get('platform_change_count', 0)}"
        )
        if payload.get("missing_platform_labels"):
            lines.append(
                "- 缺失平台："
                + "、".join(str(item) for item in payload.get("missing_platform_labels") or [])
            )
        if payload.get("disappeared_topics"):
            lines.append(
                "- 消失主题："
                + "、".join(str(item) for item in payload.get("disappeared_topics") or [])
            )
        if payload.get("platform_changes"):
            texts = []
            for row in payload.get("platform_changes") or []:
                if isinstance(row, dict):
                    texts.append(
                        f"{row.get('label') or platform_label(str(row.get('platform') or ''))} "
                        f"{row.get('previous_samples', 0)}→{row.get('current_samples', 0)}"
                    )
            if texts:
                lines.append("- 平台样本变化：" + "；".join(texts))
    if payload.get("current_count") is not None or payload.get("previous_count") is not None:
        cur = payload.get("current_count", 0)
        prev = payload.get("previous_count", 0)
        delta = payload.get("delta")
        delta_part = f"（Δ{_delta_text(delta)}）" if delta is not None else ""
        lines.append(
            f"- 频次变化：上期 {prev} 条 → 本期 {cur} 条{delta_part}{_change_rate_text(payload.get('change_rate'))}"
        )
    if (
        payload.get("negative_count") is not None
        and payload.get("previous_negative_count") is not None
    ):
        lines.append(
            f"- 负面样本：上期 {payload.get('previous_negative_count', 0)} 条"
            f" → 本期 {payload.get('negative_count', 0)} 条"
        )
    if (
        payload.get("current_sample_count") is not None
        or payload.get("previous_sample_count") is not None
    ):
        lines.append(
            f"- 平台有效样本：上期 {payload.get('previous_sample_count', 0)} 条"
            f" → 本期 {payload.get('current_sample_count', 0)} 条"
        )
    if payload.get("comparable") is False:
        lines.append("- 可比性：缺少上期成功快照或两期样本未达门槛，不输出涨跌结论")
    if payload.get("tendency_label"):
        lines.append(f"- 倾向：{payload.get('tendency_label')}")
    if "positive_count" in payload and "negative_count" in payload:
        ratio = payload.get("positive_ratio")
        ratio_text = (
            f"，正向占比 {round(float(ratio) * 100)}%"
            if isinstance(ratio, (int, float))
            else ""
        )
        lines.append(
            f"- 正负证据：正向 {payload.get('positive_count', 0)} 条 / "
            f"负向 {payload.get('negative_count', 0)} 条{ratio_text}"
        )
    if payload.get("question_type_label"):
        lines.append(f"- 问题类型：{payload.get('question_type_label')}")
    if payload.get("intent"):
        lines.append(f"- 问题意图：{payload.get('intent')}")
    if payload.get("question_variants"):
        lines.append(
            "- 常见问法："
            + "；".join(str(item) for item in payload.get("question_variants") or [])
        )
    if payload.get("objects"):
        lines.append(
            "- 涉及对象：" + "、".join(str(item) for item in payload.get("objects") or [])
        )
    if payload.get("answer_points"):
        lines.append("- 回答要点：")
        for point in payload.get("answer_points") or []:
            lines.append(f"  - {point}")
    if payload.get("cautions"):
        caution_label = "避坑提醒" if payload.get("is_recommendation") else "注意事项"
        lines.append(f"- {caution_label}：")
        for caution in payload.get("cautions") or []:
            lines.append(f"  - {caution}")
    if payload.get("representative_quote"):
        lines.append(f"- 代表原文：{payload.get('representative_quote')}")
    if payload.get("related_personas"):
        lines.append(
            "- 关联人群："
            + "、".join(str(item) for item in payload.get("related_personas") or [])
        )
    if payload.get("related_scenarios"):
        lines.append(
            "- 关联场景："
            + "、".join(str(item) for item in payload.get("related_scenarios") or [])
        )
    if payload.get("details"):
        lines.append(
            "- 样本描述：" + "；".join(str(item) for item in payload.get("details") or [])
        )
    elif payload.get("detail"):
        lines.append(f"- 样本描述：{payload.get('detail')}")
    top_dimensions = payload.get("top_dimensions")
    if isinstance(top_dimensions, list) and top_dimensions:
        texts = []
        for item in top_dimensions:
            if isinstance(item, dict):
                texts.append(f"{item.get('dimension') or ''} {item.get('count', '')}".strip())
            else:
                texts.append(str(item))
        lines.append("- 平台主要主题：" + "、".join(texts))
    distribution = payload.get("platform_distribution")
    if isinstance(distribution, dict) and distribution:
        lines.append(
            "- 平台分布："
            + "；".join(
                f"{platform_label(str(platform))} {count}"
                for platform, count in distribution.items()
                if count
            )
        )
    if payload.get("angle"):
        lines.append(f"- 选题角度：{payload.get('angle')}")
    if payload.get("title_pattern_label") or payload.get("title_pattern"):
        lines.append(
            f"- 标题模式：{payload.get('title_pattern_label') or payload.get('title_pattern')}"
        )
    if payload.get("title_examples"):
        lines.append(
            "- 短标题样例：" + "；".join(str(item) for item in payload.get("title_examples") or [])
        )
    structure = payload.get("structure")
    if isinstance(structure, dict) and structure:
        lines.append(
            "- 内容结构："
            f"开头「{structure.get('opening') or '未标注'}」、"
            f"对比对象「{structure.get('comparison_object') or '无'}」、"
            f"验证方式「{structure.get('verification') or '未标注'}」、"
            f"结论类型「{structure.get('conclusion') or '未标注'}」"
        )
    interaction_note = payload.get("interaction_note") or payload.get("interaction_summary")
    if interaction_note:
        lines.append(f"- 同平台互动备注：{interaction_note}")
    interaction = payload.get("interaction_by_platform")
    if isinstance(interaction, dict) and interaction:
        texts = []
        for platform, info in interaction.items():
            if not isinstance(info, dict):
                continue
            part = f"{platform_label(str(platform))}：笔记 {info.get('note_count', 0)} 篇"
            if info.get("avg_liked") is not None:
                part += (
                    f"，均赞 {info.get('avg_liked')}、均藏 {info.get('avg_collected')}、"
                    f"均评 {info.get('avg_commented')}"
                )
            if info.get("avg_comment_likes") is not None:
                part += f"，评论均赞 {info.get('avg_comment_likes')}"
            texts.append(part)
        if texts:
            lines.append("- 同平台互动（不跨平台相加）：" + "；".join(texts))
    if payload.get("note_count") is not None or payload.get("comment_count") is not None:
        platform_line = (
            f"- 平台样本：笔记 {payload.get('note_count', 0)} 篇、"
            f"评论 {payload.get('comment_count', 0)} 条"
        )
        if payload.get("missing_transcript_count"):
            platform_line += f"，缺字幕 {payload.get('missing_transcript_count')} 篇"
        lines.append(platform_line)
    if payload.get("top_title_patterns"):
        lines.append(
            "- 平台常见标题模式："
            + "、".join(str(item) for item in payload.get("top_title_patterns") or [])
        )
    if payload.get("top_angles"):
        lines.append(
            "- 平台高频选题：" + "、".join(str(item) for item in payload.get("top_angles") or [])
        )
    if payload.get("common_expression"):
        lines.append(f"- 平台常见表达：{payload.get('common_expression')}")
    if payload.get("top_notes"):
        texts = []
        for entry in payload.get("top_notes") or []:
            if isinstance(entry, dict):
                texts.append(
                    f"{entry.get('note_id')} 第 {entry.get('rank')} 名（赞 {entry.get('liked', 0)}）"
                )
            else:
                texts.append(str(entry))
        if texts:
            lines.append("- 平台内互动排序：" + "；".join(texts))
    if payload.get("need_type_label"):
        lines.append(f"- 需求类型：{payload.get('need_type_label')}")
    if payload.get("priority_label"):
        lines.append(
            f"- 需求优先级：{payload.get('priority_label')}（{payload.get('priority_score', '—')} 分）"
        )
    if payload.get("willingness_label"):
        explicit_text = "" if payload.get("willingness_explicit") else "（原文未显式表达）"
        lines.append(f"- 意愿强度：{payload.get('willingness_label')}{explicit_text}")
    if payload.get("urgency_label"):
        lines.append(f"- 紧急程度：{payload.get('urgency_label')}")
    if payload.get("scenarios"):
        lines.append(
            "- 关联场景：" + "、".join(str(item) for item in payload.get("scenarios") or [])
        )
    if payload.get("personas"):
        lines.append(
            "- 目标人群：" + "、".join(str(item) for item in payload.get("personas") or [])
        )
    if payload.get("current_alternatives"):
        lines.append(
            "- 现有替代："
            + "、".join(str(item) for item in payload.get("current_alternatives") or [])
        )
    if payload.get("complaint_points"):
        lines.append(
            "- 不满点：" + "；".join(str(item) for item in payload.get("complaint_points") or [])
        )
    if payload.get("brand"):
        brand_line = f"- 品牌：{payload.get('brand')}"
        if payload.get("aliases"):
            brand_line += f"（别名：{'、'.join(str(item) for item in payload.get('aliases') or [])}）"
        lines.append(brand_line)
    if payload.get("brand") and payload.get("mention_count") is not None:
        mention_line = f"- 提及样本：{payload.get('mention_count')} 条独立样本"
        share = payload.get("share_of_brand_mentions")
        if isinstance(share, (int, float)):
            mention_line += f"，占样本内品牌提及 {round(float(share) * 100)}%"
        lines.append(mention_line)
    if payload.get("price_band_label"):
        price_line = f"- 价位带：{payload.get('price_band_label')}"
        if payload.get("price_min") is not None and payload.get("price_max") is not None:
            price_line += f"（原文价格范围 {payload.get('price_min')}–{payload.get('price_max')} 元）"
        lines.append(price_line)
    if payload.get("price_expressions"):
        texts = []
        for entry in payload.get("price_expressions") or []:
            if isinstance(entry, dict):
                count = entry.get("count")
                texts.append(f"{entry.get('text')} ×{count}" if count else str(entry.get("text")))
            else:
                texts.append(str(entry))
        lines.append("- 原文价格表达：" + "、".join(texts[:10]))
    if payload.get("selling_point"):
        selling_line = f"- 卖点：{payload.get('selling_point')}"
        if payload.get("brands"):
            selling_line += f"（涉及品牌：{'、'.join(str(item) for item in payload.get('brands') or [])}）"
        lines.append(selling_line)
    if payload.get("pair_label"):
        lines.append(
            f"- 对比组合：{payload.get('pair_label')} · 共现 {payload.get('cooccurrence_count', 0)} 条独立样本"
        )
    if payload.get("market_share_disclaimer"):
        lines.append(f"- 口径声明：{payload.get('market_share_disclaimer')}")
    if payload.get("price_source") == "original_text_only":
        lines.append("- 价格口径：仅展示原文价格表达并按区间分档，不推算官方价格")
    _md_generic_side_evidence(lines, "正向证据", payload.get("positive_evidence"))
    _md_generic_side_evidence(lines, "负向证据", payload.get("negative_evidence"))


def _render_generic_markdown_body(view: dict[str, Any], lines: list[str]) -> None:
    metrics = view.get("metrics") or {}
    for section in view["sections"]:
        title = section.get("title") or section.get("key") or "内容"
        lines.append(f"## {title}")
        lines.append("")
        items = section.get("items") if isinstance(section.get("items"), list) else []
        if not items:
            lines.append(_generic_empty_hint(str(section.get("key") or ""), metrics))
            lines.append("")
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            heading = str(item.get("title") or "")
            if item.get("category"):
                heading = f"{heading}（{item.get('category')}）"
            lines.append(f"### {heading}")
            lines.append("")
            if item.get("summary"):
                lines.append(str(item["summary"]))
                lines.append("")
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            tags: list[str] = []
            if payload.get("tier_label"):
                tags.append(str(payload.get("tier_label")))
            for tag in item.get("tags") or []:
                if tag and str(tag) not in tags:
                    tags.append(str(tag))
            if tags:
                lines.append("- 标记：" + "、".join(tags))
            if item.get("frequency"):
                lines.append(f"- 独立证据：{item.get('frequency')} 条")
            if item.get("score") is not None:
                lines.append(f"- 综合分：{item.get('score')}")
            _md_generic_payload_lines(lines, payload)
            _md_evidence_lines(lines, item)
            lines.append("")


def _md_company_evidence_lines(
    lines: list[str], label: str, evidence_list: Any, *, limit: int = 3
) -> None:
    items = [item for item in (evidence_list or []) if isinstance(item, dict)]
    if not items:
        return
    shown = items[:limit]
    lines.append(f"- {label}原文（示例 {len(shown)}/{len(items)} 条，完整证据见 JSON/网页）：")
    for ev in shown:
        platform = platform_label(str(ev.get("platform") or "xiaohongshu"))
        kind = "评论" if ev.get("type") == "comment" else "笔记"
        quote = " ".join(str(ev.get("quote") or "").split())[:160]
        lines.append(f"  - [{platform} {kind} `{ev.get('id')}`] {quote}")


def _render_company_reputation_markdown_body(
    view: dict[str, Any], lines: list[str]
) -> None:
    metrics = view.get("metrics") if isinstance(view.get("metrics"), dict) else {}
    facts = metrics.get("company_facts") if isinstance(metrics.get("company_facts"), dict) else {}

    lines.append("> 本报告由 AI 辅助生成，仅基于公开样本与已标注来源的公开工商信息，不构成法律评价、质量鉴定或录用建议。")
    lines.append("")
    lines.append("## 公司基本面（工商信息）")
    lines.append("")
    if not facts.get("available"):
        lines.append("本次未查询或未填写工商信息；可在任务详情页手动核验后重新生成报告。")
        lines.append("")
    else:
        lines.append(
            f"- 核验状态：**{facts.get('verification_status_label') or '未查询/待核验'}**"
            f"（查询方式：{facts.get('query_mode') or '—'}；最近更新：{facts.get('updated_at') or '—'}）"
        )
        if facts.get("verified_at"):
            lines.append(f"- 人工核验时间：{facts.get('verified_at')}")
        lines.append("")
        lines.append("| 字段 | 值 | 状态 |")
        lines.append("|---|---|---|")
        status_label = str(facts.get("verification_status_label") or "未查询/待核验")
        for field in facts.get("fields") or []:
            if not isinstance(field, dict):
                continue
            value = field.get("value") or "—"
            state = "待核验/未填写" if field.get("missing") else str(
                field.get("status_label") or status_label
            )
            if field.get("source_url"):
                state += f"（[来源]({field.get('source_url')})）"
            lines.append(f"| {_cell(field.get('label'))} | {_cell(value)} | {_cell(state)} |")
        lines.append("")
        shareholders = facts.get("shareholders") or []
        if shareholders:
            lines.append("### 股东信息（以官方公示为准）")
            lines.append("")
            lines.append("| 股东 | 持股比例 | 认缴出资 | 实缴出资 | 来源 |")
            lines.append("|---|---|---|---|---|")
            for item in shareholders:
                if not isinstance(item, dict):
                    continue
                lines.append(
                    f"| {_cell(item.get('name'))} | {_cell(item.get('ratio') or '—')} "
                    f"| {_cell(item.get('subscribed_capital') or '—')} | {_cell(item.get('paid_in_capital') or '—')} "
                    f"| {_cell(item.get('source_url') or '—')} |"
                )
            lines.append("")
        personnel = facts.get("key_personnel") or []
        if personnel:
            lines.append("### 主要人员（公开登记信息）")
            lines.append("")
            for item in personnel:
                if isinstance(item, dict):
                    lines.append(f"- {item.get('name') or '—'}：{item.get('position') or '—'}")
            lines.append("")
        risks = facts.get("risk_items") or []
        if risks:
            lines.append("### 待核实风险线索")
            lines.append("")
            for item in risks:
                if not isinstance(item, dict):
                    continue
                source = item.get("source_url") or ""
                lines.append(
                    f"- [{item.get('type') or '待核实信号'}] {item.get('title') or '—'}"
                    f"（{item.get('date') or '日期未知'}；{item.get('status') or '待核验'}）"
                    + (f" 来源：{source}" if source else "")
                )
            lines.append("")
        sources = facts.get("sources") or []
        if sources:
            lines.append("### 公开信息来源（网页搜索候选需核对官方公示）")
            lines.append("")
            for source in sources[:10]:
                if not isinstance(source, dict):
                    continue
                title = source.get("title") or source.get("url") or "来源"
                meta = " · ".join(
                    str(value)
                    for value in (source.get("publisher"), source.get("published_at"), source.get("accessed_at"))
                    if value
                )
                source_url = source.get("url")
                title_md = f"[{title}]({source_url})" if source_url else title
                lines.append(
                    f"- {title_md}"
                    + (f"（{meta}）" if meta else "")
                    + (f"：{source.get('note')}" if source.get("note") else "")
                )
            lines.append("")
        lines.append("> 工商信息以国家企业信用信息公示系统等官方公开信息为准；认缴注册资本不等于实缴资本或公司实力。")
        lines.append("")

    lines.append("## 职场维度与争议点")
    lines.append("")
    dimensions_section = next(
        (section for section in view.get("sections") or [] if section.get("key") == "dimensions"),
        None,
    )
    dimension_items = (dimensions_section or {}).get("items") or []
    if not dimension_items:
        lines.append("当前样本未形成可展示的职场维度结果。")
        lines.append("")
    for item in dimension_items:
        if not isinstance(item, dict):
            continue
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        lines.append(f"### {item.get('title') or payload.get('dimension_label') or '职场维度'}")
        lines.append("")
        lines.append(str(item.get("summary") or "—"))
        lines.append("")
        if payload:
            lines.append(
                f"- 证据统计：正向 {payload.get('positive_count', 0)} 条 / 负向 {payload.get('negative_count', 0)} 条"
                f" / 中性或混合 {payload.get('neutral_count', 0)} 条；独立证据 {payload.get('total_evidence', 0)} 条"
                + (
                    f"；正向占比 {payload.get('positive_ratio')}%"
                    if payload.get("positive_ratio") is not None
                    else ""
                )
            )
            topics = payload.get("topics") or []
            if topics:
                topic_text = "；".join(
                    f"{topic.get('topic')}（{ {'positive': '正向', 'negative': '负向', 'neutral': '中性', 'mixed': '混合'}.get(str(topic.get('stance')), '观察') }）"
                    for topic in topics[:5]
                    if isinstance(topic, dict) and topic.get("topic")
                )
                if topic_text:
                    lines.append(f"- 主要主题：{topic_text}")
            if payload.get("department_counts"):
                dept_text = "、".join(
                    f"{key} {value} 条" for key, value in payload["department_counts"].items()
                )
                lines.append(f"- 涉及部门/岗位：{dept_text}")
        _md_company_evidence_lines(lines, "正向", payload.get("positive_evidence"))
        _md_company_evidence_lines(lines, "负向", payload.get("negative_evidence"))
        _md_company_evidence_lines(lines, "中性", payload.get("neutral_evidence"))
        lines.append("")

    lines.append("## 面试前问题清单")
    lines.append("")
    questions_section = next(
        (section for section in view.get("sections") or [] if section.get("key") == "interview_questions"),
        None,
    )
    question_items = (questions_section or {}).get("items") or []
    if not question_items:
        lines.append("当前样本未生成面试问题清单；可结合报告中的争议维度自行准备核实问题。")
        lines.append("")
    for index, item in enumerate(question_items, start=1):
        if not isinstance(item, dict):
            continue
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        lines.append(f"{index}. **{item.get('title') or ''}**")
        if item.get("summary"):
            lines.append(f"   - 依据：{item.get('summary')}")
        if payload.get("follow_up"):
            lines.append(f"   - 可追问：{payload.get('follow_up')}")
        lines.append("")


def _render_template_markdown(doc: Any) -> str:
    data = normalize_report_doc(doc)
    view = template_report_view(data)
    status_label = "完整报告" if data.get("status") == "complete" else "部分结果（降级）"
    lines: list[str] = [f"# {data.get('keyword') or ''} {data.get('template_name')}", ""]
    lines.append(f"- 任务 ID：`{data.get('task_id') or ''}`")
    lines.append(
        f"- 模板：{data.get('template_name')} v{data.get('template_version')}（`{data.get('template_id')}`）"
    )
    if data.get("template_params"):
        lines.append(
            "- 模板参数：" + json.dumps(data["template_params"], ensure_ascii=False)
        )
    lines.append(f"- 生成时间：{data.get('generated_at') or ''}")
    lines.append(f"- 报告状态：{status_label}")
    marker_template_id = str(data.get("template_id") or "")
    if marker_template_id == "company_reputation":
        lines.append(
            f"- AI 生成标识：本报告由 AI 辅助生成（生成时间：{data.get('generated_at') or ''}；"
            f"报告编号：{data.get('report_id') or ''}；生成工具：洞察台 InsightDeck）"
        )
    if data.get("prompt_version"):
        lines.append(f"- 提示词版本：{data.get('prompt_version')}")
    lines.append(f"- 数据来源：{data.get('source_used') or '无'}")
    stats = data.get("stats") or {}
    lines.append(
        f"- 样本质量分：{stats.get('quality_score', 0)}。状态：{'降级' if data.get('degraded') else '正常'}"
        f"（{FALLBACK_LABELS.get(str(data.get('fallback_reason') or 'NONE'), str(data.get('fallback_reason') or 'NONE'))}）"
    )
    lines.append("")

    if view["warnings"]:
        lines.append("## 降级与提示")
        lines.append("")
        for warning in view["warnings"]:
            lines.append(f"- {warning}")
        lines.append("")

    lines.append("## 样本说明")
    lines.append("")
    lines.append("| 项目 | 数值 |")
    lines.append("|---|---|")
    lines.append(f"| 有效笔记数 | {stats.get('notes', 0)} |")
    lines.append(f"| 评论总数 | {stats.get('comments', 0)} |")
    lines.append(f"| 去重后有效评论 | {stats.get('effective_comments', 0)} |")
    lines.append(
        f"| 实际进入分析语料 | {_cell(format_corpus_usage_text(data.get('corpus_usage')))} |"
    )
    for label, value in analysis_plan_markdown_rows(data.get("analysis_plan")):
        lines.append(f"| {_cell(label)} | {_cell(value)} |")
    lines.append(f"| 质量总分 | {stats.get('quality_score', 0)} |")
    lines.append(
        f"| 重复率 / 噪声率 | {stats.get('duplicate_ratio', 0)} / {stats.get('noise_ratio', 0)} |"
    )
    lines.append(
        f"| 内容陈旧 / 语料截断 | {'是' if stats.get('stale') else '否'} / {'是' if stats.get('truncated') else '否'} |"
    )
    lines.append("")

    platform_stats = data.get("platform_stats") or []
    if platform_stats:
        lines.append("## 平台分解")
        lines.append("")
        lines.append("| 平台 | 笔记 | 评论 | 有效评论 | 质量分 | 状态 |")
        lines.append("|---|---|---|---|---|---|")
        status_labels = {"ok": "达标", "degraded": "降级", "failed": "失败"}
        for item in platform_stats:
            if not isinstance(item, dict):
                continue
            label = item.get("label") or platform_label(str(item.get("platform") or ""))
            lines.append(
                f"| {_cell(label)} | {_cell(item.get('notes', 0))} | {_cell(item.get('comments', 0))} "
                f"| {_cell(item.get('effective_comments', 0))} | {_cell(item.get('quality_score', 0))} "
                f"| {_cell(status_labels.get(str(item.get('status')), item.get('status')))} |"
            )
        lines.append("")

    lines.append("## 核心结论")
    lines.append("")
    lines.append(data.get("summary") or "本次未生成摘要。")
    lines.append("")

    template_id = str(data.get("template_id") or "")
    if template_id == "pitfall":
        _render_pitfall_markdown_body(data, view, lines)
    elif template_id == "buying_compare":
        _render_compare_markdown_body(data, view, lines)
    elif template_id == "company_reputation":
        _render_company_reputation_markdown_body(view, lines)
    else:
        _render_generic_markdown_body(view, lines)

    excerpts = data.get("excerpts") or []
    if excerpts:
        lines.append("## 匿名原文摘录")
        lines.append("")
        for index, item in enumerate(excerpts, start=1):
            if not isinstance(item, dict):
                continue
            kind = "评论" if item.get("type") == "comment" else "笔记"
            quote = " ".join(str(item.get("quote") or "").split())
            lines.append(
                f"{index}. {kind}（{platform_label(str(item.get('platform') or 'xiaohongshu'))}）"
                f" `{item.get('id')}`：{quote}"
            )
        lines.append("")

    _append_third_party_markdown(data, lines)

    lines.append("## 局限性与声明")
    lines.append("")
    limitations = list(data.get("limitations") or [])
    for extra in data["template_payload"].get("limitations") or []:
        if extra and extra not in limitations:
            limitations.append(extra)
    for item in limitations:
        lines.append(f"- {item}")
    lines.append(f"- {data.get('disclaimer')}")
    lines.append("")

    lines.append("## 采集统计")
    lines.append("")
    llm = data.get("llm") or {}
    models_used = llm.get("models_used") or []
    lines.append("| 项目 | 数值 |")
    lines.append("|---|---|")
    lines.append(f"| LLM 模型 | {_cell('、'.join(str(m) for m in models_used) or '未调用')} |")
    lines.append(f"| LLM 调用次数 | {llm.get('calls', 0)} |")
    lines.append(
        f"| 输入 / 输出 token | {llm.get('prompt_tokens', 0)} / {llm.get('completion_tokens', 0)} |"
    )
    lines.append(f"| 是否使用备用模型 | {'是' if llm.get('fallback_used') else '否'} |")
    lines.append(
        f"| 降级标记 | 采集：{'是' if data.get('degraded') else '否'}；分析：{'是' if llm.get('degraded') else '否'} |"
    )
    lines.append("")
    footer_ai = (
        " · 本报告由 AI 辅助生成，不构成法律评价、质量鉴定、录用建议或投资建议"
        if str(data.get("template_id") or "") == "company_reputation"
        else ""
    )
    lines.append(
        f"> 报告 {data.get('report_id') or ''} · 任务 {data.get('task_id') or ''} · 由 洞察台 InsightDeck 生成{footer_ai}"
    )
    lines.append("")
    return "\n".join(lines)


def _render_pitfall_csv(doc: Any) -> str:
    data = normalize_report_doc(doc)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "risk_type",
            "title",
            "tier",
            "severity",
            "severity_max",
            "severity_mean",
            "frequency",
            "platforms",
            "evidence_count",
            "score",
            "objects",
            "triggers",
            "summary",
            "evidence",
        ]
    )
    view = template_report_view(data)
    pitfalls_section = view["sections_by_key"].get("pitfalls") or {}
    items = pitfalls_section.get("items") or []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        tier = item_payload.get("tier") or (
            "reverse" if item.get("item_type") == "reverse_sample" else "main"
        )
        if tier == "observation":
            tier = "observation"
        objects = "; ".join(str(obj) for obj in (item_payload.get("objects") or []))
        triggers = "; ".join(
            str(trig.get("value") if isinstance(trig, dict) else trig)
            for trig in (item_payload.get("triggers") or [])
        )
        evidence_items = item.get("evidence") if isinstance(item.get("evidence"), list) else []
        writer.writerow(
            [
                item_payload.get("risk_type") or item.get("category") or "",
                item.get("title") or "",
                tier,
                item_payload.get("severity_label") or item.get("severity") or "",
                item_payload.get("severity_max", ""),
                item_payload.get("severity_mean", ""),
                item.get("frequency", item_payload.get("independent_evidence_count", 0)),
                _platform_text(item_payload.get("platform_distribution")),
                len(evidence_items),
                "" if item.get("score") is None else item.get("score"),
                objects,
                triggers,
                item.get("summary") or "",
                _evidence_text(evidence_items),
            ]
        )
    return "\ufeff" + buffer.getvalue()


def _render_compare_csv(doc: Any) -> str:
    data = normalize_report_doc(doc)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "target",
            "dimension",
            "tendency",
            "tendency_label",
            "comparable",
            "mention_count",
            "evidence_count",
            "matched_notes",
            "matched_comments",
            "sample_insufficient",
            "summary",
            "pros",
            "cons",
            "platforms",
            "evidence",
        ]
    )
    view = template_report_view(data)
    rows = view["compare_rows"]
    if rows:
        for row in rows:
            item = row["item"]
            item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            dims = (
                item_payload.get("dimensions")
                if isinstance(item_payload.get("dimensions"), dict)
                else {}
            )
            if not dims:
                writer.writerow(
                    [
                        row["target"],
                        "",
                        "",
                        "",
                        "",
                        0,
                        0,
                        row["matched_notes"],
                        row["matched_comments"],
                        "true" if row["sample_insufficient"] else "false",
                        item.get("summary") or "",
                        "",
                        "",
                        "",
                        _evidence_text(item.get("evidence")),
                    ]
                )
                continue
            ordered = [dim for dim in view["dimension_names"] if dim in dims] + [
                dim for dim in dims if dim not in view["dimension_names"]
            ]
            for dim in ordered:
                detail = dims.get(dim)
                if not isinstance(detail, dict):
                    continue
                writer.writerow(
                    [
                        row["target"],
                        dim,
                        detail.get("tendency") or "",
                        detail.get("tendency_label") or "",
                        "true" if detail.get("comparable") else "false",
                        detail.get("mention_count", 0),
                        detail.get("evidence_count", 0),
                        row["matched_notes"],
                        row["matched_comments"],
                        "true" if row["sample_insufficient"] else "false",
                        detail.get("summary") or "",
                        "；".join(str(p) for p in (detail.get("pros") or [])),
                        "；".join(str(c) for c in (detail.get("cons") or [])),
                        _platform_text(detail.get("platform_distribution")),
                        _evidence_text(detail.get("evidence") or []),
                    ]
                )
        return "\ufeff" + buffer.getvalue()
    # 兜底：从 dimensions section 平铺
    for item in view["dimensions"]:
        item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        targets_payload = (
            item_payload.get("targets")
            if isinstance(item_payload.get("targets"), dict)
            else {}
        )
        for target, detail in targets_payload.items():
            if not isinstance(detail, dict):
                continue
            writer.writerow(
                [
                    target,
                    item_payload.get("dimension") or item.get("title") or "",
                    detail.get("tendency") or "",
                    detail.get("tendency_label") or "",
                    "true",
                    detail.get("mention_count", 0),
                    detail.get("evidence_count", 0),
                    "",
                    "",
                    "false",
                    detail.get("summary") or "",
                    "；".join(str(p) for p in (detail.get("pros") or [])),
                    "；".join(str(c) for c in (detail.get("cons") or [])),
                    _platform_text(detail.get("platform_distribution")),
                    _evidence_text(detail.get("evidence") or []),
                ]
            )
    return "\ufeff" + buffer.getvalue()


def _render_recommendation_csv(doc: Any) -> str:
    data = normalize_report_doc(doc)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "section",
            "item_type",
            "item_key",
            "title",
            "summary",
            "category",
            "suitable_for",
            "occasion",
            "price_text",
            "budget_band",
            "highlights",
            "cautions",
            "frequency",
            "score",
            "platforms",
            "evidence_count",
            "evidence",
        ]
    )
    for section in data["template_payload"].get("sections") or []:
        if not isinstance(section, dict):
            continue
        section_key = str(section.get("key") or section.get("title") or "")
        items = section.get("items") if isinstance(section.get("items"), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            evidence_items = (
                item.get("evidence") if isinstance(item.get("evidence"), list) else []
            )
            suitable_for = item_payload.get("suitable_for") or []
            occasion = item_payload.get("occasion") or "、".join(
                str(value) for value in (item_payload.get("occasions") or [])
            )
            highlights = item_payload.get("highlights") or []
            cautions = item_payload.get("cautions") or []
            writer.writerow(
                [
                    section_key,
                    item.get("item_type") or "",
                    item.get("item_key") or "",
                    item.get("title") or "",
                    item.get("summary") or "",
                    item.get("category") or "",
                    "、".join(str(value) for value in suitable_for),
                    occasion,
                    item_payload.get("price_text") or "",
                    item_payload.get("budget_band_label") or "",
                    "；".join(str(value) for value in highlights),
                    "；".join(str(value) for value in cautions),
                    item.get("frequency") or 0,
                    "" if item.get("score") is None else item.get("score"),
                    _platform_text(item_payload.get("platform_distribution")),
                    len(evidence_items),
                    _evidence_text(evidence_items),
                ]
            )
    return "\ufeff" + buffer.getvalue()


def _render_generic_template_csv(doc: Any) -> str:
    data = normalize_report_doc(doc)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "section",
            "item_type",
            "item_key",
            "title",
            "summary",
            "entity",
            "category",
            "severity",
            "frequency",
            "score",
            "platforms",
            "evidence_count",
            "evidence",
        ]
    )
    for section in data["template_payload"].get("sections") or []:
        if not isinstance(section, dict):
            continue
        section_key = str(section.get("key") or section.get("title") or "")
        items = section.get("items") if isinstance(section.get("items"), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            evidence_items = (
                item.get("evidence") if isinstance(item.get("evidence"), list) else []
            )
            writer.writerow(
                [
                    section_key,
                    item.get("item_type") or "",
                    item.get("item_key") or "",
                    item.get("title") or "",
                    item.get("summary") or "",
                    item.get("entity") or "",
                    item.get("category") or "",
                    item.get("severity") or "",
                    item.get("frequency") or 0,
                    "" if item.get("score") is None else item.get("score"),
                    _platform_text(item_payload.get("platform_distribution")),
                    len(evidence_items),
                    _evidence_text(evidence_items),
                ]
            )
    return "\ufeff" + buffer.getvalue()


def _html_evidence(item: dict[str, Any]) -> str:
    evidence = item.get("evidence") if isinstance(item.get("evidence"), list) else []
    if not evidence:
        return '<p class="tag">证据不足</p>'
    parts: list[str] = []
    for ev in evidence:
        if not isinstance(ev, dict):
            continue
        kind = "评论" if ev.get("type") == "comment" else "笔记"
        parts.append(
            f"<blockquote>{_esc(ev.get('quote'))}<cite>"
            f"{_esc(platform_label(str(ev.get('platform') or 'xiaohongshu')))} · {kind} · "
            f"{_esc(ev.get('id'))}</cite></blockquote>"
        )
    return "".join(parts)


def _html_item_card(item: dict[str, Any], heading_prefix: str = "") -> str:
    item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    title = f"{heading_prefix}{item.get('title') or ''}"
    tags: list[str] = []
    if item_payload.get("risk_type") or item.get("category"):
        tags.append(f"类型：{item_payload.get('risk_type') or item.get('category')}")
    if item_payload.get("tier_label"):
        tags.append(str(item_payload.get("tier_label")))
    if item_payload.get("severity_label") or item.get("severity"):
        tags.append(f"严重度：{item_payload.get('severity_label') or item.get('severity')}")
    if item.get("frequency"):
        tags.append(f"频次：{item.get('frequency')}")
    if item.get("score") is not None:
        tags.append(f"综合分：{item.get('score')}")
    platforms = _platform_text(item_payload.get("platform_distribution"))
    if platforms:
        tags.append(f"平台：{platforms}")
    for tag in item.get("tags") or []:
        if tag and str(tag) not in tags:
            tags.append(str(tag))
    parts = [f'<div class="pain"><h3>{_esc(title)}</h3>']
    if item.get("summary"):
        parts.append(f"<p>{_esc(item.get('summary'))}</p>")
    if tags:
        parts.append(
            "".join(f'<span class="tag">{_esc(tag)}</span>' for tag in tags)
        )
    parts.append(_html_evidence(item))
    parts.append("</div>")
    return "".join(parts)


def _html_quote(ev: dict[str, Any]) -> str:
    kind = "评论" if ev.get("type") == "comment" else "笔记"
    return (
        f"<blockquote>{_esc(ev.get('quote'))}<cite>"
        f"{_esc(platform_label(str(ev.get('platform') or 'xiaohongshu')))} · {kind} · "
        f"{_esc(ev.get('id'))}</cite></blockquote>"
    )


def _html_generic_item_card(item: dict[str, Any]) -> str:
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    title = str(item.get("title") or "")
    tags: list[str] = []
    if item.get("category"):
        tags.append(str(item.get("category")))
    if payload.get("tier_label"):
        tags.append(str(payload.get("tier_label")))
    if item.get("frequency"):
        tags.append(f"独立证据 {item.get('frequency')} 条")
    if item.get("score") is not None:
        tags.append(f"综合分 {item.get('score')}")
    for tag in item.get("tags") or []:
        if tag and str(tag) not in tags:
            tags.append(str(tag))
    parts = [f'<div class="pain"><h3>{_esc(title)}</h3>']
    if item.get("summary"):
        parts.append(f"<p>{_esc(item.get('summary'))}</p>")
    if tags:
        parts.append("".join(f'<span class="tag">{_esc(tag)}</span>' for tag in tags))

    kv: list[str] = []
    if payload.get("is_shopping_tip") and payload.get("category"):
        kv.append(f"<li>提醒类型：{_esc(payload.get('category'))}</li>")
    if payload.get("is_recommendation"):
        if payload.get("group_label"):
            kv.append(f"<li>分组：{_esc(payload.get('group_label'))}</li>")
        if payload.get("suitable_for"):
            kv.append(
                "<li>适合对象："
                + _esc("、".join(str(item) for item in payload.get("suitable_for") or []))
                + "</li>"
            )
        occasion_text = payload.get("occasion") or "、".join(
            str(item) for item in payload.get("occasions") or []
        )
        if occasion_text:
            kv.append(f"<li>适用场景：{_esc(occasion_text)}</li>")
        price_text = payload.get("price_text") or ""
        price_texts = [str(item) for item in payload.get("price_texts") or [] if item]
        if price_text:
            price_line = f"<li>原文价格：{_esc(price_text)}"
            extra_prices = [text for text in price_texts if text != price_text]
            if extra_prices:
                price_line += f"（其他原文价格：{_esc('、'.join(extra_prices[:4]))}）"
            kv.append(price_line + "</li>")
        elif payload.get("budget_band_label"):
            kv.append("<li>原文价格：未标注</li>")
        if payload.get("budget_band_label"):
            kv.append(f"<li>预算档位：{_esc(payload.get('budget_band_label'))}</li>")
        if payload.get("budget_match") and payload.get("budget_match") != "not_specified":
            kv.append(f"<li>预算匹配：{_esc(payload.get('budget_match_label'))}</li>")
        if payload.get("highlights"):
            kv.append(
                "<li>推荐亮点：<ul>"
                + "".join(f"<li>{_esc(item)}</li>" for item in payload.get("highlights") or [])
                + "</ul></li>"
            )
        if payload.get("score_components"):
            components = payload.get("score_components") or {}
            kv.append(
                "<li>评分构成："
                + _esc("、".join(f"{key} {value}" for key, value in components.items()))
                + "</li>"
            )
    if payload.get("dimension"):
        kv.append(f"<li>口碑维度：{_esc(payload.get('dimension'))}</li>")
    topic = payload.get("topic")
    if topic and topic != payload.get("dimension"):
        kv.append(f"<li>主题：{_esc(topic)}</li>")
    if payload.get("tendency_label"):
        kv.append(f"<li>倾向：{_esc(payload.get('tendency_label'))}</li>")
    if payload.get("change_label"):
        kv.append(f"<li>变化类型：{_esc(payload.get('change_label'))}</li>")
    if payload.get("is_overview"):
        kv.append(
            "<li>样本对比：本期有效样本 "
            f"{_esc(payload.get('current_samples', payload.get('samples', 0)))} 条 · 上期 "
            f"{_esc(payload.get('previous_samples', 0))} 条</li>"
        )
        kv.append(
            "<li>主题统计：本期 "
            f"{_esc(payload.get('current_topic_count', 0))} 个 · 新增 "
            f"{_esc(payload.get('new_topic_count', 0))} · 消失 "
            f"{_esc(payload.get('disappeared_topic_count', 0))} · 上升 "
            f"{_esc(payload.get('rising_topic_count', 0))} · 下降 "
            f"{_esc(payload.get('falling_topic_count', 0))} · 负面上升 "
            f"{_esc(payload.get('rising_negative_count', 0))} · 平台变化 "
            f"{_esc(payload.get('platform_change_count', 0))}</li>"
        )
        if payload.get("missing_platform_labels"):
            kv.append(
                "<li>缺失平台："
                + _esc("、".join(str(item) for item in payload.get("missing_platform_labels") or []))
                + "</li>"
            )
        if payload.get("disappeared_topics"):
            kv.append(
                "<li>消失主题："
                + _esc("、".join(str(item) for item in payload.get("disappeared_topics") or []))
                + "</li>"
            )
    if payload.get("current_count") is not None or payload.get("previous_count") is not None:
        delta = payload.get("delta")
        delta_part = f"（Δ{_esc(_delta_text(delta))}）" if delta is not None else ""
        kv.append(
            "<li>频次变化：上期 "
            f"{_esc(payload.get('previous_count', 0))} 条 → 本期 "
            f"{_esc(payload.get('current_count', 0))} 条{delta_part}"
            f"{_esc(_change_rate_text(payload.get('change_rate')))}</li>"
        )
    if (
        payload.get("negative_count") is not None
        and payload.get("previous_negative_count") is not None
    ):
        kv.append(
            "<li>负面样本：上期 "
            f"{_esc(payload.get('previous_negative_count', 0))} 条 → 本期 "
            f"{_esc(payload.get('negative_count', 0))} 条</li>"
        )
    if (
        payload.get("current_sample_count") is not None
        or payload.get("previous_sample_count") is not None
    ):
        kv.append(
            "<li>平台有效样本：上期 "
            f"{_esc(payload.get('previous_sample_count', 0))} 条 → 本期 "
            f"{_esc(payload.get('current_sample_count', 0))} 条</li>"
        )
    if payload.get("comparable") is False:
        kv.append("<li>可比性：缺少上期成功快照或两期样本未达门槛，不输出涨跌结论</li>")
    if "positive_count" in payload and "negative_count" in payload:
        ratio = payload.get("positive_ratio")
        ratio_text = (
            f"，正向占比 {round(float(ratio) * 100)}%"
            if isinstance(ratio, (int, float))
            else ""
        )
        kv.append(
            f"<li>正负证据：正向 {_esc(payload.get('positive_count', 0))} 条 / "
            f"负向 {_esc(payload.get('negative_count', 0))} 条{_esc(ratio_text)}</li>"
        )
    if payload.get("objects"):
        kv.append(
            "<li>涉及对象："
            + _esc("、".join(str(obj) for obj in payload.get("objects") or []))
            + "</li>"
        )
    if payload.get("question_type_label"):
        kv.append(f"<li>问题类型：{_esc(payload.get('question_type_label'))}</li>")
    if payload.get("intent"):
        kv.append(f"<li>问题意图：{_esc(payload.get('intent'))}</li>")
    if payload.get("question_variants"):
        kv.append(
            "<li>常见问法："
            + "".join(
                f'<span class="tag">{_esc(q)}</span>'
                for q in payload.get("question_variants") or []
            )
            + "</li>"
        )
    if payload.get("answer_points"):
        kv.append(
            "<li>回答要点：<ul>"
            + "".join(f"<li>{_esc(point)}</li>" for point in payload.get("answer_points") or [])
            + "</ul></li>"
        )
    if payload.get("cautions"):
        caution_label = "避坑提醒" if payload.get("is_recommendation") else "注意事项"
        kv.append(
            f"<li>{caution_label}：<ul>"
            + "".join(f"<li>{_esc(caution)}</li>" for caution in payload.get("cautions") or [])
            + "</ul></li>"
        )
    if payload.get("representative_quote"):
        kv.append(f"<li>代表原文：{_esc(payload.get('representative_quote'))}</li>")
    if payload.get("related_personas"):
        kv.append(
            "<li>关联人群："
            + _esc("、".join(str(p) for p in payload.get("related_personas") or []))
            + "</li>"
        )
    if payload.get("related_scenarios"):
        kv.append(
            "<li>关联场景："
            + _esc("、".join(str(s) for s in payload.get("related_scenarios") or []))
            + "</li>"
        )
    if payload.get("details"):
        kv.append(
            "<li>样本描述："
            + _esc("；".join(str(d) for d in payload.get("details") or []))
            + "</li>"
        )
    elif payload.get("detail"):
        kv.append(f"<li>样本描述：{_esc(payload.get('detail'))}</li>")
    top_dimensions = payload.get("top_dimensions")
    if isinstance(top_dimensions, list) and top_dimensions:
        texts = []
        for entry in top_dimensions:
            if isinstance(entry, dict):
                texts.append(f"{entry.get('dimension') or ''} {entry.get('count', '')}".strip())
            else:
                texts.append(str(entry))
        kv.append("<li>平台主要主题：" + _esc("、".join(texts)) + "</li>")
    distribution = payload.get("platform_distribution")
    if isinstance(distribution, dict) and distribution:
        kv.append(
            "<li>平台分布："
            + "".join(
                f'<span class="tag">{_esc(platform_label(str(platform)))} {_esc(count)}</span>'
                for platform, count in distribution.items()
                if count
            )
            + "</li>"
        )
    if payload.get("angle"):
        kv.append(f"<li>选题角度：{_esc(payload.get('angle'))}</li>")
    if payload.get("title_pattern_label") or payload.get("title_pattern"):
        kv.append(
            f"<li>标题模式：{_esc(payload.get('title_pattern_label') or payload.get('title_pattern'))}</li>"
        )
    if payload.get("title_examples"):
        kv.append(
            "<li>短标题样例："
            + "".join(
                f'<span class="tag">{_esc(example)}</span>'
                for example in payload.get("title_examples") or []
            )
            + "</li>"
        )
    structure = payload.get("structure")
    if isinstance(structure, dict) and structure:
        kv.append(
            "<li>内容结构："
            + "".join(
                [
                    f'<span class="tag">开头：{_esc(structure.get("opening") or "未标注")}</span>',
                    (
                        f'<span class="tag">对比对象：{_esc(structure.get("comparison_object"))}</span>'
                        if structure.get("comparison_object")
                        else ""
                    ),
                    (
                        f'<span class="tag">验证方式：{_esc(structure.get("verification"))}</span>'
                        if structure.get("verification")
                        else ""
                    ),
                    (
                        f'<span class="tag">结论类型：{_esc(structure.get("conclusion"))}</span>'
                        if structure.get("conclusion")
                        else ""
                    ),
                ]
            )
            + "</li>"
        )
    interaction_note = payload.get("interaction_note") or payload.get("interaction_summary")
    if interaction_note:
        kv.append(f"<li>同平台互动备注：{_esc(interaction_note)}</li>")
    interaction = payload.get("interaction_by_platform")
    if isinstance(interaction, dict) and interaction:
        texts = []
        for platform, info in interaction.items():
            if not isinstance(info, dict):
                continue
            part = f"{platform_label(str(platform))}：笔记 {info.get('note_count', 0)} 篇"
            if info.get("avg_liked") is not None:
                part += (
                    f"，均赞 {info.get('avg_liked')}、均藏 {info.get('avg_collected')}、"
                    f"均评 {info.get('avg_commented')}"
                )
            if info.get("avg_comment_likes") is not None:
                part += f"，评论均赞 {info.get('avg_comment_likes')}"
            texts.append(f'<span class="tag">{_esc(part)}</span>')
        if texts:
            kv.append("<li>同平台互动（不跨平台相加）：" + "".join(texts) + "</li>")
    if payload.get("note_count") is not None or payload.get("comment_count") is not None:
        text = (
            f"<li>平台样本：笔记 {_esc(payload.get('note_count', 0))} 篇 · "
            f"评论 {_esc(payload.get('comment_count', 0))} 条"
        )
        if payload.get("missing_transcript_count"):
            text += f" · 缺字幕 {_esc(payload.get('missing_transcript_count'))} 篇"
        kv.append(text + "</li>")
    if payload.get("top_title_patterns"):
        kv.append(
            "<li>平台常见标题模式："
            + "".join(
                f'<span class="tag">{_esc(pattern)}</span>'
                for pattern in payload.get("top_title_patterns") or []
            )
            + "</li>"
        )
    if payload.get("top_angles"):
        kv.append(
            "<li>平台高频选题："
            + "".join(
                f'<span class="tag">{_esc(angle)}</span>'
                for angle in payload.get("top_angles") or []
            )
            + "</li>"
        )
    if payload.get("common_expression"):
        kv.append(f"<li>平台常见表达：{_esc(payload.get('common_expression'))}</li>")
    if payload.get("top_notes"):
        texts = []
        for entry in payload.get("top_notes") or []:
            if isinstance(entry, dict):
                texts.append(
                    f"<span class=\"tag\">{_esc(entry.get('note_id'))} 第 {_esc(entry.get('rank'))} 名"
                    f" · 赞 {_esc(entry.get('liked', 0))}</span>"
                )
            else:
                texts.append(_esc(entry))
        if texts:
            kv.append("<li>平台内互动排序：" + "".join(texts) + "</li>")
    if payload.get("need_type_label"):
        kv.append(f"<li>需求类型：{_esc(payload.get('need_type_label'))}</li>")
    if payload.get("priority_label"):
        kv.append(
            f"<li>需求优先级：{_esc(payload.get('priority_label'))}"
            f"（{_esc(payload.get('priority_score', '—'))} 分）</li>"
        )
    if payload.get("willingness_label"):
        explicit_text = "" if payload.get("willingness_explicit") else "（原文未显式表达）"
        kv.append(f"<li>意愿强度：{_esc(payload.get('willingness_label'))}{_esc(explicit_text)}</li>")
    if payload.get("urgency_label"):
        kv.append(f"<li>紧急程度：{_esc(payload.get('urgency_label'))}</li>")
    if payload.get("scenarios"):
        kv.append(
            "<li>关联场景："
            + _esc("、".join(str(item) for item in payload.get("scenarios") or []))
            + "</li>"
        )
    if payload.get("personas"):
        kv.append(
            "<li>目标人群："
            + _esc("、".join(str(item) for item in payload.get("personas") or []))
            + "</li>"
        )
    if payload.get("current_alternatives"):
        kv.append(
            "<li>现有替代："
            + _esc("、".join(str(item) for item in payload.get("current_alternatives") or []))
            + "</li>"
        )
    if payload.get("complaint_points"):
        kv.append(
            "<li>不满点："
            + _esc("；".join(str(item) for item in payload.get("complaint_points") or []))
            + "</li>"
        )
    if payload.get("brand"):
        brand_line = f"<li>品牌：{_esc(payload.get('brand'))}"
        if payload.get("aliases"):
            brand_line += "（别名：" + _esc(
                "、".join(str(item) for item in payload.get("aliases") or [])
            ) + "）"
        kv.append(brand_line + "</li>")
    if payload.get("brand") and payload.get("mention_count") is not None:
        mention_line = f"<li>提及样本：{_esc(payload.get('mention_count'))} 条独立样本"
        share = payload.get("share_of_brand_mentions")
        if isinstance(share, (int, float)):
            mention_line += f"，占样本内品牌提及 {round(float(share) * 100)}%"
        kv.append(mention_line + "</li>")
    if payload.get("price_band_label"):
        price_line = f"<li>价位带：{_esc(payload.get('price_band_label'))}"
        if payload.get("price_min") is not None and payload.get("price_max") is not None:
            price_line += (
                f"（原文价格范围 {_esc(payload.get('price_min'))}–{_esc(payload.get('price_max'))} 元）"
            )
        kv.append(price_line + "</li>")
    if payload.get("price_expressions"):
        texts = []
        for entry in payload.get("price_expressions") or []:
            if isinstance(entry, dict):
                count = entry.get("count")
                text = str(entry.get("text") or "")
                texts.append(f'<span class="tag">{_esc(text)}{" ×" + _esc(count) if count else ""}</span>')
            else:
                texts.append(f'<span class="tag">{_esc(entry)}</span>')
        kv.append("<li>原文价格表达：" + "".join(texts[:10]) + "</li>")
    if payload.get("selling_point"):
        selling_line = f"<li>卖点：{_esc(payload.get('selling_point'))}"
        if payload.get("brands"):
            selling_line += "（涉及品牌：" + _esc(
                "、".join(str(item) for item in payload.get("brands") or [])
            ) + "）"
        kv.append(selling_line + "</li>")
    if payload.get("pair_label"):
        kv.append(
            f"<li>对比组合：{_esc(payload.get('pair_label'))} · 共现 "
            f"{_esc(payload.get('cooccurrence_count', 0))} 条独立样本</li>"
        )
    if payload.get("market_share_disclaimer"):
        kv.append(f"<li>口径声明：{_esc(payload.get('market_share_disclaimer'))}</li>")
    if payload.get("price_source") == "original_text_only":
        kv.append("<li>价格口径：仅展示原文价格表达并按区间分档，不推算官方价格</li>")
    if kv:
        parts.append("<ul>" + "".join(kv) + "</ul>")

    positive_evidence = [
        ev for ev in (payload.get("positive_evidence") or []) if isinstance(ev, dict)
    ]
    negative_evidence = [
        ev for ev in (payload.get("negative_evidence") or []) if isinstance(ev, dict)
    ]
    if positive_evidence or negative_evidence:
        parts.append('<div class="controversy-sides">')
        if positive_evidence:
            parts.append(
                f"<div><h4>正向证据（{len(positive_evidence)} 条）</h4>"
                + "".join(_html_quote(ev) for ev in positive_evidence)
                + "</div>"
            )
        if negative_evidence:
            parts.append(
                f"<div><h4>负向证据（{len(negative_evidence)} 条）</h4>"
                + "".join(_html_quote(ev) for ev in negative_evidence)
                + "</div>"
            )
        parts.append("</div>")

    parts.append(_html_evidence(item))
    parts.append("</div>")
    return "".join(parts)


def _html_company_evidence_block(evidence_list: Any, label: str) -> str:
    items = [item for item in (evidence_list or []) if isinstance(item, dict)]
    if not items:
        return ""
    blocks: list[str] = [f"<p><strong>{_esc(label)}原文（示例 {min(len(items), 3)}/{len(items)} 条）</strong></p>"]
    for ev in items[:3]:
        platform = platform_label(str(ev.get("platform") or "xiaohongshu"))
        kind = "评论" if ev.get("type") == "comment" else "笔记"
        quote = " ".join(str(ev.get("quote") or "").split())[:160]
        blocks.append(
            f"<blockquote>{_esc(quote)}<cite>{_esc(platform)} · {kind} · {_esc(ev.get('id') or '')}</cite></blockquote>"
        )
    return "".join(blocks)


def _render_company_reputation_html_body(view: dict[str, Any], parts: list[str]) -> None:
    metrics = view.get("metrics") if isinstance(view.get("metrics"), dict) else {}
    facts = metrics.get("company_facts") if isinstance(metrics.get("company_facts"), dict) else {}
    parts.append(
        '<div class="report-warning"><span>本报告由 AI 辅助生成，仅基于公开样本与已标注来源的公开工商信息，不构成法律评价、质量鉴定或录用建议。</span></div>'
    )
    parts.append("<h2>公司基本面（工商信息）</h2>")
    if not facts.get("available"):
        parts.append("<p>本次未查询或未填写工商信息；可在任务详情页手动核验后重新生成报告。</p>")
    else:
        status_label = str(facts.get("verification_status_label") or "未查询/待核验")
        parts.append(
            f'<p><span class="pill {"amber" if not facts.get("has_verified_business_info") else ""}">{_esc(status_label)}</span>'
            f" 查询方式：{_esc(facts.get('query_mode') or '—')} · 最近更新：{_esc(facts.get('updated_at') or '—')}</p>"
        )
        parts.append("<table><thead><tr><th>字段</th><th>值</th><th>状态</th></tr></thead><tbody>")
        for field in facts.get("fields") or []:
            if not isinstance(field, dict):
                continue
            state = "待核验/未填写" if field.get("missing") else str(
                field.get("status_label") or status_label
            )
            field_link = ""
            if field.get("source_url"):
                field_link = (
                    f' <a href="{_esc(field.get("source_url"))}" rel="noopener noreferrer">来源</a>'
                )
            parts.append(
                f"<tr><th>{_esc(field.get('label'))}</th>"
                f"<td>{_esc(field.get('value') or '—')}</td>"
                f"<td>{_esc(state)}{field_link}</td></tr>"
            )
        parts.append("</tbody></table>")
        shareholders = facts.get("shareholders") or []
        if shareholders:
            parts.append("<h3>股东信息（以官方公示为准）</h3><table><thead><tr><th>股东</th><th>持股比例</th><th>认缴出资</th><th>实缴出资</th></tr></thead><tbody>")
            for item in shareholders:
                if not isinstance(item, dict):
                    continue
                parts.append(
                    f"<tr><td>{_esc(item.get('name'))}</td><td>{_esc(item.get('ratio') or '—')}</td>"
                    f"<td>{_esc(item.get('subscribed_capital') or '—')}</td><td>{_esc(item.get('paid_in_capital') or '—')}</td></tr>"
                )
            parts.append("</tbody></table>")
        personnel = facts.get("key_personnel") or []
        if personnel:
            parts.append("<h3>主要人员（公开登记信息）</h3><ul>")
            for item in personnel:
                if isinstance(item, dict):
                    parts.append(f"<li>{_esc(item.get('name') or '—')}：{_esc(item.get('position') or '—')}</li>")
            parts.append("</ul>")
        risks = facts.get("risk_items") or []
        if risks:
            parts.append("<h3>待核实风险线索</h3><ul>")
            for item in risks:
                if not isinstance(item, dict):
                    continue
                link = ""
                if item.get("source_url"):
                    link = f' <a href="{_esc(item.get("source_url"))}" rel="noopener noreferrer">来源</a>'
                parts.append(
                    f"<li><strong>{_esc(item.get('type') or '待核实信号')}</strong>：{_esc(item.get('title') or '—')}"
                    f"（{_esc(item.get('date') or '日期未知')}；{_esc(item.get('status') or '待核验')}）{link}</li>"
                )
            parts.append("</ul>")
        sources = facts.get("sources") or []
        if sources:
            parts.append("<h3>公开信息来源（网页搜索候选需核对官方公示）</h3><ul>")
            for source in sources[:10]:
                if not isinstance(source, dict):
                    continue
                title = _esc(source.get("title") or source.get("url") or "来源")
                meta = " · ".join(
                    str(value)
                    for value in (source.get("publisher"), source.get("published_at"), source.get("accessed_at"))
                    if value
                )
                note = f"：{_esc(source.get('note'))}" if source.get("note") else ""
                if source.get("url"):
                    title_html = (
                        f'<a href="{_esc(source.get("url"))}" rel="noopener noreferrer">{title}</a>'
                    )
                else:
                    title_html = f"<strong>{title}</strong>"
                parts.append(
                    f"<li>{title_html}"
                    + (f"（{_esc(meta)}）" if meta else "")
                    + note
                    + "</li>"
                )
            parts.append("</ul>")
        parts.append(
            '<p class="tag">工商信息以国家企业信用信息公示系统等官方公开信息为准；认缴注册资本不等于实缴资本或公司实力。</p>'
        )

    parts.append("<h2>职场维度与争议点</h2>")
    dimensions_section = next(
        (section for section in view.get("sections") or [] if section.get("key") == "dimensions"),
        None,
    )
    dimension_items = (dimensions_section or {}).get("items") or []
    if not dimension_items:
        parts.append("<p>当前样本未形成可展示的职场维度结果。</p>")
    for item in dimension_items:
        if not isinstance(item, dict):
            continue
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        tendency = str(payload.get("tendency") or "")
        pill_class = "pill amber" if tendency in ("controversy", "negative", "observation") else "pill"
        parts.append('<div class="pain">')
        parts.append(f"<h3>{_esc(item.get('title') or payload.get('dimension_label') or '职场维度')}</h3>")
        parts.append(f'<span class="{pill_class}">{_esc(payload.get("tendency_label") or "观察")}</span>')
        parts.append(
            f'<span class="tag">正向 {_esc(payload.get("positive_count", 0))} 条</span>'
            f'<span class="tag">负向 {_esc(payload.get("negative_count", 0))} 条</span>'
            f'<span class="tag">独立证据 {_esc(payload.get("total_evidence", 0))} 条</span>'
            + (
                f'<span class="tag">正向占比 {_esc(payload.get("positive_ratio"))}%</span>'
                if payload.get("positive_ratio") is not None
                else ""
            )
        )
        if item.get("summary"):
            parts.append(f"<p>{_esc(item.get('summary'))}</p>")
        topics = payload.get("topics") or []
        if topics:
            parts.append("<ul>")
            for topic in topics[:5]:
                if not isinstance(topic, dict) or not topic.get("topic"):
                    continue
                parts.append(
                    f"<li>{_esc(topic.get('topic'))}：{_esc(topic.get('summary') or '')}</li>"
                )
            parts.append("</ul>")
        parts.append(_html_company_evidence_block(payload.get("positive_evidence"), "正向"))
        parts.append(_html_company_evidence_block(payload.get("negative_evidence"), "负向"))
        parts.append(_html_company_evidence_block(payload.get("neutral_evidence"), "中性"))
        parts.append("</div>")

    parts.append("<h2>面试前问题清单</h2>")
    questions_section = next(
        (section for section in view.get("sections") or [] if section.get("key") == "interview_questions"),
        None,
    )
    question_items = (questions_section or {}).get("items") or []
    if not question_items:
        parts.append("<p>当前样本未生成面试问题清单；可结合报告中的争议维度自行准备核实问题。</p>")
    else:
        parts.append("<ol>")
        for item in question_items:
            if not isinstance(item, dict):
                continue
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            parts.append(
                f"<li><strong>{_esc(item.get('title') or '')}</strong>"
                + (f"<br><small>依据：{_esc(item.get('summary'))}</small>" if item.get("summary") else "")
                + (f"<br><small>可追问：{_esc(payload.get('follow_up'))}</small>" if payload.get("follow_up") else "")
                + "</li>"
            )
        parts.append("</ol>")


def _render_template_html(doc: Any) -> str:
    data = normalize_report_doc(doc)
    view = template_report_view(data)
    keyword = _esc(data.get("keyword") or "")
    template_name = _esc(data.get("template_name") or "")
    template_id = str(data.get("template_id") or "")
    status = str(data.get("status") or "complete")
    status_label = "完整报告" if status == "complete" else "部分结果（降级）"
    stats = data.get("stats") or {}
    platform_stats = data.get("platform_stats") or []
    llm = data.get("llm") or {}
    parts: list[str] = [
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">',
        f"<title>{keyword} {template_name}</title>",
        *(
            [
                '<meta name="generator" content="洞察台 InsightDeck">',
                '<meta name="ai-generated" content="true">',
            ]
            if template_id == "company_reputation"
            else []
        ),
        "<style>",
        "body{margin:0;background:#f3efe6;color:#1d1a15;font:15px/1.7 'PingFang SC','Microsoft YaHei',system-ui,sans-serif;}",
        ".sheet{max-width:920px;margin:28px auto;padding:44px 52px;background:#fbf8f2;border:1px solid #e0d6c6;border-radius:16px;}",
        "h1{font:700 32px/1.25 Georgia,'Songti SC',serif;margin:8px 0 4px;}",
        "h2{font:700 22px/1.3 Georgia,'Songti SC',serif;margin:30px 0 12px;padding-bottom:8px;border-bottom:1px solid #e0d6c6;}",
        "h3{font:700 18px/1.4 Georgia,'Songti SC',serif;margin:0 0 6px;}",
        ".kicker{font:600 11px/1.4 monospace;letter-spacing:.14em;color:#9c3320;text-transform:uppercase;}",
        ".meta{display:grid;grid-template-columns:repeat(2,1fr);gap:8px 24px;margin:20px 0;color:#6f6659;font-size:13px;}",
        ".meta strong{color:#1d1a15;}",
        ".pill{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;background:#e3ebe4;color:#3f5d4a;border:1px solid #c7d7ca;}",
        ".pill.amber{background:#f6ecd7;color:#9c6d1c;border-color:#e6d2a8;}",
        "table{width:100%;border-collapse:collapse;margin:10px 0 18px;font-size:13px;}",
        "th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #e0d6c6;vertical-align:top;}",
        "th{color:#6f6659;font-weight:600;background:#f3efe6;}",
        ".pain{padding:18px 20px;margin:14px 0;border:1px solid #e0d6c6;border-radius:12px;background:#f3efe6;}",
        ".score{display:inline-block;font:700 13px monospace;padding:2px 8px;border-radius:6px;background:#1d1a15;color:#fbf8f2;}",
        ".tag{display:inline-block;padding:2px 8px;margin:2px 6px 2px 0;border-radius:6px;background:#ece5d7;color:#3b342b;font-size:12px;}",
        "blockquote{margin:8px 0;padding:8px 12px;border-left:3px solid #c4462c;background:#fbf8f2;color:#3b342b;font-size:13px;}",
        "blockquote cite{display:block;margin-top:4px;color:#9a9082;font:11px monospace;font-style:normal;}",
        "ul{padding-left:20px;margin:8px 0;color:#6f6659;font-size:13px;}",
        ".summary{font-size:15px;color:#3b342b;background:#f3efe6;padding:14px 16px;border-radius:12px;}",
        ".report-warning{margin:14px 0;color:#9c6d1c;font-size:13px;}",
        ".report-warning span{display:inline-block;margin:2px 8px 2px 0;padding:3px 9px;border-radius:999px;background:#f6ecd7;border:1px solid #e6d2a8;}",
        "footer{margin-top:28px;padding-top:14px;border-top:1px solid #e0d6c6;color:#9a9082;font-size:12px;}",
        "@media print{body{background:#fff}.sheet{border:none;margin:0;max-width:none;padding:0}}",
        "</style></head><body><div class=\"sheet\">",
        f'<div class="kicker">TEMPLATE REPORT · {_esc(template_id.upper())}</div>',
        f"<h1>{keyword} {template_name}</h1>",
        f'<span class="pill {"amber" if status != "complete" else ""}">{_esc(status_label)}</span> '
        f'<span class="pill">{_esc(template_name)} v{_esc(data.get("template_version"))}</span>',
        '<div class="meta">',
        f"<div>模板：<strong>{_esc(data.get('template_name'))} v{_esc(data.get('template_version'))}</strong></div>",
        f"<div>模板标识：<strong>{_esc(template_id)}</strong></div>",
        f"<div>生成时间：<strong>{_esc(data.get('generated_at') or '—')}</strong></div>",
        f"<div>数据来源：<strong>{_esc(data.get('source_used') or '—')}</strong></div>",
        f"<div>样本：<strong>{_esc(stats.get('notes', 0))} 篇笔记 / {_esc(stats.get('comments', 0))} 条评论</strong></div>",
        f"<div>质量分：<strong>{_esc(stats.get('quality_score', 0))}</strong></div>",
        f"<div>提示词版本：<strong>{_esc(data.get('prompt_version') or '—')}</strong></div>",
        "</div>",
    ]
    if data.get("template_params"):
        parts.append(
            f'<p class="tag">模板参数：{_esc(json.dumps(data["template_params"], ensure_ascii=False))}</p>'
        )
    if view["warnings"]:
        parts.append(
            '<div class="report-warning">'
            + "".join(f"<span>{_esc(warning)}</span>" for warning in view["warnings"])
            + "</div>"
        )
    if data.get("summary"):
        parts.append(f'<div class="summary">{_esc(data.get("summary"))}</div>')

    parts.append("<h2>样本说明</h2><table><tbody>")
    parts.append(f"<tr><th>有效笔记</th><td>{_esc(stats.get('notes', 0))}</td></tr>")
    parts.append(f"<tr><th>评论总数</th><td>{_esc(stats.get('comments', 0))}</td></tr>")
    parts.append(
        f"<tr><th>去重后有效评论</th><td>{_esc(stats.get('effective_comments', 0))}</td></tr>"
    )
    parts.append(
        f"<tr><th>实际进入分析语料</th><td>{_esc(format_corpus_usage_text(data.get('corpus_usage')))}</td></tr>"
    )
    for label, value in analysis_plan_markdown_rows(data.get("analysis_plan")):
        parts.append(f"<tr><th>{_esc(label)}</th><td>{_esc(value)}</td></tr>")
    parts.append(f"<tr><th>质量总分</th><td>{_esc(stats.get('quality_score', 0))}</td></tr>")
    parts.append("</tbody></table>")

    parts.append("<h2>平台分解</h2>")
    if platform_stats:
        parts.append(
            "<table><thead><tr><th>平台</th><th>状态</th><th>笔记</th><th>评论</th>"
            "<th>有效评论</th><th>质量分</th><th>说明</th></tr></thead><tbody>"
        )
        status_map = {"ok": "达标", "degraded": "降级", "failed": "失败"}
        for item in platform_stats:
            if not isinstance(item, dict):
                continue
            label = item.get("label") or platform_label(str(item.get("platform") or ""))
            parts.append(
                "<tr>"
                f"<td><strong>{_esc(label)}</strong></td>"
                f"<td>{_esc(status_map.get(str(item.get('status')), item.get('status')))}</td>"
                f"<td>{_esc(item.get('notes', 0))}</td>"
                f"<td>{_esc(item.get('comments', 0))}</td>"
                f"<td>{_esc(item.get('effective_comments', 0))}</td>"
                f"<td>{_esc(item.get('quality_score', 0))}</td>"
                f"<td>{_esc(item.get('error') or '—')}</td>"
                "</tr>"
            )
        parts.append("</tbody></table>")
    else:
        parts.append("<p>本次任务没有平台统计。</p>")

    if template_id == "pitfall":
        parts.append("<h2>雷点排行</h2>")
        pitfalls = view["pitfalls"]
        if pitfalls["main"]:
            for index, item in enumerate(pitfalls["main"], start=1):
                parts.append(_html_item_card(item, heading_prefix=f"#{index} "))
        elif pitfalls["observation"]:
            parts.append("<h3>样本观察（样本量未达门槛）</h3>")
            for item in pitfalls["observation"]:
                parts.append(_html_item_card(item))
        else:
            message = (
                "当前样本未发现集中雷点。"
                if view["metrics"].get("no_negative_samples")
                else "本次样本未形成达到证据门槛的主排行雷点。"
            )
            parts.append(f"<p>{message}</p>")
        if pitfalls["individual"]:
            parts.append("<h2>个别提及</h2>")
            for item in pitfalls["individual"]:
                parts.append(_html_item_card(item))
        if pitfalls["reverse"]:
            parts.append("<h2>反向样本</h2>")
            for item in pitfalls["reverse"]:
                parts.append(_html_item_card(item))
        parts.append("<h2>对象分布</h2>")
        if view["objects"]:
            for item in view["objects"]:
                parts.append(_html_item_card(item))
        else:
            parts.append("<p>本次未识别到可展示的对象分布。</p>")
        parts.append("<h2>触发条件</h2>")
        if view["conditions"]:
            for item in view["conditions"]:
                parts.append(_html_item_card(item))
        else:
            parts.append("<p>本次未发现出现 2 次及以上的触发条件。</p>")
        parts.append("<h2>购前确认项</h2>")
        if view["checks"]:
            for item in view["checks"]:
                parts.append(_html_item_card(item))
        else:
            parts.append("<p>本次未生成购前确认项。</p>")
    elif template_id == "company_reputation":
        _render_company_reputation_html_body(view, parts)
    elif template_id == "buying_compare":
        parts.append("<h2>总览对比表</h2>")
        rows = view["compare_rows"]
        if rows:
            dim_names = view["dimension_names"]
            if dim_names:
                parts.append(
                    "<table><thead><tr><th>对象</th><th>样本</th>"
                    + "".join(f"<th>{_esc(dim)}</th>" for dim in dim_names)
                    + "</tr></thead><tbody>"
                )
                for row in rows:
                    sample = (
                        "样本不足"
                        if row["sample_insufficient"]
                        else f"{row['matched_notes']} 篇笔记 / {row['matched_comments']} 条评论"
                    )
                    cells = []
                    for cell in row["cells"]:
                        if cell["has_sample"]:
                            cells.append(
                                f"<td>{_esc(cell['summary'])}（{_esc(cell['tendency_label'] or '观察')}，"
                                f"{_esc(cell['mention_count'])} 条证据）</td>"
                            )
                        else:
                            cells.append("<td>—</td>")
                    parts.append(
                        f"<tr><td><strong>{_esc(row['target'])}</strong></td><td>{_esc(sample)}</td>"
                        + "".join(cells)
                        + "</tr>"
                    )
                parts.append("</tbody></table>")
            else:
                parts.append(
                    "<table><thead><tr><th>对象</th><th>样本</th><th>说明</th></tr></thead><tbody>"
                )
                for row in rows:
                    sample = (
                        "样本不足"
                        if row["sample_insufficient"]
                        else f"{row['matched_notes']} 篇笔记 / {row['matched_comments']} 条评论"
                    )
                    parts.append(
                        f"<tr><td><strong>{_esc(row['target'])}</strong></td><td>{_esc(sample)}</td>"
                        f"<td>{_esc(row['item'].get('summary') or '—')}</td></tr>"
                    )
                parts.append("</tbody></table>")
            parts.append("<h3>对象样本说明</h3>")
            for row in rows:
                parts.append(_html_item_card(row["item"]))
        else:
            parts.append("<p>本次没有可展示的对比对象。</p>")
        parts.append("<h2>逐维度对比</h2>")
        if view["dimensions"]:
            for item in view["dimensions"]:
                item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                targets_payload = (
                    item_payload.get("targets")
                    if isinstance(item_payload.get("targets"), dict)
                    else {}
                )
                parts.append(f'<div class="pain"><h3>{_esc(item.get("title") or "")}</h3>')
                if item.get("summary"):
                    parts.append(f"<p>{_esc(item.get('summary'))}</p>")
                for target, detail in targets_payload.items():
                    if not isinstance(detail, dict):
                        continue
                    pros = "；".join(str(p) for p in (detail.get("pros") or [])[:3])
                    cons = "；".join(str(c) for c in (detail.get("cons") or [])[:3])
                    parts.append(
                        f"<p><strong>{_esc(target)}</strong>"
                        f"<span class=\"tag\">{_esc(detail.get('tendency_label') or '观察')}</span>"
                        f"<span class=\"tag\">证据 {_esc(detail.get('mention_count', 0))}</span>"
                        f"{_esc(detail.get('summary') or '')}</p>"
                    )
                    if pros:
                        parts.append(f"<p><span class=\"tag\">优点</span>{_esc(pros)}</p>")
                    if cons:
                        parts.append(f"<p><span class=\"tag\">问题</span>{_esc(cons)}</p>")
                parts.append(_html_evidence(item))
                parts.append("</div>")
        else:
            parts.append("<p>当前样本尚未形成在两个及以上对象都有证据的对比维度。</p>")
        parts.append("<h2>场景建议</h2>")
        if view["scenarios"]:
            for item in view["scenarios"]:
                item_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                recommendations = (
                    item_payload.get("recommendations")
                    if isinstance(item_payload.get("recommendations"), dict)
                    else {}
                )
                parts.append(f'<div class="pain"><h3>{_esc(item.get("title") or "")}</h3>')
                if item.get("summary"):
                    parts.append(f"<p>{_esc(item.get('summary'))}</p>")
                for target, detail in recommendations.items():
                    if isinstance(detail, dict):
                        parts.append(
                            f"<p><strong>{_esc(target)}</strong>"
                            f"<span class=\"tag\">{_esc(detail.get('tendency_label') or '观察')}</span>"
                            f"{_esc(detail.get('summary') or '—')}</p>"
                        )
                parts.append(_html_evidence(item))
                parts.append("</div>")
        else:
            parts.append("<p>没有明确的场景样本，本次未生成场景推荐。</p>")
        parts.append("<h2>购前问题</h2>")
        if view["decisions"]:
            for item in view["decisions"]:
                parts.append(_html_item_card(item))
        else:
            parts.append("<p>样本不足，本次未生成购前问题。</p>")
    else:
        metrics = view.get("metrics") or {}
        for section in view["sections"]:
            parts.append(f"<h2>{_esc(section.get('title') or section.get('key') or '内容')}</h2>")
            items = section.get("items") if isinstance(section.get("items"), list) else []
            if not items:
                hint = _generic_empty_hint(str(section.get("key") or ""), metrics)
                parts.append(f"<p>{_esc(hint)}</p>")
                continue
            for item in items:
                if isinstance(item, dict):
                    parts.append(_html_generic_item_card(item))

    excerpts = data.get("excerpts") or []
    if excerpts:
        parts.append("<h2>匿名原文摘录</h2><ul>")
        for item in excerpts[:10]:
            if not isinstance(item, dict):
                continue
            kind = "评论" if item.get("type") == "comment" else "笔记"
            parts.append(
                f"<li>{_esc(platform_label(str(item.get('platform') or 'xiaohongshu')))} · {kind} "
                f"<code>{_esc(item.get('id'))}</code>：{_esc(item.get('quote'))}</li>"
            )
        parts.append("</ul>")

    third_party_html = _third_party_html_section(data)
    if third_party_html:
        parts.append(third_party_html)

    limitations = list(data.get("limitations") or [])
    for extra in data["template_payload"].get("limitations") or []:
        if extra and extra not in limitations:
            limitations.append(extra)
    parts.append("<h2>局限性与声明</h2><ul>")
    for item in limitations:
        parts.append(f"<li>{_esc(item)}</li>")
    parts.append(f"<li>{_esc(data.get('disclaimer'))}</li>")
    parts.append("</ul>")
    footer_ai = (
        " · 本报告由 AI 辅助生成，不构成法律评价、质量鉴定、录用建议或投资建议"
        if template_id == "company_reputation"
        else ""
    )
    parts.append(
        f"<footer>报告 {_esc(data.get('report_id') or '')} · 任务 {_esc(data.get('task_id') or '')} · "
        f"{_esc(data.get('template_name') or '')} v{_esc(data.get('template_version') or '')} · "
        f"由 洞察台 InsightDeck 生成{footer_ai}</footer>"
    )
    parts.append("</div></body></html>")
    return "\n".join(parts)


def save_report_files(settings: Settings, doc: ReportDocument, markdown: str) -> tuple[str, Path, Path]:
    settings.ensure_dirs()
    reports_dir = settings.reports_dir_path
    safe_keyword = re.sub(r'[\\/:*?"<>|\s]+', "_", doc.keyword).strip("_")[:30] or "report"
    stem = f"{doc.task_id}_{safe_keyword}"
    md_path = reports_dir / f"{stem}.md"
    json_path = reports_dir / f"{stem}.json"
    json_text = json.dumps(doc.model_dump(mode="json"), ensure_ascii=False, indent=2)
    _atomic_write(md_path, markdown)
    _atomic_write(json_path, json_text)
    return json_text, md_path, json_path


def _atomic_write(path: Path, content: str) -> None:
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
