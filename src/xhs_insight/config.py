"""配置加载与校验（F-01）。"""

from __future__ import annotations

import os
import re
import secrets
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import PlatformQualityOverride, QualityGate

ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
WRITE_TOOL_PATTERN = re.compile(
    r"(?i)(^|_)(publish|post|create|comment|reply|like|collect|follow|delete|update|send|send_message)($|_)"
)

PLATFORM_HINTS = (
    ("bilibili", ("bilibili", "bili")),
    ("weibo", ("weibo",)),
    ("douyin", ("douyin",)),
    ("zhihu", ("zhihu",)),
    ("manual", ("manual",)),
    ("xiaohongshu", ("xiaohongshu", "xhs", "rednote")),
)


def infer_platform(source_id: str, explicit: str | None = None) -> str:
    if explicit and str(explicit).strip():
        return str(explicit).strip().lower()
    lowered = (source_id or "").lower()
    for platform, hints in PLATFORM_HINTS:
        if any(hint in lowered for hint in hints):
            return platform
    return "xiaohongshu"


class AppConfig(BaseModel):
    mode: str = "local"
    data_dir: str = "./data"
    reports_dir: str = "./reports"
    timezone: str = "Asia/Shanghai"
    log_level: str = "INFO"
    host: str = "127.0.0.1"
    port: int = 8000


class SecurityConfig(BaseModel):
    author_hash_salt_env: str = "AUTHOR_HASH_SALT"
    anonymized_retention_days: int = 7
    log_retention_days: int = 7
    # 可选：配置该环境变量后启用页面/API 访问令牌保护，本机使用可留空
    access_token_env: str = "XHS_ACCESS_TOKEN"


class ManualImportConfig(BaseModel):
    max_file_mb: int = 5
    max_rows: int = 5000


class NotificationsConfig(BaseModel):
    webhook_url: str = ""
    timeout_s: float = 5.0
    notify_on_success: bool = True
    notify_on_failure: bool = True


class ManagedProcessConfig(BaseModel):
    """由应用托管的本机 MCP 进程（仅用于本机 HTTP 传输）。"""

    command: list[str] = Field(default_factory=list)
    cwd: str | None = None
    auto_start: bool = True
    startup_timeout_s: float = 15.0
    stop_timeout_s: float = 5.0


class BrowserWorkerConfig(BaseModel):
    """本地浏览器 worker 配置（知乎、抖音等需要登录态的只读采集）。"""

    profile_dir: str = "data/browser_profiles"
    channel: Literal["auto", "msedge", "chrome", "chromium"] = "auto"
    headless: bool = True
    login_headless: bool = False
    navigation_timeout_s: float = Field(default=30.0, gt=0, le=180)
    scroll_delay_ms: int = Field(default=1800, ge=0, le=30000)
    max_scrolls: int = Field(default=6, ge=1, le=30)
    max_comment_pages: int = Field(default=3, ge=1, le=20)
    login_ttl_s: int = Field(default=300, ge=30, le=1800)
    allowed_hosts: list[str] = Field(default_factory=list)


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    type: Literal["mcp", "cli", "manual", "fixture"]
    enabled: bool = True
    priority: int = 0
    platform: str | None = None
    transport: Literal["stdio", "http", "cli", "manual", "fixture"] | None = None
    command: list[str] | None = None
    url: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    tools_allowlist: list[str] = Field(default_factory=list)
    timeout_s: float = 20.0
    auth: dict[str, Any] = Field(default_factory=dict)
    max_total_cost_usd_per_call: float | None = None
    max_comments_per_note: int | None = None
    # 视频平台字幕/转写：开启后对搜索到的前若干条内容调用适配器 get_transcript（如 B站 bili_subtitle）
    fetch_transcripts: bool = False
    transcript_max_notes: int = 5
    # OpenAny 无 Cookie MCP 的搜索结果不含 xsec_token 时，按 noteId 调用 OpenAny 网关评论接口的兜底配置
    gateway_comments_enabled: bool = False
    gateway_base_url: str = "https://api.openany.si"
    gateway_comments_path: str = "/v1/agent-apis/anyapi/v1/run/rednote.note_comments"
    gateway_comments_max_pages: int = 1
    browser: BrowserWorkerConfig | None = None
    managed_process: ManagedProcessConfig | None = None

    @property
    def platform_name(self) -> str:
        return infer_platform(self.id, self.platform)


