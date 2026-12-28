"""company_reputation（公司口碑与背调报告）模板策略：LLM 抽取 + 证据校验 + 职场维度聚合与降级。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...analysis_templates.company_reputation import COMPANY_DIMENSIONS
from ...llm.prompts import (
    COMPANY_REPUTATION_SCHEMA_SUMMARY,
    build_company_reputation_extract_messages,
)
from ...models import (
    CorpusTag,
    Evidence,
    TemplateItem,
    TemplateResult,
    TemplateSection,
    platform_label,
)
from ..analyze import AnalysisFailed, AnalysisOutcome
from ..company_facts import (
    FACT_STATUS_LABELS,
    build_company_facts_view,
)
from ..corpus import build_corpus, normalize_for_match
from ..relevance import company_search_keywords, filter_company_corpus
from ..template_support import (
    EvidenceIndex,
    validate_evidence,
)
from .base import TemplateReportResult, TemplateRunContext, TemplateStrategy
from .common import (
    as_str_list,
    build_template_report_result,
    check_or_thresholds,
    combine_limitations,
    dedupe_evidence,
    evidence_to_dicts,
    findings_from_template_result,
    recall_template_state,
    remember_template_state,
    result_from_findings,
    run_chunk_extraction,
    sample_metrics,
    stable_key,
)

DIMENSION_META: dict[str, tuple[str, str]] = {
    "compensation": ("薪资福利", "薪资兑现、年终奖、五险一金、加班费与福利"),
    "workload": ("加班与强度", "加班频率、大小周、作息与出差强度"),
    "management": ("管理风格", "领导风格、汇报关系、流程制度与管理体验"),
    "growth": ("晋升与成长", "晋升通道、培养机制、项目机会与岗位真实性"),
    "culture": ("文化与氛围", "团队氛围、协作方式、内卷与办公室政治"),
    "stability": ("裁员与经营稳定性", "裁员、欠薪、业务调整与经营稳定性线索"),
    "interview": ("面试体验", "面试流程、难度、面试官体验与反馈速度"),
    "other": ("其他职场话题", "暂未归入上述维度的其他公司相关讨论"),
}

DIMENSION_ALIASES: dict[str, str] = {
    "compensation": "compensation",
    "薪资福利": "compensation",
    "薪资": "compensation",
    "工资": "compensation",
    "福利": "compensation",
    "待遇": "compensation",
    "薪酬": "compensation",
    "workload": "workload",
    "加班与强度": "workload",
    "加班": "workload",
    "工作强度": "workload",
    "作息": "workload",
    "大小周": "workload",
    "management": "management",
    "管理风格": "management",
    "管理": "management",
    "领导": "management",
    "汇报": "management",
    "growth": "growth",
    "晋升与成长": "growth",
    "晋升": "growth",
    "成长": "growth",
    "培训": "growth",
    "culture": "culture",
    "文化与氛围": "culture",
    "文化": "culture",
    "氛围": "culture",
    "团队": "culture",
    "stability": "stability",
    "裁员与经营稳定性": "stability",
    "稳定性": "stability",
    "裁员": "stability",
    "经营": "stability",
    "interview": "interview",
    "面试体验": "interview",
    "面试": "interview",
    "other": "other",
    "其他": "other",
}

STANCE_ALIASES: dict[str, str] = {
    "positive": "positive",
    "positive ": "positive",
    "正向": "positive",
    "正面": "positive",
    "好评": "positive",
    "negative": "negative",
    "负向": "negative",
    "负面": "negative",
    "差评": "negative",
    "neutral": "neutral",
    "中性": "neutral",
    "mixed": "mixed",
    "混合": "mixed",
    "褒贬不一": "mixed",
}
SCOPE_ALIASES = {
    "company": "company",
    "公司": "company",
    "department": "department",
    "部门": "department",
    "role": "role",
    "岗位": "role",
    "unknown": "unknown",
    "未知": "unknown",
}
TENDENCY_LABELS = {
    "positive": "偏正向",
    "negative": "偏负向",
    "controversy": "存在争议",
    "observation": "观察",
    "insufficient": "证据不足",
}

FALLBACK_DIMENSION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "compensation": ("薪资", "工资", "年终奖", "五险一金", "公积金", "福利", "涨薪", "待遇", "加班费", "补贴"),
    "workload": ("加班", "大小周", "单休", "双休", "作息", "工作强度", "996", "通宵", "周末", "出差"),
    "management": ("领导", "管理", "汇报", "PUA", "画饼", "流程", "制度", "考核", "绩效", "老板"),
    "growth": ("晋升", "涨薪", "培训", "成长", "发展空间", "转岗", "项目机会", "培养"),
    "culture": ("氛围", "文化", "团队", "内卷", "办公室政治", "同事", "协作", "沟通", "小团体"),
    "stability": ("裁员", "欠薪", "倒闭", "倒闭", "经营", "业务调整", "调岗", "离职率", "裁撤", "发不出工资"),
    "interview": ("面试", "面试官", "笔试", "复试", "终面", "offer", "面试流程", "反馈"),
}
POSITIVE_KEYWORDS = (
    "不错", "好", "满意", "透明", "准时", "稳定", "舒服", "轻松", "公正", "及时", "合理",
    "有成长", "有前景", "氛围好", "双休", "按时", "完善", "清晰", "尊重", "支持", "值得",
)
NEGATIVE_KEYWORDS = (
    "加班多", "经常加班", "严重", "不透明", "拖欠", "压榨", "PUA", "画饼", "内卷", "混乱",
    "差", "坑", "累", "裁员", "欠薪", "不稳定", "不行", "垃圾", "忽悠", "不靠谱", "不批",
    "克扣", "扣绩效", "强制", "劝退", "离职率高", "没有年终奖", "没有加班费", "单休", "大小周",
)

PROHIBITED_WORDING: tuple[str, ...] = (
    "垃圾公司",
    "垃圾企业",
    "骗子公司",
    "黑心公司",
    "无良公司",
    "血汗工厂",
    "千万别去",
    "绝对别去",
    "一定别去",
    "坑人公司",
    "压榨员工",
    "违法公司",
    "老赖公司",
    "傻逼",
    "神经病",
    "去死",
    "全员恶人",
)


def contains_prohibited_wording(text: Any) -> bool:
    value = str(text or "")
    return bool(value) and any(phrase in value for phrase in PROHIBITED_WORDING)


def sanitize_reputation_text(
    text: Any,
    *,
    fallback: str,
) -> tuple[str, bool]:
    """拦截侮辱/诽谤/夸张措辞并替换为中性表述；返回 (文本, 是否替换)。"""
    value = _clean_text(text, max_len=160)
    if value and contains_prohibited_wording(value):
        return fallback, True
    return value, False


QUESTION_TEMPLATES: dict[str, tuple[str, str]] = {
    "compensation": ("薪资结构、绩效与年终奖发放规则是怎样的？五险一金缴纳基数如何？", "奖金是否与绩效挂钩、过去一年发放是否稳定？"),
    "workload": ("团队日常作息与加班频率如何？加班是否有调休或加班费？", "周末/月末是否经常需要处理工作？"),
    "management": ("团队汇报关系与管理风格是怎样的？目标制定和反馈机制如何？", "新成员通常如何融入团队并获得反馈？"),
    "growth": ("该岗位的晋升路径与培养机制是怎样的？", "过去一年团队内部晋升或转岗的案例多吗？"),
    "culture": ("团队协作氛围与跨部门沟通方式是怎样的？", "团队日常沟通和决策通常如何进行？"),
    "stability": ("近期业务调整与团队稳定性如何？", "过去一年团队是否有组织调整或岗位变化？"),
    "interview": ("面试流程与后续反馈周期大概是多久？", "后续还有几轮面试、主要考察哪些方面？"),
}


class CompanyExtractionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dimension: str = "其他"
    scope: str = "unknown"
    stance: str = "neutral"
    topic: str = Field(default="", max_length=60)
    summary: str = Field(default="", max_length=200)
    department_hint: str | None = Field(default=None, max_length=40)
    interview_stage: str | None = Field(default=None, max_length=40)
    evidence: list[Evidence] = Field(default_factory=list, max_length=8)


class CompanyReputationExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    items: list[CompanyExtractionItem] = Field(default_factory=list, max_length=20)


def _clean_text(value: Any, *, max_len: int = 120) -> str:
    return " ".join(str(value or "").strip().split())[:max_len]


def _canonical_dimension(value: Any) -> str:
    text = _clean_text(value, max_len=30)
    if text in DIMENSION_ALIASES:
        return DIMENSION_ALIASES[text]
    lower = text.lower()
    if lower in DIMENSION_ALIASES:
        return DIMENSION_ALIASES[lower]
    for alias, code in DIMENSION_ALIASES.items():
        if alias and (alias in text or lower == alias.lower()):
            return code
    return "other"


def _canonical_stance(value: Any) -> str:
    text = _clean_text(value, max_len=20).lower()
    if text in STANCE_ALIASES:
        return STANCE_ALIASES[text]
    for alias, code in STANCE_ALIASES.items():
        if alias.strip() and alias.strip() in text:
            return code
    return "neutral"


def _canonical_scope(value: Any) -> str:
    text = _clean_text(value, max_len=20).lower()
    return SCOPE_ALIASES.get(text, "unknown")


def _platform_code(value: Any, index_platforms: set[str]) -> str:
    raw = _clean_text(value, max_len=30).lower()
    mapping = {
        "小红书": "xiaohongshu",
        "b站": "bilibili",
        "哔哩哔哩": "bilibili",
        "微博": "weibo",
        "抖音": "douyin",
        "知乎": "zhihu",
    }
    raw = mapping.get(raw, raw)
    if raw in index_platforms:
        return raw
    for platform in index_platforms:
        if platform and platform in raw:
            return platform
    return raw or "xiaohongshu"


def _snippet(text: str, pos: int, length: int) -> str:
    start = max(0, pos - 35)
    end = min(len(text), pos + length + 55)
    return " ".join(text[start:end].split())[:120]


def _keyword_stance(text: str, keyword: str) -> str:
    position = text.find(keyword)
    window = ""
    if position >= 0:
        window = text[max(0, position - 24) : position + len(keyword) + 24]
    if any(word in window for word in NEGATIVE_KEYWORDS):
        return "negative"
    if any(word in window for word in POSITIVE_KEYWORDS):
        return "positive"
    if any(word in window for word in NEGATIVE_KEYWORDS + ("踩坑", "慎重", "避雷", "风险", "问题")):
        return "negative"
    return "neutral"


class CompanyReputationStrategy(TemplateStrategy):
    template_id = "company_reputation"

    section_order = (
        ("dimensions", "职场维度与争议点"),
        ("interview_questions", "面试前问题清单"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        company_name = _clean_text(ctx.params.get("company_name"), max_len=80)
        if not company_name:
            raise AnalysisFailed("公司口碑分析需要填写公司名称")
        aliases = as_str_list(ctx.params.get("company_aliases"), max_items=8, max_length=40)
        job_role = _clean_text(ctx.params.get("job_role"), max_len=40)
        period = _clean_text(ctx.params.get("period"), max_len=30)
        mode = _clean_text(ctx.params.get("business_info_mode") or "web_search", max_len=20)
        if mode not in ("web_search", "manual", "off"):
            raise AnalysisFailed("工商信息获取方式只能是 web_search、manual 或 off")
        requested_dimensions = as_str_list(
            ctx.params.get("focus_dimensions"), max_items=7, max_length=24
        )
        invalid = [item for item in requested_dimensions if item not in COMPANY_DIMENSIONS]
        if invalid:
            raise AnalysisFailed(
                f"未知的关注维度：{'、'.join(invalid)}；允许值：{'、'.join(COMPANY_DIMENSIONS)}"
            )
        selected_dimensions = requested_dimensions or list(COMPANY_DIMENSIONS)
        relevance_notes, relevance_comments, relevance_stats = filter_company_corpus(
            ctx.notes,
            ctx.comments,
            company_name=company_name,
            aliases=aliases,
        )
        search_keywords = company_search_keywords(
            company_name,
            aliases,
            job_role=job_role,
            existing_keyword=ctx.request.keyword,
        )
        if relevance_stats.get("applied"):
            ctx.emit(
                "analyze",
                f"按公司名/别名过滤无关内容：保留 {relevance_stats['matched_notes']} 篇笔记、"
                f"{relevance_stats['matched_comments']} 条评论",
                69,
            )

        corpus = build_corpus(
            relevance_notes,
            relevance_comments,
            chunk_token_budget=ctx.settings.llm.chunk_token_budget,
            max_chunks=ctx.settings.llm.max_extract_chunks,
            max_note_chars=ctx.settings.llm.max_note_chars,
            max_comments_per_note=ctx.settings.llm.corpus_max_comments_per_note,
        )
        if not corpus.chunks:
            raise AnalysisFailed("没有可用于分析的匿名语料")

        thresholds = dict(ctx.definition.thresholds or {})
        samples = sample_metrics(ctx, notes=relevance_notes, comments=relevance_comments)
        threshold_met, missing, notes_met, comments_met = check_or_thresholds(thresholds, samples)
        min_evidence = max(1, int(thresholds.get("min_evidence_per_item", 2) or 2))
        index = EvidenceIndex.from_corpus(relevance_notes, relevance_comments)
        index_platforms = index.platforms

        entries: list[dict[str, Any]] = []
        invalid_evidence_count = 0
        dropped_items = 0
        raw_evidence_total = 0
        prohibited_wording_count = 0
        llm_degraded = False
        fallback_used = False
        failed_chunks = 0
        successful_chunks = 0
        budget_truncated = False
        last_error = ""
        models_used: list[str] = []
        calls = 0
        prompt_tokens = 0
        completion_tokens = 0
        fallback_model_used = False

        def consume_items(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total, prohibited_wording_count
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if isinstance(raw, BaseModel):
                    raw = raw.model_dump()
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = CompanyExtractionItem.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_items += 1
                    continue
                ev_raw = []
                for ev in item.evidence:
                    payload = ev.model_dump()
                    payload["platform"] = _platform_code(payload.get("platform"), index_platforms)
                    ev_raw.append(payload)
                validation = validate_evidence(ev_raw, index)
                raw_evidence_total += validation.total
                invalid_evidence_count += validation.invalid_count
                if not validation.kept:
                    dropped_items += 1
                    continue
                dimension = _canonical_dimension(item.dimension)
                if dimension != "other" and dimension not in selected_dimensions:
                    continue
                dimension_label = DIMENSION_META[dimension][0]
                raw_topic = _clean_text(item.topic, max_len=50) or dimension_label
                raw_summary = _clean_text(item.summary, max_len=160) or raw_topic
                topic, topic_redacted = sanitize_reputation_text(
                    raw_topic, fallback=f"{dimension_label}相关公开讨论"
                )
                summary, summary_redacted = sanitize_reputation_text(
                    raw_summary,
                    fallback="公开样本中存在相关讨论，具体表述以原文证据为准。",
                )
                if topic_redacted or summary_redacted:
                    prohibited_wording_count += 1
                entries.append(
                    {
                        "dimension": dimension,
                        "scope": _canonical_scope(item.scope),
                        "stance": _canonical_stance(item.stance),
                        "topic": topic or f"{dimension_label}相关公开讨论",
                        "summary": summary or topic or "公开样本中存在相关讨论。",
                        "department_hint": _clean_text(item.department_hint, max_len=40),
                        "interview_stage": _clean_text(item.interview_stage, max_len=40),
                        "evidence": validation.kept,
                        "valid_count": len(validation.kept),
                        "raw_total": validation.total,
                    }
                )

        ctx.emit("analyze", "按职场维度抽取公司口碑与原文证据", 74)
        extraction = await run_chunk_extraction(
            ctx,
            progress_label="公司口碑抽取",
            chunks=corpus.chunks,
            build_messages=lambda chunk: build_company_reputation_extract_messages(
                ctx.request.keyword,
                chunk.chunk_id,
                chunk.text,
                company_name,
                aliases,
                job_role,
                [DIMENSION_META[d][0] for d in selected_dimensions],
                period,
            ),
            model_cls=CompanyReputationExtractionResult,
            schema_summary=COMPANY_REPUTATION_SCHEMA_SUMMARY,
            on_parsed=lambda parsed: consume_items(parsed.items),
        )
        llm_degraded = extraction.llm_degraded
        fallback_used = extraction.fallback_used
        failed_chunks = extraction.failed_chunks
        successful_chunks = extraction.successful_chunks
        budget_truncated = extraction.budget_truncated
        last_error = extraction.last_error
        models_used = list(extraction.models_used or [])
        calls = int(extraction.calls or 0)
        prompt_tokens = int(extraction.prompt_tokens or 0)
        completion_tokens = int(extraction.completion_tokens or 0)
        fallback_model_used = bool(getattr(extraction, "fallback_model_used", False))

        need_fallback = (
            ctx.demo_mode
            or successful_chunks == 0
            or fallback_used
            or (llm_degraded and not entries)
            or (not entries and invalid_evidence_count > 0)
        )
        fallback_entry_count = 0
        if need_fallback:
            fallback_used = True
            llm_degraded = True
            fallback_entries = self._deterministic_entries(
                index, selected_dimensions=selected_dimensions
            )
            fallback_entry_count = len(fallback_entries)
            entries.extend(fallback_entries)

        ctx.emit("analyze", "公司口碑维度聚合与正负证据归并", 84)
        stats = {
            "notes_threshold_met": notes_met,
            "comments_threshold_met": comments_met,
            "invalid_evidence_count": invalid_evidence_count,
            "dropped_items": dropped_items,
            "raw_evidence_total": raw_evidence_total,
            "llm_degraded": llm_degraded,
            "fallback_used": fallback_used,
            "failed_chunks": failed_chunks,
            "successful_chunks": successful_chunks,
            "budget_truncated": budget_truncated,
            "corpus_truncated": corpus.truncated,
            "last_error": last_error,
            "fallback_entry_count": fallback_entry_count,
            "prohibited_wording_count": prohibited_wording_count,
            "relevance_filter": relevance_stats,
            "search_keywords": search_keywords,
        }
        result = self._aggregate(
            ctx,
            entries=entries,
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            missing=missing,
            min_evidence=min_evidence,
            selected_dimensions=selected_dimensions,
            company_name=company_name,
            aliases=aliases,
            job_role=job_role,
            period=period,
            business_info_mode=mode,
            stats=stats,
            corpus_truncated=corpus.truncated,
        )
        findings = findings_from_template_result(result)
        remember_template_state(ctx, result=result, findings=findings, tags=[])
        ctx.emit("analyze", f"完成：{len(entries)} 条口碑证据，{len(findings)} 条发现", 92)
        return AnalysisOutcome(
            findings=findings,
            tags=[],
            template_result=result,
            models_used=models_used,
            calls=calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            fallback_used=fallback_used or fallback_model_used,
            llm_degraded=bool(result.metrics.get("llm_degraded", llm_degraded)),
            truncated=corpus.truncated or budget_truncated,
            demo_mode=ctx.demo_mode,
            skipped_chunks=failed_chunks,
            notes_used=corpus.notes_included,
            comments_used=corpus.comments_included,
            invalid_evidence_count=invalid_evidence_count,
        )

    # ---------- 规则降级抽取 ----------

    @staticmethod
    def _deterministic_entries(
        index: EvidenceIndex, *, selected_dimensions: list[str]
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, str, str]] = set()
        per_dimension_cap = 24
        counters: dict[str, int] = {}
        for (item_type, platform, item_id), text in index.entries.items():
            if not text:
                continue
            for dimension in list(selected_dimensions) + ["other"]:
                if counters.get(dimension, 0) >= per_dimension_cap:
                    continue
                keywords = FALLBACK_DIMENSION_KEYWORDS.get(
                    dimension,
                    () if dimension != "other" else ("公司", "团队", "工作"),
                )
                matched_keyword = ""
                matched_pos = -1
                stance = "neutral"
                for keyword in keywords:
                    position = text.find(keyword)
                    if position >= 0:
                        matched_keyword = keyword
                        matched_pos = position
                        stance = _keyword_stance(text, keyword)
                        break
                if not matched_keyword:
                    continue
                dedupe_key = (item_type, platform, item_id, dimension, stance)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                quote = _snippet(text, matched_pos, len(matched_keyword))
                if len(normalize_for_match(quote)) < 2:
                    continue
                evidence = Evidence(
                    type=item_type,  # type: ignore[arg-type]
                    id=item_id,
                    platform=platform,
                    quote=quote[:200],
                )
                fallback_summary, _ = sanitize_reputation_text(
                    quote[:120],
                    fallback=f"{DIMENSION_META[dimension][0]}相关公开讨论，具体表述见原文证据。",
                )
                entries.append(
                    {
                        "dimension": dimension,
                        "scope": "unknown",
                        "stance": stance,
                        "topic": DIMENSION_META[dimension][0],
                        "summary": fallback_summary or f"{DIMENSION_META[dimension][0]}相关公开讨论",
                        "department_hint": "",
                        "interview_stage": "",
                        "evidence": [evidence],
                        "valid_count": 1,
                        "raw_total": 1,
                    }
                )
                counters[dimension] = counters.get(dimension, 0) + 1
        return entries

    # ---------- 确定性聚合 ----------

    def _aggregate(
        self,
        ctx: TemplateRunContext,
        *,
        entries: list[dict[str, Any]],
        samples: dict[str, Any],
        thresholds: dict[str, Any],
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        selected_dimensions: list[str],
        company_name: str,
        aliases: list[str],
        job_role: str,
        period: str,
        business_info_mode: str,
        stats: dict[str, Any],
        corpus_truncated: bool,
    ) -> TemplateResult:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            grouped.setdefault(entry["dimension"], []).append(entry)
        dimension_order = list(selected_dimensions)
        if "other" in grouped and "other" not in dimension_order:
            dimension_order.append("other")

        dimension_items: list[TemplateItem] = []
        dimension_stats: list[dict[str, Any]] = []
        for dimension in dimension_order:
            label, focus = DIMENSION_META.get(dimension, (dimension, ""))
            dim_entries = grouped.get(dimension, [])
            pos_entries = [entry for entry in dim_entries if entry["stance"] == "positive"]
            neg_entries = [entry for entry in dim_entries if entry["stance"] == "negative"]
            mixed_entries = [entry for entry in dim_entries if entry["stance"] == "mixed"]
            neutral_entries = [entry for entry in dim_entries if entry["stance"] == "neutral"]

            pos_evidence = dedupe_evidence(
                ev for entry in pos_entries for ev in entry["evidence"]
            )
            neg_evidence = dedupe_evidence(
                ev for entry in neg_entries for ev in entry["evidence"]
            )
            neutral_evidence = dedupe_evidence(
                ev for entry in neutral_entries + mixed_entries for ev in entry["evidence"]
            )
            all_evidence = dedupe_evidence(
                ev for entry in dim_entries for ev in entry["evidence"]
            )
            pos_count = len(pos_evidence)
            neg_count = len(neg_evidence)
            total = len(all_evidence)
            if total < min_evidence:
                tendency = "insufficient"
            elif pos_count >= min_evidence and neg_count >= min_evidence:
                tendency = "controversy"
            elif pos_count >= min_evidence and neg_count < min_evidence:
                tendency = "positive"
            elif neg_count >= min_evidence and pos_count < min_evidence:
                tendency = "negative"
            else:
                tendency = "observation"
            denom = pos_count + neg_count
            positive_ratio = round(pos_count * 100.0 / denom, 1) if denom else None
            platform_counts: dict[str, int] = {}
            for ev in all_evidence:
                code = ev.platform or "xiaohongshu"
                platform_counts[code] = platform_counts.get(code, 0) + 1
            topics: list[dict[str, Any]] = []
            topic_seen: set[tuple[str, str]] = set()
            for entry in pos_entries + neg_entries + mixed_entries + neutral_entries:
                key = (entry["stance"], normalize_for_match(entry["topic"]))
                if key in topic_seen:
                    continue
                topic_seen.add(key)
                topics.append(
                    {
                        "topic": entry["topic"],
                        "stance": entry["stance"],
                        "summary": entry["summary"],
                        "department_hint": entry["department_hint"],
                        "interview_stage": entry["interview_stage"],
                        "evidence_count": entry["valid_count"],
                    }
                )
            department_counts: dict[str, int] = {}
            for entry in dim_entries:
                hint = entry.get("department_hint") or ""
                if hint:
                    department_counts[hint] = department_counts.get(hint, 0) + 1
            stat = {
                "dimension": dimension,
                "dimension_label": label,
                "focus": focus,
                "tendency": tendency,
                "tendency_label": TENDENCY_LABELS[tendency],
                "positive_count": pos_count,
                "negative_count": neg_count,
                "neutral_count": len(neutral_evidence),
                "total_evidence": total,
                "positive_ratio": positive_ratio,
                "platform_counts": platform_counts,
                "department_counts": department_counts,
                "evidence_gap": tendency == "insufficient",
                "topics": topics[:8],
                "positive_evidence": evidence_to_dicts(pos_evidence[:6]),
                "negative_evidence": evidence_to_dicts(neg_evidence[:6]),
                "neutral_evidence": evidence_to_dicts(neutral_evidence[:4]),
            }
            dimension_stats.append(stat)
            summary = self._dimension_summary(stat)
            evidence_for_item = dedupe_evidence(pos_evidence[:4] + neg_evidence[:4] + neutral_evidence[:2])[:8]
            dimension_items.append(
                TemplateItem(
                    item_key=stable_key("company_dim", dimension),
                    item_type="dimension",
                    title=f"{label}：{TENDENCY_LABELS[tendency]}",
                    summary=summary,
                    entity=company_name,
                    category=label,
                    severity=tendency,
                    frequency=total,
                    payload=dict(stat),
                    evidence=evidence_for_item,
                    tags=[dimension, tendency],
                )
            )

        question_items = self._build_questions(
            company_name=company_name,
            dimension_stats=dimension_stats,
            job_role=job_role,
        )

        threshold_note = ""
        if not threshold_met:
            threshold_note = (
                f"样本量未达建议门槛（有效笔记 {samples['notes']} / 有效评论 {samples['comments']}；"
                f"建议至少 {thresholds.get('min_notes', 0)} 篇笔记或 {thresholds.get('min_comments', 0)} 条评论），结论仅作观察参考。"
            )

        limitations = [
            "本报告基于公开笔记与评论样本，不代表全量员工或用户评价；样本偏差、刷评、控评与时效性均可能影响结果。",
            "口碑观点为公开样本中的用户表达；事实与观点已分层，请结合原文与官方公示核对，不要仅凭本报告作出决定。",
            "工商信息以国家企业信用信息公示系统等官方公开信息为准；认缴注册资本不等于实缴资本或公司实力。",
            "本报告由 AI 辅助生成，不构成法律评价、质量鉴定、投资建议或录用建议。",
        ]
        if business_info_mode == "web_search":
            limitations.append("网页搜索得到的工商信息仅为候选值，需人工核对官方公示后再作判断。")
        if business_info_mode == "off":
            limitations.append("本次未查询工商信息，报告仅包含公开口碑样本。")
        if not job_role:
            limitations.append("未填写目标岗位/部门，无法区分部门差异；大型公司建议补充岗位/部门后重新分析。")
        if threshold_note:
            limitations.append(threshold_note)
        if stats.get("fallback_used"):
            limitations.append("模型抽取降级或未启用，部分结果由规则关键词抽取补充，覆盖与精度低于模型抽取。")
        relevance_stats = stats.get("relevance_filter") or {}
        if isinstance(relevance_stats, dict):
            if relevance_stats.get("applied"):
                limitations.append(
                    f"已按公司名/别名过滤与目标公司无关的公开内容：剔除笔记 "
                    f"{relevance_stats.get('dropped_notes', 0)} 篇、评论 "
                    f"{relevance_stats.get('dropped_comments', 0)} 条，结论仅基于提及目标公司的样本。"
                )
            if relevance_stats.get("no_entity_match"):
                limitations.append(
                    "样本中未直接出现公司名或别名，可能为上下文提及或存在同名歧义，请人工核对相关性与工商身份。"
                )
        if int(stats.get("prohibited_wording_count") or 0) > 0:
            limitations.append("模型输出中的部分夸张或攻击性措辞已被替换为中性表述，原始证据仍以原文片段为准。")
        if corpus_truncated:
            limitations.append("语料存在截断，部分公开讨论未进入本次分析。")

        summary = self._build_summary(
            company_name=company_name,
            dimension_stats=dimension_stats,
            samples=samples,
            threshold_met=threshold_met,
            job_role=job_role,
            facts_label=FACT_STATUS_LABELS["unverified"],
        )
        metrics = {
            "company_name": company_name,
            "company_aliases": aliases,
            "job_role": job_role,
            "period": period,
            "business_info_mode": business_info_mode,
            "search_keywords": list(stats.get("search_keywords") or []),
            "relevance_filter": dict(stats.get("relevance_filter") or {}),
            "prohibited_wording_count": int(stats.get("prohibited_wording_count") or 0),
            "selected_dimensions": selected_dimensions,
            "min_evidence_per_item": min_evidence,
            "threshold_met": threshold_met,
            "missing_thresholds": missing,
            "samples": samples,
            "dimension_count": len(dimension_stats),
            "evidence_total": sum(stat["total_evidence"] for stat in dimension_stats),
            "controversy_dimensions": [
                stat["dimension_label"]
                for stat in dimension_stats
                if stat["tendency"] == "controversy"
            ],
            "ai_generation": {
                "ai_generated": True,
                "generator": "洞察台 InsightDeck",
                "template_id": "company_reputation",
                "disclaimer": "本报告由 AI 辅助生成，仅基于公开样本与已填写/已标注的公开工商信息，不构成法律评价、质量鉴定或录用建议。",
            },
            **stats,
        }
        return TemplateResult(
            template_id=self.definition.template_id,
            version=self.definition.version,
            summary=summary,
            sections=[
                TemplateSection(key="dimensions", title="职场维度与争议点", items=dimension_items),
                TemplateSection(key="interview_questions", title="面试前问题清单", items=question_items),
            ],
            metrics=metrics,
            limitations=limitations,
        )

    @staticmethod
    def _dimension_summary(stat: dict[str, Any]) -> str:
        label = stat["dimension_label"]
        total = stat["total_evidence"]
        if stat["tendency"] == "insufficient":
            return f"{label}暂无足够独立证据（当前 {total} 条），不作为结论依据。"
        parts = [
            f"{label}基于 {total} 条独立证据：正向 {stat['positive_count']} 条、负向 {stat['negative_count']} 条"
        ]
        if stat["positive_ratio"] is not None:
            parts.append(f"正向占比 {stat['positive_ratio']}%")
        parts.append(f"倾向：{stat['tendency_label']}")
        if stat["topics"]:
            top_topic = stat["topics"][0]["topic"]
            parts.append(f"高频主题：{top_topic}")
        return "；".join(parts) + "。"

    @staticmethod
    def _build_questions(
        *, company_name: str, dimension_stats: list[dict[str, Any]], job_role: str
    ) -> list[TemplateItem]:
        prioritized: list[dict[str, Any]] = []
        order = {"controversy": 0, "negative": 1, "observation": 2, "positive": 3, "insufficient": 4}
        for stat in sorted(dimension_stats, key=lambda s: (order.get(s["tendency"], 9), -s["total_evidence"])):
            if stat["dimension"] not in QUESTION_TEMPLATES:
                continue
            if stat["tendency"] == "insufficient":
                continue
            prioritized.append(stat)
        items: list[TemplateItem] = []
        role_suffix = f"（{job_role}）" if job_role else ""
        for stat in prioritized:
            if len(items) >= 8:
                break
            question, follow_up = QUESTION_TEMPLATES[stat["dimension"]]
            if stat["dimension"] in ("workload", "compensation", "management", "growth") and role_suffix:
                question = question.replace("团队", f"{job_role}团队", 1)
            basis = (
                f"{stat['dimension_label']}：正向 {stat['positive_count']} 条 / 负向 {stat['negative_count']} 条"
                f"（{stat['tendency_label']}）"
            )
            items.append(
                TemplateItem(
                    item_key=stable_key("company_question", stat["dimension"]),
                    item_type="interview_question",
                    title=question,
                    summary=basis,
                    entity=company_name,
                    category=stat["dimension_label"],
                    severity="check",
                    frequency=stat["total_evidence"],
                    payload={
                        "dimension": stat["dimension"],
                        "dimension_label": stat["dimension_label"],
                        "tendency": stat["tendency"],
                        "basis": basis,
                        "follow_up": follow_up,
                    },
                    evidence=[],
                    tags=["面试问题", stat["dimension"]],
                )
            )
        return items

    @staticmethod
    def _build_summary(
        *,
        company_name: str,
        dimension_stats: list[dict[str, Any]],
        samples: dict[str, Any],
        threshold_met: bool,
        job_role: str,
        facts_label: str,
    ) -> str:
        covered = [stat for stat in dimension_stats if stat["tendency"] != "insufficient"]
        controversies = [stat["dimension_label"] for stat in dimension_stats if stat["tendency"] == "controversy"]
        negatives = [stat["dimension_label"] for stat in dimension_stats if stat["tendency"] == "negative"]
        role_text = f"（目标岗位/部门：{job_role}）" if job_role else ""
        parts = [
            f"围绕「{company_name}」{role_text}，本次基于 {samples['notes']} 篇公开笔记与 {samples['comments']} 条有效评论进行口碑分析。"
        ]
        if not covered:
            parts.append("当前公开样本中未识别到足够独立证据的职场维度，建议补充公司别名/岗位或手动导入公开内容后重试。")
        else:
            parts.append(
                f"共识别 {len(covered)} 个有证据的职场维度；"
                + (f"存在争议的维度：{'、'.join(controversies)}；" if controversies else "暂未识别到正负证据并存的争议维度；")
                + (f"偏负向维度：{'、'.join(negatives)}；" if negatives else "")
            )
        parts.append(f"工商信息状态：{facts_label}。")
        if not threshold_met:
            parts.append("样本量未达到建议门槛，结论仅作观察参考。")
        parts.append("报告仅呈现公开样本与已标注来源的信息，请结合原文与官方公示核实。")
        return "".join(parts)

    # ---------- 报告构建 ----------

    async def build_report(self, ctx: TemplateRunContext) -> TemplateReportResult:
        state = recall_template_state(ctx, "company_reputation")
        findings: list[Any] | None = None
        tags: list[Any] | None = None
        if state is not None:
            result: TemplateResult = state["result"]
            findings = state.get("findings")
            tags = state.get("tags")
        else:
            rows = ctx.repo.list_report_findings(
                ctx.task_id, template_id=self.definition.template_id
            )
            if not rows:
                raise AnalysisFailed("未找到可用的公司口碑分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
            )
            findings = findings_from_template_result(result)

        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成公司口碑报告结构、工商核验视图与面试问题清单", 94
        )
        metrics = dict(result.metrics or {})
        raw_facts = ctx.repo.get_company_facts(ctx.task_id)
        facts_view = build_company_facts_view(raw_facts)
        metrics["company_facts"] = facts_view
        metrics["company_facts_status"] = facts_view["verification_status"]
        metrics["company_facts_status_label"] = facts_view["verification_status_label"]

        dimensions_section = next((s for s in result.sections if s.key == "dimensions"), None)
        dimension_stats: list[dict[str, Any]] = []
        if dimensions_section is not None:
            for item in dimensions_section.items:
                payload = dict(item.payload or {})
                if payload:
                    dimension_stats.append(payload)
        if not dimension_stats:
            dimension_stats = list(metrics.get("dimension_stats") or [])

        company_name = str(metrics.get("company_name") or ctx.params.get("company_name") or ctx.request.keyword)
        aliases = as_str_list(
            metrics.get("company_aliases") or ctx.params.get("company_aliases"),
            max_items=8,
            max_length=40,
        )
        job_role = str(metrics.get("job_role") or ctx.params.get("job_role") or "")
        period = str(metrics.get("period") or ctx.params.get("period") or "")
        mode = str(
            metrics.get("business_info_mode")
            or ctx.params.get("business_info_mode")
            or "web_search"
        )
        # 重启后仅能从 report_findings 重建 sections，样本口径/门槛/岗位偏好需从任务语料与参数恢复
        if state is None or not isinstance(metrics.get("samples"), dict):
            stored_notes = list(ctx.repo.load_notes(ctx.task_id))
            stored_comments = list(ctx.repo.load_comments(ctx.task_id))
            filtered_notes, filtered_comments, relevance_stats = filter_company_corpus(
                stored_notes,
                stored_comments,
                company_name=company_name,
                aliases=aliases,
            )
            samples = sample_metrics(ctx, notes=filtered_notes, comments=filtered_comments)
            thresholds = dict(ctx.definition.thresholds or self.definition.thresholds or {})
            threshold_met, missing, notes_met, comments_met = check_or_thresholds(thresholds, samples)
            metrics.update(
                {
                    "company_name": company_name,
                    "company_aliases": aliases,
                    "job_role": job_role,
                    "period": period,
                    "business_info_mode": mode,
                    "search_keywords": company_search_keywords(
                        company_name,
                        aliases,
                        job_role=job_role,
                        existing_keyword=ctx.request.keyword,
                    ),
                    "relevance_filter": relevance_stats,
                    "samples": samples,
                    "threshold_met": threshold_met,
                    "missing_thresholds": missing,
                    "notes_threshold_met": notes_met,
                    "comments_threshold_met": comments_met,
                    "min_evidence_per_item": max(
                        1, int(thresholds.get("min_evidence_per_item", 2) or 2)
                    ),
                    "selected_dimensions": as_str_list(
                        ctx.params.get("focus_dimensions"), max_items=7, max_length=24
                    )
                    or list(COMPANY_DIMENSIONS),
                }
            )
        samples = metrics.get("samples") or sample_metrics(ctx)
        threshold_met = bool(metrics.get("threshold_met", True))
        summary = self._build_summary(
            company_name=company_name,
            dimension_stats=dimension_stats,
            samples=samples,
            threshold_met=threshold_met,
            job_role=job_role,
            facts_label=str(facts_view.get("verification_status_label") or "未查询/待核验"),
        )

        limitations = list(result.limitations or [])
        if not limitations:
            limitations = [
                "本报告基于公开笔记与评论样本，不代表全量员工或用户评价；样本偏差、刷评、控评与时效性均可能影响结果。",
                "口碑观点为公开样本中的用户表达；事实与观点已分层，请结合原文与官方公示核对，不要仅凭本报告作出决定。",
                "工商信息以国家企业信用信息公示系统等官方公开信息为准；认缴注册资本不等于实缴资本或公司实力。",
                "本报告由 AI 辅助生成，不构成法律评价、质量鉴定、投资建议或录用建议。",
            ]
            if mode == "web_search":
                limitations.append("网页搜索得到的工商信息仅为候选值，需人工核对官方公示后再作判断。")
            if mode == "off":
                limitations.append("本次未查询工商信息，报告仅包含公开口碑样本。")
            if not job_role:
                limitations.append("未填写目标岗位/部门，无法区分部门差异；大型公司建议补充岗位/部门后重新分析。")
            relevance_stats = metrics.get("relevance_filter") or {}
            if isinstance(relevance_stats, dict):
                if relevance_stats.get("applied"):
                    limitations.append(
                        f"已按公司名/别名过滤与目标公司无关的公开内容：剔除笔记 "
                        f"{relevance_stats.get('dropped_notes', 0)} 篇、评论 "
                        f"{relevance_stats.get('dropped_comments', 0)} 条，结论仅基于提及目标公司的样本。"
                    )
                if relevance_stats.get("no_entity_match"):
                    limitations.append(
                        "样本中未直接出现公司名或别名，可能为上下文提及或存在同名歧义，请人工核对相关性与工商身份。"
                    )
            if not threshold_met:
                limitations.append(
                    f"样本量未达建议门槛（有效笔记 {samples.get('notes', 0)} / 有效评论 "
                    f"{samples.get('comments', 0)}；建议至少 {self.definition.thresholds.get('min_notes', 0)} "
                    f"篇笔记或 {self.definition.thresholds.get('min_comments', 0)} 条评论），结论仅作观察参考。"
                )
        if facts_view.get("available") and not facts_view.get("has_verified_business_info"):
            limitations.append(
                "当前工商信息尚未人工核验（状态："
                + str(facts_view.get("verification_status_label") or "未查询/待核验")
                + "），请在任务详情核对官方公示后重新生成报告。"
            )
        if not facts_view.get("available") and metrics.get("business_info_mode") != "off":
            limitations.append("本次未查询或未填写工商信息，报告仅包含公开口碑样本；可在任务详情手动补充并重新生成。")
        limitations = combine_limitations(limitations)
        metrics["dimension_stats"] = dimension_stats
        metrics["ai_generation"] = {
            "ai_generated": True,
            "generator": "洞察台 InsightDeck",
            "template_id": self.definition.template_id,
            "generated_at": ctx.orchestrator._generated_at(),
            "disclaimer": "本报告由 AI 辅助生成，仅基于公开样本与已填写/已标注的公开工商信息，不构成法律评价、质量鉴定或录用建议。",
        }
        updated = result.model_copy(
            update={"summary": summary, "metrics": metrics, "limitations": limitations}
        )
        return await build_template_report_result(
            ctx,
            result=updated,
            findings=findings,
            tags=tags,
            extra_log={
                "dimensions": len(dimension_stats),
                "company_facts_status": facts_view.get("verification_status"),
            },
        )


__all__ = [
    "CompanyReputationStrategy",
    "CompanyReputationExtractionResult",
    "CompanyExtractionItem",
    "DIMENSION_META",
    "TENDENCY_LABELS",
]
