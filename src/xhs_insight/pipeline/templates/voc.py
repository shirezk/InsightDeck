"""voc（功能需求与 VOC 报告）模板策略：需求抽取 + 显式意愿校验 + 确定性优先级与降级。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.prompts import VOC_SCHEMA_SUMMARY, build_voc_extract_messages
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
    platform_distribution,
    validate_evidence,
    weighted_score,
)
from .base import TemplateReportResult, TemplateRunContext, TemplateStrategy
from .common import (
    as_str_list,
    build_template_report_result,
    check_or_thresholds,
    dedupe_evidence,
    findings_from_template_result,
    recall_template_state,
    remember_template_state,
    result_from_findings,
    run_chunk_extraction,
    sample_metrics,
    stable_key,
)

VOC_NEED_TYPES = ("must_have", "nice_to_have", "small_needs", "complaints")

NEED_TYPE_LABELS = {
    "must_have": "必须具备",
    "nice_to_have": "加分项",
    "small_needs": "小众需求",
    "complaints": "抱怨但无明确请求",
}

NEED_TYPE_ALIASES = {
    "must_have": "must_have",
    "must-have": "must_have",
    "must": "must_have",
    "必须有": "must_have",
    "必须具备": "must_have",
    "刚需": "must_have",
    "nice_to_have": "nice_to_have",
    "nice-to-have": "nice_to_have",
    "nice": "nice_to_have",
    "加分项": "nice_to_have",
    "锦上添花": "nice_to_have",
    "small_needs": "small_needs",
    "small-needs": "small_needs",
    "小众": "small_needs",
    "小众需求": "small_needs",
    "complaints": "complaints",
    "complaint": "complaints",
    "抱怨": "complaints",
    "抱怨但无明确请求": "complaints",
    "无明确请求": "complaints",
}

WILLINGNESS_ORDER = {"none": 0, "weak": 1, "medium": 2, "strong": 3}
WILLINGNESS_LABELS = {
    "none": "未明确表达",
    "weak": "轻微提及",
    "medium": "明确希望",
    "strong": "强烈/刚需",
}
WILLINGNESS_ALIASES = {
    "none": "none",
    "无": "none",
    "未表达": "none",
    "未明确": "none",
    "weak": "weak",
    "轻微": "weak",
    "弱": "weak",
    "medium": "medium",
    "中": "medium",
    "明确": "medium",
    "strong": "strong",
    "强": "strong",
    "强烈": "strong",
    "刚需": "strong",
}

URGENCY_ORDER = {"low": 0, "medium": 1, "high": 2}
URGENCY_LABELS = {"low": "低", "medium": "中", "high": "高"}
URGENCY_ALIASES = {
    "low": "low",
    "低": "low",
    "medium": "medium",
    "中": "medium",
    "high": "high",
    "高": "high",
    "urgent": "high",
    "紧急": "high",
}

STRONG_WILLINGNESS_MARKERS = (
    "必须支持",
    "必须具备",
    "必须有",
    "必须能",
    "必须",
    "一定要",
    "刚需",
    "必需",
    "强烈需要",
    "急需",
    "离不开",
)
MEDIUM_WILLINGNESS_MARKERS = (
    "希望增加",
    "希望支持",
    "希望能有",
    "希望可以",
    "希望有",
    "希望能",
    "希望",
    "建议增加",
    "建议支持",
    "想要有",
    "想要",
    "期待",
    "最好能",
    "最好有",
    "如果能有",
    "如果支持",
    "要是有",
    "要是能",
    "可以增加",
    "需要增加",
    "需要支持",
    "求增加",
    "加个",
)
WEAK_WILLINGNESS_MARKERS = ("要是", "如果", "可有可无", "偶尔", "顺手", "随便", "小众", "特定")
NEGATION_PREFIXES = ("不", "没", "无", "别", "非", "未", "无需")

COMPLAINT_MARKERS = (
    "太贵",
    "偏贵",
    "贵",
    "难用",
    "麻烦",
    "不好用",
    "坏了",
    "噪音",
    "失望",
    "后悔",
    "不满",
    "抱怨",
    "问题",
    "缺点",
    "质量差",
    "粗糙",
    "刺鼻",
    "异味",
    "推诿",
    "很慢",
    "太慢",
    "破损",
    "难装",
    "复杂",
    "费劲",
    "鸡肋",
    "智商税",
    "不值",
    "坑",
    "难受",
    "腰酸",
    "占地方",
    "不方便",
    "容易坏",
    "不耐用",
    "漏水",
    "掉漆",
)

VOC_PRIORITY_WEIGHTS = {
    "willingness": 0.45,
    "urgency": 0.25,
    "samples": 0.30,
}
WILLINGNESS_SCORES = {"none": 0.0, "weak": 35.0, "medium": 70.0, "strong": 100.0}
URGENCY_SCORES = {"low": 30.0, "medium": 65.0, "high": 100.0}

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


def canonical_need_type(value: Any, *, default: str = "") -> str:
    raw = _clean_text(value, max_len=40).lower()
    if not raw:
        return default
    if raw in NEED_TYPE_ALIASES:
        return NEED_TYPE_ALIASES[raw]
    norm = normalize_for_match(raw)
    for alias, canonical in NEED_TYPE_ALIASES.items():
        if normalize_for_match(alias) == norm:
            return canonical
    for alias, canonical in NEED_TYPE_ALIASES.items():
        alias_norm = normalize_for_match(alias)
        if alias_norm and (alias_norm in norm or norm in alias_norm):
            return canonical
    return default


def canonical_willingness(value: Any) -> str:
    raw = _clean_text(value, max_len=20).lower()
    if not raw:
        return "none"
    if raw in WILLINGNESS_ALIASES:
        return WILLINGNESS_ALIASES[raw]
    for alias, canonical in WILLINGNESS_ALIASES.items():
        if alias and alias in raw:
            return canonical
    return "none"


def canonical_urgency(value: Any) -> str:
    raw = _clean_text(value, max_len=20).lower()
    if not raw:
        return ""
    if raw in URGENCY_ALIASES:
        return URGENCY_ALIASES[raw]
    for alias, canonical in URGENCY_ALIASES.items():
        if alias and alias in raw:
            return canonical
    return ""


def _find_marker(text: str, markers: tuple[str, ...]) -> str:
    if not text:
        return ""
    for marker in markers:
        start = 0
        while True:
            position = text.find(marker, start)
            if position < 0:
                break
            prefix = text[max(0, position - 3):position]
            if not any(neg in prefix for neg in NEGATION_PREFIXES):
                return marker
            start = position + len(marker)
    return ""


def detect_willingness(text: str) -> str:
    """只依据原文显式表达识别意愿强度，不根据语气臆测。"""
    cleaned = str(text or "")
    if not cleaned:
        return "none"
    if _find_marker(cleaned, STRONG_WILLINGNESS_MARKERS):
        return "strong"
    if _find_marker(cleaned, MEDIUM_WILLINGNESS_MARKERS):
        return "medium"
    if _find_marker(cleaned, WEAK_WILLINGNESS_MARKERS):
        return "weak"
    return "none"


def has_complaint_marker(text: str) -> bool:
    haystack = str(text or "")
    return any(marker in haystack for marker in COMPLAINT_MARKERS)


def resolve_need_type(
    raw_type: str, willingness: str, has_complaint: bool
) -> str:
    """把 LLM 归类与原文显式意愿对齐，避免无显式请求却被归为必须具备。"""
    raw = canonical_need_type(raw_type)
    if willingness == "strong":
        return "must_have"
    if willingness == "medium":
        if raw in ("nice_to_have", "small_needs"):
            return raw
        return "nice_to_have"
    if willingness == "weak":
        return "small_needs"
    if raw == "complaints" or has_complaint:
        return "complaints"
    if raw in ("must_have", "nice_to_have", "small_needs"):
        return "complaints" if has_complaint else "small_needs"
    return "complaints" if has_complaint else "small_needs"


def _default_urgency(willingness: str) -> str:
    if willingness == "strong":
        return "high"
    if willingness == "medium":
        return "medium"
    return "low"


class VocItemSchema(BaseModel):
    """单条功能需求/抱怨抽取结构（宽容解析，结构异常或证据无效的单条会被丢弃）。"""

    model_config = ConfigDict(extra="ignore")

    need: Any = ""
    need_type: Any = ""
    topic: Any = ""
    scenario: Any = ""
    persona: Any = ""
    current_alternative: Any = ""
    complaint: Any = ""
    complaints: Any = None
    willingness: Any = ""
    willingness_signal: Any = ""
    urgency: Any = ""
    evidence: Any = None


class VocExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    items: list[Any] = Field(default_factory=list)


class VocStrategy(TemplateStrategy):
    template_id = "voc"

    section_order = (
        ("must_have", "必须具备"),
        ("nice_to_have", "加分项"),
        ("small_needs", "小众需求"),
        ("complaints", "抱怨但无明确请求"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        product = _clean_text(ctx.params.get("product"), max_len=40)
        need_topics = as_str_list(
            ctx.params.get("need_topics"), max_items=8, max_length=30
        )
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
        threshold_met, missing, notes_met, comments_met = check_or_thresholds(
            thresholds, samples
        )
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
                    item = VocItemSchema.model_validate(raw)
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
                need = _clean_text(item.need, max_len=60)
                if len(normalize_for_match(need)) < 2:
                    dropped_items += 1
                    continue
                source_texts = [
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in validation.kept
                ]
                combined_source = " ".join(source_texts)
                willingness = detect_willingness(combined_source)
                raw_type = canonical_need_type(item.need_type)
                has_complaint = has_complaint_marker(combined_source)
                need_type = resolve_need_type(raw_type, willingness, has_complaint)
                model_urgency = canonical_urgency(item.urgency)
                urgency = model_urgency or _default_urgency(willingness)
                if URGENCY_ORDER.get(urgency, 0) < URGENCY_ORDER.get(_default_urgency(willingness), 0):
                    urgency = _default_urgency(willingness)
                topic = _clean_text(item.topic, max_len=30)
                complaints: list[str] = []
                complaint_text = _clean_text(item.complaint, max_len=80)
                if complaint_text:
                    complaints.append(complaint_text)
                for extra in as_str_list(item.complaints, max_items=4, max_length=80):
                    if extra not in complaints:
                        complaints.append(extra)
                entries.append(
                    {
                        "need": need,
                        "need_type": need_type,
                        "raw_need_type": raw_type,
                        "topic": topic,
                        "scenario": _clean_text(item.scenario, max_len=60),
                        "persona": _clean_text(item.persona, max_len=40),
                        "current_alternative": _clean_text(item.current_alternative, max_len=80),
                        "complaints": complaints,
                        "willingness": willingness,
                        "urgency": urgency,
                        "evidence": validation.kept,
                        "valid_count": len(validation.kept),
                        "raw_total": validation.total,
                        "source": "llm",
                    }
                )

        extraction = await run_chunk_extraction(
            ctx,
            progress_label="VOC 需求抽取",
            chunks=corpus.chunks,
            build_messages=lambda chunk: build_voc_extract_messages(
                ctx.request.keyword,
                chunk.chunk_id,
                chunk.text,
                product,
                need_topics,
            ),
            model_cls=VocExtractionResult,
            schema_summary=VOC_SCHEMA_SUMMARY,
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
            fallback_entries = self._deterministic_entries(index, need_topics)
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

        ctx.emit("analyze", "VOC 需求主题归并、显式意愿校验与优先级评分", 84)
        result, tags = self._aggregate(
            ctx,
            entries=entries,
            index=index,
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            missing=missing,
            notes_met=notes_met,
            comments_met=comments_met,
            min_evidence=min_evidence,
            product=product,
            product_label=product_label,
            need_topics=need_topics,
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
        ctx.emit("analyze", f"完成：{len(findings)} 条功能需求发现", 92)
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
    def _deterministic_entries(
        index: EvidenceIndex, need_topics: list[str]
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, str, str]] = set()
        topic_norms = [
            (topic, normalize_for_match(topic)) for topic in need_topics if topic
        ]

        def matched_topic(text: str) -> str:
            norm = normalize_for_match(text)
            for topic, topic_norm in topic_norms:
                if topic_norm and topic_norm in norm:
                    return topic
            return ""

        for (item_type, platform, item_id), text in index.entries.items():
            if not text:
                continue
            added_for_source = 0
            segments: list[str] = []
            for match in _SENTENCE_SPLIT_RE.finditer(text):
                segment = match.group(0).strip()
                if segment:
                    segments.append(segment)
            if not segments:
                segments = [text.strip()]
            for segment in segments:
                if added_for_source >= 3:
                    break
                willingness = detect_willingness(segment)
                has_complaint = has_complaint_marker(segment)
                if willingness == "none" and not has_complaint:
                    continue
                need = _clean_text(segment, max_len=60)
                if len(normalize_for_match(need)) < 2:
                    continue
                need_type = resolve_need_type("", willingness, has_complaint)
                topic = matched_topic(segment)
                dedupe_key = (
                    platform,
                    item_type,
                    item_id,
                    need_type,
                    normalize_for_match(need),
                )
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                quote = segment.strip()[:200]
                if len(normalize_for_match(quote)) < 2:
                    continue
                urgency = (
                    "high"
                    if need_type == "must_have"
                    else "medium"
                    if willingness in ("medium",)
                    or (need_type == "complaints" and any(word in segment for word in ("太", "非常", "严重")))
                    else "low"
                )
                entries.append(
                    {
                        "need": need,
                        "need_type": need_type,
                        "raw_need_type": "",
                        "topic": topic,
                        "scenario": "",
                        "persona": "",
                        "current_alternative": "",
                        "complaints": [need] if need_type == "complaints" else [],
                        "willingness": willingness,
                        "urgency": urgency,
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
                added_for_source += 1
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
        notes_met: bool,
        comments_met: bool,
        min_evidence: int,
        product: str,
        product_label: str,
        need_topics: list[str],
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
        weights = {
            key: float(thresholds.get(f"weight_{key}") or default)
            for key, default in VOC_PRIORITY_WEIGHTS.items()
        }

        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            topic_key = normalize_for_match(entry.get("topic") or entry.get("need") or "")
            if not topic_key:
                continue
            grouped.setdefault(topic_key, []).append(entry)

        group_infos: list[dict[str, Any]] = []
        for key, group in grouped.items():
            evidence = dedupe_evidence(ev for entry in group for ev in entry["evidence"])
            if not evidence:
                continue
            type_counts: dict[str, int] = {}
            need_counts: dict[str, list[Any]] = {}
            topic_counts: dict[str, list[Any]] = {}
            for position, entry in enumerate(group):
                need_type = str(entry.get("need_type") or "complaints")
                if need_type not in VOC_NEED_TYPES:
                    need_type = "complaints"
                type_counts[need_type] = type_counts.get(need_type, 0) + 1
                need_text = _clean_text(entry.get("need"), max_len=60)
                if need_text:
                    norm = normalize_for_match(need_text)
                    slot = need_counts.get(norm)
                    if slot is None:
                        need_counts[norm] = [need_text, 1, position]
                    else:
                        slot[1] += 1
                topic_text = _clean_text(entry.get("topic"), max_len=30)
                if topic_text:
                    norm = normalize_for_match(topic_text)
                    slot = topic_counts.get(norm)
                    if slot is None:
                        topic_counts[norm] = [topic_text, 1, position]
                    else:
                        slot[1] += 1
            dominant_type = max(
                type_counts.items(),
                key=lambda pair: (pair[1], -VOC_NEED_TYPES.index(pair[0])),
            )[0]
            if need_counts:
                representative = max(
                    need_counts.values(), key=lambda slot: (slot[1], -slot[2])
                )[0]
            else:
                representative = _clean_text(group[0].get("need"), max_len=60) or key
            topic = (
                max(topic_counts.values(), key=lambda slot: (slot[1], -slot[2]))[0]
                if topic_counts
                else representative
            )
            willingness = max(
                (str(entry.get("willingness") or "none") for entry in group),
                key=lambda value: WILLINGNESS_ORDER.get(value, 0),
            )
            urgency = max(
                (str(entry.get("urgency") or "low") for entry in group),
                key=lambda value: URGENCY_ORDER.get(value, 0),
            )
            if willingness not in WILLINGNESS_LABELS:
                willingness = "none"
            if urgency not in URGENCY_LABELS:
                urgency = "low"
            scenarios: list[str] = []
            personas: list[str] = []
            alternatives: list[str] = []
            complaints: list[str] = []
            for entry in group:
                scenario = _clean_text(entry.get("scenario"), max_len=60)
                if scenario and scenario not in scenarios:
                    scenarios.append(scenario)
                persona = _clean_text(entry.get("persona"), max_len=40)
                if persona and persona not in personas:
                    personas.append(persona)
                alternative = _clean_text(entry.get("current_alternative"), max_len=80)
                if alternative and alternative not in alternatives:
                    alternatives.append(alternative)
                for complaint in entry.get("complaints") or []:
                    text = _clean_text(complaint, max_len=80)
                    if text and text not in complaints:
                        complaints.append(text)
            group_infos.append(
                {
                    "key": key,
                    "need_type": dominant_type,
                    "need": representative,
                    "topic": topic,
                    "topic_key": key,
                    "willingness": willingness,
                    "urgency": urgency,
                    "scenarios": scenarios[:5],
                    "personas": personas[:5],
                    "alternatives": alternatives[:5],
                    "complaints": complaints[:5],
                    "evidence": evidence,
                    "independent": len(evidence),
                    "entry_count": len(group),
                    "platforms": platform_distribution(evidence),
                }
            )

        max_independent = max((info["independent"] for info in group_infos), default=0)
        section_items: dict[str, list[TemplateItem]] = {
            key: [] for key, _title in self.section_order
        }
        observation_count = 0
        main_count = 0
        for info in group_infos:
            independent = info["independent"]
            sample_score = (
                round(100.0 * independent / max_independent, 1) if max_independent else 0.0
            )
            score = weighted_score(
                {
                    "willingness": WILLINGNESS_SCORES.get(info["willingness"], 0.0),
                    "urgency": URGENCY_SCORES.get(info["urgency"], 0.0),
                    "samples": sample_score,
                },
                weights,
            )
            if score >= 75:
                priority = "high"
                priority_label = "高"
            elif score >= 50:
                priority = "medium"
                priority_label = "中"
            else:
                priority = "low"
                priority_label = "低"
            in_main = threshold_met and independent >= min_evidence
            if in_main:
                main_count += 1
            else:
                observation_count += 1
            tier_label = "主排行" if in_main else "样本观察"
            need_type = info["need_type"]
            type_label = NEED_TYPE_LABELS[need_type]
            willingness_label = WILLINGNESS_LABELS[info["willingness"]]
            urgency_label = URGENCY_LABELS[info["urgency"]]
            summary = (
                f"{type_label}：{info['need']}；独立样本 {independent} 条；"
                f"意愿强度：{willingness_label}（仅取原文显式表达）；紧急程度：{urgency_label}；"
                f"优先级：{priority_label}（{score} 分）。"
            )
            if not in_main:
                reason = (
                    "样本量未达门槛"
                    if not threshold_met
                    else f"独立样本不足 {min_evidence} 条"
                )
                summary += f"（样本观察：{reason}）"
            payload = {
                "need": info["need"],
                "need_type": need_type,
                "need_type_label": type_label,
                "topic": info["topic"],
                "scenarios": info["scenarios"],
                "personas": info["personas"],
                "current_alternatives": info["alternatives"],
                "complaint_points": info["complaints"],
                "willingness": info["willingness"],
                "willingness_label": willingness_label,
                "willingness_explicit": info["willingness"] != "none",
                "urgency": info["urgency"],
                "urgency_label": urgency_label,
                "priority": priority,
                "priority_label": priority_label,
                "priority_score": score,
                "score_weights": dict(weights),
                "product": product,
                "platform_distribution": info["platforms"],
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "entry_count": info["entry_count"],
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label, type_label],
            }
            section_items.setdefault(need_type, []).append(
                TemplateItem(
                    item_key=stable_key("voc", need_type, info["topic_key"]),
                    item_type="need",
                    title=info["need"],
                    summary=summary,
                    entity=product or info["topic"],
                    category=type_label,
                    frequency=independent,
                    score=score,
                    payload=payload,
                    evidence=info["evidence"][:20],
                    tags=[tier_label, type_label],
                )
            )

        sections: list[TemplateSection] = []
        section_counts: dict[str, int] = {}
        all_items: list[TemplateItem] = []
        for key, title in self.section_order:
            items = sorted(
                section_items.get(key, []),
                key=lambda item: (
                    0 if item.payload.get("in_main_rank") else 1,
                    -float(item.score or 0.0),
                    -int(item.frequency or 0),
                    item.title.casefold(),
                ),
            )
            section_counts[key] = len(items)
            all_items.extend(items)
            sections.append(TemplateSection(key=key, title=title, items=items))

        matched_need_topics, unmatched_need_topics = _match_need_topics(
            need_topics, entries, index
        )
        no_needs = not all_items
        metrics: dict[str, Any] = {
            "notes": samples["notes"],
            "comments": samples["comments"],
            "platforms": samples["platforms"],
            "total_platforms": total_platforms,
            "product": product,
            "product_label": product_label,
            "need_topics": list(need_topics),
            "matched_need_topics": matched_need_topics,
            "unmatched_need_topics": unmatched_need_topics,
            "threshold_met": threshold_met,
            "threshold_rule": "notes_or_comments",
            "notes_threshold_met": notes_met,
            "comments_threshold_met": comments_met,
            "missing_thresholds": list(missing or []),
            "min_evidence_per_item": min_evidence,
            "priority_weights": dict(weights),
            "need_count": len(all_items),
            "main_count": main_count,
            "observation_count": observation_count,
            "section_counts": section_counts,
            "type_counts": {key: section_counts.get(key, 0) for key in VOC_NEED_TYPES},
            "explicit_willingness_count": sum(
                1 for item in all_items if item.payload.get("willingness_explicit")
            ),
            "no_needs": no_needs,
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
            sections=sections,
            threshold_met=threshold_met,
            min_evidence=min_evidence,
        )
        limitations = self._build_limitations(
            threshold_met=threshold_met,
            missing=missing,
            min_evidence=min_evidence,
            observation_count=observation_count,
            no_needs=no_needs,
            unmatched_need_topics=unmatched_need_topics,
            invalid_evidence_count=invalid_evidence_count,
            evidence_all_invalid=evidence_all_invalid,
            fallback_used=fallback_used,
            llm_degraded=llm_degraded,
            failed_chunks=failed_chunks,
            last_error=last_error,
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
            need_topics=need_topics,
        )
        return result, tags

    @staticmethod
    def _summary_text(
        *,
        metrics: dict[str, Any],
        sections: list[TemplateSection],
        threshold_met: bool,
        min_evidence: int,
    ) -> str:
        notes = metrics["notes"]
        comments = metrics["comments"]
        if metrics.get("evidence_all_invalid"):
            return (
                "模型抽取的功能需求条目均未通过证据校验，已全部剔除，本次未形成 VOC 结论；"
                f"共分析 {notes} 篇笔记与 {comments} 条有效评论，建议补充样本或重试。"
            )
        if not threshold_met:
            titles = [
                item.title[:30]
                for section in sections
                for item in section.items[:2]
            ][:3]
            return (
                "样本量未达到 VOC 门槛（有效笔记数或有效评论数需至少一项达到要求），"
                "以下仅作样本观察"
                + (f"：{'、'.join(titles)}" if titles else "")
                + f"；共分析 {notes} 篇笔记与 {comments} 条有效评论，不形成完整需求排行。"
            )
        if metrics.get("no_needs"):
            return (
                "当前样本未提取到明确的功能需求或抱怨表达；"
                f"共分析 {notes} 篇笔记与 {comments} 条有效评论。"
                "未提及某需求不代表用户不需要，仅说明本次样本未出现显式表达。"
            )
        section_map = {section.key: section for section in sections}
        parts: list[str] = []
        for key in VOC_NEED_TYPES:
            titles = [
                item.title[:24]
                for item in section_map.get(key, TemplateSection(key="", title="")).items
                if item.payload.get("in_main_rank")
            ][:2]
            if titles:
                parts.append(f"{NEED_TYPE_LABELS[key]}：{'、'.join(titles)}")
        text = f"本次样本共归并 {metrics['need_count']} 项需求或抱怨。"
        if parts:
            text += "；".join(parts) + "。"
        if metrics.get("observation_count"):
            text += f"另有 {metrics['observation_count']} 项独立样本不足 {min_evidence} 条或样本未达门槛，列为样本观察。"
        text += "意愿强度仅依据原文显式表达，未明确表达的需求不代表用户不需要。"
        text += f"结论基于 {notes} 篇笔记与 {comments} 条有效评论，仅代表本次公开样本。"
        return text

    @staticmethod
    def _build_limitations(
        *,
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        observation_count: int,
        no_needs: bool,
        unmatched_need_topics: list[str],
        invalid_evidence_count: int,
        evidence_all_invalid: bool,
        fallback_used: bool,
        llm_degraded: bool,
        failed_chunks: int,
        last_error: str,
    ) -> list[str]:
        limits: list[str] = []
        for item in missing or []:
            message = str(item.get("message") or "")
            if message:
                limits.append(message)
        if evidence_all_invalid:
            limits.append("模型抽取的功能需求条目均未通过证据校验，已被全部剔除，本次结论不完整。")
        if invalid_evidence_count:
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {invalid_evidence_count} 条，相关条目不纳入 VOC 结果。"
            )
        if observation_count:
            limits.append(
                f"单条需求独立样本不足 {min_evidence} 条或样本量未达门槛时列为样本观察，不作为主排行结论。"
            )
        if no_needs and not evidence_all_invalid:
            limits.append("当前样本未提取到明确的功能需求或抱怨表达。")
        if unmatched_need_topics:
            limits.append(
                f"指定需求主题「{'、'.join(unmatched_need_topics[:5])}」在当前样本中未找到直接匹配表达。"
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
            limits.append(
                "样本未达到 VOC 门槛（有效笔记数或有效评论数需至少一项达到要求），结果仅作观察参考。"
            )
        limits.append(
            "意愿强度仅依据原文显式表达（如“必须支持”“希望增加”“要是有就好了”等），"
            "未明确表达时记为未明确意向，不将“没有提到”视为用户不需要。"
        )
        limits.append(
            "需求优先级由意愿强度、紧急程度与独立样本数按固定权重加权计算，不代表官方路线图或承诺。"
        )
        limits.append(
            "抱怨但无明确请求的条目仅反映用户不满，不代表用户已提出具体功能方案。"
        )
        return list(dict.fromkeys(limits))

    @staticmethod
    def _build_tags(
        result: TemplateResult,
        *,
        index: EvidenceIndex,
        product_label: str,
        need_topics: list[str],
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

        topic_norms = [(topic, normalize_for_match(topic)) for topic in need_topics if topic]
        for section in result.sections:
            for item in section.items:
                payload = item.payload or {}
                type_label = str(payload.get("need_type_label") or item.category or "")
                priority_label = str(payload.get("priority_label") or "")
                item_topic = str(payload.get("topic") or "")
                for ev in item.evidence:
                    if type_label:
                        add(ev, "need_type", type_label)
                    if priority_label:
                        add(ev, "priority", f"{priority_label}优先级")
                    if product_label:
                        add(ev, "product", product_label)
                    if item_topic:
                        add(ev, "topic", item_topic)
                    source = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    haystack = normalize_for_match(
                        f"{item.title} {item_topic} {source}"
                    )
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
                raise AnalysisFailed("未找到可用的 VOC 分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
            )
            result = result.model_copy(
                update={
                    "summary": "以下为样本内功能需求与 VOC 观察结果，意愿强度仅取原文显式表达，结论仅代表本次公开样本。",
                    "metrics": {
                        "threshold_met": True,
                        "llm_degraded": bool(ctx.task.get("llm_degraded")),
                    },
                }
            )
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成 VOC 报告结构、需求分层与优先级", 94
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={
                "needs": sum(
                    1 for section in result.sections for _item in section.items
                )
            },
        )


def _match_need_topics(
    need_topics: list[str], entries: list[dict[str, Any]], index: EvidenceIndex
) -> tuple[list[str], list[str]]:
    if not need_topics:
        return [], []
    haystack_parts: list[str] = []
    for entry in entries:
        haystack_parts.append(str(entry.get("topic") or ""))
        haystack_parts.append(str(entry.get("need") or ""))
        for ev in entry.get("evidence") or []:
            haystack_parts.append(index.source_text(ev.type, ev.platform, ev.id) or ev.quote)
    haystack = normalize_for_match(" ".join(haystack_parts))
    matched: list[str] = []
    unmatched: list[str] = []
    for topic in need_topics:
        norm = normalize_for_match(topic)
        if norm and norm in haystack:
            matched.append(topic)
        else:
            unmatched.append(topic)
    return matched, unmatched


__all__ = [
    "VocStrategy",
    "VocExtractionResult",
    "VocItemSchema",
    "VOC_NEED_TYPES",
    "NEED_TYPE_LABELS",
    "VOC_PRIORITY_WEIGHTS",
    "canonical_need_type",
    "detect_willingness",
    "resolve_need_type",
]