class RetryConfig(BaseModel):
    max_attempts: int = 3
    base_delay_ms: int = 1000
    factor: float = 2.0
    max_delay_ms: int = 10000
    jitter_ms: int = 500


class BreakerConfig(BaseModel):
    failure_threshold: int = 3
    failure_window: int = 5
    failure_window_s: int = 60
    open_duration_s: int = 300
    open_duration_rate_limit_s: int = 900
    open_duration_auth_s: int = 3600
    half_open_max_calls: int = 1
    success_threshold: int = 2
    persist_state: bool = True


class PerSourceRateLimit(BaseModel):
    max_concurrency: int = 1
    max_requests_per_minute: int = 60
    max_requests_per_hour: int = 240
    max_requests_per_day: int = 800
    min_interval_ms: int = 1000
    max_random_delay_ms: int = 1000


class RateLimitConfig(BaseModel):
    global_concurrency: int = 1
    per_source: PerSourceRateLimit = Field(default_factory=PerSourceRateLimit)


class CallTimeoutConfig(BaseModel):
    search: float = 15.0
    comments: float = 20.0


class ResilienceConfig(BaseModel):
    task_deadline_s: float = 120.0
    source_deadline_s: float = 45.0
    call_timeout_s: CallTimeoutConfig = Field(default_factory=CallTimeoutConfig)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    breaker: BreakerConfig = Field(default_factory=BreakerConfig)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)


class StorageConfig(BaseModel):
    sqlite_path: str = "./data/xhs_insight.db"
    cache_ttl_hours: int = 24


class ModelEndpointConfig(BaseModel):
    model: str = "deepseek-flash"
    base_url: str = "https://api.deepseek.com"
    api_key_env: str = "DEEPSEEK_API_KEY"


class FallbackModelConfig(ModelEndpointConfig):
    enabled: bool = False
    model: str = "mimo-v2.6-flash"
    base_url: str = ""
    api_key_env: str = "MIMO_API_KEY"


class TemperatureConfig(BaseModel):
    extract: float = 0.2
    cluster: float = 0.2
    report: float = 0.3


class StageMaxTokensConfig(BaseModel):
    extract: int = 12000
    cluster: int = 12000
    report: int = 4000
    repair: int = 8000


class PeriodPriceConfig(BaseModel):
    """高峰 / 空闲时段单价（每百万 token）。"""

    peak: float = Field(default=0.0, ge=0)
    off_peak: float = Field(default=0.0, ge=0)

    def for_period(self, period: str) -> float:
        return self.off_peak if str(period or "").strip().lower() == "off_peak" else self.peak


class ModelPriceConfig(BaseModel):
    """单个模型的每百万 token 单价（币种由外层 pricing.currency 指定）。

    旧版只包含 input_per_million / output_per_million 统一单价；
    新版支持输入缓存命中/未命中与输出分别按高峰/空闲时段计价。
    """

    input_per_million: float = Field(default=0.0, ge=0)
    output_per_million: float = Field(default=0.0, ge=0)
    input_cache_hit: PeriodPriceConfig | None = None
    input_cache_miss: PeriodPriceConfig | None = None
    output: PeriodPriceConfig | None = None

    def is_tiered(self) -> bool:
        return all(
            item is not None
            for item in (self.input_cache_hit, self.input_cache_miss, self.output)
        )


