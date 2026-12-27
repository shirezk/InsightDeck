"""新模板策略的公共支撑：LLM 客户端调用、状态交接、finding 转换与通用聚合辅助。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from ...llm import client as llm_client_module
from ...llm.prompts import build_repair_messages
from ...models import (
    Comment,
    Evidence,
    Note,
    TemplateItem,
    TemplateResult,
    TemplateSection,
)
from ..corpus import normalize_for_match
from ..template_support import (
    THRESHOLD_LABELS,
    EvidenceIndex,
    check_thresholds,
    platform_distribution,
)

CACHE_ATTR = "_template_results"


def stable_key(prefix: str, *parts: Any) -> str:
    raw = "|".join(str(part or "") for part in parts)
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}-{digest}"


def as_str_list(value: Any, *, max_items: int = 12, max_length: int = 80) -> list[str]:
    """把 LLM 可能返回的字符串或列表统一成去重短文本列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = [value]
    elif (isinstance(value, (list, tuple, set))):
        raw_items = list(value)
    else:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        if isinstance(raw, (dict, list, tuple)):
            continue
        text = " ".join(str(raw or "").strip().split())
        if not text:
            continue
        text = text[:max_length]
        key = normalize_for_match(text)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(text)
        if len(result) >= max_items:
            break
    return result


def as_int(value: Any, default: int | None = None) -> int | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return default
            return int(float(text))
        return int(value)
    except (TypeError, ValueError):
        return default


def dedupe_evidence(evidence: Iterable[Evidence], *, limit: int | None = None) -> list[Evidence]:
    """按 (类型, 平台, 原文 ID) 去重，保留先出现的引文。"""
    result: list[Evidence] = []
    seen: set[tuple[str, str, str]] = set()
    for item in evidence or []:
        key = (
            str(item.type or "").strip().lower(),
            str(item.platform or "xiaohongshu").strip().lower() or "xiaohongshu",
            str(item.id or "").strip(),
        )
        if not key[0] or not key[2] or key in seen:
            continue
        seen.add(key)
        result.append(item)
        if limit is not None and len(result) >= limit:
            break
    return result


