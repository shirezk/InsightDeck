"""recommendation（好物与礼物推荐）模板策略：LLM 抽取 + 证据校验 + 确定性聚合与规则降级。"""

from __future__ import annotations

import math
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.prompts import RECOMMENDATION_SCHEMA_SUMMARY, build_recommendation_extract_messages
from ...models import (
    CorpusTag,
    Evidence,
    TemplateItem,
    TemplateResult,
    TemplateSection,
)
from ..analyze import AnalysisFailed, AnalysisOutcome
from ..corpus import build_corpus, normalize_for_match
from ..relevance import extract_core_terms
from ..template_support import (
    EvidenceIndex,
    platform_coverage,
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

SENTIMENT_LABELS = {
    "positive": "推荐倾向",
    "negative": "谨慎看待",
    "neutral": "中性观察",
    "mixed": "褒贬不一",
}

SENTIMENT_ALIASES = {
    "positive": "positive",
    "正向": "positive",
    "正面": "positive",
    "推荐": "positive",
    "negative": "negative",
    "负向": "negative",
    "负面": "negative",
    "不推荐": "negative",
    "neutral": "neutral",
    "中性": "neutral",
    "mixed": "mixed",
    "争议": "mixed",
    "褒贬不一": "mixed",
    "正负混合": "mixed",
}

TIP_CATEGORIES = (
    "提前购买",
    "物流时效",
    "尺寸口味",
    "个性化定制",
    "包装",
    "预算控制",
    "避坑提醒",
    "其他",
)

TIP_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("提前购买", ("提前", "尽早", "趁早", "越早", "提前买", "提前准备")),
    (
        "物流时效",
        ("物流", "快递", "发货", "配送", "到货", "时效", "延迟", "赶不上", "来不及"),
    ),
    ("尺寸口味", ("尺寸", "尺码", "规格", "大小", "口味", "味道", "容量", "色号")),
    ("个性化定制", ("定制", "刻字", "刺绣", "照片", "相册", "名字", "个性化", "手工", "定做")),
    ("包装", ("包装", "礼盒", "礼袋", "贺卡", "丝带", "仪式感", "精美包装", "礼盒装")),
    ("预算控制", ("预算", "性价比", "平价", "便宜", "太贵", "超预算", "划算", "价格")),
    (
        "避坑提醒",
        ("注意", "避雷", "踩雷", "别买", "不要买", "退货", "售后", "质量", "易碎", "破损", "缺货"),
    ),
)

GIFT_CONTEXT_WORDS = (
    "送",
    "礼物",
    "礼品",
    "礼盒",
    "送礼",
    "买",
    "下单",
    "提前",
    "包装",
    "定制",
    "注意",
    "避雷",
    "踩雷",
    "物流",
    "快递",
)

CAUTION_TRIGGERS = (
    "提前",
    "尽早",
    "物流",
    "快递",
    "发货",
    "配送",
    "时效",
    "尺寸",
    "尺码",
    "规格",
    "口味",
    "味道",
    "定制",
    "刻字",
    "预算",
    "保质期",
    "易碎",
    "破损",
    "缺货",
    "断货",
    "延迟",
    "赶不上",
    "注意",
    "避雷",
    "踩雷",
    "别买",
    "退货",
    "售后",
    "记得",
)

POSITIVE_WORDS = (
    "好看",
    "好用",
    "推荐",
    "喜欢",
    "不错",
    "满意",
    "高级",
    "精致",
    "实用",
    "划算",
    "性价比高",
    "仪式感",
    "可爱",
    "质感",
    "值得",
    "适合",
    "惊喜",
    "贴心",
    "舒服",
    "口碑好",
)

NEGATIVE_WORDS = (
    "不推荐",
    "踩雷",
    "避雷",
    "别买",
    "失望",
    "后悔",
    "太贵",
    "不值",
    "难用",
    "不喜欢",
    "鸡肋",
    "智商税",
    "破损",
    "易碎",
    "延迟",
    "来不及",
    "缺货",
    "质量差",
    "不好",
)

NEGATION_PREFIXES = ("不", "没", "别", "无", "非")

RECIPIENT_VARIANT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "女生",
        ("女生", "女孩", "女友", "女朋友", "女盆友", "闺蜜", "姐妹", "小姐姐", "老婆", "媳妇", "女士", "女性"),
    ),
    ("男友", ("男友", "男朋友", "男盆友", "男生", "男孩", "老公", "男士", "男性")),
    ("父母", ("父母", "爸妈", "妈妈", "爸爸", "长辈", "老人")),
    ("朋友", ("朋友", "同事", "同学")),
    ("孩子", ("孩子", "小朋友", "儿童", "宝宝", "小孩")),
    ("学生", ("学生", "同学", "上学")),
)

MALE_GENDER_MARKERS = (
    "男士",
    "男香",
    "男款",
    "男生",
    "男孩",
    "男友",
    "男朋友",
    "男盆友",
    "老公",
    "送男",
    "男用",
    "适合男",
    "给他",
)
FEMALE_GENDER_MARKERS = (
    "女士",
    "女香",
    "女款",
    "女生",
    "女孩",
    "女友",
    "女朋友",
    "女盆友",
    "闺蜜",
    "姐妹",
    "老婆",
    "媳妇",
    "送女",
    "女用",
    "适合女",
    "给她",
)

FALLBACK_RECIPIENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("送女生", ("送女生", "女生", "女孩", "小姐姐")),
    ("送女友", ("送女友", "送女朋友", "女朋友", "女友", "老婆", "媳妇")),
    ("送闺蜜", ("送闺蜜", "闺蜜", "姐妹")),
    ("送男友", ("送男友", "送男朋友", "男朋友", "男友", "老公")),
    ("送男生", ("送男生", "男生", "男孩")),
    ("送父母", ("送父母", "送爸妈", "父母", "妈妈", "爸爸", "爸妈", "长辈")),
    ("送朋友", ("送朋友", "朋友", "同事", "同学")),
    ("送孩子", ("送孩子", "孩子", "小朋友", "儿童", "宝宝")),
    ("送学生", ("学生党", "学生", "上学")),
)

FALLBACK_OCCASIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("圣诞节", ("圣诞节", "圣诞")),
    ("生日", ("生日",)),
    ("情人节", ("情人节", "七夕")),
    ("纪念日", ("纪念日", "周年")),
    ("毕业", ("毕业礼物", "毕业", "升学")),
    ("新年", ("新年", "春节", "元旦", "过年")),
    ("结婚", ("结婚", "新婚", "婚礼")),
    ("母亲节", ("母亲节",)),
    ("父亲节", ("父亲节",)),
)

FALLBACK_ITEMS: tuple[dict[str, Any], ...] = (
    {"name": "香薰蜡烛", "category": "香氛蜡烛", "keywords": ("香薰蜡烛", "香薰", "蜡烛")},
    {
        "name": "实用小家电",
        "category": "小家电",
        "keywords": (
            "实用小家电",
            "小家电",
            "加湿器",
            "按摩仪",
            "早餐机",
            "电煮锅",
            "吹风机",
            "空气炸锅",
            "榨汁杯",
        ),
    },
    {"name": "围巾", "category": "保暖配饰", "keywords": ("围巾", "披肩", "针织围巾")},
    {"name": "保温杯", "category": "杯具", "keywords": ("保温杯", "水杯", "马克杯", "杯子")},
    {"name": "护手霜", "category": "身体护理", "keywords": ("护手霜",)},
    {"name": "香水", "category": "香氛", "keywords": ("香水", "香氛喷雾")},
    {"name": "口红", "category": "彩妆", "keywords": ("口红", "唇釉", "唇膏")},
    {"name": "巧克力", "category": "食品礼盒", "keywords": ("巧克力",)},
    {"name": "鲜花", "category": "鲜花礼赠", "keywords": ("鲜花", "花束", "花店", "玫瑰花", "向日葵")},
    {"name": "毛绒玩偶", "category": "玩偶摆件", "keywords": ("毛绒玩具", "毛绒玩偶", "玩偶", "公仔", "毛绒")},
    {"name": "桌面摆件", "category": "家居摆件", "keywords": ("摆件", "摆台", "相框", "装饰画")},
    {"name": "饰品", "category": "配饰", "keywords": ("项链", "手链", "耳环", "耳钉", "饰品", "首饰")},
    {"name": "耳机", "category": "数码小物", "keywords": ("蓝牙耳机", "头戴耳机", "耳机")},
    {"name": "充电宝", "category": "数码小物", "keywords": ("充电宝", "移动电源")},
    {
        "name": "护肤品",
        "category": "美妆护肤",
        "keywords": ("护肤品", "护肤套装", "面霜", "精华", "面膜", "身体乳"),
    },
    {"name": "零食礼盒", "category": "食品礼盒", "keywords": ("零食礼盒", "零食", "坚果", "饼干")},
    {"name": "茶具", "category": "茶礼", "keywords": ("茶具", "茶叶", "茶杯")},
    {"name": "咖啡器具", "category": "咖啡用具", "keywords": ("咖啡杯", "手冲壶", "咖啡机", "咖啡")},
    {"name": "手套帽子", "category": "保暖配饰", "keywords": ("手套", "帽子", "针织帽")},
    {"name": "文具手账", "category": "文具", "keywords": ("文具", "笔记本", "手账", "钢笔", "书签")},
    {"name": "音箱", "category": "数码小物", "keywords": ("音箱", "蓝牙音箱")},
    {"name": "定制礼物", "category": "个性化定制", "keywords": ("定制礼物", "照片定制", "刻字", "定制相册", "手工定制", "定制")},
    {"name": "蛋糕甜品", "category": "食品礼盒", "keywords": ("蛋糕", "甜品", "马卡龙", "曲奇")},
    {"name": "包包", "category": "箱包配饰", "keywords": ("包包", "钱包", "卡包", "帆布包", "托特包")},
    {"name": "手机壳", "category": "数码配件", "keywords": ("手机壳", "钥匙扣", "挂件")},
    {"name": "图书绘本", "category": "文创图书", "keywords": ("绘本", "图书", "书籍", "小说", "手账本")},
    {"name": "盲盒手办", "category": "潮玩", "keywords": ("盲盒", "手办", "积木", "拼图")},
    {"name": "居家服饰", "category": "服饰", "keywords": ("睡衣", "拖鞋", "袜子", "家居服")},
    {"name": "润唇膏眼罩", "category": "身体护理", "keywords": ("润唇膏", "护唇膏", "眼罩", "颈枕", "U型枕")},
    {"name": "拍立得相机", "category": "数码小物", "keywords": ("拍立得", "相机", "投影仪", "键盘", "鼠标")},
)

