"""FastAPI 应用：页面路由与 JSON API（对应 PRD 8.7）。"""

from __future__ import annotations

import asyncio
import csv
import io
import os
import secrets
import tempfile
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError

from ..analysis_templates import TemplateError, TemplateParamsError, default_registry
from ..config import (
    DEEPSEEK_OFFICIAL_TIERED_PRICES,
    LLMPricingConfig,
    Settings,
    load_settings,
)
from ..local_env import update_env_file
from ..models import (
    MANUAL_FALLBACK_PLATFORMS,
    PLATFORM_LABELS,
    RUNNING_STATUSES,
    CollectRequest,
    PlatformQuota,
    platform_label,
)
from ..login_manager import LoginManager, LoginManagerError
from ..orchestrator import AnalysisReuseError, Orchestrator
from ..process_manager import ProcessManager, ProcessManagerError
from ..llm.prompts import PROMPT_VERSION
from ..pipeline.compare import (
    build_trend_series,
    compare_report_tasks,
    list_report_keywords,
)
from ..pipeline.evaluation import evaluate_report_against_golden, summarize_evaluations
from ..pipeline.importer import ImportValidationError, ImportResult
from ..pipeline.planner import finalize_plan, get_plan_option
from ..pipeline.company_facts import (
    VERIFICATION_STATUSES,
    build_company_facts_view,
)
from ..pipeline.relevance import filter_relevant_corpus
from ..pipeline.report import (
    FALLBACK_LABELS,
    OUTCOME_LABELS,
    WILLINGNESS_LABELS,
    collect_report_warnings,
    csv_export_filename,
    normalize_report_doc,
    render_csv,
    render_html,
    render_markdown,
    template_report_view,
)
from ..resilience.clock import Clock, SystemClock
from ..storage.repository import Repository, row_to_task
from ..storage.sqlite import Database
from ..utils import display_time, display_time_short, dumps_json, loads_json, parse_iso, to_iso
from .runner import TaskRunner
from .scheduler import WatchScheduler

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

STATUS_LABELS = {
    "pending": "排队中",
    "collecting": "采集中",
    "collected": "待分析",
    "needs_manual_input": "需人工导入",
    "analyzing": "分析中",
    "analyzed": "已分析",
    "report_ready": "报告已生成",
    "partial_report": "部分结果",
    "failed": "失败",
}
STATUS_TONES = {
    "pending": "quiet",
    "collecting": "active",
    "collected": "sky",
    "needs_manual_input": "warn",
    "analyzing": "active",
    "analyzed": "sky",
    "report_ready": "ok",
    "partial_report": "amber",
    "failed": "danger",
}
WATCH_RUN_STATUS_LABELS = {
    "created": "已创建",
    "running": "运行中",
    "succeeded": "成功",
    "degraded": "降级完成",
    "failed": "失败",
}
WATCH_RUN_STATUS_TONES = {
    "created": "quiet",
    "running": "active",
    "succeeded": "ok",
    "degraded": "amber",
    "failed": "danger",
}
STATE_LABELS = {
    "CLOSED": "正常",
    "OPEN": "熔断中",
    "HALF_OPEN": "半开试探",
    "DISABLED": "未启用",
    "AVAILABLE": "可用",
}
STATE_TONES = {
    "CLOSED": "ok",
    "OPEN": "danger",
    "HALF_OPEN": "amber",
    "DISABLED": "quiet",
    "AVAILABLE": "sky",
}
SOURCE_TYPE_LABELS = {"mcp": "MCP 源", "manual": "人工兜底", "fixture": "演示数据"}
# 第一阶段只使用免费方案：该付费数据源在页面上锁定关闭
PAID_LOCKED_SOURCE_IDS = {"openany_xhs"}

# 采集原文页标签筛选的中文类型名
TAG_TYPE_LABELS = {
    "risk_type": "风险类型",
    "entity": "涉及对象",
    "object": "对比对象",
    "dimension": "对比维度",
    "scenario": "使用场景",
    "sentiment": "情感倾向",
    "topic": "口碑主题",
    "brand": "品牌或产品",
    "question_type": "问题类型",
    "question_intent": "问题意图",
    "product": "产品",
    "persona": "人群画像",
    "motivation": "购买动机",
    "decision_factor": "决策因素",
    "alternative": "替代方案",
    "barrier": "购买障碍",
    "angle": "选题角度",
    "title_pattern": "标题模式",
    "structure": "内容结构",
    "comment_question": "评论问题",
    "platform": "平台",
    "need_type": "需求类型",
    "priority": "优先级",
    "price_band": "价位带",
    "budget_band": "预算/价位档位",
    "recommendation": "推荐好物",
    "recipient": "适合对象",
    "occasion": "适用场景/节日",
    "highlight": "推荐亮点",
    "caution": "避坑提醒",
    "selling_point": "卖点",
    "compare_pair": "对比组合",
    "change_type": "变化类型",
}


class CreateTaskPayload(BaseModel):
    keyword: str = ""
    mode: str = "run"
    max_notes: int = 30
    max_comments_per_note: int = 30
    max_total_comments: int = 500
    refresh: bool = False
    demo: bool = False
    source: str | None = None
    platforms: list[str] = Field(default_factory=list)
    platform_quotas: dict[str, PlatformQuota] = Field(default_factory=dict)
    template_id: str = "pain_point"
    template_params: Any = None
    reuse_task_id: str | None = None


class ReuseAnalysisPayload(BaseModel):
    template_id: str = "pain_point"
    template_params: Any = None


class FindingFeedbackPayload(BaseModel):
    finding_id: int | None = None
    item_key: str = ""
    verdict: str = ""


class AnalyzePayload(BaseModel):
    force: bool = False
    mode: str | None = None
    confirm: bool = False
    plan_digest: str | None = None


class AnalysisPlanPayload(BaseModel):
    mode: str | None = None


class PainFeedbackPayload(BaseModel):
    pain_rank: int = Field(ge=1, le=100)
    verdict: str
    pain_title: str = ""


class GoldenItemPayload(BaseModel):
    keyword: str = Field(min_length=1, max_length=60)
    title: str = Field(min_length=1, max_length=200)
    aliases: list[str] = Field(default_factory=list)


class CompanyFactSourcePayload(BaseModel):
    field_name: str = Field(default="company_facts", max_length=60)
    url: str = Field(min_length=1, max_length=2000)
    title: str = Field(default="", max_length=200)
    publisher: str = Field(default="", max_length=120)
    published_at: str = Field(default="", max_length=60)
    accessed_at: str = Field(default="", max_length=60)
    verification_status: str = Field(default="candidate", max_length=20)
    note: str = Field(default="", max_length=300)


class CompanyFactsPayload(BaseModel):
    company_name: str = Field(default="", max_length=120)
    unified_social_credit_code: str = Field(default="", max_length=40)
    company_type: str = Field(default="", max_length=60)
    legal_representative: str = Field(default="", max_length=60)
    registered_capital: str = Field(default="", max_length=120)
    paid_in_capital: str = Field(default="", max_length=120)
    establishment_date: str = Field(default="", max_length=40)
    business_status: str = Field(default="", max_length=40)
    registration_authority: str = Field(default="", max_length=80)
    registered_address: str = Field(default="", max_length=200)
    business_scope: str = Field(default="", max_length=400)
    social_insurance_count: str = Field(default="", max_length=60)
    shareholders: list[dict[str, Any]] = Field(default_factory=list)
    key_personnel: list[dict[str, Any]] = Field(default_factory=list)
    risk_items: list[dict[str, Any]] = Field(default_factory=list)
    verification_status: str = Field(default="user_verified", max_length=30)
    query_mode: str = Field(default="manual", max_length=20)
    verified_at: str | None = Field(default=None, max_length=60)
    sources: list[CompanyFactSourcePayload] = Field(default_factory=list)


class LLMKeysPayload(BaseModel):
    primary_key: str | None = Field(default=None, max_length=500)
    fallback_key: str | None = Field(default=None, max_length=500)
    clear_primary: bool = False
    clear_fallback: bool = False


class WebSupplementSettingsPayload(BaseModel):
    """页面可编辑的 DeepSeek 网页搜索与抓取补充配置。"""

    enabled: bool = False
    max_queries_per_task: int = Field(ge=0, le=200)
    max_fetch_per_task: int = Field(ge=0, le=50)
    daily_budget_cny: float = Field(ge=0, le=100000)
    task_budget_s: float = Field(ge=5, le=300)
    default_count: int = Field(ge=1, le=20)
    min_rerank_score: float = Field(ge=0, le=3)
    min_authority: int = Field(ge=0, le=4)
    authoritative_authority: int = Field(ge=0, le=4)
    templates: dict[str, bool] = Field(default_factory=dict)


class SourceSettingPayload(BaseModel):
    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=0, le=99)


class SupplementPayload(BaseModel):
    platforms: list[str] = Field(default_factory=list)


class ResilienceSettingsPayload(BaseModel):
    max_requests_per_minute: int = Field(ge=1, le=1000)
    max_requests_per_hour: int = Field(ge=1, le=100000)
    max_requests_per_day: int = Field(ge=1, le=1000000)
    min_interval_ms: int = Field(ge=0, le=600000)
    max_random_delay_ms: int = Field(ge=0, le=600000)
    task_deadline_s: float = Field(ge=5, le=86400)
    source_deadline_s: float = Field(ge=1, le=86400)
    failure_threshold: int = Field(ge=1, le=100)
    failure_window: int = Field(ge=1, le=1000)
    failure_window_s: int = Field(ge=1, le=86400)
    open_duration_s: int = Field(ge=0, le=86400)
    open_duration_rate_limit_s: int = Field(ge=0, le=86400)
    open_duration_auth_s: int = Field(ge=0, le=86400)
    success_threshold: int = Field(ge=1, le=20)


class LLMTemperaturePayload(BaseModel):
    extract: float = Field(ge=0, le=2)
    cluster: float = Field(ge=0, le=2)
    report: float = Field(ge=0, le=2)


class LLMStageTokensPayload(BaseModel):
    extract: int = Field(ge=256, le=100000)
    cluster: int = Field(ge=256, le=100000)
    report: int = Field(ge=256, le=100000)
    repair: int = Field(ge=256, le=100000)


class LLMSettingsPayload(BaseModel):
    """页面可编辑的 LLM 非密钥参数：模型名、预算、分块与单价。"""

    primary_model: str = Field(min_length=1, max_length=120)
    fallback_enabled: bool = False
    fallback_model: str = Field(default="", max_length=120)
    timeout_s: float = Field(ge=5, le=600)
    max_retries: int = Field(ge=0, le=10)
    input_token_budget: int = Field(ge=1000, le=10_000_000)
    output_token_budget: int = Field(ge=500, le=2_000_000)
    max_calls: int = Field(ge=1, le=200)
    max_extract_chunks: int = Field(ge=1, le=100)
    chunk_token_budget: int = Field(ge=500, le=200_000)
    max_note_chars: int = Field(ge=200, le=100_000)
    corpus_max_comments_per_note: int = Field(default=0, ge=0, le=2000)
    max_repairs: int = Field(ge=0, le=10)
    min_evidence_keep_ratio: float = Field(ge=0, le=1)
    temperature: LLMTemperaturePayload
    stage_max_tokens: LLMStageTokensPayload
    pricing_currency: str = Field(default="CNY", min_length=1, max_length=12)
    pricing_source: str = Field(default="custom", max_length=40)
    pricing_input_per_million: float | None = Field(default=None, ge=0, le=100000)
    pricing_output_per_million: float | None = Field(default=None, ge=0, le=100000)
    analysis_default_mode: str = Field(default="balanced", max_length=20)
    analysis_manual_override_enabled: bool = False


class WatchRulePayload(BaseModel):
    name: str = ""
    keyword: str
    interval_minutes: int = Field(default=1440, ge=5, le=43200)
    max_notes: int = Field(default=30, ge=1, le=100)
    max_comments_per_note: int = Field(default=30, ge=0, le=100)
    max_total_comments: int = Field(default=500, ge=0, le=2000)
    mode: str = "run"
    enabled: bool = True
    demo: bool = False
    refresh: bool = False
    source: str | None = None
    platforms: list[str] = Field(default_factory=list)
    # None 表示未提交配额（编辑时沿用原配额模板）；{} 表示显式清空
    platform_quotas: dict[str, PlatformQuota] | None = None
    # None 表示未提交模板字段（编辑时沿用原模板/参数）
    template_id: str | None = None
    template_params: dict[str, Any] | None = None


class WatchRuleTogglePayload(BaseModel):
    enabled: bool


class PurgePayload(BaseModel):
    days: int | None = Field(default=None, ge=0, le=3650)
    dry_run: bool = True


def _interval_label(minutes: int) -> str:
    value = int(minutes or 0)
    if value % 1440 == 0:
        return f"每 {value // 1440} 天"
    if value % 60 == 0:
        return f"每 {value // 60} 小时"
    return f"每 {value} 分钟"


def _format_cost(value: Any, currency: str = "CNY") -> str:
    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        amount = 0.0
    digits = 4 if abs(amount) >= 0.01 or amount == 0 else 6
    return f"{currency or 'CNY'} {amount:.{digits}f}"


def _format_duration_ms(ms: Any) -> str:
    if ms is None:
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


def _ai_statement_text(doc: dict[str, Any]) -> str:
    ai_info = doc.get("ai_generation")
    if not isinstance(ai_info, dict) or not ai_info:
        ai_info = ((doc.get("template_payload") or {}).get("metrics") or {}).get("ai_generation")
    if not isinstance(ai_info, dict):
        ai_info = {}
    lines = [
        "AI 生成内容声明",
        "",
        f"报告标题：{doc.get('keyword') or ''} {doc.get('template_name') or ''}",
        f"报告编号：{doc.get('report_id') or ''}",
        f"任务编号：{doc.get('task_id') or ''}",
        f"模板：{doc.get('template_name') or ''} v{doc.get('template_version') or ''}",
        f"生成时间：{doc.get('generated_at') or ''}",
        f"生成工具：{ai_info.get('generator') or '洞察台 InsightDeck'}",
        f"AI 生成标识：{'是' if ai_info.get('ai_generated', True) else '否'}",
        "",
        "本报告由 AI 辅助生成，仅基于公开样本与已填写/已标注来源的公开工商信息，不构成法律评价、质量鉴定、投资建议或录用建议。",
        "报告中涉及的个人观点均为公开样本中的匿名化表达；工商信息请以国家企业信用信息公示系统等官方公开信息为准。",
    ]
    sources = (doc.get("template_payload") or {}).get("metrics", {}).get("company_facts", {}).get("sources")
    if isinstance(sources, list) and sources:
        lines.append("")
        lines.append("公开信息来源：")
        for item in sources:
            if isinstance(item, dict) and item.get("url"):
                lines.append(f"- {item.get('title') or item.get('url')} {item.get('url')}")
    return "\n".join(lines) + "\n"


def _add_report_files(archive: zipfile.ZipFile, prefix: str, report: dict[str, Any]) -> None:
    """把单份报告的 Markdown / JSON / CSV / HTML 写入 ZIP 归档（CSV 按模板平铺）。"""
    doc = normalize_report_doc(loads_json(report.get("json"), {}) or {})
    base = f"{prefix.rstrip('/')}/" if prefix else ""
    archive.writestr(f"{base}report.md", report.get("markdown") or "")
    archive.writestr(f"{base}report.json", report.get("json") or "{}")
    archive.writestr(f"{base}{csv_export_filename(doc)}", render_csv(doc))
    archive.writestr(f"{base}report.html", render_html(doc))
    if str(doc.get("template_id") or "") == "company_reputation":
        archive.writestr(f"{base}AI_STATEMENT.txt", _ai_statement_text(doc))


def _report_file_names(report: dict[str, Any]) -> list[str]:
    doc = normalize_report_doc(loads_json(report.get("json"), {}) or {})
    names = ["report.md", "report.json", csv_export_filename(doc), "report.html"]
    if str(doc.get("template_id") or "") == "company_reputation":
        names.append("AI_STATEMENT.txt")
    return names


def _llm_key_statuses(settings: Settings) -> list[dict[str, Any]]:
    entries = (
        ("primary", "主模型", settings.llm.primary.api_key_env, settings.llm.primary.model),
        ("fallback", "备用模型", settings.llm.fallback.api_key_env, settings.llm.fallback.model),
    )
    return [
        {
            "role": role,
            "label": label,
            "env": env_name,
            "model": model,
            "configured": bool(os.environ.get(env_name, "").strip()),
        }
        for role, label, env_name, model in entries
    ]


def _apply_resilience_settings(settings: Settings, payload: "ResilienceSettingsPayload") -> None:
    settings.resilience.task_deadline_s = float(payload.task_deadline_s)
    settings.resilience.source_deadline_s = float(payload.source_deadline_s)
    rate_cfg = settings.resilience.rate_limit.per_source
    rate_cfg.max_requests_per_minute = payload.max_requests_per_minute
    rate_cfg.max_requests_per_hour = payload.max_requests_per_hour
    rate_cfg.max_requests_per_day = payload.max_requests_per_day
    rate_cfg.min_interval_ms = payload.min_interval_ms
    rate_cfg.max_random_delay_ms = payload.max_random_delay_ms
    breaker = settings.resilience.breaker
    breaker.failure_threshold = payload.failure_threshold
    breaker.failure_window = payload.failure_window
    breaker.failure_window_s = payload.failure_window_s
    breaker.open_duration_s = payload.open_duration_s
    breaker.open_duration_rate_limit_s = payload.open_duration_rate_limit_s
    breaker.open_duration_auth_s = payload.open_duration_auth_s
    breaker.success_threshold = payload.success_threshold


