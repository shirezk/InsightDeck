"""faq（FAQ 与购前问题库）模板策略：真实问题过滤 + LLM 抽取 + 证据校验 + 意图归并与降级。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.prompts import FAQ_SCHEMA_SUMMARY, build_faq_extract_messages
from ...models import (
    CorpusTag,
    Evidence,
    TemplateItem,
    TemplateResult,
    TemplateSection,
)
from ..analyze import AnalysisFailed, AnalysisOutcome
from ..corpus import build_corpus, normalize_for_match
from ..template_support import (
    EvidenceIndex,
    check_thresholds,
    platform_distribution,
    validate_evidence,
)
from .base import TemplateReportResult, TemplateRunContext, TemplateStrategy
from .common import (
    as_str_list,
    build_template_report_result,
    dedupe_evidence,
    findings_from_template_result,
    recall_template_state,
    remember_template_state,
    result_from_findings,
    run_chunk_extraction,
    sample_metrics,
    stable_key,
)

FAQ_TYPES = ("pre_purchase", "usage", "after_sales", "objections")

FAQ_TYPE_LABELS = {
    "pre_purchase": "购前问题",
    "usage": "使用问题",
    "after_sales": "售后问题",
    "objections": "主要异议",
}

FAQ_TYPE_ALIASES = {
    "pre_purchase": "pre_purchase",
    "pre-purchase": "pre_purchase",
    "购前": "pre_purchase",
    "购前问题": "pre_purchase",
    "购买前": "pre_purchase",
    "usage": "usage",
    "使用": "usage",
    "使用问题": "usage",
    "after_sales": "after_sales",
    "after-sales": "after_sales",
    "售后": "after_sales",
    "售后问题": "after_sales",
    "objections": "objections",
    "objection": "objections",
    "异议": "objections",
    "主要异议": "objections",
    "反对意见": "objections",
}

OFFICIAL_CAUTION = "涉及保修、退货等政策与流程以官方信息为准。"

QUESTION_WORDS = (
    "吗",
    "怎么",
    "怎样",
    "如何",
    "为什么",
    "为啥",
    "哪款",
    "哪个",
    "哪种",
    "哪里",
    "哪家",
    "多少钱",
    "多久",
    "多大",
    "多长",
    "多少",
    "是不是",
    "有没有",
    "能不能",
    "可不可以",
    "会不会",
    "要不要",
    "值不值得",
    "值不值",
    "值得买吗",
    "请问",
    "求问",
    "想问",
    "想问一下",
    "问一下",
    "想知道",
    "谁知道",
    "有人知道",
    "有没有人",
    "求助",
    "纠结",
    "适不适合",
    "适合谁",
    "适合吗",
    "好用吗",
    "好用不",
    "难用吗",
    "难吗",
    "麻烦吗",
    "靠谱吗",
    "有用吗",
    "有效吗",
    "好吗",
    "行不行",
    "对不对",
    "怎么样",
    "有什么区别",
    "有什么不同",
    "有什么差别",
    "区别大吗",
    "还是买",
    "怎么选",
    "怎么挑",
    "怎么买",
    "怎么用",
    "怎么安装",
    "怎么清洁",
)

POLICY_KEYWORDS = (
    "保修",
    "质保",
    "退货",
    "退款",
    "换货",
    "退换",
    "售后",
    "维修",
    "发票",
    "客服",
    "三包",
    "运费险",
    "返修",
    "赔偿",
)

QUESTION_STOP_PHRASES = (
    "有没有人",
    "有人知道",
    "谁知道",
    "值不值得",
    "值得买吗",
    "有什么区别",
    "有什么不同",
    "有什么差别",
    "可不可以",
    "是不是",
    "能不能",
    "会不会",
    "要不要",
    "请问",
    "求问",
    "想问",
    "问一下",
    "想知道",
    "怎么样",
    "怎么",
    "如何",
    "为什么",
    "为啥",
    "哪个好",
    "哪个",
    "哪款",
    "哪种",
    "哪里",
    "哪家",
    "多少钱",
    "多久",
    "多大",
    "多长",
    "多少",
    "什么",
    "这个",
    "这款",
    "那个",
    "那款",
    "适合",
    "推荐",
    "好用",
    "可以",
    "一下",
    "值得",
    "区别",
    "还是",
    "吗",
    "呢",
    "啊",
    "吧",
    "的",
    "了",
)

# (问题类型, 意图键, 意图名称, 关键词元组)；按顺序匹配，越具体越靠前
FAQ_INTENT_RULES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "after_sales",
        "退换货",
        "退换货",
        ("退货", "退换", "退款", "换货", "无理由", "退掉", "能退"),
    ),
    (
        "after_sales",
        "保修与维修",
        "保修与维修",
        ("保修", "质保", "维修", "坏了怎么办", "修理", "返修", "三包"),
    ),
    (
        "after_sales",
        "配件与补发",
        "配件与补发",
        ("配件", "补发", "缺件", "少件", "赠品", "耗材"),
    ),
    (
        "after_sales",
        "发票与客服",
        "发票与客服",
        ("发票", "开票", "客服", "投诉", "联系不上"),
    ),
    (
        "usage",
        "安装与上手",
        "安装与上手",
        ("安装", "组装", "上手", "难装", "教程"),
    ),
    (
        "usage",
        "清洁与保养",
        "清洁与保养",
        ("清洁", "清洗", "清理", "怎么洗", "保养", "维护", "拆卸"),
    ),
    (
        "usage",
        "兼容与适配",
        "兼容与适配",
        ("兼容", "适配", "连接", "通用", "接口", "系统"),
    ),
    (
        "usage",
        "耗材与续航",
        "耗材与续航",
        ("滤芯", "更换", "电池", "续航", "充电", "耗电"),
    ),
    (
        "usage",
        "使用方法与功能",
        "使用方法与功能",
        ("怎么用", "用法", "操作", "功能", "档位", "模式", "说明书"),
    ),
    (
        "objections",
        "价格与性价比异议",
        "价格与性价比异议",
        ("智商税", "不值", "太贵", "偏贵", "性价比低", "降价", "坑"),
    ),
    (
        "objections",
        "效果与宣传异议",
        "效果与宣传异议",
        ("虚假", "夸大", "宣传", "照骗", "货不对板", "真的有用", "是不是真的", "实测"),
    ),
    (
        "objections",
        "质量与耐用异议",
        "质量与耐用异议",
        ("耐用", "寿命", "容易坏", "质量", "做工", "掉漆", "开线", "耐久", "用多久"),
    ),
    (
        "objections",
        "使用体验与安全异议",
        "使用体验与安全异议",
        ("味道", "异味", "噪音", "声大", "副作用", "过敏", "安全", "危险", "刺激"),
    ),
    (
        "pre_purchase",
        "适用人群与场景",
        "适用人群与场景",
        (
            "适合",
            "适用",
            "小户型",
            "大户型",
            "租房",
            "新手",
            "送礼",
            "通勤",
            "久坐",
            "人群",
            "学生",
            "孕妇",
            "老人",
        ),
    ),
    (
        "pre_purchase",
        "尺寸与规格选择",
        "尺寸与规格选择",
        ("尺寸", "大小", "规格", "尺码", "容量", "型号", "怎么选", "怎么挑", "哪个好", "哪款好", "区别", "对比", "还是"),
    ),
    (
        "pre_purchase",
        "价格与购买渠道",
        "价格与购买渠道",
        ("价格", "多少钱", "预算", "贵", "便宜", "性价比", "划算", "值得", "值不值", "优惠", "哪里买", "在哪买", "渠道", "旗舰店"),
    ),
    (
        "pre_purchase",
        "外观与款式",
        "外观与款式",
        ("颜色", "外观", "款式", "配色", "好看吗", "颜值"),
    ),
    (
        "pre_purchase",
        "效果与实用性",
        "效果与实用性",
        ("效果", "好用", "实用", "有用", "好不好用", "推荐吗"),
    ),
)

_SENTENCE_SPLIT_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")


def _clean_text(value: Any, *, max_len: int = 120) -> str:
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    text = " ".join(str(value).strip().split())
    return text[:max_len]


def _evidence_raw(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return []


def canonical_question_type(value: Any, default: str = "pre_purchase") -> str:
    raw = _clean_text(value, max_len=40).lower()
    if not raw:
        return default
    if raw in FAQ_TYPE_ALIASES:
        return FAQ_TYPE_ALIASES[raw]
    for alias, canonical in FAQ_TYPE_ALIASES.items():
        if alias and alias in raw:
            return canonical
    return default


def _looks_like_question(text: str) -> bool:
    cleaned = _clean_text(text, max_len=240)
    if not cleaned:
        return False
    if "?" in cleaned or "？" in cleaned:
        return True
    norm = normalize_for_match(cleaned)
    return any(normalize_for_match(word) in norm for word in QUESTION_WORDS)


def _is_policy_question(text: str) -> bool:
    norm = normalize_for_match(text)
    return any(word in norm for word in POLICY_KEYWORDS)


def _question_content_bigrams(question: str) -> set[str]:
    norm = normalize_for_match(question)
    norm = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", norm)
    for phrase in QUESTION_STOP_PHRASES:
        norm = norm.replace(phrase, "")
    if len(norm) < 2:
        return set()
    return {norm[index:index + 2] for index in range(len(norm) - 1)}


def _question_grounded(question: str, source_texts: list[str]) -> bool:
    """问题需与证据原文有实质内容重叠，避免把陈述句改写成原文没有的问题。"""
    norm_q = normalize_for_match(question)
    source_norms = [normalize_for_match(text) for text in source_texts if text]
    if not source_norms:
        return False
    if norm_q and any(norm_q in source for source in source_norms):
        return True
    bigrams = _question_content_bigrams(question)
    if not bigrams:
        return False
    combined = " ".join(source_norms)
    overlap = sum(1 for gram in bigrams if gram in combined)
    if overlap <= 0:
        return False
    return overlap >= 2 or overlap / len(bigrams) >= 0.34


def _answer_point_grounded(point: str, source_texts: list[str]) -> bool:
    """回答要点只能来自证据原文：数字必须出现在原文，内容需有足够重叠。"""
    text = _clean_text(point, max_len=200)
    if not text:
        return False
    source_norms = [normalize_for_match(source) for source in source_texts if source]
    if not source_norms:
        return False
    point_norm = normalize_for_match(text)
    combined = " ".join(source_norms)
    # 原文没有出现的政策/官方口径措辞不得写入回答要点
    for phrase in ("官方", "政策", "规定", "条例", "三包", "承诺"):
        if phrase in text and phrase not in combined:
            return False
    if point_norm and any(point_norm in source for source in source_norms):
        return True
    for number in re.findall(r"\d+(?:\.\d+)?", text):
        if number not in combined:
            return False
    grams = _question_content_bigrams(text)
    if not grams:
        return any(gram in combined for gram in re.findall(r"[0-9a-z]{2,}", point_norm))
    overlap = sum(1 for gram in grams if gram in combined)
    if overlap <= 0:
        return False
    return overlap >= 2 or overlap / len(grams) >= 0.34


def _caution_allowed(caution: str, source_texts: list[str]) -> bool:
    text = _clean_text(caution, max_len=160)
    if not text:
        return False
    source_norms = " ".join(normalize_for_match(source) for source in source_texts if source)
    for number in re.findall(r"\d+(?:\.\d+)?", text):
        if number not in source_norms:
            return False
    if "以官方信息为准" not in text:
        for phrase in ("官方", "政策", "规定"):
            if phrase in text and phrase not in source_norms:
                return False
    return True


def classify_question(
    question: str, hint_type: str = ""
) -> tuple[str, str, str]:
    """按关键词意图归并问题；无法命中时退回问题类型与归一化问题文本。"""
    text = _clean_text(question, max_len=160)
    norm = normalize_for_match(text)
    for qtype, intent_key, intent_label, keywords in FAQ_INTENT_RULES:
        if any(normalize_for_match(keyword) in norm for keyword in keywords):
            return qtype, f"{qtype}:{intent_key}", intent_label
    qtype = canonical_question_type(hint_type, default="pre_purchase")
    compact = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", norm)
    return qtype, f"{qtype}:text:{compact[:40] or 'unknown'}", text[:40] or "未分类问题"


def _split_segments(text: str) -> list[str]:
    segments: list[str] = []
    for match in _SENTENCE_SPLIT_RE.finditer(text or ""):
        segment = match.group(0).strip()
        if segment:
            segments.append(segment)
    if not segments and (text or "").strip():
        segments.append(str(text).strip())
    return segments


class FaqItemSchema(BaseModel):
    """单条问题抽取结构（宽容解析，结构异常或证据无效的单条会被丢弃）。"""

    model_config = ConfigDict(extra="ignore")

    question_type: Any = ""
    question: Any = ""
    answer_points: Any = None
    cautions: Any = None
    evidence: Any = None


class FaqExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    items: list[Any] = Field(default_factory=list)


class FaqStrategy(TemplateStrategy):
    template_id = "faq"

    section_order = (
        ("pre_purchase", "购前问题"),
        ("usage", "使用问题"),
        ("after_sales", "售后问题"),
        ("objections", "主要异议"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        product = _clean_text(ctx.params.get("product"), max_len=40)
        topics = as_str_list(ctx.params.get("topics"), max_items=8, max_length=30)
        product_label = product or _clean_text(getattr(ctx.request, "keyword", ""), max_len=40)

        corpus = build_corpus(
            ctx.notes,
            ctx.comments,
            chunk_token_budget=ctx.settings.llm.chunk_token_budget,
            max_chunks=ctx.settings.llm.max_extract_chunks,
            max_note_chars=ctx.settings.llm.max_note_chars,
            max_comments_per_note=ctx.settings.llm.corpus_max_comments_per_note,
        )
        if not corpus.chunks:
            raise AnalysisFailed("没有可用于分析的匿名语料")

        thresholds = dict(ctx.definition.thresholds or {})
        samples = sample_metrics(ctx)
        check = check_thresholds(
            thresholds, {"notes": samples["notes"], "comments": samples["comments"]}
        )
        threshold_met = bool(check.met)
        min_evidence = int(thresholds.get("min_evidence_per_item", 2) or 2)
        index = EvidenceIndex.from_corpus(ctx.notes, ctx.comments)

        entries: list[dict[str, Any]] = []
        invalid_evidence_count = 0
        dropped_items = 0
        raw_evidence_total = 0

        def consume_items(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = FaqItemSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_items += 1
                    continue
                ev_raw = _evidence_raw(item.evidence)
                validation = validate_evidence(ev_raw, index)
                raw_evidence_total += validation.total
                invalid_evidence_count += validation.invalid_count
                if not validation.kept:
                    dropped_items += 1
                    continue
                question = _clean_text(item.question, max_len=120)
                if len(normalize_for_match(question)) < 2:
                    dropped_items += 1
                    continue
                source_texts = [
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in validation.kept
                ]
                combined_source = " ".join(source_texts)
                # 只收录原文真实疑问：原文需有提问表达，且问题与原文有内容重叠
                if not _looks_like_question(question):
                    dropped_items += 1
                    continue
                if not _looks_like_question(combined_source):
                    dropped_items += 1
                    continue
                if not _question_grounded(question, source_texts):
                    dropped_items += 1
                    continue
                hint_type = canonical_question_type(item.question_type, default="")
                qtype, intent_key, intent_label = classify_question(
                    question, hint_type or "pre_purchase"
                )
                answer_points = [
                    point
                    for point in as_str_list(item.answer_points, max_items=6, max_length=120)
                    if _answer_point_grounded(point, source_texts)
                ]
                cautions = [
                    caution
                    for caution in as_str_list(item.cautions, max_items=5, max_length=120)
                    if _caution_allowed(caution, source_texts)
                ]
                entries.append(
                    {
                        "question": question,
                        "question_type": qtype,
                        "intent_key": intent_key,
                        "intent_label": intent_label,
                        "answer_points": answer_points,
                        "cautions": cautions,
                        "evidence": validation.kept,
                        "valid_count": len(validation.kept),
                        "raw_total": validation.total,
                        "source": "llm",
                    }
                )

        extraction = await run_chunk_extraction(
            ctx,
            progress_label="FAQ 抽取",
            chunks=corpus.chunks,
            build_messages=lambda chunk: build_faq_extract_messages(
                ctx.request.keyword,
                chunk.chunk_id,
                chunk.text,
                product,
                topics,
            ),
            model_cls=FaqExtractionResult,
            schema_summary=FAQ_SCHEMA_SUMMARY,
            on_parsed=lambda parsed: consume_items(parsed.items),
        )
        llm_degraded = extraction.llm_degraded
        fallback_used = extraction.fallback_used
        failed_chunks = extraction.failed_chunks
        successful_chunks = extraction.successful_chunks
        budget_truncated = extraction.budget_truncated
        last_error = extraction.last_error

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
            fallback_entries = self._deterministic_entries(index)
            fallback_entry_count = len(fallback_entries)
            entries.extend(fallback_entries)

        evidence_all_invalid = (
            not entries
            and invalid_evidence_count > 0
            and not fallback_used
            and bool(raw_evidence_total)
        )
        if evidence_all_invalid:
            llm_degraded = True

        ctx.emit("analyze", "FAQ 问题意图归并、证据校验与回答要点整理", 84)
        result, tags = self._aggregate(
            ctx,
            entries=entries,
            index=index,
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            missing=check.missing,
            min_evidence=min_evidence,
            product=product,
            product_label=product_label,
            topics=topics,
            invalid_evidence_count=invalid_evidence_count,
            dropped_items=dropped_items,
            raw_evidence_total=raw_evidence_total,
            llm_degraded=llm_degraded,
            fallback_used=fallback_used,
            failed_chunks=failed_chunks,
            successful_chunks=successful_chunks,
            budget_truncated=budget_truncated,
            corpus_truncated=corpus.truncated,
            last_error=last_error,
            fallback_entry_count=fallback_entry_count,
            evidence_all_invalid=evidence_all_invalid,
        )

        findings = findings_from_template_result(result)
        remember_template_state(ctx, result=result, findings=findings, tags=tags)
        ctx.emit("analyze", f"完成：{len(findings)} 条问题发现", 92)
        return AnalysisOutcome(
            findings=findings,
            tags=tags,
            template_result=result,
            models_used=extraction.models_used,
            calls=extraction.calls,
            prompt_tokens=extraction.prompt_tokens,
            completion_tokens=extraction.completion_tokens,
            fallback_used=fallback_used or extraction.fallback_model_used,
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
    def _deterministic_entries(index: EvidenceIndex) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, str]] = set()
        for (item_type, platform, item_id), text in index.entries.items():
            if not text:
                continue
            segments = _split_segments(text)
            for segment in segments[:6]:
                question = _clean_text(segment, max_len=120)
                if len(normalize_for_match(question)) < 2:
                    continue
                if not _looks_like_question(question):
                    continue
                qtype, intent_key, intent_label = classify_question(question)
                dedupe_key = (item_type, platform, item_id, intent_key)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                quote = segment[:200]
                if len(normalize_for_match(quote)) < 2:
                    continue
                other_segments = [
                    other
                    for other in segments
                    if other != segment and not _looks_like_question(other)
                ]
                answer_points: list[str] = []
                if other_segments:
                    answer_points = [_clean_text(other_segments[0], max_len=100)]
                entries.append(
                    {
                        "question": question,
                        "question_type": qtype,
                        "intent_key": intent_key,
                        "intent_label": intent_label,
                        "answer_points": answer_points,
                        "cautions": [],
                        "evidence": [
                            Evidence(
                                type=item_type,  # type: ignore[arg-type]
                                id=item_id,
                                platform=platform,
                                quote=quote,
                            )
                        ],
                        "valid_count": 1,
                        "raw_total": 1,
                        "source": "rule",
                    }
                )
        return entries

    # ---------- 确定性聚合 ----------

    def _aggregate(
        self,
        ctx: TemplateRunContext,
        *,
        entries: list[dict[str, Any]],
        index: EvidenceIndex,
        samples: dict[str, Any],
        thresholds: dict[str, Any],
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        product: str,
        product_label: str,
        topics: list[str],
        invalid_evidence_count: int,
        dropped_items: int,
        raw_evidence_total: int,
        llm_degraded: bool,
        fallback_used: bool,
        failed_chunks: int,
        successful_chunks: int,
        budget_truncated: bool,
        corpus_truncated: bool,
        last_error: str,
        fallback_entry_count: int,
        evidence_all_invalid: bool,
    ) -> tuple[TemplateResult, list[CorpusTag]]:
        total_platforms = samples["total_platforms"]
        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            grouped.setdefault(entry["intent_key"], []).append(entry)

        items_by_type: dict[str, list[TemplateItem]] = {
            qtype: [] for qtype in FAQ_TYPES
        }
        policy_question_count = 0
        observation_count = 0

        for entries_group in grouped.values():
            evidence = dedupe_evidence(
                ev for entry in entries_group for ev in entry["evidence"]
            )
            if not evidence:
                continue
            independent = len(evidence)
            type_counts: dict[str, int] = {}
            variant_counts: dict[str, list[Any]] = {}
            for position, entry in enumerate(entries_group):
                qtype = canonical_question_type(
                    entry.get("question_type"), default="pre_purchase"
                )
                type_counts[qtype] = type_counts.get(qtype, 0) + 1
                question_text = _clean_text(entry.get("question"), max_len=120)
                norm = normalize_for_match(question_text)
                if not norm:
                    continue
                slot = variant_counts.get(norm)
                if slot is None:
                    variant_counts[norm] = [question_text, 1, position]
                else:
                    slot[1] += 1
            qtype = max(
                type_counts.items(), key=lambda pair: (pair[1], -FAQ_TYPES.index(pair[0]))
            )[0]
            qtype = qtype if qtype in FAQ_TYPE_LABELS else "pre_purchase"
            if variant_counts:
                representative = max(
                    variant_counts.values(), key=lambda slot: (slot[1], -slot[2])
                )[0]
            else:
                representative = _clean_text(entries_group[0].get("question"), max_len=120)
            variants = [slot[0] for slot in variant_counts.values()][:5]
            intent_label = _clean_text(entries_group[0].get("intent_label"), max_len=40)
            if not intent_label:
                intent_label = representative[:40]

            answer_points: list[str] = []
            for entry in entries_group:
                for point in entry.get("answer_points") or []:
                    text = _clean_text(point, max_len=120)
                    if text and text not in answer_points:
                        answer_points.append(text)
            if not answer_points:
                first_quote = _clean_text(evidence[0].quote, max_len=80)
                answer_points = [
                    f"样本原文：{first_quote}（暂未出现明确回答经验）"
                ]
            answer_points = answer_points[:5]

            cautions: list[str] = []
            for entry in entries_group:
                for caution in entry.get("cautions") or []:
                    text = _clean_text(caution, max_len=120)
                    if text and text not in cautions:
                        cautions.append(text)
            is_policy = qtype == "after_sales" or any(
                _is_policy_question(question_text) for question_text in variants
            ) or _is_policy_question(representative)
            if is_policy:
                if not any("以官方信息为准" in caution for caution in cautions):
                    cautions.append(OFFICIAL_CAUTION)
                policy_question_count += 1
            cautions = cautions[:5]

            platforms = platform_distribution(evidence)
            tier = (
                "main"
                if threshold_met and independent >= min_evidence
                else "observation"
            )
            in_main = tier == "main"
            if not in_main:
                observation_count += 1
            tier_label = "主问题库" if in_main else "样本观察"
            type_label = FAQ_TYPE_LABELS[qtype]
            summary = (
                f"{type_label}：{len(variants)} 种问法、{independent} 条独立样本提及；"
                f"回答要点：{answer_points[0][:60]}"
            )
            if not in_main:
                reason = (
                    "样本量未达门槛"
                    if not threshold_met
                    else f"独立样本不足 {min_evidence} 条"
                )
                summary += f"（样本观察：{reason}）"
            if is_policy:
                summary += "。涉及政策与流程的信息以官方信息为准"
            payload = {
                "question": representative,
                "question_variants": variants,
                "question_type": qtype,
                "question_type_label": type_label,
                "intent": intent_label,
                "intent_key": entries_group[0].get("intent_key"),
                "occurrence_count": independent,
                "independent_evidence_count": independent,
                "entry_count": len(entries_group),
                "representative_quote": evidence[0].quote,
                "answer_points": answer_points,
                "cautions": cautions,
                "policy_official_note": OFFICIAL_CAUTION if is_policy else "",
                "official_info_disclaimer": is_policy,
                "source_grounded": True,
                "platform_distribution": platforms,
                "tier": tier,
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "product": product,
                "topics": list(topics),
                "tags": [tier_label, type_label],
            }
            item_key = stable_key(
                "faq", qtype, entries_group[0].get("intent_key") or representative
            )
            items_by_type.setdefault(qtype, []).append(
                TemplateItem(
                    item_key=item_key,
                    item_type="question",
                    title=representative,
                    summary=summary,
                    entity=product,
                    category=type_label,
                    frequency=independent,
                    payload=payload,
                    evidence=evidence[:20],
                    tags=[tier_label, type_label],
                )
            )

        total_items = 0
        main_count = 0
        section_counts: dict[str, int] = {}
        sections: list[TemplateSection] = []
        for key, title in self.section_order:
            items = sorted(
                items_by_type.get(key, []),
                key=lambda item: (
                    0 if item.payload.get("in_main_rank") else 1,
                    -int(item.frequency or 0),
                    item.title.casefold(),
                ),
            )
            total_items += len(items)
            main_count += sum(1 for item in items if item.payload.get("in_main_rank"))
            section_counts[key] = len(items)
            sections.append(TemplateSection(key=key, title=title, items=items))

        no_questions = total_items == 0
        policy_official_note = "以官方信息为准"
        metrics: dict[str, Any] = {
            "notes": samples["notes"],
            "comments": samples["comments"],
            "platforms": samples["platforms"],
            "total_platforms": total_platforms,
            "product": product,
            "product_label": product_label,
            "topics": list(topics),
            "threshold_met": threshold_met,
            "missing_thresholds": list(missing or []),
            "min_evidence_per_item": min_evidence,
            "question_count": total_items,
            "main_question_count": main_count,
            "observation_count": observation_count,
            "section_counts": section_counts,
            "type_counts": {
                qtype: section_counts.get(qtype, 0) for qtype in FAQ_TYPES
            },
            "no_questions": no_questions,
            "policy_question_count": policy_question_count,
            "policy_official_note": policy_official_note,
            "invalid_evidence_count": invalid_evidence_count,
            "dropped_items": dropped_items,
            "raw_evidence_count": raw_evidence_total,
            "evidence_all_invalid": evidence_all_invalid,
            "llm_degraded": llm_degraded,
            "fallback_used": fallback_used,
            "fallback_entry_count": fallback_entry_count,
            "failed_chunks": failed_chunks,
            "successful_chunks": successful_chunks,
            "budget_truncated": budget_truncated,
            "corpus_truncated": corpus_truncated,
            "last_error": last_error[:160],
        }
        summary = self._summary_text(
            metrics=metrics,
            threshold_met=threshold_met,
            min_evidence=min_evidence,
            items=[item for section in sections for item in section.items],
        )
        limitations = self._build_limitations(
            threshold_met=threshold_met,
            missing=missing,
            min_evidence=min_evidence,
            observation_count=observation_count,
            no_questions=no_questions,
            invalid_evidence_count=invalid_evidence_count,
            evidence_all_invalid=evidence_all_invalid,
            fallback_used=fallback_used,
            llm_degraded=llm_degraded,
            failed_chunks=failed_chunks,
            last_error=last_error,
            comments=samples["comments"],
            thresholds=thresholds,
        )
        result = TemplateResult(
            template_id=self.definition.template_id,
            version=self.definition.version,
            summary=summary,
            sections=sections,
            metrics=metrics,
            limitations=limitations,
        )
        tags = self._build_tags(
            result,
            index=index,
            product_label=product_label,
            topics=topics,
        )
        return result, tags

    @staticmethod
    def _summary_text(
        *,
        metrics: dict[str, Any],
        threshold_met: bool,
        min_evidence: int,
        items: list[TemplateItem],
    ) -> str:
        notes = metrics["notes"]
        comments = metrics["comments"]
        if metrics.get("evidence_all_invalid"):
            return (
                "模型抽取的 FAQ 条目均未通过证据校验，已全部剔除，本次未形成问题库结论；"
                f"共分析 {notes} 篇笔记与 {comments} 条有效评论，建议补充样本或重试。"
            )
        if not threshold_met:
            titles = "、".join(item.title[:30] for item in items[:3])
            prefix = (
                "有效评论数未达 FAQ 门槛，以下仅作样本观察"
                + (f"：{titles}" if titles else "")
                + f"；共分析 {notes} 篇笔记与 {comments} 条有效评论，不形成主问题库。"
            )
            if not items:
                prefix += "当前样本未发现原文明确提出的问题或疑问。"
            return prefix
        if not items:
            return (
                "当前样本未发现原文明确提出的问题或疑问；"
                f"共分析 {notes} 篇笔记与 {comments} 条有效评论，结论仅代表本次公开样本。"
            )
        main_items = [item for item in items if item.payload.get("in_main_rank")]
        if main_items:
            parts = "、".join(
                f"{item.title[:32]}（{item.frequency} 条独立样本）" for item in main_items[:3]
            )
            text = f"样本中高频问题集中在：{parts}。"
            if metrics.get("observation_count"):
                text += (
                    f"另有 {metrics['observation_count']} 个问题独立样本不足或样本未达门槛，"
                    "列入样本观察。"
                )
            if metrics.get("policy_question_count"):
                text += "涉及保修、退货等政策与流程的信息以官方信息为准。"
            text += (
                f"结论基于 {notes} 篇笔记与 {comments} 条有效评论，仅代表本次公开样本。"
            )
            return text
        titles = "、".join(item.title[:30] for item in items[:3])
        text = (
            f"当前样本中的问题均未达到 {min_evidence} 条独立样本，列入样本观察（{titles}）；"
            f"共分析 {notes} 篇笔记与 {comments} 条有效评论。"
        )
        if metrics.get("policy_question_count"):
            text += "涉及保修、退货等政策与流程的信息以官方信息为准。"
        return text

    @staticmethod
    def _build_limitations(
        *,
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        observation_count: int,
        no_questions: bool,
        invalid_evidence_count: int,
        evidence_all_invalid: bool,
        fallback_used: bool,
        llm_degraded: bool,
        failed_chunks: int,
        last_error: str,
        comments: int,
        thresholds: dict[str, Any],
    ) -> list[str]:
        limits: list[str] = []
        for item in missing or []:
            message = str(item.get("message") or "")
            if message:
                limits.append(message)
        if evidence_all_invalid:
            limits.append("模型抽取的问题条目均未通过证据校验，已被全部剔除，本次结论不完整。")
        if invalid_evidence_count:
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {invalid_evidence_count} 条，相关条目不纳入问题库。"
            )
        if observation_count:
            limits.append(
                f"独立样本不足 {min_evidence} 条或样本量未达门槛的问题列入样本观察，不作为主问题库结论。"
            )
        if no_questions and not evidence_all_invalid:
            limits.append(
                "当前样本未发现原文明确提出的问题或疑问，可能受评论量或内容类型限制。"
            )
        min_comments = int(thresholds.get("min_comments", 10) or 0)
        if min_comments and comments < min_comments:
            limits.append(
                f"当前有效评论 {comments} 条，低于 FAQ 建议的 {min_comments} 条，可能遗漏评论区高频疑问。"
            )
        if fallback_used:
            reason = f"（{last_error}）" if last_error else ""
            limits.append(
                f"模型不可用或输出不可用，本次采用规则降级抽取{reason}，仅作观察参考，"
                "建议配置模型后重新分析。"
            )
        elif llm_degraded:
            detail = f"：{last_error}" if last_error else ""
            limits.append(
                f"部分语料块抽取失败或输出不合法（共 {failed_chunks} 块）{detail}，"
                "结论完整性可能受影响。"
            )
        if not threshold_met:
            limits.append("样本未达到 FAQ 门槛，结果仅作观察参考。")
        limits.append(
            "问题库仅收录原文中带有问号、疑问词或明确提问表达的提问与异议，未从陈述句中推断问题。"
        )
        limits.append(
            "回答要点仅归纳公开样本中的用户经验，不代表品牌官方政策；"
            "涉及保修、退货等事实信息请以官方信息为准。"
        )
        return list(dict.fromkeys(limits))

    @staticmethod
    def _build_tags(
        result: TemplateResult,
        *,
        index: EvidenceIndex,
        product_label: str,
        topics: list[str],
    ) -> list[CorpusTag]:
        tags: list[CorpusTag] = []
        seen: set[tuple[str, str, str, str, str, str]] = set()

        def add(ev: Evidence, tag_type: str, tag_value: str) -> None:
            value = str(tag_value or "").strip()
            if not value or not ev.id:
                return
            platform = (ev.platform or "xiaohongshu").strip().lower() or "xiaohongshu"
            key = (platform, ev.type, ev.id, result.template_id, tag_type, value)
            if key in seen:
                return
            seen.add(key)
            tags.append(
                CorpusTag(
                    platform=platform,
                    content_type=ev.type,
                    content_id=ev.id,
                    template_id=result.template_id,
                    tag_type=tag_type,
                    tag_value=value,
                )
            )

        topic_norms = [(topic, normalize_for_match(topic)) for topic in topics if topic]
        for section in result.sections:
            for item in section.items:
                payload = item.payload or {}
                type_label = str(
                    payload.get("question_type_label") or item.category or ""
                )
                intent_label = str(payload.get("intent") or "")
                question_text = str(payload.get("question") or item.title)
                for ev in item.evidence:
                    add(ev, "question_type", type_label)
                    if intent_label:
                        add(ev, "question_intent", intent_label)
                    if product_label:
                        add(ev, "product", product_label)
                    source = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    haystack = normalize_for_match(f"{question_text} {source}")
                    for topic, norm in topic_norms:
                        if norm and norm in haystack:
                            add(ev, "topic", topic)
        return tags

    async def build_report(self, ctx: TemplateRunContext) -> TemplateReportResult:
        state = recall_template_state(ctx, self.definition.template_id)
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
                raise AnalysisFailed("未找到可用的 FAQ 分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
            )
            result = result.model_copy(
                update={
                    "summary": "以下为样本内 FAQ 与购前问题观察结果，结论受样本量与评论覆盖限制，仅代表本次公开样本。",
                    "metrics": {
                        "threshold_met": True,
                        "llm_degraded": bool(ctx.task.get("llm_degraded")),
                    },
                }
            )
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成 FAQ 报告结构、问题分类与回答要点", 94
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={
                "questions": sum(
                    1 for section in result.sections for _item in section.items
                )
            },
        )


__all__ = [
    "FaqStrategy",
    "FaqExtractionResult",
    "FaqItemSchema",
    "FAQ_TYPES",
    "FAQ_TYPE_LABELS",
    "OFFICIAL_CAUTION",
    "canonical_question_type",
    "classify_question",
]
