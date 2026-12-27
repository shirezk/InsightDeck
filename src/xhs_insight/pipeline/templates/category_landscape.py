"""category_landscape（品类与竞品格局）模板策略：品牌别名合并、原文价格分档与对比共现。"""

from __future__ import annotations

import itertools
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.prompts import (
    CATEGORY_LANDSCAPE_SCHEMA_SUMMARY,
    build_category_landscape_extract_messages,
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
from ..corpus import build_corpus, normalize_for_match
from ..template_support import (
    EvidenceIndex,
    platform_distribution,
    validate_evidence,
)
from .base import TemplateReportResult, TemplateRunContext, TemplateStrategy
from .buying_compare import PRICE_RE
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
from .reputation import _brand_aliases, _brand_metadata, _brands_in_text

DISCLAIMER = "品牌提及量仅反映当前样本中的讨论，不代表市场份额，也不构成品牌排名。"

PRICE_BANDS: tuple[dict[str, Any], ...] = (
    {"key": "0-99", "label": "100 元以下", "min": 0.0, "max": 99.999},
    {"key": "100-299", "label": "100–299 元", "min": 100.0, "max": 299.999},
    {"key": "300-599", "label": "300–599 元", "min": 300.0, "max": 599.999},
    {"key": "600-999", "label": "600–999 元", "min": 600.0, "max": 999.999},
    {"key": "1000-1999", "label": "1000–1999 元", "min": 1000.0, "max": 1999.999},
    {"key": "2000-3999", "label": "2000–3999 元", "min": 2000.0, "max": 3999.999},
    {"key": "4000+", "label": "4000 元及以上", "min": 4000.0, "max": None},
)

SELLING_POINT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("性价比高", ("性价比", "划算", "便宜", "实惠", "省钱")),
    ("舒适度高", ("舒服", "舒适", "坐感", "不累")),
    ("做工扎实", ("质量", "做工", "扎实", "耐用", "结实", "用料")),
    ("外观好看", ("好看", "颜值", "外观", "漂亮", "颜色")),
    ("功能实用", ("功能", "实用", "方便", "好用")),
    ("安装简单", ("安装", "组装", "易装")),
    ("静音低噪", ("静音", "安静", "噪音小", "声音小")),
    ("轻便易收纳", ("轻便", "便携", "收纳", "不占地方")),
    ("售后省心", ("售后", "客服", "保修", "质保")),
    ("续航持久", ("续航", "电池", "充电", "容量大")),
    ("物流快", ("物流", "快递", "发货快", "包装好")),
)