def _apply_web_supplement_settings(
    settings: Settings, payload: "WebSupplementSettingsPayload"
) -> None:
    web = settings.web_supplement
    web.enabled = bool(payload.enabled)
    web.max_queries_per_task = int(payload.max_queries_per_task)
    web.max_fetch_per_task = int(payload.max_fetch_per_task)
    web.daily_budget_cny = float(payload.daily_budget_cny)
    web.task_budget_s = float(payload.task_budget_s)
    web.default_count = int(payload.default_count)
    web.min_rerank_score = float(payload.min_rerank_score)
    web.min_authority = int(payload.min_authority)
    web.authoritative_authority = int(payload.authoritative_authority)
    for template_id, enabled in payload.templates.items():
        key = str(template_id or "").strip()
        if not key:
            continue
        base = web.template_config(key)
        web.templates[key] = base.model_copy(update={"enabled": bool(enabled)})


def _web_supplement_payload_dict(settings: Settings) -> dict[str, Any]:
    web = settings.web_supplement
    return {
        "enabled": bool(web.enabled),
        "max_queries_per_task": int(web.max_queries_per_task),
        "max_fetch_per_task": int(web.max_fetch_per_task),
        "daily_budget_cny": float(web.daily_budget_cny),
        "task_budget_s": float(web.task_budget_s),
        "default_count": int(web.default_count),
        "min_rerank_score": float(web.min_rerank_score),
        "min_authority": int(web.min_authority),
        "authoritative_authority": int(web.authoritative_authority),
        "templates": {
            template_id: bool(web.template_config(template_id).enabled)
            for template_id in web.templates
        },
    }


def _apply_llm_settings(settings: Settings, payload: "LLMSettingsPayload") -> None:
    llm = settings.llm
    llm.primary.model = payload.primary_model.strip()
    llm.fallback.enabled = bool(payload.fallback_enabled)
    fallback_model = payload.fallback_model.strip()
    if fallback_model:
        llm.fallback.model = fallback_model
    llm.timeout_s = float(payload.timeout_s)
    llm.max_retries = int(payload.max_retries)
    llm.input_token_budget = int(payload.input_token_budget)
    llm.output_token_budget = int(payload.output_token_budget)
    llm.max_calls = int(payload.max_calls)
    llm.max_extract_chunks = int(payload.max_extract_chunks)
    llm.chunk_token_budget = int(payload.chunk_token_budget)
    llm.max_note_chars = int(payload.max_note_chars)
    llm.corpus_max_comments_per_note = int(payload.corpus_max_comments_per_note)
    llm.max_repairs = int(payload.max_repairs)
    llm.min_evidence_keep_ratio = float(payload.min_evidence_keep_ratio)
    llm.temperature.extract = float(payload.temperature.extract)
    llm.temperature.cluster = float(payload.temperature.cluster)
    llm.temperature.report = float(payload.temperature.report)
    llm.stage_max_tokens.extract = int(payload.stage_max_tokens.extract)
    llm.stage_max_tokens.cluster = int(payload.stage_max_tokens.cluster)
    llm.stage_max_tokens.report = int(payload.stage_max_tokens.report)
    llm.stage_max_tokens.repair = int(payload.stage_max_tokens.repair)
    currency = (payload.pricing_currency or "CNY").strip() or "CNY"
    source = str(payload.pricing_source or "custom").strip().lower()
    if source not in ("custom", "deepseek_official"):
        source = "custom"
    # 保留配置文件中按模型覆盖的单价与分时段策略，页面只编辑统一单价与价格来源
    model_prices = dict(llm.pricing.models) if llm.pricing else {}
    peak_weekdays = list(llm.pricing.peak_weekdays) if llm.pricing else [0, 1, 2, 3, 4]
    peak_ranges = list(llm.pricing.peak_ranges) if llm.pricing else ["09:00-12:00", "14:00-18:00"]
    holidays = list(llm.pricing.holidays) if llm.pricing else []
    timezone_name = llm.pricing.timezone if llm.pricing else "Asia/Shanghai"
    has_flat = (
        payload.pricing_input_per_million is not None
        and payload.pricing_output_per_million is not None
    )
    if has_flat or source == "deepseek_official" or model_prices:
        llm.pricing = LLMPricingConfig(
            currency=currency,
            source=source,
            input_per_million=(
                float(payload.pricing_input_per_million) if has_flat else None
            ),
            output_per_million=(
                float(payload.pricing_output_per_million) if has_flat else None
            ),
            models=model_prices,
            timezone=timezone_name,
            peak_weekdays=peak_weekdays,
            peak_ranges=peak_ranges,
            holidays=holidays,
        )
    else:
        llm.pricing = None
    mode = str(payload.analysis_default_mode or "balanced").strip().lower()
    if mode not in ("fast", "balanced", "quality"):
        mode = "balanced"
    settings.analysis_plan.default_mode = mode
    settings.analysis_plan.manual_override_enabled = bool(
        payload.analysis_manual_override_enabled
    )