DEFAULT_PRICE_BOUNDARIES = (100.0, 300.0, 500.0)
UNKNOWN_PRICE_BAND_KEY = "unknown"
UNKNOWN_PRICE_BAND_LABEL = "未标注价格/需自行确认预算"

PRICE_RE = re.compile(r"[¥￥]?\s*\d+(?:\.\d+)?\s*(?:元|块钱|块|k|K)")
CURRENCY_PRICE_RE = re.compile(r"[¥￥]\s*\d+(?:\.\d+)?(?:\s*[kK])?")

PREFERENCE_ALIAS_MAP = {
    normalize_for_match("实用"): tuple(normalize_for_match(x) for x in ("实用", "好用", "耐用", "刚需", "日常")),
    normalize_for_match("平价"): tuple(normalize_for_match(x) for x in ("平价", "便宜", "性价比", "不贵", "百元", "学生党")),
    normalize_for_match("小众"): tuple(normalize_for_match(x) for x in ("小众", "冷门", "不撞款", "独特", "原创", "设计感")),
    normalize_for_match("仪式感"): tuple(normalize_for_match(x) for x in ("仪式感", "氛围", "礼盒", "包装", "浪漫", "惊喜")),
    normalize_for_match("颜值"): tuple(normalize_for_match(x) for x in ("颜值", "好看", "漂亮", "高级", "精致", "可爱")),
    normalize_for_match("高级"): tuple(normalize_for_match(x) for x in ("高级", "质感", "精致", "轻奢")),
    normalize_for_match("可爱"): tuple(normalize_for_match(x) for x in ("可爱", "萌", "少女", "卡通")),
    normalize_for_match("简约"): tuple(normalize_for_match(x) for x in ("简约", "简洁", "百搭", "ins")),
}

BUDGET_MATCH_LABELS = {
    "within_budget": "在预算内",
    "above_budget": "高于预算上限",
    "below_budget": "低于预算下限",
    "unknown": "价格未知，无法判断预算",
    "not_specified": "未指定预算",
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


def _fmt_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{round(float(value), 2):g}"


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


def build_price_bands(
    budget_min: float | None = None, budget_max: float | None = None
) -> list[dict[str, Any]]:
    """按默认档位与用户预算边界生成价格档位，覆盖从 0 到无限。"""
    boundaries: set[float] = {0.0, *DEFAULT_PRICE_BOUNDARIES}
    for raw in (budget_min, budget_max):
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            boundaries.add(round(value, 2))
    ordered = sorted(boundaries)
    bands: list[dict[str, Any]] = []
    for index, lower in enumerate(ordered):
        upper = ordered[index + 1] if index + 1 < len(ordered) else None
        if upper is not None and upper <= lower:
            continue
        if upper is None:
            key = f"{_fmt_number(lower)}+"
            label = f"{_fmt_number(lower)} 元以上"
        else:
            key = f"{_fmt_number(lower)}-{_fmt_number(upper)}"
            label = f"{_fmt_number(lower)}–{_fmt_number(upper)} 元"
        bands.append({"key": key, "label": label, "min": lower, "max": upper})
    return bands


def band_for_price(value: float, bands: list[dict[str, Any]]) -> dict[str, Any] | None:
    for band in bands:
        lower = float(band["min"])
        upper = band["max"]
        if upper is None:
            if value > lower:
                return band
        elif lower == 0:
            if value <= float(upper):
                return band
        elif lower < value <= float(upper):
            return band
    return None


def _extract_price_expressions(text: str) -> list[tuple[int, int, str, float]]:
    matches: list[tuple[int, int, str]] = []
    for regex in (PRICE_RE, CURRENCY_PRICE_RE):
        for match in regex.finditer(text or ""):
            matches.append((match.start(), match.end(), match.group(0).strip()))
    matches.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    result: list[tuple[int, int, str, float]] = []
    last_end = -1
    for start, end, raw in matches:
        if start < last_end:
            continue
        last_end = end
        expression = _clean_text(raw, max_len=40)
        value = parse_price_value(expression)
        if expression and value is not None:
            result.append((start, end, expression, value))
    return result


def _first_price(text: str) -> str:
    expressions = _extract_price_expressions(text)
    return expressions[0][2] if expressions else ""


def _snippet(text: str, position: int, keyword_len: int, *, radius: int = 30) -> str:
    start = max(0, position - radius)
    end = min(len(text), position + keyword_len + radius)
    return text[start:end].strip()[:200]


_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n\r]+")


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT_RE.split(text or "") if part.strip()]


def _clauses(sentence: str) -> list[str]:
    return [part.strip() for part in re.split(r"[，,、]", sentence) if part.strip()]


def _occasion_variants(text: str) -> set[str]:
    norm = normalize_for_match(text)
    variants: set[str] = set()
    if norm:
        variants.add(norm)
    for suffix in ("礼物", "礼品", "送礼", "节", "日"):
        if norm.endswith(suffix) and len(norm) - len(suffix) >= 2:
            variants.add(norm[: -len(suffix)])
    return {item for item in variants if item}


def _recipient_variants(raw: str) -> set[str]:
    base = normalize_for_match(raw)
    variants: set[str] = set()
    if base:
        variants.add(base)
    candidates = [base]
    if base.startswith("送") and len(base) > 1:
        candidates.append(base[1:])
    for candidate in candidates:
        for key, aliases in RECIPIENT_VARIANT_GROUPS:
            if key in candidate or any(alias in candidate for alias in aliases):
                variants.add(key)
                variants.update(aliases)
        if candidate:
            variants.add(candidate)
    return {item for item in variants if item}


def _contains_any(text: str, words: tuple[str, ...] | set[str]) -> bool:
    return any(word and word in text for word in words)


def _gender_directions(text: str) -> set[str]:
    norm = normalize_for_match(text)
    directions: set[str] = set()
    if any(marker in norm for marker in MALE_GENDER_MARKERS):
        directions.add("male")
    if any(marker in norm for marker in FEMALE_GENDER_MARKERS):
        directions.add("female")
    return directions


def _requested_gender_directions(recipients: list[str]) -> set[str]:
    directions: set[str] = set()
    for raw in recipients:
        text = normalize_for_match(raw)
        if not text:
            continue
        if "女" in text or "闺蜜" in text or "姐妹" in text or "老婆" in text or "媳妇" in text or "妈" in text:
            directions.add("female")
        if "男" in text or "老公" in text or "爸" in text:
            directions.add("male")
    return directions


def _has_gender_conflict(
    recipients: list[str],
    *,
    name: str,
    category: str,
    suitable_for: list[str],
) -> bool:
    """用户指定单一性别对象时，排除明确异性专用的商品（如送女生场景下的男士香水）。"""
    requested = _requested_gender_directions(recipients)
    if len(requested) != 1:
        return False
    # 仅当所有指定对象都明确指向同一性别时启用；“送父母/送孩子”等中性对象不触发
    if any(not _requested_gender_directions([raw]) for raw in recipients):
        return False
    item_profile = normalize_for_match(" ".join([name, category, *suitable_for]))
    item_directions = _gender_directions(item_profile)
    if not item_directions:
        return False
    return not (requested & item_directions)


