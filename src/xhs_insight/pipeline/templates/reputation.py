"""reputation（品牌与单品口碑体检）模板策略：LLM 抽取 + 证据校验 + 正负主题聚合与降级。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.prompts import REPUTATION_SCHEMA_SUMMARY, build_reputation_extract_messages
from ...models import (
    CorpusTag,
    Evidence,
    TemplateItem,
    TemplateResult,
    TemplateSection,
    platform_label,
)
from ..analyze import AnalysisFailed, AnalysisOutcome
from ..corpus import build_corpus, normalize_for_match
from ..template_support import (
    THRESHOLD_LABELS,
    EvidenceIndex,
    platform_coverage,
    platform_distribution,
    validate_evidence,
)
from .base import TemplateReportResult, TemplateRunContext, TemplateStrategy
from .common import (
    as_str_list,
    build_template_report_result,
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

REPUTATION_DIMENSIONS = (
    "品质",
    "价格感知",
    "外观",
    "体验",
    "客服与售后",
    "物流",
    "营销真实感",
    "复购或推荐意愿",
    "争议话题",
)

DIMENSION_ALIASES = {
    "品质": "品质",
    "质量": "品质",
    "做工": "品质",
    "材质": "品质",
    "用料": "品质",
    "耐用": "品质",
    "耐用性": "品质",
    "品控": "品质",
    "质量与耐用": "品质",
    "价格感知": "价格感知",
    "价格": "价格感知",
    "性价比": "价格感知",
    "定价": "价格感知",
    "价位": "价格感知",
    "外观": "外观",
    "颜值": "外观",
    "外观设计": "外观",
    "设计": "外观",
    "配色": "外观",
    "体验": "体验",
    "使用体验": "体验",
    "舒适度": "体验",
    "性能": "体验",
    "效果": "体验",
    "功能": "体验",
    "易用性": "体验",
    "客服与售后": "客服与售后",
    "售后": "客服与售后",
    "客服": "客服与售后",
    "售后服务": "客服与售后",
    "退换货": "客服与售后",
    "保修": "客服与售后",
    "服务": "客服与售后",
    "物流": "物流",
    "快递": "物流",
    "配送": "物流",
    "发货": "物流",
    "营销真实感": "营销真实感",
    "营销": "营销真实感",
    "宣传": "营销真实感",
    "真实感": "营销真实感",
    "广告": "营销真实感",
    "种草": "营销真实感",
    "复购或推荐意愿": "复购或推荐意愿",
    "复购": "复购或推荐意愿",
    "推荐意愿": "复购或推荐意愿",
    "回购": "复购或推荐意愿",
    "推荐": "复购或推荐意愿",
    "购买意愿": "复购或推荐意愿",
    "争议话题": "争议话题",
    "争议": "争议话题",
    "争议点": "争议话题",
    "分歧": "争议话题",
}

_DIM_ALIAS_MAP = {
    normalize_for_match(key): value for key, value in DIMENSION_ALIASES.items()
}

SENTIMENT_ALIASES = {
    "positive": "positive",
    "正向": "positive",
    "正面": "positive",
    "好评": "positive",
    "negative": "negative",
    "负向": "negative",
    "负面": "negative",
    "差评": "negative",
    "neutral": "neutral",
    "中性": "neutral",
    "无明显倾向": "neutral",
    "mixed": "mixed",
    "争议": "mixed",
    "有争议": "mixed",
    "正负混合": "mixed",
}

SENTIMENT_LABELS = {
    "positive": "正向",
    "negative": "负向",
    "neutral": "中性",
    "mixed": "争议",
}

TENDENCY_LABELS = {
    "positive": "偏正向",
    "negative": "偏负向",
    "neutral": "中性观察",
    "controversy": "存在争议",
}

POSITIVE_WORDS = (
    "不错",
    "满意",
    "推荐",
    "值得",
    "好用",
    "舒服",
    "舒适",
    "结实",
    "扎实",
    "方便",
    "喜欢",
    "惊喜",
    "回购",
    "没问题",
    "很稳",
    "好看",
    "漂亮",
    "便宜",
    "划算",
    "给力",
    "优秀",
    "耐用",
    "贴心",
    "及时",
    "清楚",
    "很快",
    "迅速",
    "省心",
    "实用",
    "干净",
    "高级",
    "精致",
    "轻松",
    "简单",
)

NEGATIVE_WORDS = (
    "不好",
    "太差",
    "很差",
    "差评",
    "失望",
    "后悔",
    "坑",
    "难用",
    "麻烦",
    "太贵",
    "偏贵",
    "贵",
    "不值",
    "难受",
    "坏了",
    "噪音",
    "刺鼻",
    "退货",
    "投诉",
    "推诿",
    "粗糙",
    "敷衍",
    "很慢",
    "太慢",
    "破损",
    "虚假",
    "夸大",
    "不符",
    "照骗",
    "塌陷",
    "掉漆",
    "开裂",
    "异味",
    "瑕疵",
    "难装",
    "复杂",
    "费劲",
    "缺点",
    "风险",
    "不推荐",
    "踩雷",
    "避雷",
    "鸡肋",
    "智商税",
    "货不对板",
    "偷工减料",
    "松动",
)

NEGATION_WORDS = ("没有", "没", "不", "无", "未", "别", "并非", "不会")

FALLBACK_DIMENSION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "品质": (
        "质量",
        "做工",
        "材质",
        "用料",
        "结实",
        "耐用",
        "瑕疵",
        "粗糙",
        "坏了",
        "掉漆",
        "开线",
        "断裂",
        "塌陷",
        "异味",
        "刺鼻",
    ),
    "价格感知": (
        "价格",
        "贵",
        "便宜",
        "性价比",
        "划算",
        "预算",
        "到手",
        "值不值",
        "值得",
        "不值",
        "块钱",
    ),
    "外观": ("外观", "好看", "颜值", "颜色", "设计", "丑", "配色", "质感"),
    "体验": (
        "体验",
        "好用",
        "难用",
        "舒服",
        "舒适",
        "方便",
        "麻烦",
        "坐感",
        "效果",
        "性能",
        "顺手",
        "噪音",
        "安装",
    ),
    "客服与售后": ("客服", "售后", "退货", "退款", "换货", "保修", "维修", "推诿", "回复", "态度"),
    "物流": ("物流", "快递", "发货", "包装", "破损", "到货", "配送", "压坏", "少件"),
    "营销真实感": (
        "宣传",
        "种草",
        "广告",
        "营销",
        "虚假",
        "夸大",
        "不符",
        "照骗",
        "货不对板",
        "实拍",
        "滤镜",
    ),
    "复购或推荐意愿": ("推荐", "回购", "复购", "会再买", "安利", "值得买", "还买", "继续买"),
    "争议话题": ("争议", "两极", "褒贬不一", "分歧", "有人说", "但也有人"),
}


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


def canonical_dimension(value: Any, topic: Any = "") -> str:
    for raw in (value, topic):
        text = _clean_text(raw, max_len=40)
        if not text:
            continue
        if text in REPUTATION_DIMENSIONS:
            return text
        norm = normalize_for_match(text)
        if norm in _DIM_ALIAS_MAP:
            return _DIM_ALIAS_MAP[norm]
        for alias, canonical in _DIM_ALIAS_MAP.items():
            if alias and (alias in norm or norm in alias):
                return canonical
    raw = _clean_text(value or topic, max_len=40)
    if raw:
        for part in re.split(r"[、,，/|｜]", raw):
            part_norm = normalize_for_match(part)
            if part_norm in _DIM_ALIAS_MAP:
                return _DIM_ALIAS_MAP[part_norm]
        return raw[:20]
    return "体验"


def canonical_sentiment(value: Any) -> str:
    raw = _clean_text(value, max_len=20).lower()
    if not raw:
        return "neutral"
    if raw in SENTIMENT_ALIASES:
        return SENTIMENT_ALIASES[raw]
    for alias, canonical in SENTIMENT_ALIASES.items():
        if alias and alias in raw:
            return canonical
    return "neutral"


def _is_negated(text: str, position: int) -> bool:
    prefix = text[max(0, position - 4):position]
    return any(word in prefix for word in NEGATION_WORDS)


def _snippet(text: str, position: int, keyword_len: int, *, radius: int = 24) -> str:
    start = max(0, position - radius)
    end = min(len(text), position + keyword_len + radius)
    return text[start:end].strip()[:160]


def _brand_aliases(brand: str) -> tuple[str, list[str]]:
    """返回 (规范展示名, 别名原文列表)；支持“名称（别名）”与“名称/别名”写法。"""
    cleaned = str(brand or "").strip()
    if not cleaned:
        return "", []
    base = re.sub(r"[（(【\[].*?[）)】\]]", "", cleaned).strip()
    label = base or cleaned
    variants: list[str] = []
    for match in re.findall(r"[（(【\[](.*?)[）)】\]]", cleaned):
        text = re.sub(r"^(简称|又名|别名|也叫)[:：\s]*", "", match.strip()).strip()
        if text:
            variants.append(text)
    for part in re.split(r"[/|｜、]", cleaned):
        text = part.strip()
        if text and text not in (cleaned, label):
            variants.append(text)
    aliases: list[str] = []
    seen_norms = {normalize_for_match(label), normalize_for_match(cleaned)}
    for item in variants:
        norm = normalize_for_match(item)
        if not norm or norm in seen_norms:
            continue
        if normalize_for_match(label) in norm and len(norm) > len(normalize_for_match(label)):
            continue
        seen_norms.add(norm)
        aliases.append(item)
    return label, aliases


def _brand_metadata(brands: list[str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    meta: list[dict[str, Any]] = []
    alias_map: dict[str, str] = {}
    for brand in brands:
        label, aliases = _brand_aliases(brand)
        if not label:
            continue
        meta.append({"input": str(brand).strip(), "label": label, "aliases": aliases})
        for variant in (str(brand).strip(), label, *aliases):
            norm = normalize_for_match(variant)
            if norm:
                alias_map.setdefault(norm, label)
    return meta, alias_map


def _sorted_aliases(alias_map: dict[str, str]) -> list[tuple[str, str]]:
    return sorted(alias_map.items(), key=lambda pair: (-len(pair[0]), pair[0]))


def _brands_in_text(text: str, alias_map: dict[str, str]) -> list[str]:
    norm = normalize_for_match(text)
    if not norm:
        return []
    found: list[str] = []
    for alias, canonical in _sorted_aliases(alias_map):
        if alias and alias in norm and canonical not in found:
            found.append(canonical)
    return found


def _keyword_polarity(text: str, position: int, keyword: str) -> str:
    base_positive = keyword in POSITIVE_WORDS
    base_negative = keyword in NEGATIVE_WORDS
    negated = _is_negated(text, position)
    positive = 1 if base_positive else 0
    negative = 1 if base_negative else 0
    if negated:
        if base_positive and not base_negative:
            positive, negative = 0, 1
        elif base_negative and not base_positive:
            positive, negative = 1, 0
    window = text[max(0, position - 16):min(len(text), position + len(keyword) + 16)]
    for word in POSITIVE_WORDS:
        if word == keyword:
            continue
        idx = window.find(word)
        if idx >= 0 and not _is_negated(window, idx):
            positive += 1
    for word in NEGATIVE_WORDS:
        if word == keyword:
            continue
        idx = window.find(word)
        if idx >= 0 and not _is_negated(window, idx):
            negative += 1
    if positive > negative:
        return "positive"
    if negative > positive:
        return "negative"
    return "neutral"


class ReputationItemSchema(BaseModel):
    """单条口碑主题抽取结构（宽容解析，结构异常或证据无效的单条会被丢弃）。"""

    model_config = ConfigDict(extra="ignore")

    dimension: Any = ""
    topic: Any = ""
    sentiment: Any = ""
    objects: Any = None
    summary: Any = ""
    evidence: Any = None


class ReputationExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    items: list[Any] = Field(default_factory=list)


def _evidence_from_dict(raw: Any) -> Evidence | None:
    if isinstance(raw, Evidence):
        return raw
    if not isinstance(raw, dict):
        return None
    try:
        return Evidence.model_validate(raw)
    except Exception:  # noqa: BLE001
        return None


class ReputationStrategy(TemplateStrategy):
    template_id = "reputation"

    section_order = (
        ("summary_topics", "口碑概览"),
        ("positive_topics", "正向主题排行"),
        ("negative_topics", "负向主题排行"),
        ("controversies", "争议点"),
        ("platforms", "平台分布"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        brands = as_str_list(ctx.params.get("brands"), max_items=8, max_length=40)
        if not brands:
            raise AnalysisFailed("口碑体检至少需要填写 1 个品牌或产品名")
        requested_dimensions = as_str_list(
            ctx.params.get("dimensions"), max_items=9, max_length=20
        )
        period = _clean_text(ctx.params.get("period"), max_len=30)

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
        threshold_met, missing, notes_met, comments_met = self._check_thresholds(
            thresholds, samples
        )
        min_evidence = int(thresholds.get("min_evidence_per_item", 2) or 2)
        brand_meta, alias_map = _brand_metadata(brands)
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
                    item = ReputationItemSchema.model_validate(raw)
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
                source_norms = [
                    normalize_for_match(
                        index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    )
                    for ev in validation.kept
                ]
                combined_norm = " ".join(source_norms)
                dimension = canonical_dimension(item.dimension, item.topic)
                topic = _clean_text(item.topic, max_len=30) or dimension
                sentiment = canonical_sentiment(item.sentiment)
                objects: list[str] = []
                for obj in as_str_list(item.objects, max_items=8, max_length=40):
                    norm = normalize_for_match(obj)
                    if not norm or norm not in combined_norm:
                        continue
                    canonical = alias_map.get(norm, obj)
                    if canonical not in objects:
                        objects.append(canonical)
                for ev, source_norm in zip(validation.kept, source_norms):
                    for canonical in _brands_in_text(source_norm, alias_map):
                        if canonical not in objects:
                            objects.append(canonical)
                entries.append(
                    {
                        "dimension": dimension,
                        "topic": topic,
                        "sentiment": sentiment,
                        "objects": objects,
                        "summary": _clean_text(item.summary, max_len=160),
                        "evidence": validation.kept,
                        "valid_count": len(validation.kept),
                        "raw_total": validation.total,
                    }
                )

        extraction = await run_chunk_extraction(
            ctx,
            progress_label="口碑抽取",
            chunks=corpus.chunks,
            build_messages=lambda chunk: build_reputation_extract_messages(
                ctx.request.keyword,
                chunk.chunk_id,
                chunk.text,
                brands,
                requested_dimensions,
                period,
            ),
            model_cls=ReputationExtractionResult,
            schema_summary=REPUTATION_SCHEMA_SUMMARY,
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
            fallback_entries = self._deterministic_entries(index, alias_map)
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

        ctx.emit("analyze", "口碑主题聚合、正负样本归并与平台统计", 84)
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
            "evidence_all_invalid": evidence_all_invalid,
        }
        result, tags = self._aggregate(
            ctx,
            entries=entries,
            index=index,
            alias_map=alias_map,
            brand_meta=brand_meta,
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            missing=missing,
            min_evidence=min_evidence,
            requested_dimensions=requested_dimensions,
            period=period,
            stats=stats,
        )

        findings = findings_from_template_result(result)
        remember_template_state(ctx, result=result, findings=findings, tags=tags)
        ctx.emit("analyze", f"完成：{len(findings)} 条口碑发现", 92)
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

    # ---------- 门槛（笔记或评论任一满足） ----------

    @staticmethod
    def _check_thresholds(
        thresholds: dict[str, Any], samples: dict[str, Any]
    ) -> tuple[bool, list[dict[str, Any]], bool, bool]:
        min_notes = int(thresholds.get("min_notes", 0) or 0)
        min_comments = int(thresholds.get("min_comments", 0) or 0)
        notes_actual = int(samples.get("notes", 0) or 0)
        comments_actual = int(samples.get("comments", 0) or 0)
        notes_met = notes_actual >= min_notes
        comments_met = comments_actual >= min_comments
        met = notes_met or comments_met
        missing: list[dict[str, Any]] = []
        if not met:
            if not notes_met:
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
            if not comments_met:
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

    # ---------- 规则降级抽取 ----------

    @staticmethod
    def _deterministic_entries(
        index: EvidenceIndex, alias_map: dict[str, str]
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, str, str]] = set()
        for (item_type, platform, item_id), text in index.entries.items():
            if not text:
                continue
            brand_labels = _brands_in_text(text, alias_map)
            found_in_text = 0
            for dimension in REPUTATION_DIMENSIONS:
                keywords = FALLBACK_DIMENSION_KEYWORDS.get(dimension, ())
                matched_keyword = ""
                matched_pos = -1
                polarity = "neutral"
                for keyword in keywords:
                    position = text.find(keyword)
                    while position >= 0:
                        candidate = _keyword_polarity(text, position, keyword)
                        if candidate in ("positive", "negative"):
                            matched_keyword = keyword
                            matched_pos = position
                            polarity = candidate
                            break
                        position = text.find(keyword, position + len(keyword))
                    if matched_keyword:
                        break
                if not matched_keyword:
                    continue
                dedupe_key = (item_type, platform, item_id, dimension, polarity)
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
                entries.append(
                    {
                        "dimension": dimension,
                        "topic": dimension,
                        "sentiment": polarity,
                        "objects": list(brand_labels),
                        "summary": quote[:120],
                        "evidence": [evidence],
                        "valid_count": 1,
                        "raw_total": 1,
                    }
                )
                found_in_text += 1
                if found_in_text >= 4:
                    break
        return entries

    # ---------- 确定性聚合 ----------

    def _aggregate(
        self,
        ctx: TemplateRunContext,
        *,
        entries: list[dict[str, Any]],
        index: EvidenceIndex,
        alias_map: dict[str, str],
        brand_meta: list[dict[str, Any]],
        samples: dict[str, Any],
        thresholds: dict[str, Any],
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        requested_dimensions: list[str],
        period: str,
        stats: dict[str, Any],
    ) -> tuple[TemplateResult, list[CorpusTag]]:
        total_platforms = samples["total_platforms"]

        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            grouped.setdefault(entry["dimension"], []).append(entry)
        ordered_dimensions = [
            dim for dim in REPUTATION_DIMENSIONS if dim in grouped
        ] + [dim for dim in grouped if dim not in REPUTATION_DIMENSIONS]

        # 品牌匹配状态（按别名归并后的规范名称统计）
        brand_sources: dict[str, set[tuple[str, str, str]]] = {
            meta["label"]: set() for meta in brand_meta
        }
        for entry in entries:
            for ev in entry["evidence"]:
                text = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                for label in _brands_in_text(text, alias_map):
                    brand_sources.setdefault(label, set()).add((ev.type, ev.platform, ev.id))
        brand_status: dict[str, dict[str, Any]] = {}
        for meta in brand_meta:
            label = meta["label"]
            keys = brand_sources.get(label, set())
            brand_status[label] = {
                "label": label,
                "input": meta["input"],
                "aliases": list(meta["aliases"]),
                "matched_evidence": len(keys),
                "platforms": sorted({key[1] for key in keys}),
                "included": bool(keys),
            }
        missing_brands = [
            meta["input"]
            for meta in brand_meta
            if not brand_status.get(meta["label"], {}).get("included")
        ]
        alias_notes = [
            f"{meta['label']}（别名：{'、'.join(meta['aliases'])}）"
            for meta in brand_meta
            if meta["aliases"]
        ]

        groups_info: list[dict[str, Any]] = []
        for dimension in ordered_dimensions:
            dim_entries = grouped.get(dimension, [])
            pos_entries = [entry for entry in dim_entries if entry["sentiment"] == "positive"]
            neg_entries = [entry for entry in dim_entries if entry["sentiment"] == "negative"]
            mixed_entries = [entry for entry in dim_entries if entry["sentiment"] == "mixed"]
            neutral_entries = [entry for entry in dim_entries if entry["sentiment"] == "neutral"]
            pos_only = dedupe_evidence(
                ev for entry in pos_entries for ev in entry["evidence"]
            )
            neg_only = dedupe_evidence(
                ev for entry in neg_entries for ev in entry["evidence"]
            )
            mixed_evidence = dedupe_evidence(
                ev for entry in mixed_entries for ev in entry["evidence"]
            )
            all_evidence = dedupe_evidence(
                ev for entry in dim_entries for ev in entry["evidence"]
            )
            has_positive = bool(pos_only) or bool(mixed_evidence)
            has_negative = bool(neg_only) or bool(mixed_evidence)
            side_pos = pos_only if pos_only else (mixed_evidence if has_positive else [])
            side_neg = neg_only if neg_only else (mixed_evidence if has_negative else [])
            pos_count = len(side_pos)
            neg_count = len(side_neg)
            is_controversy = has_positive and has_negative
            if pos_count + neg_count > 0:
                positivity = round(pos_count / (pos_count + neg_count), 3)
            else:
                positivity = 0.0
            if is_controversy:
                tendency = "controversy"
            elif has_positive:
                tendency = "positive"
            elif has_negative:
                tendency = "negative"
            else:
                tendency = "neutral"

            # 主题名称：取出现次数最多的模型主题短语，缺省使用维度名
            topic_counts: dict[str, list[Any]] = {}
            for position, entry in enumerate(dim_entries):
                topic_text = _clean_text(entry.get("topic"), max_len=30)
                norm = normalize_for_match(topic_text)
                if not norm:
                    continue
                slot = topic_counts.get(norm)
                if slot is None:
                    topic_counts[norm] = [topic_text, 1, position]
                else:
                    slot[1] += 1
            if topic_counts:
                topic = max(
                    topic_counts.values(), key=lambda slot: (slot[1], -slot[2])
                )[0]
            else:
                topic = dimension

            objects: list[str] = []
            for entry in dim_entries:
                for obj in entry.get("objects") or []:
                    if obj and obj not in objects:
                        objects.append(obj)

            def _summaries(source_entries: list[dict[str, Any]]) -> list[str]:
                result: list[str] = []
                for entry in source_entries:
                    summary = _clean_text(entry.get("summary"), max_len=120)
                    if summary and summary not in result:
                        result.append(summary)
                return result

            platforms = platform_distribution(all_evidence)
            main_section = "observation"
            tier = "observation"
            if threshold_met:
                if is_controversy and len(all_evidence) >= min_evidence:
                    main_section = "controversies"
                    tier = "main"
                elif has_positive and not has_negative and pos_count >= min_evidence:
                    main_section = "positive_topics"
                    tier = "main"
                elif has_negative and not has_positive and neg_count >= min_evidence:
                    main_section = "negative_topics"
                    tier = "main"
            groups_info.append(
                {
                    "dimension": dimension,
                    "topic": topic,
                    "all_evidence": all_evidence,
                    "side_pos": side_pos,
                    "side_neg": side_neg,
                    "pos_count": pos_count,
                    "neg_count": neg_count,
                    "neutral_count": len(
                        dedupe_evidence(
                            ev for entry in neutral_entries for ev in entry["evidence"]
                        )
                    ),
                    "entry_count": len(dim_entries),
                    "has_positive": has_positive,
                    "has_negative": has_negative,
                    "is_controversy": is_controversy,
                    "positivity": positivity,
                    "tendency": tendency,
                    "tendency_label": TENDENCY_LABELS.get(tendency, "中性观察"),
                    "objects": objects,
                    "platforms": platforms,
                    "platform_coverage": platform_coverage(platforms, total_platforms),
                    "positive_summaries": _summaries(pos_entries) or _summaries(mixed_entries),
                    "negative_summaries": _summaries(neg_entries) or _summaries(mixed_entries),
                    "all_summaries": _summaries(dim_entries),
                    "main_section": main_section,
                    "tier": tier,
                }
            )

        dim_position = {
            dim: pos for pos, dim in enumerate(ordered_dimensions)
        }

        def group_title(group: dict[str, Any]) -> str:
            dimension = group["dimension"]
            topic = group["topic"]
            if topic and normalize_for_match(topic) != normalize_for_match(dimension):
                return f"{dimension}：{topic}"
            return dimension

        # 1) 口碑概览：全部主题（含未入排行的观察项）
        summary_items: list[TemplateItem] = []
        for group in sorted(
            groups_info,
            key=lambda g: (
                -len(g["all_evidence"]),
                dim_position.get(g["dimension"], 99),
                g["dimension"],
            ),
        ):
            dimension = group["dimension"]
            in_rank = group["tier"] == "main"
            if group["is_controversy"]:
                summary_text = (
                    f"正向 {group['pos_count']} 条、负向 {group['neg_count']} 条独立证据，"
                    f"正负观点并存，已进入争议点。"
                )
            elif group["has_positive"]:
                summary_text = (
                    f"正向 {group['pos_count']} 条独立证据，负向 {group['neg_count']} 条。"
                )
            elif group["has_negative"]:
                summary_text = (
                    f"负向 {group['neg_count']} 条独立证据，正向 {group['pos_count']} 条。"
                )
            else:
                summary_text = (
                    f"当前样本中该主题仅有中性或未形成明确正负倾向的讨论，"
                    f"共 {len(group['all_evidence'])} 条独立证据。"
                )
            if not in_rank:
                reason = (
                    "样本量未达门槛"
                    if not threshold_met
                    else f"独立证据不足 {min_evidence} 条或未形成可排行主题"
                )
                summary_text += f"（样本观察：{reason}）"
            payload = {
                "dimension": dimension,
                "topic": group["topic"],
                "tendency": group["tendency"],
                "tendency_label": group["tendency_label"],
                "positive_count": group["pos_count"],
                "negative_count": group["neg_count"],
                "neutral_count": group["neutral_count"],
                "positive_ratio": group["positivity"],
                "is_controversy": group["is_controversy"],
                "objects": group["objects"],
                "platform_distribution": group["platforms"],
                "platform_coverage": group["platform_coverage"],
                "independent_evidence_count": len(group["all_evidence"]),
                "evidence_count": len(group["all_evidence"]),
                "entry_count": group["entry_count"],
                "tier": group["tier"],
                "tier_label": "主排行" if in_rank else "样本观察",
                "in_main_rank": in_rank,
                "observation": not in_rank,
                "display_section": group["main_section"],
                "tags": ["主排行" if in_rank else "样本观察"],
            }
            summary_items.append(
                TemplateItem(
                    item_key=stable_key("reputation-summary", dimension),
                    item_type="summary_topic",
                    title=dimension,
                    summary=summary_text,
                    entity="、".join(group["objects"][:4]),
                    category=dimension,
                    frequency=len(group["all_evidence"]),
                    payload=payload,
                    evidence=group["all_evidence"][:12],
                    tags=list(payload["tags"]),
                )
            )

        # 2) 正向 / 负向 / 争议排行
        positive_items: list[TemplateItem] = []
        negative_items: list[TemplateItem] = []
        controversy_items: list[TemplateItem] = []

        def sorted_groups(section: str) -> list[dict[str, Any]]:
            return sorted(
                [g for g in groups_info if g["main_section"] == section],
                key=lambda g: (
                    -len(g["all_evidence"]),
                    dim_position.get(g["dimension"], 99),
                    g["dimension"],
                ),
            )

        for group in sorted_groups("positive_topics"):
            dimension = group["dimension"]
            summary_text = "；".join(group["positive_summaries"][:2]) or "正向评价主题"
            summary = (
                f"{summary_text}。独立证据 {group['pos_count']} 条，"
                f"覆盖 {len(group['platforms'])} 个平台。"
            )
            payload = {
                "dimension": dimension,
                "topic": group["topic"],
                "sentiment": "positive",
                "sentiment_label": SENTIMENT_LABELS["positive"],
                "tendency": "positive",
                "tendency_label": TENDENCY_LABELS["positive"],
                "positive_count": group["pos_count"],
                "negative_count": 0,
                "positive_ratio": 1.0,
                "objects": group["objects"],
                "platform_distribution": group["platforms"],
                "platform_coverage": group["platform_coverage"],
                "independent_evidence_count": group["pos_count"],
                "evidence_count": group["pos_count"],
                "raw_evidence_count": sum(
                    int(entry.get("raw_total") or 0) for entry in grouped.get(dimension, [])
                ),
                "tier": "main",
                "tier_label": "主排行",
                "in_main_rank": True,
                "observation": False,
                "tags": ["主排行", "正向主题"],
            }
            positive_items.append(
                TemplateItem(
                    item_key=stable_key("reputation-positive", dimension),
                    item_type="positive_topic",
                    title=group_title(group),
                    summary=summary,
                    entity="、".join(group["objects"][:4]),
                    category=dimension,
                    frequency=group["pos_count"],
                    payload=payload,
                    evidence=group["side_pos"][:20],
                    tags=list(payload["tags"]),
                )
            )

        for group in sorted_groups("negative_topics"):
            dimension = group["dimension"]
            summary_text = "；".join(group["negative_summaries"][:2]) or "负向体验主题"
            summary = (
                f"{summary_text}。独立证据 {group['neg_count']} 条，"
                f"覆盖 {len(group['platforms'])} 个平台。"
            )
            payload = {
                "dimension": dimension,
                "topic": group["topic"],
                "sentiment": "negative",
                "sentiment_label": SENTIMENT_LABELS["negative"],
                "tendency": "negative",
                "tendency_label": TENDENCY_LABELS["negative"],
                "positive_count": 0,
                "negative_count": group["neg_count"],
                "positive_ratio": 0.0,
                "objects": group["objects"],
                "platform_distribution": group["platforms"],
                "platform_coverage": group["platform_coverage"],
                "independent_evidence_count": group["neg_count"],
                "evidence_count": group["neg_count"],
                "raw_evidence_count": sum(
                    int(entry.get("raw_total") or 0) for entry in grouped.get(dimension, [])
                ),
                "tier": "main",
                "tier_label": "主排行",
                "in_main_rank": True,
                "observation": False,
                "tags": ["主排行", "负向主题"],
            }
            negative_items.append(
                TemplateItem(
                    item_key=stable_key("reputation-negative", dimension),
                    item_type="negative_topic",
                    title=group_title(group),
                    summary=summary,
                    entity="、".join(group["objects"][:4]),
                    category=dimension,
                    frequency=group["neg_count"],
                    payload=payload,
                    evidence=group["side_neg"][:20],
                    tags=list(payload["tags"]),
                )
            )

        for group in sorted_groups("controversies"):
            dimension = group["dimension"]
            positive_ratio = group["positivity"]
            summary = (
                f"正向 {group['pos_count']} 条独立证据、负向 {group['neg_count']} 条独立证据并存，"
                f"正向占比 {round(positive_ratio * 100)}%，需同时结合正反两侧原文判断。"
            )
            payload = {
                "dimension": dimension,
                "topic": group["topic"],
                "sentiment": "mixed",
                "sentiment_label": SENTIMENT_LABELS["mixed"],
                "tendency": "controversy",
                "tendency_label": TENDENCY_LABELS["controversy"],
                "is_controversy": True,
                "positive_count": group["pos_count"],
                "negative_count": group["neg_count"],
                "positive_ratio": positive_ratio,
                "negative_ratio": round(1.0 - positive_ratio, 3),
                "positive_evidence": evidence_to_dicts(group["side_pos"]),
                "negative_evidence": evidence_to_dicts(group["side_neg"]),
                "positive_summaries": group["positive_summaries"][:3],
                "negative_summaries": group["negative_summaries"][:3],
                "objects": group["objects"],
                "platform_distribution": group["platforms"],
                "platform_coverage": group["platform_coverage"],
                "independent_evidence_count": len(group["all_evidence"]),
                "evidence_count": len(group["all_evidence"]),
                "tier": "main",
                "tier_label": "主排行",
                "in_main_rank": True,
                "observation": False,
                "tags": ["主排行", "争议点"],
            }
            controversy_items.append(
                TemplateItem(
                    item_key=stable_key("reputation-controversy", dimension),
                    item_type="controversy",
                    title=group_title(group),
                    summary=summary,
                    entity="、".join(group["objects"][:4]),
                    category=dimension,
                    frequency=len(group["all_evidence"]),
                    payload=payload,
                    evidence=group["all_evidence"][:20],
                    tags=list(payload["tags"]),
                )
            )

        # 3) 平台分布：按平台统计独立证据与主要口碑维度
        all_evidence = dedupe_evidence(
            ev for entry in entries for ev in entry["evidence"]
        )
        platform_counts = platform_distribution(all_evidence)
        platform_items: list[TemplateItem] = []
        for platform, count in platform_counts.items():
            platform_evidence = dedupe_evidence(
                ev for ev in all_evidence if (ev.platform or "xiaohongshu") == platform
            )
            if not platform_evidence:
                continue
            pos_sources: set[tuple[str, str, str]] = set()
            neg_sources: set[tuple[str, str, str]] = set()
            dimension_sources: dict[str, set[tuple[str, str, str]]] = {}
            for entry in entries:
                entry_platform_ev = [
                    ev
                    for ev in entry["evidence"]
                    if (ev.platform or "xiaohongshu") == platform
                ]
                if not entry_platform_ev:
                    continue
                keys = {(ev.type, ev.platform, ev.id) for ev in entry_platform_ev}
                if entry["sentiment"] == "positive":
                    pos_sources.update(keys)
                elif entry["sentiment"] == "negative":
                    neg_sources.update(keys)
                elif entry["sentiment"] == "mixed":
                    pos_sources.update(keys)
                    neg_sources.update(keys)
                dimension_sources.setdefault(entry["dimension"], set()).update(keys)
            top_dimensions = [
                {"dimension": dim, "count": len(keys)}
                for dim, keys in sorted(
                    dimension_sources.items(), key=lambda pair: (-len(pair[1]), pair[0])
                )[:4]
            ]
            share = round(count / len(all_evidence), 3) if all_evidence else 0.0
            top_text = "、".join(item["dimension"] for item in top_dimensions[:3]) or "—"
            payload = {
                "platform": platform,
                "platform_label": platform_label(platform),
                "evidence_count": count,
                "independent_evidence_count": count,
                "share": share,
                "positive_count": len(pos_sources),
                "negative_count": len(neg_sources),
                "top_dimensions": top_dimensions,
                "platform_distribution": {platform: count},
                "tags": ["平台分布"],
            }
            platform_items.append(
                TemplateItem(
                    item_key=stable_key("reputation-platform", platform),
                    item_type="platform",
                    title=platform_label(platform),
                    summary=(
                        f"该平台共 {count} 条独立证据，占全部口碑证据的 "
                        f"{round(share * 100)}%；主要涉及：{top_text}。"
                    ),
                    entity=platform_label(platform),
                    category="平台分布",
                    frequency=count,
                    payload=payload,
                    evidence=platform_evidence[:12],
                    tags=["平台分布"],
                )
            )

        # 4) 覆盖与空样本区分
        canonical_requested: list[str] = []
        for dim in requested_dimensions:
            canonical = canonical_dimension(dim)
            if canonical and canonical not in canonical_requested:
                canonical_requested.append(canonical)
        uncovered_dimensions = [
            dim for dim in canonical_requested if dim not in grouped
        ]
        no_positive_samples = not any(
            group["has_positive"] for group in groups_info
        ) and not any(entry["sentiment"] == "mixed" for entry in entries)
        no_negative_samples = not any(
            group["has_negative"] for group in groups_info
        ) and not any(entry["sentiment"] == "mixed" for entry in entries)
        if not entries:
            no_positive_samples = True
            no_negative_samples = True

        main_positive_count = len(positive_items)
        main_negative_count = len(negative_items)
        controversy_count = len(controversy_items)
        observation_count = sum(
            1 for group in groups_info if group["tier"] != "main"
        )
        metrics: dict[str, Any] = {
            "notes": samples["notes"],
            "comments": samples["comments"],
            "platforms": samples["platforms"],
            "total_platforms": total_platforms,
            "brands": [meta["input"] for meta in brand_meta],
            "requested_dimensions": requested_dimensions,
            "canonical_dimensions": canonical_requested,
            "uncovered_dimensions": uncovered_dimensions,
            "period": period,
            "threshold_met": threshold_met,
            "threshold_rule": "notes_or_comments",
            "notes_threshold_met": stats["notes_threshold_met"],
            "comments_threshold_met": stats["comments_threshold_met"],
            "missing_thresholds": list(missing or []),
            "min_evidence_per_item": min_evidence,
            "topic_count": len(groups_info),
            "main_positive_count": main_positive_count,
            "main_negative_count": main_negative_count,
            "controversy_count": controversy_count,
            "observation_count": observation_count,
            "no_positive_samples": no_positive_samples,
            "no_negative_samples": no_negative_samples,
            "brand_status": brand_status,
            "brand_alias_merge": {
                meta["label"]: list(meta["aliases"])
                for meta in brand_meta
                if meta["aliases"]
            },
            "missing_brands": missing_brands,
            "platform_distribution": platform_counts,
            "invalid_evidence_count": stats["invalid_evidence_count"],
            "dropped_items": stats["dropped_items"],
            "raw_evidence_count": stats["raw_evidence_total"],
            "evidence_all_invalid": stats["evidence_all_invalid"],
            "llm_degraded": stats["llm_degraded"],
            "fallback_used": stats["fallback_used"],
            "fallback_entry_count": stats["fallback_entry_count"],
            "failed_chunks": stats["failed_chunks"],
            "successful_chunks": stats["successful_chunks"],
            "budget_truncated": stats["budget_truncated"],
            "corpus_truncated": stats["corpus_truncated"],
            "last_error": str(stats["last_error"] or "")[:160],
        }
        summary = self._summary_text(
            metrics=metrics,
            groups=groups_info,
            positive_items=positive_items,
            negative_items=negative_items,
            controversy_items=controversy_items,
            threshold_met=threshold_met,
            min_evidence=min_evidence,
        )
        limitations = self._build_limitations(
            threshold_met=threshold_met,
            missing=missing,
            min_evidence=min_evidence,
            no_positive_samples=no_positive_samples,
            no_negative_samples=no_negative_samples,
            uncovered_dimensions=uncovered_dimensions,
            missing_brands=missing_brands,
            brand_meta=brand_meta,
            alias_notes=alias_notes,
            observation_count=observation_count,
            period=period,
            stats=stats,
        )
        result = TemplateResult(
            template_id=self.definition.template_id,
            version=self.definition.version,
            summary=summary,
            sections=[
                TemplateSection(key="summary_topics", title="口碑概览", items=summary_items),
                TemplateSection(key="positive_topics", title="正向主题排行", items=positive_items),
                TemplateSection(key="negative_topics", title="负向主题排行", items=negative_items),
                TemplateSection(key="controversies", title="争议点", items=controversy_items),
                TemplateSection(key="platforms", title="平台分布", items=platform_items),
            ],
            metrics=metrics,
            limitations=limitations,
        )
        tags = self._build_tags(result, index=index, alias_map=alias_map)
        return result, tags

    @staticmethod
    def _summary_text(
        *,
        metrics: dict[str, Any],
        groups: list[dict[str, Any]],
        positive_items: list[TemplateItem],
        negative_items: list[TemplateItem],
        controversy_items: list[TemplateItem],
        threshold_met: bool,
        min_evidence: int,
    ) -> str:
        notes = metrics["notes"]
        comments = metrics["comments"]
        uncovered = metrics.get("uncovered_dimensions") or []
        if metrics.get("evidence_all_invalid"):
            text = (
                "模型抽取的口碑条目均未通过证据校验，已全部剔除，本次未形成可展示的口碑结论；"
                f"共分析 {notes} 篇笔记与 {comments} 条有效评论，建议补充样本或重试。"
            )
            if uncovered:
                text += f"指定维度「{'、'.join(uncovered[:4])}」在当前样本中未被覆盖。"
            return text
        if not threshold_met:
            observation_titles = [
                group["dimension"]
                for group in sorted(
                    groups, key=lambda g: -len(g["all_evidence"])
                )[:3]
            ]
            prefix = (
                "样本量未达到口碑体检门槛（有效笔记数或有效评论数需至少一项达到要求），"
                "以下仅作样本观察"
            )
            if observation_titles:
                prefix += f"：{'、'.join(observation_titles)} 等主题在当前样本中被提及"
            prefix += (
                f"；共分析 {notes} 篇笔记与 {comments} 条有效评论，不做完整排行结论。"
            )
            if metrics.get("no_positive_samples"):
                prefix += "当前样本未发现正向讨论。"
            if metrics.get("no_negative_samples"):
                prefix += "当前样本未发现负向讨论。"
            if uncovered:
                prefix += f"指定维度「{'、'.join(uncovered[:4])}」在当前样本中未被覆盖。"
            return prefix
        if not positive_items and not negative_items and not controversy_items:
            if not groups:
                has_any = metrics.get("no_positive_samples") and metrics.get("no_negative_samples")
                text = (
                    "当前样本未发现可归纳的正向或负向口碑主题；"
                    if has_any
                    else "当前样本的口碑主题证据不足，未形成主排行；"
                )
                text += f"共分析 {notes} 篇笔记与 {comments} 条有效评论，结论仅代表本次公开样本。"
                if uncovered:
                    text += f"指定维度「{'、'.join(uncovered[:4])}」在当前样本中未被覆盖。"
                return text
            text = (
                f"当前样本中的口碑主题均未达到 {min_evidence} 条独立证据或未形成可排行主题，"
                f"已放入口碑概览作为样本观察；共分析 {notes} 篇笔记与 {comments} 条有效评论。"
            )
            if metrics.get("no_positive_samples"):
                text += "当前样本未发现正向讨论。"
            if metrics.get("no_negative_samples"):
                text += "当前样本未发现负向讨论。"
            if uncovered:
                text += f"指定维度「{'、'.join(uncovered[:4])}」在当前样本中未被覆盖。"
            return text
        parts: list[str] = []
        if positive_items:
            parts.append(
                "正向主题集中在"
                + "、".join(item.category for item in positive_items[:3])
            )
        if negative_items:
            parts.append(
                "负向主题集中在"
                + "、".join(item.category for item in negative_items[:3])
            )
        if controversy_items:
            parts.append(
                "争议主题为"
                + "、".join(item.category for item in controversy_items[:3])
            )
        text = f"本次样本中，{'；'.join(parts)}。"
        if metrics.get("observation_count"):
            text += f"另有 {metrics['observation_count']} 个主题证据不足，列入口碑概览观察。"
        if metrics.get("no_positive_samples"):
            text += "当前样本未发现正向讨论，不代表该品牌或产品没有正面评价。"
        if metrics.get("no_negative_samples"):
            text += "当前样本未发现负向讨论，不代表不存在风险。"
        if uncovered:
            text += f"指定维度「{'、'.join(uncovered[:4])}」在当前样本中未被覆盖。"
        text += (
            f"结论基于 {notes} 篇笔记与 {comments} 条有效评论，仅代表本次公开样本。"
        )
        return text

    @staticmethod
    def _build_limitations(
        *,
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        no_positive_samples: bool,
        no_negative_samples: bool,
        uncovered_dimensions: list[str],
        missing_brands: list[str],
        brand_meta: list[dict[str, Any]],
        alias_notes: list[str],
        observation_count: int,
        period: str,
        stats: dict[str, Any],
    ) -> list[str]:
        limits: list[str] = []
        for item in missing or []:
            message = str(item.get("message") or "")
            if message:
                limits.append(message)
        if stats.get("evidence_all_invalid"):
            limits.append("模型抽取的口碑条目均未通过证据校验，已被全部剔除，本次结论不完整。")
        if int(stats.get("invalid_evidence_count") or 0):
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {stats['invalid_evidence_count']} 条，"
                "相关条目不纳入口碑结果。"
            )
        if no_positive_samples:
            limits.append(
                "当前样本未发现正向口碑主题，不代表该品牌或产品没有正面评价，"
                "样本未覆盖的评价需另行核实。"
            )
        if no_negative_samples:
            limits.append(
                "当前样本未发现负向口碑主题，不代表不存在风险，样本未覆盖的负面反馈需另行核实。"
            )
        if uncovered_dimensions:
            limits.append(
                f"指定维度「{'、'.join(uncovered_dimensions[:6])}」在当前样本中未被覆盖，未生成对应结论。"
            )
        if missing_brands:
            limits.append(
                f"指定品牌/产品「{'、'.join(missing_brands[:5])}」在当前样本中未找到直接相关讨论，"
                "未生成其口碑结论。"
            )
        if brand_meta:
            if alias_notes:
                limits.append(
                    f"已完成品牌/产品别名合并：{'；'.join(alias_notes[:6])}。"
                )
            else:
                limits.append(
                    "品牌/产品名称按原文出现的名称与别名归并统计，未发现额外别名写法。"
                )
        if observation_count:
            limits.append(
                f"独立证据不足 {min_evidence} 条或未形成明确正负倾向的主题仅列入口碑概览观察，"
                "不进入正向/负向/争议排行。"
            )
        if period:
            limits.append(
                f"时间范围参数「{period}」仅用于分析说明，本次未按发布时间做过滤或趋势对比。"
            )
        if stats.get("fallback_used"):
            reason = f"（{stats.get('last_error')}）" if stats.get("last_error") else ""
            limits.append(
                f"模型不可用或输出不可用，本次采用规则降级抽取{reason}，仅作观察参考，"
                "建议配置模型后重新分析。"
            )
        elif stats.get("llm_degraded"):
            detail = f"：{stats.get('last_error')}" if stats.get("last_error") else ""
            limits.append(
                f"部分语料块抽取失败或输出不合法（共 {stats.get('failed_chunks', 0)} 块）{detail}，"
                "结论完整性可能受影响。"
            )
        if not threshold_met:
            limits.append("样本未达到口碑体检门槛，结果仅作观察参考，不建议据此做最终判断。")
        limits.append(
            "口碑结论仅描述公开样本中的用户表达与主题分布，不代表全量用户评价，"
            "不构成对品牌或商家的法律评价或质量鉴定。"
        )
        return list(dict.fromkeys(limits))

    @staticmethod
    def _build_tags(
        result: TemplateResult,
        *,
        index: EvidenceIndex,
        alias_map: dict[str, str],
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

        def add_brand_tags(ev: Evidence, objects: list[str]) -> None:
            text = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
            text_norm = normalize_for_match(text)
            matched = _brands_in_text(text, alias_map)
            for obj in objects or []:
                norm = normalize_for_match(obj)
                if not norm or norm not in text_norm:
                    continue
                canonical = alias_map.get(norm, obj)
                if canonical not in matched:
                    matched.append(canonical)
            for brand in matched:
                add(ev, "brand", brand)

        for section in result.sections:
            if section.key in ("positive_topics", "negative_topics"):
                sentiment_label = (
                    SENTIMENT_LABELS["positive"]
                    if section.key == "positive_topics"
                    else SENTIMENT_LABELS["negative"]
                )
                for item in section.items:
                    dimension = str(item.payload.get("dimension") or item.category)
                    objects = list(item.payload.get("objects") or [])
                    for ev in item.evidence:
                        add(ev, "topic", dimension)
                        add(ev, "sentiment", sentiment_label)
                        add_brand_tags(ev, objects)
            elif section.key == "controversies":
                for item in section.items:
                    dimension = str(item.payload.get("dimension") or item.category)
                    objects = list(item.payload.get("objects") or [])
                    for raw in item.payload.get("positive_evidence") or []:
                        ev = _evidence_from_dict(raw)
                        if ev is None:
                            continue
                        add(ev, "topic", dimension)
                        add(ev, "sentiment", SENTIMENT_LABELS["positive"])
                        add_brand_tags(ev, objects)
                    for raw in item.payload.get("negative_evidence") or []:
                        ev = _evidence_from_dict(raw)
                        if ev is None:
                            continue
                        add(ev, "topic", dimension)
                        add(ev, "sentiment", SENTIMENT_LABELS["negative"])
                        add_brand_tags(ev, objects)
                    for ev in item.evidence:
                        add(ev, "topic", dimension)
                        add(ev, "sentiment", SENTIMENT_LABELS["mixed"])
                        add_brand_tags(ev, objects)
            elif section.key == "summary_topics":
                for item in section.items:
                    if item.payload.get("in_main_rank"):
                        continue
                    dimension = str(item.payload.get("dimension") or item.category)
                    objects = list(item.payload.get("objects") or [])
                    tendency = str(item.payload.get("tendency") or "")
                    label = {
                        "positive": SENTIMENT_LABELS["positive"],
                        "negative": SENTIMENT_LABELS["negative"],
                        "controversy": SENTIMENT_LABELS["mixed"],
                        "neutral": SENTIMENT_LABELS["neutral"],
                    }.get(tendency, SENTIMENT_LABELS["neutral"])
                    for ev in item.evidence:
                        add(ev, "topic", dimension)
                        add(ev, "sentiment", label)
                        add_brand_tags(ev, objects)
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
                raise AnalysisFailed("未找到可用的口碑分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
            )
            result = result.model_copy(
                update={
                    "summary": "以下为样本内口碑观察结果，结论受样本量限制，仅代表本次公开样本。",
                    "metrics": {
                        "threshold_met": True,
                        "llm_degraded": bool(ctx.task.get("llm_degraded")),
                    },
                }
            )
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成口碑报告结构、正负主题与争议点", 94
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={
                "topics": sum(
                    1
                    for section in result.sections
                    if section.key == "summary_topics"
                    for _item in section.items
                )
            },
        )


__all__ = [
    "ReputationStrategy",
    "ReputationExtractionResult",
    "ReputationItemSchema",
    "REPUTATION_DIMENSIONS",
    "canonical_dimension",
    "canonical_sentiment",
]
