"""11 个分析模板的搜索查询构造与第三方结果后处理。"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any, Callable

from .filters import (
    classify_polarity,
    extract_cny_prices,
    has_negative_signal,
    infer_platform_from_url,
    is_official_like,
    normalize_text,
    result_quote,
    result_summary,
    result_text,
    to_result_dict,
)
from .models import (
    SupplementEntry,
    WebFetchResult,
    WebSearchQuery,
    WebSearchResult,
    WebSupplementOutcome,
)

REF_BUDGET_LABELS = {
    "within_budget": "在预算内",
    "above_budget": "高于预算上限",
    "below_budget": "低于预算下限",
    "unknown": "价格未知，无法判断预算",
    "not_specified": "未指定预算",
}
PRICE_BANDS: tuple[tuple[float | None, float | None, str], ...] = (
    (None, 99, "0–99 元"),
    (100, 299, "100–299 元"),
    (300, 599, "300–599 元"),
    (600, 999, "600–999 元"),
    (1000, 1999, "1000–1999 元"),
    (2000, 3999, "2000–3999 元"),
    (4000, None, "4000 元及以上"),
)
THIRD_PARTY_WARNING = "第三方网页信息仅供补充参考，价格、政策与评价以官方或实际页面为准。"


def _clean(value: Any, max_len: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return text[:max_len]


def _as_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item or "").strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _context_text(ctx: Any, *, max_len: int = 80) -> str:
    parts = [str(getattr(getattr(ctx, "request", None), "keyword", "") or "").strip()]
    params = getattr(ctx, "params", None) or {}
    for key in ("brands", "scenario", "targets", "recipients", "occasion", "preferences", "topics", "need_topics", "scenarios", "focus", "period"):
        value = params.get(key)
        if isinstance(value, list):
            parts.extend(str(item) for item in value if item)
        elif value:
            parts.append(str(value))
    return _clean(" ".join(parts), max_len=max_len)


def _aliases(name: str, ctx: Any = None) -> list[str]:
    aliases: list[str] = []
    clean = _clean(name)
    for suffix in ("香水", "礼盒", "套装", "官方旗舰店", "旗舰店"):
        if clean.endswith(suffix) and len(clean) - len(suffix) >= 2:
            aliases.append(clean[: -len(suffix)])
    params = getattr(ctx, "params", None) or {}
    for brand in _as_list(params.get("brands")):
        if brand != clean and (brand in clean or clean in brand):
            aliases.append(brand)
    return list(dict.fromkeys(alias for alias in aliases if len(alias) >= 2 and alias != clean))


def _item_label(item: Any, section_key: str = "") -> str:
    payload = getattr(item, "payload", {}) or {}
    if section_key == "title_patterns":
        value = payload.get("title_pattern_label") or payload.get("title_pattern")
        if value:
            return _clean(value)
    for field in ("item_name", "target", "brand", "pitfall", "question", "need", "angle", "label", "topic", "title"):
        value = payload.get(field)
        if isinstance(value, str) and value.strip():
            return _clean(value)
    return _clean(getattr(item, "title", "") or getattr(item, "entity", ""))


def _section_items(result: Any, section_key: str) -> list[Any]:
    if result is None:
        return []
    for section in getattr(result, "sections", []) or []:
        if getattr(section, "key", "") == section_key:
            return list(getattr(section, "items", []) or [])
    return []


def _query(
    *,
    kind: str,
    query: str,
    entity: str | None = None,
    aliases: list[str] | None = None,
    count: int = 4,
    need_content: bool = False,
    min_rerank: float | None = None,
    min_authority: int | None = None,
    max_age_days: int | None = None,
    require_date: bool = False,
    max_per_domain: int = 1,
    exclude_keywords: list[str] | None = None,
    cache_ttl_s: int | None = None,
) -> WebSearchQuery:
    return WebSearchQuery(
        kind=kind,
        query=query,
        count=count,
        need_content=need_content,
        require_entity=entity,
        aliases=list(aliases or []),
        min_rerank_score=min_rerank,
        min_authority=min_authority,
        max_age_days=max_age_days,
        require_date=require_date,
        max_per_domain=max_per_domain,
        exclude_keywords=list(exclude_keywords or []),
        cache_ttl_s=cache_ttl_s,
    )


def _record(result: WebSearchResult, *, kind: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    data = to_result_dict(result)
    if kind:
        data["kind"] = kind
    if extra:
        data.update(extra)
    return data


_SAMPLE_MARKERS = ("小样", "试管", "中小样", "中样", "分装", "试用装", "旅行装")


def _prices_from_content(content_text: str, entity: str) -> tuple[list[float], str]:
    """从抓取正文中只收集包含实体或明确价格词的句子，避免把促销/积分数字当价格。"""
    values: list[float] = []
    quote = ""
    target = normalize_text(entity)
    for segment in re.split(r"[\n。！？；]", str(content_text or "")):
        text = segment.strip()
        if not text:
            continue
        norm = normalize_text(text)
        if target not in norm and not any(
            word in text for word in ("¥", "￥", "元", "价格", "售价", "参考价", "到手价", "专柜价")
        ):
            continue
        found = extract_cny_prices(text)
        if not found:
            continue
        values.extend(found)
        if not quote:
            quote = _clean(text, max_len=180)
    return sorted(set(round(value, 2) for value in values)), quote


def _price_info(
    results: list[WebSearchResult],
    entity: str,
    *,
    aliases: list[str] | None = None,
    content_text: str = "",
    source: WebSearchResult | None = None,
) -> dict[str, Any] | None:
    target = normalize_text(entity)
    targets = [item for item in [target, *(normalize_text(alias) for alias in aliases or [])] if len(item) >= 2]
    is_sample_item = any(marker in target for marker in _SAMPLE_MARKERS)
    # 抓取正文优先：它是针对单个来源的核对结果
    if content_text and source is not None:
        values, quote = _prices_from_content(content_text, entity)
        if values:
            return _build_price_payload(values, source, quote)
    candidates: list[tuple[tuple[float, int], WebSearchResult, list[float]]] = []
    for result in results:
        text = "\n".join([result.title, result.snippet, result.summary])
        norm = normalize_text(text)
        if not any(candidate in norm for candidate in targets):
            continue
        if not is_sample_item and any(marker in norm for marker in _SAMPLE_MARKERS):
            continue
        found = extract_cny_prices(text)
        if not found:
            continue
        candidates.append(((float(result.rerank_score), int(result.authority)), result, found[:3]))
    if not candidates:
        return None
    # 只取排序最靠前的高相关来源，避免把不同平台、不同规格和促销价混成一个异常区间
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, chosen, prices = candidates[0]
    quote = result_quote(chosen, max_len=180)
    return _build_price_payload(sorted(set(prices)), chosen, quote)


def _build_price_payload(values: list[float], chosen: WebSearchResult, quote: str) -> dict[str, Any]:
    low, high = values[0], values[-1]
    if low == high:
        price_text = f"¥{low:g}"
    else:
        price_text = f"¥{low:g}–¥{high:g}"
    return {
        "text": price_text,
        "currency": "CNY",
        "min": low,
        "max": high,
        "url": chosen.url,
        "site_name": chosen.display_site(),
        "published_at": chosen.date,
        "quote": quote or result_quote(chosen, max_len=180),
        "authority": chosen.authority,
        "rerank_score": round(float(chosen.rerank_score), 3),
        "source_type": "official_price" if is_official_like(chosen) else "third_party_reference",
    }


def _price_band_label(low: float, high: float) -> str:
    for band_low, band_high, label in PRICE_BANDS:
        if band_low is not None and high < band_low:
            continue
        if band_high is not None and low > band_high:
            continue
        return label
    return "超出分档范围"


def _reference_budget_status(price: dict[str, Any], budget_min: Any, budget_max: Any) -> tuple[str, float]:
    if budget_min is None and budget_max is None:
        return "not_specified", 1.0
    low = float(price.get("min")) if price.get("min") is not None else None
    high = float(price.get("max")) if price.get("max") is not None else None
    if low is None and high is None:
        return "unknown", 0.0
    low = low if low is not None else high
    high = high if high is not None else low
    bmin = float(budget_min) if budget_min is not None else None
    bmax = float(budget_max) if budget_max is not None else None
    if bmin is not None and high < bmin:
        return "below_budget", 0.5
    if bmax is not None and low > bmax:
        return "above_budget", 0.0
    return "within_budget", 1.0


def _review_records(results: list[WebSearchResult], *, limit: int = 3) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for result in results:
        if len(records) >= limit:
            break
        text = result_text(result)
        records.append(
            _record(
                result,
                kind="review",
                extra={
                    "label": classify_polarity(text),
                    "summary": result_summary(result),
                },
            )
        )
    return records


def _merge_results(*groups: list[WebSearchResult]) -> list[WebSearchResult]:
    seen: set[str] = set()
    merged: list[WebSearchResult] = []
    for group in groups:
        for item in group:
            if item.url in seen:
                continue
            seen.add(item.url)
            merged.append(item)
    return merged


# ---------------------------------------------------------------------------
# Template handlers
# ---------------------------------------------------------------------------


async def handle_recommendation(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    warnings = [THIRD_PARTY_WARNING]
    top_items = _section_items(result, "top_picks")[: int(cfg.entity_limit)]
    if not top_items:
        return WebSupplementOutcome(entries=[], warnings=[])
    budget_min = (getattr(ctx, "params", None) or {}).get("budget_min")
    budget_max = (getattr(ctx, "params", None) or {}).get("budget_max")
    fetch_left = int(cfg.fetch_limit)
    budget_changed = False
    for rank, item in enumerate(top_items, start=1):
        name = _item_label(item, "top_picks")
        if len(name) < 2:
            continue
        aliases = _aliases(name, ctx)
        price_results = await session.search(
            _query(
                kind="price",
                query=f'"{name}" 价格 参考价',
                entity=name,
                aliases=aliases,
                count=5,
                min_authority=session.config.min_authority,
            )
        )
        review_results: list[WebSearchResult] = []
        if int(cfg.query_limit_per_entity) >= 2:
            review_text = f'"{name}" 评价 测评 使用感受'
            review_results = await session.search(
                _query(
                    kind="review",
                    query=review_text,
                    entity=name,
                    aliases=aliases,
                    count=5,
                    min_authority=session.config.min_authority,
                )
            )
        price = _price_info(price_results, name, aliases=aliases)
        if price is None and fetch_left > 0 and price_results:
            candidate = max(price_results, key=lambda item: (item.authority, item.rerank_score))
            page: WebFetchResult | None = await session.fetch(
                entity_key=name, kind="price", url=candidate.url
            )
            if page is not None:
                fetch_left -= 1
                price = _price_info(
                    [candidate], name, aliases=aliases, content_text=page.content, source=candidate
                )
        third: dict[str, Any] = {}
        if price:
            third["price"] = price
        reviews = _review_records(review_results, limit=3)
        if reviews:
            third["reviews"] = reviews
        payload = getattr(item, "payload", None)
        if isinstance(payload, dict) and price and (budget_min is not None or budget_max is not None):
            status, score = _reference_budget_status(price, budget_min, budget_max)
            third["reference_budget_match"] = {
                "status": status,
                "label": REF_BUDGET_LABELS.get(status, status),
                "budget_min": budget_min,
                "budget_max": budget_max,
            }
            if status != "unknown":
                # 参考价参与预算匹配：平台原文无价格时用第三方参考价补充预算判断
                if payload.get("budget_match") in (None, "unknown"):
                    payload["budget_match_original"] = payload.get("budget_match")
                    payload["budget_match"] = status
                    payload["budget_match_label"] = f"参考价：{REF_BUDGET_LABELS.get(status, status)}"
                    payload["budget_match_score"] = score
                    payload["budget_match_source"] = "third_party_reference"
                    payload["price_source"] = "third_party_reference"
                    budget_changed = True
                payload["reference_budget_match"] = status
                payload["reference_budget_match_label"] = REF_BUDGET_LABELS.get(status, status)
        if not third:
            continue
        third["warnings"] = list(warnings)
        entries.append(
            SupplementEntry(
                entity_key=name,
                entity_label=name,
                entity_type="item",
                target_rank=rank,
                third_party=third,
            )
        )
    if budget_changed:
        matched = sum(
            1
            for item in _section_items(result, "top_picks")
            if (getattr(item, "payload", {}) or {}).get("budget_match") == "within_budget"
        )
        result.metrics["budget_matched_count"] = matched
        result.metrics["no_budget_match"] = bool(matched == 0 and (budget_min is not None or budget_max is not None))
        result.metrics["budget_reference_used"] = True
        note = "部分未标注原文价格的条目已参考第三方网页价格参与预算匹配，实际以购买页面为准。"
        if note not in result.limitations:
            result.limitations.append(note)
        if note not in str(result.summary or ""):
            result.summary = f"{str(result.summary or '').rstrip()} {note}".strip()
    return WebSupplementOutcome(entries=entries, warnings=warnings if entries else [])


async def handle_buying_compare(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    overview = _section_items(result, "overview")[: int(cfg.entity_limit)]
    targets: list[str] = []
    for item in overview:
        label = _item_label(item, "overview")
        if label and label not in targets:
            targets.append(label)
    if not targets:
        for target in _as_list((getattr(ctx, "params", None) or {}).get("targets")):
            if target not in targets:
                targets.append(target)
    targets = targets[: int(cfg.entity_limit)]
    for rank, target in enumerate(targets, start=1):
        aliases = _aliases(target, ctx)
        first_results: list[WebSearchResult] = []
        first_results = await session.search(
            _query(
                kind="price_spec",
                query=f'"{target}" 价格 规格 参数 官方',
                entity=target,
                aliases=aliases,
                count=4,
                min_authority=session.config.min_authority,
            )
        )
        review_results: list[WebSearchResult] = []
        if int(cfg.query_limit_per_entity) >= 2:
            review_results = await session.search(
                _query(
                    kind="review",
                    query=f'"{target}" 测评 优缺点 使用体验',
                    entity=target,
                    aliases=aliases,
                    count=4,
                    min_authority=session.config.min_authority,
                )
            )
        third: dict[str, Any] = {}
        price = _price_info(first_results, target, aliases=aliases)
        if price:
            third["price"] = price
        specs = [
            _record(item, kind="spec", extra={"source_type": "official" if item.authority >= session.config.authoritative_authority else "third_party"})
            for item in first_results
            if is_official_like(item) and item.authority >= session.config.min_authority
        ][:2]
        if specs:
            third["specs"] = specs
        reviews = _review_records(review_results, limit=2)
        if reviews:
            third["reviews"] = reviews
        if not third:
            continue
        third["warnings"] = ["第三方规格与价格可能存在版本、容量和地区差异，以购买页面为准。"]
        entries.append(
            SupplementEntry(
                entity_key=target,
                entity_label=target,
                entity_type="target",
                target_rank=rank,
                third_party=third,
            )
        )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


async def handle_category_landscape(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    params = getattr(ctx, "params", None) or {}
    category = _clean(params.get("category") or getattr(getattr(ctx, "request", None), "keyword", "") or "", max_len=40)
    brands: list[str] = []
    for item in _section_items(result, "brands"):
        label = _item_label(item, "brands")
        if label and label not in brands:
            brands.append(label)
    for brand in _as_list(params.get("brands")):
        if brand not in brands:
            brands.append(brand)
    brands = brands[: int(cfg.entity_limit)]
    for rank, brand in enumerate(brands, start=1):
        aliases = _aliases(brand, ctx)
        profile_results = await session.search(
            _query(
                kind="price_spec",
                query=f'"{brand}" {category} 价格 官方 产品线',
                entity=brand,
                aliases=aliases,
                count=4,
                min_authority=session.config.min_authority,
            )
        )
        benchmark_results: list[WebSearchResult] = []
        if int(cfg.query_limit_per_entity) >= 2:
            benchmark_results = await session.search(
                _query(
                    kind="benchmark",
                    query=f'"{brand}" {category} 品牌 定位 测评',
                    entity=brand,
                    aliases=aliases,
                    count=3,
                    min_authority=session.config.min_authority,
                )
            )
        third: dict[str, Any] = {}
        price = _price_info(profile_results, brand, aliases=aliases)
        if price:
            third["price"] = price
            third["price_band"] = {
                "label": _price_band_label(float(price["min"]), float(price["max"])),
                "source": "third_party_reference",
                "note": "第三方参考价带不进入样本内价位带计数",
            }
        official_records = [
            _record(item, kind="profile", extra={"source_type": "official" if is_official_like(item) else "third_party"})
            for item in _merge_results(profile_results, benchmark_results)
            if is_official_like(item) and item.authority >= session.config.min_authority
        ][:2]
        if official_records:
            third["brand_profile"] = official_records
        if not third:
            continue
        third["warnings"] = ["第三方品牌定位与参考价带不代表市场份额或实时成交价。"]
        entries.append(
            SupplementEntry(
                entity_key=brand,
                entity_label=brand,
                entity_type="brand",
                target_rank=rank,
                third_party=third,
            )
        )
    # 行业报告：权威来源门槛，仅保留 authority >= authoritative_authority
    if category:
        report_results = await session.search(
            _query(
                kind="industry_report",
                query=f'"{category}" 市场 报告 竞争格局 品牌 排名',
                count=4,
                min_authority=session.config.authoritative_authority,
            )
        )
        records = []
        for item in report_results:
            text = result_text(item)
            methodology = ""
            match = re.search(r"(样本|调研|报告|数据|白皮书)[^。；\n]{0,30}", text)
            if match:
                methodology = _clean(match.group(0), max_len=80)
            records.append(
                _record(
                    item,
                    kind="industry_report",
                    extra={
                        "source_type": "industry_report",
                        "organization": item.display_site(),
                        "methodology_note": methodology,
                    },
                )
            )
        if records:
            entries.append(
                SupplementEntry(
                    entity_key=category,
                    entity_label=category,
                    entity_type="category",
                    third_party={
                        "industry_reports": records[:2],
                        "warnings": ["行业报告为第三方口径，排名与份额结论仅在有方法说明时参考。"],
                    },
                )
            )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


def _period_suffix(period: Any) -> str:
    text = str(period or "")
    years = [int(match.group(0)) for match in re.finditer(r"20\d{2}", text)]
    if years:
        return f" after:{min(years)}-01-01"
    return ""


async def handle_reputation(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    params = getattr(ctx, "params", None) or {}
    brands = _as_list(params.get("brands"))
    if not brands:
        seen: list[str] = []
        for section in getattr(result, "sections", []) or []:
            for item in getattr(section, "items", []) or []:
                payload = getattr(item, "payload", {}) or {}
                for obj in payload.get("objects") or []:
                    if isinstance(obj, str) and obj.strip() and obj.strip() not in seen:
                        seen.append(obj.strip())
        brands = seen
    brands = brands[: int(cfg.entity_limit)]
    suffix = _period_suffix(params.get("period"))
    for rank, brand in enumerate(brands, start=1):
        aliases = _aliases(brand, ctx)
        review_results = await session.search(
            _query(
                kind="review",
                query=f'"{brand}" 口碑 评价 测评{suffix}',
                entity=brand,
                aliases=aliases,
                count=4,
                min_authority=session.config.min_authority,
            )
        )
        incident_results: list[WebSearchResult] = []
        if int(cfg.query_limit_per_entity) >= 2:
            incident_results = await session.search(
                _query(
                    kind="reputation_negative",
                    query=f'"{brand}" 投诉 争议 事件 官方声明 召回{suffix}',
                    entity=brand,
                    aliases=aliases,
                    count=4,
                    min_authority=session.config.authoritative_authority,
                )
            )
        positive: list[dict[str, Any]] = []
        negative: list[dict[str, Any]] = []
        for item in review_results:
            polarity = classify_polarity(result_text(item))
            record = _record(item, kind="external_voice", extra={"label": polarity})
            if polarity in ("positive", "mixed") and len(positive) < 3:
                positive.append(record)
            if polarity in ("negative", "mixed") and len(negative) < 3:
                negative.append(record)
        incidents = [
            _record(item, kind="incident", extra={"label": classify_polarity(result_text(item))})
            for item in incident_results
            if has_negative_signal(result_text(item)) or is_official_like(item)
        ][:3]
        official_responses = [
            _record(item, kind="official_response", extra={"source_type": "official"})
            for item in incident_results
            if is_official_like(item)
        ][:2]
        third: dict[str, Any] = {}
        if positive:
            third["positive_themes"] = positive
        if negative:
            third["negative_themes"] = negative
        if incidents:
            third["incidents"] = incidents
        if official_responses:
            third["official_responses"] = official_responses
        if not third:
            continue
        third["warnings"] = ["第三方口碑仅反映公开网页讨论，不代表市场整体份额或官方结论。"]
        entries.append(
            SupplementEntry(
                entity_key=brand,
                entity_label=brand,
                entity_type="brand",
                target_rank=rank,
                third_party=third,
            )
        )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


async def handle_pitfall(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    terms = _context_text(ctx, max_len=60)
    pitfalls = _section_items(result, "pitfalls")[: int(cfg.entity_limit)]
    for rank, item in enumerate(pitfalls, start=1):
        label = _item_label(item, "pitfalls")
        if len(label) < 2:
            continue
        support_results = await session.search(
            _query(
                kind="complaint",
                query=f'"{label}" {terms} 避雷 投诉 质量问题'.strip(),
                count=4,
                min_authority=session.config.min_authority,
            )
        )
        official_results: list[WebSearchResult] = []
        if int(cfg.query_limit_per_entity) >= 2:
            official_results = await session.search(
                _query(
                    kind="official_policy",
                    query=f'"{label}" {terms} 官方 说明 召回 售后 保修'.strip(),
                    count=4,
                    min_authority=session.config.authoritative_authority,
                )
            )
        checks: list[dict[str, Any]] = []
        for item_result in official_results:
            checks.append(
                _record(
                    item_result,
                    kind="official_policy",
                    extra={"stance": "official_policy", "source_type": "official"},
                )
            )
        for item_result in support_results:
            text = result_text(item_result)
            refute = any(word in text for word in ("辟谣", "不实", "无需", "正常现象", "并非"))
            stance = "refute" if refute else "support"
            checks.append(_record(item_result, kind="complaint", extra={"stance": stance}))
        # 官方来源优先，限制 3 条
        checks.sort(key=lambda rec: (rec.get("stance") == "official_policy", rec.get("authority", -1), rec.get("rerank_score", 0)), reverse=True)
        checks = checks[:3]
        if not checks:
            continue
        entries.append(
            SupplementEntry(
                entity_key=label,
                entity_label=label,
                entity_type="pitfall",
                target_rank=rank,
                third_party={
                    "checks": checks,
                    "warnings": ["官方条款、召回与保修信息以最新官方公告为准；第三方核实仅供购前参考。"],
                },
            )
        )
    # 购前确认项外部核实
    check_items = _section_items(result, "checks")[:3]
    for rank, item in enumerate(check_items, start=1):
        label = _item_label(item, "checks")
        if len(label) < 2:
            continue
        results = await session.search(
            _query(
                kind="official_policy",
                query=f'"{label}" {terms} 官方 保修 退换 政策'.strip(),
                count=3,
                min_authority=session.config.authoritative_authority,
            )
        )
        if not results:
            continue
        entries.append(
            SupplementEntry(
                entity_key=label,
                entity_label=label,
                entity_type="check",
                target_rank=rank,
                third_party={
                    "official_checks": [
                        _record(item_result, kind="official_policy", extra={"stance": "official_policy", "source_type": "official"})
                        for item_result in results[:2]
                    ],
                    "warnings": ["购前确认项的外部核实来自公开网页，具体条款以官方页面为准。"],
                },
            )
        )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


async def handle_faq(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    params = getattr(ctx, "params", None) or {}
    product = _clean(params.get("product") or getattr(getattr(ctx, "request", None), "keyword", "") or "", max_len=60)
    quotas = {"pre_purchase": 3, "after_sales": 3, "usage": 2, "objections": 2}
    selected: list[tuple[str, Any]] = []
    for section_key, limit in quotas.items():
        for item in _section_items(result, section_key)[:limit]:
            selected.append((section_key, item))
    selected = selected[: int(cfg.entity_limit)]
    fetch_left = int(cfg.fetch_limit)
    for rank, (section_key, item) in enumerate(selected, start=1):
        question = _item_label(item, section_key)
        if len(question) < 3:
            continue
        results = await session.search(
            _query(
                kind="faq",
                query=f'{product} "{question}" 官方 说明 FAQ'.strip(),
                count=4,
                min_authority=session.config.min_authority,
            )
        )
        official = [
            item_result
            for item_result in results
            if item_result.authority >= session.config.authoritative_authority and is_official_like(item_result)
        ]
        third_party = [item_result for item_result in results if item_result not in official]
        policy_like = section_key == "after_sales" or any(
            word in question for word in ("保修", "退换", "售后", "政策", "维修", "发票")
        )
        if policy_like and not official and fetch_left > 0 and results:
            candidate = results[0]
            if is_official_like(candidate):
                page = await session.fetch(entity_key=question, kind="faq_policy", url=candidate.url)
                if page is not None:
                    fetch_left -= 1
                    answer = _clean(page.content, max_len=260)
                    if answer:
                        official = [candidate]
                        third_party = []
                        official_answer = {
                            "source_type": "official",
                            "answer_points": [answer],
                            "summary": answer,
                            "quote": answer[:180],
                            "url": candidate.url,
                            "site_name": candidate.display_site(),
                            "published_at": candidate.date,
                            "authority": candidate.authority,
                            "rerank_score": round(float(candidate.rerank_score), 3),
                        }
                    else:
                        official_answer = None
                else:
                    official_answer = None
            else:
                official_answer = None
        else:
            official_answer = None
        answers: list[dict[str, Any]] = []
        if official_answer is not None:
            answers.append(official_answer)
        elif official:
            top = official[0]
            answers.append(
                _record(
                    top,
                    kind="official_answer",
                    extra={
                        "source_type": "official",
                        "answer_points": [result_summary(top)],
                        "summary": result_summary(top),
                    },
                )
            )
        for item_result in third_party[:2]:
            answers.append(
                _record(
                    item_result,
                    kind="third_party_answer",
                    extra={
                        "source_type": "third_party",
                        "answer_points": [result_summary(item_result)],
                        "summary": result_summary(item_result),
                    },
                )
            )
        if not answers:
            continue
        entries.append(
            SupplementEntry(
                entity_key=question,
                entity_label=question,
                entity_type="question",
                target_rank=rank,
                third_party={
                    "external_answers": answers,
                    "policy_reference": policy_like,
                    "warnings": ["外部补充回答中，官方来源以页面时效和适用地区为准，第三方回答未经品牌确认。"],
                },
            )
        )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


async def handle_persona_journey(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    params = getattr(ctx, "params", None) or {}
    category = _clean(params.get("category") or getattr(getattr(ctx, "request", None), "keyword", "") or "", max_len=50)
    section_keys = ("personas", "scenarios", "motivations", "decision_factors", "alternatives", "barriers")
    selected: list[tuple[str, Any]] = []
    for section_key in section_keys:
        for item in _section_items(result, section_key)[:2]:
            selected.append((section_key, item))
    selected = selected[: int(cfg.entity_limit)]
    for rank, (section_key, item) in enumerate(selected, start=1):
        label = _item_label(item, section_key)
        if len(label) < 2:
            continue
        results = await session.search(
            _query(
                kind="research",
                query=f'"{label}" {category} 用户 调研 报告'.strip(),
                count=3,
                min_authority=session.config.min_authority,
            )
        )
        records: list[dict[str, Any]] = []
        for item_result in results[:2]:
            text = result_text(item_result)
            is_research = item_result.authority >= session.config.authoritative_authority and any(
                word in text for word in ("报告", "研究", "调研", "白皮书", "样本", "数据")
            )
            methodology = ""
            match = re.search(r"(样本|调研|调查|研究|数据)[^。；\n]{0,30}", text)
            if match:
                methodology = _clean(match.group(0), max_len=80)
            records.append(
                _record(
                    item_result,
                    kind="external_context",
                    extra={
                        "source_type": "research" if is_research else "media_or_community",
                        "organization": item_result.display_site(),
                        "methodology_note": methodology,
                    },
                )
            )
        if not records:
            continue
        entries.append(
            SupplementEntry(
                entity_key=label,
                entity_label=label,
                entity_type=section_key,
                target_rank=rank,
                third_party={
                    "external_context": records,
                    "warnings": ["外部研究口径和样本与平台公开样本不同，不可直接相加或替代。"],
                },
            )
        )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


async def handle_content_insight(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    params = getattr(ctx, "params", None) or {}
    keyword = _clean(getattr(getattr(ctx, "request", None), "keyword", "") or "", max_len=50)
    focus = _clean(params.get("focus") or "", max_len=30)
    selections: list[tuple[str, Any]] = []
    for item in _section_items(result, "angles")[:3]:
        selections.append(("angles", item))
    remaining = max(0, int(cfg.entity_limit) - len(selections))
    for item in _section_items(result, "title_patterns")[: min(5, remaining)]:
        selections.append(("title_patterns", item))
    today = session.clock.now()
    for rank, (section_key, item) in enumerate(selections[: int(cfg.entity_limit)], start=1):
        label = _item_label(item, section_key)
        if len(label) < 2:
            continue
        query_text = (
            f'"{label}" {keyword} 爆款 选题 内容 {focus}'.strip()
            if section_key == "angles"
            else f'"{keyword}" {label} 标题 示例 案例 {focus}'.strip()
        )
        results = await session.search(
            _query(
                kind="content_example",
                query=query_text,
                count=4,
                min_authority=session.config.min_authority,
                max_per_domain=1,
            )
        )
        references: list[dict[str, Any]] = []
        for item_result in results[:3]:
            text = result_text(item_result)
            platform = infer_platform_from_url(item_result.url)
            is_trend = any(word in text for word in ("趋势", "报告", "白皮书", "年度", "热度", "指数"))
            age_ok = True
            from .filters import parse_result_date

            published = parse_result_date(item_result.date)
            if published is not None and (today - published).days > 540:
                age_ok = False
            if is_trend and age_ok:
                kind = "trend_signal"
            elif any(word in text for word in ("结构", "模板", "公式", "开头", "结尾")) or section_key == "title_patterns":
                kind = "structure_example" if any(word in text for word in ("结构", "模板", "公式")) else "title_example"
            else:
                kind = "title_example"
            references.append(
                _record(
                    item_result,
                    kind=kind,
                    extra={
                        "platform": platform,
                        "structure_label": label if kind == "structure_example" else "",
                        "trend_fresh": bool(age_ok),
                    },
                )
            )
        if not references:
            continue
        entries.append(
            SupplementEntry(
                entity_key=label,
                entity_label=label,
                entity_type=section_key,
                target_rank=rank,
                third_party={
                    "references": references,
                    "warnings": ["外部标题与结构案例仅作选题参考，互动比较仍以同平台样本为准。"],
                },
            )
        )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


async def handle_voc(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    params = getattr(ctx, "params", None) or {}
    product = _clean(params.get("product") or getattr(getattr(ctx, "request", None), "keyword", "") or "", max_len=60)
    quotas = {"must_have": 3, "nice_to_have": 3, "small_needs": 2, "complaints": 2}
    selected: list[tuple[str, Any]] = []
    for section_key, limit in quotas.items():
        for item in _section_items(result, section_key)[:limit]:
            selected.append((section_key, item))
    selected = selected[: int(cfg.entity_limit)]
    for rank, (section_key, item) in enumerate(selected, start=1):
        need = _item_label(item, section_key)
        if len(need) < 2:
            continue
        results = await session.search(
            _query(
                kind="benchmark",
                query=f'"{need}" {product} 功能 支持 官方'.strip(),
                count=4,
                min_authority=session.config.min_authority,
            )
        )
        official_hits = [
            item_result
            for item_result in results
            if item_result.authority >= session.config.authoritative_authority and is_official_like(item_result)
        ]
        status = "unknown"
        if official_hits:
            combined = normalize_text(" ".join(result_text(item_result) for item_result in official_hits))
            negative = any(word in combined for word in ("不支持", "暂不支持", "无此功能", "没有该功能"))
            positive = any(word in combined for word in ("支持", "具备", "提供", "内置", "可实现"))
            status = "supported" if positive and not negative else "not_found"
        risks = [
            _record(item_result, kind="risk", extra={"source_type": "official_risk"})
            for item_result in results
            if item_result.authority >= session.config.authoritative_authority
            and has_negative_signal(result_text(item_result))
        ][:2]
        references = [
            _record(
                item_result,
                kind="benchmark",
                extra={"source_type": "official" if item_result in official_hits else "third_party"},
            )
            for item_result in (official_hits[:1] + [r for r in results if r not in official_hits][:2])
        ]
        if not references and not risks:
            continue
        third: dict[str, Any] = {
            "benchmark_status": status,
            "benchmarks": references,
            "warnings": [
                "外部官方页面未检索到支持说明时仅表示本次未找到，不代表产品一定不支持。"
            ],
        }
        if risks:
            third["external_risk_signals"] = risks
        entries.append(
            SupplementEntry(
                entity_key=need,
                entity_label=need,
                entity_type=section_key,
                target_rank=rank,
                third_party=third,
            )
        )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


async def handle_monitoring(ctx: Any, result: Any, session: Any, cfg: Any) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    new_items = _section_items(result, "new_topics")
    negative_items = _section_items(result, "rising_negative")
    if not new_items and not negative_items:
        # 监控无变化时不检索外部信号
        return WebSupplementOutcome(entries=[], warnings=[])
    selected: list[tuple[str, Any]] = []
    for item in new_items[:4]:
        selected.append(("new_topic", item))
    for item in negative_items[:4]:
        selected.append(("rising_negative", item))
    selected = selected[: int(cfg.entity_limit)]
    params = getattr(ctx, "params", None) or {}
    keyword = _clean(getattr(getattr(ctx, "request", None), "keyword", "") or "", max_len=50)
    compare_window = int(params.get("compare_window") or 7)
    window_days = max(7, min(30, compare_window if compare_window > 1 else 7))
    now = session.clock.now()
    after = (now - timedelta(days=window_days)).strftime("%Y-%m-%d")
    for rank, (entity_type, item) in enumerate(selected, start=1):
        topic = _item_label(item, entity_type)
        if len(topic) < 2:
            continue
        results = await session.search(
            _query(
                kind="news",
                query=f'"{topic}" {keyword} 新闻 投诉 通报 风险 after:{after}'.strip(),
                count=4,
                min_authority=session.config.min_authority,
                max_age_days=window_days,
                require_date=True,
            )
        )
        signals: list[dict[str, Any]] = []
        for item_result in results[:3]:
            text = result_text(item_result)
            official_like = is_official_like(item_result) and item_result.authority >= session.config.authoritative_authority
            if official_like and (has_negative_signal(text) or any(word in text for word in ("通报", "召回", "处罚", "监管", "警告"))):
                kind = "regulator"
            elif has_negative_signal(text):
                kind = "complaint"
            elif official_like:
                kind = "official"
            elif any(word in text for word in ("新闻", "报道", "发布", "回应")):
                kind = "news"
            else:
                kind = "social"
            signals.append(_record(item_result, kind=kind))
        high = any(
            signal.get("kind") in ("regulator", "official")
            and signal.get("authority", 0) >= session.config.authoritative_authority
            and has_negative_signal(f"{signal.get('title', '')} {signal.get('summary', '')}")
            for signal in signals
        )
        if signals:
            alert_level = "high" if high else "medium"
        else:
            alert_level = "none"
        third: dict[str, Any] = {
            "external_signals": signals,
            "external_signal_count": len(signals),
            "external_alert_level": alert_level,
            "window_days": window_days,
            "note": "本窗口暂未发现外部公开信号，不代表不存在线下或未公开问题。" if not signals else "",
            "warnings": ["外部信号仅覆盖可检索公开网页，不能替代内部监测和官方通报。"],
        }
        entries.append(
            SupplementEntry(
                entity_key=topic,
                entity_label=topic,
                entity_type=entity_type,
                target_rank=rank,
                third_party=third,
            )
        )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


async def handle_pain_point(
    ctx: Any,
    doc: Any,
    pain_points: list[Any],
    opportunities: list[Any],
    session: Any,
    cfg: Any,
) -> WebSupplementOutcome:
    entries: list[SupplementEntry] = []
    keyword = _clean(getattr(getattr(ctx, "request", None), "keyword", "") or "", max_len=50)
    points = list(pain_points or [])[: min(5, int(cfg.entity_limit))]
    for point in points:
        title = _clean(getattr(point, "title", "") or (point.get("title") if isinstance(point, dict) else ""), max_len=80)
        rank = getattr(point, "rank", None) if not isinstance(point, dict) else point.get("rank")
        if len(title) < 2:
            continue
        discussion = await session.search(
            _query(
                kind="discussion",
                query=f'"{title}" {keyword} 痛点 问题 讨论'.strip(),
                count=4,
                min_authority=session.config.min_authority,
            )
        )
        industry_results: list[WebSearchResult] = []
        if int(cfg.query_limit_per_entity) >= 2:
            industry_results = await session.search(
                _query(
                    kind="industry_policy",
                    query=f'"{title}" {keyword} 行业 报告 政策 解决方案'.strip(),
                    count=3,
                    min_authority=session.config.authoritative_authority,
                )
            )
        records: list[dict[str, Any]] = []
        for item_result in discussion:
            text = result_text(item_result)
            kind = "alternative" if any(word in text for word in ("替代", "解决方案", "可以试试", "平替")) else "discussion"
            records.append(_record(item_result, kind=kind))
        for item_result in industry_results:
            text = result_text(item_result)
            kind = "policy" if any(word in text for word in ("政策", "法规", "标准", "监管", "政府", "通知")) else "industry"
            records.append(_record(item_result, kind=kind, extra={"source_type": "authoritative"}))
        # 政策与行业类已通过权威门槛，讨论类保持普通门槛
        filtered_records = []
        for record in records:
            if record.get("kind") in ("policy", "industry") and record.get("authority", 0) < session.config.authoritative_authority:
                continue
            filtered_records.append(record)
        # 优先保留权威来源，每痛点最多 2 条；热度按过滤前的独立来源域名评估
        filtered_records.sort(key=lambda rec: (rec.get("authority", -1), rec.get("rerank_score", 0)), reverse=True)
        domains = {record.get("site_name") for record in filtered_records if record.get("site_name")}
        heat = "high" if len(domains) >= 3 else ("medium" if len(domains) == 2 else "low")
        filtered_records = filtered_records[:2]
        if not filtered_records:
            continue
        entries.append(
            SupplementEntry(
                entity_key=title,
                entity_label=title,
                entity_type="pain_point",
                target_rank=int(rank) if isinstance(rank, int) else None,
                third_party={
                    "context": filtered_records,
                    "external_heat": heat,
                    "warnings": ["外部背景仅作佐证参考，不代表平台样本频次或市场规模。"],
                },
            )
        )
    for index, opp in enumerate(list(opportunities or [])[:2], start=1):
        title = _clean(
            getattr(opp, "title", "") or (opp.get("title") if isinstance(opp, dict) else ""),
            max_len=80,
        )
        if len(title) < 2:
            continue
        results = await session.search(
            _query(
                kind="opportunity",
                query=f'"{title}" {keyword} 市场 机会 案例 方案'.strip(),
                count=3,
                min_authority=session.config.min_authority,
            )
        )
        records = [_record(item_result, kind="opportunity_reference") for item_result in results[:2]]
        if not records:
            continue
        entries.append(
            SupplementEntry(
                entity_key=title,
                entity_label=title,
                entity_type="opportunity",
                target_rank=index,
                third_party={
                    "references": records,
                    "warnings": ["外部案例仅供选题与环境参考，不代表平台样本结论。"],
                },
            )
        )
    return WebSupplementOutcome(entries=entries, warnings=[THIRD_PARTY_WARNING] if entries else [])


HANDLERS: dict[str, Callable[..., Any]] = {
    "pain_point": handle_pain_point,
    "pitfall": handle_pitfall,
    "buying_compare": handle_buying_compare,
    "reputation": handle_reputation,
    "faq": handle_faq,
    "persona_journey": handle_persona_journey,
    "content_insight": handle_content_insight,
    "recommendation": handle_recommendation,
    "voc": handle_voc,
    "category_landscape": handle_category_landscape,
    "monitoring": handle_monitoring,
}


def get_handler(template_id: str) -> Callable[..., Any] | None:
    return HANDLERS.get(str(template_id or ""))


__all__ = ["HANDLERS", "get_handler"]