CURRENCY_PRICE_RE = re.compile(r"[¥￥]\s*\d+(?:\.\d+)?(?:\s*[kK])?")
CANDIDATE_BRAND_RES = (
    re.compile(r"某品牌[A-Za-z0-9]?"),
    re.compile(r"[A-Za-z][A-Za-z0-9\-]{1,15}"),
    re.compile(r"[\u4e00-\u9fff]{1,3}牌"),
)
PLACEHOLDER_BRAND_RE = re.compile(r"某品牌[A-Za-z0-9]?")
BRAND_CANDIDATE_STOPWORDS = {
    "品牌",
    "某品牌",
    "大牌",
    "名牌",
    "杂牌",
    "平替",
    "旗舰店",
    "官方",
    "测评",
    "推荐",
    "用户",
    "产品",
    "这款",
    "那款",
    "什么",
    "vs",
    "pk",
    "pro",
    "max",
    "plus",
    "lite",
    "mini",
    "note",
    "video",
    "vlog",
    "tips",
    "top",
    "new",
    "the",
    "and",
    "for",
    "with",
    "from",
    "this",
    "that",
    "you",
    "your",
    "app",
    "ok",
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


def _platform_of(value: Any) -> str:
    return (str(value or "xiaohongshu").strip().lower() or "xiaohongshu")


def _snippet(text: str, position: int, keyword_len: int, *, radius: int = 18) -> str:
    start = max(0, position - radius)
    end = min(len(text), position + keyword_len + radius)
    return text[start:end].strip()[:200]


def _evidence_for_source(
    source_key: tuple[str, str, str], text: str, aliases: list[str]
) -> Evidence | None:
    item_type, platform, item_id = source_key
    quote = ""
    for alias in sorted([text for text in aliases if text], key=len, reverse=True):
        position = text.find(alias)
        if position < 0:
            position = text.lower().find(alias.lower())
        if position >= 0:
            quote = _snippet(text, position, len(alias))
            break
    if not quote:
        quote = _clean_text(text, max_len=120)
    if len(normalize_for_match(quote)) < 2:
        return None
    return Evidence(
        type=item_type,  # type: ignore[arg-type]
        id=item_id,
        platform=platform,
        quote=quote[:200],
    )


def parse_price_value(text: str) -> float | None:
    cleaned = str(text or "").replace(",", "")
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    if not match:
        return None
    try:
        value = float(match.group(0))
    except ValueError:
        return None
    tail = cleaned[match.end():match.end() + 4]
    if re.match(r"\s*[kK]", tail):
        value *= 1000
    elif re.match(r"\s*万", tail):
        value *= 10000
    return value


def band_for_price(value: float) -> dict[str, Any] | None:
    for band in PRICE_BANDS:
        lower = band["min"]
        upper = band["max"]
        if value >= lower and (upper is None or value <= upper):
            return band
    return None


def _extract_price_occurrences(index: EvidenceIndex) -> list[dict[str, Any]]:
    occurrences: list[dict[str, Any]] = []
    for source_key, text in index.entries.items():
        if not text:
            continue
        matches: list[tuple[int, int, str]] = []
        for match in PRICE_RE.finditer(text):
            matches.append((match.start(), match.end(), match.group(0).strip()))
        for match in CURRENCY_PRICE_RE.finditer(text):
            matches.append((match.start(), match.end(), match.group(0).strip()))
        matches.sort(key=lambda item: (item[0], -(item[1] - item[0])))
        last_end = -1
        for start, end, raw in matches:
            if start < last_end:
                continue
            last_end = end
            expression = _clean_text(raw, max_len=30)
            value = parse_price_value(expression)
            if value is None:
                continue
            band = band_for_price(value)
            if band is None:
                continue
            quote = _snippet(text, start, max(1, end - start))
            if len(normalize_for_match(quote)) < 2:
                continue
            item_type, platform, item_id = source_key
            occurrences.append(
                {
                    "source_key": source_key,
                    "type": item_type,
                    "platform": platform,
                    "id": item_id,
                    "expression": expression,
                    "value": value,
                    "band_key": band["key"],
                    "band_label": band["label"],
                    "quote": quote,
                }
            )
    return occurrences


def _candidate_brand_counts(index: EvidenceIndex) -> dict[str, int]:
    counts: dict[str, set[tuple[str, str, str]]] = {}
    for source_key, text in index.entries.items():
        if not text:
            continue
        candidates: set[str] = set()
        for regex in CANDIDATE_BRAND_RES:
            for match in regex.finditer(text):
                raw = match.group(0).strip()
                if len(raw) < 2 or raw.lower() in BRAND_CANDIDATE_STOPWORDS:
                    continue
                if len(normalize_for_match(raw)) < 2:
                    continue
                if "品牌" in raw and not PLACEHOLDER_BRAND_RE.fullmatch(raw):
                    continue
                candidates.add(raw)
        # 同一来源内被更长候选包含的短片段不单独作为实体
        ordered = sorted(candidates, key=lambda item: (-len(item), item))
        kept: list[str] = []
        for raw in ordered:
            norm = normalize_for_match(raw)
            if any(norm in normalize_for_match(other) and norm != normalize_for_match(other) for other in kept):
                continue
            kept.append(raw)
            counts.setdefault(raw, set()).add(source_key)
    return {raw: len(sources) for raw, sources in counts.items()}


class CategoryBrandItemSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: Any = ""
    aliases: Any = None
    evidence: Any = None


class CategoryPriceItemSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    price_text: Any = ""
    brand: Any = ""
    evidence: Any = None


class CategorySellingPointSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    point: Any = ""
    brands: Any = None
    evidence: Any = None


class CategoryComparisonSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    brands: Any = None
    evidence: Any = None


class CategoryExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    brands: list[Any] = Field(default_factory=list)
    prices: list[Any] = Field(default_factory=list)
    selling_points: list[Any] = Field(default_factory=list)
    comparisons: list[Any] = Field(default_factory=list)


class CategoryLandscapeStrategy(TemplateStrategy):
    template_id = "category_landscape"

    section_order = (
        ("brands", "品牌提及分布"),
        ("price_bands", "价位带"),
        ("selling_points", "卖点矩阵"),
        ("comparisons", "常见对比组合"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        category = _clean_text(ctx.params.get("category"), max_len=40)
        category_label = category or _clean_text(getattr(ctx.request, "keyword", ""), max_len=40)
        param_brands = as_str_list(
            ctx.params.get("brands"), max_items=10, max_length=40
        )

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

        brand_meta, alias_map = _brand_metadata(param_brands)
        aliases_by_label: dict[str, list[str]] = {}
        inputs_by_label: dict[str, str] = {}
        for meta in brand_meta:
            aliases_by_label.setdefault(meta["label"], [])
            for alias in [meta["label"], *meta["aliases"], meta["input"]]:
                text = _clean_text(alias, max_len=40)
                if text and text not in aliases_by_label[meta["label"]]:
                    aliases_by_label[meta["label"]].append(text)
            inputs_by_label[meta["label"]] = meta["input"]
        discovered_from_corpus = False
        registered_sources: dict[str, str] = {
            meta["label"]: "params" for meta in brand_meta
        }
        brand_order: list[str] = [meta["label"] for meta in brand_meta]

        def register_brand(raw_name: str, raw_aliases: list[str], source: str) -> str:
            cleaned = _clean_text(raw_name, max_len=40)
            if not cleaned:
                return ""
            norm = normalize_for_match(cleaned)
            if norm in alias_map:
                canonical = alias_map[norm]
                for alias in raw_aliases:
                    alias_text = _clean_text(alias, max_len=40)
                    if alias_text and alias_text not in aliases_by_label.get(canonical, []):
                        aliases_by_label.setdefault(canonical, []).append(alias_text)
                        alias_map.setdefault(normalize_for_match(alias_text), canonical)
                return canonical
            label, parsed_aliases = _brand_aliases(cleaned)
            if not label:
                label = cleaned
            label_norm = normalize_for_match(label)
            if label_norm in alias_map:
                return alias_map[label_norm]
            if label not in brand_order:
                brand_order.append(label)
            aliases_by_label.setdefault(label, [])
            for alias in [cleaned, label, *parsed_aliases, *raw_aliases]:
                alias_text = _clean_text(alias, max_len=40)
                if not alias_text:
                    continue
                if alias_text not in aliases_by_label[label]:
                    aliases_by_label[label].append(alias_text)
                alias_map.setdefault(normalize_for_match(alias_text), label)
            alias_map.setdefault(label_norm, label)
            inputs_by_label.setdefault(label, label)
            registered_sources.setdefault(label, source)
            return label

        entries: list[dict[str, Any]] = []
        llm_price_occurrences: list[dict[str, Any]] = []
        llm_comparison_entries: list[dict[str, Any]] = []
        llm_brand_entry_count = 0
        invalid_evidence_count = 0
        dropped_items = 0
        raw_evidence_total = 0
        llm_price_mismatch_count = 0

        def consume_brands(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total
            nonlocal llm_brand_entry_count
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = CategoryBrandItemSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_items += 1
                    continue
                validation = validate_evidence(_evidence_raw(item.evidence), index)
                raw_evidence_total += validation.total
                invalid_evidence_count += validation.invalid_count
                if not validation.kept:
                    dropped_items += 1
                    continue
                name = _clean_text(item.name, max_len=40)
                if not name:
                    dropped_items += 1
                    continue
                aliases = as_str_list(item.aliases, max_items=6, max_length=40)
                source_text = " ".join(
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in validation.kept
                )
                raw_aliases = [
                    alias
                    for alias in aliases
                    if normalize_for_match(alias) in normalize_for_match(source_text)
                ]
                register_brand(name, raw_aliases, "llm")
                llm_brand_entry_count += 1

        def consume_prices(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total
            nonlocal llm_price_mismatch_count
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = CategoryPriceItemSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_items += 1
                    continue
                validation = validate_evidence(_evidence_raw(item.evidence), index)
                raw_evidence_total += validation.total
                invalid_evidence_count += validation.invalid_count
                if not validation.kept:
                    dropped_items += 1
                    continue
                source_text = " ".join(
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in validation.kept
                )
                price_text = _clean_text(item.price_text, max_len=30)
                if price_text and normalize_for_match(price_text) not in normalize_for_match(source_text):
                    llm_price_mismatch_count += 1
                    dropped_items += 1
                    continue
                if not price_text:
                    match = PRICE_RE.search(source_text) or CURRENCY_PRICE_RE.search(source_text)
                    if match:
                        price_text = match.group(0).strip()
                value = parse_price_value(price_text)
                band = band_for_price(value) if value is not None else None
                if not price_text or value is None or band is None:
                    dropped_items += 1
                    continue
                ev = validation.kept[0]
                llm_price_occurrences.append(
                    {
                        "source_key": (ev.type, _platform_of(ev.platform), ev.id),
                        "type": ev.type,
                        "platform": _platform_of(ev.platform),
                        "id": ev.id,
                        "expression": price_text,
                        "value": value,
                        "band_key": band["key"],
                        "band_label": band["label"],
                        "quote": ev.quote,
                    }
                )

        def consume_selling_points(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = CategorySellingPointSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_items += 1
                    continue
                validation = validate_evidence(_evidence_raw(item.evidence), index)
                raw_evidence_total += validation.total
                invalid_evidence_count += validation.invalid_count
                if not validation.kept:
                    dropped_items += 1
                    continue
                point = _clean_text(item.point, max_len=30)
                if len(normalize_for_match(point)) < 2:
                    dropped_items += 1
                    continue
                brands_raw = as_str_list(item.brands, max_items=6, max_length=40)
                entries.append(
                    {
                        "point": point,
                        "brands_raw": brands_raw,
                        "evidence": validation.kept,
                        "valid_count": len(validation.kept),
                        "raw_total": validation.total,
                        "source": "llm",
                    }
                )

        def consume_comparisons(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = CategoryComparisonSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_items += 1
                    continue
                validation = validate_evidence(_evidence_raw(item.evidence), index)
                raw_evidence_total += validation.total
                invalid_evidence_count += validation.invalid_count
                if not validation.kept:
                    dropped_items += 1
                    continue
                brands_raw = as_str_list(item.brands, max_items=4, max_length=40)
                if len(brands_raw) < 2:
                    dropped_items += 1
                    continue
                source_text = " ".join(
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in validation.kept
                )
                resolved: list[str] = []
                for raw_brand in brands_raw[:2]:
                    if normalize_for_match(raw_brand) not in normalize_for_match(source_text):
                        continue
                    canonical = register_brand(raw_brand, [], "llm")
                    if canonical and canonical not in resolved:
                        resolved.append(canonical)
                if len(resolved) < 2:
                    dropped_items += 1
                    continue
                llm_comparison_entries.append(
                    {
                        "brands": resolved,
                        "evidence": validation.kept,
                        "raw_total": validation.total,
                        "valid_count": len(validation.kept),
                        "source": "llm",
                    }
                )

        def consume_parsed(parsed: Any) -> None:
            consume_brands(parsed.brands)
            consume_prices(parsed.prices)
            consume_selling_points(parsed.selling_points)
            consume_comparisons(parsed.comparisons)

        extraction = await run_chunk_extraction(
            ctx,
            progress_label="品类格局抽取",
            chunks=corpus.chunks,
            build_messages=lambda chunk: build_category_landscape_extract_messages(
                ctx.request.keyword,
                chunk.chunk_id,
                chunk.text,
                category,
                param_brands,
            ),
            model_cls=CategoryExtractionResult,
            schema_summary=CATEGORY_LANDSCAPE_SCHEMA_SUMMARY,
            on_parsed=consume_parsed,
        )
        llm_degraded = extraction.llm_degraded
        fallback_used = extraction.fallback_used
        failed_chunks = extraction.failed_chunks
        successful_chunks = extraction.successful_chunks
        budget_truncated = extraction.budget_truncated
        last_error = extraction.last_error

        llm_any_entries = bool(
            entries or llm_brand_entry_count or llm_comparison_entries or llm_price_occurrences
        )
        need_fallback = (
            ctx.demo_mode
            or successful_chunks == 0
            or fallback_used
            or (llm_degraded and not llm_any_entries)
            or (not llm_any_entries and invalid_evidence_count > 0)
        )
        fallback_entry_count = 0
        if need_fallback:
            fallback_used = True
            llm_degraded = True
            fallback_entries = self._deterministic_selling_entries(index)
            fallback_entry_count = len(fallback_entries)
            entries.extend(fallback_entries)

        evidence_all_invalid = (
            not llm_any_entries
            and invalid_evidence_count > 0
            and not fallback_used
            and bool(raw_evidence_total)
        )
        if evidence_all_invalid:
            llm_degraded = True

        # 语料高频实体补充（未被参数或其他来源注册的候选）
        if not param_brands or not registered_sources:
            discovered_from_corpus = True
        candidate_counts = _candidate_brand_counts(index)
        ordered_candidates = sorted(
            candidate_counts.items(), key=lambda pair: (-pair[1], -len(pair[0]), pair[0])
        )
        existing_norms = list(alias_map.keys())
        added_candidates = 0
        for raw, count in ordered_candidates:
            if count < 2:
                continue
            if added_candidates >= 10:
                break
            norm = normalize_for_match(raw)
            if norm in alias_map:
                continue
            if any(norm != existing and norm in existing for existing in existing_norms):
                continue
            if any(
                existing != norm and existing in norm
                for existing in existing_norms
                if len(existing) >= 2
            ):
                # 候选是已有品牌名的一部分（如“某品牌”与“某品牌A”）时跳过
                continue
            register_brand(raw, [], "corpus")
            existing_norms.append(norm)
            added_candidates += 1
        if added_candidates:
            discovered_from_corpus = True

        ctx.emit("analyze", "品牌别名合并、价位带分档与对比组合统计", 84)
        result, tags = self._aggregate(
            ctx,
            entries=entries,
            llm_price_occurrences=llm_price_occurrences,
            llm_comparison_entries=llm_comparison_entries,
            index=index,
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            missing=missing,
            notes_met=notes_met,
            comments_met=comments_met,
            min_evidence=min_evidence,
            category_label=category_label,
            param_brands=param_brands,
            brand_order=brand_order,
            aliases_by_label=aliases_by_label,
            inputs_by_label=inputs_by_label,
            registered_sources=registered_sources,
            alias_map=alias_map,
            discovered_from_corpus=discovered_from_corpus,
            invalid_evidence_count=invalid_evidence_count,
            dropped_items=dropped_items,
            raw_evidence_total=raw_evidence_total,
            llm_price_mismatch_count=llm_price_mismatch_count,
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
        ctx.emit("analyze", f"完成：{len(findings)} 条品类格局发现", 92)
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
    def _deterministic_selling_entries(index: EvidenceIndex) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, str]] = set()
        for (item_type, platform, item_id), text in index.entries.items():
            if not text:
                continue
            added = 0
            for point, keywords in SELLING_POINT_RULES:
                if added >= 4:
                    break
                matched = ""
                position = -1
                for keyword in keywords:
                    found = text.find(keyword)
                    if found >= 0:
                        matched = keyword
                        position = found
                        break
                if not matched:
                    continue
                dedupe_key = (item_type, platform, item_id, point)
                if dedupe_key in seen:
                    continue
                quote = _snippet(text, position, len(matched))
                if len(normalize_for_match(quote)) < 2:
                    continue
                seen.add(dedupe_key)
                entries.append(
                    {
                        "point": point,
                        "brands_raw": [],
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
                added += 1
        return entries

    # ---------- 确定性聚合 ----------

    def _aggregate(
        self,
        ctx: TemplateRunContext,
        *,
        entries: list[dict[str, Any]],
        llm_price_occurrences: list[dict[str, Any]],
        llm_comparison_entries: list[dict[str, Any]],
        index: EvidenceIndex,
        samples: dict[str, Any],
        thresholds: dict[str, Any],
        threshold_met: bool,
        missing: list[dict[str, Any]],
        notes_met: bool,
        comments_met: bool,
        min_evidence: int,
        category_label: str,
        param_brands: list[str],
        brand_order: list[str],
        aliases_by_label: dict[str, list[str]],
        inputs_by_label: dict[str, str],
        registered_sources: dict[str, str],
        alias_map: dict[str, str],
        discovered_from_corpus: bool,
        invalid_evidence_count: int,
        dropped_items: int,
        raw_evidence_total: int,
        llm_price_mismatch_count: int,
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
        section_items: dict[str, list[TemplateItem]] = {
            key: [] for key, _title in self.section_order
        }
        observation_count = 0
        main_count = 0

        def tier_for(independent: int) -> tuple[bool, str]:
            in_main = threshold_met and independent >= min_evidence
            return in_main, ("主排行" if in_main else "样本观察")

        def add_item(section_key: str, item: TemplateItem) -> None:
            nonlocal observation_count, main_count
            if item.payload.get("in_main_rank"):
                main_count += 1
            else:
                observation_count += 1
            section_items.setdefault(section_key, []).append(item)

        # 1) 品牌提及分布
        brand_sources: dict[str, set[tuple[str, str, str]]] = {}
        brand_evidence_map: dict[str, list[Evidence]] = {}
        source_brand_cache: dict[tuple[str, str, str], list[str]] = {}
        for source_key, text in index.entries.items():
            if not text:
                continue
            found = _brands_in_text(text, alias_map)
            source_brand_cache[source_key] = found
            for label in found:
                brand_sources.setdefault(label, set()).add(source_key)
                evidence = _evidence_for_source(
                    source_key, text, aliases_by_label.get(label, [label])
                )
                if evidence is not None:
                    brand_evidence_map.setdefault(label, []).append(evidence)
        total_brand_sources = sum(len(sources) for sources in brand_sources.values())
        brand_status: dict[str, dict[str, Any]] = {}
        missing_brands: list[str] = []
        for label in brand_order:
            source_keys = brand_sources.get(label, set())
            evidence = dedupe_evidence(brand_evidence_map.get(label, []))
            independent = len(source_keys)
            in_main, tier_label = tier_for(independent)
            input_name = inputs_by_label.get(label, label)
            included = independent > 0
            share = round(independent / total_brand_sources, 3) if total_brand_sources else 0.0
            brand_status[label] = {
                "label": label,
                "input": input_name,
                "aliases": list(aliases_by_label.get(label, [])),
                "source": registered_sources.get(label, "params"),
                "mention_count": independent,
                "share_of_brand_mentions": share,
                "platforms": sorted(
                    {_platform_of(key[1]) for key in source_keys}
                ),
                "included": included,
            }
            if not included:
                if registered_sources.get(label) == "params":
                    missing_brands.append(input_name)
                continue
            platforms = platform_distribution(evidence)
            summary = (
                f"品牌「{label}」在当前样本中被 {independent} 条独立样本提及，"
                f"占样本内品牌提及的 {round(share * 100)}%；覆盖 {len(platforms)} 个平台。"
            )
            if aliases_by_label.get(label):
                alias_display = [
                    alias
                    for alias in aliases_by_label[label]
                    if normalize_for_match(alias) != normalize_for_match(label)
                    and alias != input_name
                ]
                if alias_display:
                    summary += f"已合并别名：{'、'.join(alias_display[:4])}。"
            if not in_main:
                reason = (
                    "样本量未达门槛"
                    if not threshold_met
                    else f"独立证据不足 {min_evidence} 条"
                )
                summary += f"（样本观察：{reason}）"
            summary += "提及量仅反映样本内讨论，不代表市场份额。"
            payload = {
                "brand": label,
                "brand_label": label,
                "aliases": [
                    alias
                    for alias in aliases_by_label.get(label, [])
                    if alias != label
                ],
                "mention_count": independent,
                "share_of_brand_mentions": share,
                "platform_distribution": platforms,
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "discovered_from": registered_sources.get(label, "params"),
                "market_share_disclaimer": "样本内讨论，不代表市场份额",
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label, "品牌提及"],
            }
            add_item(
                "brands",
                TemplateItem(
                    item_key=stable_key("category-brand", label),
                    item_type="brand",
                    title=label,
                    summary=summary,
                    entity=label,
                    category="品牌提及",
                    frequency=independent,
                    payload=payload,
                    evidence=evidence[:20],
                    tags=[tier_label, "品牌提及"],
                ),
            )

        # 2) 价位带（仅来自原文价格表达）
        original_occurrences = _extract_price_occurrences(index)
        merged_occurrences: list[dict[str, Any]] = []
        occurrence_keys: set[tuple[str, str, str, str]] = set()
        for occurrence in [*original_occurrences, *llm_price_occurrences]:
            key = (
                str(occurrence["type"]),
                _platform_of(occurrence["platform"]),
                str(occurrence["id"]),
                normalize_for_match(str(occurrence["expression"])),
            )
            if key in occurrence_keys:
                continue
            occurrence_keys.add(key)
            merged_occurrences.append(occurrence)
        band_groups: dict[str, list[dict[str, Any]]] = {}
        for occurrence in merged_occurrences:
            band_key = str(occurrence.get("band_key") or "")
            if band_key:
                band_groups.setdefault(band_key, []).append(occurrence)
        for band in PRICE_BANDS:
            band_key = band["key"]
            group = band_groups.get(band_key)
            if not group:
                continue
            evidence_by_source: dict[tuple[str, str, str], Evidence] = {}
            expression_counts: dict[str, dict[str, Any]] = {}
            bands_brands: list[str] = []
            values: list[float] = []
            for occurrence in group:
                source_key = (
                    str(occurrence["type"]),
                    _platform_of(occurrence["platform"]),
                    str(occurrence["id"]),
                )
                text = index.entries.get(source_key) or occurrence.get("quote") or ""
                ev = Evidence(
                    type=occurrence["type"],  # type: ignore[arg-type]
                    id=str(occurrence["id"]),
                    platform=_platform_of(occurrence["platform"]),
                    quote=str(occurrence.get("quote") or "")[:200]
                    or _clean_text(text, max_len=100),
                )
                if len(normalize_for_match(ev.quote)) >= 2:
                    evidence_by_source.setdefault(source_key, ev)
                expression = str(occurrence["expression"])
                norm_expr = normalize_for_match(expression)
                slot = expression_counts.get(norm_expr)
                if slot is None:
                    expression_counts[norm_expr] = {"text": expression, "count": 1}
                else:
                    slot["count"] += 1
                values.append(float(occurrence["value"]))
                for brand in source_brand_cache.get(source_key) or _brands_in_text(text, alias_map):
                    if brand not in bands_brands:
                        bands_brands.append(brand)
            evidence = dedupe_evidence(evidence_by_source.values())
            if not evidence:
                continue
            independent = len(evidence)
            in_main, tier_label = tier_for(independent)
            expressions = sorted(
                expression_counts.values(), key=lambda item: (-int(item["count"]), item["text"])
            )[:10]
            expression_texts = [item["text"] for item in expressions]
            platforms = platform_distribution(evidence)
            price_min = round(min(values), 2)
            price_max = round(max(values), 2)
            summary = (
                f"价位带「{band['label']}」：样本内出现 {len(expression_texts)} 种原文价格表达"
                f"（{'、'.join(expression_texts[:4])}），覆盖 {independent} 条独立样本；"
                "仅展示原文价格表达，未推算官方价格。"
            )
            if not in_main:
                reason = (
                    "样本量未达门槛"
                    if not threshold_met
                    else f"独立证据不足 {min_evidence} 条"
                )
                summary += f"（样本观察：{reason}）"
            payload = {
                "price_band": band_key,
                "price_band_label": band["label"],
                "price_range": band["label"],
                "price_expressions": expressions,
                "price_expression_texts": expression_texts,
                "price_min": price_min,
                "price_max": price_max,
                "brands": bands_brands[:6],
                "price_source": "original_text_only",
                "official_price_inferred": False,
                "platform_distribution": platforms,
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label, band["label"]],
            }
            add_item(
                "price_bands",
                TemplateItem(
                    item_key=stable_key("category-price-band", band_key),
                    item_type="price_band",
                    title=band["label"],
                    summary=summary,
                    entity="、".join(bands_brands[:3]),
                    category="价位带",
                    frequency=independent,
                    payload=payload,
                    evidence=evidence[:20],
                    tags=[tier_label, band["label"]],
                ),
            )

        # 3) 卖点矩阵
        point_groups: dict[str, list[dict[str, Any]]] = {}
        point_labels: dict[str, str] = {}
        for entry in entries:
            point = _clean_text(entry.get("point"), max_len=30)
            key = normalize_for_match(point)
            if not key:
                continue
            point_groups.setdefault(key, []).append(entry)
            point_labels.setdefault(key, point)
        for key, group in point_groups.items():
            evidence = dedupe_evidence(ev for entry in group for ev in entry["evidence"])
            if not evidence:
                continue
            independent = len(evidence)
            in_main, tier_label = tier_for(independent)
            brands: list[str] = []
            for entry in group:
                for raw_brand in entry.get("brands_raw") or []:
                    norm = normalize_for_match(raw_brand)
                    canonical = alias_map.get(norm)
                    if canonical and canonical not in brands:
                        brands.append(canonical)
                for ev in entry["evidence"]:
                    text = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for brand in _brands_in_text(text, alias_map):
                        if brand not in brands:
                            brands.append(brand)
            platforms = platform_distribution(evidence)
            summary = (
                f"卖点「{point_labels[key]}」：{independent} 条独立样本提及"
                + (f"，涉及品牌：{'、'.join(brands[:4])}。" if brands else "。")
            )
            if not in_main:
                reason = (
                    "样本量未达门槛"
                    if not threshold_met
                    else f"独立证据不足 {min_evidence} 条"
                )
                summary += f"（样本观察：{reason}）"
            payload = {
                "selling_point": point_labels[key],
                "point": point_labels[key],
                "brands": brands[:8],
                "platform_distribution": platforms,
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "entry_count": len(group),
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label, "卖点"],
            }
            add_item(
                "selling_points",
                TemplateItem(
                    item_key=stable_key("category-selling-point", key),
                    item_type="selling_point",
                    title=point_labels[key],
                    summary=summary,
                    entity="、".join(brands[:4]),
                    category="卖点",
                    frequency=independent,
                    payload=payload,
                    evidence=evidence[:20],
                    tags=[tier_label, "卖点"],
                ),
            )

        # 4) 常见对比组合（同一条内容同时出现两个品牌）
        pair_evidence: dict[str, dict[tuple[str, str, str], Evidence]] = {}
        pair_brands: dict[str, tuple[str, str]] = {}
        for source_key, text in index.entries.items():
            if not text:
                continue
            found = source_brand_cache.get(source_key)
            if found is None:
                found = _brands_in_text(text, alias_map)
            unique_found = list(dict.fromkeys(found))
            if len(unique_found) < 2:
                continue
            ordered = sorted(unique_found)
            for first, second in itertools.combinations(ordered, 2):
                labels = tuple(sorted((first, second)))
                pair_key = " × ".join(labels)
                pair_brands[pair_key] = labels
                evidence = _evidence_for_source(
                    source_key, text, aliases_by_label.get(first, [first]) + aliases_by_label.get(second, [second])
                )
                if evidence is None:
                    continue
                pair_evidence.setdefault(pair_key, {}).setdefault(source_key, evidence)
        for entry in llm_comparison_entries:
            brands = list(dict.fromkeys(entry.get("brands") or []))
            if len(brands) < 2:
                continue
            labels = tuple(sorted(brands[:2]))
            pair_key = " × ".join(labels)
            pair_brands[pair_key] = labels
            for ev in entry.get("evidence") or []:
                source_key = (ev.type, _platform_of(ev.platform), ev.id)
                pair_evidence.setdefault(pair_key, {}).setdefault(source_key, ev)
        for pair_key, evidence_map in pair_evidence.items():
            evidence = dedupe_evidence(evidence_map.values())
            if not evidence:
                continue
            independent = len(evidence)
            in_main, tier_label = tier_for(independent)
            labels = pair_brands[pair_key]
            platforms = platform_distribution(evidence)
            summary = (
                f"对比组合「{pair_key}」：{independent} 条独立样本在同一条内容中同时提及两个品牌；"
                "仅统计样本内共现，不代表实际竞争关系。"
            )
            if not in_main:
                reason = (
                    "样本量未达门槛"
                    if not threshold_met
                    else f"独立证据不足 {min_evidence} 条"
                )
                summary += f"（样本观察：{reason}）"
            payload = {
                "pair": list(labels),
                "pair_label": pair_key,
                "brands": list(labels),
                "cooccurrence_count": independent,
                "platform_distribution": platforms,
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "tier": "main" if in_main else "observation",
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label, "对比组合"],
            }
            add_item(
                "comparisons",
                TemplateItem(
                    item_key=stable_key("category-pair", pair_key),
                    item_type="comparison",
                    title=pair_key,
                    summary=summary,
                    entity=pair_key,
                    category="对比组合",
                    frequency=independent,
                    payload=payload,
                    evidence=evidence[:20],
                    tags=[tier_label, "对比组合"],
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

        alias_merge = {
            label: [
                alias
                for alias in aliases
                if normalize_for_match(alias) != normalize_for_match(label)
                and alias != inputs_by_label.get(label, label)
            ]
            for label, aliases in aliases_by_label.items()
        }
        alias_merge = {label: aliases for label, aliases in alias_merge.items() if aliases}
        no_brands = section_counts.get("brands", 0) == 0
        no_price_bands = section_counts.get("price_bands", 0) == 0
        no_selling_points = section_counts.get("selling_points", 0) == 0
        no_comparisons = section_counts.get("comparisons", 0) == 0
        metrics: dict[str, Any] = {
            "notes": samples["notes"],
            "comments": samples["comments"],
            "platforms": samples["platforms"],
            "total_platforms": total_platforms,
            "category": category_label,
            "requested_brands": list(param_brands),
            "threshold_met": threshold_met,
            "threshold_rule": "notes_or_comments",
            "notes_threshold_met": notes_met,
            "comments_threshold_met": comments_met,
            "missing_thresholds": list(missing or []),
            "min_evidence_per_item": min_evidence,
            "brand_count": section_counts.get("brands", 0),
            "price_band_count": section_counts.get("price_bands", 0),
            "selling_point_count": section_counts.get("selling_points", 0),
            "comparison_count": section_counts.get("comparisons", 0),
            "section_counts": section_counts,
            "main_count": main_count,
            "observation_count": observation_count,
            "brand_status": brand_status,
            "brand_alias_merge": alias_merge,
            "discovered_from_corpus": discovered_from_corpus,
            "missing_brands": missing_brands,
            "no_brands": no_brands,
            "no_price_bands": no_price_bands,
            "no_selling_points": no_selling_points,
            "no_comparisons": no_comparisons,
            "sample_only_disclaimer": DISCLAIMER,
            "market_share_disclaimer": "样本内讨论，不代表市场份额",
            "price_source": "original_text_only",
            "official_price_inferred": False,
            "llm_price_mismatch_count": llm_price_mismatch_count,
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
            missing_brands=missing_brands,
            alias_merge=alias_merge,
            discovered_from_corpus=discovered_from_corpus,
            no_brands=no_brands,
            no_price_bands=no_price_bands,
            no_selling_points=no_selling_points,
            no_comparisons=no_comparisons,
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
                "模型抽取的品类格局条目均未通过证据校验，已全部剔除，本次未形成完整格局结论；"
                f"共分析 {notes} 篇笔记与 {comments} 条有效评论。品牌提及仅反映样本内讨论，不代表市场份额。"
            )
        if not threshold_met:
            return (
                "样本量未达到品类与竞品格局门槛（有效笔记数或有效评论数需至少一项达到要求），"
                "以下仅作样本观察"
                f"；共分析 {notes} 篇笔记与 {comments} 条有效评论。"
                "品牌提及量仅反映当前样本中的讨论，不代表市场份额。"
            )
        section_map = {section.key: section for section in sections}
        brand_titles = [
            item.title
            for item in section_map.get("brands", TemplateSection(key="", title="")).items
            if item.payload.get("in_main_rank")
        ][:3]
        price_titles = [
            item.title
            for item in section_map.get("price_bands", TemplateSection(key="", title="")).items
            if item.payload.get("in_main_rank")
        ][:2]
        selling_titles = [
            item.title
            for item in section_map.get("selling_points", TemplateSection(key="", title="")).items
            if item.payload.get("in_main_rank")
        ][:3]
        comparison_titles = [
            item.title
            for item in section_map.get("comparisons", TemplateSection(key="", title="")).items
            if item.payload.get("in_main_rank")
        ][:2]
        parts: list[str] = []
        if brand_titles:
            parts.append("品牌提及集中在" + "、".join(brand_titles))
        if price_titles:
            parts.append("主要价位带为" + "、".join(price_titles))
        if selling_titles:
            parts.append("高频卖点为" + "、".join(selling_titles))
        if comparison_titles:
            parts.append("常见对比组合为" + "、".join(comparison_titles))
        text = (
            f"本次样本中，{'；'.join(parts)}。"
            if parts
            else "本次样本未形成可展示的品牌、价位带、卖点或对比组合。"
        )
        if metrics.get("observation_count"):
            text += f"另有 {metrics['observation_count']} 个条目独立证据不足 {min_evidence} 条或样本未达门槛，列为样本观察。"
        text += DISCLAIMER
        text += f"结论基于 {notes} 篇笔记与 {comments} 条有效评论，仅代表本次公开样本。"
        return text

    @staticmethod
    def _build_limitations(
        *,
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        observation_count: int,
        missing_brands: list[str],
        alias_merge: dict[str, list[str]],
        discovered_from_corpus: bool,
        no_brands: bool,
        no_price_bands: bool,
        no_selling_points: bool,
        no_comparisons: bool,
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
            limits.append("模型抽取的品类格局条目均未通过证据校验，已被全部剔除，本次结论不完整。")
        if invalid_evidence_count:
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {invalid_evidence_count} 条，相关条目不纳入格局结果。"
            )
        if observation_count:
            limits.append(
                f"独立证据不足 {min_evidence} 条或样本量未达门槛的条目列为样本观察，不作为主排行结论。"
            )
        if missing_brands:
            limits.append(
                f"指定品牌「{'、'.join(missing_brands[:5])}」在当前样本中未找到直接提及，未生成其品牌条目。"
            )
        if alias_merge:
            alias_notes = [
                f"{label}（别名：{'、'.join(aliases[:5])}）"
                for label, aliases in alias_merge.items()
            ]
            limits.append(f"已完成品牌别名合并：{'；'.join(alias_notes[:6])}。")
        else:
            limits.append("品牌名称按原文出现的名称与别名归并统计，未发现额外别名写法。")
        if discovered_from_corpus:
            limits.append("未提供完整品牌清单时，品牌实体由语料中被多次提及的高频名称自动抽取。")
        if no_brands:
            limits.append("当前样本未识别到可展示的品牌实体，未生成品牌提及分布。")
        if no_price_bands:
            limits.append("当前样本未出现带单位的明确价格表达，未生成价位带。")
        if no_selling_points:
            limits.append("当前样本未识别到可展示的卖点表达。")
        if no_comparisons:
            limits.append("当前样本中未出现同一条内容同时提及两个已识别品牌的对比组合。")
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
                "样本未达到品类与竞品格局门槛（有效笔记数或有效评论数需至少一项达到要求），结果仅作观察参考。"
            )
        limits.append(DISCLAIMER)
        limits.append(
            "价格仅展示原文出现的价格表达并按区间分档，未推算或引用官方价格，实际价格以商品页面为准。"
        )
        limits.append(
            "卖点归纳仅反映样本中的用户表达，不代表官方参数或质量鉴定；"
            "对比组合按同一条内容中同时出现的两个品牌计数，不代表品牌间实际竞争关系。"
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
                if section.key == "brands":
                    brand = str(payload.get("brand") or item.title)
                    for ev in item.evidence:
                        add(ev, "brand", brand)
                elif section.key == "price_bands":
                    band_label = str(payload.get("price_band_label") or item.title)
                    for ev in item.evidence:
                        add(ev, "price_band", band_label)
                elif section.key == "selling_points":
                    point = str(payload.get("selling_point") or item.title)
                    for ev in item.evidence:
                        add(ev, "selling_point", point)
                elif section.key == "comparisons":
                    pair_label = str(payload.get("pair_label") or item.title)
                    for ev in item.evidence:
                        add(ev, "compare_pair", pair_label)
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
                raise AnalysisFailed("未找到可用的品类格局分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
            )
            result = result.model_copy(
                update={
                    "summary": "以下为样本内品类与竞品格局观察结果，品牌提及与对比组合仅反映样本内讨论，不代表市场份额。",
                    "metrics": {
                        "threshold_met": True,
                        "llm_degraded": bool(ctx.task.get("llm_degraded")),
                        "sample_only_disclaimer": DISCLAIMER,
                    },
                    "limitations": [
                        DISCLAIMER,
                        "价格仅展示原文出现的价格表达并按区间分档，未推算或引用官方价格。",
                    ],
                }
            )
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成品类格局报告结构、价位带与对比组合", 94
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={
                "brands": sum(
                    1
                    for section in result.sections
                    if section.key == "brands"
                    for _item in section.items
                )
            },
        )


__all__ = [
    "CategoryLandscapeStrategy",
    "CategoryExtractionResult",
    "PRICE_BANDS",
    "DISCLAIMER",
    "parse_price_value",
    "band_for_price",
]
