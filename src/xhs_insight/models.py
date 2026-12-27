"""领域模型、数据契约与枚举（对应 PRD 第 5、7、8 章）。"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class TaskStatus(str, Enum):
    PENDING = "pending"
    COLLECTING = "collecting"
    COLLECTED = "collected"
    NEEDS_MANUAL_INPUT = "needs_manual_input"
    ANALYZING = "analyzing"
    ANALYZED = "analyzed"
    REPORT_READY = "report_ready"
    PARTIAL_REPORT = "partial_report"
    FAILED = "failed"


RUNNING_STATUSES = {TaskStatus.PENDING.value, TaskStatus.COLLECTING.value, TaskStatus.ANALYZING.value}


class TaskMode(str, Enum):
    COLLECT = "collect"
    RUN = "run"


class Outcome(str, Enum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"
    SKIPPED_BREAKER_OPEN = "skipped_breaker_open"
    SKIPPED_LOCAL_RATE_LIMIT = "skipped_local_rate_limit"
    SKIPPED_DEADLINE = "skipped_deadline"


class FallbackReason(str, Enum):
    NONE = "NONE"
    PRIMARY_FAILED = "PRIMARY_FAILED"
    QUALITY_INSUFFICIENT = "QUALITY_INSUFFICIENT"
    DEADLINE_REACHED = "DEADLINE_REACHED"
    MANUAL_IMPORT = "MANUAL_IMPORT"
    ALL_SOURCES_FAILED = "ALL_SOURCES_FAILED"
    SINGLE_SOURCE_FAILED = "SINGLE_SOURCE_FAILED"


PLATFORM_LABELS = {
    "xiaohongshu": "小红书",
    "bilibili": "B站",
    "weibo": "微博",
    "douyin": "抖音",
    "zhihu": "知乎",
    "manual": "手动导入",
}

# 暂无稳定免费自动源、允许在新建研究中选择并走人工导入兜底的平台
MANUAL_FALLBACK_PLATFORMS = ("douyin", "zhihu")


def platform_label(platform: str | None) -> str:
    try:
        text = str(platform) if platform is not None else ""
    except Exception:  # noqa: BLE001
        text = ""
    key = (text or "xiaohongshu").strip().lower()
    return PLATFORM_LABELS.get(key, key or "小红书")


FALLBACK_PRIORITY = {
    FallbackReason.MANUAL_IMPORT.value: 1,
    FallbackReason.DEADLINE_REACHED.value: 2,
    FallbackReason.PRIMARY_FAILED.value: 3,
    FallbackReason.QUALITY_INSUFFICIENT.value: 4,
    FallbackReason.ALL_SOURCES_FAILED.value: 5,
    FallbackReason.SINGLE_SOURCE_FAILED.value: 6,
    FallbackReason.NONE.value: 7,
}


class BreakerState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class ReportStatus(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"


class LLMStage(str, Enum):
    EXTRACT = "extract"
    CLUSTER = "cluster"
    REPORT = "report"
    REPAIR = "repair"


class LLMCallStatus(str, Enum):
    OK = "ok"
    INVALID_OUTPUT = "invalid_output"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    HTTP_ERROR = "http_error"
    BUDGET_EXCEEDED = "budget_exceeded"


class Willingness(str, Enum):
    NONE = "none"
    WEAK = "weak"
    MEDIUM = "medium"
    STRONG = "strong"


class QualityGate(BaseModel):
    min_notes: int = Field(default=10, ge=0, le=100)
    min_total_comments: int = Field(default=100, ge=0, le=2000)
    min_comments_ratio: float = Field(default=0.3, ge=0, le=5)
    min_quality_score: float = Field(default=60, ge=0, le=100)
    max_duplicate_ratio: float = Field(default=0.5, ge=0, le=1)
    max_noise_ratio: float = Field(default=0.5, ge=0, le=1)
    noise_keywords: list[str] = Field(
        default_factory=lambda: ["互粉", "互关", "打卡", "111", "dd", "蹲", "来啦"]
    )


class PlatformQualityOverride(BaseModel):
    """配置文件中按平台覆盖的默认质量门槛；请求级平台配额优先级更高。"""

    min_notes: int | None = Field(default=None, ge=0, le=100)
    min_total_comments: int | None = Field(default=None, ge=0, le=2000)
    min_comments_ratio: float | None = Field(default=None, ge=0, le=5)
    min_quality_score: float | None = Field(default=None, ge=0, le=100)
    max_duplicate_ratio: float | None = Field(default=None, ge=0, le=1)
    max_noise_ratio: float | None = Field(default=None, ge=0, le=1)
    noise_keywords: list[str] | None = None


class PlatformQuota(BaseModel):
    max_notes: int | None = Field(default=None, ge=1, le=100)
    max_comments_per_note: int | None = Field(default=None, ge=0, le=100)
    max_total_comments: int | None = Field(default=None, ge=0, le=2000)
    # 平台级质量门槛覆盖：留空字段沿用全局 quality_gate
    min_notes: int | None = Field(default=None, ge=0, le=100)
    min_total_comments: int | None = Field(default=None, ge=0, le=2000)
    min_comments_ratio: float | None = Field(default=None, ge=0, le=5)
    min_quality_score: float | None = Field(default=None, ge=0, le=100)
    max_duplicate_ratio: float | None = Field(default=None, ge=0, le=1)
    max_noise_ratio: float | None = Field(default=None, ge=0, le=1)
    noise_keywords: list[str] | None = None


class CollectRequest(BaseModel):
    keyword: str
    max_notes: int = Field(default=30, ge=1, le=100)
    max_comments_per_note: int = Field(default=30, ge=0, le=100)
    max_total_comments: int = Field(default=500, ge=0, le=2000)
    quality_gate: QualityGate = Field(default_factory=QualityGate)
    source_policy: str = "default"
    allow_manual_fallback: bool = True
    refresh: bool = False
    demo_mode: bool = False
    platforms: list[str] = Field(default_factory=list)
    platform_quotas: dict[str, PlatformQuota] = Field(default_factory=dict)
    # 分析模板与参数：旧请求缺省按 pain_point 处理（模板级参数由注册表进一步校验）
    template_id: str = "pain_point"
    template_params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("template_id")
    @classmethod
    def _clean_template_id(cls, value: str) -> str:
        cleaned = str(value or "").strip()
        return cleaned or "pain_point"

    @field_validator("template_params", mode="before")
    @classmethod
    def _clean_template_params(cls, value: Any) -> Any:
        if value is None:
            return {}
        return value

    @field_validator("keyword")
    @classmethod
    def _clean_keyword(cls, value: str) -> str:
        cleaned = " ".join(value.strip().split())
        if not cleaned:
            raise ValueError("关键词不能为空")
        if len(cleaned) > 60:
            raise ValueError("关键词长度不能超过 60 个字符")
        return cleaned

    @field_validator("platforms")
    @classmethod
    def _clean_platforms(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value or []:
            text = str(item or "").strip().lower()
            if text and text not in cleaned:
                cleaned.append(text)
        return cleaned

    @field_validator("platform_quotas", mode="before")
    @classmethod
    def _clean_platform_quotas(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            text = str(key or "").strip().lower()
            if text:
                cleaned[text] = item
        return cleaned


class Note(BaseModel):
    note_id: str
    source: str
    platform: str = "xiaohongshu"
    title: str = ""
    content: str = ""
    content_truncated: int = 0
    content_type: str = "note"
    transcript: str | None = None
    url: str | None = None
    author_hash: str | None = None
    published_at: str | None = None
    liked: int = 0
    collected: int = 0
    commented: int = 0
    content_hash: str = ""
    collected_at: str = ""


class Comment(BaseModel):
    comment_id: str
    note_id: str
    source: str
    platform: str = "xiaohongshu"
    content: str
    like_count: int = 0
    created_at: str | None = None
    is_noise: int = 0
    content_hash: str = ""
    collected_at: str = ""


class SourceCapability(BaseModel):
    transport: Literal["stdio", "http", "cli", "manual", "fixture"] = "stdio"
    platform: str = "xiaohongshu"
    content_types: list[str] = Field(default_factory=lambda: ["note"])
    supports_transcript: bool = False
    max_comments_per_note_hint: int | None = None
    supports_pagination: bool = False
    requires_transient_handle: bool = False
    auth_mode: Literal["none", "api_key", "qr_login", "browser_login"] = "none"


class HealthStatus(BaseModel):
    status: Literal["ok", "auth_required", "unavailable"]
    detail: str | None = None


class QualityComponents(BaseModel):
    completeness: float
    comment_volume: float
    effective_text: float
    freshness: float


class QualityReport(BaseModel):
    score: float
    components: QualityComponents
    stale: bool = False
    duplicate_ratio: float = 0.0
    noise_ratio: float = 0.0
    invalid_ratio: float = 0.0
    notes_count: int = 0
    comments_count: int = 0
    valid_comments: int = 0
    effective_comments: int = 0
    outcome: Outcome = Outcome.SUCCESS
    breaker_action: Literal["success", "soft_failure", "failure", "none"] = "success"
    error_type: str | None = None
    task_goal_met: bool = False
    usable: bool = False
    comments_enabled: bool = True
    reasons: list[str] = Field(default_factory=list)


# ---- LLM 输出契约 ----

class Evidence(BaseModel):
    type: Literal["note", "comment"]
    id: str
    quote: str
    platform: str = "xiaohongshu"


class ExtractedItem(BaseModel):
    pain_point: str = Field(min_length=1, max_length=80)
    persona: str = Field(default="", max_length=60)
    scenario: str = Field(default="", max_length=100)
    current_alternative: str = Field(default="", max_length=100)
    complaint: str = Field(default="", max_length=160)
    willingness_signal: Willingness = Willingness.NONE
    evidence: list[Evidence] = Field(default_factory=list, max_length=6)

    @property
    def short_title(self) -> str:
        return self.pain_point.strip()[:40]


class ExtractionResult(BaseModel):
    chunk_id: str
    items: list[ExtractedItem] = Field(default_factory=list, max_length=8)
    unaddressed_ids: list[str] = Field(default_factory=list)


class ClusterItem(BaseModel):
    title: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=220)
    persona: str = Field(default="", max_length=60)
    scenario: str = Field(default="", max_length=100)
    complaint: str = Field(default="", max_length=160)
    current_alternative: str = Field(default="", max_length=100)
    willingness_signal: Willingness = Willingness.NONE
    intensity: int = Field(ge=1, le=5)
    solution_gap: int = Field(ge=1, le=5)
    evidence: list[Evidence] = Field(default_factory=list, max_length=30)


class ClusterResult(BaseModel):
    clusters: list[ClusterItem] = Field(default_factory=list, max_length=12)


class ReportWriterPainPoint(BaseModel):
    cluster_index: int = Field(ge=0)
    description: str = Field(default="", max_length=260)


class ReportWriterOpportunity(BaseModel):
    title: str = Field(min_length=1, max_length=60)
    target_persona: str = Field(default="", max_length=60)
    rationale: str = Field(default="", max_length=200)
    content_angle: str = Field(default="", max_length=140)
    pain_ranks: list[int] = Field(default_factory=list, max_length=6)


class ReportWriterResult(BaseModel):
    summary: str = Field(default="", max_length=400)
    pain_points: list[ReportWriterPainPoint] = Field(default_factory=list, max_length=12)
    opportunities: list[ReportWriterOpportunity] = Field(default_factory=list, max_length=3)


# ---- 持久化与报告模型 ----

class PainPoint(BaseModel):
    rank: int
    title: str
    description: str = ""
    persona: str = ""
    scenario: str = ""
    complaint: str = ""
    current_alternative: str = ""
    willingness_signal: Willingness = Willingness.NONE
    frequency: int = 0
    intensity: int = 1
    solution_gap: int = 1
    opportunity_score: float = 0.0
    evidence: list[Evidence] = Field(default_factory=list)
    platform_distribution: dict[str, int] = Field(default_factory=dict)
    platform_scope: str = "unknown"


class Opportunity(BaseModel):
    title: str
    target_persona: str = ""
    rationale: str = ""
    content_angle: str = ""
    pain_ranks: list[int] = Field(default_factory=list)


# ---- 通用模板结果模型（阶段 0：为避雷、选购对比等模板提供统一结构） ----

class TemplateItem(BaseModel):
    """模板结果条目：对应一条可排序、可反馈的发现。"""

    item_key: str = ""
    item_type: str = "finding"
    title: str
    summary: str = ""
    entity: str = ""
    category: str = ""
    severity: str = ""
    frequency: int = 0
    score: float | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    evidence: list[Evidence] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class TemplateSection(BaseModel):
    """模板结果分区：不同模板用不同 section 承载排行、对比表或清单。"""

    key: str
    title: str
    items: list[TemplateItem] = Field(default_factory=list)


class TemplatePayload(BaseModel):
    """报告 JSON 中的模板内容区，旧 pain_point 报告可保持空 sections。"""

    sections: list[TemplateSection] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    limitations: list[str] = Field(default_factory=list)


class TemplateResult(BaseModel):
    """模板分析结果统一外层：模板标识、版本、摘要、分区、指标与局限。"""

    template_id: str
    version: str = "1.0"
    summary: str = ""
    sections: list[TemplateSection] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    limitations: list[str] = Field(default_factory=list)

    def to_payload(self) -> TemplatePayload:
        return TemplatePayload(
            sections=self.sections,
            metrics=self.metrics,
            limitations=self.limitations,
        )


class CorpusTag(BaseModel):
    """原始笔记或评论上的模板标签（写入 corpus_tags）。"""

    platform: str = "xiaohongshu"
    content_type: Literal["note", "comment"]
    content_id: str
    template_id: str = "pain_point"
    tag_type: str
    tag_value: str


class ReportStats(BaseModel):
    notes: int = 0
    comments: int = 0
    effective_comments: int = 0
    quality_score: float = 0.0
    quality_components: dict[str, float] = Field(default_factory=dict)
    duplicate_ratio: float = 0.0
    noise_ratio: float = 0.0
    stale: bool = False
    truncated: bool = False


class ReportLLMInfo(BaseModel):
    models_used: list[str] = Field(default_factory=list)
    calls: int = 0
    fallback_used: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    cost_estimate: float = 0.0
    degraded: bool = False


class ReportDocument(BaseModel):
    schema_version: str = "1.1"
    report_id: str
    task_id: str
    template_id: str = "pain_point"
    template_name: str = "痛点与机会报告"
    template_version: str = "1.0"
    template_params: dict[str, Any] = Field(default_factory=dict)
    keyword: str
    generated_at: str
    status: ReportStatus
    degraded: bool = False
    fallback_reason: str = "NONE"
    source_used: str = ""
    sources_tried: list[dict] = Field(default_factory=list)
    platform_stats: list[dict] = Field(default_factory=list)
    platform_breakdown: list[dict] = Field(default_factory=list)
    platform_matrix: list[dict] = Field(default_factory=list)
    cross_platform_summary: dict = Field(default_factory=dict)
    corpus_usage: dict[str, Any] = Field(default_factory=dict)
    analysis_plan: dict[str, Any] = Field(default_factory=dict)
    stats: ReportStats = Field(default_factory=ReportStats)
    summary: str = ""
    excerpts: list[dict[str, str]] = Field(default_factory=list)
    pain_points: list[PainPoint] = Field(default_factory=list)
    opportunities: list[Opportunity] = Field(default_factory=list)
    # 模板化报告内容区：pain_point 继续填充 pain_points/opportunities，sections 可为空
    template_payload: TemplatePayload = Field(default_factory=TemplatePayload)
    web_supplement: dict[str, Any] = Field(default_factory=dict)
    limitations: list[str] = Field(default_factory=list)
    disclaimer: str = "本报告由 AI 辅助分析，仅基于样本，不代表全平台；请在决策前核实原始信息。"
    prompt_version: str = ""
    llm: ReportLLMInfo = Field(default_factory=ReportLLMInfo)
    ai_generation: dict[str, Any] = Field(default_factory=dict)