# DeepSeek 官方价目（元/百万 token，来源：https://api-docs.deepseek.com/zh-cn/quick_start/pricing/）
DEEPSEEK_OFFICIAL_TIERED_PRICES: dict[str, dict[str, PeriodPriceConfig]] = {
    "deepseek-flash": {
        "input_cache_hit": PeriodPriceConfig(peak=0.04, off_peak=0.02),
        "input_cache_miss": PeriodPriceConfig(peak=2.0, off_peak=1.0),
        "output": PeriodPriceConfig(peak=8.0, off_peak=4.0),
    },
    "deepseek-v4-pro": {
        "input_cache_hit": PeriodPriceConfig(peak=0.30, off_peak=0.15),
        "input_cache_miss": PeriodPriceConfig(peak=9.0, off_peak=4.5),
        "output": PeriodPriceConfig(peak=27.0, off_peak=13.5),
    },
}
DEEPSEEK_MODEL_ALIASES = {
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-v4-flash-vision-exp": "deepseek-flash",
}


class LLMPricingConfig(BaseModel):
    """可选 LLM 费用估算配置：统一单价、按模型覆盖或内置 DeepSeek 分时段/缓存价目。"""

    currency: str = "CNY"
    source: str = "custom"
    input_per_million: float | None = Field(default=None, ge=0)
    output_per_million: float | None = Field(default=None, ge=0)
    models: dict[str, ModelPriceConfig] = Field(default_factory=dict)
    timezone: str = "Asia/Shanghai"
    peak_weekdays: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])
    peak_ranges: list[str] = Field(
        default_factory=lambda: ["09:00-12:00", "14:00-18:00"]
    )
    holidays: list[str] = Field(default_factory=list)

    def _official_key(self, model: str) -> str:
        key = str(model or "").strip().lower()
        return DEEPSEEK_MODEL_ALIASES.get(key, key)

    def price_for(self, model: str) -> dict[str, PeriodPriceConfig] | None:
        key = str(model or "").strip()
        normalized = self._official_key(key)
        model_price = self.models.get(key) or self.models.get(normalized)
        if model_price is not None and model_price.is_tiered():
            return {
                "input_cache_hit": model_price.input_cache_hit,
                "input_cache_miss": model_price.input_cache_miss,
                "output": model_price.output,
            }
        if str(self.source or "").strip().lower() == "deepseek_official":
            official = DEEPSEEK_OFFICIAL_TIERED_PRICES.get(normalized)
            if official is not None:
                return {
                    "input_cache_hit": official["input_cache_hit"],
                    "input_cache_miss": official["input_cache_miss"],
                    "output": official["output"],
                }
        flat: tuple[float, float] | None = None
        if model_price is not None:
            flat = (model_price.input_per_million, model_price.output_per_million)
        elif self.input_per_million is not None and self.output_per_million is not None:
            flat = (float(self.input_per_million), float(self.output_per_million))
        if flat is None:
            return None
        input_price = PeriodPriceConfig(peak=flat[0], off_peak=flat[0])
        output_price = PeriodPriceConfig(peak=flat[1], off_peak=flat[1])
        return {
            "input_cache_hit": input_price,
            "input_cache_miss": input_price,
            "output": output_price,
        }

    def rate_for(self, model: str) -> tuple[float, float] | None:
        key = str(model or "").strip()
        if key and key in self.models:
            price = self.models[key]
            if price.is_tiered():
                return (
                    float(price.input_cache_miss.peak),
                    float(price.output.peak),
                )
            return price.input_per_million, price.output_per_million
        if str(self.source or "").strip().lower() == "deepseek_official":
            tiered = DEEPSEEK_OFFICIAL_TIERED_PRICES.get(self._official_key(key))
            if tiered is not None:
                return (
                    float(tiered["input_cache_miss"].peak),
                    float(tiered["output"].peak),
                )
        if self.input_per_million is not None and self.output_per_million is not None:
            return self.input_per_million, self.output_per_million
        return None

    def configured(self) -> bool:
        if str(self.source or "").strip().lower() == "deepseek_official":
            if DEEPSEEK_OFFICIAL_TIERED_PRICES:
                return True
        if self.input_per_million is not None and self.output_per_million is not None:
            return True
        return bool(self.models)

    def period_for(self, dt: datetime | str | None = None) -> str:
        """按北京时间判定高峰 / 空闲时段。"""
        try:
            tz = ZoneInfo(self.timezone or "Asia/Shanghai")
        except Exception:  # noqa: BLE001
            tz = ZoneInfo("Asia/Shanghai")
        if dt is None:
            moment = datetime.now(tz)
        elif isinstance(dt, str):
            text = dt.strip()
            if not text:
                moment = datetime.now(tz)
            else:
                moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        else:
            moment = dt
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=tz)
        local = moment.astimezone(tz)
        if local.weekday() not in set(int(d) for d in self.peak_weekdays):
            return "off_peak"
        if local.strftime("%Y-%m-%d") in set(self.holidays or []):
            return "off_peak"
        minutes = local.hour * 60 + local.minute
        for window in self.peak_ranges or []:
            try:
                start_text, end_text = str(window).split("-", 1)
                sh, sm = [int(part) for part in start_text.strip().split(":", 1)]
                eh, em = [int(part) for part in end_text.strip().split(":", 1)]
            except Exception:  # noqa: BLE001
                continue
            start = sh * 60 + sm
            end = eh * 60 + em
            if start <= minutes < end:
                return "peak"
        return "off_peak"

    def estimate_usage(
        self,
        model: str,
        *,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int = 0,
        completion_tokens: int = 0,
        period: str = "peak",
    ) -> float | None:
        price = self.price_for(model)
        if price is None:
            return None
        hit = max(0, int(cache_hit_tokens or 0))
        miss = max(0, int(cache_miss_tokens or 0))
        out = max(0, int(completion_tokens or 0))
        cost = (
            hit * price["input_cache_hit"].for_period(period)
            + miss * price["input_cache_miss"].for_period(period)
            + out * price["output"].for_period(period)
        ) / 1_000_000
        return round(cost, 6)

    def estimate_details(
        self,
        model: str,
        *,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int = 0,
        completion_tokens: int = 0,
        period: str = "peak",
    ) -> dict[str, Any] | None:
        price = self.price_for(model)
        if price is None:
            return None
        hit = max(0, int(cache_hit_tokens or 0))
        miss = max(0, int(cache_miss_tokens or 0))
        out = max(0, int(completion_tokens or 0))
        hit_rate = price["input_cache_hit"].for_period(period)
        miss_rate = price["input_cache_miss"].for_period(period)
        out_rate = price["output"].for_period(period)
        cost = (hit * hit_rate + miss * miss_rate + out * out_rate) / 1_000_000
        return {
            "period": period,
            "cache_hit_tokens": hit,
            "cache_miss_tokens": miss,
            "output_tokens": out,
            "unit_prices": {
                "input_cache_hit": hit_rate,
                "input_cache_miss": miss_rate,
                "output": out_rate,
            },
            "currency": self.currency,
            "cost": round(cost, 6),
        }

    def estimate(self, model: str, prompt_tokens: int, completion_tokens: int) -> float | None:
        """兼容旧接口：输入按全部缓存未命中、高峰时段估算。"""
        return self.estimate_usage(
            model,
            cache_hit_tokens=0,
            cache_miss_tokens=int(prompt_tokens or 0),
            completion_tokens=int(completion_tokens or 0),
            period="peak",
        )

    def budget_upper_bound(self, input_tokens: int, output_tokens: int, model: str) -> float | None:
        """按任务 token 预算上限估算单任务费用上限（全部未命中 + 高峰时段）。"""
        cost = self.estimate_usage(
            model,
            cache_hit_tokens=0,
            cache_miss_tokens=int(input_tokens),
            completion_tokens=int(output_tokens),
            period="peak",
        )
        return round(cost, 4) if cost is not None else None