def _match_recipients(
    requested: list[str],
    suitable_for: list[str],
    profile_text: str,
    source_norm: str,
) -> list[str]:
    matched: list[str] = []
    if not requested:
        return matched
    fields = [normalize_for_match(item) for item in suitable_for if item]
    profile = normalize_for_match(profile_text)
    for raw in requested:
        req_norm = normalize_for_match(raw)
        if not req_norm:
            continue
        variants = _recipient_variants(raw)
        found = False
        for field in fields:
            if not field:
                continue
            if (
                req_norm in field
                or field in req_norm
                or any(word and (word in field or field in word) for word in variants)
            ):
                found = True
                break
        if not found and profile and any(word and word in profile for word in variants):
            found = True
        if not found and source_norm:
            # 仅认明确的送礼/适合表达，避免“招女生喜欢”这类描述误判为送女生
            for word in variants:
                if not word:
                    continue
                pattern = (
                    r"(?:送|送给|赠|适合|推荐给|给|犒劳|奖励)[^。！？；\n]{0,4}"
                    + re.escape(word)
                )
                if re.search(pattern, source_norm):
                    found = True
                    break
        if found:
            matched.append(str(raw))
    return matched


def _match_occasions(
    occasion: str,
    item_occasions: list[str],
    source_norm: str,
) -> list[str]:
    if not occasion:
        return []
    variants = _occasion_variants(occasion)
    fields = [normalize_for_match(item) for item in item_occasions if item]
    for field in fields:
        if any(word and (word in field or field in word) for word in variants):
            return [occasion]
    if source_norm and any(word and word in source_norm for word in variants):
        return [occasion]
    return []


def _match_preferences(
    preferences: list[str], fields: list[str], source_norm: str
) -> list[str]:
    matched: list[str] = []
    if not preferences:
        return matched
    normalized_fields = [normalize_for_match(item) for item in fields if item]
    if source_norm:
        normalized_fields.append(source_norm)
    for raw in preferences:
        norm = normalize_for_match(raw)
        if not norm:
            continue
        variants = {norm, *PREFERENCE_ALIAS_MAP.get(norm, ())}
        if any(word and word in field for word in variants for field in normalized_fields):
            matched.append(str(raw))
    return matched


def _budget_status(
    price_value: float | None,
    budget_min: float | None,
    budget_max: float | None,
) -> tuple[str, float]:
    if budget_min is None and budget_max is None:
        return "not_specified", 1.0
    if price_value is None:
        return "unknown", 0.0
    low = float(budget_min) if budget_min is not None else None
    high = float(budget_max) if budget_max is not None else None
    if low is not None and price_value < low:
        return "below_budget", 0.5
    if high is not None and price_value > high:
        return "above_budget", 0.0
    return "within_budget", 1.0


def _expand_name_evidence(
    name: str,
    evidence: list[Evidence],
    index: EvidenceIndex,
    *,
    limit: int = 4,
) -> list[Evidence]:
    """在全量语料中查找同名提及，为单条证据补足可追溯的原文证据（确定性扩展）。"""
    target = normalize_for_match(name)
    if len(target) < 3:
        return evidence
    seen = {
        (ev.type, (ev.platform or "xiaohongshu").lower(), ev.id, normalize_for_match(ev.quote))
        for ev in evidence
    }
    result = list(evidence)
    added = 0
    for (item_type, platform, item_id), text in index.entries.items():
        if added >= limit:
            break
        if not text:
            continue
        if target not in normalize_for_match(text):
            continue
        quote = ""
        for sentence in _sentences(text):
            if target in normalize_for_match(sentence):
                quote = _clean_text(sentence, max_len=200)
                break
        if not quote:
            quote = _clean_text(text, max_len=200)
        key = (item_type, platform.lower(), item_id, normalize_for_match(quote))
        if key in seen:
            continue
        seen.add(key)
        result.append(
            Evidence(
                type=item_type,
                id=item_id,
                quote=quote,
                platform=platform.lower(),
            )
        )
        added += 1
    return result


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


def canonical_tip_category(value: Any) -> str:
    raw = _clean_text(value, max_len=30)
    if not raw:
        return "其他"
    if raw in TIP_CATEGORIES:
        return raw
    for category in TIP_CATEGORIES:
        if category in raw or raw in category:
            return category
    return "其他"


def _name_grounded(name: str, source_norm: str) -> bool:
    norm = normalize_for_match(name)
    if not norm or not source_norm:
        return False
    if norm in source_norm:
        return True
    for suffix in ("礼盒", "礼袋", "套装", "礼物", "礼品"):
        if norm.endswith(suffix) and len(norm) - len(suffix) >= 2:
            if norm[: -len(suffix)] in source_norm:
                return True
    return False


def _grounded_phrases(
    value: Any,
    source_norm: str,
    *,
    max_items: int,
    max_length: int,
) -> list[str]:
    result: list[str] = []
    for text in as_str_list(value, max_items=max_items * 2, max_length=max_length):
        norm = normalize_for_match(text)
        if norm and norm in source_norm and text not in result:
            result.append(text)
        if len(result) >= max_items:
            break
    return result


def _grounded_suitable_for(value: Any, source_norm: str) -> list[str]:
    result: list[str] = []
    for text in as_str_list(value, max_items=10, max_length=30):
        variants = _recipient_variants(text)
        if any(len(word) >= 2 and word in source_norm for word in variants):
            result.append(text)
        if len(result) >= 5:
            break
    return result


def _grounded_occasions(value: Any, source_norm: str) -> list[str]:
    result: list[str] = []
    for text in as_str_list(value, max_items=4, max_length=30):
        variants = _occasion_variants(text)
        if any(len(word) >= 2 and word in source_norm for word in variants):
            result.append(text)
    return result


def _grounded_price(
    price_text: Any, combined_raw: str, combined_norm: str
) -> tuple[str, float | None, bool]:
    """返回 (价格表达, 数值, 是否剔除了无法溯源的模型价格)。"""
    cleaned = _clean_text(price_text, max_len=60)
    source_prices = _extract_price_expressions(combined_raw)
    if cleaned:
        norm = normalize_for_match(cleaned)
        if norm and norm in combined_norm:
            return cleaned, parse_price_value(cleaned), False
        parsed = parse_price_value(cleaned)
        if parsed is not None and any(
            abs(value - parsed) < 0.01 for _, _, _, value in source_prices
        ):
            return cleaned, parsed, False
        if source_prices:
            return source_prices[0][2], source_prices[0][3], True
        return "", None, True
    if source_prices:
        return source_prices[0][2], source_prices[0][3], False
    return "", None, False


def _fallback_recipients(text: str) -> list[str]:
    found: list[str] = []
    for label, keywords in FALLBACK_RECIPIENTS:
        if any(keyword in text for keyword in keywords):
            found.append(label)
        if len(found) >= 5:
            break
    return found


def _fallback_occasions(text: str) -> list[str]:
    found: list[str] = []
    for label, keywords in FALLBACK_OCCASIONS:
        if any(keyword in text for keyword in keywords):
            found.append(label)
        if len(found) >= 4:
            break
    return found


def _fallback_polarity(text: str) -> str:
    positive = 0
    for word in POSITIVE_WORDS:
        position = text.find(word)
        while position >= 0:
            prefix = text[max(0, position - 1):position]
            if not any(prefix.endswith(neg) for neg in NEGATION_PREFIXES):
                positive += 1
                break
            position = text.find(word, position + len(word))
    negative = sum(1 for word in NEGATIVE_WORDS if word in text)
    if positive and negative:
        return "mixed"
    if positive:
        return "positive"
    if negative:
        return "negative"
    return "neutral"


def _fallback_category_for_tip(sentence: str) -> str | None:
    for category, keywords in TIP_CATEGORY_KEYWORDS:
        if any(keyword in sentence for keyword in keywords):
            return category
    return None


def _tip_from_sentence(sentence: str) -> tuple[str, str] | None:
    text = _clean_text(sentence, max_len=200)
    if len(normalize_for_match(text)) < 4:
        return None
    if not any(word in text for word in GIFT_CONTEXT_WORDS):
        return None
    category = _fallback_category_for_tip(text)
    if category is None:
        return None
    tip = _clean_text(text, max_len=60)
    if not tip:
        return None
    return tip, category


class RecommendationItemSchema(BaseModel):
    """单条推荐好物抽取结构（宽容解析，结构异常或证据无效的单条会被丢弃）。"""

    model_config = ConfigDict(extra="ignore")

    item_name: Any = ""
    category: Any = ""
    suitable_for: Any = None
    occasion: Any = ""
    price_text: Any = ""
    highlights: Any = None
    cautions: Any = None
    sentiment: Any = ""
    evidence: Any = None