def evidence_to_dicts(evidence: Iterable[Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in evidence or []:
        if isinstance(item, dict):
            result.append(dict(item))
        elif hasattr(item, "model_dump"):
            result.append(item.model_dump(mode="json"))
    return result


def sample_metrics(
    ctx: Any,
    *,
    notes: Sequence[Any] | None = None,
    comments: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """统计本次语料的有效样本与平台覆盖（不依赖任务表里的历史统计）。"""
    notes = list(ctx.notes if notes is None else notes)
    comment_source = ctx.comments if comments is None else comments
    comments = [c for c in (comment_source or []) if not c.is_noise]
    platforms: list[str] = []
    for note in notes:
        platform = (note.platform or "xiaohongshu").strip().lower() or "xiaohongshu"
        if platform not in platforms:
            platforms.append(platform)
    for comment in comments:
        platform = (comment.platform or "xiaohongshu").strip().lower() or "xiaohongshu"
        if platform not in platforms:
            platforms.append(platform)
    return {
        "notes": len(notes),
        "comments": len(comments),
        "platforms": platforms,
        "total_platforms": max(1, len(platforms)),
    }


def threshold_metrics_result(ctx: Any) -> tuple[dict[str, Any], Any]:
    """按模板 thresholds 判断样本门槛；返回 (样本指标, ThresholdCheck)。"""
    samples = sample_metrics(ctx)
    metrics = {"notes": samples["notes"], "comments": samples["comments"]}
    check = check_thresholds(ctx.definition.thresholds or {}, metrics)
    return samples, check


def check_or_thresholds(
    thresholds: dict[str, Any], samples: dict[str, Any]
) -> tuple[bool, list[dict[str, Any]], bool, bool]:
    """min_notes / min_comments 任一满足即达门槛；返回 (met, missing, notes_met, comments_met)。"""
    min_notes = int(thresholds.get("min_notes", 0) or 0)
    min_comments = int(thresholds.get("min_comments", 0) or 0)
    notes_actual = int(samples.get("notes", 0) or 0)
    comments_actual = int(samples.get("comments", 0) or 0)
    notes_met = min_notes > 0 and notes_actual >= min_notes
    comments_met = min_comments > 0 and comments_actual >= min_comments
    if min_notes <= 0 and min_comments <= 0:
        met = True
    else:
        met = notes_met or comments_met
    missing: list[dict[str, Any]] = []
    if not met:
        if min_notes > 0 and not notes_met:
            label = THRESHOLD_LABELS.get("notes", "有效笔记数")
            missing.append(
                {
                    "key": "notes",
                    "label": label,
                    "required": min_notes,
                    "actual": notes_actual,
                    "message": f"{label}未达门槛：当前 {notes_actual}，要求至少 {min_notes}",
                }
            )
        if min_comments > 0 and not comments_met:
            label = THRESHOLD_LABELS.get("comments", "有效评论数")
            missing.append(
                {
                    "key": "comments",
                    "label": label,
                    "required": min_comments,
                    "actual": comments_actual,
                    "message": f"{label}未达门槛：当前 {comments_actual}，要求至少 {min_comments}",
                }
            )
    return met, missing, notes_met, comments_met


def build_llm_client(ctx: Any) -> Any:
    """创建带 template_id / prompt_version 的 LLM 客户端（通过模块属性便于测试替换）。"""
    return llm_client_module.LLMClient(
        task_id=ctx.task_id,
        cfg=ctx.settings.llm,
        repo=ctx.repo,
        clock=ctx.clock,
        template_id=ctx.definition.template_id,
        prompt_version=ctx.definition.prompt_version,
    )


def llm_budget_snapshot(client: Any) -> dict[str, Any]:
    budget = getattr(client, "budget", None)
    return {
        "models_used": list(getattr(budget, "models_used", []) or []),
        "calls": int(getattr(budget, "calls", 0) or 0),
        "prompt_tokens": int(getattr(budget, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(budget, "completion_tokens", 0) or 0),
        "fallback_used": bool(getattr(budget, "fallback_used", False)),
    }


async def call_structured_json(
    ctx: Any,
    client: Any,
    *,
    stage: str,
    system: str,
    user: str,
    model_cls: Any,
    schema_summary: str,
    chunk_index: int | None = None,
) -> Any:
    """调用 LLM 结构化输出；优先复用 AnalysisPipeline 的截断重试与修复逻辑。"""
    analyzer = getattr(getattr(ctx, "orchestrator", None), "analyzer", None)
    helper = getattr(analyzer, "_call_with_repair", None)
    if callable(helper):
        return await helper(
            client,
            stage=stage,
            system=system,
            user=user,
            model_cls=model_cls,
            schema_summary=schema_summary,
            chunk_index=chunk_index,
        )
    try:
        return await client.complete_json(
            stage=stage,
            system=system,
            user=user,
            chunk_index=chunk_index,
            schema_validator=model_cls.model_validate,
        )
    except Exception as exc:  # noqa: BLE001
        from ...llm.client import LLMOutputError

        if not isinstance(exc, LLMOutputError):
            raise
        repair_system, repair_user = build_repair_messages(
            exc.message, exc.raw_text, schema_summary
        )
        return await client.complete_json(
            stage="repair",
            system=repair_system,
            user=repair_user,
            chunk_index=chunk_index,
            schema_validator=model_cls.model_validate,
        )


@dataclass
class ChunkExtractionStats:
    """分块抽取统计：模型用量、失败块数与降级标记，供模板策略汇总到指标。"""

    models_used: list[str] = field(default_factory=list)
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    fallback_model_used: bool = False
    successful_chunks: int = 0
    failed_chunks: int = 0
    budget_truncated: bool = False
    llm_degraded: bool = False
    fallback_used: bool = False
    last_error: str = ""


async def run_chunk_extraction(
    ctx: Any,
    *,
    progress_label: str,
    chunks: Sequence[Any],
    build_messages: Callable[[Any], tuple[str, str]],
    model_cls: Any,
    schema_summary: str,
    on_parsed: Callable[[Any], None],
    emit_base: int = 60,
    emit_span: int = 18,
) -> ChunkExtractionStats:
    """统一分块 LLM 抽取循环：重试/修复、异常降级、预算记录与客户端关闭。

    模型只负责按 Schema 输出抽取条目；频次、排序、门槛与证据校验由调用方在 Python 中完成。
    `build_messages(chunk)` 返回 (system, user)，`on_parsed(parsed)` 负责消费结构化结果。
    """
    from ...llm.client import BudgetExhausted, LLMOutputError, LLMUnavailableError

    stats = ChunkExtractionStats()
    total_chunks = len(chunks)
    if ctx.demo_mode:
        stats.llm_degraded = True
        stats.fallback_used = True
        stats.last_error = "演示模式不支持模型抽取，改用规则降级"
        return stats
    client = None
    try:
        client = build_llm_client(ctx)
        for position, chunk in enumerate(chunks, start=1):
            ctx.emit(
                "analyze",
                f"{progress_label}：第 {position}/{total_chunks} 块",
                emit_base + int(emit_span * (position - 1) / max(1, total_chunks)),
            )
            system, user = build_messages(chunk)
            try:
                parsed = await call_structured_json(
                    ctx,
                    client,
                    stage="extract",
                    system=system,
                    user=user,
                    model_cls=model_cls,
                    schema_summary=schema_summary,
                    chunk_index=position,
                )
            except LLMOutputError as exc:
                stats.failed_chunks += 1
                stats.last_error = f"第 {position} 块输出不合法：{exc.message[:100]}"
                stats.llm_degraded = True
                continue
            except BudgetExhausted as exc:
                if "修复" in str(exc):
                    stats.failed_chunks += 1
                    stats.last_error = str(exc)
                    stats.llm_degraded = True
                    continue
                stats.budget_truncated = True
                stats.last_error = str(exc)
                stats.llm_degraded = True
                break
            except LLMUnavailableError as exc:
                stats.last_error = str(exc)
                stats.llm_degraded = True
                break
            except Exception as exc:  # noqa: BLE001
                stats.failed_chunks += 1
                stats.last_error = f"第 {position} 块调用失败：{type(exc).__name__}"
                stats.llm_degraded = True
                continue
            if not isinstance(parsed, model_cls):
                try:
                    parsed = model_cls.model_validate(parsed)
                except Exception:  # noqa: BLE001
                    stats.failed_chunks += 1
                    stats.last_error = f"第 {position} 块输出无法解析"
                    stats.llm_degraded = True
                    continue
            stats.successful_chunks += 1
            on_parsed(parsed)
    except Exception as exc:  # noqa: BLE001
        stats.last_error = f"LLM 调用失败：{type(exc).__name__}"
        stats.llm_degraded = True
    finally:
        if client is not None:
            snapshot = llm_budget_snapshot(client)
            stats.models_used = snapshot["models_used"]
            stats.calls = snapshot["calls"]
            stats.prompt_tokens = snapshot["prompt_tokens"]
            stats.completion_tokens = snapshot["completion_tokens"]
            stats.fallback_model_used = snapshot["fallback_used"]
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass
    return stats


def remember_template_state(
    ctx: Any,
    *,
    result: TemplateResult,
    findings: Sequence[Any],
    tags: Sequence[Any],
) -> None:
    """在内存中交接 analyze → build_report 的完整模板结果；持久化仍以 findings/tags 为准。"""
    store = None
    orchestrator = getattr(ctx, "orchestrator", None)
    if orchestrator is not None:
        try:
            store = getattr(orchestrator, CACHE_ATTR, None)
        except Exception:  # noqa: BLE001
            store = None
        if store is None:
            store = {}
            try:
                setattr(orchestrator, CACHE_ATTR, store)
            except Exception:  # noqa: BLE001
                return
    if not isinstance(store, dict):
        return
    store[str(ctx.task_id)] = {
        "template_id": result.template_id,
        "result": result.model_copy(deep=True),
        "findings": [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else dict(item)
            for item in findings
        ],
        "tags": [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else dict(item)
            for item in tags
        ],
    }


def recall_template_state(ctx: Any, template_id: str) -> dict[str, Any] | None:
    orchestrator = getattr(ctx, "orchestrator", None)
    if orchestrator is None:
        return None
    try:
        store = getattr(orchestrator, CACHE_ATTR, None)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(store, dict):
        return None
    entry = store.get(str(ctx.task_id))
    if not isinstance(entry, dict):
        return None
    if str(entry.get("template_id") or "") != template_id:
        return None
    result = entry.get("result")
    if isinstance(result, TemplateResult):
        return {
            "result": result,
            "findings": entry.get("findings") or None,
            "tags": entry.get("tags") or None,
        }
    return None


def findings_from_template_result(
    result: TemplateResult,
    *,
    item_tags: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """把 TemplateResult 的 sections 展开为 report_findings 可写入的统一条目。"""
    findings: list[dict[str, Any]] = []
    for section in result.sections:
        for rank, item in enumerate(section.items, start=1):
            tags = list(item.tags or [])
            if item_tags:
                tags = item_tags.get(item.item_key, tags)
            payload = dict(item.payload or {})
            if tags:
                payload.setdefault("tags", tags)
            findings.append(
                {
                    "section_key": section.key,
                    "item_type": item.item_type,
                    "item_key": item.item_key,
                    "dedupe_key": item.item_key,
                    "rank": rank,
                    "title": item.title,
                    "summary": item.summary,
                    "entity": item.entity,
                    "category": item.category,
                    "severity": item.severity,
                    "frequency": item.frequency,
                    "score": item.score,
                    "payload": payload,
                    "evidence": evidence_to_dicts(item.evidence),
                }
            )
    return findings


def result_from_findings(
    rows: Sequence[dict[str, Any]],
    *,
    template_id: str,
    version: str,
    section_order: Sequence[tuple[str, str]],
    summary: str = "",
    metrics: dict[str, Any] | None = None,
    limitations: Sequence[str] | None = None,
) -> TemplateResult:
    """按 section 顺序从 report_findings 行重建 TemplateResult（重启后兜底路径）。"""
    titles = {key: title for key, title in section_order}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows or []:
        section_key = str(row.get("section_key") or "")
        if not section_key or section_key not in titles:
            continue
        grouped.setdefault(section_key, []).append(dict(row))
    sections: list[TemplateSection] = []
    for key, title in section_order:
        items: list[TemplateItem] = []
        section_rows = sorted(
            grouped.get(key, []),
            key=lambda row: (int(row.get("rank") or 0), int(row.get("id") or 0)),
        )
        for row in section_rows:
            evidence_items: list[Evidence] = []
            for raw in row.get("evidence") or []:
                try:
                    evidence_items.append(Evidence.model_validate(raw))
                except Exception:  # noqa: BLE001
                    continue
            payload = row.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            tags = list(payload.get("tags") or [])
            items.append(
                TemplateItem(
                    item_key=str(row.get("item_key") or row.get("dedupe_key") or ""),
                    item_type=str(row.get("item_type") or "finding"),
                    title=str(row.get("title") or ""),
                    summary=str(row.get("summary") or ""),
                    entity=str(row.get("entity") or ""),
                    category=str(row.get("category") or ""),
                    severity=str(row.get("severity") or ""),
                    frequency=int(row.get("frequency") or 0),
                    score=float(row["score"]) if row.get("score") is not None else None,
                    payload=payload,
                    evidence=evidence_items,
                    tags=tags,
                )
            )
        sections.append(TemplateSection(key=key, title=title, items=items))
    return TemplateResult(
        template_id=template_id,
        version=version,
        summary=summary,
        sections=sections,
        metrics=dict(metrics or {}),
        limitations=list(limitations or []),
    )


def combine_limitations(*groups: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group or []:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.add(text)
                result.append(text)
    return result


def platform_summary_for_evidence(evidence: Sequence[Any]) -> tuple[dict[str, int], list[str]]:
    distribution = platform_distribution(evidence)
    return distribution, list(distribution.keys())


def dump_metrics(result: TemplateResult) -> str:
    return json.dumps(result.metrics or {}, ensure_ascii=False, sort_keys=True)


async def build_template_report_result(
    ctx: Any,
    *,
    result: TemplateResult,
    findings: Sequence[Any] | None = None,
    tags: Sequence[Any] | None = None,
    extra_log: dict[str, Any] | None = None,
) -> Any:
    """新模板通用报告构建：公共外层 + TemplatePayload，按模板渲染 Markdown。"""
    from ...models import ReportStatus, TemplatePayload
    from .. import report as report_module
    from .base import TemplateReportResult

    orchestrator = ctx.orchestrator
    task = ctx.repo.get_task(ctx.task_id)
    if task is None:
        raise ValueError("任务不存在")
    metrics = dict(result.metrics or {})
    stats = orchestrator._build_stats(task)
    platform_stats = orchestrator._platform_stats_for_task(ctx.task_id, ctx.request)
    llm_degraded = (
        bool(task.get("llm_degraded"))
        or bool(metrics.get("llm_degraded"))
        or bool(metrics.get("fallback_used"))
    )
    limitations = combine_limitations(
        result.limitations,
        report_module.compose_limitations(
            task=task,
            stats=stats,
            demo_mode=ctx.request.demo_mode,
            llm_degraded=llm_degraded,
            writer_failed=False,
            budget_truncated=bool(task.get("truncated")) or bool(metrics.get("truncated")),
            failure_reason=None,
            platform_stats=platform_stats,
        ),
    )
    threshold_met = bool(metrics.get("threshold_met", True))
    status = (
        ReportStatus.COMPLETE
        if threshold_met and not llm_degraded
        else ReportStatus.PARTIAL
    )
    llm_info = orchestrator._build_llm_info(
        ctx.task_id, demo_mode=ctx.request.demo_mode, degraded=llm_degraded
    )
    metrics["llm_degraded"] = llm_degraded
    enriched = result.model_copy(
        update={"limitations": limitations, "metrics": metrics}
    )
    payload = enriched.to_payload()
    if not isinstance(payload, TemplatePayload):  # pragma: no cover - defensive
        payload = TemplatePayload()
    doc = report_module.build_document(
        task=task,
        status=status,
        pain_points=[],
        opportunities=[],
        summary=enriched.summary,
        stats=stats,
        attempts=ctx.repo.list_attempts(ctx.task_id),
        limitations=limitations,
        llm=llm_info,
        generated_at=orchestrator._generated_at(),
        platform_stats=platform_stats,
        platform_breakdown=[],
        prompt_version=ctx.definition.prompt_version,
        template_id=ctx.definition.template_id,
        template_name=ctx.definition.name,
        template_version=ctx.definition.version,
        template_params=ctx.params,
        template_payload=payload,
    )
    web_summary = metrics.get("web_supplement")
    if isinstance(web_summary, dict):
        doc.web_supplement = dict(web_summary)
    markdown = report_module.render_markdown(doc)
    if findings is None:
        findings = findings_from_template_result(enriched)
    log_fields: dict[str, Any] = {
        "template_id": ctx.definition.template_id,
        "threshold_met": threshold_met,
        "findings": len(findings or []),
    }
    if extra_log:
        log_fields.update(extra_log)
    done_message = (
        f"已生成{ctx.definition.name}"
        if status == ReportStatus.COMPLETE
        else f"已生成{ctx.definition.name}（部分结果或分析降级）"
    )
    return TemplateReportResult(
        doc=doc,
        markdown=markdown,
        template_result=enriched,
        findings=list(findings) if findings is not None else None,
        tags=list(tags) if tags is not None else None,
        log_fields=log_fields,
        llm_degraded=llm_degraded,
        done_message=done_message,
    )


__all__ = [
    "ChunkExtractionStats",
    "EvidenceIndex",
    "build_llm_client",
    "call_structured_json",
    "check_or_thresholds",
    "combine_limitations",
    "dedupe_evidence",
    "evidence_to_dicts",
    "findings_from_template_result",
    "llm_budget_snapshot",
    "platform_summary_for_evidence",
    "recall_template_state",
    "remember_template_state",
    "result_from_findings",
    "run_chunk_extraction",
    "sample_metrics",
    "stable_key",
    "threshold_metrics_result",
    "as_int",
    "as_str_list",
]
