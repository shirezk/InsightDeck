"""pitfall（避雷与踩坑）模板策略：LLM 抽取 + 证据校验 + 确定性聚合与降级。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.client import BudgetExhausted, LLMOutputError, LLMUnavailableError
from ...llm.prompts import PITFALL_SCHEMA_SUMMARY, build_pitfall_extract_messages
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
    platform_coverage,
    platform_distribution,
    rank_items,
    validate_evidence,
    weighted_score,
)
from .base import TemplateReportResult, TemplateRunContext, TemplateStrategy
from .common import (
    as_str_list,
    build_llm_client,
    build_template_report_result,
    call_structured_json,
    combine_limitations,
    dedupe_evidence,
    findings_from_template_result,
    llm_budget_snapshot,
    recall_template_state,
    remember_template_state,
    result_from_findings,
    sample_metrics,
    stable_key,
)

RISK_TYPES = (
    "质量缺陷",
    "虚假宣传",
    "尺寸/适配",
    "售后困难",
    "隐形费用",
    "耐用性",
    "安全",
    "使用门槛",
    "物流包装",
    "其他",
)

RISK_TYPE_ALIASES = {
    "质量缺陷": "质量缺陷",
    "质量": "质量缺陷",
    "质量问题": "质量缺陷",
    "品质": "质量缺陷",
    "做工": "质量缺陷",
    "虚假宣传": "虚假宣传",
    "宣传不符": "虚假宣传",
    "夸大宣传": "虚假宣传",
    "货不对板": "虚假宣传",
    "尺寸/适配": "尺寸/适配",
    "尺寸": "尺寸/适配",
    "适配": "尺寸/适配",
    "尺寸不适配": "尺寸/适配",
    "规格": "尺寸/适配",
    "售后困难": "售后困难",
    "售后": "售后困难",
    "售后差": "售后困难",
    "退换货": "售后困难",
    "客服": "售后困难",
    "隐形费用": "隐形费用",
    "隐形收费": "隐形费用",
    "额外费用": "隐形费用",
    "乱收费": "隐形费用",
    "耐用性": "耐用性",
    "耐用": "耐用性",
    "耐久": "耐用性",
    "寿命": "耐用性",
    "安全": "安全",
    "安全风险": "安全",
    "安全隐患": "安全",
    "使用门槛": "使用门槛",
    "使用难度": "使用门槛",
    "安装门槛": "使用门槛",
    "上手": "使用门槛",
    "物流包装": "物流包装",
    "物流": "物流包装",
    "包装": "物流包装",
    "其他": "其他",
}

_RISK_ALIAS_MAP = {
    normalize_for_match(key): value for key, value in RISK_TYPE_ALIASES.items()
}

RISK_DEFAULT_TITLES = {
    "质量缺陷": "做工与质量不稳定",
    "虚假宣传": "宣传与实际不符",
    "尺寸/适配": "尺寸或适配不合适",
    "售后困难": "售后沟通或退换困难",
    "隐形费用": "存在额外费用或价格套路",
    "耐用性": "耐用性不足或易损耗",
    "安全": "存在安全或使用风险",
    "使用门槛": "安装或使用门槛偏高",
    "物流包装": "物流或包装存在问题",
    "其他": "其他体验问题",
}

RISK_DEFAULT_CONSEQUENCES = {
    "质量缺陷": "使用体验受损，可能需要退换或维修",
    "虚假宣传": "预期与实物不一致，影响购买决策",
    "尺寸/适配": "尺寸或规格与使用需求不匹配",
    "售后困难": "问题难以及时解决，增加沟通成本",
    "隐形费用": "实际支出高于预期",
    "耐用性": "使用一段时间后性能或外观下降",
    "安全": "可能造成身体伤害或财产损失",
    "使用门槛": "安装或使用成本偏高",
    "物流包装": "到货状态受影响，可能缺少配件或破损",
    "其他": "带来不便或负面体验",
}

SEVERITY_LABELS = {
    1: "轻微不便",
    2: "功能失效",
    3: "身体不适",
    4: "财产损失",
    5: "安全风险",
}

CHECK_QUESTIONS = {
    "质量缺陷": "确认材质、做工细节与保修条款，并查看近期质量反馈",
    "虚假宣传": "核对宣传卖点与详情页参数是否一致，优先查看无滤镜实拍反馈",
    "尺寸/适配": "确认尺寸、规格与自身使用空间或体型是否匹配，必要时向商家核对具体参数",
    "售后困难": "提前确认退换货、保修范围与客服响应流程",
    "隐形费用": "确认价格是否包含配件、安装、运费等全部费用",
    "耐用性": "确认长期使用后的损耗表现与保修范围",
    "安全": "确认安全认证、使用限制与风险提示",
    "使用门槛": "确认安装、使用与清洁维护的门槛是否可接受",
    "物流包装": "确认包装保护方式与运输破损后的处理流程",
    "其他": "下单前核对样本中提到的关键细节并保留沟通记录",
}

# 确定性降级抽取规则：仅在模型不可用/输出不可用时使用
FALLBACK_RULES: tuple[tuple[str, tuple[str, ...], int, str], ...] = (
    (
        "尺寸/适配",
        ("尺寸", "座深", "腰托", "太矮", "太高", "太浅", "不合适", "不合身", "偏小", "偏大", "不匹配"),
        3,
        "尺寸或规格与预期不匹配",
    ),
    (
        "质量缺陷",
        ("质量", "做工", "瑕疵", "开线", "掉漆", "破损", "坏了", "太硬", "偏硬", "塌陷", "异响", "噪音", "味道", "异味", "刺鼻", "粗糙"),
        3,
        "存在做工或质量问题",
    ),
    (
        "虚假宣传",
        ("虚假", "夸大", "货不对板", "不符", "骗", "套路", "照骗", "与宣传"),
        4,
        "实际与宣传描述不符",
    ),
    (
        "售后困难",
        ("售后", "客服", "退货", "退款", "维修", "保修", "不理", "推诿", "难联系"),
        3,
        "售后沟通或退换困难",
    ),
    (
        "隐形费用",
        ("隐形", "额外收费", "加价", "安装费", "乱收费", "套路收费"),
        3,
        "存在未提前说明的额外费用",
    ),
    (
        "耐用性",
        ("不耐用", "寿命", "用了几天", "用不久", "容易坏", "松了", "掉色", "变形", "开裂"),
        4,
        "耐用性不足或易损耗",
    ),
    (
        "安全",
        ("安全", "隐患", "危险", "夹手", "划伤", "漏电", "起火", "刺伤"),
        5,
        "存在安全或使用风险",
    ),
    (
        "使用门槛",
        ("难安装", "安装难", "看不懂", "难用", "复杂", "费劲", "门槛", "上手难", "不会用"),
        2,
        "安装或使用门槛偏高",
    ),
    (
        "物流包装",
        ("物流", "包装", "快递", "破损", "压坏", "磕碰", "漏液", "少件"),
        2,
        "物流或包装存在问题",
    ),
)

NEGATION_WORDS = ("没有", "没", "不", "无", "未", "别", "并非", "不会")
REVERSE_POLARITIES = {"reverse", "positive", "counter", "反向", "正向", "正面", "反向样本"}


def _clean_text(value: Any, *, max_len: int = 120) -> str:
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    text = " ".join(str(value).strip().split())
    return text[:max_len]


def _dedupe_labels(labels: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for label in labels:
        text = _clean_text(label, max_len=60)
        key = normalize_for_match(text)
        if not text or not key or key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _evidence_raw(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return []


def _alias_norms(value: str) -> list[str]:
    cleaned = str(value or "").strip()
    if not cleaned:
        return []
    aliases = [cleaned]
    for match in re.findall(r"[（(【\[](.*?)[）)】\]]", cleaned):
        text = match.strip()
        if text:
            aliases.append(text)
    base = re.sub(r"[（(【\[].*?[）)】\]]", "", cleaned).strip()
    if base and base != cleaned:
        aliases.append(base)
    for part in re.split(r"[/|｜、]", cleaned):
        text = part.strip()
        if text:
            aliases.append(text)
    result: list[str] = []
    for alias in aliases:
        norm = normalize_for_match(alias)
        if norm and norm not in result:
            result.append(norm)
    return result


def canonical_risk_type(value: Any, title: Any = "") -> str:
    raw = _clean_text(value, max_len=40)
    norm = normalize_for_match(raw) or normalize_for_match(_clean_text(title, max_len=60))
    if not norm:
        return "其他"
    if norm in _RISK_ALIAS_MAP:
        return _RISK_ALIAS_MAP[norm]
    for alias, canonical in _RISK_ALIAS_MAP.items():
        if alias and (alias in norm or norm in alias):
            return canonical
    return "其他"


def _severity_from_text(text: str, default: int = 2) -> int:
    content = _clean_text(text, max_len=120)
    if not content:
        return default
    if any(word in content for word in ("安全", "危险", "起火", "漏电", "夹手", "划伤", "刺伤", "摔伤")):
        return 5
    if any(word in content for word in ("财产", "赔付", "损失", "损坏", "漏水", "漏液")):
        return 4
    if any(word in content for word in ("身体", "腰", "疼", "痛", "酸", "不适", "过敏", "头晕")):
        return 3
    if any(word in content for word in ("失效", "不能用", "无法使用", "坏了", "故障", "安装失败")):
        return 2
    if any(word in content for word in ("轻微", "不便", "麻烦", "体验差", "失望")):
        return 1
    return default


def _severity_level(value: Any, consequence: Any = "") -> int:
    if isinstance(value, bool):
        value = None
    if isinstance(value, (int, float)):
        return max(1, min(5, int(round(float(value)))))
    text = _clean_text(value, max_len=40)
    if text:
        match = re.search(r"[1-5]", text)
        if text.isdigit() and match:
            return max(1, min(5, int(text)))
        for label, level in SEVERITY_LABELS.items():
            if label in text:
                return level
        mapped = _severity_from_text(text, default=0)
        if mapped:
            return mapped
    consequence_text = _clean_text(consequence, max_len=120)
    return _severity_from_text(consequence_text, default=2)


def _is_negated(text: str, position: int) -> bool:
    prefix = text[max(0, position - 4):position]
    return any(word in prefix for word in NEGATION_WORDS)


def _snippet(text: str, position: int, keyword_len: int, *, radius: int = 24) -> str:
    start = max(0, position - radius)
    end = min(len(text), position + keyword_len + radius)
    return text[start:end].strip()[:160]


class PitfallItemSchema(BaseModel):
    """单条雷点抽取结构（宽容解析，结构明显异常的单条会被丢弃）。"""

    model_config = ConfigDict(extra="ignore")

    risk_type: Any = ""
    title: Any = ""
    objects: Any = None
    triggers: Any = None
    consequence: Any = ""
    severity: Any = None
    scenario: Any = None
    evidence: Any = None
    polarity: Any = ""
    reverse_evidence: Any = None


class PitfallExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    items: list[Any] = Field(default_factory=list)
    reverse_samples: list[Any] = Field(default_factory=list)


def _process_evidence(
    raw_evidence: Any,
    index: EvidenceIndex,
) -> tuple[list[Evidence], int, int]:
    """返回 (有效证据, 原始证据数, 无效证据数)。"""
    raw_list = _evidence_raw(raw_evidence)
    validation = validate_evidence(raw_list, index)
    return validation.kept, validation.total, validation.invalid_count


def _parse_objects_and_triggers(
    raw: PitfallItemSchema,
    *,
    kept_evidence: list[Evidence],
    index: EvidenceIndex,
    brands: list[str],
    scenarios: list[str],
) -> tuple[list[str], list[str]]:
    source_norms: list[str] = []
    for ev in kept_evidence:
        text = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
        source_norms.append(normalize_for_match(text))
    combined = " ".join(source_norms)

    objects: list[str] = []
    for obj in as_str_list(raw.objects, max_items=8, max_length=60):
        norm = normalize_for_match(obj)
        if norm and norm in combined:
            objects.append(obj)
    for brand in brands:
        aliases = _alias_norms(brand)
        if any(alias in combined for alias in aliases):
            objects.append(brand)
    objects = _dedupe_labels(objects)

    trigger_candidates = as_str_list(raw.triggers, max_items=8, max_length=40)
    scenario_text = _clean_text(raw.scenario, max_len=40)
    if scenario_text:
        trigger_candidates.append(scenario_text)
    triggers: list[str] = []
    for trigger in trigger_candidates:
        norm = normalize_for_match(trigger)
        if norm and norm in combined:
            triggers.append(trigger)
    for scenario in scenarios:
        norm = normalize_for_match(scenario)
        if norm and norm in combined:
            triggers.append(scenario)
    triggers = _dedupe_labels(triggers)
    return objects, triggers


def _deterministic_entries(
    index: EvidenceIndex,
    *,
    brands: list[str],
    scenarios: list[str],
) -> list[dict[str, Any]]:
    """模型不可用时的规则降级抽取：命中关键词并从原文截取可校验引文。"""
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for (item_type, platform, item_id), text in index.entries.items():
        if not text:
            continue
        normalized_text = text
        for risk_type, keywords, severity, title in FALLBACK_RULES:
            matched_keyword = ""
            matched_pos = -1
            for keyword in keywords:
                position = normalized_text.find(keyword)
                while position >= 0:
                    if not _is_negated(normalized_text, position):
                        matched_keyword = keyword
                        matched_pos = position
                        break
                    position = normalized_text.find(keyword, position + len(keyword))
                if matched_keyword:
                    break
            if not matched_keyword:
                continue
            dedupe_key = (item_type, platform, item_id, risk_type)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            quote = _snippet(normalized_text, matched_pos, len(matched_keyword))
            if len(normalize_for_match(quote)) < 2:
                continue
            evidence = Evidence(
                type=item_type,  # type: ignore[arg-type]
                id=item_id,
                platform=platform,
                quote=quote,
            )
            text_norm = normalize_for_match(text)
            objects = [
                brand for brand in brands if any(alias in text_norm for alias in _alias_norms(brand))
            ]
            triggers = [
                scenario
                for scenario in scenarios
                if normalize_for_match(scenario) and normalize_for_match(scenario) in text_norm
            ]
            entries.append(
                {
                    "risk_type": risk_type,
                    "title": title,
                    "objects": _dedupe_labels(objects),
                    "triggers": _dedupe_labels(triggers),
                    "consequence": RISK_DEFAULT_CONSEQUENCES.get(risk_type, ""),
                    "severity": severity,
                    "evidence": [evidence],
                    "valid_count": 1,
                    "raw_total": 1,
                }
            )
    return entries


def _summary_text(
    *,
    main: list[dict[str, Any]],
    individual: list[dict[str, Any]],
    reverse: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> str:
    notes = metrics.get("notes", 0)
    comments = metrics.get("comments", 0)
    if metrics.get("evidence_all_invalid"):
        return (
            "模型抽取的条目均未通过证据校验，已全部剔除，本次未形成可展示的雷点结论；"
            f"共分析 {notes} 篇笔记与 {comments} 条评论，建议补充样本或重试。"
        )
    if metrics.get("no_negative_samples"):
        return (
            "当前样本未发现集中雷点；"
            f"本次共分析 {notes} 篇笔记与 {comments} 条评论，结论仅代表本次公开样本。"
        )
    if not metrics.get("threshold_met"):
        titles = "、".join(group["title"] for group in (main + individual)[:3])
        if titles:
            return (
                f"样本量未达到门槛，仅作样本观察：{titles} 等雷点在当前样本中被提及；"
                f"共 {notes} 篇笔记与 {comments} 条评论，不做严重度排序。"
            )
        return (
            f"样本量未达到门槛，当前未形成可展示的雷点观察；共 {notes} 篇笔记与 {comments} 条评论。"
        )
    if main:
        parts = "、".join(
            f"{group['title']}（{group['frequency']} 条独立证据）" for group in main[:3]
        )
        summary = f"在本次样本中，{parts} 是出现较多的雷点。"
        if individual:
            summary += f"另有 {len(individual)} 类雷点仅有单条证据，列入个别提及。"
        summary += f"结论基于 {notes} 篇笔记与 {comments} 条评论，仅代表本次公开样本。"
        return summary
    if individual:
        titles = "、".join(group["title"] for group in individual[:3])
        return (
            f"当前样本中的雷点均只有单条独立证据，列入个别提及（{titles}），暂不形成主排行；"
            f"共 {notes} 篇笔记与 {comments} 条评论。"
        )
    if reverse:
        return (
            f"当前样本未发现集中雷点，仅记录了 {len(reverse)} 条反向正向样本；"
            f"共 {notes} 篇笔记与 {comments} 条评论。"
        )
    return f"当前样本未发现集中雷点；共 {notes} 篇笔记与 {comments} 条评论。"


class PitfallStrategy(TemplateStrategy):
    template_id = "pitfall"

    section_order = (
        ("pitfalls", "雷点排行"),
        ("objects", "对象分布"),
        ("conditions", "触发条件"),
        ("checks", "购前确认项"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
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
        weights = {
            "frequency": float(thresholds.get("weight_frequency", 0.35)),
            "severity": float(thresholds.get("weight_severity", 0.30)),
            "platform": float(thresholds.get("weight_platform", 0.20)),
            "evidence": float(thresholds.get("weight_evidence", 0.15)),
        }
        brands = as_str_list(ctx.params.get("brands"), max_items=8, max_length=40)
        scenarios = as_str_list(ctx.params.get("scenario"), max_items=5, max_length=40)
        index = EvidenceIndex.from_corpus(ctx.notes, ctx.comments)

        entries: list[dict[str, Any]] = []
        reverse_entries: list[dict[str, Any]] = []
        invalid_evidence_count = 0
        dropped_items = 0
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

        def consume_items(raw_items: Any, *, force_reverse: bool = False) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = PitfallItemSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_items += 1
                    continue
                kept, raw_count, invalid_count = _process_evidence(item.evidence, index)
                raw_evidence_total += raw_count
                invalid_evidence_count += invalid_count
                if not kept:
                    dropped_items += 1
                    continue
                objects, triggers = _parse_objects_and_triggers(
                    item,
                    kept_evidence=kept,
                    index=index,
                    brands=brands,
                    scenarios=scenarios,
                )
                polarity = _clean_text(item.polarity, max_len=20).lower()
                title = _clean_text(item.title, max_len=40)
                is_reverse = force_reverse or polarity in REVERSE_POLARITIES or title.startswith(
                    ("反向", "正向")
                )
                if is_reverse:
                    reverse_title = title or "正向或无问题反馈"
                    reverse_entries.append(
                        {
                            "title": reverse_title,
                            "summary": _clean_text(item.consequence, max_len=120)
                            or "样本中出现相反的正向体验反馈",
                            "objects": objects,
                            "evidence": kept,
                            "valid_count": len(kept),
                            "raw_total": raw_count,
                        }
                    )
                    continue
                risk_type = canonical_risk_type(item.risk_type, title)
                entries.append(
                    {
                        "risk_type": risk_type,
                        "title": title or RISK_DEFAULT_TITLES.get(risk_type, risk_type),
                        "objects": objects,
                        "triggers": triggers,
                        "consequence": _clean_text(item.consequence, max_len=120)
                        or RISK_DEFAULT_CONSEQUENCES.get(risk_type, ""),
                        "severity": _severity_level(item.severity, item.consequence),
                        "evidence": kept,
                        "valid_count": len(kept),
                        "raw_total": raw_count,
                    }
                )

        if not ctx.demo_mode:
            client = None
            try:
                client = build_llm_client(ctx)
                for position, chunk in enumerate(corpus.chunks, start=1):
                    ctx.emit(
                        "analyze",
                        f"避雷抽取：第 {position}/{total_chunks} 块",
                        60 + int(18 * (position - 1) / max(1, total_chunks)),
                    )
                    system, user = build_pitfall_extract_messages(
                        ctx.request.keyword,
                        chunk.chunk_id,
                        chunk.text,
                        brands,
                        scenarios,
                    )
                    try:
                        parsed = await call_structured_json(
                            ctx,
                            client,
                            stage="extract",
                            system=system,
                            user=user,
                            model_cls=PitfallExtractionResult,
                            schema_summary=PITFALL_SCHEMA_SUMMARY,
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
                    if not isinstance(parsed, PitfallExtractionResult):
                        try:
                            parsed = PitfallExtractionResult.model_validate(parsed)
                        except Exception:  # noqa: BLE001
                            failed_chunks += 1
                            llm_degraded = True
                            continue
                    successful_chunks += 1
                    consume_items(parsed.items)
                    consume_items(parsed.reverse_samples, force_reverse=True)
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
            or (llm_degraded and not entries and not reverse_entries)
        )
        fallback_entry_count = 0
        if need_fallback:
            fallback_used = True
            llm_degraded = True
            fallback_entries = _deterministic_entries(
                index, brands=brands, scenarios=scenarios
            )
            fallback_entry_count = len(fallback_entries)
            entries.extend(fallback_entries)

        ctx.emit("analyze", "避雷聚合、证据校验与加权评分", 84)
        result, tags, template_limitations = self._aggregate(
            ctx,
            entries=entries,
            reverse_entries=reverse_entries,
            index=index,
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            missing=check.missing,
            min_evidence=min_evidence,
            weights=weights,
            brands=brands,
            scenarios=scenarios,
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
        )

        llm_degraded = bool(result.metrics.get("llm_degraded", llm_degraded))
        fallback_used = bool(result.metrics.get("fallback_used", fallback_used))
        findings = findings_from_template_result(result)
        remember_template_state(ctx, result=result, findings=findings, tags=tags)
        ctx.emit("analyze", f"完成：{len(findings)} 条雷点发现", 92)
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

    def _aggregate(
        self,
        ctx: TemplateRunContext,
        *,
        entries: list[dict[str, Any]],
        reverse_entries: list[dict[str, Any]],
        index: EvidenceIndex,
        samples: dict[str, Any],
        thresholds: dict[str, Any],
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        weights: dict[str, float],
        brands: list[str],
        scenarios: list[str],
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
        fallback_entry_count: int = 0,
    ) -> tuple[TemplateResult, list[CorpusTag], list[str]]:
        total_platforms = samples["total_platforms"]
        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            grouped.setdefault(entry["risk_type"], []).append(entry)

        max_frequency = 0
        for risk_type, group_entries in grouped.items():
            evidence = dedupe_evidence(
                ev for entry in group_entries for ev in entry["evidence"]
            )
            max_frequency = max(max_frequency, len(evidence))

        groups: list[dict[str, Any]] = []
        for risk_type in RISK_TYPES:
            group_entries = grouped.get(risk_type)
            if not group_entries:
                continue
            evidence = dedupe_evidence(
                ev for entry in group_entries for ev in entry["evidence"]
            )
            if not evidence:
                continue
            independent = len(evidence)
            platforms = platform_distribution(evidence)
            coverage = platform_coverage(platforms, total_platforms)
            valid_counts = sum(int(entry.get("valid_count") or 0) for entry in group_entries)
            raw_counts = sum(int(entry.get("raw_total") or 0) for entry in group_entries)
            evidence_quality = (
                round(min(100.0, 100.0 * valid_counts / raw_counts), 1)
                if raw_counts > 0
                else 0.0
            )
            severities = [int(entry.get("severity") or 2) for entry in group_entries]
            severity_mean = round(sum(severities) / len(severities), 2)
            severity_max = max(severities)
            freq_score = 100.0 * independent / max_frequency if max_frequency else 0.0
            severity_score = severity_mean / 5.0 * 100.0
            platform_score = coverage * 100.0
            components = {
                "frequency": round(freq_score, 1),
                "severity": round(severity_score, 1),
                "platform": round(platform_score, 1),
                "evidence": round(evidence_quality, 1),
            }
            score = (
                weighted_score(components, weights) if threshold_met else None
            )
            title_counts: dict[str, list[Any]] = {}
            for position, entry in enumerate(group_entries):
                norm = normalize_for_match(entry["title"])
                if not norm:
                    continue
                slot = title_counts.get(norm)
                if slot is None:
                    title_counts[norm] = [entry["title"], 1, position]
                else:
                    slot[1] += 1
            if title_counts:
                rep_title = max(
                    title_counts.values(), key=lambda slot: (slot[1], -slot[2])
                )[0]
            else:
                rep_title = RISK_DEFAULT_TITLES.get(risk_type, risk_type)

            object_sources: dict[str, set[tuple[str, str, str]]] = {}
            object_evidence: dict[str, list[Evidence]] = {}
            for entry in group_entries:
                for obj in entry.get("objects") or []:
                    key = normalize_for_match(obj)
                    if not key:
                        continue
                    object_sources.setdefault(key, set())
                    object_evidence.setdefault(key, [])
                    for ev in entry["evidence"]:
                        source_key = (ev.type, ev.platform, ev.id)
                        object_sources[key].add(source_key)
                        object_evidence[key].append(ev)

            trigger_sources: dict[str, set[tuple[str, str, str]]] = {}
            trigger_labels: dict[str, str] = {}
            trigger_evidence: dict[str, list[Evidence]] = {}
            trigger_risks: dict[str, list[str]] = {}
            trigger_objects: dict[str, list[str]] = {}
            for entry in group_entries:
                for trigger in entry.get("triggers") or []:
                    key = normalize_for_match(trigger)
                    if not key:
                        continue
                    trigger_labels.setdefault(key, trigger)
                    trigger_sources.setdefault(key, set())
                    trigger_evidence.setdefault(key, [])
                    trigger_risks.setdefault(key, [])
                    trigger_objects.setdefault(key, [])
                    if risk_type not in trigger_risks[key]:
                        trigger_risks[key].append(risk_type)
                    for obj in entry.get("objects") or []:
                        if obj not in trigger_objects[key]:
                            trigger_objects[key].append(obj)
                    for ev in entry["evidence"]:
                        trigger_sources[key].add((ev.type, ev.platform, ev.id))
                        trigger_evidence[key].append(ev)

            consequences: list[str] = []
            for entry in group_entries:
                consequence = _clean_text(entry.get("consequence"), max_len=120)
                if consequence and consequence not in consequences:
                    consequences.append(consequence)

            tier = "observation"
            if threshold_met:
                tier = "main" if independent >= min_evidence else "individual"

            groups.append(
                {
                    "risk_type": risk_type,
                    "title": rep_title,
                    "independent": independent,
                    "frequency": independent,
                    "score": score,
                    "components": components if threshold_met else {},
                    "platforms": platforms,
                    "coverage": coverage,
                    "evidence_quality": evidence_quality,
                    "severity_mean": severity_mean,
                    "severity_max": severity_max,
                    "severity_label": SEVERITY_LABELS.get(severity_max, "轻微不便"),
                    "evidence": evidence,
                    "objects": [
                        next(
                            (
                                obj
                                for entry in group_entries
                                for obj in entry.get("objects") or []
                                if normalize_for_match(obj) == key
                            ),
                            key,
                        )
                        for key in object_sources
                    ],
                    "object_sources": object_sources,
                    "object_evidence": object_evidence,
                    "triggers": {
                        key: {
                            "label": trigger_labels[key],
                            "count": len(trigger_sources[key]),
                            "risk_types": trigger_risks[key],
                            "objects": trigger_objects[key],
                            "evidence": dedupe_evidence(trigger_evidence[key]),
                        }
                        for key in trigger_sources
                    },
                    "consequences": consequences,
                    "tier": tier,
                    "raw_counts": raw_counts,
                }
            )

        main_groups = [group for group in groups if group["tier"] == "main"]
        individual_groups = [group for group in groups if group["tier"] == "individual"]
        observation_groups = [group for group in groups if group["tier"] == "observation"]
        ranked_main = rank_items(main_groups) if main_groups else []
        ranked_individual = sorted(
            individual_groups,
            key=lambda group: (-group["frequency"], group["title"].casefold()),
        )
        ranked_observation = sorted(
            observation_groups,
            key=lambda group: (-group["frequency"], group["title"].casefold()),
        )

        def build_pitfall_item(group: dict[str, Any], tier: str) -> TemplateItem:
            consequence_text = "；".join(group["consequences"][:2])
            summary = (
                f"{consequence_text}。独立证据 {group['frequency']} 条，"
                f"覆盖 {len(group['platforms'])} 个平台，严重度均值 {group['severity_mean']} / 最高 {group['severity_max']}。"
            )
            payload = {
                "risk_type": group["risk_type"],
                "tier": tier,
                "tier_label": {
                    "main": "主排行",
                    "individual": "个别提及",
                    "observation": "样本观察",
                }.get(tier, tier),
                "in_main_rank": tier == "main",
                "observation": tier == "observation",
                "severity_max": group["severity_max"],
                "severity_mean": group["severity_mean"],
                "severity_label": group["severity_label"],
                "platform_distribution": group["platforms"],
                "platform_coverage": group["coverage"],
                "evidence_quality": group["evidence_quality"],
                "independent_evidence_count": group["independent"],
                "evidence_count": len(group["evidence"]),
                "score_components": group["components"],
                "objects": group["objects"],
                "triggers": [
                    {"value": info["label"], "count": info["count"]}
                    for info in sorted(
                        group["triggers"].values(),
                        key=lambda info: (-info["count"], info["label"]),
                    )
                ],
                "consequences": group["consequences"],
                "raw_evidence_count": group["raw_counts"],
                "tags": [
                    "主排行"
                    if tier == "main"
                    else ("个别提及" if tier == "individual" else "样本观察")
                ],
            }
            tags = list(payload["tags"])
            if tier == "individual":
                tags.append("个别提及")
            return TemplateItem(
                item_key=stable_key("pitfall", group["risk_type"], group["title"]),
                item_type="pitfall",
                title=group["title"],
                summary=summary,
                entity="、".join(group["objects"][:3]),
                category=group["risk_type"],
                severity=group["severity_label"],
                frequency=group["frequency"],
                score=group["score"],
                payload=payload,
                evidence=group["evidence"][:20],
                tags=list(dict.fromkeys(tags)),
            )

        pitfall_items: list[TemplateItem] = []
        for group in ranked_main + ranked_individual + ranked_observation:
            pitfall_items.append(build_pitfall_item(group, group["tier"]))

        # 反向样本
        reverse_groups: dict[str, dict[str, Any]] = {}
        for entry in reverse_entries:
            norm = normalize_for_match(entry["title"]) or normalize_for_match(
                entry["evidence"][0].id if entry["evidence"] else ""
            )
            slot = reverse_groups.get(norm)
            if slot is None:
                slot = {
                    "title": entry["title"],
                    "summary": entry["summary"],
                    "objects": [],
                    "evidence": [],
                }
                reverse_groups[norm] = slot
            if entry["title"] and len(entry["title"]) < len(slot["title"]):
                slot["title"] = entry["title"]
            for obj in entry.get("objects") or []:
                if obj not in slot["objects"]:
                    slot["objects"].append(obj)
            slot["evidence"].extend(entry["evidence"])
        reverse_items: list[TemplateItem] = []
        for norm, slot in reverse_groups.items():
            evidence = dedupe_evidence(slot["evidence"])
            if not evidence:
                continue
            platforms = platform_distribution(evidence)
            payload = {
                "tier": "reverse",
                "tier_label": "反向样本",
                "polarity": "positive",
                "objects": slot["objects"],
                "platform_distribution": platforms,
                "platform_coverage": platform_coverage(platforms, total_platforms),
                "independent_evidence_count": len(evidence),
                "evidence_count": len(evidence),
                "tags": ["反向样本"],
            }
            reverse_items.append(
                TemplateItem(
                    item_key=stable_key("reverse", norm, slot["title"]),
                    item_type="reverse_sample",
                    title=f"反向样本：{slot['title']}",
                    summary=f"{slot['summary']}（独立证据 {len(evidence)} 条）",
                    entity="、".join(slot["objects"][:3]),
                    category="反向样本",
                    frequency=len(evidence),
                    payload=payload,
                    evidence=evidence[:10],
                    tags=["反向样本"],
                )
            )
        reverse_items.sort(key=lambda item: (-item.frequency, item.title.casefold()))
        pitfalls_section_items = pitfall_items + reverse_items

        # 对象分布
        reverse_by_object: dict[str, int] = {}
        for entry in reverse_entries:
            for obj in entry.get("objects") or []:
                key = normalize_for_match(obj)
                if key:
                    reverse_by_object[key] = reverse_by_object.get(key, 0) + 1
            for ev in entry["evidence"]:
                text = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                text_norm = normalize_for_match(text)
                for brand in brands:
                    if any(alias in text_norm for alias in _alias_norms(brand)):
                        key = normalize_for_match(brand)
                        reverse_by_object[key] = reverse_by_object.get(key, 0) + 1

        object_stats: dict[str, dict[str, Any]] = {}
        for group in groups:
            for key, sources in group["object_sources"].items():
                label = next(
                    (
                        obj
                        for obj in group["objects"]
                        if normalize_for_match(obj) == key
                    ),
                    key,
                )
                slot = object_stats.setdefault(
                    key,
                    {
                        "label": label,
                        "sources": set(),
                        "evidence": [],
                        "risk_types": [],
                        "counts": {},
                    },
                )
                if len(label) < len(slot["label"]):
                    slot["label"] = label
                slot["sources"].update(sources)
                slot["evidence"].extend(group["object_evidence"].get(key, []))
                slot["counts"][group["risk_type"]] = len(sources)
                if group["risk_type"] not in slot["risk_types"]:
                    slot["risk_types"].append(group["risk_type"])

        object_labels: list[str] = []
        missing_brands: list[str] = []
        if brands:
            for brand in brands:
                key = normalize_for_match(brand)
                if key in object_stats:
                    object_stats[key]["label"] = brand
                    object_labels.append(brand)
                else:
                    missing_brands.append(brand)
        else:
            sorted_keys = sorted(
                object_stats,
                key=lambda key: (-len(object_stats[key]["sources"]), object_stats[key]["label"]),
            )
            for key in sorted_keys[:8]:
                object_labels.append(object_stats[key]["label"])

        object_items: list[TemplateItem] = []
        for label in object_labels:
            key = normalize_for_match(label)
            slot = object_stats.get(key)
            if slot is None:
                continue
            evidence = dedupe_evidence(slot["evidence"])
            if not evidence:
                continue
            platforms = platform_distribution(evidence)
            negative_count = len(slot["sources"])
            reverse_count = reverse_by_object.get(key, 0)
            total = negative_count + reverse_count
            ratio = round(reverse_count / total, 2) if total else 0.0
            risk_types = sorted(
                slot["risk_types"], key=lambda rt: (-slot["counts"].get(rt, 0), rt)
            )
            payload = {
                "object": label,
                "risk_types": risk_types,
                "negative_count": negative_count,
                "reverse_count": reverse_count,
                "positive_ratio": ratio,
                "platform_distribution": platforms,
                "platform_coverage": platform_coverage(platforms, total_platforms),
                "independent_evidence_count": len(evidence),
                "observation": not threshold_met,
                "tags": ["对象"],
            }
            object_items.append(
                TemplateItem(
                    item_key=stable_key("object", key),
                    item_type="object",
                    title=label,
                    summary=(
                        f"关联雷点：{'、'.join(risk_types[:3]) or '—'}；"
                        f"负向证据 {negative_count} 条，反向样本 {reverse_count} 条。"
                    ),
                    entity=label,
                    category=risk_types[0] if risk_types else "",
                    frequency=len(evidence),
                    payload=payload,
                    evidence=evidence[:10],
                    tags=["对象"],
                )
            )

        # 触发条件（出现 2 次及以上才展示）
        condition_stats: dict[str, dict[str, Any]] = {}
        for group in groups:
            for key, info in group["triggers"].items():
                slot = condition_stats.setdefault(
                    key,
                    {
                        "label": info["label"],
                        "sources": set(),
                        "evidence": [],
                        "risk_types": [],
                        "objects": [],
                    },
                )
                if len(info["label"]) < len(slot["label"]):
                    slot["label"] = info["label"]
                slot["sources"].update((ev.type, ev.platform, ev.id) for ev in info["evidence"])
                slot["evidence"].extend(info["evidence"])
                for risk_type in info["risk_types"]:
                    if risk_type not in slot["risk_types"]:
                        slot["risk_types"].append(risk_type)
                for obj in info["objects"]:
                    if obj not in slot["objects"]:
                        slot["objects"].append(obj)
        condition_items: list[TemplateItem] = []
        for key, slot in sorted(
            condition_stats.items(),
            key=lambda pair: (-len(pair[1]["sources"]), pair[1]["label"]),
        ):
            if len(slot["sources"]) < 2:
                continue
            evidence = dedupe_evidence(slot["evidence"])
            if not evidence:
                continue
            platforms = platform_distribution(evidence)
            payload = {
                "condition": slot["label"],
                "risk_types": slot["risk_types"],
                "objects": slot["objects"],
                "evidence_count": len(slot["sources"]),
                "platform_distribution": platforms,
                "observation": not threshold_met,
                "tags": ["触发条件"],
            }
            condition_items.append(
                TemplateItem(
                    item_key=stable_key("condition", key),
                    item_type="condition",
                    title=slot["label"],
                    summary=(
                        f"在「{slot['label']}」条件下出现 {len(slot['sources'])} 条独立证据，"
                        f"涉及：{'、'.join(slot['risk_types'][:3])}。"
                    ),
                    entity="、".join(slot["objects"][:3]),
                    category=slot["risk_types"][0] if slot["risk_types"] else "",
                    frequency=len(slot["sources"]),
                    payload=payload,
                    evidence=evidence[:10],
                    tags=["触发条件"],
                )
            )

        # 购前确认项：由主排行雷点反向生成，证据来自对应雷点
        check_items: list[TemplateItem] = []
        for group in ranked_main:
            question = CHECK_QUESTIONS.get(
                group["risk_type"], CHECK_QUESTIONS["其他"]
            )
            title = f"针对「{group['title']}」：{question}"
            evidence = group["evidence"][:5]
            if not evidence:
                continue
            payload = {
                "risk_type": group["risk_type"],
                "question": question,
                "related_item_key": stable_key("pitfall", group["risk_type"], group["title"]),
                "related_title": group["title"],
                "tags": ["购前确认"],
            }
            check_items.append(
                TemplateItem(
                    item_key=stable_key("check", group["risk_type"], group["title"]),
                    item_type="check",
                    title=title,
                    summary=f"由雷点「{group['title']}」反向生成，下单前可逐项确认。",
                    entity=group["title"],
                    category=group["risk_type"],
                    severity=group["severity_label"],
                    frequency=group["frequency"],
                    payload=payload,
                    evidence=evidence,
                    tags=["购前确认"],
                )
            )
        check_items = check_items[:6]

        no_negative_samples = not entries and not groups
        evidence_all_invalid = (
            no_negative_samples
            and invalid_evidence_count > 0
            and not fallback_used
            and bool(raw_evidence_total)
        )
        llm_degraded = bool(llm_degraded or evidence_all_invalid)
        metrics: dict[str, Any] = {
            "notes": samples["notes"],
            "comments": samples["comments"],
            "platforms": samples["platforms"],
            "total_platforms": total_platforms,
            "threshold_met": threshold_met,
            "missing_thresholds": list(missing or []),
            "weights": weights,
            "min_evidence_per_item": min_evidence,
            "invalid_evidence_count": invalid_evidence_count,
            "dropped_items": dropped_items,
            "raw_evidence_count": raw_evidence_total,
            "group_count": len(groups),
            "main_count": len(ranked_main),
            "individual_count": len(ranked_individual),
            "observation_count": len(ranked_observation),
            "reverse_count": len(reverse_items),
            "no_negative_samples": no_negative_samples,
            "evidence_all_invalid": evidence_all_invalid,
            "missing_brands": missing_brands,
            "llm_degraded": llm_degraded,
            "fallback_used": fallback_used,
            "fallback_entry_count": fallback_entry_count,
            "failed_chunks": failed_chunks,
            "successful_chunks": successful_chunks,
            "budget_truncated": budget_truncated,
            "corpus_truncated": corpus_truncated,
            "last_error": last_error[:160],
        }
        summary = _summary_text(
            main=ranked_main,
            individual=ranked_individual,
            reverse=reverse_items,
            metrics=metrics,
        )
        result = TemplateResult(
            template_id=self.definition.template_id,
            version=self.definition.version,
            summary=summary,
            sections=[
                TemplateSection(key="pitfalls", title="雷点排行", items=pitfalls_section_items),
                TemplateSection(key="objects", title="对象分布", items=object_items),
                TemplateSection(key="conditions", title="触发条件", items=condition_items),
                TemplateSection(key="checks", title="购前确认项", items=check_items),
            ],
            metrics=metrics,
            limitations=[],
        )
        limitations = self._build_limitations(
            threshold_met=threshold_met,
            missing=missing or [],
            individual=ranked_individual,
            no_negative_samples=no_negative_samples,
            evidence_all_invalid=evidence_all_invalid,
            invalid_evidence_count=invalid_evidence_count,
            missing_brands=missing_brands,
            fallback_used=fallback_used,
            llm_degraded=llm_degraded,
            failed_chunks=failed_chunks,
            last_error=last_error,
        )
        result = result.model_copy(update={"limitations": limitations})

        tags = self._build_tags(result)
        return result, tags, limitations

    @staticmethod
    def _build_limitations(
        *,
        threshold_met: bool,
        missing: list[dict[str, Any]],
        individual: list[dict[str, Any]],
        no_negative_samples: bool,
        evidence_all_invalid: bool,
        invalid_evidence_count: int,
        missing_brands: list[str],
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
            limits.append("模型抽取的条目均未通过证据校验，已被全部剔除，本次结论不完整。")
        if invalid_evidence_count:
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {invalid_evidence_count} 条，相关条目不纳入主结果。"
            )
        if no_negative_samples and not evidence_all_invalid:
            limits.append(
                "当前样本未发现集中雷点，样本未覆盖的用户体验仍需另行核实。"
            )
        if individual:
            limits.append("仅有单条独立证据的雷点已放入“个别提及”，不作为主排行结论。")
        if missing_brands:
            limits.append(
                f"指定对象「{'、'.join(missing_brands[:5])}」在当前样本中未找到直接相关的负向证据，未生成该对象结论。"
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
        limits.append(
            "避雷结论仅描述公开样本中的用户体验，无法证明因果关系，不构成对品牌或商家的法律评价或质量鉴定。"
        )
        return list(dict.fromkeys(limits))

    @staticmethod
    def _build_tags(result: TemplateResult) -> list[CorpusTag]:
        tags: list[CorpusTag] = []
        seen: set[tuple[str, str, str, str, str, str]] = set()

        def add(item: TemplateItem, tag_type: str, tag_value: str) -> None:
            value = str(tag_value or "").strip()
            if not value:
                return
            for ev in item.evidence:
                key = (
                    ev.platform,
                    ev.type,
                    ev.id,
                    result.template_id,
                    tag_type,
                    value,
                )
                if key in seen:
                    continue
                seen.add(key)
                tags.append(
                    CorpusTag(
                        platform=ev.platform,
                        content_type=ev.type,
                        content_id=ev.id,
                        template_id=result.template_id,
                        tag_type=tag_type,
                        tag_value=value,
                    )
                )

        for section in result.sections:
            if section.key == "pitfalls":
                for item in section.items:
                    if item.item_type == "pitfall":
                        risk_type = str(item.payload.get("risk_type") or item.category)
                        add(item, "risk_type", risk_type)
                    elif item.item_type == "reverse_sample":
                        add(item, "risk_type", "反向样本")
            elif section.key == "objects":
                for item in section.items:
                    add(item, "entity", str(item.payload.get("object") or item.title))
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
                raise AnalysisFailed("未找到可用的避雷分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
            )
            result = result.model_copy(
                update={
                    "summary": "以下为样本内避雷观察结果，结论受样本量限制，仅代表本次公开样本。",
                    "metrics": {
                        "threshold_met": True,
                        "llm_degraded": bool(ctx.task.get("llm_degraded")),
                    },
                }
            )
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成避雷报告结构、摘要与购前确认项", 94
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={
                "pitfalls": sum(
                    1
                    for section in result.sections
                    if section.key == "pitfalls"
                    for item in section.items
                    if item.item_type == "pitfall"
                )
            },
        )


__all__ = [
    "PitfallStrategy",
    "PitfallExtractionResult",
    "PitfallItemSchema",
    "canonical_risk_type",
]