class LLMConfig(BaseModel):
    primary: ModelEndpointConfig = Field(default_factory=ModelEndpointConfig)
    fallback: FallbackModelConfig = Field(default_factory=FallbackModelConfig)
    timeout_s: float = 60.0
    max_retries: int = 2
    input_token_budget: int = 60000
    output_token_budget: int = 60000
    max_calls: int = 12
    max_extract_chunks: int = 5
    chunk_token_budget: int = 4000
    max_note_chars: int = 4000
    # 单篇笔记最多带入语料的评论数；0 表示不限制（全部有效评论进入分块）
    corpus_max_comments_per_note: int = Field(default=0, ge=0, le=2000)
    max_repairs: int = 2
    min_evidence_keep_ratio: float = 0.5
    temperature: TemperatureConfig = Field(default_factory=TemperatureConfig)
    stage_max_tokens: StageMaxTokensConfig = Field(default_factory=StageMaxTokensConfig)
    pricing: LLMPricingConfig | None = None


def _default_sources() -> list[SourceConfig]:
    return [
        SourceConfig(id="openany_xhs", type="mcp", enabled=False, priority=0, transport="stdio"),
        SourceConfig(id="manual_import", type="manual", enabled=True, priority=9, transport="manual"),
    ]


class WebSupplementTemplateConfig(BaseModel):
    """单个模板的第三方网页补充策略配置。"""

    enabled: bool = True
    entity_limit: int = Field(default=8, ge=1, le=30)
    query_limit_per_entity: int = Field(default=2, ge=1, le=5)
    fetch_limit: int = Field(default=2, ge=0, le=10)
    need_content: bool = False
    max_age_days: int | None = Field(default=None, ge=1, le=3650)
    cache_ttl_s: int | None = Field(default=None, ge=60, le=2592000)


