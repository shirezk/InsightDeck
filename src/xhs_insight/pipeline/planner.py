"""自动分块规划、费用预估与执行预算推导。

规划器只做确定性计算，不调用 LLM：根据采集语料、模板与档位估算分块数、
模型调用次数、输入/输出 token、费用区间，并生成任务执行使用的内部预算。
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Sequence

from ..config import LLMConfig, Settings
from ..models import Comment, Note
from .corpus import build_corpus

MODE_ORDER = ("fast", "balanced", "quality")
MODE_LABELS = {"fast": "快速", "balanced": "均衡", "quality": "质量"}
MODE_DESCRIPTIONS = {
    "fast": "大块少调用，速度快、费用低；适合先看结论。",
    "balanced": "中等分块，兼顾召回与耗时，推荐用于日常正式报告。",
    "quality": "更小分块、上下文更聚焦，调用次数最多；适合高价值研究。",
}

PROMPT_OVERHEAD_TOKENS_PER_CALL = 1200
EXTRA_CALL_INPUT_TOKENS = 4000
EXTRA_CALL_OUTPUT_TOKENS = 1500
INPUT_RESERVE_RATIO = 1.35
OUTPUT_RESERVE_RATIO = 1.5
CALL_RESERVE_RATIO = 0.25


def _effective_comment_count(comments: Sequence[Comment]) -> int:
    seen: set[tuple[str, str]] = set()
    count = 0
    for comment in comments:
        if comment.is_noise:
            continue
        platform = comment.platform or "xiaohongshu"
        key_hash = comment.content_hash or comment.content
        key = (platform, key_hash)
        if key in seen:
            continue
        seen.add(key)
        count += 1
    return count


def _pct(used: int, total: int) -> float | None:
    if total <= 0:
        return 0.0 if used <= 0 else None
    return round(used / total * 100, 1)


def _expected_extra_calls(template_id: str, review_pass: bool) -> int:
    extra = 2 if template_id == "pain_point" else 0
    if review_pass:
        extra += 1
    return extra


def _mode_execution_params(
    settings: Settings,
    mode: str,
) -> dict[str, Any]:
    """返回某档位实际执行使用的分块参数（手动覆盖开关优先）。"""
    llm = settings.llm
    plan_cfg = settings.analysis_plan
    if plan_cfg.manual_override_enabled:
        return {
            "manual_override": True,
            "chunk_token_budget": int(llm.chunk_token_budget),
            "max_extract_chunks": int(llm.max_extract_chunks),
            "max_note_chars": int(llm.max_note_chars),
            "corpus_max_comments_per_note": int(llm.corpus_max_comments_per_note),
        }
    mode_cfg = plan_cfg.mode_config(mode)
    char_budget = max(500, int(mode_cfg.chunk_token_budget / 0.8))
    # 自动模式下保证单条笔记容量不超过分块容量，避免长笔记在入块时被硬截断
    max_note_chars = min(int(llm.max_note_chars), max(200, char_budget - 300))
    return {
        "manual_override": False,
        "chunk_token_budget": int(mode_cfg.chunk_token_budget),
        "max_extract_chunks": int(mode_cfg.max_chunks),
        "max_note_chars": int(max_note_chars),
        "corpus_max_comments_per_note": int(llm.corpus_max_comments_per_note),
    }


def _cost_breakdown_for(
    settings: Settings,
    *,
    input_tokens: int,
    output_tokens: int,
    input_budget: int,
    output_budget: int,
    chunks: int,
    now: Any = None,
    demo_mode: bool = False,
) -> dict[str, Any]:
    """按当前时段、缓存命中假设与最坏情况分别估算费用。"""
    pricing = settings.llm.pricing
    model = settings.llm.primary.model
    currency = pricing.currency if pricing else "CNY"
    if pricing is None or pricing.price_for(model) is None:
        return {
            "estimated_cost": None,
            "estimated_cost_upper": None,
            "peak_cost": None,
            "off_peak_cost": None,
            "worst_case_cost": None,
            "currency": currency,
            "pricing_configured": False,
            "pricing_period": "peak",
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 0,
            "cache_hit_rate": 0.0,
            "cost_breakdown": {},
        }
    period = pricing.period_for(now)
    # 首个分块冷启动未命中；后续分块复用 system/schema 前缀估算为命中
    fixed_prefix_tokens = PROMPT_OVERHEAD_TOKENS_PER_CALL
    cache_hit_tokens = max(0, chunks - 1) * fixed_prefix_tokens if not demo_mode else 0
    cache_hit_tokens = min(max(0, input_tokens), cache_hit_tokens)
    cache_miss_tokens = max(0, input_tokens - cache_hit_tokens)
    hit_rate = round(
        (cache_hit_tokens / input_tokens * 100) if input_tokens > 0 else 0.0, 1
    )

    def _details(period_key: str, hit: int, miss: int, out: int) -> dict[str, Any] | None:
        return pricing.estimate_details(
            model,
            cache_hit_tokens=hit,
            cache_miss_tokens=miss,
            completion_tokens=out,
            period=period_key,
        )

    current = _details(period, cache_hit_tokens, cache_miss_tokens, output_tokens)
    peak = _details("peak", cache_hit_tokens, cache_miss_tokens, output_tokens)
    off_peak = _details("off_peak", cache_hit_tokens, cache_miss_tokens, output_tokens)
    worst = pricing.estimate_usage(
        model,
        cache_hit_tokens=0,
        cache_miss_tokens=input_budget,
        completion_tokens=output_budget,
        period="peak",
    )
    expected_cost = float(current["cost"]) if current else None
    peak_cost = float(peak["cost"]) if peak else expected_cost
    off_peak_cost = float(off_peak["cost"]) if off_peak else expected_cost
    worst_case_cost = round(max(float(worst or 0.0), float(expected_cost or 0.0)), 4)
    if demo_mode:
        expected_cost = 0.0
        peak_cost = 0.0
        off_peak_cost = 0.0
        worst_case_cost = 0.0
    return {
        "estimated_cost": expected_cost,
        "estimated_cost_upper": worst_case_cost,
        "peak_cost": peak_cost,
        "off_peak_cost": off_peak_cost,
        "worst_case_cost": worst_case_cost,
        "currency": currency,
        "pricing_configured": True,
        "pricing_period": period,
        "cache_hit_tokens": cache_hit_tokens,
        "cache_miss_tokens": cache_miss_tokens,
        "cache_hit_rate": hit_rate,
        "cost_breakdown": {
            "period": period,
            "cache_hit_tokens": cache_hit_tokens,
            "cache_miss_tokens": cache_miss_tokens,
            "cache_hit_rate": hit_rate,
            "output_tokens": output_tokens,
            "current": current,
            "peak": peak,
            "off_peak": off_peak,
            "worst_case_cost": worst_case_cost,
        },
    }


def _build_option(
    *,
    mode: str,
    notes: Sequence[Note],
    comments: Sequence[Comment],
    task: dict[str, Any],
    settings: Settings,
    template_id: str,
    demo_mode: bool,
    recommended_mode: str,
    now: Any = None,
) -> dict[str, Any]:
    llm = settings.llm
    safety = settings.analysis_plan.safety
    params = _mode_execution_params(settings, mode)
    mode_cfg = settings.analysis_plan.mode_config(mode)
    corpus = build_corpus(
        notes,
        comments,
        chunk_token_budget=params["chunk_token_budget"],
        max_chunks=params["max_extract_chunks"],
        max_note_chars=params["max_note_chars"],
        max_comments_per_note=params["corpus_max_comments_per_note"],
    )
    chunks = len(corpus.chunks)
    total_chars = sum(len(chunk.text) for chunk in corpus.chunks)
    content_tokens = int(round(total_chars * 0.8))
    review_pass = bool(mode_cfg.review_pass) and not params["manual_override"]
    extra_calls = 0 if demo_mode else _expected_extra_calls(template_id, review_pass)
    expected_calls = 0 if demo_mode else chunks + extra_calls
    input_tokens = 0
    output_tokens = 0
    # 每个分块抽取输出可能接近甚至超过分块内容 token（JSON 结构化条目 + 推理 token），
    # 不能按固定小比例估算，否则会在前几个分块后耗尽输出预算并触发 JSON 截断。
    extract_stage_cap = int(llm.stage_max_tokens.extract or 12000)
    if not params["manual_override"]:
        extract_stage_cap = min(
            extract_stage_cap,
            max(16000, int(params["chunk_token_budget"] * 1.2)),
        )
    if not demo_mode:
        per_chunk_output = min(
            extract_stage_cap,
            max(4000, int(params["chunk_token_budget"] * 1.0)),
        )
        input_tokens = (
            content_tokens
            + chunks * PROMPT_OVERHEAD_TOKENS_PER_CALL
            + extra_calls * EXTRA_CALL_INPUT_TOKENS
        )
        output_tokens = chunks * per_chunk_output + extra_calls * EXTRA_CALL_OUTPUT_TOKENS

    if params["manual_override"]:
        call_budget = int(llm.max_calls)
        input_budget = int(llm.input_token_budget)
        output_budget = int(llm.output_token_budget)
    else:
        reserve_calls = max(3, int(math.ceil(max(1, chunks) * CALL_RESERVE_RATIO)))
        call_budget = max(1, expected_calls + reserve_calls) if not demo_mode else 0
        input_budget = int(input_tokens * INPUT_RESERVE_RATIO) + 4000
        output_budget = int(output_tokens * OUTPUT_RESERVE_RATIO) + 4000

    collected_notes = int(task.get("notes_count") or len(notes))
    collected_comments = int(task.get("comments_count") or len(comments))
    analyzed_notes = int(corpus.notes_included)
    analyzed_comments = int(corpus.comments_included)
    cost_info = _cost_breakdown_for(
        settings,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        input_budget=input_budget,
        output_budget=output_budget,
        chunks=chunks,
        now=now,
        demo_mode=bool(demo_mode),
    )
    estimated_cost = cost_info["estimated_cost"]
    estimated_cost_upper = cost_info["estimated_cost_upper"]
    currency = cost_info["currency"]
    pricing_configured = cost_info["pricing_configured"]

    warnings: list[str] = []
    if corpus.truncated:
        warnings.append("按当前档位无法全量装入采集语料，部分样本不会进入分析。")
    if params["manual_override"]:
        warnings.append("已启用高级手动覆盖，本次使用固定分块与预算配置。")
    feasible = not corpus.truncated
    if not demo_mode:
        if call_budget > int(safety.max_calls_per_task):
            feasible = False
            warnings.append(
                f"推导调用次数 {call_budget} 超过单任务安全上限 {safety.max_calls_per_task}。"
            )
        if input_budget > int(safety.max_input_tokens_per_task):
            feasible = False
            warnings.append(
                f"推导输入 token {input_budget} 超过单任务安全上限 {safety.max_input_tokens_per_task}。"
            )
        if output_budget > int(safety.max_output_tokens_per_task):
            feasible = False
            warnings.append(
                f"推导输出 token {output_budget} 超过单任务安全上限 {safety.max_output_tokens_per_task}。"
            )
        cap = safety.max_cost_per_task
        if pricing_configured and cap is not None and cap > 0 and estimated_cost is not None:
            if estimated_cost > cap:
                feasible = False
                warnings.append(
                    f"预计费用 {currency} {estimated_cost:.4f} 超过单任务安全上限 {currency} {cap:.2f}，"
                    "可切换更低档位、减少采集量或调整安全上限。"
                )

    stage_tokens = llm.stage_max_tokens.model_dump(mode="json")
    if not params["manual_override"]:
        stage_tokens["extract"] = extract_stage_cap
    execution = {
        **params,
        "max_calls": call_budget,
        "input_token_budget": input_budget,
        "output_token_budget": output_budget,
        "stage_max_tokens": stage_tokens,
    }
    return {
        "mode": mode,
        "label": MODE_LABELS.get(mode, mode),
        "description": MODE_DESCRIPTIONS.get(mode, ""),
        "recommended": mode == recommended_mode,
        "feasible": feasible,
        "chunk_token_budget": params["chunk_token_budget"],
        "max_chunks": params["max_extract_chunks"],
        "max_note_chars": params["max_note_chars"],
        "max_comments_per_note": params["corpus_max_comments_per_note"],
        "chunks": chunks,
        "calls": expected_calls,
        "max_calls": call_budget,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "max_input_tokens": input_budget,
        "max_output_tokens": output_budget,
        "estimated_cost": estimated_cost,
        "estimated_cost_upper": estimated_cost_upper,
        "peak_cost": cost_info["peak_cost"],
        "off_peak_cost": cost_info["off_peak_cost"],
        "worst_case_cost": cost_info["worst_case_cost"],
        "pricing_period": cost_info["pricing_period"],
        "cache_hit_tokens": cost_info["cache_hit_tokens"],
        "cache_miss_tokens": cost_info["cache_miss_tokens"],
        "cache_hit_rate": cost_info["cache_hit_rate"],
        "cost_breakdown": cost_info["cost_breakdown"],
        "currency": currency,
        "pricing_configured": pricing_configured,
        "total_chars": total_chars,
        "content_tokens": content_tokens,
        "analyzed_notes": analyzed_notes,
        "analyzed_comments": analyzed_comments,
        "note_coverage_pct": _pct(analyzed_notes, collected_notes),
        "comment_coverage_pct": _pct(analyzed_comments, collected_comments),
        "truncated": bool(corpus.truncated),
        "review_pass": review_pass,
        "warnings": warnings,
        "execution": execution,
    }


def build_plan_bundle(
    notes: Sequence[Note],
    comments: Sequence[Comment],
    *,
    task: dict[str, Any],
    settings: Settings,
    template_id: str | None = None,
    demo_mode: bool | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """生成三档分析方案（含费用预估与方案摘要 digest）。"""
    template_id = str(template_id or task.get("template_id") or "pain_point")
    if demo_mode is None:
        demo_mode = bool(task.get("demo_mode") or task.get("demo"))
    plan_cfg = settings.analysis_plan
    recommended_mode = str(plan_cfg.default_mode or "balanced")
    if recommended_mode not in MODE_ORDER:
        recommended_mode = "balanced"
    options = [
        _build_option(
            mode=mode,
            notes=notes,
            comments=comments,
            task=task,
            settings=settings,
            template_id=template_id,
            demo_mode=bool(demo_mode),
            recommended_mode=recommended_mode,
            now=now,
        )
        for mode in MODE_ORDER
    ]
    feasible_modes = [opt["mode"] for opt in options if opt["feasible"]]
    if recommended_mode not in feasible_modes and feasible_modes:
        recommended_mode = feasible_modes[0]
        for opt in options:
            opt["recommended"] = opt["mode"] == recommended_mode
    collected_notes = int(task.get("notes_count") or len(notes))
    collected_comments = int(task.get("comments_count") or len(comments))
    effective_notes = len(notes)
    effective_comments = _effective_comment_count(comments)
    corpus_summary = {
        "collected_notes": collected_notes,
        "collected_comments": collected_comments,
        "effective_notes": effective_notes,
        "effective_comments": effective_comments,
        "total_chars": options[1]["total_chars"] if len(options) > 1 else (options[0]["total_chars"] if options else 0),
    }
    digest_payload = {
        "task_id": str(task.get("id") or ""),
        "template_id": template_id,
        "template_params": str(task.get("template_params_json") or ""),
        "notes_count": collected_notes,
        "comments_count": collected_comments,
        "modes": {
            opt["mode"]: opt["execution"] for opt in options
        },
        "pricing": settings.llm.pricing.model_dump(mode="json") if settings.llm.pricing else None,
        "model": settings.llm.primary.model,
    }
    digest = hashlib.sha256(
        json.dumps(digest_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return {
        "kind": "options",
        "task_id": str(task.get("id") or ""),
        "template_id": template_id,
        "corpus": corpus_summary,
        "options": options,
        "recommended_mode": recommended_mode,
        "default_mode": recommended_mode,
        "digest": digest,
        "pricing_configured": any(opt["pricing_configured"] for opt in options),
        "currency": options[0]["currency"] if options else "CNY",
        "manual_override_enabled": bool(plan_cfg.manual_override_enabled),
    }


def get_plan_option(bundle: dict[str, Any], mode: str) -> dict[str, Any] | None:
    key = str(mode or "").strip().lower()
    for option in bundle.get("options") or []:
        if isinstance(option, dict) and option.get("mode") == key:
            return option
    return None


def finalize_plan(
    bundle: dict[str, Any],
    mode: str,
) -> dict[str, Any] | None:
    option = get_plan_option(bundle, mode)
    if option is None:
        return None
    return {
        "kind": "final",
        **option,
        "digest": bundle.get("digest") or "",
        "template_id": bundle.get("template_id") or "",
        "corpus": dict(bundle.get("corpus") or {}),
        "confirmed_at": "",
    }


def build_execution_llm_config(base: LLMConfig, plan: dict[str, Any] | None) -> LLMConfig:
    """把方案快照转换成本次分析临时使用的 LLM 配置（不修改全局配置）。"""
    if not isinstance(plan, dict):
        return base
    execution = plan.get("execution") if isinstance(plan.get("execution"), dict) else plan
    if not isinstance(execution, dict):
        return base
    updates: dict[str, Any] = {}
    mapping = {
        "chunk_token_budget": "chunk_token_budget",
        "max_extract_chunks": "max_extract_chunks",
        "max_note_chars": "max_note_chars",
        "corpus_max_comments_per_note": "corpus_max_comments_per_note",
        "max_calls": "max_calls",
        "input_token_budget": "input_token_budget",
        "output_token_budget": "output_token_budget",
    }
    for source_key, target_key in mapping.items():
        if execution.get(source_key) is not None:
            try:
                updates[target_key] = int(execution[source_key])
            except (TypeError, ValueError):
                continue
    stage = execution.get("stage_max_tokens")
    if isinstance(stage, dict):
        current = base.stage_max_tokens.model_dump()
        for key in ("extract", "cluster", "report", "repair"):
            if stage.get(key) is not None:
                try:
                    current[key] = int(stage[key])
                except (TypeError, ValueError):
                    pass
        updates["stage_max_tokens"] = base.stage_max_tokens.model_copy(update=current)
    return base.model_copy(update=updates) if updates else base


def build_analysis_plan_summary(
    task: dict[str, Any],
    llm_info: Any = None,
) -> dict[str, Any]:
    """从任务快照与本次实际用量生成报告展示用的计划 / 实际对账数据。"""
    raw = task.get("analysis_plan_json")
    plan: dict[str, Any] = {}
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                plan = loaded
        except Exception:  # noqa: BLE001
            plan = {}
    elif isinstance(raw, dict):
        plan = raw
    if not plan or plan.get("kind") != "final" or not isinstance(plan.get("execution"), dict):
        return {}

    def _int(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    def _float(value: Any) -> float:
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    def _llm_field(key: str, default: Any) -> Any:
        if llm_info is None:
            return default
        if isinstance(llm_info, dict):
            return llm_info.get(key, default)
        return getattr(llm_info, key, default)

    actual = {
        "chunks": _int(task.get("analysis_chunks")),
        "calls": _int(_llm_field("calls", task.get("llm_calls") or 0)),
        "prompt_tokens": _int(_llm_field("prompt_tokens", 0)),
        "completion_tokens": _int(_llm_field("completion_tokens", 0)),
        "cache_hit_tokens": _int(_llm_field("cache_hit_tokens", 0)),
        "cache_miss_tokens": _int(_llm_field("cache_miss_tokens", 0)),
        "cost_estimate": round(
            _float(_llm_field("cost_estimate", task.get("analysis_actual_cost") or 0.0)),
            4,
        ),
    }
    summary = dict(plan)
    summary["actual"] = actual
    return summary