class RecommendationTipSchema(BaseModel):
    """单条送礼建议抽取结构。"""

    model_config = ConfigDict(extra="ignore")

    tip: Any = ""
    category: Any = ""
    evidence: Any = None


class RecommendationExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    items: list[Any] = Field(default_factory=list)
    shopping_tips: list[Any] = Field(default_factory=list)


class RecommendationStrategy(TemplateStrategy):
    template_id = "recommendation"

    section_order = (
        ("top_picks", "推荐清单"),
        ("by_recipient", "按对象/场景推荐"),
        ("by_budget", "按预算推荐"),
        ("shopping_tips", "送礼建议与避坑提醒"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        recipients = as_str_list(ctx.params.get("recipients"), max_items=5, max_length=30)
        occasion = _clean_text(ctx.params.get("occasion"), max_len=30)
        preferences = as_str_list(ctx.params.get("preferences"), max_items=8, max_length=20)
        budget_min = ctx.params.get("budget_min")
        budget_max = ctx.params.get("budget_max")
        if budget_min is not None:
            budget_min = float(budget_min)
        if budget_max is not None:
            budget_max = float(budget_max)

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
        tips: list[dict[str, Any]] = []
        invalid_evidence_count = 0
        dropped_items = 0
        dropped_tips = 0
        dropped_price_texts = 0
        ungrounded_items = 0
        raw_evidence_total = 0

        def consume_items(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, dropped_price_texts
            nonlocal ungrounded_items, raw_evidence_total
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = RecommendationItemSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_items += 1
                    continue
                name = _clean_text(item.item_name, max_len=80)
                if not name:
                    dropped_items += 1
                    continue
                validation = validate_evidence(_evidence_raw(item.evidence), index)
                raw_evidence_total += validation.total
                invalid_evidence_count += validation.invalid_count
                if not validation.kept:
                    dropped_items += 1
                    continue
                kept_evidence = _expand_name_evidence(name, validation.kept, index)
                source_texts = [
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in kept_evidence
                ]
                combined_raw = "\n".join(source_texts)
                combined_norm = normalize_for_match(combined_raw)
                if not _name_grounded(name, combined_norm):
                    ungrounded_items += 1
                    dropped_items += 1
                    continue
                suitable_for = _grounded_suitable_for(item.suitable_for, combined_norm)
                occasions = _grounded_occasions(item.occasion, combined_norm)
                highlights = _grounded_phrases(
                    item.highlights,
                    combined_norm,
                    max_items=6,
                    max_length=60,
                )
                cautions = _grounded_phrases(
                    item.cautions,
                    combined_norm,
                    max_items=4,
                    max_length=80,
                )
                price_text, price_value, price_dropped = _grounded_price(
                    item.price_text, combined_raw, combined_norm
                )
                if price_dropped:
                    dropped_price_texts += 1
                entries.append(
                    {
                        "item_name": name,
                        "category": _clean_text(item.category, max_len=30),
                        "suitable_for": suitable_for,
                        "occasions": occasions,
                        "price_text": price_text,
                        "price_value": price_value,
                        "highlights": highlights,
                        "cautions": cautions,
                        "sentiment": canonical_sentiment(item.sentiment),
                        "evidence": kept_evidence,
                        "valid_count": len(kept_evidence),
                        "raw_total": validation.total,
                    }
                )

        def consume_tips(raw_items: Any) -> None:
            nonlocal raw_evidence_total, invalid_evidence_count, dropped_tips  # noqa: PLW0603
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_tips += 1
                    continue
                try:
                    tip_schema = RecommendationTipSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_tips += 1
                    continue
                tip_text = _clean_text(tip_schema.tip, max_len=80)
                if not tip_text:
                    dropped_tips += 1
                    continue
                validation = validate_evidence(_evidence_raw(tip_schema.evidence), index)
                raw_evidence_total += validation.total
                invalid_evidence_count += validation.invalid_count
                if not validation.kept:
                    dropped_tips += 1
                    continue
                tips.append(
                    {
                        "tip": tip_text,
                        "category": canonical_tip_category(tip_schema.category),
                        "evidence": validation.kept,
                    }
                )

        extraction = await run_chunk_extraction(
            ctx,
            progress_label="好物推荐抽取",
            chunks=corpus.chunks,
            build_messages=lambda chunk: build_recommendation_extract_messages(
                ctx.request.keyword,
                chunk.chunk_id,
                chunk.text,
                recipients,
                occasion,
                preferences,
                budget_min,
                budget_max,
            ),
            model_cls=RecommendationExtractionResult,
            schema_summary=RECOMMENDATION_SCHEMA_SUMMARY,
            on_parsed=lambda parsed: (
                consume_items(parsed.items),
                consume_tips(parsed.shopping_tips),
            ),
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
        fallback_tip_count = 0
        if need_fallback:
            fallback_used = True
            llm_degraded = True
            fallback_entries = self._deterministic_entries(index)
            fallback_tips = self._deterministic_tips(index)
            fallback_entry_count = len(fallback_entries)
            fallback_tip_count = len(fallback_tips)
            entries.extend(fallback_entries)
            tips.extend(fallback_tips)
        elif not tips:
            fallback_tips = self._deterministic_tips(index)
            fallback_tip_count = len(fallback_tips)
            tips.extend(fallback_tips)

        evidence_all_invalid = (
            not entries
            and invalid_evidence_count > 0
            and not fallback_used
            and bool(raw_evidence_total)
        )
        if evidence_all_invalid:
            llm_degraded = True

        ctx.emit("analyze", "好物去重合并、评分排序、分组与预算分档", 84)
        stats = {
            "notes_threshold_met": notes_met,
            "comments_threshold_met": comments_met,
            "invalid_evidence_count": invalid_evidence_count,
            "dropped_items": dropped_items,
            "dropped_tips": dropped_tips,
            "dropped_price_texts": dropped_price_texts,
            "ungrounded_items": ungrounded_items,
            "raw_evidence_total": raw_evidence_total,
            "llm_degraded": llm_degraded,
            "fallback_used": fallback_used,
            "failed_chunks": failed_chunks,
            "successful_chunks": successful_chunks,
            "budget_truncated": budget_truncated,
            "corpus_truncated": corpus.truncated,
            "last_error": last_error,
            "fallback_entry_count": fallback_entry_count,
            "fallback_tip_count": fallback_tip_count,
            "evidence_all_invalid": evidence_all_invalid,
        }
        result, tags = self._aggregate(
            ctx,
            entries=entries,
            tips=tips,
            index=index,
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            missing=missing,
            min_evidence=min_evidence,
            recipients=recipients,
            occasion=occasion,
            preferences=preferences,
            budget_min=budget_min,
            budget_max=budget_max,
            stats=stats,
        )

        findings = findings_from_template_result(result)
        remember_template_state(ctx, result=result, findings=findings, tags=tags)
        ctx.emit("analyze", f"完成：{len(findings)} 条好物推荐发现", 92)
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
        for (item_type, platform, item_id), text in index.entries.items():
            if not text:
                continue
            sentences = _sentences(text)
            for spec in FALLBACK_ITEMS:
                matched_keyword = ""
                for keyword in spec["keywords"]:
                    if keyword in text:
                        matched_keyword = keyword
                        break
                if not matched_keyword:
                    continue
                position = text.find(matched_keyword)
                quote = _snippet(text, position, len(matched_keyword))
                if len(normalize_for_match(quote)) < 2:
                    continue
                related = [sentence for sentence in sentences if matched_keyword in sentence]
                related_text = " ".join(related) or quote
                highlights: list[str] = []
                for sentence in related:
                    for clause in _clauses(sentence):
                        if matched_keyword in clause or any(
                            word in clause for word in POSITIVE_WORDS
                        ):
                            clipped = _clean_text(clause, max_len=60)
                            if clipped and clipped not in highlights:
                                highlights.append(clipped)
                                break
                    if len(highlights) >= 2:
                        break
                if not highlights:
                    fallback_highlight = _clean_text(related_text, max_len=60)
                    if fallback_highlight:
                        highlights.append(fallback_highlight)
                cautions: list[str] = []
                for sentence in sentences:
                    if any(trigger in sentence for trigger in CAUTION_TRIGGERS):
                        clipped = _clean_text(sentence, max_len=80)
                        if clipped and clipped not in cautions:
                            cautions.append(clipped)
                    if len(cautions) >= 2:
                        break
                price_text = _first_price(related_text) or _first_price(text)
                entries.append(
                    {
                        "item_name": spec["name"],
                        "category": spec["category"],
                        "suitable_for": _fallback_recipients(text),
                        "occasions": _fallback_occasions(text),
                        "price_text": price_text,
                        "price_value": parse_price_value(price_text) if price_text else None,
                        "highlights": highlights,
                        "cautions": cautions,
                        "sentiment": _fallback_polarity(related_text),
                        "evidence": [
                            Evidence(
                                type=item_type,  # type: ignore[arg-type]
                                id=item_id,
                                platform=platform,
                                quote=quote[:200],
                            )
                        ],
                        "valid_count": 1,
                        "raw_total": 1,
                    }
                )
        return entries

    @staticmethod
    def _deterministic_tips(index: EvidenceIndex) -> list[dict[str, Any]]:
        tips: list[dict[str, Any]] = []
        for (item_type, platform, item_id), text in index.entries.items():
            if not text:
                continue
            for sentence in _sentences(text):
                parsed = _tip_from_sentence(sentence)
                if parsed is None:
                    continue
                tip_text, category = parsed
                quote = sentence[:200].strip()
                if len(normalize_for_match(quote)) < 2:
                    continue
                tips.append(
                    {
                        "tip": tip_text,
                        "category": category,
                        "evidence": [
                            Evidence(
                                type=item_type,  # type: ignore[arg-type]
                                id=item_id,
                                platform=platform,
                                quote=quote,
                            )
                        ],
                    }
                )
        return tips

    # ---------- 确定性聚合 ----------

    def _aggregate(
        self,
        ctx: TemplateRunContext,
        *,
        entries: list[dict[str, Any]],
        tips: list[dict[str, Any]],
        index: EvidenceIndex,
        samples: dict[str, Any],
        thresholds: dict[str, Any],
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        recipients: list[str],
        occasion: str,
        preferences: list[str],
        budget_min: float | None,
        budget_max: float | None,
        stats: dict[str, Any],
    ) -> tuple[TemplateResult, list[CorpusTag]]:
        total_platforms = samples["total_platforms"]
        weights = {
            "frequency": float(thresholds.get("weight_frequency", 0.20) or 0.20),
            "evidence": float(thresholds.get("weight_evidence", 0.15) or 0.15),
            "positive": float(thresholds.get("weight_positive", 0.10) or 0.10),
            "platform": float(thresholds.get("weight_platform", 0.10) or 0.10),
            "match": float(thresholds.get("weight_match", 0.25) or 0.25),
            "budget": float(thresholds.get("weight_budget", 0.20) or 0.20),
        }

        keyword_terms = extract_core_terms(str(getattr(ctx.request, "keyword", "") or ""))
        note_text_lookup: dict[tuple[str, str], str] = {}
        comment_parent_lookup: dict[tuple[str, str], tuple[str, str]] = {}
        if keyword_terms:
            for note in ctx.notes:
                platform_key = (note.platform or "xiaohongshu").lower()
                note_text_lookup[(platform_key, note.note_id)] = normalize_for_match(
                    " ".join([note.title or "", note.content or "", note.transcript or ""])
                )
            for comment in ctx.comments:
                platform_key = (comment.platform or "xiaohongshu").lower()
                comment_parent_lookup[(platform_key, comment.comment_id)] = (
                    platform_key,
                    comment.note_id,
                )

        def evidence_matches_keyword(evidence_list: list[Evidence]) -> bool:
            if not keyword_terms:
                return True
            texts: list[str] = []
            for ev in evidence_list:
                platform_key = (ev.platform or "xiaohongshu").lower()
                source = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                if source:
                    texts.append(source)
                if ev.type == "note":
                    note_text = note_text_lookup.get((platform_key, ev.id))
                    if note_text:
                        texts.append(note_text)
                elif ev.type == "comment":
                    parent = comment_parent_lookup.get((platform_key, ev.id))
                    if parent:
                        note_text = note_text_lookup.get(parent)
                        if note_text:
                            texts.append(note_text)
            combined = normalize_for_match(" ".join(texts))
            return any(term in combined for term in keyword_terms)

        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            key = normalize_for_match(entry["item_name"])
            if key:
                grouped.setdefault(key, []).append(entry)

        all_candidates: list[dict[str, Any]] = []
        for entries_group in grouped.values():
            name_counts: dict[str, list[Any]] = {}
            for position, entry in enumerate(entries_group):
                norm = normalize_for_match(entry["item_name"])
                slot = name_counts.get(norm)
                if slot is None:
                    name_counts[norm] = [entry["item_name"], 1, position]
                else:
                    slot[1] += 1
            name = max(name_counts.values(), key=lambda slot: (slot[1], -slot[2]))[0]

            def most_common(values: list[str], *, limit: int | None = None) -> list[str]:
                counts: dict[str, list[Any]] = {}
                for position, value in enumerate(values):
                    text = _clean_text(value, max_len=80)
                    if not text:
                        continue
                    key = normalize_for_match(text)
                    slot = counts.get(key)
                    if slot is None:
                        counts[key] = [text, 1, position]
                    else:
                        slot[1] += 1
                ordered = sorted(
                    counts.values(), key=lambda slot: (-slot[1], slot[2])
                )
                result = [slot[0] for slot in ordered]
                return result[:limit] if limit is not None else result

            category_values = [
                entry.get("category") or "" for entry in entries_group
            ]
            categories = most_common(category_values)
            category = categories[0] if categories else "未分类"
            suitable_for = most_common(
                [value for entry in entries_group for value in entry.get("suitable_for") or []],
                limit=6,
            )
            occasions = most_common(
                [value for entry in entries_group for value in entry.get("occasions") or []],
                limit=4,
            )
            price_texts = most_common(
                [entry.get("price_text") or "" for entry in entries_group]
            )
            primary_price_text = price_texts[0] if price_texts else ""
            primary_price_value = parse_price_value(primary_price_text) if primary_price_text else None
            highlights = most_common(
                [value for entry in entries_group for value in entry.get("highlights") or []],
                limit=6,
            )
            cautions = most_common(
                [value for entry in entries_group for value in entry.get("cautions") or []],
                limit=4,
            )
            sentiment_counts = {"positive": 0, "negative": 0, "neutral": 0, "mixed": 0}
            for entry in entries_group:
                sentiment = entry.get("sentiment") or "neutral"
                sentiment_counts[sentiment] = sentiment_counts.get(sentiment, 0) + 1
            pos = sentiment_counts["positive"]
            neg = sentiment_counts["negative"]
            mixed = sentiment_counts["mixed"]
            if pos and (neg or mixed):
                sentiment = "mixed"
            elif pos:
                sentiment = "positive"
            elif neg and mixed:
                sentiment = "mixed"
            elif neg:
                sentiment = "negative"
            elif mixed:
                sentiment = "mixed"
            else:
                sentiment = "neutral"
            total_mentions = len(entries_group)
            positive_ratio = round(pos / total_mentions, 4) if total_mentions else 0.0

            evidence = dedupe_evidence(
                ev for entry in entries_group for ev in entry.get("evidence") or []
            )
            if not evidence:
                continue
            keyword_relevant = evidence_matches_keyword(evidence)
            source_texts = [
                index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                for ev in evidence
            ]
            source_norm = normalize_for_match("\n".join(source_texts))
            platforms = platform_distribution(evidence)
            coverage = platform_coverage(platforms, total_platforms)
            profile_text = " ".join([name, category or "", *suitable_for])
            gender_conflict = _has_gender_conflict(
                recipients, name=name, category=category or "", suitable_for=suitable_for
            )
            recipient_matches = _match_recipients(
                recipients, suitable_for, profile_text, source_norm
            )
            occasion_matches = _match_occasions(occasion, occasions, source_norm)
            preference_matches = _match_preferences(
                preferences,
                [name, category, *highlights, *cautions],
                source_norm,
            )
            facets: list[float] = []
            if recipients:
                facets.append(len(recipient_matches) / max(1, len(recipients)))
            if occasion:
                facets.append(1.0 if occasion_matches else 0.0)
            if preferences:
                facets.append(len(preference_matches) / max(1, len(preferences)))
            match_score = sum(facets) / len(facets) if facets else 1.0
            budget_match, budget_score = _budget_status(
                primary_price_value, budget_min, budget_max
            )
            all_candidates.append(
                {
                    "name": name,
                    "category": category or "未分类",
                    "suitable_for": suitable_for,
                    "occasions": occasions,
                    "price_text": primary_price_text,
                    "price_texts": price_texts[:6],
                    "price_value": primary_price_value,
                    "highlights": highlights,
                    "cautions": cautions,
                    "sentiment": sentiment,
                    "sentiment_counts": sentiment_counts,
                    "positive_ratio": positive_ratio,
                    "evidence": evidence,
                    "independent": len(evidence),
                    "mention_count": total_mentions,
                    "platform_distribution": platforms,
                    "platform_coverage": coverage,
                    "recipient_matches": recipient_matches,
                    "recipient_conflict": gender_conflict,
                    "keyword_relevant": keyword_relevant,
                    "occasion_matches": occasion_matches,
                    "preference_matches": preference_matches,
                    "match_score": round(match_score, 4),
                    "budget_match": budget_match,
                    "budget_score": round(budget_score, 4),
                    "score": 0.0,
                    "score_components": {},
                }
            )

        recipient_conflict_count = sum(
            1 for candidate in all_candidates if candidate.get("recipient_conflict")
        )
        off_topic_count = sum(
            1
            for candidate in all_candidates
            if not candidate.get("keyword_relevant")
        )
        eligible = [
            candidate
            for candidate in all_candidates
            if candidate.get("keyword_relevant")
            and not candidate.get("recipient_conflict")
            and candidate["independent"] >= min_evidence
        ]
        below_threshold_count = (
            len(all_candidates)
            - recipient_conflict_count
            - off_topic_count
            - len(eligible)
        )
        if eligible:
            max_mention = max(candidate["mention_count"] for candidate in eligible) or 1
            max_evidence = max(candidate["independent"] for candidate in eligible) or 1
            for candidate in eligible:
                components = {
                    "frequency": round(
                        min(1.0, candidate["mention_count"] / max_mention), 4
                    ),
                    "evidence": round(
                        min(1.0, candidate["independent"] / max_evidence), 4
                    ),
                    "positive": round(candidate["positive_ratio"], 4),
                    "platform": round(candidate["platform_coverage"], 4),
                    "match": round(candidate["match_score"], 4),
                    "budget": round(candidate["budget_score"], 4),
                }
                candidate["score_components"] = components
                candidate["score"] = round(weighted_score(components, weights) * 100, 1)
        candidates_sorted = sorted(
            eligible,
            key=lambda candidate: (
                -candidate["score"],
                -candidate["mention_count"],
                -candidate["independent"],
                candidate["name"].casefold(),
                candidate["name"],
            ),
        )

        tier = "main" if threshold_met else "observation"
        tier_label = "主推荐" if threshold_met else "样本观察"

        def make_summary(candidate: dict[str, Any]) -> str:
            parts: list[str] = []
            if candidate["highlights"]:
                parts.append("亮点：" + "；".join(candidate["highlights"][:2]))
            if candidate["cautions"]:
                parts.append("注意：" + "；".join(candidate["cautions"][:1]))
            if not parts:
                parts.append("样本中提及该好物，具体信息请结合原文证据核实")
            return "。".join(parts)[:200]

        def base_payload(candidate: dict[str, Any]) -> dict[str, Any]:
            band_label = UNKNOWN_PRICE_BAND_LABEL
            band_key = UNKNOWN_PRICE_BAND_KEY
            if candidate["price_value"] is not None:
                band = band_for_price(candidate["price_value"], price_bands)
                if band is not None:
                    band_key = band["key"]
                    band_label = band["label"]
            return {
                "is_recommendation": True,
                "item_name": candidate["name"],
                "category": candidate["category"],
                "suitable_for": list(candidate["suitable_for"]),
                "occasion": "、".join(candidate["occasions"]),
                "occasions": list(candidate["occasions"]),
                "price_text": candidate["price_text"],
                "price_texts": list(candidate["price_texts"]),
                "price_value": candidate["price_value"],
                "budget_band": band_key,
                "budget_band_label": band_label,
                "budget_match": candidate["budget_match"],
                "budget_match_label": BUDGET_MATCH_LABELS.get(
                    candidate["budget_match"], "未指定预算"
                ),
                "budget_match_score": candidate["budget_score"],
                "highlights": list(candidate["highlights"]),
                "cautions": list(candidate["cautions"]),
                "sentiment": candidate["sentiment"],
                "sentiment_label": SENTIMENT_LABELS.get(
                    candidate["sentiment"], "中性观察"
                ),
                "tendency_label": SENTIMENT_LABELS.get(
                    candidate["sentiment"], "中性观察"
                ),
                "frequency": candidate["independent"],
                "mention_count": candidate["mention_count"],
                "independent_evidence_count": candidate["independent"],
                "evidence_count": candidate["independent"],
                "platform_distribution": dict(candidate["platform_distribution"]),
                "platform_coverage": candidate["platform_coverage"],
                "recipient_matches": list(candidate["recipient_matches"]),
                "occasion_matches": list(candidate["occasion_matches"]),
                "preference_matches": list(candidate["preference_matches"]),
                "score_components": dict(candidate["score_components"]),
                "score_weights": dict(weights),
                "tier": tier,
                "tier_label": tier_label,
                "in_main_rank": threshold_met,
                "observation": not threshold_met,
                "price_source": "original_text_only",
                "tags": [tier_label],
            }

        def make_item(
            candidate: dict[str, Any],
            *,
            item_key: str,
            item_type: str = "recommendation",
            group_type: str = "",
            group_label: str = "",
            group_key: str = "",
        ) -> TemplateItem:
            payload = base_payload(candidate)
            if group_label:
                payload["group_type"] = group_type
                payload["group_label"] = group_label
                payload["group_key"] = group_key
                payload["tags"] = [*payload["tags"], group_label]
            return TemplateItem(
                item_key=item_key,
                item_type=item_type,
                title=candidate["name"],
                summary=make_summary(candidate),
                entity=candidate["name"],
                category=candidate["category"],
                frequency=candidate["independent"],
                score=candidate["score"],
                payload=payload,
                evidence=candidate["evidence"][:20],
                tags=list(payload["tags"]),
            )

        price_bands = build_price_bands(budget_min, budget_max)

        # 1) 推荐清单 / 主推荐
        top_picks: list[TemplateItem] = []
        for candidate in candidates_sorted:
            top_picks.append(
                make_item(
                    candidate,
                    item_key=stable_key("recommendation-top", candidate["name"]),
                )
            )

        # 2) 按对象/场景推荐
        by_recipient: list[TemplateItem] = []
        unmatched_recipients: list[str] = []
        unmatched_occasions: list[str] = []
        requested_recipients = [item for item in recipients if item]
        requested_occasion = occasion.strip()

        def append_group(
            group_type: str,
            group_key: str,
            group_label: str,
            members: list[dict[str, Any]],
        ) -> None:
            for candidate in members:
                by_recipient.append(
                    make_item(
                        candidate,
                        item_key=stable_key(
                            "recommendation-recipient", candidate["name"], group_key
                        ),
                        item_type="recommendation_group",
                        group_type=group_type,
                        group_label=group_label,
                        group_key=group_key,
                    )
                )

        if requested_recipients or requested_occasion:
            for recipient in requested_recipients:
                group_key = f"recipient:{normalize_for_match(recipient)}"
                members = [
                    candidate
                    for candidate in candidates_sorted
                    if recipient in candidate["recipient_matches"]
                ]
                if members:
                    append_group("recipient", group_key, recipient, members)
                else:
                    unmatched_recipients.append(recipient)
            if requested_occasion:
                group_key = f"occasion:{normalize_for_match(requested_occasion)}"
                members = [
                    candidate
                    for candidate in candidates_sorted
                    if requested_occasion in candidate["occasion_matches"]
                ]
                if members:
                    append_group("occasion", group_key, requested_occasion, members)
                else:
                    unmatched_occasions.append(requested_occasion)
        else:
            recipient_groups: dict[str, dict[str, Any]] = {}
            occasion_groups: dict[str, dict[str, Any]] = {}
            for candidate in candidates_sorted:
                labels = candidate["suitable_for"] or []
                if labels:
                    for label in labels:
                        key = f"recipient:{normalize_for_match(label)}"
                        slot = recipient_groups.setdefault(
                            key, {"label": label, "members": []}
                        )
                        slot["members"].append(candidate)
                else:
                    key = "recipient:unlabeled"
                    slot = recipient_groups.setdefault(
                        key, {"label": "通用/未标注对象", "members": []}
                    )
                    slot["members"].append(candidate)
                for label in candidate["occasions"]:
                    key = f"occasion:{normalize_for_match(label)}"
                    slot = occasion_groups.setdefault(
                        key, {"label": label, "members": []}
                    )
                    slot["members"].append(candidate)
            for key, group in recipient_groups.items():
                append_group("recipient", key, group["label"], group["members"])
            for key, group in occasion_groups.items():
                append_group("occasion", key, group["label"], group["members"])

        # 3) 按预算推荐
        by_budget: list[TemplateItem] = []
        budget_groups: dict[str, dict[str, Any]] = {}
        for candidate in candidates_sorted:
            if candidate["price_value"] is not None:
                band = band_for_price(candidate["price_value"], price_bands)
            else:
                band = None
            if band is not None:
                key = band["key"]
                slot = budget_groups.setdefault(
                    key,
                    {
                        "label": band["label"],
                        "order": price_bands.index(band),
                        "members": [],
                    },
                )
            else:
                key = UNKNOWN_PRICE_BAND_KEY
                slot = budget_groups.setdefault(
                    key,
                    {
                        "label": UNKNOWN_PRICE_BAND_LABEL,
                        "order": len(price_bands),
                        "members": [],
                    },
                )
            slot["members"].append(candidate)
        for key, group in sorted(
            budget_groups.items(), key=lambda pair: (pair[1]["order"], pair[0])
        ):
            for candidate in group["members"]:
                by_budget.append(
                    make_item(
                        candidate,
                        item_key=stable_key(
                            "recommendation-budget", candidate["name"], key
                        ),
                        item_type="recommendation_budget",
                        group_type="budget",
                        group_label=group["label"],
                        group_key=key,
                    )
                )

        # 4) 送礼建议与避坑提醒
        tip_groups: dict[str, dict[str, Any]] = {}

        def add_tip(tip: str, category: str, evidence: list[Evidence]) -> None:
            text = _clean_text(tip, max_len=80)
            norm = normalize_for_match(text)
            if not text or not norm or not evidence:
                return
            slot = tip_groups.get(norm)
            if slot is None:
                tip_groups[norm] = {
                    "tip": text,
                    "category": canonical_tip_category(category),
                    "evidence": list(evidence),
                }
            else:
                slot["evidence"].extend(evidence)

        for tip in tips:
            add_tip(tip.get("tip") or "", tip.get("category") or "其他", tip.get("evidence") or [])
        for candidate in candidates_sorted:
            for caution in candidate["cautions"]:
                add_tip(caution, "避坑提醒", candidate["evidence"])

        tip_items: list[TemplateItem] = []
        for slot in tip_groups.values():
            evidence = dedupe_evidence(slot["evidence"])
            if not evidence:
                continue
            tip_items.append(
                TemplateItem(
                    item_key=stable_key("recommendation-tip", slot["tip"]),
                    item_type="shopping_tip",
                    title=slot["tip"],
                    summary="来自公开样本原文的送礼提醒，请结合实际情况核实。",
                    entity="",
                    category=slot["category"],
                    frequency=len(evidence),
                    payload={
                        "is_shopping_tip": True,
                        "tip": slot["tip"],
                        "tip_category": slot["category"],
                        "category": slot["category"],
                        "category_label": slot["category"],
                        "frequency": len(evidence),
                        "evidence_count": len(evidence),
                        "platform_distribution": platform_distribution(evidence),
                        "tags": ["送礼建议", slot["category"]],
                    },
                    evidence=evidence[:12],
                    tags=["送礼建议", slot["category"]],
                )
            )
        tip_items.sort(
            key=lambda item: (
                -item.frequency,
                item.category,
                item.title.casefold(),
                item.title,
            )
        )
        tip_items = tip_items[:12]

        # 指标与说明
        no_items = not top_picks
        candidate_count = len(all_candidates)
        eligible_count = len(eligible)
        no_price_items_count = sum(
            1
            for candidate in (eligible if eligible else all_candidates)
            if candidate["price_value"] is None
        )
        budget_specified = budget_min is not None or budget_max is not None
        budget_matched_count = sum(
            1 for candidate in eligible if candidate["budget_match"] == "within_budget"
        )
        no_budget_match = bool(
            budget_specified and eligible_count > 0 and budget_matched_count == 0
        )
        no_recipient_matches = bool(
            requested_recipients
            and len(unmatched_recipients) == len(requested_recipients)
        )
        no_occasion_matches = bool(requested_occasion and unmatched_occasions)
        budget_band_counts: dict[str, int] = {}
        for key, group in budget_groups.items():
            budget_band_counts[key] = len(group["members"])
        all_evidence = dedupe_evidence(
            ev for candidate in eligible for ev in candidate["evidence"]
        )
        platform_counts = platform_distribution(all_evidence)

        metrics: dict[str, Any] = {
            "notes": samples["notes"],
            "comments": samples["comments"],
            "platforms": samples["platforms"],
            "total_platforms": total_platforms,
            "recipients": list(recipients),
            "occasion": occasion,
            "preferences": list(preferences),
            "budget_min": budget_min,
            "budget_max": budget_max,
            "budget_specified": budget_specified,
            "threshold_met": threshold_met,
            "threshold_rule": "notes_or_comments",
            "notes_threshold_met": stats["notes_threshold_met"],
            "comments_threshold_met": stats["comments_threshold_met"],
            "missing_thresholds": list(missing or []),
            "min_evidence_per_item": min_evidence,
            "weights": weights,
            "price_bands": price_bands,
            "price_source": "original_text_only",
            "candidate_count": candidate_count,
            "eligible_count": eligible_count,
            "top_pick_count": len(top_picks),
            "recipient_conflict_count": recipient_conflict_count,
            "off_topic_count": off_topic_count,
            "below_threshold_count": below_threshold_count,
            "shopping_tip_count": len(tip_items),
            "no_items": no_items,
            "no_recommendations": no_items,
            "no_tips": not tip_items,
            "no_price_items_count": no_price_items_count,
            "no_price_items": no_price_items_count > 0,
            "budget_matched_count": budget_matched_count,
            "no_budget_match": no_budget_match,
            "unmatched_recipients": unmatched_recipients,
            "unmatched_occasions": unmatched_occasions,
            "no_recipient_matches": no_recipient_matches,
            "no_occasion_matches": no_occasion_matches,
            "budget_band_counts": budget_band_counts,
            "platform_distribution": platform_counts,
            "invalid_evidence_count": stats["invalid_evidence_count"],
            "dropped_items": stats["dropped_items"],
            "dropped_tips": stats["dropped_tips"],
            "dropped_price_texts": stats["dropped_price_texts"],
            "ungrounded_items": stats["ungrounded_items"],
            "raw_evidence_count": stats["raw_evidence_total"],
            "evidence_all_invalid": stats["evidence_all_invalid"],
            "llm_degraded": stats["llm_degraded"],
            "fallback_used": stats["fallback_used"],
            "fallback_entry_count": stats["fallback_entry_count"],
            "fallback_tip_count": stats["fallback_tip_count"],
            "failed_chunks": stats["failed_chunks"],
            "successful_chunks": stats["successful_chunks"],
            "budget_truncated": stats["budget_truncated"],
            "corpus_truncated": stats["corpus_truncated"],
            "last_error": str(stats["last_error"] or "")[:160],
        }
        summary = self._summary_text(
            metrics=metrics,
            top_picks=top_picks,
            tip_items=tip_items,
            min_evidence=min_evidence,
        )
        limitations = self._build_limitations(
            metrics=metrics,
            threshold_met=threshold_met,
            missing=missing,
            min_evidence=min_evidence,
            stats=stats,
        )
        result = TemplateResult(
            template_id=self.definition.template_id,
            version=self.definition.version,
            summary=summary,
            sections=[
                TemplateSection(key="top_picks", title="推荐清单", items=top_picks),
                TemplateSection(
                    key="by_recipient", title="按对象/场景推荐", items=by_recipient
                ),
                TemplateSection(
                    key="by_budget", title="按预算推荐", items=by_budget
                ),
                TemplateSection(
                    key="shopping_tips",
                    title="送礼建议与避坑提醒",
                    items=tip_items,
                ),
            ],
            metrics=metrics,
            limitations=limitations,
        )
        tags = self._build_tags(result, index=index)
        return result, tags

    # ---------- 摘要、局限与标签 ----------

    @staticmethod
    def _summary_text(
        *,
        metrics: dict[str, Any],
        top_picks: list[TemplateItem],
        tip_items: list[TemplateItem],
        min_evidence: int,
    ) -> str:
        notes = metrics["notes"]
        comments = metrics["comments"]
        if metrics.get("evidence_all_invalid"):
            return (
                "模型抽取的推荐条目均未通过证据校验，已全部剔除，本次未形成可展示的推荐清单；"
                f"共分析 {notes} 篇笔记与 {comments} 条有效评论，建议补充样本或重试。"
            )
        requested_recipients = metrics.get("recipients") or []
        requested_occasion = metrics.get("occasion") or ""
        unmatched_recipients = metrics.get("unmatched_recipients") or []
        unmatched_occasions = metrics.get("unmatched_occasions") or []
        prefix = ""
        if not metrics.get("threshold_met"):
            prefix = (
                "样本量未达到好物推荐门槛（有效笔记数或有效评论数需至少一项达到要求），"
                "以下仅作样本观察，不做完整推荐排序。"
            )
        if not top_picks:
            text = prefix or "当前样本未形成达到独立证据门槛的推荐好物，未生成推荐清单"
            text += (
                f"；共分析 {notes} 篇笔记与 {comments} 条有效评论，"
                "推荐结论仅代表本次公开样本。"
            )
            if metrics.get("below_threshold_count"):
                text += (
                    f"有 {metrics['below_threshold_count']} 个候选项独立证据不足 {min_evidence} 条。"
                )
            if requested_recipients and unmatched_recipients:
                text += f"指定对象「{'、'.join(unmatched_recipients[:4])}」在当前样本中未找到匹配条目。"
            if requested_occasion and unmatched_occasions:
                text += f"指定场景/节日「{requested_occasion}」在当前样本中未找到匹配条目。"
            return text
        names = "、".join(item.title for item in top_picks[:3])
        text = prefix or ""
        text += (
            f"本次样本中共整理出 {metrics['eligible_count']} 个达到独立证据门槛的推荐好物，"
            f"推荐清单前列为：{names}。"
        )
        if requested_recipients:
            matched = [item for item in requested_recipients if item not in unmatched_recipients]
            if matched:
                text += f"已按对象「{'、'.join(matched[:4])}」优先匹配。"
            if unmatched_recipients:
                text += (
                    f"指定对象「{'、'.join(unmatched_recipients[:4])}」在当前样本中未找到匹配条目。"
                )
        if requested_occasion:
            if unmatched_occasions:
                text += f"指定场景/节日「{requested_occasion}」在当前样本中未找到匹配条目。"
            else:
                text += f"已按场景/节日「{requested_occasion}」优先匹配。"
        if metrics.get("budget_specified"):
            if metrics.get("no_budget_match"):
                text += "当前样本未找到落在指定预算区间内的推荐条目，请调整预算或自行核实价格。"
            else:
                text += f"预算区间内匹配 {metrics.get('budget_matched_count', 0)} 个推荐条目。"
        if metrics.get("no_price_items_count"):
            text += (
                f"其中 {metrics['no_price_items_count']} 个条目未标注可解析的原文价格，"
                "已归入未标注价格档位，需自行确认预算。"
            )
        if tip_items:
            text += f"另归纳 {len(tip_items)} 条送礼建议与避坑提醒。"
        if metrics.get("recipient_conflict_count"):
            text += (
                f"已排除 {metrics['recipient_conflict_count']} 个与关注对象性别不匹配的推荐条目。"
            )
        if metrics.get("off_topic_count"):
            text += f"已排除 {metrics['off_topic_count']} 个与关键词主题无关的推荐条目。"
        if metrics.get("below_threshold_count"):
            text += (
                f"另有 {metrics['below_threshold_count']} 个候选项独立证据不足 {min_evidence} 条，"
                "未进入主推荐清单。"
            )
        text += f"结论基于 {notes} 篇笔记与 {comments} 条有效评论，仅代表本次公开样本。"
        return text

    @staticmethod
    def _build_limitations(
        *,
        metrics: dict[str, Any],
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        stats: dict[str, Any],
    ) -> list[str]:
        limits: list[str] = []
        for item in missing or []:
            message = str(item.get("message") or "")
            if message:
                limits.append(message)
        if stats.get("evidence_all_invalid"):
            limits.append("模型抽取的推荐条目均未通过证据校验，已被全部剔除，本次结论不完整。")
        if int(stats.get("invalid_evidence_count") or 0):
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {stats['invalid_evidence_count']} 条，"
                "相关条目不纳入推荐结果。"
            )
        if int(stats.get("ungrounded_items") or 0):
            limits.append(
                f"已剔除 {stats['ungrounded_items']} 个无法在原文中溯源的推荐条目。"
            )
        if int(stats.get("dropped_price_texts") or 0):
            limits.append(
                f"已剔除无法回溯原文的价格表达 {stats['dropped_price_texts']} 条，"
                "不推算或编造官方价格。"
            )
        if metrics.get("no_items"):
            limits.append(
                f"当前样本未形成达到 {min_evidence} 条独立证据的推荐好物，"
                "可补充样本或更换关键词后重试。"
            )
        if metrics.get("recipient_conflict_count"):
            limits.append(
                f"已排除 {metrics['recipient_conflict_count']} 个与关注对象性别不匹配的推荐条目"
                "（如送女生场景下的男士专用款），避免推荐错对象。"
            )
        if metrics.get("off_topic_count"):
            limits.append(
                f"已排除 {metrics['off_topic_count']} 个与关键词主题无关的推荐条目。"
            )
        if metrics.get("below_threshold_count"):
            limits.append(
                f"有 {metrics['below_threshold_count']} 个候选项独立证据不足 {min_evidence} 条，"
                "未进入主推荐清单。"
            )
        if metrics.get("unmatched_recipients"):
            limits.append(
                f"指定对象「{'、'.join((metrics.get('unmatched_recipients') or [])[:5])}」"
                "在当前样本中未找到匹配的推荐条目，未生成对应推荐。"
            )
        if metrics.get("unmatched_occasions"):
            limits.append(
                f"指定场景/节日「{'、'.join((metrics.get('unmatched_occasions') or [])[:5])}」"
                "在当前样本中未找到匹配的推荐条目，未生成对应推荐。"
            )
        if metrics.get("no_budget_match"):
            limits.append(
                "当前样本未找到落在指定预算区间内的推荐条目，建议调整预算或自行核实价格。"
            )
        if metrics.get("no_price_items_count"):
            limits.append(
                f"有 {metrics['no_price_items_count']} 个推荐条目未标注可解析的原文价格，"
                f"已归入「{UNKNOWN_PRICE_BAND_LABEL}」，不推算官方价格。"
            )
        limits.append(
            "推荐与价格仅基于本次样本与公开讨论，不代表所有产品或平台评价；"
            "价格、库存与活动可能变化，请以官方或实际页面为准。"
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
            limits.append("样本未达到好物推荐门槛，结果仅作观察参考，不建议据此做最终购买判断。")
        return list(dict.fromkeys(limits))

    @staticmethod
    def _build_tags(
        result: TemplateResult,
        *,
        index: EvidenceIndex,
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

        def price_in_source(price_text: str, source_raw: str, source_norm: str) -> bool:
            norm = normalize_for_match(price_text)
            if norm and norm in source_norm:
                return True
            value = parse_price_value(price_text)
            if value is None:
                return False
            return any(
                abs(item[3] - value) < 0.01
                for item in _extract_price_expressions(source_raw)
            )

        for section in result.sections:
            if section.key == "top_picks":
                for item in section.items:
                    payload = item.payload
                    for ev in item.evidence:
                        source_raw = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                        source_norm = normalize_for_match(source_raw)
                        add(ev, "recommendation", str(payload.get("item_name") or item.title))
                        for recipient in payload.get("suitable_for") or []:
                            recipient_norm = normalize_for_match(recipient)
                            if recipient_norm and recipient_norm in source_norm:
                                add(ev, "recipient", recipient)
                        for occ in payload.get("occasions") or []:
                            if any(
                                len(word) >= 2 and word in source_norm
                                for word in _occasion_variants(str(occ))
                            ):
                                add(ev, "occasion", occ)
                        band_label = str(payload.get("budget_band_label") or "")
                        price_texts = list(payload.get("price_texts") or [])
                        if (
                            band_label
                            and band_label != UNKNOWN_PRICE_BAND_LABEL
                            and price_texts
                            and any(
                                price_in_source(str(price_text), source_raw, source_norm)
                                for price_text in price_texts
                            )
                        ):
                            add(ev, "budget_band", band_label)
                        for highlight in payload.get("highlights") or []:
                            highlight_norm = normalize_for_match(highlight)
                            if highlight_norm and highlight_norm in source_norm:
                                add(ev, "highlight", highlight)
                        for caution in payload.get("cautions") or []:
                            caution_norm = normalize_for_match(caution)
                            if caution_norm and caution_norm in source_norm:
                                add(ev, "caution", caution)
            elif section.key == "shopping_tips":
                for item in section.items:
                    category = str(item.payload.get("category") or "避坑提醒")
                    for ev in item.evidence:
                        add(ev, "caution", category)
        return tags

    # ---------- 报告构建 ----------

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
                raise AnalysisFailed("未找到可用的好物推荐分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
                summary="以下为基于已保存发现的样本内好物推荐结果，结论受样本量限制，仅代表本次公开样本。",
                metrics={
                    "threshold_met": True,
                    "llm_degraded": bool(ctx.task.get("llm_degraded")),
                },
                limitations=["以上结果基于已保存的样本内发现重建，价格与库存以官方/实际页面为准。"],
            )
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成好物推荐报告结构、分组与预算分档", 94
        )
        top_pick_count = sum(
            1
            for section in result.sections
            if section.key == "top_picks"
            for _item in section.items
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={"top_picks": top_pick_count},
        )


__all__ = [
    "RecommendationStrategy",
    "RecommendationExtractionResult",
    "RecommendationItemSchema",
    "RecommendationTipSchema",
    "SENTIMENT_LABELS",
    "TIP_CATEGORIES",
    "UNKNOWN_PRICE_BAND_LABEL",
    "band_for_price",
    "build_price_bands",
    "canonical_sentiment",
    "canonical_tip_category",
    "parse_price_value",
]