def _default_web_template_configs() -> dict[str, WebSupplementTemplateConfig]:
    return {
        "pain_point": WebSupplementTemplateConfig(entity_limit=5, query_limit_per_entity=2, fetch_limit=2),
        "pitfall": WebSupplementTemplateConfig(entity_limit=5, query_limit_per_entity=2, fetch_limit=3),
        "buying_compare": WebSupplementTemplateConfig(entity_limit=8, query_limit_per_entity=2, fetch_limit=4),
        "reputation": WebSupplementTemplateConfig(entity_limit=5, query_limit_per_entity=2, fetch_limit=2),
        "company_reputation": WebSupplementTemplateConfig(
            entity_limit=1, query_limit_per_entity=3, fetch_limit=1
        ),
        "faq": WebSupplementTemplateConfig(entity_limit=10, query_limit_per_entity=2, fetch_limit=3),
        "persona_journey": WebSupplementTemplateConfig(entity_limit=12, query_limit_per_entity=1, fetch_limit=1),
        "content_insight": WebSupplementTemplateConfig(entity_limit=10, query_limit_per_entity=2, fetch_limit=0),
        "recommendation": WebSupplementTemplateConfig(entity_limit=8, query_limit_per_entity=2, fetch_limit=4),
        "voc": WebSupplementTemplateConfig(entity_limit=10, query_limit_per_entity=1, fetch_limit=2),
        "category_landscape": WebSupplementTemplateConfig(entity_limit=8, query_limit_per_entity=2, fetch_limit=3),
        "monitoring": WebSupplementTemplateConfig(
            entity_limit=8, query_limit_per_entity=1, fetch_limit=2, cache_ttl_s=10800
        ),
    }


class WebSupplementConfig(BaseModel):
    """DeepSeek 网页搜索与抓取补充配置；总开关默认关闭。"""

    enabled: bool = False
    provider: str = "deepseek_search"
    base_url: str = "https://api.deepseek.com"
    api_key_env: str = "DEEPSEEK_API_KEY"
    timeout_s: float = Field(default=10.0, gt=0, le=120)
    task_budget_s: float = Field(default=45.0, gt=0, le=300)
    max_queries_per_task: int = Field(default=20, ge=0, le=200)
    max_fetch_per_task: int = Field(default=4, ge=0, le=50)
    concurrency: int = Field(default=2, ge=1, le=8)
    default_count: int = Field(default=5, ge=1, le=20)
    default_need_content: bool = False
    min_rerank_score: float = Field(default=1.5, ge=0, le=3)
    min_authority: int = Field(default=2, ge=0, le=4)
    authoritative_authority: int = Field(default=3, ge=0, le=4)
    daily_budget_cny: float = Field(default=50.0, ge=0)
    price_per_thousand_cny: float = Field(default=5.0, ge=0)
    retry_max: int = Field(default=2, ge=0, le=5)
    cache_ttl_price_s: int = Field(default=43200, ge=60)
    cache_ttl_review_s: int = Field(default=604800, ge=60)
    cache_ttl_context_s: int = Field(default=259200, ge=60)
    fetch_cache_ttl_s: int = Field(default=259200, ge=60)
    max_fetch_chars: int = Field(default=20000, ge=500, le=200000)
    max_results_per_query: int = Field(default=5, ge=1, le=20)
    templates: dict[str, WebSupplementTemplateConfig] = Field(
        default_factory=_default_web_template_configs
    )

    def template_config(self, template_id: str) -> WebSupplementTemplateConfig:
        defaults = _default_web_template_configs()
        configured = self.templates.get(str(template_id or ""))
        base = defaults.get(str(template_id or ""), WebSupplementTemplateConfig())
        if configured is None:
            return base
        return base.model_copy(update=configured.model_dump(exclude_unset=True))


