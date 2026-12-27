"""buying_compare（选购对比）模板策略：对象匹配 + LLM 抽取 + 确定性聚合与降级。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.client import BudgetExhausted, LLMOutputError, LLMUnavailableError
from ...llm.prompts import (
    BUYING_COMPARE_SCHEMA_SUMMARY,
    build_buying_compare_extract_messages,
)
from ...models import (
    CorpusTag,
    Evidence,
    Note,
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
    build_llm_client,
    build_template_report_result,
    call_structured_json,
    dedupe_evidence,
    findings_from_template_result,
    llm_budget_snapshot,
    recall_template_state,
    remember_template_state,
    result_from_findings,
    sample_metrics,
    stable_key,
)

COMPARE_DIMENSIONS = (
    "产品特性",
    "价格",
    "质量与耐用",
    "易用性",
    "舒适度",
    "外观",
    "售后",
    "适用人群",
    "主要抱怨",
    "购买理由",
)

DIMENSION_ALIASES = {
    "产品特性": "产品特性",
    "特性": "产品特性",
    "配置": "产品特性",
    "功能": "产品特性",
    "规格": "产品特性",
    "价格": "价格",
    "价格相关表达": "价格",
    "性价比": "价格",
    "预算": "价格",
    "质量与耐用": "质量与耐用",
    "质量": "质量与耐用",
    "耐用": "质量与耐用",
    "做工": "质量与耐用",
    "易用性": "易用性",
    "易用": "易用性",
    "使用体验": "易用性",
    "安装": "易用性",
    "舒适度": "舒适度",
    "舒适": "舒适度",
    "坐感": "舒适度",
    "外观": "外观",
    "颜值": "外观",
    "设计": "外观",
    "售后": "售后",
    "售后服务": "售后",
    "客服": "售后",
    "适用人群": "适用人群",
    "人群": "适用人群",
    "适合人群": "适用人群",
    "主要抱怨": "主要抱怨",
    "抱怨": "主要抱怨",
    "缺点": "主要抱怨",
    "购买理由": "购买理由",
    "购买动机": "购买理由",
    "推荐理由": "购买理由",
}

_DIM_ALIAS_MAP = {
    normalize_for_match(key): value for key, value in DIMENSION_ALIASES.items()
}

SENTIMENT_ALIASES = {
    "positive": "positive",
    "正面": "positive",
    "正向": "positive",
    "负向": "negative",
    "negative": "negative",
    "负面": "negative",
    "neutral": "neutral",
    "中性": "neutral",
    "mixed": "mixed",
    "混合": "mixed",
    "有争议": "mixed",
}

TENDENCY_LABELS = {
    "positive": "偏正向",
    "negative": "偏负向",
    "mixed": "有争议",
    "neutral": "中性观察",
}

DECISION_TEMPLATES = {
    "价格": "预算范围内，{targets} 的实际价格与配件、安装等费用分别是多少？",
    "质量与耐用": "{targets} 在质量与耐用方面的主要差异是什么，保修范围如何？",
    "易用性": "{targets} 的安装与上手难度如何，是否需要额外工具或学习成本？",
    "舒适度": "{targets} 在长时间使用下的舒适度反馈有什么差异？",
    "外观": "{targets} 的外观与做工实拍是否与详情页一致？",
    "售后": "{targets} 的退换货与售后响应流程是否清晰？",
    "产品特性": "{targets} 的核心配置与功能差异中，哪些是实际高频使用的？",
    "适用人群": "{targets} 分别更适合哪些人群或使用场景？",
    "主要抱怨": "{targets} 被提到最多的抱怨是什么，是否能接受？",
    "购买理由": "{targets} 被推荐的主要理由是否与你的需求一致？",
}

FALLBACK_DIMENSION_KEYWORDS = {
    "价格": ("价格", "贵", "便宜", "性价比", "预算", "到手", "元", "块钱"),
    "质量与耐用": ("质量", "做工", "耐用", "结实", "用料", "坏了", "掉漆", "瑕疵", "保修"),
    "易用性": ("安装", "操作", "上手", "方便", "简单", "复杂", "费劲", "说明书"),
    "舒适度": ("舒服", "舒适", "累", "腰", "坐感", "贴肤"),
    "外观": ("好看", "颜值", "外观", "颜色", "设计", "丑"),
    "售后": ("售后", "客服", "保修", "退货", "退款", "换货"),
    "产品特性": ("功能", "配置", "容量", "续航", "功率", "尺寸", "规格", "材质"),
    "适用人群": ("适合", "人群", "新手", "老人", "小孩", "学生", "上班族"),
    "购买理由": ("推荐", "值得", "回购", "满意", "会买"),
    "主要抱怨": ("问题", "缺点", "抱怨", "不好", "太差", "坑", "后悔"),
}

POSITIVE_WORDS = (
    "好用",
    "满意",
    "推荐",
    "值得",
    "不错",
    "舒服",
    "舒适",
    "结实",
    "方便",
    "喜欢",
    "惊喜",
    "回购",
    "没问题",
    "很稳",
)
NEGATIVE_WORDS = (
    "不好",
    "太差",
    "差评",
    "失望",
    "后悔",
    "坑",
    "问题",
    "难用",
    "麻烦",
    "太贵",
    "不值",
    "难受",
    "腰酸",
    "坏了",
    "噪音",
    "刺鼻",
    "退货",
    "投诉",
)
PRICE_RE = re.compile(r"[¥￥]?\s*\d+(?:\.\d+)?\s*(?:元|块钱|块|k|K)")
TARGET_RE = re.compile(r"[（(【\[](.*?)[）)】\]]")
TARGET_SPLIT_RE = re.compile(r"[/|｜、]")
DIMENSION_SPLIT_RE = re.compile(r"[、,，/]")
NEGATION_WORDS = ("没有", "没", "不", "无", "未", "别", "并非", "不会")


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


def canonical_dimension(value: Any) -> str:
    raw = _clean_text(value, max_len=40)
    if not raw:
        return "产品特性"
    if raw in COMPARE_DIMENSIONS:
        return raw
    norm = normalize_for_match(raw)
    if norm in _DIM_ALIAS_MAP:
        return _DIM_ALIAS_MAP[norm]
    for alias, canonical in _DIM_ALIAS_MAP.items():
        if alias and (alias in norm or norm in alias):
            return canonical
    # 允许模型返回维度组合，如“价格/性价比”
    for part in DIMENSION_SPLIT_RE.split(raw):
        part_norm = normalize_for_match(part)
        if part_norm in _DIM_ALIAS_MAP:
            return _DIM_ALIAS_MAP[part_norm]
    return raw[:20]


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


def _target_aliases(target: str) -> list[str]:
    cleaned = str(target or "").strip()
    if not cleaned:
        return []
    aliases = [cleaned]
    for match in TARGET_RE.findall(cleaned):
        text = match.strip()
        if text:
            aliases.append(text)
    base = TARGET_RE.sub("", cleaned).strip()
    if base and base != cleaned:
        aliases.append(base)
    for part in TARGET_SPLIT_RE.split(cleaned):
        text = part.strip()
        if text:
            aliases.append(text)
    result: list[str] = []
    for alias in aliases:
        norm = normalize_for_match(alias)
        if norm and norm not in result:
            result.append(norm)
    return result


def _is_negated(text: str, position: int) -> bool:
    prefix = text[max(0, position - 4):position]
    return any(word in prefix for word in NEGATION_WORDS)


def _text_fields_for_note(note: Note) -> list[str]:
    return [part for part in (note.title or "", note.content or "", note.transcript or "") if part]


def _snippet_from_field(text: str, norm_aliases: list[str], keyword: str = "") -> str:
    position = -1
    if keyword:
        position = text.find(keyword)
    if position < 0:
        for alias in norm_aliases:
            if not alias:
                continue
            # 直接构造忽略空白的简单匹配：优先按原文包含检查
            if alias in normalize_for_match(text):
                # 用原文子串返回前段，保证仍是原文连续片段
                position = 0
                break
    if position < 0:
        return text.strip()[:160]
    start = max(0, position - 20)
    end = min(len(text), position + max(len(keyword), 4) + 40)
    return text[start:end].strip()[:160]


def _lexicon_sentiment(text: str) -> str:
    positive = sum(1 for word in POSITIVE_WORDS if word in text)
    negative = sum(1 for word in NEGATIVE_WORDS if word in text)
    if positive and negative:
        return "mixed"
    if positive:
        return "positive"
    if negative:
        return "negative"
    return "neutral"


class CompareItemSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    target: Any = ""
    dimension: Any = ""
    sentiment: Any = ""
    summary: Any = ""
    price_text: Any = ""
    scenario: Any = ""
    pros: Any = None
    cons: Any = None
    evidence: Any = None


class CompareDecisionSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    question: Any = ""
    target: Any = ""
    dimension: Any = ""
    evidence: Any = None


class BuyingCompareExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    items: list[Any] = Field(default_factory=list)
    decisions: list[Any] = Field(default_factory=list)


def _tendency_from_counts(positive: int, negative: int, mixed: int, neutral: int) -> str:
    if positive and negative:
        return "mixed"
    if positive > negative:
        return "positive"
    if negative > positive:
        return "negative"
    if mixed:
        return "mixed"
    if neutral:
        return "neutral"
    return "neutral"


class BuyingCompareStrategy(TemplateStrategy):
    template_id = "buying_compare"

    section_order = (
        ("overview", "总览对比表"),
        ("dimensions", "逐维度对比"),
        ("scenarios", "场景建议"),
        ("decisions", "购前问题"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        targets = as_str_list(ctx.params.get("targets"), max_items=5, max_length=40)
        if len(targets) < 2 or len(targets) > 5:
            raise AnalysisFailed("对比对象需要 2–5 个不重复对象")
        normalized_targets = [normalize_for_match(target) for target in targets]
        if len(set(normalized_targets)) != len(targets):
            raise AnalysisFailed("对比对象不能重复")
        scenarios = as_str_list(ctx.params.get("scenario"), max_items=3, max_length=30)
        budget_min = ctx.params.get("budget_min")
        budget_max = ctx.params.get("budget_max")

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
        min_object_notes = int(thresholds.get("min_object_notes", 3) or 3)
        min_object_comments = int(thresholds.get("min_object_comments", 10) or 10)
        min_objects_per_dim = int(thresholds.get("min_objects_per_dimension", 2) or 2)
        index = EvidenceIndex.from_corpus(ctx.notes, ctx.comments)

        matched = self._match_targets(ctx, targets)
        object_status: dict[str, dict[str, Any]] = {}
        for target in targets:
            info = matched[target]
            notes_count = len(info["notes"])
            comments_count = len(info["comments"])
            object_status[target] = {
                "target": target,
                "matched_notes": notes_count,
                "matched_comments": comments_count,
                "included": notes_count >= min_object_notes
                or comments_count >= min_object_comments,
                "platform_counts": info["platform_counts"],
            }
        included_targets = [t for t in targets if object_status[t]["included"]]
        insufficient_targets = [t for t in targets if not object_status[t]["included"]]
        global_threshold_met = threshold_met
        # 任一对比对象样本不足时，完整对比不成立，报告降级为 partial
        threshold_met = threshold_met and not insufficient_targets

        entries: list[dict[str, Any]] = []
        llm_decisions: list[dict[str, Any]] = []
        invalid_evidence_count = 0
        dropped_items = 0
        ignored_items = 0
        raw_evidence_total = 0
        failed_chunks = 0
        successful_chunks = 0
        llm_degraded = False
        fallback_used = False
        budget_truncated = False
        last_error = ""
        models_used: list[str] = []
        calls = 0
        prompt_tokens = 0
        completion_tokens = 0
        fallback_model_used = False
        total_chunks = len(corpus.chunks)

        def resolve_target(raw_target: Any, kept: list[Evidence]) -> str | None:
            raw = _clean_text(raw_target, max_len=60)
            norm = normalize_for_match(raw)
            if norm:
                for target in targets:
                    aliases = _target_aliases(target)
                    if norm in aliases or norm == normalize_for_match(target):
                        return target
                for target in targets:
                    for alias in _target_aliases(target):
                        if alias and (alias in norm or norm in alias):
                            return target
            source_norm = normalize_for_match(
                " ".join(
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in kept
                )
            )
            for target in targets:
                if any(alias in source_norm for alias in _target_aliases(target)):
                    return target
            return None

        def consume_items(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, ignored_items, raw_evidence_total
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = CompareItemSchema.model_validate(raw)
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
                target = resolve_target(item.target, validation.kept)
                if target is None:
                    dropped_items += 1
                    continue
                if target not in included_targets:
                    ignored_items += 1
                    continue
                dimension = canonical_dimension(item.dimension)
                sentiment = canonical_sentiment(item.sentiment)
                entries.append(
                    {
                        "target": target,
                        "dimension": dimension,
                        "sentiment": sentiment,
                        "summary": _clean_text(item.summary, max_len=160),
                        "price_text": _clean_text(item.price_text, max_len=60),
                        "scenario": _clean_text(item.scenario, max_len=40),
                        "pros": as_str_list(item.pros, max_items=4, max_length=60),
                        "cons": as_str_list(item.cons, max_items=4, max_length=60),
                        "evidence": validation.kept,
                        "valid_count": len(validation.kept),
                        "raw_total": validation.total,
                    }
                )

        def consume_decisions(raw_items: Any) -> None:
            nonlocal raw_evidence_total
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                try:
                    decision = CompareDecisionSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    continue
                question = _clean_text(decision.question, max_len=120)
                if not question:
                    continue
                ev_raw = _evidence_raw(decision.evidence)
                validation = validate_evidence(ev_raw, index)
                raw_evidence_total += validation.total
                if not validation.kept:
                    continue
                target = resolve_target(decision.target, validation.kept) if _clean_text(
                    decision.target
                ) else None
                if target is not None and target not in included_targets:
                    continue
                llm_decisions.append(
                    {
                        "question": question,
                        "target": target or "",
                        "dimension": _clean_text(decision.dimension, max_len=30),
                        "evidence": validation.kept,
                    }
                )

        if not ctx.demo_mode:
            client = None
            try:
                client = build_llm_client(ctx)
                for position, chunk in enumerate(corpus.chunks, start=1):
                    ctx.emit(
                        "analyze",
                        f"选购对比抽取：第 {position}/{total_chunks} 块",
                        60 + int(18 * (position - 1) / max(1, total_chunks)),
                    )
                    system, user = build_buying_compare_extract_messages(
                        ctx.request.keyword,
                        chunk.chunk_id,
                        chunk.text,
                        targets,
                        scenarios,
                    )
                    try:
                        parsed = await call_structured_json(
                            ctx,
                            client,
                            stage="extract",
                            system=system,
                            user=user,
                            model_cls=BuyingCompareExtractionResult,
                            schema_summary=BUYING_COMPARE_SCHEMA_SUMMARY,
                            chunk_index=position,
                        )
                    except LLMOutputError as exc:
                        failed_chunks += 1
                        last_error = f"第 {position} 块输出不合法：{exc.message[:100]}"
                        llm_degraded = True
                        continue
                    except BudgetExhausted as exc:
                        if "修复" in str(exc):
                            failed_chunks += 1
                            last_error = str(exc)
                            llm_degraded = True
                            continue
                        budget_truncated = True
                        last_error = str(exc)
                        llm_degraded = True
                        break
                    except LLMUnavailableError as exc:
                        last_error = str(exc)
                        llm_degraded = True
                        break
                    except Exception as exc:  # noqa: BLE001
                        failed_chunks += 1
                        last_error = f"第 {position} 块调用失败：{type(exc).__name__}"
                        llm_degraded = True
                        continue
                    if not isinstance(parsed, BuyingCompareExtractionResult):
                        try:
                            parsed = BuyingCompareExtractionResult.model_validate(parsed)
                        except Exception:  # noqa: BLE001
                            failed_chunks += 1
                            llm_degraded = True
                            continue
                    successful_chunks += 1
                    consume_items(parsed.items)
                    consume_decisions(parsed.decisions)
            except Exception as exc:  # noqa: BLE001
                last_error = f"LLM 调用失败：{type(exc).__name__}"
                llm_degraded = True
            finally:
                if client is not None:
                    snapshot = llm_budget_snapshot(client)
                    models_used = snapshot["models_used"]
                    calls = snapshot["calls"]
                    prompt_tokens = snapshot["prompt_tokens"]
                    completion_tokens = snapshot["completion_tokens"]
                    fallback_model_used = snapshot["fallback_used"]
                    try:
                        await client.aclose()
                    except Exception:  # noqa: BLE001
                        pass
        else:
            llm_degraded = True
            fallback_used = True
            last_error = "演示模式不支持模型抽取，改用规则降级"

        need_fallback = (
            ctx.demo_mode
            or successful_chunks == 0
            or fallback_used
            or (llm_degraded and not entries)
        )
        fallback_entry_count = 0
        if need_fallback:
            fallback_used = True
            llm_degraded = True
            fallback_entries = self._deterministic_entries(
                ctx,
                targets=included_targets,
                matched=matched,
                scenarios=scenarios,
            )
            fallback_entry_count = len(fallback_entries)
            entries.extend(fallback_entries)

        ctx.emit("analyze", "选购对比聚合、证据校验与维度统计", 84)
        result, tags = self._aggregate(
            ctx,
            targets=targets,
            included_targets=included_targets,
            insufficient_targets=insufficient_targets,
            object_status=object_status,
            matched=matched,
            entries=entries,
            llm_decisions=llm_decisions,
            scenarios=scenarios,
            budget_min=budget_min,
            budget_max=budget_max,
            index=index,
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            global_threshold_met=global_threshold_met,
            missing=check.missing,
            min_evidence=min_evidence,
            min_object_notes=min_object_notes,
            min_object_comments=min_object_comments,
            min_objects_per_dim=min_objects_per_dim,
            invalid_evidence_count=invalid_evidence_count,
            dropped_items=dropped_items,
            ignored_items=ignored_items,
            raw_evidence_total=raw_evidence_total,
            llm_degraded=llm_degraded,
            fallback_used=fallback_used,
            failed_chunks=failed_chunks,
            successful_chunks=successful_chunks,
            budget_truncated=budget_truncated,
            corpus_truncated=corpus.truncated,
            last_error=last_error,
            fallback_entry_count=fallback_entry_count,
        )
        llm_degraded = bool(result.metrics.get("llm_degraded", llm_degraded))
        fallback_used = bool(result.metrics.get("fallback_used", fallback_used))
        findings = findings_from_template_result(result)
        remember_template_state(ctx, result=result, findings=findings, tags=tags)
        ctx.emit("analyze", f"完成：{len(findings)} 条对比发现", 92)
        return AnalysisOutcome(
            findings=findings,
            tags=tags,
            template_result=result,
            models_used=models_used,
            calls=calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            fallback_used=fallback_used or fallback_model_used,
            llm_degraded=llm_degraded,
            truncated=corpus.truncated or budget_truncated,
            demo_mode=ctx.demo_mode,
            skipped_chunks=failed_chunks,
            notes_used=corpus.notes_included,
            comments_used=corpus.comments_included,
            invalid_evidence_count=invalid_evidence_count,
        )

    # ---------- 对象匹配与样本证据 ----------

    @staticmethod
    def _match_targets(
        ctx: TemplateRunContext, targets: list[str]
    ) -> dict[str, dict[str, Any]]:
        matched: dict[str, dict[str, Any]] = {}
        alias_map = {target: _target_aliases(target) for target in targets}
        for target in targets:
            matched[target] = {
                "notes": [],
                "comments": [],
                "platform_counts": {},
                "sample_evidence": [],
            }

        def add_platform(target: str, platform: str, kind: str) -> None:
            counts = matched[target]["platform_counts"].setdefault(
                platform, {"notes": 0, "comments": 0}
            )
            counts[kind] += 1

        notes = list(ctx.notes or [])
        for note in notes:
            platform = (note.platform or "xiaohongshu").strip().lower() or "xiaohongshu"
            fields = _text_fields_for_note(note)
            text_norm = normalize_for_match(" ".join(fields))
            for target in targets:
                aliases = alias_map[target]
                if not any(alias in text_norm for alias in aliases):
                    continue
                matched[target]["notes"].append(note)
                add_platform(target, platform, "notes")
                field_text = next(
                    (
                        field
                        for field in fields
                        if any(alias in normalize_for_match(field) for alias in aliases)
                    ),
                    fields[0] if fields else "",
                )
                quote = _snippet_from_field(field_text, aliases)
                if len(normalize_for_match(quote)) >= 2:
                    matched[target]["sample_evidence"].append(
                        Evidence(
                            type="note",
                            id=note.note_id,
                            platform=platform,
                            quote=quote[:200],
                        )
                    )

        comments = [comment for comment in (ctx.comments or []) if not comment.is_noise]
        for comment in comments:
            platform = (
                (comment.platform or "xiaohongshu").strip().lower() or "xiaohongshu"
            )
            content = comment.content or ""
            content_norm = normalize_for_match(content)
            for target in targets:
                aliases = alias_map[target]
                if not any(alias in content_norm for alias in aliases):
                    continue
                matched[target]["comments"].append(comment)
                add_platform(target, platform, "comments")
                quote = _snippet_from_field(content, aliases)
                if len(normalize_for_match(quote)) >= 2:
                    matched[target]["sample_evidence"].append(
                        Evidence(
                            type="comment",
                            id=comment.comment_id,
                            platform=platform,
                            quote=quote[:200],
                        )
                    )
        for target in targets:
            matched[target]["sample_evidence"] = dedupe_evidence(
                matched[target]["sample_evidence"], limit=12
            )
        return matched

    # ---------- 规则降级抽取 ----------

    def _deterministic_entries(
        self,
        ctx: TemplateRunContext,
        *,
        targets: list[str],
        matched: dict[str, dict[str, Any]],
        scenarios: list[str],
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, str]] = set()
        alias_map = {target: _target_aliases(target) for target in targets}
        for target in targets:
            info = matched[target]
            records: list[tuple[str, str, str, list[str]]] = []
            for note in info["notes"]:
                platform = (note.platform or "xiaohongshu").strip().lower()
                records.append(
                    ("note", note.note_id, platform, _text_fields_for_note(note))
                )
            for comment in info["comments"]:
                platform = (
                    (comment.platform or "xiaohongshu").strip().lower()
                )
                records.append(("comment", comment.comment_id, platform, [comment.content or ""]))
            for item_type, item_id, platform, fields in records:
                text = "\n".join(field for field in fields if field)
                text_norm = normalize_for_match(text)
                found_dims: list[str] = []
                aliases = alias_map[target]
                for dimension, keywords in FALLBACK_DIMENSION_KEYWORDS.items():
                    matched_keyword = ""
                    matched_pos = -1
                    for keyword in keywords:
                        for field in fields:
                            position = field.find(keyword)
                            while position >= 0:
                                if not _is_negated(field, position):
                                    matched_keyword = keyword
                                    matched_pos = position
                                    break
                                position = field.find(keyword, position + len(keyword))
                            if matched_keyword:
                                break
                        if matched_keyword:
                            break
                    if not matched_keyword:
                        continue
                    dedupe_key = (target, dimension, item_type, item_id)
                    if dedupe_key in seen:
                        continue
                    seen.add(dedupe_key)
                    source_field = next(
                        field for field in fields if matched_keyword in field
                    )
                    snippet = _snippet_from_field(
                        source_field, aliases, keyword=matched_keyword
                    )
                    if len(normalize_for_match(snippet)) < 2:
                        continue
                    sentiment = _lexicon_sentiment(text)
                    price_text = ""
                    if dimension == "价格":
                        price_match = PRICE_RE.search(text)
                        if price_match:
                            price_text = price_match.group(0).strip()
                    scenario_text = ""
                    for scenario in scenarios:
                        scenario_norm = normalize_for_match(scenario)
                        if scenario_norm and scenario_norm in text_norm:
                            scenario_text = scenario
                            break
                    entries.append(
                        {
                            "target": target,
                            "dimension": dimension,
                            "sentiment": sentiment,
                            "summary": snippet[:60],
                            "price_text": price_text,
                            "scenario": scenario_text,
                            "pros": [snippet[:60]] if sentiment == "positive" else [],
                            "cons": [snippet[:60]] if sentiment == "negative" else [],
                            "evidence": [
                                Evidence(
                                    type=item_type,  # type: ignore[arg-type]
                                    id=item_id,
                                    platform=platform,
                                    quote=snippet[:200],
                                )
                            ],
                            "valid_count": 1,
                            "raw_total": 1,
                        }
                    )
                    found_dims.append(dimension)
                    if len(found_dims) >= 4:
                        break
        return entries

    # ---------- 确定性聚合 ----------

    def _aggregate(
        self,
        ctx: TemplateRunContext,
        *,
        targets: list[str],
        included_targets: list[str],
        insufficient_targets: list[str],
        object_status: dict[str, dict[str, Any]],
        matched: dict[str, dict[str, Any]],
        entries: list[dict[str, Any]],
        llm_decisions: list[dict[str, Any]],
        scenarios: list[str],
        budget_min: Any,
        budget_max: Any,
        index: EvidenceIndex,
        samples: dict[str, Any],
        thresholds: dict[str, Any],
        threshold_met: bool,
        global_threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        min_object_notes: int,
        min_object_comments: int,
        min_objects_per_dim: int,
        invalid_evidence_count: int,
        dropped_items: int,
        ignored_items: int,
        raw_evidence_total: int,
        llm_degraded: bool,
        fallback_used: bool,
        failed_chunks: int,
        successful_chunks: int,
        budget_truncated: bool,
        corpus_truncated: bool,
        last_error: str,
        fallback_entry_count: int = 0,
    ) -> tuple[TemplateResult, list[CorpusTag]]:
        def aggregate_dimension(target: str, dimension: str, dim_entries: list[dict[str, Any]]) -> dict[str, Any]:
            evidence = dedupe_evidence(
                ev for entry in dim_entries for ev in entry["evidence"]
            )
            positive = sum(1 for entry in dim_entries if entry["sentiment"] == "positive")
            negative = sum(1 for entry in dim_entries if entry["sentiment"] == "negative")
            mixed = sum(1 for entry in dim_entries if entry["sentiment"] == "mixed")
            neutral = sum(1 for entry in dim_entries if entry["sentiment"] == "neutral")
            tendency = _tendency_from_counts(positive, negative, mixed, neutral)
            summaries: list[str] = []
            for entry in dim_entries:
                summary = _clean_text(entry.get("summary"), max_len=120)
                if summary and summary not in summaries:
                    summaries.append(summary)
            pros: list[str] = []
            cons: list[str] = []
            for entry in dim_entries:
                for item in entry.get("pros") or []:
                    if item and item not in pros:
                        pros.append(item)
                for item in entry.get("cons") or []:
                    if item and item not in cons:
                        cons.append(item)
                summary = _clean_text(entry.get("summary"), max_len=80)
                if summary:
                    if entry["sentiment"] == "positive" and summary not in pros:
                        pros.append(summary)
                    elif entry["sentiment"] == "negative" and summary not in cons:
                        cons.append(summary)
            price_texts: list[str] = []
            for entry in dim_entries:
                price_text = _clean_text(entry.get("price_text"), max_len=60)
                if price_text and price_text not in price_texts:
                    price_texts.append(price_text)
            scenario_values: list[str] = []
            for entry in dim_entries:
                scenario_text = _clean_text(entry.get("scenario"), max_len=40)
                if scenario_text and scenario_text not in scenario_values:
                    scenario_values.append(scenario_text)
            return {
                "dimension": dimension,
                "target": target,
                "tendency": tendency,
                "tendency_label": TENDENCY_LABELS.get(tendency, "中性观察"),
                "summary": "；".join(summaries[:2])[:160]
                or f"{dimension}：{TENDENCY_LABELS.get(tendency, '中性观察')}",
                "pros": pros[:3],
                "cons": cons[:3],
                "mention_count": len(evidence),
                "evidence_count": len(evidence),
                "entry_count": len(dim_entries),
                "positive_count": positive,
                "negative_count": negative,
                "neutral_count": neutral,
                "mixed_count": mixed,
                "platform_distribution": platform_distribution(evidence),
                "price_texts": price_texts[:3],
                "scenarios": scenario_values[:3],
                "evidence": evidence,
            }

        dim_details: dict[str, dict[str, dict[str, Any]]] = {
            target: {} for target in included_targets
        }
        for target in included_targets:
            by_dim: dict[str, list[dict[str, Any]]] = {}
            for entry in entries:
                if entry["target"] != target:
                    continue
                by_dim.setdefault(entry["dimension"], []).append(entry)
            for dimension, dim_entries in by_dim.items():
                dim_details[target][dimension] = aggregate_dimension(
                    target, dimension, dim_entries
                )

        ordered_dimensions: list[str] = [
            dim
            for dim in COMPARE_DIMENSIONS
            if any(dim in dim_details[target] for target in included_targets)
        ]
        for target in included_targets:
            for dim in dim_details[target]:
                if dim not in ordered_dimensions:
                    ordered_dimensions.append(dim)

        cross_dimensions: list[str] = []
        exclusive_dimensions: list[str] = []
        for dimension in ordered_dimensions:
            targets_with_dim = [
                target for target in included_targets if dimension in dim_details[target]
            ]
            combined_evidence = dedupe_evidence(
                ev
                for target in targets_with_dim
                for ev in dim_details[target][dimension]["evidence"]
            )
            if (
                len(targets_with_dim) >= min_objects_per_dim
                and len(combined_evidence) >= min_evidence
            ):
                cross_dimensions.append(dimension)
            else:
                exclusive_dimensions.append(dimension)

        def dimension_evidence(dimension: str) -> list[Evidence]:
            return dedupe_evidence(
                ev
                for target in included_targets
                if dimension in dim_details[target]
                for ev in dim_details[target][dimension]["evidence"]
            )

        cross_ranked = sorted(
            cross_dimensions,
            key=lambda dim: (
                -sum(
                    1
                    for target in included_targets
                    if dim in dim_details[target]
                ),
                -len(dimension_evidence(dim)),
                COMPARE_DIMENSIONS.index(dim)
                if dim in COMPARE_DIMENSIONS
                else 99,
                dim,
            ),
        )

        # 场景建议
        scenario_items: list[TemplateItem] = []
        scenario_unmatched: list[str] = []
        scenario_recommendations: dict[str, list[str]] = {}
        for scenario in scenarios:
            scenario_norm = normalize_for_match(scenario)
            if not scenario_norm:
                continue
            per_target: dict[str, list[dict[str, Any]]] = {}
            all_evidence: list[Evidence] = []
            for target in included_targets:
                for entry in entries:
                    if entry["target"] != target:
                        continue
                    matched_scenario = False
                    if entry.get("scenario") and scenario_norm in normalize_for_match(
                        entry["scenario"]
                    ):
                        matched_scenario = True
                    if not matched_scenario:
                        for ev in entry["evidence"]:
                            text = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                            if scenario_norm in normalize_for_match(text):
                                matched_scenario = True
                                break
                    if matched_scenario:
                        per_target.setdefault(target, []).append(entry)
                        all_evidence.extend(entry["evidence"])
            evidence = dedupe_evidence(all_evidence)
            if not evidence or not per_target:
                scenario_unmatched.append(scenario)
                continue
            recommendations: dict[str, Any] = {}
            recommended_targets: list[str] = []
            for target in included_targets:
                target_entries = per_target.get(target) or []
                if not target_entries:
                    continue
                target_ev = dedupe_evidence(
                    ev for entry in target_entries for ev in entry["evidence"]
                )
                if not target_ev:
                    continue
                positive = sum(1 for entry in target_entries if entry["sentiment"] == "positive")
                negative = sum(1 for entry in target_entries if entry["sentiment"] == "negative")
                mixed = sum(1 for entry in target_entries if entry["sentiment"] == "mixed")
                neutral = sum(1 for entry in target_entries if entry["sentiment"] == "neutral")
                tendency = _tendency_from_counts(positive, negative, mixed, neutral)
                summaries: list[str] = []
                for entry in target_entries:
                    summary = _clean_text(entry.get("summary"), max_len=100)
                    if summary and summary not in summaries:
                        summaries.append(summary)
                recommendations[target] = {
                    "tendency": tendency,
                    "tendency_label": TENDENCY_LABELS.get(tendency, "中性观察"),
                    "summary": "；".join(summaries[:1])[:120],
                    "evidence_count": len(target_ev),
                    "platform_distribution": platform_distribution(target_ev),
                }
                recommended_targets.append(target)
            if not recommended_targets:
                scenario_unmatched.append(scenario)
                continue
            scenario_recommendations[scenario] = recommended_targets
            summary = (
                f"在「{scenario}」场景下，样本提及 "
                + "、".join(
                    f"{target}（{recommendations[target]['tendency_label']}）"
                    for target in recommended_targets
                )
                + f"，共 {len(evidence)} 条独立证据。"
            )
            payload = {
                "scenario": scenario,
                "recommendations": recommendations,
                "recommended_targets": recommended_targets,
                "sample_insufficient": False,
                "observation": not threshold_met,
                "evidence_count": len(evidence),
                "tags": ["场景建议"],
            }
            scenario_items.append(
                TemplateItem(
                    item_key=stable_key("scenario", scenario),
                    item_type="scenario",
                    title=f"场景：{scenario}",
                    summary=summary,
                    entity="、".join(recommended_targets),
                    category=scenario,
                    frequency=len(evidence),
                    payload=payload,
                    evidence=evidence[:8],
                    tags=["场景建议"],
                )
            )

        # 逐维度对比
        dimension_items: list[TemplateItem] = []
        for dimension in cross_ranked:
            targets_payload: dict[str, Any] = {}
            evidence_pool: list[Evidence] = []
            for target in included_targets:
                detail = dim_details[target].get(dimension)
                if not detail:
                    continue
                targets_payload[target] = {
                    key: value
                    for key, value in detail.items()
                    if key not in ("evidence", "target", "dimension")
                }
                targets_payload[target]["evidence"] = [
                    ev.model_dump(mode="json") for ev in detail["evidence"][:4]
                ]
                evidence_pool.extend(detail["evidence"])
            evidence = dedupe_evidence(evidence_pool)
            targets_in_dim = list(targets_payload.keys())
            summary = f"{dimension}：" + "；".join(
                f"{target} {targets_payload[target]['tendency_label']}"
                for target in targets_in_dim
            )
            payload = {
                "dimension": dimension,
                "targets": targets_payload,
                "objects": targets_in_dim,
                "comparable": True,
                "cross_evidence_count": len(evidence),
                "observation": not threshold_met,
                "tags": ["对比维度"],
            }
            dimension_items.append(
                TemplateItem(
                    item_key=stable_key("dimension", dimension),
                    item_type="dimension",
                    title=dimension,
                    summary=summary,
                    entity="、".join(targets_in_dim),
                    category=dimension,
                    frequency=len(evidence),
                    payload=payload,
                    evidence=evidence[:10],
                    tags=["对比维度"],
                )
            )

        # 总览对比表（行=对象，列=可横比维度）
        total_platforms = samples["total_platforms"]
        overview_items: list[TemplateItem] = []
        for target in targets:
            status = object_status[target]
            included = bool(status["included"])
            comparable_set = set(cross_ranked)
            dims_payload: dict[str, Any] = {}
            if included:
                for dim, detail in dim_details[target].items():
                    dims_payload[dim] = {
                        key: value
                        for key, value in detail.items()
                        if key not in ("evidence", "target", "dimension")
                    }
                    dims_payload[dim]["comparable"] = dim in comparable_set
                    dims_payload[dim]["evidence"] = [
                        ev.model_dump(mode="json") for ev in detail["evidence"][:4]
                    ]
            sample_evidence = list(matched[target]["sample_evidence"])
            price_texts: list[str] = []
            for detail in dims_payload.values():
                for price in detail.get("price_texts") or []:
                    if price not in price_texts:
                        price_texts.append(price)
            top_dims = sorted(
                dims_payload,
                key=lambda dim: (
                    -int(dims_payload[dim].get("evidence_count") or 0),
                    dim,
                ),
            )[:3]
            if included:
                if dims_payload:
                    summary = (
                        f"匹配笔记 {status['matched_notes']} 篇、评论 {status['matched_comments']} 条；"
                        f"主要讨论：{'、'.join(top_dims)}。"
                    )
                else:
                    summary = (
                        f"匹配笔记 {status['matched_notes']} 篇、评论 {status['matched_comments']} 条；"
                        "尚未形成稳定的维度样本。"
                    )
            else:
                summary = (
                    f"样本不足：匹配笔记 {status['matched_notes']} 篇、评论 {status['matched_comments']} 条，"
                    f"未达到进入对比表门槛（至少 {min_object_notes} 篇笔记或 {min_object_comments} 条评论）。"
                )
            payload = {
                "target": target,
                "sample_insufficient": not included,
                "matched_notes": status["matched_notes"],
                "matched_comments": status["matched_comments"],
                "platform_counts": status["platform_counts"],
                "dimensions": dims_payload,
                "comparable_dimensions": [
                    dim for dim in cross_ranked if dim in dims_payload
                ],
                "price_texts": price_texts[:3],
                "recommended_scenarios": [
                    scenario
                    for scenario, rec_targets in scenario_recommendations.items()
                    if target in rec_targets
                ],
                "budget_min": budget_min,
                "budget_max": budget_max,
                "observation": (not threshold_met) or (not included),
                "tags": ["样本不足"] if not included else ["对比对象"],
            }
            overview_items.append(
                TemplateItem(
                    item_key=stable_key("object", target),
                    item_type="object_summary",
                    title=target,
                    summary=summary,
                    entity=target,
                    category=top_dims[0] if top_dims else "",
                    frequency=status["matched_notes"] + status["matched_comments"],
                    payload=payload,
                    evidence=sample_evidence[:6] if included else [],
                    tags=["样本不足"] if not included else ["对比对象"],
                )
            )

        # 购前问题：确定性模板 + 模型抽到的真实疑问
        decision_items: list[TemplateItem] = []
        seen_questions: set[str] = set()

        def add_decision(
            *,
            question: str,
            dimension: str,
            targets_for_question: list[str],
            evidence: list[Evidence],
            source: str,
            key_seed: str,
        ) -> None:
            norm = normalize_for_match(question)
            if not norm or norm in seen_questions or len(decision_items) >= 5:
                return
            if not evidence:
                return
            seen_questions.add(norm)
            payload = {
                "dimension": dimension,
                "question": question,
                "targets": targets_for_question,
                "source": source,
                "tags": ["购前问题"],
            }
            decision_items.append(
                TemplateItem(
                    item_key=stable_key("decision", key_seed),
                    item_type="decision",
                    title=question,
                    summary=(
                        f"基于「{dimension}」维度 {len(evidence)} 条独立证据生成，"
                        "下单前建议核实官方信息。"
                    ),
                    entity="、".join(targets_for_question),
                    category=dimension,
                    frequency=len(evidence),
                    payload=payload,
                    evidence=evidence[:6],
                    tags=["购前问题"],
                )
            )

        for decision in llm_decisions:
            question = _clean_text(decision.get("question"), max_len=120)
            if not question:
                continue
            dimension = _clean_text(decision.get("dimension"), max_len=30)
            target = _clean_text(decision.get("target"), max_len=40)
            target_list = [target] if target in included_targets else list(included_targets)
            evidence = dedupe_evidence(decision.get("evidence") or [])
            add_decision(
                question=question,
                dimension=dimension or "决策要素",
                targets_for_question=target_list,
                evidence=evidence,
                source="llm",
                key_seed=f"llm-{question}",
            )

        pool = cross_ranked + [
            dim for dim in ordered_dimensions if dim not in cross_ranked
        ]
        pool_ranked = sorted(
            pool,
            key=lambda dim: (
                0 if dim in cross_dimensions else 1,
                -len(dimension_evidence(dim)),
                COMPARE_DIMENSIONS.index(dim) if dim in COMPARE_DIMENSIONS else 99,
                dim,
            ),
        )
        for dimension in pool_ranked:
            if len(decision_items) >= 5:
                break
            targets_with_dim = [
                target for target in included_targets if dimension in dim_details[target]
            ]
            evidence = dimension_evidence(dimension)
            if not targets_with_dim or not evidence:
                continue
            template = DECISION_TEMPLATES.get(dimension)
            if not template:
                continue
            question = template.format(targets="、".join(targets_with_dim))
            add_decision(
                question=question,
                dimension=dimension,
                targets_for_question=targets_with_dim,
                evidence=evidence,
                source="rule",
                key_seed=dimension,
            )

        no_included = not included_targets
        metrics: dict[str, Any] = {
            "notes": samples["notes"],
            "comments": samples["comments"],
            "platforms": samples["platforms"],
            "total_platforms": total_platforms,
            "threshold_met": threshold_met,
            "global_threshold_met": global_threshold_met,
            "object_threshold_met": not insufficient_targets,
            "missing_thresholds": list(missing or []),
            "min_evidence_per_item": min_evidence,
            "min_object_notes": min_object_notes,
            "min_object_comments": min_object_comments,
            "min_objects_per_dimension": min_objects_per_dim,
            "targets": list(targets),
            "target_status": object_status,
            "included_targets": included_targets,
            "insufficient_targets": insufficient_targets,
            "dimension_count": len(dimension_items),
            "dimensions": [item.category for item in dimension_items],
            "exclusive_dimensions": exclusive_dimensions,
            "scenario_count": len(scenario_items),
            "scenario_unmatched": scenario_unmatched,
            "decision_count": len(decision_items),
            "invalid_evidence_count": invalid_evidence_count,
            "dropped_items": dropped_items,
            "ignored_insufficient_target_items": ignored_items,
            "raw_evidence_count": raw_evidence_total,
            "llm_degraded": llm_degraded,
            "fallback_used": fallback_used,
            "fallback_entry_count": fallback_entry_count,
            "failed_chunks": failed_chunks,
            "successful_chunks": successful_chunks,
            "budget_truncated": budget_truncated,
            "corpus_truncated": corpus_truncated,
            "last_error": last_error[:160],
            "budget_min": budget_min,
            "budget_max": budget_max,
            "no_comparable_dimensions": len(cross_dimensions) == 0,
            "cross_platform_raw_interaction_summed": False,
        }
        if no_included:
            summary = (
                f"对比对象样本不足：{'、'.join(targets)} 均未达到进入对比表门槛；"
                f"本次共分析 {samples['notes']} 篇笔记与 {samples['comments']} 条评论。"
            )
        else:
            prefix = "" if threshold_met else "样本量未达到完整对比门槛，以下仅作样本观察："
            base = f"在本次样本中，{'、'.join(included_targets)} 可进行对比"
            if cross_ranked:
                base += f"，{'、'.join(cross_ranked[:3])} 维度在至少两个对象中均有样本"
            else:
                base += "，但尚未形成可在多个对象间横向比较的维度"
            if insufficient_targets:
                base += f"；{'、'.join(insufficient_targets)} 样本不足，未进入对比表"
            base += (
                f"。结论基于 {samples['notes']} 篇笔记与 {samples['comments']} 条评论，仅代表样本内讨论。"
            )
            summary = prefix + base

        limitations = self._build_limitations(
            threshold_met=threshold_met,
            missing=missing or [],
            insufficient_targets=insufficient_targets,
            object_status=object_status,
            min_object_notes=min_object_notes,
            min_object_comments=min_object_comments,
            exclusive_dimensions=exclusive_dimensions,
            scenario_unmatched=scenario_unmatched,
            invalid_evidence_count=invalid_evidence_count,
            fallback_used=fallback_used,
            llm_degraded=llm_degraded,
            failed_chunks=failed_chunks,
            last_error=last_error,
            total_platforms=total_platforms,
            included_targets=included_targets,
            dimension_items_count=len(dimension_items),
            decision_count=len(decision_items),
        )
        result = TemplateResult(
            template_id=self.definition.template_id,
            version=self.definition.version,
            summary=summary,
            sections=[
                TemplateSection(key="overview", title="总览对比表", items=overview_items),
                TemplateSection(key="dimensions", title="逐维度对比", items=dimension_items),
                TemplateSection(key="scenarios", title="场景建议", items=scenario_items),
                TemplateSection(key="decisions", title="购前问题", items=decision_items),
            ],
            metrics=metrics,
            limitations=limitations,
        )
        tags = self._build_tags(
            result,
            targets=targets,
            matched=matched,
            entries=entries,
            scenarios=scenarios,
            index=index,
        )
        return result, tags

    @staticmethod
    def _build_limitations(
        *,
        threshold_met: bool,
        missing: list[dict[str, Any]],
        insufficient_targets: list[str],
        object_status: dict[str, dict[str, Any]],
        min_object_notes: int,
        min_object_comments: int,
        exclusive_dimensions: list[str],
        scenario_unmatched: list[str],
        invalid_evidence_count: int,
        fallback_used: bool,
        llm_degraded: bool,
        failed_chunks: int,
        last_error: str,
        total_platforms: int,
        included_targets: list[str],
        dimension_items_count: int,
        decision_count: int,
    ) -> list[str]:
        limits: list[str] = []
        for item in missing or []:
            message = str(item.get("message") or "")
            if message:
                limits.append(message)
        for target in insufficient_targets:
            status = object_status.get(target) or {}
            limits.append(
                f"对比对象「{target}」样本不足：匹配笔记 {status.get('matched_notes', 0)} 篇、"
                f"评论 {status.get('matched_comments', 0)} 条，未达到进入对比表门槛"
                f"（至少 {min_object_notes} 篇笔记或 {min_object_comments} 条评论），未生成其优缺点结论。"
            )
        if exclusive_dimensions:
            limits.append(
                f"维度「{'、'.join(exclusive_dimensions[:6])}」仅在单个对象样本中出现或证据不足，未进入横向对比表，仅在对象描述中展示。"
            )
        for scenario in scenario_unmatched:
            limits.append(f"场景「{scenario}」缺少明确样本，未生成场景推荐。")
        if invalid_evidence_count:
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {invalid_evidence_count} 条，相关条目未纳入对比结果。"
            )
        if fallback_used:
            reason = f"（{last_error}）" if last_error else ""
            limits.append(
                f"模型不可用或输出不可用，本次采用规则降级抽取{reason}，仅作观察参考，建议配置模型后重新分析。"
            )
        elif llm_degraded:
            detail = f"：{last_error}" if last_error else ""
            limits.append(
                f"部分语料块抽取失败或输出不合法（共 {failed_chunks} 块）{detail}，结论完整性可能受影响。"
            )
        if total_platforms > 1:
            limits.append(
                "多平台样本仅按提及次数与证据数汇总，不把不同平台的点赞、播放、收藏等原始互动量相加或横向比较。"
            )
        if not included_targets:
            limits.append("所有对比对象均未达到进入对比表的样本门槛，本次未输出横向对比结论。")
        elif dimension_items_count == 0:
            limits.append("当前样本尚未形成在两个及以上对象都有证据的对比维度，未输出横向对比表。")
        if included_targets and decision_count == 0:
            limits.append("样本中缺少可用于生成购前问题的维度证据，未生成购前问题。")
        limits.append(
            "选购对比仅基于公开样本中的用户表达，价格与配置请以商品页面和官方信息为准，不构成购买建议。"
        )
        if not threshold_met:
            limits.append("样本未达到完整对比门槛，结果仅作观察参考，不建议据此做最终购买决策。")
        return list(dict.fromkeys(limits))

    @staticmethod
    def _build_tags(
        result: TemplateResult,
        *,
        targets: list[str],
        matched: dict[str, dict[str, Any]],
        entries: list[dict[str, Any]],
        scenarios: list[str],
        index: EvidenceIndex,
    ) -> list[CorpusTag]:
        tags: list[CorpusTag] = []
        seen: set[tuple[str, str, str, str, str, str]] = set()

        def add_evidence_tag(evidence: Evidence, tag_type: str, tag_value: str) -> None:
            value = str(tag_value or "").strip()
            if not value:
                return
            key = (
                evidence.platform,
                evidence.type,
                evidence.id,
                result.template_id,
                tag_type,
                value,
            )
            if key in seen:
                return
            seen.add(key)
            tags.append(
                CorpusTag(
                    platform=evidence.platform,
                    content_type=evidence.type,
                    content_id=evidence.id,
                    template_id=result.template_id,
                    tag_type=tag_type,
                    tag_value=value,
                )
            )

        # 对象标签：匹配到的全部对象样本（含样本不足对象）
        for target in targets:
            for evidence in matched.get(target, {}).get("sample_evidence") or []:
                add_evidence_tag(evidence, "object", target)

        scenario_norms = {scenario: normalize_for_match(scenario) for scenario in scenarios}
        for entry in entries:
            target = entry["target"]
            dimension = entry["dimension"]
            evidence_list = dedupe_evidence(entry.get("evidence") or [])
            if not evidence_list:
                continue
            source_norm = normalize_for_match(
                " ".join(
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in evidence_list
                )
            )
            entry_scenario_norm = normalize_for_match(entry.get("scenario") or "")
            matched_scenarios = [
                scenario
                for scenario, norm in scenario_norms.items()
                if norm
                and (
                    norm in entry_scenario_norm
                    or (entry_scenario_norm and entry_scenario_norm in norm)
                    or norm in source_norm
                )
            ]
            for evidence in evidence_list:
                add_evidence_tag(evidence, "object", target)
                add_evidence_tag(evidence, "dimension", dimension)
                for scenario in matched_scenarios:
                    add_evidence_tag(evidence, "scenario", scenario)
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
                raise AnalysisFailed("未找到可用的选购对比分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
            )
            result = result.model_copy(
                update={
                    "summary": "以下为样本内选购对比结果，结论受样本量限制，仅代表本次公开样本。",
                    "metrics": {
                        "threshold_met": True,
                        "llm_degraded": bool(ctx.task.get("llm_degraded")),
                    },
                }
            )
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成选购对比报告结构、对比表与购前问题", 94
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={
                "targets": len(ctx.params.get("targets") or []),
            },
        )


__all__ = [
    "BuyingCompareStrategy",
    "BuyingCompareExtractionResult",
    "CompareItemSchema",
    "CompareDecisionSchema",
    "COMPARE_DIMENSIONS",
    "canonical_dimension",
    "canonical_sentiment",
]