def _report_package_bytes(report: dict[str, Any]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        _add_report_files(archive, "", report)
    return buffer.getvalue()


_SOURCE_DIAGNOSTICS: dict[str, tuple[str, str, str, str]] = {
    "AUTH_REQUIRED": (
        "数据源需要登录",
        "登录态已失效或被平台拒绝：到健康页查看登录状态并重新扫码登录后再试，期间可先手动导入数据。",
        "/health",
        "检查登录状态",
    ),
    "CAPTCHA_REQUIRED": (
        "数据源触发验证码",
        "触发验证码或人机校验：请暂停自动采集，风险解除后到健康页手动重置熔断。",
        "/health",
        "去健康页重置",
    ),
    "POLICY_BLOCKED": (
        "平台策略拦截",
        "请求被平台策略拦截：降低采集频率与篇数，稍后重试或改用其他平台/手动导入。",
        "/health",
        "查看健康状态",
    ),
    "QUOTA_EXCEEDED": (
        "数据源额度不足",
        "额度或余额已耗尽：检查该来源的额度配置，或暂时关闭该来源改用免费来源/手动导入。",
        "/data",
        "查看运行配置",
    ),
    "RATE_LIMITED": (
        "触发限流",
        "请求过于频繁或触及本地限流窗口：稍后重试，或到健康页重置限流计数并减少采集篇数。",
        "/health",
        "重置限流",
    ),
    "TIMEOUT": (
        "调用超时",
        "数据源响应超时：减少笔记/评论上限，确认本机 MCP 服务与网络正常后重试。",
        "",
        "",
    ),
    "NETWORK_ERROR": (
        "网络或本地服务不可用",
        "无法连接数据源：确认本机 MCP 服务已启动、端口可达后重试。",
        "/health",
        "查看健康状态",
    ),
    "MCP_CRASH": (
        "MCP 进程异常",
        "数据源进程异常退出：检查依赖与本机日志，重启对应 MCP 服务后重试。",
        "/health",
        "查看健康状态",
    ),
    "EMPTY_RESULT": (
        "数据源返回空结果",
        "关键词在当前平台没有可用结果：尝试更换关键词、放宽条件，或改用其他平台/手动导入。",
        "",
        "",
    ),
    "SCHEMA_INVALID": (
        "数据源返回结构异常",
        "返回字段与适配器约定不一致：检查数据源版本是否变化，必要时切换来源或手动导入。",
        "",
        "",
    ),
}

_QUALITY_REASON_LABELS = {
    "insufficient": "样本量未达门槛",
    "noise_high": "噪声评论比例偏高",
    "duplicate_high": "重复评论比例偏高",
    "low_score": "综合质量分偏低",
    "stale": "内容较旧",
    "empty_result": "有效样本为空",
    "schema_invalid": "字段结构异常",
}


def _task_timings(
    task: dict[str, Any],
    attempts: list[dict[str, Any]],
    llm_calls: list[dict[str, Any]],
) -> dict[str, Any]:
    start = parse_iso(task.get("created_at"))
    end = parse_iso(task.get("finished_at"))
    total_ms = None
    if start is not None and end is not None:
        total_ms = max(0, int((end - start).total_seconds() * 1000))
    collect_ms = sum(int(item.get("latency_ms") or 0) for item in attempts)
    llm_ms = sum(int(item.get("latency_ms") or 0) for item in llm_calls)
    return {"total_ms": total_ms, "collect_ms": collect_ms, "llm_ms": llm_ms}


def _diagnose_task(
    task: dict[str, Any],
    attempts: list[dict[str, Any]],
    llm_calls: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """基于尝试记录、LLM 调用与任务状态给出可执行的排查建议。"""
    findings: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(code: str, title: str, detail: str, link: str = "", link_label: str = "") -> None:
        if code in seen:
            return
        seen.add(code)
        findings.append(
            {"code": code, "title": title, "detail": detail, "link": link, "link_label": link_label}
        )

    for attempt in attempts:
        outcome = str(attempt.get("outcome") or "")
        error_type = str(attempt.get("error_type") or "").upper()
        # 逐个尝试归类，保证同一类错误只提示一次；预算不足跳过时不再重复提示 TIMEOUT
        if outcome != "skipped_deadline" and error_type in _SOURCE_DIAGNOSTICS:
            title, detail, link, link_label = _SOURCE_DIAGNOSTICS[error_type]
            add(error_type, title, detail, link, link_label)
        if outcome == "skipped_breaker_open":
            add(
                "BREAKER_OPEN",
                "熔断器处于打开状态",
                "数据源因连续失败被熔断：到健康页查看错误并手动重置熔断后再运行。",
                "/health",
                "去健康页重置",
            )
        elif outcome == "skipped_deadline":
            add(
                "DEADLINE",
                "任务采集预算不足",
                "在剩余时间内未能完成采集：减少平台数量或笔记上限，或调大任务预算后重试。",
                "/data",
                "查看运行配置",
            )
        elif outcome == "skipped_local_rate_limit":
            add(
                "RATE_LIMITED",
                "触发限流",
                "请求过于频繁或触及本地限流窗口：稍后重试，或到健康页重置限流计数并减少采集篇数。",
                "/health",
                "重置限流",
            )
        elif outcome == "partial":
            details = str(attempt.get("error_detail") or "")
            reasons = [
                label for key, label in _QUALITY_REASON_LABELS.items() if key in details
            ]
            if reasons:
                add(
                    "LOW_QUALITY",
                    "样本质量未达标",
                    "未达标原因：" + "、".join(dict.fromkeys(reasons)) + "。可增加采集篇数、放宽该平台质量门槛或稍后重试。",
                )

    status = str(task.get("status") or "")
    if status == "needs_manual_input":
        add(
            "MANUAL_IMPORT",
            "自动采集未获得可用数据",
            "可手动导入评论/笔记 CSV、JSON 或粘贴文本，继续完成分析。",
            f"/import?task_id={task.get('id')}",
            "去手动导入",
        )
    if status == "partial_report" or int(task.get("llm_degraded") or 0):
        add(
            "LLM_DEGRADED",
            "LLM 分析已降级或未完成",
            "检查模型 API Key、网络与 token 预算；修正后可基于已采集数据重新分析生成完整报告。",
            "/data",
            "查看运行配置",
        )

    failed_calls = [call for call in llm_calls if str(call.get("status") or "ok") != "ok"]
    if any(str(call.get("status")) in ("http_error", "timeout", "rate_limited") for call in failed_calls):
        add(
            "LLM_FAILURE",
            "LLM 调用存在失败",
            "部分模型调用超时、限流或鉴权失败：检查模型 API Key、额度与网络后重试；已保存的采集数据不受影响。",
            "/data",
            "查看运行配置",
        )
    if any(str(call.get("status")) == "budget_exceeded" for call in failed_calls):
        add(
            "LLM_BUDGET",
            "LLM 调用触发预算上限",
            "已用尽 token 或调用次数预算：可减少语料规模，或在配置中调大预算后重新分析。",
            "/data",
            "查看运行配置",
        )
    if any(str(call.get("status")) == "invalid_output" for call in failed_calls):
        add(
            "LLM_INVALID_OUTPUT",
            "模型输出格式异常",
            "出现输出截断或 JSON 解析失败：系统已尝试修复或降级；若反复出现可检查模型与提示词版本后重新分析。",
        )
    return findings


def _template_fields_for_task(task_row: dict[str, Any]) -> dict[str, Any]:
    """任务模板上下文：标识、展示名、版本、参数与结果计数标签（旧任务默认 pain_point）。"""
    registry = default_registry()
    template_id = str(task_row.get("template_id") or "pain_point").strip() or "pain_point"
    definition = registry.get(template_id)
    params = task_row.get("template_params")
    if not isinstance(params, dict):
        params = loads_json(task_row.get("template_params_json"), {}) or {}
    if not isinstance(params, dict):
        params = {}
    version = str(
        task_row.get("template_version") or (definition.version if definition is not None else "1.0")
    )
    return {
        "template_id": template_id,
        "template_name": definition.name if definition is not None else template_id,
        "template_version": version,
        "template_params": params,
        "result_label": definition.result_label if definition is not None else "核心发现",
    }


def _template_threshold_hint(thresholds: dict[str, Any]) -> str:
    """把模板样本门槛汇总成页面提示文案。"""
    parts: list[str] = []
    if thresholds.get("min_notes") is not None:
        parts.append(f"≥{thresholds['min_notes']} 篇笔记")
    if thresholds.get("min_comments") is not None:
        parts.append(f"≥{thresholds['min_comments']} 条评论")
    if thresholds.get("min_evidence_per_item") is not None:
        parts.append(f"每条结论 ≥{thresholds['min_evidence_per_item']} 条独立证据")
    if thresholds.get("min_quality_score") is not None:
        parts.append(f"质量分 ≥{thresholds['min_quality_score']}")
    if thresholds.get("min_samples") is not None:
        parts.append(f"每期有效样本 ≥{thresholds['min_samples']} 条")
    return " / ".join(parts) if parts else "无硬性门槛"


def _api_error_payload(code: str, message: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"detail": message, "code": code, "message": message}
    payload.update(extra)
    return payload


# 采集与研究参数允许范围：校验失败时直接给出最小/最大值，避免只返回英文 Pydantic 报错
PARAM_RANGE_FIELDS: dict[str, tuple[str, int, int]] = {
    "max_notes": ("笔记上限", 1, 100),
    "max_comments_per_note": ("单篇评论上限", 0, 100),
    "max_total_comments": ("总评论上限", 0, 2000),
    "min_quality_score": ("质量分门槛", 0, 100),
    "min_notes": ("最低笔记数", 0, 100),
    "min_total_comments": ("最低评论数", 0, 2000),
    "corpus_max_comments_per_note": ("单篇笔记最多带入评论", 0, 2000),
    "interval_minutes": ("运行间隔（分钟）", 5, 43200),
}


def _validation_error_text(err: dict[str, Any]) -> str:
    loc = [str(part) for part in (err.get("loc") or [])]
    field = loc[-1] if loc else ""
    prefix = ""
    if "platform_quotas" in loc:
        idx = loc.index("platform_quotas")
        if idx + 1 < len(loc) and loc[idx + 1] != field:
            platform_id = loc[idx + 1]
            prefix = f"{PLATFORM_LABELS.get(platform_id, platform_id)} · "
    err_type = str(err.get("type") or "")
    rule = PARAM_RANGE_FIELDS.get(field)
    if rule is not None:
        label, min_value, max_value = rule
        current = err.get("input")
        if err_type in ("less_than_equal", "greater_than_equal", "less_than", "greater_than") and current is not None:
            return (
                f"{prefix}{label}需在 {min_value}–{max_value} 之间"
                f"（当前输入 {current}），请调整后再提交"
            )
        if err_type in ("int_parsing", "int_type", "int_from_float", "float_parsing", "float_type"):
            return f"{prefix}{label}需填写 {min_value}–{max_value} 之间的数字"
        return f"{prefix}{label}需在 {min_value}–{max_value} 之间"
    message = str(err.get("msg") or "参数不合法")
    for redundant in ("Value error, ", "Assertion failed, "):
        if message.startswith(redundant):
            message = message[len(redundant):]
    if err_type == "missing":
        return f"缺少参数：{field or '必填项'}"
    return message


def _validation_error_messages(errors: list[dict[str, Any]]) -> list[str]:
    messages: list[str] = []
    for err in errors:
        message = _validation_error_text(err)
        if message and message not in messages:
            messages.append(message)
    return messages or ["参数不合法"]


def _template_error_payload(exc: TemplateError) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    template_id = getattr(exc, "template_id", None)
    if template_id:
        extra["template_id"] = template_id
    if isinstance(exc, TemplateParamsError):
        extra["errors"] = exc.errors
    return _api_error_payload(exc.code, str(exc), **extra)


def _task_view(task_row: dict[str, Any], tz: str) -> dict[str, Any]:
    task = row_to_task(task_row)
    task.update(_template_fields_for_task(task_row))
    params = task.get("params") or {}
    task["demo_mode"] = bool(params.get("demo_mode"))
    task["platforms"] = list(params.get("platforms") or [])
    task["platform_labels"] = [platform_label(p) for p in task["platforms"]]
    task["platform_stats"] = loads_json(task.get("platform_stats_json"), []) or []
    task["cancelled"] = bool(task.get("cancelled"))
    if task["cancelled"]:
        task["status_label"] = "已取消"
        task["status_tone"] = "quiet"
    else:
        task["status_label"] = STATUS_LABELS.get(task["status"], task["status"])
        task["status_tone"] = STATUS_TONES.get(task["status"], "quiet")
    task["fallback_label"] = FALLBACK_LABELS.get(
        task.get("fallback_reason") or "NONE", task.get("fallback_reason") or ""
    )
    task["created_display"] = display_time(task.get("created_at"), tz)
    task["created_short"] = display_time_short(task.get("created_at"), tz)
    task["finished_display"] = display_time(task.get("finished_at"), tz)
    task["short_id"] = str(task["id"])[:8]
    return task


def _suggest_import_platform(task: dict[str, Any]) -> str:
    """为手动导入页推荐目标平台：优先缺失的手动兜底平台，其次单平台任务。"""
    platforms = [str(item) for item in (task.get("platforms") or []) if item]
    if not platforms:
        return ""
    stats = {
        str(row.get("platform")): row
        for row in (task.get("platform_stats") or [])
        if isinstance(row, dict) and row.get("platform")
    }
    for platform_id in platforms:
        if platform_id in MANUAL_FALLBACK_PLATFORMS:
            stat = stats.get(platform_id)
            if stat is None or stat.get("status") != "ok":
                return platform_id
    if len(platforms) == 1 and platforms[0] in PLATFORM_LABELS:
        return platforms[0]
    return ""


def create_app(
    settings: Settings | None = None,
    clock: Clock | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    settings.ensure_dirs()
    db = Database(settings.sqlite_path)
    db.migrate()
    repo = Repository(db)
    # 启动时把内置模板当前版本同步到 report_templates
    template_registry = default_registry()
    template_registry.sync_to_repo(repo)
    overrides = repo.list_source_overrides()
    for source in settings.sources:
        override = overrides.get(source.id)
        if (
            not override
            or source.type in ("manual", "fixture")
            or source.id in PAID_LOCKED_SOURCE_IDS
        ):
            continue
        try:
            source.enabled = bool(int(override["enabled"]))
            source.priority = int(override["priority"])
        except (TypeError, ValueError):
            continue
    resilience_override = repo.get_resilience_override()
    if resilience_override:
        try:
            _apply_resilience_settings(
                settings, ResilienceSettingsPayload.model_validate(resilience_override)
            )
        except ValidationError:
            pass
    llm_override = repo.get_llm_override()
    if llm_override:
        try:
            _apply_llm_settings(settings, LLMSettingsPayload.model_validate(llm_override))
        except ValidationError:
            pass
    web_override = repo.get_web_supplement_override()
    if web_override:
        try:
            _apply_web_supplement_settings(
                settings, WebSupplementSettingsPayload.model_validate(web_override)
            )
        except ValidationError:
            pass
    orchestrator = Orchestrator(settings, db, repo, clock or SystemClock())
    repo.recover_interrupted_tasks()
    runner = TaskRunner(orchestrator)
    scheduler = WatchScheduler(orchestrator, runner, repo, settings, orchestrator.clock)
    process_manager = ProcessManager(settings, logger=orchestrator.logger)
    login_manager = LoginManager(settings, orchestrator)
    tz_name = settings.app.timezone
    access_token = os.environ.get(settings.security.access_token_env, "").strip()

    app = FastAPI(title="洞察台 InsightDeck", docs_url=None, redoc_url=None)
    app.state.access_token_enabled = bool(access_token)

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        messages = _validation_error_messages(list(exc.errors()))
        return JSONResponse(
            _api_error_payload("INVALID_REQUEST", "；".join(messages)),
            status_code=422,
        )
    app.state.settings = settings
    app.state.db = db
    app.state.repo = repo
    app.state.orchestrator = orchestrator
    app.state.runner = runner
    app.state.scheduler = scheduler
    app.state.process_manager = process_manager
    app.state.login_manager = login_manager
    app.state.clock = orchestrator.clock
    app.state.template_registry = template_registry

    def _page_template_catalog() -> list[dict[str, Any]]:
        """页面渲染与前端动态表单使用的模板清单（含门槛提示文案）。"""
        catalog: list[dict[str, Any]] = []
        for item in template_registry.export_templates(repo):
            entry = dict(item)
            entry["threshold_hint"] = _template_threshold_hint(entry.get("thresholds") or {})
            catalog.append(entry)
        return catalog

    def _linked_reports_for(task_id: str) -> list[dict[str, Any]]:
        rows = repo.list_linked_reports(task_id)
        for row in rows:
            if not row.get("template_name"):
                definition = template_registry.get(row.get("template_id"))
                if definition is not None:
                    row["template_name"] = definition.name
        return rows

    def _has_running_task() -> bool:
        current_id = runner.current_task_id
        if current_id:
            current_row = repo.get_task(current_id)
            if current_row is None or current_row.get("status") in RUNNING_STATUSES:
                return True
        if runner.busy and not current_id:
            return True
        return bool(repo.list_tasks(statuses=["pending", "collecting", "analyzing"], limit=1))

    def _ensure_idle() -> None:
        if _has_running_task():
            raise AnalysisReuseError(
                "TASK_RUNNING", "当前有任务正在运行，请稍后再提交分析", status_code=409
            )

    def _start_reuse_child(
        source_task_id: str,
        template_id: str,
        template_params: Any,
        *,
        not_found_code: str = "TASK_NOT_FOUND",
    ) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        try:
            child = orchestrator.create_reuse_analysis(
                source_task_id,
                template_id=template_id,
                template_params=template_params,
                ensure_idle=_ensure_idle,
            )
        except TemplateError as exc:
            return None, JSONResponse(
                _template_error_payload(exc), status_code=exc.status_code
            )
        except AnalysisReuseError as exc:
            code = not_found_code if exc.code == "TASK_NOT_FOUND" else exc.code
            return None, JSONResponse(
                _api_error_payload(code, str(exc)), status_code=exc.status_code
            )
        scheduled = runner.schedule(
            child["id"], lambda tid=child["id"]: orchestrator.execute_task(tid)
        )
        if not scheduled:
            repo.delete_task(child["id"])
            return None, JSONResponse(
                _api_error_payload("TASK_RUNNING", "任务已在运行或排队中"), status_code=409
            )
        body = {
            "task_id": child["id"],
            "parent_task_id": source_task_id,
            "template_id": child["template_id"],
            "status": "pending",
            "queue_position": runner.queue_position(child["id"]),
        }
        return body, None

    def _normalize_create_template_params(
        template_id: str, template_params: Any
    ) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        if template_params is None:
            return {}, None
        if isinstance(template_params, dict):
            return template_params, None
        try:
            template_registry.validate_params(template_id, template_params, repo=repo)
        except TemplateError as exc:
            return None, JSONResponse(
                _template_error_payload(exc), status_code=exc.status_code
            )
        return {}, None

    def _task_plan_bundle(raw: dict[str, Any]) -> dict[str, Any]:
        task_id = str(raw["id"])
        notes = repo.load_notes(task_id)
        comments = repo.load_comments(task_id)
        if not notes and not comments:
            raise HTTPException(status_code=400, detail="任务尚无可用采集数据，无法生成分析方案")
        keyword = str(raw.get("keyword") or "")
        notes, comments, _, _ = filter_relevant_corpus(
            keyword, notes, comments, platforms=("douyin",)
        )
        if not notes and not comments:
            raise HTTPException(status_code=400, detail="过滤后没有可用于分析的语料")
        definition = orchestrator._resolve_template(raw)
        return orchestrator.plan_options_for_task(
            raw, notes, comments, definition=definition
        )

    def _prepare_analysis_plan(
        raw: dict[str, Any],
        *,
        mode: str | None = None,
        confirm: bool = False,
        plan_digest: str | None = None,
    ) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        task_id = str(raw["id"])
        bundle = _task_plan_bundle(raw)
        stored = loads_json(raw.get("analysis_plan_json"), {}) or {}
        if confirm:
            stored_ok = (
                isinstance(stored, dict)
                and stored.get("kind") == "options"
                and str(stored.get("digest") or "")
            )
            if (
                not plan_digest
                or not stored_ok
                or str(stored.get("digest")) != str(plan_digest)
                or str(bundle.get("digest")) != str(plan_digest)
            ):
                return None, JSONResponse(
                    _api_error_payload(
                        "PLAN_EXPIRED",
                        "分析方案已过期（采集数据、模板或模型单价发生变化），请重新获取方案后再确认。",
                    ),
                    status_code=409,
                )
            chosen = str(mode or stored.get("recommended_mode") or bundle.get("recommended_mode") or "balanced")
        else:
            chosen = str(
                mode
                or raw.get("analysis_mode")
                or bundle.get("recommended_mode")
                or settings.analysis_plan.default_mode
                or "balanced"
            )
        chosen = chosen.strip().lower()
        option = get_plan_option(bundle, chosen)
        if option is None:
            return None, JSONResponse(
                _api_error_payload("INVALID_MODE", f"未知分析档位：{chosen}"),
                status_code=400,
            )
        if not option.get("feasible"):
            detail = "当前档位无法执行：" + "；".join(
                option.get("warnings") or ["超出安全上限"]
            )
            return None, JSONResponse(
                _api_error_payload("PLAN_INFEASIBLE", detail),
                status_code=400,
            )
        final = finalize_plan(bundle, chosen)
        if final is None:  # pragma: no cover - defensive
            return None, JSONResponse(
                _api_error_payload("INVALID_MODE", "无法生成分析方案"), status_code=400
            )
        final["confirmed_at"] = to_iso(orchestrator.clock.now())
        repo.update_task(
            task_id,
            analysis_mode=chosen,
            analysis_plan_json=dumps_json(final),
            analysis_plan_status="confirmed",
            analysis_estimated_cost=option.get("estimated_cost"),
        )
        return final, None

    @app.on_event("startup")
    async def _startup_services() -> None:
        await asyncio.to_thread(process_manager.auto_start)
        scheduler.start()

    @app.on_event("shutdown")
    async def _shutdown_services() -> None:
        await login_manager.close_all()
        await scheduler.stop()
        await asyncio.to_thread(process_manager.shutdown)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def _access_guard(request: Request, call_next):
        if not access_token:
            return await call_next(request)
        path = request.url.path
        if path in ("/login", "/healthz") or path.startswith("/static/"):
            return await call_next(request)
        supplied = ""
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
        if not supplied:
            supplied = request.headers.get("x-access-token", "").strip()
        if not supplied:
            supplied = request.cookies.get("xhs_access_token", "").strip()
        if supplied and secrets.compare_digest(supplied, access_token):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse(
                {"detail": "需要访问令牌，请在请求头携带 Authorization: Bearer <token>"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        next_target = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(
            url=f"/login?next={quote(next_target, safe='/')}", status_code=303
        )
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["dt"] = lambda value: display_time(value, tz_name)
    templates.env.filters["dts"] = lambda value: display_time_short(value, tz_name)
    templates.env.filters["cost"] = _format_cost
    templates.env.filters["duration"] = _format_duration_ms
    templates.env.globals.update(
        STATUS_LABELS=STATUS_LABELS,
        STATUS_TONES=STATUS_TONES,
        STATE_LABELS=STATE_LABELS,
        STATE_TONES=STATE_TONES,
        SOURCE_TYPE_LABELS=SOURCE_TYPE_LABELS,
        OUTCOME_LABELS=OUTCOME_LABELS,
        FALLBACK_LABELS=FALLBACK_LABELS,
        WILLINGNESS_LABELS=WILLINGNESS_LABELS,
        PLATFORM_LABELS=PLATFORM_LABELS,
        TAG_TYPE_LABELS=TAG_TYPE_LABELS,
        platform_label=platform_label,
        APP_VERSION="1.0.0",
    )

    def _platform_choices() -> list[dict[str, Any]]:
        enabled = settings.enabled_auto_sources()
        by_platform: dict[str, list[str]] = {}
        for source in enabled:
            by_platform.setdefault(source.platform_name, []).append(source.id)
        platform_ids = ["xiaohongshu", "bilibili", "weibo", "douyin", "zhihu"]
        for platform_id in by_platform:
            if platform_id not in platform_ids:
                platform_ids.append(platform_id)
        choices = []
        for platform_id in platform_ids:
            has_auto = platform_id in by_platform
            manual_fallback = (not has_auto) and platform_id in MANUAL_FALLBACK_PLATFORMS
            choices.append(
                {
                    "id": platform_id,
                    "label": PLATFORM_LABELS.get(platform_id, platform_id),
                    "available": has_auto or manual_fallback,
                    "mode": "auto" if has_auto else ("manual" if manual_fallback else "unavailable"),
                    "sources": by_platform.get(platform_id, []),
                }
            )
        return choices

    def _dashboard_prefill(
        keyword: str,
        template_task: str,
        template_rule: str,
        *,
        default_platforms: list[str],
        suggest_demo: bool,
    ) -> dict[str, Any]:
        """构造新建研究表单的初始值；支持从历史任务或订阅规则载入参数模板。"""
        prefill: dict[str, Any] = {
            "keyword": " ".join(keyword.split())[:60],
            "max_notes": 30,
            "max_total_comments": 500,
            "max_comments_per_note": 30,
            "platforms": list(default_platforms),
            "platform_quotas": {},
            "demo": suggest_demo,
            "template_label": "",
        }

        def _int_value(value: Any, default: int, lo: int, hi: int) -> int:
            try:
                number = int(value)
            except (TypeError, ValueError):
                return default
            return max(lo, min(hi, number))

        def _apply(source_keyword: str, params: dict[str, Any], label: str) -> None:
            cleaned = " ".join(str(source_keyword or "").split())[:60]
            prefill["keyword"] = prefill["keyword"] or cleaned
            prefill["max_notes"] = _int_value(params.get("max_notes"), 30, 1, 100)
            prefill["max_total_comments"] = _int_value(
                params.get("max_total_comments"), 500, 0, 2000
            )
            prefill["max_comments_per_note"] = _int_value(
                params.get("max_comments_per_note"), 30, 0, 100
            )
            raw_platforms = params.get("platforms")
            if isinstance(raw_platforms, list):
                platforms = [
                    str(item).strip().lower() for item in raw_platforms if str(item).strip()
                ]
                if platforms:
                    prefill["platforms"] = list(dict.fromkeys(platforms))
            raw_quotas = params.get("platform_quotas")
            if isinstance(raw_quotas, dict):
                prefill["platform_quotas"] = {
                    str(key): value
                    for key, value in raw_quotas.items()
                    if isinstance(value, dict)
                }
            prefill["demo"] = bool(params.get("demo_mode", False))
            prefill["template_label"] = label

        if template_task:
            raw = repo.get_task(template_task)
            if raw is not None:
                params = loads_json(raw.get("params_json"), {}) or {}
                _apply(
                    str(raw.get("keyword") or ""),
                    params if isinstance(params, dict) else {},
                    f"任务 {str(raw['id'])[:8]} · {raw.get('keyword') or ''}",
                )
        elif template_rule:
            rule = repo.get_watch_rule(template_rule)
            if rule is not None:
                params = loads_json(rule.get("params_json"), {}) or {}
                name = str(rule.get("name") or rule.get("keyword") or "")
                _apply(
                    str(rule.get("keyword") or ""),
                    params if isinstance(params, dict) else {},
                    f"订阅规则「{name}」",
                )
        return prefill

    def _watch_rule_view(rule: dict[str, Any]) -> dict[str, Any]:
        params = loads_json(rule.get("params_json"), {}) or {}
        last_task_raw = repo.get_task(rule["last_task_id"]) if rule.get("last_task_id") else None
        previous_row = None
        compare = None
        if last_task_raw is not None:
            previous_rows = repo.list_report_tasks(
                keyword=rule["keyword"],
                exclude_task_id=last_task_raw["id"],
                before_created_at=last_task_raw["created_at"],
                limit=1,
            )
            if previous_rows:
                previous_row = previous_rows[0]
                try:
                    compare = compare_report_tasks(repo, previous_row["id"], last_task_raw["id"])
                except ValueError:
                    compare = None
        view = dict(rule)
        view["enabled"] = bool(rule.get("enabled"))
        view["params"] = params
        template_id = str(rule.get("template_id") or "pain_point").strip() or "pain_point"
        template_definition = template_registry.get(template_id)
        template_params = loads_json(rule.get("template_params_json"), {}) or {}
        view["template_id"] = template_id
        view["template_name"] = (
            template_definition.name if template_definition is not None else template_id
        )
        view["template_version"] = (
            template_definition.version if template_definition is not None else "1.0"
        )
        view["template_params"] = template_params if isinstance(template_params, dict) else {}
        recent_runs: list[dict[str, Any]] = []
        for run in repo.list_watch_rule_runs(str(rule.get("id") or ""), limit=5):
            status_value = str(run.get("status") or "created")
            task_id = str(run.get("task_id") or "")
            recent_runs.append(
                {
                    "id": run.get("id"),
                    "rule_id": run.get("rule_id"),
                    "task_id": task_id,
                    "task_short_id": task_id[:8],
                    "run_at": run.get("run_at"),
                    "run_at_display": display_time(run.get("run_at"), tz_name),
                    "status": status_value,
                    "status_label": WATCH_RUN_STATUS_LABELS.get(status_value, status_value),
                    "status_tone": WATCH_RUN_STATUS_TONES.get(status_value, "quiet"),
                }
            )
        view["recent_runs"] = recent_runs
        platforms = [str(item) for item in (params.get("platforms") or []) if str(item or "").strip()]
        view["platforms"] = platforms
        view["platform_labels"] = [platform_label(item) for item in platforms]
        raw_quotas = params.get("platform_quotas")
        view["platform_quotas"] = raw_quotas if isinstance(raw_quotas, dict) else {}
        view["interval_label"] = _interval_label(int(rule.get("interval_minutes") or 0))
        view["next_run_display"] = display_time(rule.get("next_run_at"), tz_name)
        view["last_run_display"] = display_time(rule.get("last_run_at"), tz_name)
        view["last_task"] = _task_view(last_task_raw, tz_name) if last_task_raw else None
        view["previous_task"] = (
            {"id": previous_row["id"], "short_id": str(previous_row["id"])[:8]}
            if previous_row
            else None
        )
        view["compare"] = compare
        return view

    def _watch_rule_request(
        payload: WatchRulePayload,
    ) -> tuple[CollectRequest, str, dict[str, Any], str, dict[str, Any]]:
        raw_template_id = str(payload.template_id or "pain_point").strip() or "pain_point"
        definition = template_registry.require(raw_template_id, repo)
        raw_template_params = (
            payload.template_params if isinstance(payload.template_params, dict) else {}
        )
        template_params = template_registry.validate_params(
            definition.template_id, raw_template_params, repo=repo
        )
        requested_platforms: list[str] = []
        for item in payload.platforms:
            platform_id = str(item or "").strip().lower()
            if platform_id and platform_id not in requested_platforms:
                requested_platforms.append(platform_id)
        if requested_platforms and not payload.demo:
            available = set(settings.available_platforms()) | set(MANUAL_FALLBACK_PLATFORMS)
            missing = [item for item in requested_platforms if item not in available]
            if missing:
                labels = "、".join(PLATFORM_LABELS.get(item, item) for item in missing)
                raise HTTPException(status_code=400, detail=f"所选平台暂无可用的自动数据源：{labels}")
        source_policy = payload.source or "default"
        if requested_platforms and not payload.demo:
            source_policy = "multi_platform"
        platform_quotas: dict[str, PlatformQuota] = {}
        if requested_platforms and not payload.demo:
            for key, quota in (payload.platform_quotas or {}).items():
                platform_id = str(key or "").strip().lower()
                if platform_id and platform_id in requested_platforms:
                    platform_quotas[platform_id] = quota
        try:
            request = CollectRequest(
                keyword=payload.keyword,
                max_notes=payload.max_notes,
                max_comments_per_note=payload.max_comments_per_note,
                max_total_comments=payload.max_total_comments,
                quality_gate=settings.quality_gate,
                source_policy=source_policy,
                refresh=payload.refresh,
                demo_mode=payload.demo,
                platforms=[] if payload.demo else requested_platforms,
                platform_quotas=platform_quotas,
                template_id=definition.template_id,
                template_params=template_params,
            )
        except ValidationError as exc:
            messages = _validation_error_messages(list(exc.errors()))
            raise HTTPException(status_code=400, detail="；".join(messages)) from exc
        if request.demo_mode and settings.demo_source() is None:
            raise HTTPException(status_code=400, detail="配置中缺少演示数据源")
        if request.source_policy not in ("default", "multi_platform") and not request.demo_mode:
            source_cfg = settings.source(request.source_policy)
            if source_cfg is None or not source_cfg.enabled or source_cfg.type == "manual":
                raise HTTPException(status_code=400, detail=f"数据源 {request.source_policy} 不可用")
        mode = payload.mode if payload.mode in ("run", "collect") else "run"
        params_json = {
            "mode": mode,
            "max_notes": payload.max_notes,
            "max_comments_per_note": payload.max_comments_per_note,
            "max_total_comments": payload.max_total_comments,
            "source_policy": request.source_policy,
            "platforms": request.platforms,
            "platform_quotas": {
                key: quota.model_dump(mode="json") for key, quota in platform_quotas.items()
            },
            "refresh": payload.refresh,
            "demo_mode": payload.demo,
        }
        return request, mode, params_json, definition.template_id, template_params

    def _remove_report_files(paths: list[str]) -> int:
        removed = 0
        for path_str in paths:
            try:
                path = Path(path_str)
                if path.exists():
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def render(request: Request, name: str, active_nav: str, **context: Any) -> HTMLResponse:
        payload = {
            "request": request,
            "active_nav": active_nav,
            "settings": settings,
            "tz": tz_name,
            "auth_enabled": bool(access_token),
        }
        payload.update(context)
        return templates.TemplateResponse(request, name, payload)

    # ---------------- access token login & health ----------------

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: str = "", error: str = "") -> HTMLResponse:
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "request": request,
                "next_url": safe_next,
                "error": error,
                "auth_enabled": bool(access_token),
            },
        )

    @app.post("/login")
    async def login_submit(
        request: Request,
        token: str = Form(default=""),
        next: str = Form(default="/"),
    ) -> Response:
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
        if not access_token or not secrets.compare_digest(token.strip(), access_token):
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "request": request,
                    "next_url": safe_next,
                    "error": "访问令牌不正确",
                    "auth_enabled": bool(access_token),
                },
                status_code=401,
            )
        response = RedirectResponse(url=safe_next, status_code=303)
        response.set_cookie(
            "xhs_access_token",
            access_token,
            httponly=True,
            samesite="lax",
            max_age=7 * 24 * 3600,
        )
        return response

    @app.get("/logout")
    async def logout() -> Response:
        response = RedirectResponse(url="/login", status_code=303)
        response.delete_cookie("xhs_access_token")
        return response

    # ---------------- pages ----------------

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(
        request: Request,
        keyword: str = "",
        template_task: str = "",
        template_rule: str = "",
        template_id: str = "",
    ) -> HTMLResponse:
        stats = repo.dashboard_stats()
        recent_tasks = [_task_view(t, tz_name) for t in repo.list_tasks(limit=6)]
        available_templates = _page_template_catalog()
        template_ids = [item["template_id"] for item in available_templates]
        selected_template_id = template_id.strip() if template_id.strip() in template_ids else "pain_point"
        reuse_tasks: list[dict[str, Any]] = []
        for row in repo.list_tasks(limit=50):
            if row.get("status") in RUNNING_STATUSES or bool(row.get("cancelled")):
                continue
            if int(row.get("notes_count") or 0) <= 0:
                continue
            info = _template_fields_for_task(row)
            reuse_tasks.append(
                {
                    "id": row["id"],
                    "short_id": str(row["id"])[:8],
                    "keyword": row.get("keyword") or "",
                    "notes_count": int(row.get("notes_count") or 0),
                    "comments_count": int(row.get("comments_count") or 0),
                    "template_name": info["template_name"],
                }
            )
            if len(reuse_tasks) >= 20:
                break
        health = orchestrator.health_rows()
        enabled_sources = [
            s for s in sorted(settings.sources, key=lambda item: item.priority)
            if s.enabled and s.type != "manual"
        ]
        llm_configured = bool(os.environ.get(settings.llm.primary.api_key_env, "").strip())
        demo_available = settings.demo_source() is not None
        openany_configured = bool(os.environ.get("OPENANY_API_KEY", "").strip())
        suggest_demo = not llm_configured
        watch_rules = [_watch_rule_view(rule) for rule in repo.list_watch_rules()[:4]]
        llm_cost_upper_display = ""
        pricing = settings.llm.pricing
        if pricing is not None and pricing.configured():
            upper = pricing.budget_upper_bound(
                settings.llm.input_token_budget,
                settings.llm.output_token_budget,
                settings.llm.primary.model,
            )
            if upper is not None:
                llm_cost_upper_display = _format_cost(upper, pricing.currency)
        prefill = _dashboard_prefill(
            keyword,
            template_task.strip(),
            template_rule.strip(),
            default_platforms=["xiaohongshu"],
            suggest_demo=suggest_demo,
        )
        selected_template = next(
            (item for item in available_templates if item["template_id"] == selected_template_id),
            None,
        )
        if selected_template is not None:
            prefill["selected_template_name"] = selected_template["name"]
            prefill["selected_template_hint"] = (
                f"{selected_template['name']} v{selected_template['version']}"
                f" · 建议样本：{selected_template['threshold_hint']}"
            )
        else:
            prefill["selected_template_name"] = selected_template_id
            prefill["selected_template_hint"] = selected_template_id
        return render(
            request,
            "dashboard.html",
            "dashboard",
            stats=stats,
            recent_tasks=recent_tasks,
            health=health,
            enabled_sources=enabled_sources,
            llm_configured=llm_configured,
            llm_model=settings.llm.primary.model,
            demo_available=demo_available,
            openany_configured=openany_configured,
            suggest_demo=suggest_demo,
            watch_rules=watch_rules,
            platform_options=_platform_choices(),
            llm_cost_upper_display=llm_cost_upper_display,
            prefill=prefill,
            available_templates=available_templates,
            selected_template_id=selected_template_id,
            reuse_tasks=reuse_tasks,
            page_title="概览",
        )

    @app.get("/tasks", response_class=HTMLResponse)
    async def tasks_page(request: Request, status: str = "all", q: str = "") -> HTMLResponse:
        status_filter = status if status in (
            "all", "running", "done", "partial", "manual", "collected", "failed"
        ) else "all"
        statuses_map = {
            "running": ["pending", "collecting", "analyzing"],
            "done": ["report_ready"],
            "partial": ["partial_report"],
            "manual": ["needs_manual_input"],
            "collected": ["collected", "analyzed"],
            "failed": ["failed"],
        }
        kwargs: dict[str, Any] = {"limit": 100}
        if status_filter in statuses_map:
            kwargs["statuses"] = statuses_map[status_filter]
        if q.strip():
            kwargs["keyword"] = q.strip()
        task_rows = repo.list_tasks(**kwargs)
        tasks = [_task_view(t, tz_name) for t in task_rows]
        counts = repo.status_counts()
        total_count = sum(counts.values())
        filters = [
            ("all", "全部", total_count),
            ("running", "进行中", sum(counts.get(s, 0) for s in ("pending", "collecting", "analyzing"))),
            ("done", "已完成", counts.get("report_ready", 0)),
            ("partial", "部分结果", counts.get("partial_report", 0)),
            ("manual", "需人工导入", counts.get("needs_manual_input", 0)),
            ("collected", "待分析/已分析", counts.get("collected", 0) + counts.get("analyzed", 0)),
            ("failed", "失败", counts.get("failed", 0)),
        ]
        return render(
            request,
            "tasks.html",
            "tasks",
            tasks=tasks,
            counts=counts,
            filters=filters,
            active_filter=status_filter,
            query=q.strip(),
            page_title="任务",
        )

    @app.get("/tasks/{task_id}", response_class=HTMLResponse)
    async def task_detail(request: Request, task_id: str) -> HTMLResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        task = _task_view(raw, tz_name)
        attempts = repo.list_attempts(task_id)
        llm_calls = repo.list_llm_calls(task_id)
        report = repo.get_report(task_id)
        report_versions = repo.list_report_history(task_id)
        report_doc = loads_json(report["json"], {}) if report else {}
        pain_points_models = repo.list_pain_points(task_id)
        pain_points = [p.model_dump(mode="json") for p in pain_points_models]
        if report_doc.get("pain_points"):
            pain_points = report_doc["pain_points"]
        opportunities = report_doc.get("opportunities", []) or []
        summary = report_doc.get("summary", "") or ""
        limitations = report_doc.get("limitations", []) or []
        manual_imports = repo.list_manual_imports(task_id)
        live = orchestrator.live_state(task_id)
        running = task["status"] in RUNNING_STATUSES
        importable = task["status"] in (
            "needs_manual_input",
            "collected",
            "analyzed",
            "report_ready",
            "partial_report",
            "failed",
        ) and not task["cancelled"]
        has_collected_data = bool(task["notes_count"] or task["comments_count"])
        can_force_analyze = task["status"] in ("analyzed", "report_ready", "partial_report") or (
            task["status"] == "failed" and has_collected_data and not task["cancelled"]
        )
        quality_components = task.get("quality_components") or {}
        pricing = settings.llm.pricing
        pricing_configured = bool(pricing is not None and pricing.configured())
        task_cost = sum(float(call.get("cost_estimate") or 0) for call in llm_calls)
        timings = _task_timings(task, attempts, llm_calls)
        diagnostics = _diagnose_task(task, attempts, llm_calls)
        supplement_platforms: list[str] = []
        if (
            not raw.get("corpus_task_id")
            and task.get("platforms")
            and not task["demo_mode"]
            and not task["cancelled"]
            and task["status"] not in RUNNING_STATUSES
        ):
            stats_by_platform = {
                str(row.get("platform")): row
                for row in task.get("platform_stats", [])
                if isinstance(row, dict) and row.get("platform")
            }
            for platform_id in task["platforms"]:
                row = stats_by_platform.get(platform_id)
                if (row is None or row.get("status") != "ok") and settings.enabled_auto_sources(
                    platform_id
                ):
                    supplement_platforms.append(platform_id)
        supplement_labels = " / ".join(platform_label(item) for item in supplement_platforms)
        manual_fallback_platforms = [
            platform_id
            for platform_id in MANUAL_FALLBACK_PLATFORMS
            if not settings.enabled_auto_sources(platform_id)
        ]
        template_info = _template_fields_for_task(raw)
        company_facts_view = (
            build_company_facts_view(repo.get_company_facts(task_id))
            if template_info["template_id"] == "company_reputation"
            else None
        )
        linked_reports = _linked_reports_for(task_id)
        corpus_source_task = (
            repo.get_task(raw["corpus_task_id"]) if raw.get("corpus_task_id") else None
        )
        available_templates = _page_template_catalog()
        can_reanalyze = int(task.get("notes_count") or 0) >= 1 and not running
        if template_info["template_id"] == "pain_point":
            result_count = len(pain_points)
        else:
            sections = (report_doc.get("template_payload") or {}).get("sections") or []
            result_count = sum(
                len(section.get("items") or [])
                for section in sections
                if isinstance(section, dict)
            )
            if not result_count:
                result_count = len(repo.list_report_findings(task_id))
        reanalyze_options = [
            item
            for item in available_templates
            if item["template_id"] != template_info["template_id"]
        ]
        reanalyze_ids = [item["template_id"] for item in reanalyze_options]
        requested_reanalyze = str(request.query_params.get("template_id") or "").strip()
        default_reanalyze_template = (
            requested_reanalyze
            if requested_reanalyze in reanalyze_ids
            else (reanalyze_ids[0] if reanalyze_ids else "")
        )
        reanalyze_auto_open = str(request.query_params.get("reanalyze") or "").strip() == "1"
        return render(
            request,
            "task_detail.html",
            "tasks",
            task=task,
            template_info=template_info,
            template_id=template_info["template_id"],
            template_name=template_info["template_name"],
            template_version=template_info["template_version"],
            template_params=template_info["template_params"],
            company_facts_view=company_facts_view,
            result_label=template_info["result_label"],
            corpus_task_id=raw.get("corpus_task_id"),
            corpus_source_task=corpus_source_task,
            linked_reports=linked_reports,
            available_templates=available_templates,
            can_reanalyze=can_reanalyze,
            result_count=result_count,
            reanalyze_options=reanalyze_options,
            default_reanalyze_template=default_reanalyze_template,
            reanalyze_auto_open=reanalyze_auto_open,
            attempts=attempts,
            llm_calls=llm_calls,
            report=report,
            report_versions=report_versions,
            report_doc=report_doc,
            pain_points=pain_points,
            opportunities=opportunities,
            summary=summary,
            limitations=limitations,
            manual_imports=manual_imports,
            live=live,
            running=running,
            importable=importable,
            can_force_analyze=can_force_analyze,
            quality_components=quality_components,
            task_cost=task_cost,
            pricing_configured=pricing_configured,
            pricing_currency=pricing.currency if pricing else "CNY",
            timings=timings,
            diagnostics=diagnostics,
            supplement_platforms=supplement_platforms,
            supplement_labels=supplement_labels,
            manual_fallback_platforms=manual_fallback_platforms,
            page_title=task["keyword"],
        )

    def _report_version_for(task_id: str, report_id: str = "") -> dict[str, Any] | None:
        if report_id:
            row = repo.get_report_version(task_id, report_id)
            if row is not None:
                row["id"] = row.get("report_id") or report_id
            return row
        return repo.get_report(task_id)

    @app.get("/reports/{task_id}/share", response_class=HTMLResponse)
    async def shared_report_page(task_id: str, report_id: str = "") -> HTMLResponse:
        raw = repo.get_task(task_id)
        report = _report_version_for(task_id, report_id)
        if raw is None or report is None:
            raise HTTPException(status_code=404, detail="报告不存在")
        doc = normalize_report_doc(
            loads_json(report["json"], {}) or {},
            fallback_template_id=report.get("template_id") or raw.get("template_id"),
            task=raw,
        )
        return HTMLResponse(
            render_html(doc),
            headers={"X-Robots-Tag": "noindex"},
        )

    @app.get("/reports/{task_id}", response_class=HTMLResponse)
    async def report_page(request: Request, task_id: str, report_id: str = "") -> HTMLResponse:
        raw = repo.get_task(task_id)
        current_report = repo.get_report(task_id)
        report = _report_version_for(task_id, report_id)
        if raw is None or report is None:
            raise HTTPException(status_code=404, detail="报告不存在")
        current_report_id = str(current_report.get("id")) if current_report else str(report.get("id") or "")
        selected_report_id = str(report.get("id") or "")
        selected_is_historical = bool(report_id and selected_report_id != current_report_id)
        history_rows = repo.list_report_history(task_id)
        if not history_rows and current_report is not None:
            history_rows = [
                {
                    "report_id": current_report_id,
                    "status": current_report.get("status"),
                    "created_at": current_report.get("created_at"),
                    "template_id": current_report.get("template_id"),
                    "template_version": current_report.get("template_version"),
                }
            ]
        report_versions: list[dict[str, Any]] = []
        for row in history_rows:
            item = dict(row)
            item["created_display"] = display_time(item.get("created_at"), tz_name)
            definition = template_registry.get(str(item.get("template_id") or "pain_point"))
            item["template_name"] = (
                definition.name if definition is not None else str(item.get("template_id") or "pain_point")
            )
            item["is_current"] = str(item.get("report_id") or "") == current_report_id
            report_versions.append(item)
        report["created_display"] = display_time(report.get("created_at"), tz_name)
        task = _task_view(raw, tz_name)
        doc = normalize_report_doc(
            loads_json(report["json"], {}) or {},
            fallback_template_id=report.get("template_id") or raw.get("template_id"),
            task=raw,
        )
        if not doc.get("status"):
            doc["status"] = report.get("status") or "complete"
        report_tz = tz_name
        doc["generated_display"] = display_time(doc.get("generated_at"), report_tz)
        previous_rows = repo.list_report_tasks(
            keyword=raw["keyword"],
            exclude_task_id=task_id,
            before_created_at=raw["created_at"],
            limit=1,
        )
        previous_task_id = previous_rows[0]["id"] if previous_rows else None
        feedback_rows = repo.list_pain_feedback(task_id)
        feedback_map = {int(item["pain_rank"]): item for item in feedback_rows}
        feedback_counts = {
            "useful": sum(1 for item in feedback_rows if item["verdict"] == "useful"),
            "useless": sum(1 for item in feedback_rows if item["verdict"] == "useless"),
        }
        template_id = str(doc.get("template_id") or "pain_point")
        display_markdown = (
            report["markdown"] if template_id == "pain_point" else render_markdown(doc)
        )
        view = template_report_view(doc)
        template_partial = {
            "pitfall": "report_partials/pitfall.html",
            "buying_compare": "report_partials/buying_compare.html",
            "content_insight": "report_partials/generic.html",
            "voc": "report_partials/generic.html",
            "category_landscape": "report_partials/generic.html",
            "monitoring": "report_partials/generic.html",
            "recommendation": "report_partials/generic.html",
            "company_reputation": "report_partials/company_reputation.html",
        }.get(template_id, "report_partials/generic.html")
        template_warnings = view["warnings"] if template_id != "pain_point" else []
        finding_feedback_rows = repo.list_finding_feedback(task_id, template_id=template_id)
        finding_feedback_map = {
            str(row.get("item_key") or ""): row for row in finding_feedback_rows
        }
        limitations = list(doc.get("limitations") or [])
        for extra in (doc.get("template_payload") or {}).get("limitations") or []:
            if extra and extra not in limitations:
                limitations.append(extra)
        return render(
            request,
            "report.html",
            "tasks",
            task=task,
            report=report,
            doc=doc,
            markdown=display_markdown,
            previous_task_id=previous_task_id,
            feedback_map=feedback_map,
            feedback_counts=feedback_counts,
            template_view=view,
            view=view,
            template_partial=template_partial,
            template_warnings=template_warnings,
            finding_feedback_map=finding_feedback_map,
            report_limitations=limitations,
            report_versions=report_versions,
            selected_report_id=selected_report_id,
            selected_is_historical=selected_is_historical,
            latest_report_id=current_report_id,
            page_title=f"{task['keyword']} 报告",
        )

    @app.get("/reports", response_class=HTMLResponse)
    async def reports_page(
        request: Request,
        q: str = "",
        status: str = "all",
        template_id: str = "",
    ) -> HTMLResponse:
        rows = repo.list_report_tasks(limit=2000)
        page_templates = _page_template_catalog()
        template_name_map = {item["template_id"]: item["name"] for item in page_templates}
        template_filter_options = [{"id": "", "label": "全部模板"}] + [
            {"id": item["template_id"], "label": f"{item['name']} v{item['version']}"}
            for item in page_templates
        ]
        selected_template = template_id.strip()
        if selected_template == "all" or selected_template not in template_name_map:
            selected_template = ""
        if selected_template:
            rows = [
                row
                for row in rows
                if str(row.get("report_template_id") or row.get("template_id") or "pain_point")
                == selected_template
            ]
        previous_by_task: dict[str, str] = {}
        for index, row in enumerate(rows):
            for other in rows[index + 1 :]:
                if other["keyword"] == row["keyword"]:
                    previous_by_task[row["id"]] = other["id"]
                    break
        status_filter = status if status in ("all", "complete", "partial") else "all"
        query = q.strip()
        lowered = query.lower()
        report_filters = [
            ("all", "全部", len(rows)),
            ("complete", "完整报告", sum(1 for r in rows if r.get("report_status") == "complete")),
            ("partial", "兜底报告", sum(1 for r in rows if r.get("report_status") != "complete")),
        ]
        report_tasks = []
        for row in rows:
            if status_filter == "complete" and row.get("report_status") != "complete":
                continue
            if status_filter == "partial" and row.get("report_status") == "complete":
                continue
            if lowered and lowered not in str(row.get("keyword") or "").lower():
                continue
            task = _task_view(row, tz_name)
            report_template_id = str(
                row.get("report_template_id") or row.get("template_id") or "pain_point"
            )
            definition = template_registry.get(report_template_id)
            task["report_id"] = row.get("report_id")
            task["report_status"] = row.get("report_status")
            task["report_created_display"] = display_time(row.get("report_created_at"), tz_name)
            task["previous_task_id"] = previous_by_task.get(row["id"])
            task["report_template_id"] = report_template_id
            task["report_template_name"] = (
                row.get("report_template_name")
                or task.get("template_name")
                or (definition.name if definition is not None else "")
                or template_name_map.get(report_template_id)
                or report_template_id
            )
            task["report_template_version"] = str(
                row.get("report_template_version")
                or (definition.version if definition is not None else "1.0")
            )
            report_tasks.append(task)
        return render(
            request,
            "reports.html",
            "reports",
            report_tasks=report_tasks,
            report_filters=report_filters,
            template_filter_options=template_filter_options,
            selected_template=selected_template,
            active_filter=status_filter,
            query=query,
            page_title="报告中心",
        )

    @app.get("/keywords", response_class=HTMLResponse)
    async def keywords_page(request: Request) -> HTMLResponse:
        library = repo.list_keyword_library()
        rules_by_keyword: dict[str, list[dict[str, Any]]] = {}
        for rule in repo.list_watch_rules():
            rules_by_keyword.setdefault(str(rule["keyword"]), []).append(rule)
        known = {item["keyword"] for item in library}
        for keyword in rules_by_keyword:
            if keyword not in known:
                library.append(
                    {
                        "keyword": keyword,
                        "task_count": 0,
                        "report_count": 0,
                        "latest_task": None,
                        "latest_report_task_id": None,
                    }
                )
        keywords = []
        for item in library:
            latest = item.get("latest_task")
            status = latest.get("status") if latest else None
            cancelled = bool(latest and latest.get("cancelled"))
            rules = rules_by_keyword.get(item["keyword"], [])
            keywords.append(
                {
                    **item,
                    "latest_short_id": str(latest["id"])[:8] if latest else "",
                    "latest_display": display_time(latest["created_at"], tz_name) if latest else "",
                    "latest_status_label": (
                        "已取消"
                        if cancelled
                        else (STATUS_LABELS.get(status, status) if status else "")
                    ),
                    "latest_status_tone": (
                        "quiet"
                        if cancelled or not status
                        else STATUS_TONES.get(status, "quiet")
                    ),
                    "watch_count": len(rules),
                    "watch_enabled": any(bool(rule["enabled"]) for rule in rules),
                }
            )
        return render(
            request,
            "keywords.html",
            "keywords",
            keywords=keywords,
            page_title="关键词库",
        )

    @app.get("/trends", response_class=HTMLResponse)
    async def trends_page(request: Request, keyword: str = "") -> HTMLResponse:
        keywords = list_report_keywords(repo)
        selected = keyword.strip()
        if not selected and keywords:
            selected = keywords[0]["keyword"]
        series = (
            build_trend_series(repo, selected, limit=30)
            if selected
            else {"keyword": "", "report_count": 0, "points": []}
        )
        return render(
            request,
            "trends.html",
            "trends",
            keywords=keywords,
            selected_keyword=selected,
            series=series,
            page_title="趋势监控",
        )

    @app.get("/compare", response_class=HTMLResponse)
    async def report_compare_page(request: Request, left: str = "", right: str = "") -> HTMLResponse:
        rows = repo.list_report_tasks(limit=100)
        options = []
        for row in rows:
            task = _task_view(row, tz_name)
            task["report_created_display"] = display_time(row.get("report_created_at"), tz_name)
            options.append(task)
        option_ids = {item["id"] for item in options}
        if not left or not right:
            if len(options) >= 2:
                right = right or options[0]["id"]
                if not left:
                    same_keyword = next(
                        (
                            item["id"]
                            for item in options[1:]
                            if item["keyword"] == options[0]["keyword"]
                        ),
                        None,
                    )
                    left = same_keyword or options[1]["id"]
            else:
                right = right or (options[0]["id"] if options else "")
                left = left or ""
        comparison = None
        error = None
        if left and right:
            if left not in option_ids or right not in option_ids:
                error = "所选报告不存在或已被清理"
            elif left == right:
                error = "请选择两份不同的报告进行对比"
            else:
                try:
                    comparison = compare_report_tasks(repo, left, right)
                except ValueError as exc:
                    error = str(exc)
        return render(
            request,
            "compare.html",
            "reports",
            options=options,
            left=left,
            right=right,
            comparison=comparison,
            error=error,
            page_title="报告对比",
        )

    @app.get("/tasks/{task_id}/data", response_class=HTMLResponse)
    async def task_data_page(
        request: Request,
        task_id: str,
        q: str = "",
        kind: str = "all",
        platform: str = "",
        tag_type: str = "",
        tag_value: str = "",
    ) -> HTMLResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        task = _task_view(raw, tz_name)
        all_notes = repo.load_notes(task_id)
        all_comments = repo.load_comments(task_id)
        platform_counts: dict[str, dict[str, int]] = {}
        for note in all_notes:
            pid = (note.platform or "xiaohongshu").strip().lower()
            entry = platform_counts.setdefault(pid, {"notes": 0, "comments": 0})
            entry["notes"] += 1
        for comment in all_comments:
            pid = (comment.platform or "xiaohongshu").strip().lower()
            entry = platform_counts.setdefault(pid, {"notes": 0, "comments": 0})
            entry["comments"] += 1
        platform_order: list[str] = []
        for row in task.get("platform_stats") or []:
            pid = str(row.get("platform") or "").strip().lower()
            if pid in platform_counts and pid not in platform_order:
                platform_order.append(pid)
        for pid in platform_counts:
            if pid not in platform_order:
                platform_order.append(pid)
        platform_options = [
            {
                "platform": pid,
                "label": platform_label(pid),
                **platform_counts[pid],
            }
            for pid in platform_order
        ]
        selected_platform = platform.strip().lower()
        if selected_platform not in platform_counts:
            selected_platform = ""
        notes = all_notes
        comments = all_comments
        if selected_platform:
            notes = [
                note
                for note in notes
                if (note.platform or "xiaohongshu").strip().lower() == selected_platform
            ]
            comments = [
                comment
                for comment in comments
                if (comment.platform or "xiaohongshu").strip().lower() == selected_platform
            ]
        keyword = q.strip().lower()
        if keyword:
            notes = [
                note
                for note in notes
                if keyword in f"{note.note_id} {note.title} {note.content}".lower()
            ]
            comments = [
                comment
                for comment in comments
                if keyword in f"{comment.comment_id} {comment.note_id} {comment.content}".lower()
            ]
        # 模板标签筛选：仅影响笔记/评论列表，非法或未知标签忽略
        tag_rows = repo.list_corpus_tags(task_id)
        known_types = {str(row.get("tag_type") or "") for row in tag_rows}
        values_by_type: dict[str, set[str]] = {}
        for row in tag_rows:
            values_by_type.setdefault(str(row.get("tag_type") or ""), set()).add(
                str(row.get("tag_value") or "")
            )
        selected_tag_type = tag_type.strip()
        selected_tag_value = tag_value.strip()
        if selected_tag_type and selected_tag_type not in known_types:
            selected_tag_type = ""
            selected_tag_value = ""
        if selected_tag_value:
            if selected_tag_type:
                allowed_values = values_by_type.get(selected_tag_type, set())
            else:
                allowed_values = set().union(*values_by_type.values()) if values_by_type else set()
            if selected_tag_value not in allowed_values:
                selected_tag_type = ""
                selected_tag_value = ""
        if selected_tag_type or selected_tag_value:
            tag_links = repo.list_content_tags(
                task_id,
                tag_type=selected_tag_type or None,
                tag_value=selected_tag_value or None,
            )
            tagged_notes = {
                (
                    str(row.get("platform") or "xiaohongshu").strip().lower(),
                    str(row.get("content_id") or ""),
                )
                for row in tag_links
                if str(row.get("content_type") or "") == "note"
            }
            tagged_comments = {
                (
                    str(row.get("platform") or "xiaohongshu").strip().lower(),
                    str(row.get("content_id") or ""),
                )
                for row in tag_links
                if str(row.get("content_type") or "") == "comment"
            }
            notes = [
                note
                for note in notes
                if (
                    (note.platform or "xiaohongshu").strip().lower(),
                    note.note_id,
                )
                in tagged_notes
            ]
            comments = [
                comment
                for comment in comments
                if (
                    (comment.platform or "xiaohongshu").strip().lower(),
                    comment.comment_id,
                )
                in tagged_comments
            ]
        note_map = {note.note_id: note for note in all_notes}
        comments_by_note: dict[str, list[Any]] = {}
        for comment in comments:
            comments_by_note.setdefault(comment.note_id, []).append(comment)
        tag_template_names: dict[str, str] = {}
        for row in tag_rows:
            template_key = str(row.get("template_id") or "")
            if template_key and template_key not in tag_template_names:
                definition = template_registry.get(template_key)
                tag_template_names[template_key] = (
                    definition.name if definition is not None else template_key
                )
        return render(
            request,
            "data_view.html",
            "tasks",
            task=task,
            notes=notes,
            comments=comments,
            note_map=note_map,
            comments_by_note=comments_by_note,
            query=q.strip(),
            kind=kind if kind in ("all", "notes", "comments") else "all",
            platform_options=platform_options,
            selected_platform=selected_platform,
            tag_options=tag_rows,
            tag_template_names=tag_template_names,
            tag_type_labels=TAG_TYPE_LABELS,
            selected_tag_type=selected_tag_type,
            selected_tag_value=selected_tag_value,
            page_title=f"{task['keyword']} 采集原文",
        )

    @app.get("/watch", response_class=HTMLResponse)
    async def watch_page(request: Request) -> HTMLResponse:
        rules = [_watch_rule_view(rule) for rule in repo.list_watch_rules()]
        available_templates = _page_template_catalog()
        template_ids = [item["template_id"] for item in available_templates]
        selected_template_id = str(request.query_params.get("template_id") or "").strip()
        if selected_template_id not in template_ids:
            selected_template_id = (
                "pain_point" if "pain_point" in template_ids else (template_ids[0] if template_ids else "pain_point")
            )
        return render(
            request,
            "watch.html",
            "watch",
            rules=rules,
            available_templates=available_templates,
            selected_template_id=selected_template_id,
            notifications=settings.notifications,
            notify_configured=orchestrator.notifier.configured,
            platform_options=_platform_choices(),
            page_title="订阅监控",
        )

    @app.get("/usage", response_class=HTMLResponse)
    async def usage_page(request: Request) -> HTMLResponse:
        usage = repo.usage_summary(14, orchestrator.clock.now())
        health = orchestrator.health_rows()
        pricing = settings.llm.pricing
        pricing_configured = bool(pricing is not None and pricing.configured())
        feedback_by_version: dict[str, dict[str, Any]] = {}
        for row in repo.pain_feedback_summary():
            version = str(row.get("prompt_version") or "未记录")
            entry = feedback_by_version.setdefault(
                version,
                {
                    "version": version,
                    "useful": 0,
                    "useless": 0,
                    "report_count": 0,
                    "pain_total": 0,
                },
            )
            verdict = str(row.get("verdict") or "")
            if verdict in ("useful", "useless"):
                entry[verdict] += int(row.get("count") or 0)
        for row in repo.list_report_tasks(limit=5000):
            report = repo.get_report(row["id"])
            if report is None:
                continue
            doc = loads_json(report["json"], {}) or {}
            version = str(doc.get("prompt_version") or "未记录")
            entry = feedback_by_version.setdefault(
                version,
                {
                    "version": version,
                    "useful": 0,
                    "useless": 0,
                    "report_count": 0,
                    "pain_total": 0,
                },
            )
            entry["report_count"] += 1
            entry["pain_total"] += len(doc.get("pain_points") or [])
        feedback_stats = []
        for entry in feedback_by_version.values():
            total = entry["useful"] + entry["useless"]
            entry["total"] = total
            entry["useful_rate"] = round(100.0 * entry["useful"] / total, 1) if total else 0.0
            entry["avg_pain_points"] = (
                round(entry["pain_total"] / entry["report_count"], 1)
                if entry["report_count"]
                else 0.0
            )
            feedback_stats.append(entry)
        feedback_stats.sort(key=lambda item: item["version"], reverse=True)
        return render(
            request,
            "usage.html",
            "usage",
            usage=usage,
            health=health,
            res_cfg=settings.resilience,
            pricing_configured=pricing_configured,
            pricing_currency=pricing.currency if pricing else "CNY",
            feedback_stats=feedback_stats,
            page_title="用量统计",
        )

    @app.get("/eval", response_class=HTMLResponse)
    async def eval_page(request: Request, keyword: str = "") -> HTMLResponse:
        golden_items = repo.list_golden_items()
        golden_by_keyword: dict[str, list[dict[str, Any]]] = {}
        for item in golden_items:
            golden_by_keyword.setdefault(str(item["keyword"]), []).append(item)
        keyword_options: list[str] = []
        for row in list_report_keywords(repo):
            name = str(row["keyword"])
            if name not in keyword_options:
                keyword_options.append(name)
        for name in sorted(golden_by_keyword):
            if name not in keyword_options:
                keyword_options.append(name)
        eval_rows: list[dict[str, Any]] = []
        if golden_by_keyword:
            for row in repo.list_report_tasks(limit=1000):
                items = golden_by_keyword.get(str(row["keyword"]))
                if not items:
                    continue
                report = repo.get_report(row["id"])
                if report is None:
                    continue
                doc = loads_json(report["json"], {}) or {}
                pain_titles = [
                    str(point.get("title") or "")
                    for point in (doc.get("pain_points") or [])
                    if isinstance(point, dict)
                ]
                metrics = evaluate_report_against_golden(pain_titles, items)
                eval_rows.append(
                    {
                        "task_id": row["id"],
                        "short_id": str(row["id"])[:8],
                        "keyword": row["keyword"],
                        "prompt_version": doc.get("prompt_version") or "未记录",
                        "created_display": display_time(row.get("report_created_at"), tz_name),
                        **metrics,
                    }
                )
                if len(eval_rows) >= 200:
                    break
        golden_groups = [
            {"keyword": name, "items": golden_by_keyword[name]}
            for name in sorted(golden_by_keyword)
        ]
        return render(
            request,
            "eval.html",
            "eval",
            golden_items=golden_items,
            golden_groups=golden_groups,
            keyword_options=keyword_options,
            prefill_keyword=keyword.strip(),
            eval_rows=eval_rows,
            version_summary=summarize_evaluations(eval_rows),
            page_title="效果评估",
        )

    @app.get("/data", response_class=HTMLResponse)
    async def data_page(request: Request) -> HTMLResponse:
        stats = repo.storage_stats()
        pricing = settings.llm.pricing
        pricing_configured = bool(pricing is not None and pricing.configured())
        web_cfg = settings.web_supplement
        web_template_rows = [
            {
                "template_id": definition.template_id,
                "name": definition.name,
                "enabled": bool(web_cfg.template_config(definition.template_id).enabled),
                "entity_limit": int(web_cfg.template_config(definition.template_id).entity_limit),
                "query_limit": int(web_cfg.template_config(definition.template_id).query_limit_per_entity),
                "fetch_limit": int(web_cfg.template_config(definition.template_id).fetch_limit),
            }
            for definition in orchestrator.templates.list_definitions()
        ]
        web_status = {
            "api_key_configured": bool(os.environ.get(web_cfg.api_key_env, "").strip()),
            "daily_spent_cny": orchestrator.web_supplement.cache.daily_spend_cny(),
            "provider": web_cfg.provider,
            "base_url": web_cfg.base_url,
            "api_key_env": web_cfg.api_key_env,
        }
        return render(
            request,
            "data.html",
            "data",
            stats=stats,
            retention_days=settings.security.anonymized_retention_days,
            recent_logs=orchestrator.logger.recent(limit=80),
            llm_cfg=settings.llm,
            analysis_cfg=settings.analysis_plan,
            llm_keys=_llm_key_statuses(settings),
            web_cfg=web_cfg,
            web_status=web_status,
            web_template_rows=web_template_rows,
            env_file_path=str(settings.base_dir / ".env"),
            quality_cfg=settings.quality_gate,
            security_cfg=settings.security,
            resilience_cfg=settings.resilience,
            notify_configured=orchestrator.notifier.configured,
            prompt_version=PROMPT_VERSION,
            pricing_configured=pricing_configured,
            pricing_currency=pricing.currency if pricing else "CNY",
            pricing_source=pricing.source if pricing else "custom",
            official_prices=DEEPSEEK_OFFICIAL_TIERED_PRICES,
            page_title="数据与备份",
        )

    @app.get("/health", response_class=HTMLResponse)
    async def health_page(request: Request) -> HTMLResponse:
        rows = orchestrator.health_rows()
        return render(
            request,
            "health.html",
            "health",
            rows=rows,
            process_statuses=process_manager.all_statuses(),
            qr_login_source_ids=login_manager.supported_source_ids(),
            res_cfg=settings.resilience,
            rl_cfg=settings.resilience.rate_limit.per_source,
            paid_locked_sources=PAID_LOCKED_SOURCE_IDS,
            page_title="数据源健康",
        )

    @app.get("/import", response_class=HTMLResponse)
    async def import_page(request: Request, task_id: str = "") -> HTMLResponse:
        task_rows = repo.list_tasks(
            statuses=[
                "needs_manual_input",
                "collected",
                "analyzed",
                "report_ready",
                "partial_report",
                "failed",
            ],
            limit=200,
        )
        importable = []
        for raw in task_rows:
            if raw.get("cancelled"):
                continue
            view = _task_view(raw, tz_name)
            view["suggested_platform"] = _suggest_import_platform(view)
            importable.append(view)
        selected = task_id or (importable[0]["id"] if importable else "")
        if selected and not any(t["id"] == selected for t in importable):
            selected = importable[0]["id"] if importable else ""
        return render(
            request,
            "import.html",
            "import",
            importable=importable,
            selected_task_id=selected,
            manual_cfg=settings.manual_import,
            gate=settings.quality_gate,
            page_title="手动导入",
        )

    @app.get("/import/template.csv")
    async def import_template_csv() -> Response:
        content = (
            "\ufeffnote_id,comment_id,content,like_count,created_at,author\n"
            ',,"带狗坐高铁不让进车厢，只能办托运",128,2026-11-02,"小猫"\n'
            ',,"晕车药根本喂不进去，一路吐了三次",64,2026-11-03,"阿黄"\n'
        )
        headers = {"Content-Disposition": "attachment; filename*=UTF-8''manual-import-template.csv"}
        return Response(content=content, media_type="text/csv; charset=utf-8", headers=headers)

    # ---------------- downloads ----------------

    @app.get("/reports/{task_id}/download/package")
    async def download_report_package(task_id: str, report_id: str = "") -> Response:
        raw = repo.get_task(task_id)
        report = _report_version_for(task_id, report_id)
        if raw is None or report is None:
            raise HTTPException(status_code=404, detail="报告不存在")
        payload = _report_package_bytes(report)
        filename = quote(f"{raw['keyword']}-报告包-{str(task_id)[:8]}.zip")
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"}
        return Response(content=payload, media_type="application/zip", headers=headers)

    @app.get("/reports/{task_id}/download/{fmt}")
    async def download_report(task_id: str, fmt: str, report_id: str = "") -> Response:
        raw = repo.get_task(task_id)
        report = _report_version_for(task_id, report_id)
        if raw is None or report is None:
            raise HTTPException(status_code=404, detail="报告不存在")
        fmt = fmt.lower()
        if fmt not in ("md", "json", "csv", "html"):
            raise HTTPException(status_code=400, detail="仅支持 md、json、csv 或 html")
        if fmt == "md":
            md_doc = normalize_report_doc(
                loads_json(report["json"], {}) or {},
                fallback_template_id=report.get("template_id") or raw.get("template_id"),
                task=raw,
            )
            if str(md_doc.get("template_id") or "pain_point") != "pain_point":
                content = render_markdown(md_doc)
            else:
                content = report["markdown"]
            media_type = "text/markdown; charset=utf-8"
        elif fmt == "json":
            content = report["json"]
            media_type = "application/json; charset=utf-8"
        elif fmt == "csv":
            content = render_csv(loads_json(report["json"], {}) or {})
            media_type = "text/csv; charset=utf-8"
        else:
            content = render_html(
                normalize_report_doc(
                    loads_json(report["json"], {}) or {},
                    fallback_template_id=report.get("template_id") or raw.get("template_id"),
                    task=raw,
                )
            )
            media_type = "text/html; charset=utf-8"
        base = quote(f"{raw['keyword']}-报告.{fmt}")
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{base}"}
        return Response(content=content, media_type=media_type, headers=headers)

    @app.get("/data/backup")
    async def download_backup() -> Response:
        with tempfile.NamedTemporaryFile(prefix="insightdeck-backup-", suffix=".db", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            db.backup_to(tmp_path)
            payload = tmp_path.read_bytes()
        finally:
            tmp_path.unlink(missing_ok=True)
        filename = f"insightdeck-backup-{orchestrator.clock.now().strftime('%Y%m%d-%H%M%S')}.db"
        headers = {"Content-Disposition": f"attachment; filename={filename}"}
        return Response(content=payload, media_type="application/octet-stream", headers=headers)

    @app.get("/data/export")
    async def export_reports_archive() -> Response:
        rows = repo.list_report_tasks(limit=5000)
        buffer = io.BytesIO()
        manifest: list[dict[str, Any]] = []
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for row in rows:
                report = repo.get_report(row["id"])
                if report is None:
                    continue
                doc = loads_json(report["json"], {}) or {}
                folder = f"reports/{row['id']}"
                _add_report_files(archive, folder, report)
                feedback = repo.list_pain_feedback(row["id"])
                normalized = normalize_report_doc(doc)
                manifest.append(
                    {
                        "task_id": row["id"],
                        "keyword": row["keyword"],
                        "report_id": row.get("report_id"),
                        "report_status": row.get("report_status"),
                        "report_created_at": row.get("report_created_at"),
                        "template_id": normalized.get("template_id") or "pain_point",
                        "template_name": normalized.get("template_name") or "",
                        "template_version": normalized.get("template_version") or "1.0",
                        "prompt_version": doc.get("prompt_version") or "",
                        "pain_points": len(doc.get("pain_points") or []),
                        "feedback": {
                            "useful": sum(1 for item in feedback if item["verdict"] == "useful"),
                            "useless": sum(1 for item in feedback if item["verdict"] == "useless"),
                        },
                        "files": [
                            f"{folder}/{name}" for name in _report_file_names(report)
                        ],
                    }
                )
            archive.writestr(
                "manifest.json",
                dumps_json(
                    {
                        "exported_at": to_iso(orchestrator.clock.now()),
                        "report_count": len(manifest),
                        "reports": manifest,
                    }
                ),
            )
        filename = f"insightdeck-reports-{orchestrator.clock.now().strftime('%Y%m%d-%H%M%S')}.zip"
        headers = {"Content-Disposition": f"attachment; filename={filename}"}
        return Response(content=buffer.getvalue(), media_type="application/zip", headers=headers)

    @app.get("/data/feedback-export")
    async def export_feedback_csv() -> Response:
        rows = repo.list_pain_feedback_all()
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            ["task_id", "keyword", "prompt_version", "pain_rank", "pain_title", "verdict", "updated_at"]
        )
        for row in rows:
            writer.writerow(
                [
                    row.get("task_id") or "",
                    row.get("keyword") or "",
                    row.get("prompt_version") or "",
                    row.get("pain_rank") or "",
                    row.get("pain_title") or "",
                    row.get("verdict") or "",
                    row.get("updated_at") or "",
                ]
            )
        filename = f"insightdeck-feedback-{orchestrator.clock.now().strftime('%Y%m%d-%H%M%S')}.csv"
        headers = {"Content-Disposition": f"attachment; filename={filename}"}
        return Response(
            content="\ufeff" + buffer.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers=headers,
        )

    # ---------------- API ----------------

    @app.get("/api/tasks/{task_id}")
    async def api_task(task_id: str) -> JSONResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        task = _task_view(raw, tz_name)
        attempts = repo.list_attempts(task_id)
        report = repo.get_report(task_id)
        pain_count = len(repo.list_pain_points(task_id))
        live = orchestrator.live_state(task_id)
        template_info = _template_fields_for_task(raw)
        linked_reports = _linked_reports_for(task_id)
        return JSONResponse(
            {
                "task": task,
                "attempts": attempts,
                "report_status": report["status"] if report else None,
                "pain_points_count": pain_count,
                "live": live,
                "runner_busy": runner.busy,
                "queue_position": runner.queue_position(task_id),
                "template_id": template_info["template_id"],
                "template_name": template_info["template_name"],
                "template_version": template_info["template_version"],
                "template_params": template_info["template_params"],
                "result_label": template_info["result_label"],
                "corpus_task_id": raw.get("corpus_task_id"),
                "linked_reports": linked_reports,
            }
        )

    @app.post("/api/tasks")
    async def api_create_task(payload: CreateTaskPayload) -> JSONResponse:
        template_id = str(payload.template_id or "").strip() or "pain_point"
        reuse_task_id = str(payload.reuse_task_id or "").strip()
        if reuse_task_id:
            body, error = _start_reuse_child(
                reuse_task_id,
                template_id,
                payload.template_params,
                not_found_code="CORPUS_TASK_NOT_FOUND",
            )
            if error is not None:
                return error
            return JSONResponse(body, status_code=202)
        keyword = " ".join(payload.keyword.split())
        if (
            not keyword
            and template_id == "company_reputation"
            and isinstance(payload.template_params, dict)
        ):
            keyword = " ".join(str(payload.template_params.get("company_name") or "").split())
        if not keyword:
            return JSONResponse(
                _api_error_payload("INVALID_REQUEST", "关键词不能为空"), status_code=422
            )
        raw_template_params, template_error = _normalize_create_template_params(
            template_id, payload.template_params
        )
        if template_error is not None:
            return template_error
        requested_platforms = [
            str(item or "").strip().lower() for item in payload.platforms if str(item or "").strip()
        ]
        deduped_platforms: list[str] = []
        for platform_id in requested_platforms:
            if platform_id not in deduped_platforms:
                deduped_platforms.append(platform_id)
        if deduped_platforms and not payload.demo:
            available = set(settings.available_platforms()) | set(MANUAL_FALLBACK_PLATFORMS)
            missing = [item for item in deduped_platforms if item not in available]
            if missing:
                labels = "、".join(PLATFORM_LABELS.get(item, item) for item in missing)
                raise HTTPException(status_code=400, detail=f"所选平台暂无可用的自动数据源：{labels}")
        source_policy = payload.source or "default"
        if deduped_platforms and not payload.demo:
            source_policy = "multi_platform"
        platform_quotas: dict[str, PlatformQuota] = {}
        if deduped_platforms and not payload.demo:
            for key, quota in (payload.platform_quotas or {}).items():
                platform_id = str(key or "").strip().lower()
                if platform_id and platform_id in deduped_platforms:
                    platform_quotas[platform_id] = quota
        try:
            request = CollectRequest(
                keyword=keyword,
                max_notes=payload.max_notes,
                max_comments_per_note=payload.max_comments_per_note,
                max_total_comments=payload.max_total_comments,
                quality_gate=settings.quality_gate,
                source_policy=source_policy,
                refresh=payload.refresh,
                demo_mode=payload.demo,
                platforms=[] if payload.demo else deduped_platforms,
                platform_quotas=platform_quotas,
                template_id=template_id,
                template_params=raw_template_params or {},
            )
        except ValidationError as exc:
            messages = _validation_error_messages(list(exc.errors()))
            return JSONResponse(
                _api_error_payload("INVALID_REQUEST", "；".join(messages)),
                status_code=422,
            )
        mode = payload.mode if payload.mode in ("run", "collect") else "run"
        if request.demo_mode and settings.demo_source() is None:
            raise HTTPException(status_code=400, detail="配置中缺少演示数据源")
        if request.source_policy not in ("default", "multi_platform") and not request.demo_mode:
            source_cfg = settings.source(request.source_policy)
            if source_cfg is None or not source_cfg.enabled or source_cfg.type == "manual":
                raise HTTPException(status_code=400, detail=f"数据源 {request.source_policy} 不可用")
        try:
            task = orchestrator.prepare_task(request, mode=mode)
        except TemplateError as exc:
            return JSONResponse(
                _template_error_payload(exc), status_code=exc.status_code
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        scheduled = runner.schedule(
            task["id"], lambda tid=task["id"]: orchestrator.execute_task(tid)
        )
        if not scheduled:
            repo.update_task(task["id"], status="failed", error_summary="任务调度失败")
            raise HTTPException(status_code=409, detail="任务已在运行或排队中")
        return JSONResponse(
            {
                "task_id": task["id"],
                "status": "pending",
                "queue_position": runner.queue_position(task["id"]),
                "template_id": task.get("template_id") or "pain_point",
            },
            status_code=201,
        )

    @app.get("/api/tasks")
    async def api_tasks(status: str | None = None, keyword: str | None = None, limit: int = 50) -> JSONResponse:
        limit = max(1, min(limit, 200))
        rows = repo.list_tasks(status=status, keyword=keyword, limit=limit)
        return JSONResponse({"tasks": [_task_view(row, tz_name) for row in rows]})

    @app.get("/api/platforms")
    async def api_platforms() -> JSONResponse:
        return JSONResponse({"platforms": _platform_choices()})

    @app.get("/api/templates")
    async def api_templates(include_disabled: bool = False) -> JSONResponse:
        try:
            templates = template_registry.export_templates(
                repo, include_disabled=include_disabled
            )
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                {"detail": f"模板注册表加载失败：{exc}", "code": "TEMPLATE_REGISTRY_ERROR"},
                status_code=500,
            )
        return JSONResponse({"templates": templates})

    @app.post("/api/tasks/{task_id}/analyses")
    async def api_create_analysis(
        task_id: str, payload: ReuseAnalysisPayload | None = None
    ) -> JSONResponse:
        payload = payload or ReuseAnalysisPayload()
        body, error = _start_reuse_child(
            task_id,
            str(payload.template_id or "").strip() or "pain_point",
            payload.template_params,
            not_found_code="TASK_NOT_FOUND",
        )
        if error is not None:
            return error
        return JSONResponse(body, status_code=202)

    @app.get("/api/tasks/{task_id}/reports")
    async def api_task_reports(task_id: str) -> JSONResponse:
        if repo.get_task(task_id) is None:
            return JSONResponse(
                _api_error_payload("TASK_NOT_FOUND", "任务不存在"), status_code=404
            )
        return JSONResponse({"task_id": task_id, "reports": _linked_reports_for(task_id)})

    @app.get("/api/tasks/{task_id}/tags")
    async def api_task_tags(
        task_id: str, template_id: str = "", tag_type: str = ""
    ) -> JSONResponse:
        if repo.get_task(task_id) is None:
            return JSONResponse(
                _api_error_payload("TASK_NOT_FOUND", "任务不存在"), status_code=404
            )
        tags = repo.list_corpus_tags(
            task_id,
            template_id=template_id.strip() or None,
            tag_type=tag_type.strip() or None,
        )
        return JSONResponse({"tags": tags})

    @app.post("/api/tasks/{task_id}/finding-feedback")
    async def api_finding_feedback(
        task_id: str, payload: FindingFeedbackPayload
    ) -> JSONResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            return JSONResponse(
                _api_error_payload("TASK_NOT_FOUND", "任务不存在"), status_code=404
            )
        verdict = str(payload.verdict or "").strip().lower()
        if verdict not in ("useful", "useless"):
            return JSONResponse(
                _api_error_payload("INVALID_VERDICT", "verdict 只能是 useful 或 useless"),
                status_code=422,
            )
        item_key = str(payload.item_key or "").strip()
        finding_id = payload.finding_id
        if not item_key and finding_id is None:
            return JSONResponse(
                _api_error_payload("INVALID_REQUEST", "item_key 为必填项"),
                status_code=422,
            )
        findings = repo.list_report_findings(task_id)
        matched: dict[str, Any] | None = None
        if finding_id is not None:
            matched = next(
                (row for row in findings if int(row["id"]) == int(finding_id)), None
            )
        elif item_key:
            matched = next(
                (row for row in findings if str(row.get("item_key")) == item_key),
                None,
            )
        if matched is None:
            return JSONResponse(
                _api_error_payload("FINDING_NOT_FOUND", "未找到对应的模板发现条目"),
                status_code=404,
            )
        resolved_key = str(matched.get("item_key") or matched.get("dedupe_key") or "").strip()
        if not resolved_key:
            resolved_key = item_key
        if not resolved_key:
            return JSONResponse(
                _api_error_payload("INVALID_REQUEST", "item_key 为必填项"),
                status_code=422,
            )
        template_id = str(matched.get("template_id") or raw.get("template_id") or "pain_point")
        report = repo.get_report(task_id)
        prompt_version = ""
        if report is not None:
            doc = loads_json(report.get("json"), {}) or {}
            prompt_version = str(doc.get("prompt_version") or "")
        if not prompt_version:
            definition = template_registry.get(template_id)
            prompt_version = definition.prompt_version if definition is not None else ""
        row = repo.upsert_finding_feedback(
            task_id=task_id,
            item_key=resolved_key,
            verdict=verdict,
            template_id=template_id,
            finding_id=int(matched["id"]),
            prompt_version=prompt_version or None,
        )
        orchestrator.logger.log(
            "finding_feedback",
            task_id=task_id,
            item_key=resolved_key,
            verdict=verdict,
            template_id=template_id,
        )
        return JSONResponse(
            {
                "task_id": task_id,
                "item_key": resolved_key,
                "verdict": verdict,
                "finding_id": row.get("finding_id"),
                "template_id": template_id,
            }
        )

    @app.delete("/api/tasks/{task_id}/finding-feedback/{item_key:path}")
    async def api_delete_finding_feedback(
        task_id: str, item_key: str
    ) -> JSONResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            return JSONResponse(
                _api_error_payload("TASK_NOT_FOUND", "任务不存在"), status_code=404
            )
        key = item_key.strip()
        template_id = str(raw.get("template_id") or "pain_point")
        deleted = repo.delete_finding_feedback(task_id, key, template_id=template_id)
        if not deleted:
            deleted = repo.delete_finding_feedback(task_id, key)
        if not deleted:
            return JSONResponse(
                _api_error_payload("FEEDBACK_NOT_FOUND", "未找到对应的反馈记录"),
                status_code=404,
            )
        orchestrator.logger.log("finding_feedback_deleted", task_id=task_id, item_key=key)
        return JSONResponse({"deleted": True, "task_id": task_id, "item_key": key})

    @app.post("/api/tasks/{task_id}/analysis-plan")
    async def api_analysis_plan(
        task_id: str, payload: AnalysisPlanPayload | None = None
    ) -> JSONResponse:
        payload = payload or AnalysisPlanPayload()
        raw = repo.get_task(task_id)
        if raw is None:
            return JSONResponse(
                _api_error_payload("TASK_NOT_FOUND", "任务不存在"), status_code=404
            )
        if raw["status"] in RUNNING_STATUSES:
            return JSONResponse(
                _api_error_payload("TASK_RUNNING", "任务正在运行，暂不能重新生成分析方案"),
                status_code=409,
            )
        if raw.get("cancelled"):
            return JSONResponse(
                _api_error_payload("TASK_CANCELLED", "已取消的任务不能分析"), status_code=400
            )
        bundle = _task_plan_bundle(raw)
        repo.update_task(
            task_id,
            analysis_plan_json=dumps_json(bundle),
            analysis_plan_status="planned",
        )
        response = dict(bundle)
        response["task_id"] = task_id
        if payload.mode:
            response["selected_mode"] = payload.mode.strip().lower()
        else:
            response["selected_mode"] = bundle.get("recommended_mode")
        return JSONResponse(response)

    @app.post("/api/tasks/{task_id}/analyze")
    async def api_analyze_task(task_id: str, payload: AnalyzePayload | None = None) -> JSONResponse:
        payload = payload or AnalyzePayload()
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        status = raw["status"]
        if payload.force:
            allowed = ("collected", "analyzed", "report_ready", "partial_report")
            if status == "failed":
                note_count, comment_count = repo.count_task_data(task_id)
                if note_count + comment_count > 0:
                    allowed = (*allowed, "failed")
            if status not in allowed:
                raise HTTPException(status_code=400, detail=f"当前状态 {status} 不允许重新分析")
        elif status != "collected":
            raise HTTPException(status_code=400, detail=f"当前状态 {status} 不允许分析")
        plan, error = _prepare_analysis_plan(
            raw,
            mode=payload.mode,
            confirm=bool(payload.confirm),
            plan_digest=payload.plan_digest,
        )
        if error is not None:
            return error
        scheduled = runner.schedule(
            task_id,
            lambda: orchestrator.analyze_and_report(task_id, force=payload.force),
        )
        if not scheduled:
            raise HTTPException(status_code=409, detail="任务已在运行或排队中")
        return JSONResponse(
            {
                "task_id": task_id,
                "status": "scheduled",
                "queue_position": runner.queue_position(task_id),
                "mode": (plan or {}).get("mode"),
                "plan": plan or {},
            }
        )

    @app.post("/api/tasks/{task_id}/report")
    async def api_regenerate_report(task_id: str) -> JSONResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if raw["status"] not in ("analyzed", "report_ready", "partial_report"):
            raise HTTPException(status_code=400, detail=f"当前状态 {raw['status']} 不允许生成报告")
        previous_status = raw["status"]
        repo.update_task(task_id, status="analyzing", error_summary=None)
        scheduled = runner.schedule(task_id, lambda: orchestrator.report_task(task_id))
        if not scheduled:
            repo.update_task(task_id, status=previous_status)
            raise HTTPException(status_code=409, detail="任务已在运行或排队中")
        return JSONResponse(
            {"task_id": task_id, "status": "scheduled", "queue_position": runner.queue_position(task_id)}
        )

    @app.post("/api/tasks/{task_id}/supplement")
    async def api_supplement_task(
        task_id: str, payload: SupplementPayload | None = None
    ) -> JSONResponse:
        payload = payload or SupplementPayload()
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        try:
            targets = orchestrator.supplement_targets(task_id, payload.platforms)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        scheduled = runner.schedule(
            task_id,
            lambda: orchestrator.supplement_task(task_id, payload.platforms),
        )
        if not scheduled:
            raise HTTPException(status_code=409, detail="任务已在运行或排队中")
        return JSONResponse({"task_id": task_id, "platforms": targets, "status": "scheduled"})

    @app.post("/api/tasks/{task_id}/cancel")
    async def api_cancel_task(task_id: str) -> JSONResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if raw["status"] not in RUNNING_STATUSES:
            raise HTTPException(status_code=400, detail="当前任务不在运行中")
        outcome = runner.cancel(task_id)
        if not outcome:
            raise HTTPException(status_code=400, detail="任务已结束或无法取消")
        orchestrator.logger.log("task_cancel_requested", task_id=task_id, mode=outcome)
        return JSONResponse({"task_id": task_id, "status": "cancelling", "cancel_mode": outcome})

    @app.post("/api/tasks/{task_id}/retry")
    async def api_retry_task(task_id: str) -> JSONResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        params = loads_json(raw["params_json"], {}) or {}
        try:
            request = CollectRequest.model_validate(params).model_copy(update={"refresh": True})
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=f"原任务参数无法复用：{exc.errors()[:1]}") from exc
        if request.demo_mode and settings.demo_source() is None:
            raise HTTPException(status_code=400, detail="配置中缺少演示数据源")
        mode = raw["mode"] if raw["mode"] in ("run", "collect") else "run"
        new_task = orchestrator.prepare_task(request, mode=mode)
        scheduled = runner.schedule(
            new_task["id"], lambda tid=new_task["id"]: orchestrator.execute_task(tid)
        )
        if not scheduled:
            repo.update_task(new_task["id"], status="failed", error_summary="任务调度失败")
            raise HTTPException(status_code=409, detail="任务已在运行或排队中")
        orchestrator.logger.log("task_retry", task_id=new_task["id"], source_task_id=task_id)
        return JSONResponse(
            {
                "task_id": new_task["id"],
                "source_task_id": task_id,
                "queue_position": runner.queue_position(new_task["id"]),
            },
            status_code=201,
        )

    @app.delete("/api/tasks/{task_id}")
    async def api_delete_task(task_id: str) -> JSONResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if raw["status"] in RUNNING_STATUSES or runner.current_task_id == task_id:
            raise HTTPException(status_code=409, detail="任务正在运行或排队中，请先取消后再删除")
        result = repo.delete_task(task_id)
        removed = _remove_report_files(result["report_files"])
        orchestrator.logger.log("task_deleted", task_id=task_id, files_removed=removed)
        return JSONResponse({"task_id": task_id, "deleted": True, "files_removed": removed})

    @app.post("/api/tasks/{task_id}/feedback")
    async def api_pain_feedback(task_id: str, payload: PainFeedbackPayload) -> JSONResponse:
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        report = repo.get_report(task_id)
        if report is None:
            raise HTTPException(status_code=400, detail="该任务尚未生成报告，无法反馈痛点")
        doc = loads_json(report["json"], {}) or {}
        matched = next(
            (
                item
                for item in (doc.get("pain_points") or [])
                if int(item.get("rank") or 0) == payload.pain_rank
            ),
            None,
        )
        if matched is None:
            raise HTTPException(status_code=400, detail="报告中不存在该痛点序号")
        verdict = payload.verdict.strip().lower()
        if verdict not in ("useful", "useless"):
            raise HTTPException(status_code=400, detail="verdict 只能是 useful 或 useless")
        title = (payload.pain_title or "").strip() or str(matched.get("title") or "")
        if not title:
            title = f"痛点 #{payload.pain_rank}"
        prompt_version = str(doc.get("prompt_version") or PROMPT_VERSION)
        row = repo.upsert_pain_feedback(
            task_id=task_id,
            pain_rank=payload.pain_rank,
            pain_title=title[:200],
            verdict=verdict,
            prompt_version=prompt_version,
        )
        orchestrator.logger.log(
            "pain_feedback",
            task_id=task_id,
            pain_rank=payload.pain_rank,
            verdict=verdict,
        )
        rows = repo.list_pain_feedback(task_id)
        counts = {
            "useful": sum(1 for item in rows if item["verdict"] == "useful"),
            "useless": sum(1 for item in rows if item["verdict"] == "useless"),
        }
        return JSONResponse({"feedback": row, "counts": counts})

    @app.delete("/api/tasks/{task_id}/feedback/{pain_rank}")
    async def api_delete_pain_feedback(task_id: str, pain_rank: int) -> JSONResponse:
        if repo.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        deleted = repo.delete_pain_feedback(task_id, pain_rank)
        rows = repo.list_pain_feedback(task_id)
        counts = {
            "useful": sum(1 for item in rows if item["verdict"] == "useful"),
            "useless": sum(1 for item in rows if item["verdict"] == "useless"),
        }
        return JSONResponse({"deleted": deleted, "counts": counts})

    @app.post("/api/golden-set")
    async def api_save_golden_item(payload: GoldenItemPayload) -> JSONResponse:
        keyword = " ".join(payload.keyword.split())
        title = payload.title.strip()
        if not keyword:
            raise HTTPException(status_code=400, detail="关键词不能为空")
        if not title:
            raise HTTPException(status_code=400, detail="标准痛点标题不能为空")
        aliases: list[str] = []
        for raw_alias in payload.aliases:
            alias = str(raw_alias).strip()[:100]
            if alias and alias != title and alias not in aliases:
                aliases.append(alias)
            if len(aliases) >= 20:
                break
        item = repo.upsert_golden_item(keyword=keyword, title=title, aliases=aliases)
        orchestrator.logger.log(
            "golden_item_saved",
            item_id=item["id"],
            keyword=keyword,
            title=title,
            alias_count=len(aliases),
        )
        return JSONResponse({"item": item}, status_code=201)

    @app.post("/api/golden-set/from-report/{task_id}")
    async def api_import_golden_from_report(task_id: str) -> JSONResponse:
        raw = repo.get_task(task_id)
        report = repo.get_report(task_id)
        if raw is None or report is None:
            raise HTTPException(status_code=404, detail="报告不存在")
        doc = loads_json(report["json"], {}) or {}
        keyword = " ".join(str(raw["keyword"]).split())
        titles: list[str] = []
        for point in doc.get("pain_points") or []:
            if not isinstance(point, dict):
                continue
            title = str(point.get("title") or "").strip()[:200]
            if title and title not in titles:
                titles.append(title)
        if not titles:
            raise HTTPException(status_code=400, detail="该报告没有可导入的痛点")
        existing = {str(item["title"]) for item in repo.list_golden_items(keyword)}
        added = 0
        skipped = 0
        for title in titles:
            if title in existing:
                skipped += 1
                continue
            repo.upsert_golden_item(keyword=keyword, title=title, aliases=[])
            added += 1
        orchestrator.logger.log(
            "golden_items_imported",
            task_id=task_id,
            keyword=keyword,
            added=added,
            skipped=skipped,
        )
        return JSONResponse(
            {
                "keyword": keyword,
                "added": added,
                "skipped": skipped,
                "total": len(titles),
            }
        )

    @app.delete("/api/golden-set/{item_id}")
    async def api_delete_golden_item(item_id: int) -> JSONResponse:
        deleted = repo.delete_golden_item(item_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="黄金集条目不存在")
        orchestrator.logger.log("golden_item_deleted", item_id=item_id)
        return JSONResponse({"id": item_id, "deleted": True})

    @app.get("/api/reports/compare")
    async def api_compare_reports(left: str, right: str) -> JSONResponse:
        try:
            result = compare_report_tasks(repo, left, right)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result)

    @app.get("/api/trends")
    async def api_trends(keyword: str = "") -> JSONResponse:
        cleaned = keyword.strip()
        if not cleaned:
            raise HTTPException(status_code=400, detail="请提供 keyword")
        return JSONResponse(build_trend_series(repo, cleaned, limit=50))

    @app.get("/api/watch-rules")
    async def api_list_watch_rules() -> JSONResponse:
        return JSONResponse({"rules": [_watch_rule_view(rule) for rule in repo.list_watch_rules()]})

    @app.post("/api/watch-rules")
    async def api_create_watch_rule(payload: WatchRulePayload) -> JSONResponse:
        try:
            request, _mode, params_json, template_id, template_params = _watch_rule_request(payload)
        except TemplateError as exc:
            return JSONResponse(
                _template_error_payload(exc), status_code=exc.status_code
            )
        now = orchestrator.clock.now()
        rule = repo.create_watch_rule(
            rule_id=str(uuid.uuid4()),
            name=(payload.name.strip() or request.keyword)[:80],
            keyword=request.keyword,
            params_json=dumps_json(params_json),
            interval_minutes=payload.interval_minutes,
            enabled=payload.enabled,
            next_run_at=to_iso(now + timedelta(minutes=payload.interval_minutes)),
            template_id=template_id,
            template_params_json=dumps_json(template_params),
        )
        orchestrator.logger.log(
            "watch_rule_created",
            rule_id=rule["id"],
            keyword=rule["keyword"],
            template_id=template_id,
        )
        return JSONResponse({"rule": _watch_rule_view(rule)}, status_code=201)

    @app.put("/api/watch-rules/{rule_id}")
    async def api_update_watch_rule(rule_id: str, payload: WatchRulePayload) -> JSONResponse:
        existing = repo.get_watch_rule(rule_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="订阅规则不存在")
        effective_payload = payload
        if payload.platform_quotas is None:
            existing_params = loads_json(existing.get("params_json"), {}) or {}
            raw_quotas = existing_params.get("platform_quotas") or {}
            if isinstance(raw_quotas, dict) and raw_quotas:
                carried: dict[str, PlatformQuota] = {}
                for key, value in raw_quotas.items():
                    try:
                        carried[str(key)] = PlatformQuota.model_validate(value)
                    except ValidationError:
                        continue
                if carried:
                    effective_payload = payload.model_copy(update={"platform_quotas": carried})
        # 模板字段继承：未提交模板沿用旧模板；模板未切换时沿用旧参数
        existing_template_id = str(existing.get("template_id") or "pain_point").strip() or "pain_point"
        requested_template_id = (
            str(payload.template_id).strip()
            if payload.template_id is not None and str(payload.template_id).strip()
            else ""
        )
        effective_template_id = requested_template_id or existing_template_id
        if payload.template_params is not None:
            effective_template_params: dict[str, Any] = dict(payload.template_params)
        elif effective_template_id == existing_template_id:
            existing_template_params = loads_json(existing.get("template_params_json"), {}) or {}
            effective_template_params = (
                dict(existing_template_params)
                if isinstance(existing_template_params, dict)
                else {}
            )
        else:
            effective_template_params = {}
        effective_payload = effective_payload.model_copy(
            update={
                "template_id": effective_template_id,
                "template_params": effective_template_params,
            }
        )
        try:
            request, _mode, params_json, template_id, template_params = _watch_rule_request(
                effective_payload
            )
        except TemplateError as exc:
            return JSONResponse(
                _template_error_payload(exc), status_code=exc.status_code
            )
        now = orchestrator.clock.now()
        repo.update_watch_rule(
            rule_id,
            name=(payload.name.strip() or request.keyword)[:80],
            keyword=request.keyword,
            params_json=dumps_json(params_json),
            interval_minutes=payload.interval_minutes,
            enabled=payload.enabled,
            next_run_at=to_iso(now + timedelta(minutes=payload.interval_minutes)),
            template_id=template_id,
            template_params_json=dumps_json(template_params),
        )
        updated = repo.get_watch_rule(rule_id)
        assert updated is not None
        orchestrator.logger.log(
            "watch_rule_updated",
            rule_id=rule_id,
            keyword=updated["keyword"],
            template_id=template_id,
        )
        return JSONResponse({"rule": _watch_rule_view(updated)})

    @app.post("/api/watch-rules/{rule_id}/run")
    async def api_run_watch_rule(rule_id: str) -> JSONResponse:
        try:
            task_id = await scheduler.run_rule(rule_id)
        except TemplateError as exc:
            return JSONResponse(
                _template_error_payload(exc), status_code=exc.status_code
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return JSONResponse({"rule_id": rule_id, "task_id": task_id}, status_code=201)

    @app.post("/api/watch-rules/{rule_id}/toggle")
    async def api_toggle_watch_rule(rule_id: str, payload: WatchRuleTogglePayload) -> JSONResponse:
        rule = repo.get_watch_rule(rule_id)
        if rule is None:
            raise HTTPException(status_code=404, detail="订阅规则不存在")
        repo.update_watch_rule(rule_id, enabled=payload.enabled)
        updated = repo.get_watch_rule(rule_id)
        assert updated is not None
        return JSONResponse({"rule": _watch_rule_view(updated)})

    @app.delete("/api/watch-rules/{rule_id}")
    async def api_delete_watch_rule(rule_id: str) -> JSONResponse:
        if not repo.delete_watch_rule(rule_id):
            raise HTTPException(status_code=404, detail="订阅规则不存在")
        orchestrator.logger.log("watch_rule_deleted", rule_id=rule_id)
        return JSONResponse({"rule_id": rule_id, "deleted": True})

    @app.post("/api/data/purge")
    async def api_purge_data(payload: PurgePayload) -> JSONResponse:
        result = orchestrator.purge(days=payload.days, dry_run=payload.dry_run)
        return JSONResponse(result)

    @app.post("/api/notifications/test")
    async def api_test_notification() -> JSONResponse:
        result = await orchestrator.test_notification()
        return JSONResponse({"configured": orchestrator.notifier.configured, "result": result})

    @app.get("/api/logs")
    async def api_logs(limit: int = 100, event: str = "") -> JSONResponse:
        cleaned_limit = max(1, min(limit, 500))
        return JSONResponse(
            {"logs": orchestrator.logger.recent(limit=cleaned_limit, event=event or None)}
        )

    @app.post("/api/tasks/{task_id}/import")
    async def api_import(
        task_id: str,
        file: UploadFile | None = File(default=None),
        text: str | None = Form(default=None),
        format: str = Form(default="auto"),
        platform: str = Form(default=""),
    ) -> JSONResponse:
        data: bytes | None = None
        filename: str | None = None
        if file is not None:
            data = await file.read()
            filename = file.filename or "upload"
        elif text is None or not text.strip():
            raise HTTPException(status_code=400, detail="请上传文件或粘贴要导入的文本")
        try:
            result: ImportResult = orchestrator.import_data(
                task_id=task_id,
                filename=filename,
                data=data,
                text=text,
                fmt=format,
                platform=platform or None,
            )
        except ImportValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result.to_dict())

    @app.post("/api/health/reset/{source_id}")
    async def api_reset_source(source_id: str) -> JSONResponse:
        try:
            snapshot = orchestrator.reset_source(source_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"source_id": source_id, "snapshot": snapshot})

    @app.post("/api/health/reset-rate-limit/{source_id}")
    async def api_reset_rate_limit(source_id: str) -> JSONResponse:
        try:
            result = orchestrator.reset_rate_limit(source_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result)

    @app.post("/api/sources/{source_id}/settings")
    async def api_update_source_settings(
        source_id: str, payload: SourceSettingPayload
    ) -> JSONResponse:
        source = settings.source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="数据源不存在")
        if source.type == "manual":
            raise HTTPException(status_code=400, detail="人工兜底源不支持启停或调整优先级")
        if source.id in PAID_LOCKED_SOURCE_IDS:
            raise HTTPException(status_code=400, detail="付费数据源在第一阶段保持关闭，不支持在页面启用")
        if source.type == "fixture":
            raise HTTPException(status_code=400, detail="演示数据源由演示模式按需启用，不支持手动启停")
        if payload.enabled is None and payload.priority is None:
            raise HTTPException(status_code=400, detail="请提供 enabled 或 priority")
        new_enabled = source.enabled if payload.enabled is None else bool(payload.enabled)
        new_priority = source.priority if payload.priority is None else int(payload.priority)
        if new_enabled:
            conflict = next(
                (
                    item
                    for item in settings.sources
                    if item.id != source_id and item.enabled and item.priority == new_priority
                ),
                None,
            )
            if conflict is not None:
                raise HTTPException(
                    status_code=400,
                    detail=f"优先级 {new_priority} 已被启用数据源 {conflict.id} 使用",
                )
        source.enabled = new_enabled
        source.priority = new_priority
        repo.upsert_source_override(
            source_id=source_id, enabled=new_enabled, priority=new_priority
        )
        orchestrator.logger.log(
            "source_settings_updated",
            source_id=source_id,
            enabled=new_enabled,
            priority=new_priority,
        )
        row = next(
            (item for item in orchestrator.health_rows() if item["source_id"] == source_id),
            None,
        )
        return JSONResponse({"source_id": source_id, "source": row})

    @app.get("/api/health")
    async def api_health() -> JSONResponse:
        return JSONResponse({"sources": orchestrator.health_rows()})

    @app.get("/api/health/login-status")
    async def api_health_login_status(refresh: bool = False) -> JSONResponse:
        statuses = await orchestrator.login_statuses(force=refresh)
        return JSONResponse({"sources": statuses})

    @app.get("/api/sources/{source_id}/process")
    async def api_source_process(source_id: str) -> JSONResponse:
        if process_manager.get(source_id) is None:
            raise HTTPException(status_code=404, detail="该数据源未配置进程托管")
        return JSONResponse({"process": process_manager.status(source_id)})

    @app.post("/api/sources/{source_id}/process/{action}")
    async def api_source_process_action(source_id: str, action: str) -> JSONResponse:
        if action not in ("start", "stop", "restart"):
            raise HTTPException(status_code=404, detail="不支持的进程操作")
        if process_manager.get(source_id) is None:
            raise HTTPException(status_code=404, detail="该数据源未配置进程托管")
        handler = getattr(process_manager, action)
        try:
            status = await asyncio.to_thread(handler, source_id)
        except ProcessManagerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if action in ("start", "restart"):
            orchestrator.clear_health_probe_cache(source_id)
        return JSONResponse({"source_id": source_id, "process": status})

    @app.post("/api/sources/{source_id}/login-qr")
    async def api_create_login_qr(source_id: str) -> JSONResponse:
        if process_manager.get(source_id) is not None:
            try:
                proc_status = process_manager.status(source_id)
                if not proc_status.get("running"):
                    await asyncio.to_thread(process_manager.start, source_id)
                    orchestrator.clear_health_probe_cache(source_id)
            except ProcessManagerError as exc:
                raise HTTPException(status_code=400, detail=f"启动本机 MCP 进程失败：{exc}") from exc
        try:
            result = await login_manager.create_qr(source_id)
        except LoginManagerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result)

    @app.get("/api/sources/{source_id}/login-qr/status")
    async def api_login_qr_status(source_id: str) -> JSONResponse:
        try:
            result = await login_manager.check_qr(source_id)
        except LoginManagerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result)

    @app.delete("/api/sources/{source_id}/login-qr")
    async def api_cancel_login_qr(source_id: str) -> JSONResponse:
        try:
            result = await login_manager.cancel(source_id)
        except LoginManagerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result)

    @app.post("/api/settings/resilience")
    async def api_update_resilience_settings(
        payload: ResilienceSettingsPayload,
    ) -> JSONResponse:
        if payload.source_deadline_s > payload.task_deadline_s:
            raise HTTPException(status_code=400, detail="单源采集预算不能大于任务采集总预算")
        _apply_resilience_settings(settings, payload)
        repo.save_resilience_override(payload.model_dump(mode="json"))
        orchestrator.logger.log(
            "resilience_settings_updated",
            max_requests_per_minute=payload.max_requests_per_minute,
            max_requests_per_hour=payload.max_requests_per_hour,
            max_requests_per_day=payload.max_requests_per_day,
            task_deadline_s=payload.task_deadline_s,
            source_deadline_s=payload.source_deadline_s,
        )
        return JSONResponse({"settings": payload.model_dump(mode="json")})

    @app.post("/api/settings/llm")
    async def api_update_llm_settings(payload: LLMSettingsPayload) -> JSONResponse:
        if not payload.primary_model.strip():
            raise HTTPException(status_code=400, detail="主模型名称不能为空")
        if payload.fallback_enabled and not payload.fallback_model.strip():
            raise HTTPException(status_code=400, detail="启用备用模型时需填写备用模型名称")
        if payload.chunk_token_budget > payload.input_token_budget:
            raise HTTPException(status_code=400, detail="单块 token 预算不能大于输入 token 总预算")
        has_input = payload.pricing_input_per_million is not None
        has_output = payload.pricing_output_per_million is not None
        if has_input != has_output:
            raise HTTPException(status_code=400, detail="输入和输出单价需同时填写或同时留空")
        _apply_llm_settings(settings, payload)
        repo.save_llm_override(payload.model_dump(mode="json"))
        pricing = settings.llm.pricing
        orchestrator.logger.log(
            "llm_settings_updated",
            primary_model=settings.llm.primary.model,
            fallback_enabled=settings.llm.fallback.enabled,
            input_token_budget=settings.llm.input_token_budget,
            output_token_budget=settings.llm.output_token_budget,
            max_calls=settings.llm.max_calls,
            pricing_configured=bool(pricing is not None and pricing.configured()),
        )
        return JSONResponse(
            {
                "settings": payload.model_dump(mode="json"),
                "pricing_configured": bool(pricing is not None and pricing.configured()),
            }
        )

    @app.get("/api/settings/web-supplement")
    async def api_get_web_supplement_settings() -> JSONResponse:
        web_cfg = settings.web_supplement
        return JSONResponse(
            {
                "settings": _web_supplement_payload_dict(settings),
                "status": {
                    "api_key_configured": bool(os.environ.get(web_cfg.api_key_env, "").strip()),
                    "daily_spent_cny": orchestrator.web_supplement.cache.daily_spend_cny(),
                    "daily_budget_cny": float(web_cfg.daily_budget_cny),
                    "provider": web_cfg.provider,
                    "base_url": web_cfg.base_url,
                },
            }
        )

    @app.post("/api/settings/web-supplement")
    async def api_update_web_supplement_settings(
        payload: WebSupplementSettingsPayload,
    ) -> JSONResponse:
        if payload.authoritative_authority < payload.min_authority:
            raise HTTPException(status_code=400, detail="权威来源门槛不能低于普通来源门槛")
        _apply_web_supplement_settings(settings, payload)
        dumped = payload.model_dump(mode="json")
        repo.save_web_supplement_override(dumped)
        orchestrator.logger.log(
            "web_supplement_settings_updated",
            enabled=settings.web_supplement.enabled,
            max_queries_per_task=settings.web_supplement.max_queries_per_task,
            max_fetch_per_task=settings.web_supplement.max_fetch_per_task,
            daily_budget_cny=settings.web_supplement.daily_budget_cny,
            template_enabled_count=sum(1 for value in dumped.get("templates", {}).values() if value),
        )
        return JSONResponse(
            {
                "settings": dumped,
                "daily_spent_cny": orchestrator.web_supplement.cache.daily_spend_cny(),
            }
        )

    @app.post("/api/settings/llm-keys")
    async def api_update_llm_keys(payload: LLMKeysPayload) -> JSONResponse:
        updates: dict[str, str | None] = {}
        actions: dict[str, str] = {}
        targets = (
            (
                "primary",
                settings.llm.primary.api_key_env,
                payload.primary_key,
                payload.clear_primary,
            ),
            (
                "fallback",
                settings.llm.fallback.api_key_env,
                payload.fallback_key,
                payload.clear_fallback,
            ),
        )
        for role, env_name, raw_value, clear_flag in targets:
            value = (raw_value or "").strip()
            if any(ch in value for ch in ("\n", "\r", "\x00")):
                raise HTTPException(status_code=400, detail="API Key 不能包含换行符或控制字符")
            if clear_flag:
                updates[env_name] = None
                actions[role] = "cleared"
            elif value:
                updates[env_name] = value
                actions[role] = "updated"
        if not updates:
            raise HTTPException(status_code=400, detail="请填写新的 API Key 或选择清除已保存的 Key")
        update_env_file(settings.base_dir / ".env", updates)
        for env_name, value in updates.items():
            if value is None:
                os.environ.pop(env_name, None)
            else:
                os.environ[env_name] = value
        orchestrator.logger.log("llm_keys_updated", actions=actions)
        return JSONResponse({"keys": _llm_key_statuses(settings)})

    # ---------------- company reputation facts ----------------

    def _require_company_task(task_id: str) -> dict[str, Any]:
        raw = repo.get_task(task_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        template_id = str(raw.get("template_id") or "pain_point")
        if template_id != "company_reputation":
            raise HTTPException(status_code=400, detail="该任务不是公司口碑与背调报告任务")
        return raw

    @app.get("/api/tasks/{task_id}/company-facts")
    async def get_company_facts(task_id: str) -> JSONResponse:
        _require_company_task(task_id)
        raw = repo.get_company_facts(task_id)
        view = build_company_facts_view(raw)
        return JSONResponse(
            {
                "task_id": task_id,
                "company_facts": view,
                "raw": raw,
            }
        )

    @app.put("/api/tasks/{task_id}/company-facts")
    async def put_company_facts(task_id: str, payload: CompanyFactsPayload) -> JSONResponse:
        raw_task = _require_company_task(task_id)
        data = payload.model_dump(exclude_unset=True)
        sources = data.pop("sources", None)
        status = str(data.get("verification_status") or "").strip()
        if status and status not in VERIFICATION_STATUSES:
            return JSONResponse(
                _api_error_payload(
                    "INVALID_REQUEST",
                    f"核验状态只能取：{'、'.join(VERIFICATION_STATUSES)}",
                ),
                status_code=422,
            )
        if not status:
            data["verification_status"] = "user_verified"
        mode = str(data.get("query_mode") or "").strip()
        if mode and mode not in ("web_search", "manual", "off"):
            return JSONResponse(
                _api_error_payload("INVALID_REQUEST", "查询方式只能取 web_search、manual 或 off"),
                status_code=422,
            )
        if "company_name" in data and not str(data.get("company_name") or "").strip():
            task_params = loads_json(raw_task.get("template_params_json"), {}) or {}
            data["company_name"] = str(
                (task_params.get("company_name") if isinstance(task_params, dict) else "")
                or raw_task.get("keyword")
                or ""
            )
        normalized_sources: list[dict[str, Any]] | None = None
        if sources is not None:
            normalized_sources = [dict(item) for item in sources]
        updated = repo.upsert_company_facts(task_id, data, sources=normalized_sources)
        view = build_company_facts_view(updated)
        try:
            orchestrator.logger.log(
                "company_facts_updated",
                task_id=task_id,
                verification_status=view.get("verification_status"),
                source_count=len(view.get("sources") or []),
            )
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse(
            {
                "task_id": task_id,
                "company_facts": view,
                "report_stale": True,
                "message": "工商信息已保存，请重新生成报告以更新报告版本",
            }
        )

    @app.post("/api/tasks/{task_id}/company-facts/search")
    async def search_company_facts_api(task_id: str) -> JSONResponse:
        _require_company_task(task_id)
        try:
            result = await orchestrator.search_company_facts(task_id)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                _api_error_payload("COMPANY_FACTS_SEARCH_FAILED", f"工商信息搜索失败：{type(exc).__name__}"),
                status_code=502,
            )
        status = str(result.get("status") or "")
        warnings = list(result.get("warnings") or [])
        view = result.get("company_facts") or build_company_facts_view(repo.get_company_facts(task_id))
        if status in ("disabled", "missing_api_key", "invalid_company") and not result.get("ok"):
            code = "WEB_SUPPLEMENT_DISABLED" if status == "disabled" else "WEB_SUPPLEMENT_UNAVAILABLE"
            message = warnings[0] if warnings else "无法通过网页搜索查询工商信息，请手动填写或稍后重试"
            return JSONResponse(
                _api_error_payload(code, message, warnings=warnings, company_facts=view),
                status_code=400,
            )
        return JSONResponse(
            {
                "task_id": task_id,
                "ok": bool(result.get("ok")),
                "status": "ok" if result.get("ok") else "empty",
                "warnings": warnings,
                "company_facts": view,
                "report_stale": bool(result.get("ok")),
                "message": "已获取公开网页候选，请核对官方公示后保存/重新生成报告"
                if result.get("ok")
                else "未检索到公开工商信息候选，请手动填写或稍后重试",
            }
        )

    return app