class AnalysisModeConfig(BaseModel):
    """单个自动分析档位的分块参数。"""

    chunk_token_budget: int = Field(default=20000, ge=500, le=200000)
    max_chunks: int = Field(default=200, ge=1, le=1000)
    review_pass: bool = False


def _default_analysis_modes() -> dict[str, AnalysisModeConfig]:
    return {
        "fast": AnalysisModeConfig(chunk_token_budget=40000, max_chunks=200, review_pass=False),
        "balanced": AnalysisModeConfig(chunk_token_budget=20000, max_chunks=200, review_pass=False),
        "quality": AnalysisModeConfig(chunk_token_budget=12000, max_chunks=300, review_pass=False),
    }


class AnalysisPlanSafetyConfig(BaseModel):
    """自动规划的安全上限；普通任务由规划器自行推导内部预算，安全上限仅防失控。"""

    max_cost_per_task: float | None = Field(default=20.0, ge=0)
    max_calls_per_task: int = Field(default=500, ge=1, le=5000)
    max_input_tokens_per_task: int = Field(default=2_000_000, ge=1000)
    max_output_tokens_per_task: int = Field(default=1_000_000, ge=500)


class AnalysisPlanConfig(BaseModel):
    """自动分块与报告前费用确认配置。"""

    default_mode: Literal["fast", "balanced", "quality"] = "balanced"
    modes: dict[str, AnalysisModeConfig] = Field(default_factory=_default_analysis_modes)
    safety: AnalysisPlanSafetyConfig = Field(default_factory=AnalysisPlanSafetyConfig)
    manual_override_enabled: bool = False

    def mode_config(self, mode: str) -> AnalysisModeConfig:
        defaults = _default_analysis_modes()
        key = str(mode or "").strip().lower()
        base = defaults.get(key, defaults["balanced"])
        configured = self.modes.get(key)
        if configured is None:
            return base
        return base.model_copy(update=configured.model_dump(exclude_unset=True))


