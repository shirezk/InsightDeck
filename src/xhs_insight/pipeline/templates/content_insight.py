"""content_insight（内容选题与爆款拆解）模板策略：抽取 + 证据校验 + 同平台互动口径与降级。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.prompts import (
    CONTENT_INSIGHT_SCHEMA_SUMMARY,
    build_content_insight_extract_messages,
)
from ...models import (
    CorpusTag,
    Evidence,
    Note,
    Comment,
    TemplateItem,
    TemplateResult,
    TemplateSection,
    platform_label,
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
from .faq import classify_question

TITLE_PATTERNS = (
    "测评",
    "避雷",
    "对比",
    "清单",
    "教程",
    "避坑",
    "价格",
    "真实体验",
    "其他",
)

TITLE_PATTERN_LABELS = {
    "测评": "测评",
    "避雷": "避雷",
    "对比": "对比",
    "清单": "清单",
    "教程": "教程",
    "避坑": "避坑",
    "价格": "价格",
    "真实体验": "真实体验",
    "其他": "其他",
}

PATTERN_ALIASES = {
    "测评": "测评",
    "评测": "测评",
    "实测": "测评",
    "开箱": "测评",
    "体验测评": "测评",
    "review": "测评",
    "避雷": "避雷",
    "劝退": "避雷",
    "拔草": "避雷",
    "踩雷": "避雷",
    "不推荐": "避雷",
    "对比": "对比",
    "比较": "对比",
    "vs": "对比",
    "选购对比": "对比",
    "横向对比": "对比",
    "清单": "清单",
    "合集": "清单",
    "盘点": "清单",
    "推荐清单": "清单",
    "好物清单": "清单",
    "教程": "教程",
    "攻略": "教程",
    "教学": "教程",
    "安装教程": "教程",
    "避坑": "避坑",
    "避坑指南": "避坑",
    "防坑": "避坑",
    "价格": "价格",
    "性价比": "价格",
    "省钱": "价格",
    "优惠": "价格",
    "预算": "价格",
    "真实体验": "真实体验",
    "真实感受": "真实体验",
    "使用体验": "真实体验",
    "体验": "真实体验",
    "亲测": "真实体验",
    "真实": "真实体验",
}

PATTERN_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("避雷", ("避雷", "劝退", "拔草", "踩雷", "别买", "不要买")),
    ("避坑", ("避坑", "防坑")),
    ("对比", ("对比", "比较", "vs", "VS", "PK", "哪个好", "怎么选")),
    ("清单", ("清单", "合集", "盘点", "整理")),
    ("教程", ("教程", "攻略", "步骤", "怎么用", "如何")),
    ("测评", ("测评", "评测", "实测", "开箱")),
    ("价格", ("价格", "性价比", "多少钱", "省钱", "优惠", "预算")),
    ("真实体验", ("真实体验", "体验", "亲测", "使用感受", "用了")),
)

PATTERN_ANGLES = {
    "测评": "真实测评类选题",
    "避雷": "避雷劝退类选题",
    "对比": "多款对比类选题",
    "清单": "清单合集类选题",
    "教程": "教程攻略类选题",
    "避坑": "避坑指南类选题",
    "价格": "价格性价比类选题",
    "真实体验": "真实体验分享类选题",
    "其他": "主题分享类选题",
}

QUESTION_MARKERS = (
    "?",
    "？",
    "吗",
    "怎么",
    "怎样",
    "如何",
    "为什么",
    "为啥",
    "哪款",
    "哪个",
    "有没有",
    "是不是",
    "能不能",
    "可不可以",
    "多少钱",
    "多久",
    "多大",
    "求问",
    "请问",
    "想问",
    "纠结",
    "适合吗",
    "好用吗",
    "值得买吗",
)

POSITIVE_WORDS = ("推荐", "值得", "好用", "不错", "满意", "回购", "入手", "喜欢", "省钱", "划算")
NEGATIVE_WORDS = ("别买", "不要买", "避雷", "劝退", "踩雷", "不推荐", "失望", "后悔", "太贵", "不值", "难用")

_SENTENCE_SPLIT_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")
_PLATFORM_VIDEO_TYPES = ("video", "bilibili", "视频")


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


def _platform_of(value: Any) -> str:
    return (str(value or "xiaohongshu").strip().lower() or "xiaohongshu")


def canonical_title_pattern(value: Any, *, fallback_text: str = "") -> str:
    raw = _clean_text(value, max_len=40)
    if raw:
        if raw in TITLE_PATTERNS:
            return raw
        norm = normalize_for_match(raw)
        for alias, canonical in PATTERN_ALIASES.items():
            if normalize_for_match(alias) == norm:
                return canonical
        for alias, canonical in PATTERN_ALIASES.items():
            alias_norm = normalize_for_match(alias)
            if alias_norm and (alias_norm in norm or norm in alias_norm):
                return canonical
    text = _clean_text(fallback_text, max_len=240)
    if text:
        haystack = normalize_for_match(text)
        for pattern, keywords in PATTERN_KEYWORDS:
            for keyword in keywords:
                if normalize_for_match(keyword) in haystack:
                    return pattern
    return "其他"


def _canonical_structure(raw: Any) -> dict[str, str]:
    keys = ("opening", "comparison_object", "verification", "conclusion")
    result = {key: "" for key in keys}
    if isinstance(raw, dict):
        for key in keys:
            result[key] = _clean_text(raw.get(key), max_len=40)
    elif isinstance(raw, str):
        text = _clean_text(raw, max_len=120)
        if text:
            result["conclusion"] = text
    return result


def _rule_structure(text: str, pattern: str) -> dict[str, str]:
    haystack = _clean_text(text, max_len=400)
    norm = normalize_for_match(haystack)
    opening = "疑问式开头" if _looks_like_question(haystack[:80]) else "陈述式开头"
    comparison_object = ""
    if any(word in norm for word in ("对比", "vs", "pk", "哪个好", "怎么选", "比较")):
        comparison_object = "提及对比对象"
    verification = "文本分享"
    if any(word in norm for word in ("实测", "测评", "评测", "测试", "用了", "体验", "开箱")):
        verification = "实际使用/测评验证"
    elif pattern in ("教程", "清单", "避坑", "避雷"):
        verification = "经验或要点整理"
    conclusion = "中性分享"
    if any(word in haystack for word in POSITIVE_WORDS) and not any(
        word in haystack for word in NEGATIVE_WORDS
    ):
        conclusion = "推荐倾向"
    elif any(word in haystack for word in NEGATIVE_WORDS):
        conclusion = "避雷/不推荐倾向"
    return {
        "opening": opening,
        "comparison_object": comparison_object,
        "verification": verification,
        "conclusion": conclusion,
    }


def _looks_like_question(text: str) -> bool:
    cleaned = _clean_text(text, max_len=240)
    if not cleaned:
        return False
    norm = normalize_for_match(cleaned)
    return any(normalize_for_match(marker) in norm for marker in QUESTION_MARKERS)


def _question_bigrams(text: str) -> set[str]:
    norm = normalize_for_match(text)
    norm = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", norm)
    if len(norm) < 2:
        return set()
    return {norm[index:index + 2] for index in range(len(norm) - 1)}


def _question_grounded(question: str, source_texts: list[str]) -> bool:
    norm_q = normalize_for_match(question)
    source_norms = [normalize_for_match(text) for text in source_texts if text]
    if not source_norms:
        return False
    if norm_q and any(norm_q in source for source in source_norms):
        return True
    bigrams = _question_bigrams(question)
    if not bigrams:
        return False
    combined = " ".join(source_norms)
    overlap = sum(1 for gram in bigrams if gram in combined)
    return overlap >= 2 or overlap / len(bigrams) >= 0.34


def _fallback_quote(text: str, *, max_len: int = 100) -> str:
    cleaned = _clean_text(text, max_len=max_len)
    if len(normalize_for_match(cleaned)) < 2:
        return ""
    return cleaned


def _note_text(note: Note) -> str:
    return "\n".join(
        part for part in (note.title or "", note.content or "", note.transcript or "") if part
    )


def _note_is_video(note: Note) -> bool:
    content_type = (note.content_type or "").strip().lower()
    platform = _platform_of(note.platform)
    return content_type in _PLATFORM_VIDEO_TYPES or platform == "bilibili"


def _note_rank_maps(notes: list[Note]) -> tuple[dict[tuple[str, str], int], dict[str, int], dict[str, list[dict[str, Any]]]]:
    note_rank: dict[tuple[str, str], int] = {}
    platform_totals: dict[str, int] = {}
    rankings: dict[str, list[dict[str, Any]]] = {}
    by_platform: dict[str, list[Note]] = {}
    for note in notes:
        by_platform.setdefault(_platform_of(note.platform), []).append(note)
    for platform, items in by_platform.items():
        ordered = sorted(
            items,
            key=lambda item: (-int(item.liked or 0), -int(item.collected or 0), -int(item.commented or 0), item.note_id),
        )
        platform_totals[platform] = len(ordered)
        rankings[platform] = [
            {
                "note_id": note.note_id,
                "rank": position,
                "liked": int(note.liked or 0),
                "collected": int(note.collected or 0),
                "commented": int(note.commented or 0),
                "platform_rank_total": len(ordered),
            }
            for position, note in enumerate(ordered[:5], start=1)
        ]
        for position, note in enumerate(ordered, start=1):
            note_rank[(platform, note.note_id)] = position
    return note_rank, platform_totals, rankings


def _interaction_by_platform(
    evidence: list[Evidence],
    notes_by_key: dict[tuple[str, str], Note],
    comments_by_key: dict[tuple[str, str], Comment],
) -> dict[str, dict[str, Any]]:
    """只按平台分别统计原始互动字段，绝不跨平台相加。"""
    notes_by_platform: dict[str, list[Note]] = {}
    comments_by_platform: dict[str, list[Comment]] = {}
    for ev in evidence:
        platform = _platform_of(ev.platform)
        if ev.type == "note":
            note = notes_by_key.get((platform, ev.id))
            if note is not None:
                notes_by_platform.setdefault(platform, []).append(note)
        elif ev.type == "comment":
            comment = comments_by_key.get((platform, ev.id))
            if comment is not None:
                comments_by_platform.setdefault(platform, []).append(comment)
    platforms = list(dict.fromkeys([*notes_by_platform.keys(), *comments_by_platform.keys()]))
    result: dict[str, dict[str, Any]] = {}
    for platform in platforms:
        pnotes = notes_by_platform.get(platform, [])
        pcomments = comments_by_platform.get(platform, [])
        entry: dict[str, Any] = {
            "platform": platform,
            "platform_label": platform_label(platform),
            "note_count": len(pnotes),
            "comment_count": len(pcomments),
            "scope": "same_platform_only",
        }
        if pnotes:
            entry["avg_liked"] = round(sum(int(n.liked or 0) for n in pnotes) / len(pnotes), 1)
            entry["avg_collected"] = round(sum(int(n.collected or 0) for n in pnotes) / len(pnotes), 1)
            entry["avg_commented"] = round(sum(int(n.commented or 0) for n in pnotes) / len(pnotes), 1)
        else:
            entry["avg_liked"] = None
            entry["avg_collected"] = None
            entry["avg_commented"] = None
        if pcomments:
            entry["avg_comment_likes"] = round(
                sum(int(c.like_count or 0) for c in pcomments) / len(pcomments), 1
            )
        else:
            entry["avg_comment_likes"] = None
        result[platform] = entry
    return result


def _interaction_summary(
    interaction: dict[str, dict[str, Any]],
    note_rank: dict[tuple[str, str], int],
    evidence: list[Evidence],
    platform_totals: dict[str, int],
) -> str:
    if not interaction:
        return ""
    parts: list[str] = []
    for platform, info in interaction.items():
        label = info.get("platform_label") or platform_label(platform)
        notes_detail = [
            note_rank.get((platform, ev.id))
            for ev in evidence
            if ev.type == "note" and _platform_of(ev.platform) == platform
        ]
        ranks = [rank for rank in notes_detail if isinstance(rank, int)]
        text = f"{label}站内：笔记 {info.get('note_count', 0)} 篇"
        if info.get("avg_liked") is not None:
            text += (
                f"，平均点赞 {info.get('avg_liked')}、平均收藏 {info.get('avg_collected')}、"
                f"平均评论 {info.get('avg_commented')}"
            )
        if info.get("avg_comment_likes") is not None:
            text += f"，评论平均点赞 {info.get('avg_comment_likes')}"
        if ranks:
            text += f"，平台内排名最高第 {min(ranks)}/{platform_totals.get(platform, len(ranks))}"
        text += "（仅同平台比较）"
        parts.append(text)
    return "；".join(parts)


class ContentInsightItemSchema(BaseModel):
    """单条内容选题特征抽取结构（宽容解析，结构异常或证据无效的单条会被丢弃）。"""

    model_config = ConfigDict(extra="ignore")

    angle: Any = ""
    title_pattern: Any = ""
    structure: Any = None
    interaction_note: Any = ""
    platform: Any = ""
    evidence: Any = None


class ContentInsightQuestionSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    question: Any = ""
    platform: Any = ""
    evidence: Any = None


class ContentInsightExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    items: list[Any] = Field(default_factory=list)
    comment_questions: list[Any] = Field(default_factory=list)


class ContentInsightStrategy(TemplateStrategy):
    template_id = "content_insight"

    section_order = (
        ("angles", "选题角度"),
        ("title_patterns", "标题模式"),
        ("structures", "内容结构"),
        ("comment_questions", "评论区问题"),
        ("platform_notes", "平台差异"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        content_types = as_str_list(
            ctx.params.get("content_types"), max_items=4, max_length=20
        )
        focus = _clean_text(ctx.params.get("focus"), max_len=40)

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
        question_entries: list[dict[str, Any]] = []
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
                    item = ContentInsightItemSchema.model_validate(raw)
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
                source_texts = [
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in validation.kept
                ]
                combined_source = " ".join(source_texts)
                pattern = canonical_title_pattern(
                    item.title_pattern, fallback_text=combined_source
                )
                angle = _clean_text(item.angle, max_len=40) or PATTERN_ANGLES[pattern]
                structure = _canonical_structure(item.structure)
                if not any(structure.values()):
                    structure = _rule_structure(combined_source, pattern)
                platform = _platform_of(
                    _clean_text(item.platform, max_len=20) or validation.kept[0].platform
                )
                entries.append(
                    {
                        "angle": angle,
                        "title_pattern": pattern,
                        "structure": structure,
                        "interaction_note": _clean_text(item.interaction_note, max_len=80),
                        "platform": platform,
                        "evidence": validation.kept,
                        "valid_count": len(validation.kept),
                        "raw_total": validation.total,
                        "source": "llm",
                    }
                )

        def consume_questions(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = ContentInsightQuestionSchema.model_validate(raw)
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
                question = _clean_text(item.question, max_len=80)
                if len(normalize_for_match(question)) < 2 or not _looks_like_question(question):
                    dropped_items += 1
                    continue
                source_texts = [
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in validation.kept
                ]
                if not _question_grounded(question, source_texts):
                    dropped_items += 1
                    continue
                _qtype, intent_key, intent_label = classify_question(question)
                question_entries.append(
                    {
                        "question": question,
                        "intent_key": intent_key,
                        "intent_label": intent_label,
                        "platform": _platform_of(validation.kept[0].platform),
                        "evidence": validation.kept,
                        "valid_count": len(validation.kept),
                        "raw_total": validation.total,
                        "source": "llm",
                    }
                )

        def consume_parsed(parsed: Any) -> None:
            consume_items(parsed.items)
            consume_questions(parsed.comment_questions)

        extraction = await run_chunk_extraction(
            ctx,
            progress_label="内容选题抽取",
            chunks=corpus.chunks,
            build_messages=lambda chunk: build_content_insight_extract_messages(
                ctx.request.keyword,
                chunk.chunk_id,
                chunk.text,
                content_types,
                focus,
            ),
            model_cls=ContentInsightExtractionResult,
            schema_summary=CONTENT_INSIGHT_SCHEMA_SUMMARY,
            on_parsed=consume_parsed,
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
            or (llm_degraded and not (entries or question_entries))
            or (
                not entries
                and not question_entries
                and invalid_evidence_count > 0
            )
        )
        fallback_entry_count = 0
        if need_fallback:
            fallback_used = True
            llm_degraded = True
            fallback_entries, fallback_questions = self._deterministic_entries(
                index, ctx.notes, ctx.comments, content_types, focus
            )
            fallback_entry_count = len(fallback_entries) + len(fallback_questions)
            entries.extend(fallback_entries)
            question_entries.extend(fallback_questions)

        evidence_all_invalid = (
            not entries
            and not question_entries
            and invalid_evidence_count > 0
            and not fallback_used
            and bool(raw_evidence_total)
        )
        if evidence_all_invalid:
            llm_degraded = True

        ctx.emit("analyze", "选题角度、标题模式与同平台互动口径整理", 84)
        result, tags = self._aggregate(
            ctx,
            entries=entries,
            question_entries=question_entries,
            index=index,
            notes=list(ctx.notes or []),
            comments=list(ctx.comments or []),
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            missing=list(check.missing or []),
            min_evidence=min_evidence,
            content_types=content_types,
            focus=focus,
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
        ctx.emit("analyze", f"完成：{len(findings)} 条内容选题发现", 92)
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
        index: EvidenceIndex,
        notes: list[Note],
        comments: list[Comment],
        content_types: list[str],
        focus: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        entries: list[dict[str, Any]] = []
        questions: list[dict[str, Any]] = []
        seen_note: set[tuple[str, str]] = set()
        focus_norm = normalize_for_match(focus)
        note_by_key = {
            (_platform_of(note.platform), note.note_id): note for note in notes
        }
        for note in notes:
            platform = _platform_of(note.platform)
            text = _note_text(note)
            quote = _fallback_quote(note.title or note.content or note.transcript or "")
            if not quote:
                quote = _fallback_quote(text)
            if not text or not quote:
                continue
            key = (platform, note.note_id)
            if key in seen_note:
                continue
            seen_note.add(key)
            pattern = canonical_title_pattern("", fallback_text=note.title or text)
            rule_pattern = _rule_pattern_from_title(note.title)
            if rule_pattern != "其他":
                pattern = rule_pattern
            structure = _rule_structure(text, pattern)
            angle = (
                focus
                if focus_norm and focus_norm in normalize_for_match(text)
                else PATTERN_ANGLES[pattern]
            )
            entries.append(
                {
                    "angle": angle,
                    "title_pattern": pattern,
                    "structure": structure,
                    "interaction_note": "",
                    "platform": platform,
                    "evidence": [
                        Evidence(
                            type="note",
                            id=note.note_id,
                            platform=platform,
                            quote=quote[:200],
                        )
                    ],
                    "valid_count": 1,
                    "raw_total": 1,
                    "source": "rule",
                }
            )
        comment_platform = {
            comment.comment_id: _platform_of(comment.platform) for comment in comments
        }
        seen_question: set[tuple[str, str, str]] = set()
        for (item_type, platform, item_id), text in index.entries.items():
            if item_type != "comment" or not text:
                continue
            platform = _platform_of(platform)
            for segment in _split_segments(text):
                question = _clean_text(segment, max_len=80)
                if len(normalize_for_match(question)) < 2 or not _looks_like_question(question):
                    continue
                dedupe_key = (platform, item_id, normalize_for_match(question))
                if dedupe_key in seen_question:
                    continue
                seen_question.add(dedupe_key)
                _qtype, intent_key, intent_label = classify_question(question)
                questions.append(
                    {
                        "question": question,
                        "intent_key": intent_key,
                        "intent_label": intent_label,
                        "platform": platform,
                        "evidence": [
                            Evidence(
                                type="comment",
                                id=item_id,
                                platform=comment_platform.get(item_id, platform),
                                quote=segment.strip()[:200],
                            )
                        ],
                        "valid_count": 1,
                        "raw_total": 1,
                        "source": "rule",
                    }
                )
                break
        return entries, questions

    # ---------- 确定性聚合 ----------

    def _aggregate(
        self,
        ctx: TemplateRunContext,
        *,
        entries: list[dict[str, Any]],
        question_entries: list[dict[str, Any]],
        index: EvidenceIndex,
        notes: list[Note],
        comments: list[Comment],
        samples: dict[str, Any],
        thresholds: dict[str, Any],
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        content_types: list[str],
        focus: str,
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
        notes_by_key = {
            (_platform_of(note.platform), note.note_id): note for note in notes
        }
        comments_by_key = {
            (_platform_of(comment.platform), comment.comment_id): comment
            for comment in comments
            if not comment.is_noise
        }
        note_rank, platform_totals, platform_rankings = _note_rank_maps(notes)
        missing_transcript_notes = [
            note for note in notes if _note_is_video(note) and not (note.transcript or "").strip()
        ]
        missing_transcript_count = len(missing_transcript_notes)

        section_items: dict[str, list[TemplateItem]] = {
            key: [] for key, _title in self.section_order
        }
        observation_count = 0
        main_count = 0

        def add_item(section_key: str, item: TemplateItem) -> None:
            nonlocal observation_count, main_count
            if item.payload.get("in_main_rank"):
                main_count += 1
            else:
                observation_count += 1
            section_items.setdefault(section_key, []).append(item)

        def tier_for(independent: int) -> tuple[bool, str]:
            in_main = threshold_met and independent >= min_evidence
            return in_main, ("主排行" if in_main else "样本观察")

        # 1) 选题角度
        angle_groups: dict[str, list[dict[str, Any]]] = {}
        angle_labels: dict[str, str] = {}
        for entry in entries:
            angle = _clean_text(entry.get("angle"), max_len=40) or PATTERN_ANGLES.get(
                str(entry.get("title_pattern") or "其他"), "主题分享类选题"
            )
            key = normalize_for_match(angle)
            if not key:
                continue
            angle_groups.setdefault(key, []).append(entry)
            angle_labels.setdefault(key, angle)
        for key, group in angle_groups.items():
            evidence = dedupe_evidence(ev for entry in group for ev in entry["evidence"])
            if not evidence:
                continue
            independent = len(evidence)
            in_main, tier_label = tier_for(independent)
            interaction = _interaction_by_platform(evidence, notes_by_key, comments_by_key)
            interaction_summary = _interaction_summary(
                interaction, note_rank, evidence, platform_totals
            )
            platforms = platform_distribution(evidence)
            pattern_counts: dict[str, int] = {}
            for entry in group:
                pattern = str(entry.get("title_pattern") or "其他")
                pattern_counts[pattern] = pattern_counts.get(pattern, 0) + 1
            top_patterns = [
                pattern
                for pattern, _count in sorted(
                    pattern_counts.items(), key=lambda pair: (-pair[1], pair[0])
                )
            ]
            summary = (
                f"选题角度：{angle_labels[key]}；独立证据 {independent} 条；"
                f"常见标题模式：{'、'.join(top_patterns[:3]) or '—'}。"
            )
            if interaction_summary:
                summary += f"同平台互动：{interaction_summary}。"
            if not in_main:
                reason = "样本量未达门槛" if not threshold_met else f"独立证据不足 {min_evidence} 条"
                summary += f"（样本观察：{reason}）"
            payload = {
                "angle": angle_labels[key],
                "title_patterns": top_patterns[:4],
                "focus": focus,
                "interaction_note": interaction_summary,
                "interaction_by_platform": interaction,
                "interaction_scope": "same_platform_only",
                "platform_distribution": platforms,
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "entry_count": len(group),
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label],
            }
            add_item(
                "angles",
                TemplateItem(
                    item_key=stable_key("content-insight-angle", key),
                    item_type="angle",
                    title=angle_labels[key],
                    summary=summary,
                    entity=focus,
                    category="选题角度",
                    frequency=independent,
                    payload=payload,
                    evidence=evidence[:20],
                    tags=[tier_label],
                ),
            )

        # 2) 标题模式
        pattern_groups: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            pattern = canonical_title_pattern(entry.get("title_pattern"))
            pattern_groups.setdefault(pattern, []).append(entry)
        for pattern in TITLE_PATTERNS:
            group = pattern_groups.get(pattern)
            if not group:
                continue
            evidence = dedupe_evidence(ev for entry in group for ev in entry["evidence"])
            if not evidence:
                continue
            independent = len(evidence)
            in_main, tier_label = tier_for(independent)
            interaction = _interaction_by_platform(evidence, notes_by_key, comments_by_key)
            interaction_summary = _interaction_summary(
                interaction, note_rank, evidence, platform_totals
            )
            platforms = platform_distribution(evidence)
            title_examples: list[str] = []
            for ev in evidence:
                if ev.type != "note":
                    continue
                note = notes_by_key.get((_platform_of(ev.platform), ev.id))
                if note is None:
                    continue
                example = _clean_text(note.title or note.content, max_len=30)
                if example and example not in title_examples:
                    title_examples.append(example)
                if len(title_examples) >= 3:
                    break
            summary = (
                f"标题模式「{TITLE_PATTERN_LABELS.get(pattern, pattern)}」：独立证据 {independent} 条"
                f"（{len(group)} 条抽取记录）。"
            )
            if title_examples:
                summary += f"短标题样例：{'；'.join(title_examples[:2])}。"
            if interaction_summary:
                summary += f"同平台互动：{interaction_summary}。"
            if not in_main:
                reason = "样本量未达门槛" if not threshold_met else f"独立证据不足 {min_evidence} 条"
                summary += f"（样本观察：{reason}）"
            payload = {
                "title_pattern": pattern,
                "title_pattern_label": TITLE_PATTERN_LABELS.get(pattern, pattern),
                "title_examples": title_examples,
                "interaction_note": interaction_summary,
                "interaction_by_platform": interaction,
                "interaction_scope": "same_platform_only",
                "platform_distribution": platforms,
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "entry_count": len(group),
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label],
            }
            add_item(
                "title_patterns",
                TemplateItem(
                    item_key=stable_key("content-insight-pattern", pattern),
                    item_type="title_pattern",
                    title=TITLE_PATTERN_LABELS.get(pattern, pattern),
                    summary=summary,
                    entity=pattern,
                    category="标题模式",
                    frequency=independent,
                    payload=payload,
                    evidence=evidence[:20],
                    tags=[tier_label],
                ),
            )

        # 3) 内容结构
        structure_groups: dict[str, list[dict[str, Any]]] = {}
        structure_components: dict[str, dict[str, str]] = {}
        for entry in entries:
            structure = _canonical_structure(entry.get("structure"))
            signature = "|".join(
                normalize_for_match(structure.get(key, ""))
                for key in ("opening", "comparison_object", "verification", "conclusion")
            )
            if not signature.replace("|", ""):
                structure = {"opening": "未标注结构", "comparison_object": "", "verification": "", "conclusion": ""}
                signature = normalize_for_match("未标注结构")
            structure_groups.setdefault(signature, []).append(entry)
            structure_components.setdefault(signature, structure)
        for signature, group in structure_groups.items():
            evidence = dedupe_evidence(ev for entry in group for ev in entry["evidence"])
            if not evidence:
                continue
            independent = len(evidence)
            in_main, tier_label = tier_for(independent)
            components = structure_components[signature]
            labels = [
                components.get(key, "")
                for key in ("opening", "comparison_object", "verification", "conclusion")
                if components.get(key)
            ]
            title = "；".join(labels)[:60] or "未标注结构"
            platforms = platform_distribution(evidence)
            summary = (
                f"内容结构：开头「{components.get('opening') or '未标注'}」"
                f"、对比对象「{components.get('comparison_object') or '无'}」"
                f"、验证方式「{components.get('verification') or '未标注'}」"
                f"、结论类型「{components.get('conclusion') or '未标注'}」；独立证据 {independent} 条。"
            )
            if not in_main:
                reason = "样本量未达门槛" if not threshold_met else f"独立证据不足 {min_evidence} 条"
                summary += f"（样本观察：{reason}）"
            payload = {
                "structure": components,
                "structure_labels": labels,
                "opening": components.get("opening", ""),
                "comparison_object": components.get("comparison_object", ""),
                "verification": components.get("verification", ""),
                "conclusion": components.get("conclusion", ""),
                "platform_distribution": platforms,
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "entry_count": len(group),
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label],
            }
            add_item(
                "structures",
                TemplateItem(
                    item_key=stable_key("content-insight-structure", signature),
                    item_type="structure",
                    title=title,
                    summary=summary,
                    entity="",
                    category="内容结构",
                    frequency=independent,
                    payload=payload,
                    evidence=evidence[:20],
                    tags=[tier_label],
                ),
            )

        # 4) 评论区问题
        question_groups: dict[str, list[dict[str, Any]]] = {}
        for entry in question_entries:
            key = str(entry.get("intent_key") or normalize_for_match(entry.get("question")))
            question_groups.setdefault(key, []).append(entry)
        for key, group in question_groups.items():
            evidence = dedupe_evidence(ev for entry in group for ev in entry["evidence"])
            if not evidence:
                continue
            independent = len(evidence)
            in_main, tier_label = tier_for(independent)
            variant_counts: dict[str, list[Any]] = {}
            for position, entry in enumerate(group):
                question = _clean_text(entry.get("question"), max_len=80)
                norm = normalize_for_match(question)
                if not norm:
                    continue
                slot = variant_counts.get(norm)
                if slot is None:
                    variant_counts[norm] = [question, 1, position]
                else:
                    slot[1] += 1
            if variant_counts:
                representative = max(
                    variant_counts.values(), key=lambda slot: (slot[1], -slot[2])
                )[0]
            else:
                representative = _clean_text(group[0].get("question"), max_len=80)
            variants = [slot[0] for slot in variant_counts.values()][:5]
            platforms = platform_distribution(evidence)
            intent_label = _clean_text(group[0].get("intent_label"), max_len=40) or "评论疑问"
            summary = (
                f"评论区高频问题：{representative}（{len(variants)} 种问法、"
                f"{independent} 条独立评论证据；意图：{intent_label}）。"
            )
            if not in_main:
                reason = "样本量未达门槛" if not threshold_met else f"独立证据不足 {min_evidence} 条"
                summary += f"（样本观察：{reason}）"
            payload = {
                "question": representative,
                "question_variants": variants,
                "intent": intent_label,
                "intent_key": key,
                "platform_distribution": platforms,
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "entry_count": len(group),
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label, "评论区问题"],
            }
            add_item(
                "comment_questions",
                TemplateItem(
                    item_key=stable_key("content-insight-question", key),
                    title=representative,
                    item_type="comment_question",
                    summary=summary,
                    entity="",
                    category="评论区问题",
                    frequency=independent,
                    payload=payload,
                    evidence=evidence[:20],
                    tags=[tier_label, "评论区问题"],
                ),
            )

        # 5) 平台差异（同平台互动口径）
        entries_by_platform: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            seen_platforms: set[str] = set()
            for ev in entry["evidence"]:
                platform = _platform_of(ev.platform)
                if platform in seen_platforms:
                    continue
                seen_platforms.add(platform)
                entries_by_platform.setdefault(platform, []).append(entry)
        question_by_platform: dict[str, list[dict[str, Any]]] = {}
        for entry in question_entries:
            for ev in entry["evidence"]:
                question_by_platform.setdefault(_platform_of(ev.platform), []).append(entry)
        platforms_order: list[str] = []
        for note in notes:
            platform = _platform_of(note.platform)
            if platform not in platforms_order:
                platforms_order.append(platform)
        for comment in comments:
            if comment.is_noise:
                continue
            platform = _platform_of(comment.platform)
            if platform not in platforms_order:
                platforms_order.append(platform)
        for platform in platforms_order:
            pnotes = [note for note in notes if _platform_of(note.platform) == platform]
            pcomments = [
                comment
                for comment in comments
                if not comment.is_noise and _platform_of(comment.platform) == platform
            ]
            if not pnotes and not pcomments:
                continue
            platform_evidence: list[Evidence] = []
            sorted_notes = sorted(
                pnotes,
                key=lambda note: (-int(note.liked or 0), -int(note.collected or 0), -int(note.commented or 0), note.note_id),
            )
            for note in sorted_notes[:10]:
                quote = _fallback_quote(note.title or note.content or note.transcript or "")
                if quote:
                    platform_evidence.append(
                        Evidence(type="note", id=note.note_id, platform=platform, quote=quote)
                    )
            for comment in pcomments[:5]:
                quote = _fallback_quote(comment.content or "", max_len=100)
                if quote:
                    platform_evidence.append(
                        Evidence(type="comment", id=comment.comment_id, platform=platform, quote=quote)
                    )
            platform_evidence = dedupe_evidence(platform_evidence)
            independent = len(platform_evidence)
            if independent == 0:
                continue
            in_main, tier_label = tier_for(independent)
            pattern_counts: dict[str, int] = {}
            for note in pnotes:
                pattern = _rule_pattern_from_title(note.title)
                if pattern == "其他":
                    pattern = canonical_title_pattern("", fallback_text=note.title or _note_text(note))
                pattern_counts[pattern] = pattern_counts.get(pattern, 0) + 1
            top_patterns = [
                pattern
                for pattern, _count in sorted(
                    pattern_counts.items(), key=lambda pair: (-pair[1], pair[0])
                )
            ]
            angle_counts: dict[str, int] = {}
            for entry in entries_by_platform.get(platform, []):
                angle = _clean_text(entry.get("angle"), max_len=40)
                if angle:
                    angle_counts[angle] = angle_counts.get(angle, 0) + 1
            for pattern, count in pattern_counts.items():
                angle_counts.setdefault(PATTERN_ANGLES.get(pattern, "主题分享类选题"), 0)
                if not entries_by_platform.get(platform):
                    angle_counts[PATTERN_ANGLES.get(pattern, "主题分享类选题")] += count
            top_angles = [
                angle
                for angle, _count in sorted(angle_counts.items(), key=lambda pair: (-pair[1], pair[0]))
            ][:3]
            question_labels: dict[str, int] = {}
            for entry in question_by_platform.get(platform, []):
                label = _clean_text(entry.get("intent_label"), max_len=40) or "评论疑问"
                question_labels[label] = question_labels.get(label, 0) + 1
            top_questions = [
                label
                for label, _count in sorted(question_labels.items(), key=lambda pair: (-pair[1], pair[0]))
            ][:3]
            interaction = _interaction_by_platform(platform_evidence, notes_by_key, comments_by_key)
            p_interaction = interaction.get(platform, {})
            interaction_text = ""
            if p_interaction.get("avg_liked") is not None:
                interaction_text = (
                    f"{platform_label(platform)}站内均值：平均点赞 {p_interaction.get('avg_liked')}、"
                    f"平均收藏 {p_interaction.get('avg_collected')}、平均评论 {p_interaction.get('avg_commented')}"
                    "（仅同平台比较，不跨平台相加）"
                )
            elif p_interaction.get("avg_comment_likes") is not None:
                interaction_text = (
                    f"{platform_label(platform)}站内评论平均点赞 {p_interaction.get('avg_comment_likes')}"
                    "（仅同平台比较，不跨平台相加）"
                )
            else:
                interaction_text = "暂无可用互动字段，仅按文本主题展示"
            missing_transcript = sum(
                1 for note in pnotes if _note_is_video(note) and not (note.transcript or "").strip()
            )
            common_expression = (
                f"{platform_label(platform)}样本共 {len(pnotes)} 篇笔记、{len(pcomments)} 条有效评论；"
                f"常见标题模式：{'、'.join(top_patterns[:3]) or '—'}；"
                f"高频选题角度：{'、'.join(top_angles[:3]) or '—'}；"
                f"评论区常见疑问：{'、'.join(top_questions) or '未形成高频问题'}。"
            )
            if missing_transcript:
                common_expression += f"其中 {missing_transcript} 篇视频笔记缺少字幕，仅基于标题、正文与评论分析。"
            summary = common_expression + interaction_text + "。"
            if not in_main:
                reason = "样本量未达门槛" if not threshold_met else f"独立证据不足 {min_evidence} 条"
                summary += f"（样本观察：{reason}）"
            payload = {
                "platform": platform,
                "platform_label": platform_label(platform),
                "note_count": len(pnotes),
                "comment_count": len(pcomments),
                "top_title_patterns": top_patterns[:5],
                "title_pattern_counts": pattern_counts,
                "top_angles": top_angles[:3],
                "common_expression": common_expression,
                "interaction_summary": interaction_text,
                "interaction_by_platform": interaction,
                "missing_transcript_count": missing_transcript,
                "top_notes": platform_rankings.get(platform, []),
                "platform_distribution": {platform: independent},
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label, "平台差异"],
            }
            add_item(
                "platform_notes",
                TemplateItem(
                    item_key=stable_key("content-insight-platform", platform),
                    item_type="platform_note",
                    title=platform_label(platform),
                    summary=summary,
                    entity=platform_label(platform),
                    category="平台差异",
                    frequency=independent,
                    payload=payload,
                    evidence=platform_evidence[:20],
                    tags=[tier_label, "平台差异"],
                ),
            )

        sections: list[TemplateSection] = []
        section_counts: dict[str, int] = {}
        all_items: list[TemplateItem] = []
        for key, title in self.section_order:
            items = sorted(
                section_items.get(key, []),
                key=lambda item: (
                    0 if item.payload.get("in_main_rank") else 1,
                    -int(item.frequency or 0),
                    item.title.casefold(),
                ),
            )
            section_counts[key] = len(items)
            all_items.extend(items)
            sections.append(TemplateSection(key=key, title=title, items=items))

        matched_content_types, unmatched_content_types = _match_content_types(
            content_types, notes, entries
        )
        no_content_findings = not entries and not question_entries
        metrics: dict[str, Any] = {
            "notes": samples["notes"],
            "comments": samples["comments"],
            "platforms": samples["platforms"],
            "total_platforms": total_platforms,
            "content_types": list(content_types),
            "matched_content_types": matched_content_types,
            "unmatched_content_types": unmatched_content_types,
            "focus": focus,
            "threshold_met": threshold_met,
            "missing_thresholds": list(missing or []),
            "min_evidence_per_item": min_evidence,
            "section_counts": section_counts,
            "angle_count": section_counts.get("angles", 0),
            "title_pattern_count": section_counts.get("title_patterns", 0),
            "structure_count": section_counts.get("structures", 0),
            "comment_question_count": section_counts.get("comment_questions", 0),
            "platform_note_count": section_counts.get("platform_notes", 0),
            "main_count": main_count,
            "observation_count": observation_count,
            "no_content_findings": no_content_findings,
            "cross_platform_raw_interaction_summed": False,
            "interaction_comparison_scope": "same_platform_only",
            "missing_transcript_notes": missing_transcript_count,
            "missing_transcript_note_ids": [note.note_id for note in missing_transcript_notes],
            "platform_rankings": platform_rankings,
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
            no_content_findings=no_content_findings,
            missing_transcript_count=missing_transcript_count,
            unmatched_content_types=unmatched_content_types,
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
        tags = self._build_tags(result)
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
                "模型抽取的内容选题条目均未通过证据校验，已全部剔除，本次未形成选题结论；"
                f"共分析 {notes} 篇笔记与 {comments} 条有效评论，建议补充样本或重试。"
            )
        if not threshold_met:
            titles = [
                item.title
                for section in sections
                if section.key == "angles"
                for item in section.items[:3]
            ]
            prefix = (
                "样本量未达到内容选题门槛（有效笔记数不足），以下仅作样本观察"
                + (f"：{'、'.join(titles)}" if titles else "")
                + f"；共分析 {notes} 篇笔记与 {comments} 条有效评论，不形成完整选题排行。"
            )
            if metrics.get("missing_transcript_notes"):
                prefix += f"其中 {metrics['missing_transcript_notes']} 篇视频笔记缺少字幕，仅按文本主题展示。"
            return prefix
        if metrics.get("no_content_findings"):
            return (
                "当前样本未提取到可展示的选题角度、标题模式或评论区问题；"
                f"共分析 {notes} 篇笔记与 {comments} 条有效评论，结论仅代表本次公开样本。"
            )
        section_map = {section.key: section for section in sections}
        main_angles = [
            item.title
            for item in section_map.get("angles", TemplateSection(key="", title="")).items
            if item.payload.get("in_main_rank")
        ][:3]
        main_patterns = [
            item.title
            for item in section_map.get("title_patterns", TemplateSection(key="", title="")).items
            if item.payload.get("in_main_rank")
        ][:4]
        parts: list[str] = []
        if main_angles:
            parts.append("高频选题角度集中在" + "、".join(main_angles))
        if main_patterns:
            parts.append("常见标题模式为" + "、".join(main_patterns))
        text = f"本次样本中，{'；'.join(parts)}。" if parts else "本次样本已归纳内容选题特征，但主排行证据有限。"
        if metrics.get("observation_count"):
            text += f"另有 {metrics['observation_count']} 个条目独立证据不足或样本未达门槛，列为样本观察。"
        if metrics.get("missing_transcript_notes"):
            text += f"部分视频笔记缺少字幕（{metrics['missing_transcript_notes']} 篇），仅基于标题、正文与评论分析。"
        text += "互动数据仅在同平台内比较，不跨平台相加。"
        text += f"结论基于 {notes} 篇笔记与 {comments} 条有效评论，仅代表本次公开样本。"
        return text

    @staticmethod
    def _build_limitations(
        *,
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        observation_count: int,
        no_content_findings: bool,
        missing_transcript_count: int,
        unmatched_content_types: list[str],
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
            limits.append("模型抽取的内容选题条目均未通过证据校验，已被全部剔除，本次结论不完整。")
        if invalid_evidence_count:
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {invalid_evidence_count} 条，相关条目不纳入选题结果。"
            )
        if observation_count:
            limits.append(
                f"独立证据不足 {min_evidence} 条或样本量未达门槛的条目列为样本观察，不作为主排行结论。"
            )
        if no_content_findings and not evidence_all_invalid:
            limits.append("当前样本未提取到可展示的选题角度、标题模式或评论区问题。")
        if missing_transcript_count:
            limits.append(
                f"部分视频笔记缺少字幕（{missing_transcript_count} 篇），仅基于标题、正文与评论分析。"
            )
        if unmatched_content_types:
            limits.append(
                f"指定内容类型「{'、'.join(unmatched_content_types[:4])}」在当前样本中未找到直接匹配。"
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
            limits.append("样本未达到内容选题门槛，结果仅作观察参考。")
        limits.append("互动数据仅在同平台内比较，不跨平台相加原始互动指标。")
        limits.append(
            "选题角度、标题模式与内容结构仅归纳样本内容的结构与表达模式，不复制原文长段文案。"
        )
        limits.append(
            "互动数据来自采集时的公开字段，未覆盖或字段为 0 的笔记仅按文本主题展示，不代表真实热度。"
        )
        return list(dict.fromkeys(limits))

    @staticmethod
    def _build_tags(result: TemplateResult) -> list[CorpusTag]:
        tags: list[CorpusTag] = []
        seen: set[tuple[str, str, str, str, str, str]] = set()

        def add(ev: Evidence, tag_type: str, tag_value: str) -> None:
            value = str(tag_value or "").strip()
            if not value or not ev.id:
                return
            platform = _platform_of(ev.platform)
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

        for section in result.sections:
            for item in section.items:
                payload = item.payload or {}
                if section.key == "angles":
                    for ev in item.evidence:
                        add(ev, "angle", item.title)
                elif section.key == "title_patterns":
                    pattern = str(payload.get("title_pattern") or item.title)
                    for ev in item.evidence:
                        add(ev, "title_pattern", pattern)
                elif section.key == "structures":
                    for ev in item.evidence:
                        add(ev, "structure", item.title)
                elif section.key == "comment_questions":
                    for ev in item.evidence:
                        add(ev, "comment_question", item.title)
                        if payload.get("intent"):
                            add(ev, "topic", str(payload.get("intent")))
                elif section.key == "platform_notes":
                    platform_label_text = str(payload.get("platform_label") or item.title)
                    for ev in item.evidence:
                        add(ev, "platform", platform_label_text)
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
                raise AnalysisFailed("未找到可用的内容选题分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
            )
            result = result.model_copy(
                update={
                    "summary": "以下为样本内内容选题与爆款拆解观察结果，互动比较仅限同平台，结论仅代表本次公开样本。",
                    "metrics": {
                        "threshold_met": True,
                        "llm_degraded": bool(ctx.task.get("llm_degraded")),
                        "cross_platform_raw_interaction_summed": False,
                    },
                }
            )
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成内容选题报告结构、标题模式与平台差异", 94
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={
                "angles": sum(
                    1
                    for section in result.sections
                    if section.key == "angles"
                    for _item in section.items
                )
            },
        )


def _rule_pattern_from_title(title: str) -> str:
    text = _clean_text(title, max_len=120)
    if not text:
        return "其他"
    norm = normalize_for_match(text)
    for pattern, keywords in PATTERN_KEYWORDS:
        for keyword in keywords:
            if normalize_for_match(keyword) in norm:
                return pattern
    return "其他"


def _split_segments(text: str) -> list[str]:
    segments: list[str] = []
    for match in _SENTENCE_SPLIT_RE.finditer(text or ""):
        segment = match.group(0).strip()
        if segment:
            segments.append(segment)
    if not segments and (text or "").strip():
        segments.append(str(text).strip())
    return segments


def _match_content_types(
    content_types: list[str], notes: list[Note], entries: list[dict[str, Any]]
) -> tuple[list[str], list[str]]:
    if not content_types:
        return [], []
    note_texts: list[str] = []
    for note in notes:
        pattern = _rule_pattern_from_title(note.title)
        if pattern == "其他":
            pattern = canonical_title_pattern("", fallback_text=note.title or _note_text(note))
        note_texts.append(
            normalize_for_match(
                " ".join(
                    [
                        note.title or "",
                        note.content or "",
                        note.transcript or "",
                        note.content_type or "",
                        pattern,
                    ]
                )
            )
        )
    entries_text = normalize_for_match(
        " ".join(
            f"{entry.get('angle') or ''} {entry.get('title_pattern') or ''}"
            for entry in entries
        )
    )
    haystack = " ".join(note_texts) + entries_text
    matched: list[str] = []
    unmatched: list[str] = []
    for content_type in content_types:
        norm = normalize_for_match(content_type)
        hit = False
        if norm in ("视频", "video", "短视频"):
            hit = any(
                _platform_of(note.platform) == "bilibili"
                or (note.content_type or "").strip().lower() in _PLATFORM_VIDEO_TYPES
                or bool((note.transcript or "").strip())
                for note in notes
            )
        elif norm in ("图文", "note", "图片"):
            hit = any(
                _platform_of(note.platform) == "xiaohongshu"
                or (note.content_type or "").strip().lower() in ("note", "image", "图文")
                for note in notes
            )
        else:
            hit = bool(norm and norm in haystack)
        if hit:
            matched.append(content_type)
        else:
            unmatched.append(content_type)
    return matched, unmatched


__all__ = [
    "ContentInsightStrategy",
    "ContentInsightExtractionResult",
    "ContentInsightItemSchema",
    "ContentInsightQuestionSchema",
    "TITLE_PATTERNS",
    "TITLE_PATTERN_LABELS",
    "canonical_title_pattern",
]
