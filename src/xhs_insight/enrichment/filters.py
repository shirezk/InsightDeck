"""第三方网页结果的通用过滤、实体匹配、去重和辅助解析。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence
from urllib.parse import urlsplit

from ..pipeline.relevance import normalize_text
from .models import WebSearchResult, domain_of

_AD_KEYWORDS = (
    "优惠券",
    "领券",
    "券后",
    "满减",
    "低价直达",
    "限时秒杀",
    "广告",
    "推广",
    "软文",
    "代购微信",
    "加微信",
    "领取红包",
)
_PRICE_PATTERNS = (
    re.compile(r"[¥￥]\s*(\d{1,7}(?:\.\d{1,2})?)"),
    re.compile(
        r"(?:价格|价位|售价|参考价|到手价|活动价|专柜价|官方价|仅售)\s*[:：]?\s*[¥￥]?\s*(\d{1,7}(?:\.\d{1,2})?)"
    ),
    re.compile(r"(\d{1,7}(?:\.\d{1,2})?)\s*元"),
)
_POSITIVE_WORDS = (
    "推荐",
    "好闻",
    "好看",
    "喜欢",
    "满意",
    "值得",
    "划算",
    "惊喜",
    "舒服",
    "持久",
    "方便",
    "实用",
    "靠谱",
    "回购",
    "必入",
)
_NEGATIVE_WORDS = (
    "踩雷",
    "避雷",
    "翻车",
    "差评",
    "不好",
    "难用",
    "缺点",
    "问题",
    "投诉",
    "鸡肋",
    "后悔",
    "过敏",
    "漏水",
    "异味",
    "退货",
    "涨价",
    "虚假",
)


def parse_result_date(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def result_text(result: WebSearchResult, *, include_content: bool = False) -> str:
    parts = [result.title, result.snippet, result.summary]
    if include_content:
        parts.append(result.content)
    return "\n".join(part for part in parts if part)


def result_mentions_entity(
    result: WebSearchResult,
    entity: str | None,
    aliases: Sequence[str] = (),
) -> bool:
    if not entity:
        return True
    haystack = normalize_text(result_text(result, include_content=True))
    if not haystack:
        return False
    for candidate in (entity, *aliases):
        target = normalize_text(candidate)
        if len(target) >= 2 and target in haystack:
            return True
    return False


def _valid_http_url(url: str) -> bool:
    text = str(url or "").strip()
    if not text or len(text) > 8192:
        return False
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    if parts.username or parts.password:
        return False
    host = parts.hostname.lower()
    if host in ("localhost", "127.0.0.1", "0.0.0.0") or host.endswith(".local"):
        return False
    return True


def filter_web_results(
    results: Iterable[WebSearchResult],
    *,
    entity: str | None = None,
    aliases: Sequence[str] = (),
    min_rerank_score: float = 1.5,
    min_authority: int = 2,
    max_age_days: int | None = None,
    require_date: bool = False,
    max_per_domain: int = 1,
    exclude_keywords: Sequence[str] = (),
    exclude_domains: Sequence[str] = (),
    now: datetime | None = None,
) -> list[WebSearchResult]:
    """过滤低相关、低权威、过期、跑题、广告和重复来源结果。"""
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = current - timedelta(days=max_age_days) if max_age_days else None
    excluded_domains = {str(item).lower().strip() for item in exclude_domains if item}
    keywords = tuple(exclude_keywords) or _AD_KEYWORDS
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    domain_counts: dict[str, int] = {}
    kept: list[WebSearchResult] = []
    for item in results:
        if not _valid_http_url(item.url):
            continue
        if item.rerank_score < min_rerank_score:
            continue
        if int(item.authority) < min_authority:
            continue
        domain = domain_of(item.url)
        if domain and any(domain == bad or domain.endswith("." + bad) for bad in excluded_domains):
            continue
        title_summary = f"{item.title}\n{item.summary}\n{item.snippet}"
        if any(keyword and keyword in title_summary for keyword in keywords):
            continue
        if entity and not result_mentions_entity(item, entity, aliases):
            continue
        published = parse_result_date(item.date)
        if require_date and published is None:
            continue
        if cutoff is not None and published is not None and published < cutoff:
            continue
        url_key = item.url.split("#", 1)[0]
        title_key = normalize_text(item.title)
        if url_key in seen_urls:
            continue
        if title_key and len(title_key) >= 6 and title_key in seen_titles:
            continue
        if domain:
            if domain_counts.get(domain, 0) >= max(1, int(max_per_domain)):
                continue
            domain_counts[domain] = domain_counts.get(domain, 0) + 1
        seen_urls.add(url_key)
        if title_key:
            seen_titles.add(title_key)
        kept.append(item)
    return kept


def result_quote(result: WebSearchResult, *, max_len: int = 200) -> str:
    """取可核对的短原文：优先 snippet，其次 summary 首句，最后 title。"""
    for candidate in (result.snippet, result.summary, result.content, result.title):
        text = " ".join(str(candidate or "").split())
        if not text:
            continue
        if len(text) > max_len:
            sentence = re.split(r"[。！？；\n]", text, maxsplit=1)[0].strip()
            text = sentence if 8 <= len(sentence) <= max_len else text[:max_len]
        return text
    return ""


def result_summary(result: WebSearchResult, *, max_len: int = 260) -> str:
    text = " ".join(str(result.summary or result.snippet or result.title or "").split())
    return text[:max_len]


_PRICE_CONTEXT_EXCLUDE = (
    "满",
    "减",
    "券",
    "优惠",
    "立减",
    "返",
    "积分",
    "运费",
    "月销",
    "人付款",
    "折扣",
)


def extract_cny_prices(text: str) -> list[float]:
    """从文本中提取合理人民币金额，过滤满减、优惠券、积分等非商品价格数字。"""
    raw = str(text or "").replace(",", "")
    values: list[float] = []
    for pattern in _PRICE_PATTERNS:
        for match in pattern.finditer(raw):
            try:
                value = float(match.group(1))
            except (TypeError, ValueError):
                continue
            if not (1 <= value <= 200_000) or value in values:
                continue
            context = raw[max(0, match.start() - 10) : min(len(raw), match.end() + 10)]
            if any(word in context for word in _PRICE_CONTEXT_EXCLUDE):
                continue
            values.append(value)
    return sorted(values)


def classify_polarity(text: str) -> str:
    norm = normalize_text(text)
    pos = sum(1 for word in _POSITIVE_WORDS if word in norm)
    neg = sum(1 for word in _NEGATIVE_WORDS if word in norm)
    if pos and neg:
        return "mixed"
    if neg > pos:
        return "negative"
    if pos > neg:
        return "positive"
    return "neutral"


def is_official_like(result: WebSearchResult) -> bool:
    domain = domain_of(result.url)
    text = f"{result.title} {result.site_name or ''}"
    domain_official = domain.endswith(".gov.cn") or domain.endswith(".edu.cn") or domain.endswith(".org.cn")
    text_official = any(
        word in text for word in ("官方", "官网", "旗舰店", "公告", "声明", "通告", "说明书", "白皮书", "标准")
    )
    return bool(domain_official or text_official or int(result.authority) >= 3)


def infer_platform_from_url(url: str) -> str:
    domain = domain_of(url)
    mapping = (
        ("xiaohongshu.com", "xiaohongshu"),
        ("xhslink.com", "xiaohongshu"),
        ("zhihu.com", "zhihu"),
        ("weibo.com", "weibo"),
        ("weibo.cn", "weibo"),
        ("bilibili.com", "bilibili"),
        ("bilibili.tv", "bilibili"),
        ("douyin.com", "douyin"),
        ("iesdouyin.com", "douyin"),
    )
    for suffix, platform in mapping:
        if domain == suffix or domain.endswith("." + suffix):
            return platform
    return "web"


def has_negative_signal(text: str) -> bool:
    norm = normalize_text(text)
    return any(
        word in norm
        for word in ("投诉", "召回", "通报", "处罚", "风险", "曝光", "翻车", "事故", "警告", "立案", "下架", "维权")
    )


def to_result_dict(result: WebSearchResult, *, include_quote: bool = True) -> dict:
    data = {
        "title": result.title,
        "url": result.url,
        "site_name": result.display_site(),
        "published_at": result.date,
        "authority": result.authority,
        "rerank_score": round(float(result.rerank_score), 3),
        "summary": result_summary(result),
    }
    if include_quote:
        data["quote"] = result_quote(result)
    return data


__all__ = [
    "classify_polarity",
    "domain_of",
    "extract_cny_prices",
    "filter_web_results",
    "has_negative_signal",
    "infer_platform_from_url",
    "is_official_like",
    "normalize_text",
    "parse_result_date",
    "result_mentions_entity",
    "result_quote",
    "result_summary",
    "result_text",
    "to_result_dict",
]