class Settings(BaseModel):
    app: AppConfig = Field(default_factory=AppConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    manual_import: ManualImportConfig = Field(default_factory=ManualImportConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    sources: list[SourceConfig] = Field(default_factory=_default_sources)
    resilience: ResilienceConfig = Field(default_factory=ResilienceConfig)
    quality_gate: QualityGate = Field(default_factory=QualityGate)
    platform_quality_gates: dict[str, PlatformQualityOverride] = Field(default_factory=dict)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    analysis_plan: AnalysisPlanConfig = Field(default_factory=AnalysisPlanConfig)
    web_supplement: WebSupplementConfig = Field(default_factory=WebSupplementConfig)
    base_dir: Path = Field(default_factory=Path.cwd, exclude=True)

    @model_validator(mode="after")
    def _validate_sources(self) -> "Settings":
        ids = [source.id for source in self.sources]
        if len(ids) != len(set(ids)):
            raise ValueError("sources 中存在重复的 source id")
        priorities = [source.priority for source in self.sources if source.enabled]
        if len(priorities) != len(set(priorities)):
            raise ValueError("已启用数据源的 priority 不可重复")
        for source in self.sources:
            for tool in source.tools_allowlist:
                if WRITE_TOOL_PATTERN.search(tool):
                    raise ValueError(
                        f"sources[{source.id}].tools_allowlist 不允许写操作工具 \"{tool}\""
                    )
        return self

    # ---------- 路径 ----------

    def _resolve(self, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else (self.base_dir / path).resolve()

    @property
    def data_dir_path(self) -> Path:
        return self._resolve(self.app.data_dir)

    @property
    def reports_dir_path(self) -> Path:
        return self._resolve(self.app.reports_dir)

    @property
    def sqlite_path(self) -> Path:
        return self._resolve(self.storage.sqlite_path)

    @property
    def data_dir(self) -> Path:
        return self.data_dir_path

    def ensure_dirs(self) -> None:
        self.data_dir_path.mkdir(parents=True, exist_ok=True)
        self.reports_dir_path.mkdir(parents=True, exist_ok=True)

    # ---------- 数据源查询 ----------

    def source(self, source_id: str) -> SourceConfig | None:
        for source in self.sources:
            if source.id == source_id:
                return source
        return None

    def demo_source(self) -> SourceConfig | None:
        explicit = self.source("demo_xhs")
        if explicit is not None:
            return explicit
        for source in self.sources:
            if source.type == "fixture":
                return source
        return None

    def enabled_auto_sources(self, platform: str | None = None) -> list[SourceConfig]:
        """参与正常降级链的自动源，按 priority 升序；可按平台过滤。"""
        items = [
            source
            for source in self.sources
            if source.enabled and source.type in ("mcp", "cli", "fixture")
        ]
        if platform:
            target = platform.strip().lower()
            items = [source for source in items if source.platform_name == target]
        return sorted(items, key=lambda s: s.priority)

    def available_platforms(self) -> list[dict[str, Any]]:
        """已启用自动源覆盖的平台清单，用于表单与校验。"""
        seen: list[str] = []
        for source in self.enabled_auto_sources():
            if source.platform_name not in seen:
                seen.append(source.platform_name)
        return seen

    def health_source_ids(self) -> list[str]:
        ids = [s.id for s in self.enabled_auto_sources()]
        if any(s.type == "manual" for s in self.sources):
            ids.append("manual_import")
        return ids


def _expand_env(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, str):
        return ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)
    return value


def load_settings(
    config_path: str | Path | None = None,
    base_dir: str | Path | None = None,
) -> Settings:
    if base_dir is None:
        if config_path is not None:
            config_file = Path(config_path).resolve()
            base_dir_path = config_file.parent.parent
        else:
            env_base = (
                os.environ.get("XHS_BASE_DIR") or os.environ.get("XHS_HOME") or ""
            ).strip()
            if env_base:
                base_dir_path = Path(env_base).expanduser().resolve()
            elif getattr(sys, "frozen", False):
                # 打包版默认以可执行文件所在目录作为数据根目录，可用 XHS_HOME 覆盖
                base_dir_path = Path(sys.executable).resolve().parent
            else:
                base_dir_path = Path.cwd()
    else:
        base_dir_path = Path(base_dir).resolve()
    base_dir_path = Path(base_dir_path).resolve()
    load_dotenv(base_dir_path / ".env", override=False)

    if config_path is not None:
        cfg_file = Path(config_path)
        if not cfg_file.is_absolute():
            cfg_file = base_dir_path / cfg_file
    else:
        cfg_file = base_dir_path / "config" / "config.yaml"
        if not cfg_file.exists():
            cfg_file = base_dir_path / "config" / "config.example.yaml"

    raw: dict[str, Any] = {}
    if cfg_file.exists():
        loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            raw = loaded
    raw = _expand_env(raw)
    settings = Settings.model_validate(raw)
    settings.base_dir = base_dir_path
    return settings


def resolve_author_salt(settings: Settings) -> str:
    env_name = settings.security.author_hash_salt_env
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    salt_file = settings.data_dir_path / ".author_salt"
    if salt_file.exists():
        existing = salt_file.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    settings.data_dir_path.mkdir(parents=True, exist_ok=True)
    salt = secrets.token_hex(32)
    salt_file.write_text(salt, encoding="utf-8")
    try:
        salt_file.chmod(0o600)
    except OSError:
        pass
    return salt
