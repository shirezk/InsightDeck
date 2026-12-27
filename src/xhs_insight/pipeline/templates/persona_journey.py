"""persona_journey（用户画像与购买路径）模板策略：LLM 抽取 + 敏感推断过滤 + 证据聚合与降级。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.prompts import PERSONA_JOURNEY_SCHEMA_SUMMARY, build_persona_journey_extract_messages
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

PERSONA_ENTITY_TYPES = (
    "persona",
    "scenario",
    "motivation",
    "decision_factor",
    "alternative",
    "barrier",
)

ENTITY_TYPE_LABELS = {
    "persona": "人群画像",
    "scenario": "使用场景",
    "motivation": "购买动机",
    "decision_factor": "决策因素",
    "alternative": "替代方案",
    "barrier": "主要障碍",
}

ENTITY_ALIASES = {
    "persona": "persona",
    "人群": "persona",
    "画像": "persona",
    "人群画像": "persona",
    "用户画像": "persona",
    "人物": "persona",
    "scenario": "scenario",
    "场景": "scenario",
    "使用场景": "scenario",
    "motivation": "motivation",
    "动机": "motivation",
    "购买动机": "motivation",
    "任务": "motivation",
    "decision_factor": "decision_factor",
    "决策": "decision_factor",
    "决策因素": "decision_factor",
    "决策因子": "decision_factor",
    "考虑因素": "decision_factor",
    "alternative": "alternative",
    "替代": "alternative",
    "替代方案": "alternative",
    "竞品": "alternative",
    "barrier": "barrier",
    "障碍": "barrier",
    "购买障碍": "barrier",
    "顾虑": "barrier",
    "阻力": "barrier",
}

UNSPECIFIED_PERSONA = "未标注人群"
# 过滤人口属性后若只剩泛称，统一归为未标注人群
GENERIC_REMAINDERS = ("群体", "人群", "用户", "消费者", "买家", "购买者", "客户", "人士", "人员")

SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "age",
        re.compile(
            r"(?:\d{1,2}\s*岁|[一二三四五六七八九十两]{1,2}\s*岁|\d{2}\s*后|\d{2}年代|"
            r"年轻人|青年人|中年人|老年人|青少年|未成年|大叔|大妈|老人|小孩|儿童|婴儿|少女|少年)"
        ),
    ),
    (
        "gender",
        re.compile(
            r"(?:男生|女生|男性|女性|男士|女士|宝妈|宝爸|孕妇|孕妈|产妇|直男|直女|"
            r"(?:^|[\s,，、/])[男女](?:$|[\s,，、/]))"
        ),
    ),
    (
        "income",
        re.compile(
            r"(?:月薪\s*[0-9一二三四五六七八九十百千万亿kKwW过以上左右+~\-]+|"
            r"年薪\s*[0-9一二三四五六七八九十百千万亿kKwW过以上左右+~\-]+|"
            r"月入\s*[0-9一二三四五六七八九十百千万亿kKwW过以上左右+~\-]+|"
            r"年入\s*[0-9一二三四五六七八九十百千万亿kKwW过以上左右+~\-]+|"
            r"高收入|低收入|高薪|贫困|有钱人|穷人)"
        ),
    ),
)

# 原文明确出现过的身份词；只有原文出现才会进入降级结果
FALLBACK_PERSONA_TERMS = (
    "学生党",
    "学生",
    "上班族",
    "打工人",
    "新手",
    "宝妈",
    "宝爸",
    "租房党",
    "小户型家庭",
    "家庭用户",
    "家庭",
    "情侣",
    "送礼人群",
    "养宠人群",
    "铲屎官",
    "健身人群",
    "程序员",
    "久坐人群",
    "老年人",
    "老人",
    "小孩",
    "儿童",
    "孕妇",
    "敏感肌",
    "油皮",
    "干皮",
    "户外爱好者",
    "旅行党",
    "宿舍党",
    "司机",
    "设计师",
    "教师",
    "自由职业者",
)

FALLBACK_ENTITY_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("scenario", "通勤出行", ("通勤", "上班路", "地铁", "公交")),
    ("scenario", "办公久坐", ("办公", "久坐", "工位", "电脑前")),
    ("scenario", "居家/小户型", ("小户型", "租房", "家用", "卧室", "客厅", "宿舍")),
    ("scenario", "送礼", ("送礼", "礼物", "送人", "圣诞", "生日")),
    ("scenario", "出行/户外", ("旅行", "出差", "出行", "露营", "户外")),
    ("scenario", "学习/游戏", ("学习", "游戏", "学生宿舍")),
    ("scenario", "清洁/家务", ("清洁", "家务", "打扫", "厨房", "浴室")),
    ("motivation", "改善体验与健康", ("改善", "缓解", "腰疼", "健康", "舒服", "护腰")),
    ("motivation", "省钱与高性价比", ("省钱", "划算", "性价比", "预算", "平替")),
    ("motivation", "送礼表达心意", ("送给", "送礼", "礼物", "心意")),
    ("motivation", "解决具体问题", ("解决", "为了", "需要", "想要", "打算", "希望")),
    ("decision_factor", "价格与预算", ("价格", "预算", "性价比", "贵", "便宜", "划算")),
    ("decision_factor", "质量与耐用", ("质量", "耐用", "做工", "材质", "结实")),
    ("decision_factor", "品牌与口碑", ("品牌", "口碑", "评价", "推荐", "销量")),
    ("decision_factor", "功能与配置", ("功能", "配置", "参数", "容量", "续航", "功率")),
    ("decision_factor", "外观与设计", ("外观", "颜值", "设计", "颜色", "配色")),
    ("decision_factor", "售后与保修", ("售后", "保修", "质保", "客服")),
    ("decision_factor", "尺寸与适配", ("尺寸", "大小", "规格", "适配", "空间")),
    ("decision_factor", "真实评价与避坑", ("避雷", "测评", "实拍", "真实")),
    ("alternative", "原有替代/旧款", ("之前用", "以前用", "原来用", "旧款", "换成", "之前买过")),
    ("alternative", "平替或其他品牌", ("平替", "替代", "其他品牌", "另一款", "还是买", "对比")),
    ("alternative", "暂不购买或观望", ("再等等", "观望", "先不买", "纠结", "考虑一下")),
    ("barrier", "价格门槛", ("太贵", "偏贵", "预算不够", "不值", "智商税", "买不起")),
    ("barrier", "质量与耐用顾虑", ("担心", "怕", "容易坏", "不耐用", "质量差", "会坏")),
    ("barrier", "使用门槛", ("难用", "不会用", "安装难", "太复杂", "麻烦", "费劲")),
    ("barrier", "效果不确定", ("有没有用", "效果一般", "夸大", "虚假", "宣传")),
    ("barrier", "空间/尺寸不合适", ("占地方", "不合适", "放不下", "尺寸不合", "太大", "太小")),
)

SECTION_ORDER = (
    ("personas", "人群画像"),
    ("scenarios", "使用场景"),
    ("motivations", "购买动机"),
    ("decision_factors", "决策因素"),
    ("alternatives", "替代方案"),
    ("barriers", "主要障碍"),
)

ENTITY_TO_SECTION = {
    "persona": "personas",
    "scenario": "scenarios",
    "motivation": "motivations",
    "decision_factor": "decision_factors",
    "alternative": "alternatives",
    "barrier": "barriers",
}

SECTION_TO_TAG_TYPE = {
    "personas": "persona",
    "scenarios": "scenario",
    "motivations": "motivation",
    "decision_factors": "decision_factor",
    "alternatives": "alternative",
    "barriers": "barrier",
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


def canonical_entity_type(value: Any) -> str | None:
    raw = _clean_text(value, max_len=40).lower()
    if not raw:
        return None
    if raw in ENTITY_ALIASES:
        return ENTITY_ALIASES[raw]
    norm = normalize_for_match(raw)
    for alias, canonical in ENTITY_ALIASES.items():
        if normalize_for_match(alias) == norm:
            return canonical
    for alias, canonical in ENTITY_ALIASES.items():
        alias_norm = normalize_for_match(alias)
        if alias_norm and (alias_norm in norm or norm in alias_norm):
            return canonical
    return None


def _sanitize_text(
    value: Any, source_norm: str, *, max_len: int = 120
) -> tuple[str, list[str]]:
    """过滤原文未出现的人口属性推断；返回 (清洗后文本, 被移除的词)。"""
    text = _clean_text(value, max_len=max_len)
    if not text:
        return "", []
    removed: list[str] = []
    for _label, pattern in SENSITIVE_PATTERNS:
        def _replace(match: re.Match[str]) -> str:
            term = match.group(0).strip()
            if not term:
                return ""
            if normalize_for_match(term) and normalize_for_match(term) in source_norm:
                return match.group(0)
            removed.append(term)
            return ""

        text = pattern.sub(_replace, text)
    if removed:
        text = re.sub(r"\s+", " ", text)
        text = re.sub(r"^[的之、，,：:\-\s]+", "", text)
        text = re.sub(r"[、，,]{2,}", "、", text).strip("、，, ")
    return text[:max_len], removed


def _snippet(text: str, position: int, keyword_len: int, *, radius: int = 24) -> str:
    start = max(0, position - radius)
    end = min(len(text), position + keyword_len + radius)
    return text[start:end].strip()[:160]


def _find_first(text: str, keywords: tuple[str, ...]) -> tuple[str, int]:
    best_keyword = ""
    best_pos = -1
    for keyword in keywords:
        position = text.find(keyword)
        if position < 0:
            continue
        if best_pos < 0 or position < best_pos:
            best_keyword = keyword
            best_pos = position
    return best_keyword, best_pos


class PersonaJourneyItemSchema(BaseModel):
    """单条画像/路径抽取结构（宽容解析，结构异常或证据无效的单条会被丢弃）。"""

    model_config = ConfigDict(extra="ignore")

    entity_type: Any = ""
    label: Any = ""
    persona: Any = ""
    scenario: Any = ""
    detail: Any = ""
    evidence: Any = None


class PersonaJourneyExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    items: list[Any] = Field(default_factory=list)


class PersonaJourneyStrategy(TemplateStrategy):
    template_id = "persona_journey"

    section_order = SECTION_ORDER

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        category = _clean_text(ctx.params.get("category"), max_len=40)
        scenarios = as_str_list(
            ctx.params.get("scenarios"), max_items=8, max_length=30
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
        sensitive_filtered_count = 0

        def consume_items(raw_items: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total
            nonlocal sensitive_filtered_count
            if not isinstance(raw_items, list):
                return
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = PersonaJourneyItemSchema.model_validate(raw)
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
                entity_type = canonical_entity_type(item.entity_type)
                if entity_type is None:
                    dropped_items += 1
                    continue
                source_texts = [
                    index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                    for ev in validation.kept
                ]
                source_norm = " ".join(normalize_for_match(text) for text in source_texts)
                raw_label = _clean_text(item.label, max_len=40)
                if entity_type == "persona" and not raw_label:
                    raw_label = _clean_text(item.persona, max_len=40)
                if not raw_label and entity_type != "persona":
                    dropped_items += 1
                    continue
                if not raw_label:
                    raw_label = UNSPECIFIED_PERSONA
                label, removed_label = _sanitize_text(raw_label, source_norm, max_len=40)
                if entity_type == "persona":
                    if not label or (
                        removed_label and label in GENERIC_REMAINDERS
                    ):
                        label = UNSPECIFIED_PERSONA
                elif not label or (removed_label and label in GENERIC_REMAINDERS):
                    sensitive_filtered_count += 1
                    dropped_items += 1
                    continue
                raw_persona = _clean_text(item.persona, max_len=40)
                persona_text, removed_persona = _sanitize_text(
                    raw_persona, source_norm, max_len=40
                )
                if entity_type == "persona":
                    persona_text = label
                elif raw_persona and not persona_text:
                    persona_text = UNSPECIFIED_PERSONA
                raw_scenario = _clean_text(item.scenario, max_len=40)
                scenario_text, removed_scenario = _sanitize_text(
                    raw_scenario, source_norm, max_len=40
                )
                raw_detail = _clean_text(item.detail, max_len=160)
                detail_text, removed_detail = _sanitize_text(
                    raw_detail, source_norm, max_len=160
                )
                if removed_label or removed_persona or removed_scenario or removed_detail:
                    sensitive_filtered_count += 1
                entries.append(
                    {
                        "entity_type": entity_type,
                        "label": label,
                        "persona": persona_text,
                        "scenario": scenario_text,
                        "detail": detail_text,
                        "evidence": validation.kept,
                        "valid_count": len(validation.kept),
                        "raw_total": validation.total,
                        "sensitive_removed": bool(
                            removed_label or removed_persona or removed_scenario or removed_detail
                        ),
                        "source": "llm",
                    }
                )

        extraction = await run_chunk_extraction(
            ctx,
            progress_label="画像与路径抽取",
            chunks=corpus.chunks,
            build_messages=lambda chunk: build_persona_journey_extract_messages(
                ctx.request.keyword,
                chunk.chunk_id,
                chunk.text,
                category,
                scenarios,
            ),
            model_cls=PersonaJourneyExtractionResult,
            schema_summary=PERSONA_JOURNEY_SCHEMA_SUMMARY,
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
            fallback_entries = self._deterministic_entries(index, scenarios)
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

        ctx.emit("analyze", "画像与购买路径聚合、证据校验与场景统计", 84)
        result, tags = self._aggregate(
            ctx,
            entries=entries,
            index=index,
            samples=samples,
            thresholds=thresholds,
            threshold_met=threshold_met,
            missing=check.missing,
            min_evidence=min_evidence,
            category=category,
            scenarios=scenarios,
            invalid_evidence_count=invalid_evidence_count,
            dropped_items=dropped_items,
            raw_evidence_total=raw_evidence_total,
            sensitive_filtered_count=sensitive_filtered_count,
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
        ctx.emit("analyze", f"完成：{len(findings)} 条画像与路径发现", 92)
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
        index: EvidenceIndex, scenarios: list[str]
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, str, str]] = set()
        scenario_norms = [
            (scenario, normalize_for_match(scenario))
            for scenario in scenarios
            if scenario
        ]
        sorted_terms = sorted(FALLBACK_PERSONA_TERMS, key=len, reverse=True)

        def add_entry(
            *,
            entity_type: str,
            label: str,
            persona: str,
            scenario: str,
            detail: str,
            item_type: str,
            platform: str,
            item_id: str,
            keyword: str,
            position: int,
        ) -> None:
            dedupe_key = (entity_type, normalize_for_match(label), item_type, platform, item_id)
            if dedupe_key in seen:
                return
            quote = _snippet(text_holder["text"], position, len(keyword))
            if len(normalize_for_match(quote)) < 2:
                return
            seen.add(dedupe_key)
            entries.append(
                {
                    "entity_type": entity_type,
                    "label": label,
                    "persona": persona,
                    "scenario": scenario,
                    "detail": detail,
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
                    "sensitive_removed": False,
                    "source": "rule",
                }
            )

        text_holder: dict[str, str] = {"text": ""}
        for (item_type, platform, item_id), text in index.entries.items():
            if not text:
                continue
            text_holder["text"] = text
            text_norm = normalize_for_match(text)
            # 1) 原文明确出现的身份词
            persona_hits: list[tuple[str, int]] = []
            used_ranges: list[tuple[int, int]] = []
            for term in sorted_terms:
                position = text.find(term)
                if position < 0:
                    continue
                end = position + len(term)
                if any(not (end <= start or position >= stop) for start, stop in used_ranges):
                    continue
                used_ranges.append((position, end))
                persona_hits.append((term, position))
                if len(persona_hits) >= 3:
                    break

            # 2) 场景、动机、决策因素、替代方案、障碍规则
            matched_scenarios: list[str] = []
            for scenario, norm in scenario_norms:
                if norm and norm in text_norm and scenario not in matched_scenarios:
                    matched_scenarios.append(scenario)
            other_matches: list[tuple[str, str, str, int, int]] = []
            for entity_type, label, keywords in FALLBACK_ENTITY_RULES:
                keyword, position = _find_first(text, keywords)
                if keyword:
                    other_matches.append(
                        (entity_type, label, keyword, position, len(keyword))
                    )
                    if entity_type == "scenario" and label not in matched_scenarios:
                        matched_scenarios.append(label)
            # 输入场景即使不在关键词表，也按原文命中生成场景条目
            scenario_entries: list[tuple[str, str, int, int]] = []
            for scenario, norm in scenario_norms:
                if not norm or norm not in text_norm:
                    continue
                position = text.find(scenario)
                if position < 0:
                    position = 0
                    keyword_len = min(len(text), max(2, len(scenario)))
                else:
                    keyword_len = len(scenario)
                scenario_entries.append((scenario, scenario, position, keyword_len))

            first_persona = persona_hits[0][0] if persona_hits else ""
            first_scenario = matched_scenarios[0] if matched_scenarios else ""
            first_other = other_matches[0] if other_matches else None

            for term, position in persona_hits:
                detail = _snippet(text, position, len(term), radius=30)
                add_entry(
                    entity_type="persona",
                    label=term,
                    persona=term,
                    scenario=first_scenario,
                    detail=detail,
                    item_type=item_type,
                    platform=platform,
                    item_id=item_id,
                    keyword=term,
                    position=position,
                )
            if not persona_hits and (other_matches or scenario_entries):
                if first_other is not None:
                    anchor_keyword = first_other[2]
                    anchor_pos = first_other[3]
                else:
                    anchor_keyword = scenario_entries[0][0]
                    anchor_pos = scenario_entries[0][2]
                detail = _snippet(text, anchor_pos, len(anchor_keyword), radius=30)
                add_entry(
                    entity_type="persona",
                    label=UNSPECIFIED_PERSONA,
                    persona=UNSPECIFIED_PERSONA,
                    scenario=first_scenario,
                    detail=detail,
                    item_type=item_type,
                    platform=platform,
                    item_id=item_id,
                    keyword=anchor_keyword,
                    position=anchor_pos,
                )
            for entity_type, label, keyword, position, _length in other_matches:
                if entity_type == "scenario":
                    continue
                detail = _snippet(text, position, len(keyword), radius=30)
                add_entry(
                    entity_type=entity_type,
                    label=label,
                    persona=first_persona,
                    scenario=first_scenario,
                    detail=detail,
                    item_type=item_type,
                    platform=platform,
                    item_id=item_id,
                    keyword=keyword,
                    position=position,
                )
            # 场景条目：优先使用规则命中的场景标签，再补充输入场景
            scenario_labels_added: set[str] = set()
            for entity_type, label, keyword, position, _length in other_matches:
                if entity_type != "scenario":
                    continue
                scenario_labels_added.add(label)
                detail = _snippet(text, position, len(keyword), radius=30)
                add_entry(
                    entity_type="scenario",
                    label=label,
                    persona=first_persona,
                    scenario=label,
                    detail=detail,
                    item_type=item_type,
                    platform=platform,
                    item_id=item_id,
                    keyword=keyword,
                    position=position,
                )
            for scenario, label, position, keyword_len in scenario_entries:
                if label in scenario_labels_added:
                    continue
                scenario_labels_added.add(label)
                detail = _snippet(text, position, min(keyword_len, 8), radius=30)
                add_entry(
                    entity_type="scenario",
                    label=label,
                    persona=first_persona,
                    scenario=label,
                    detail=detail,
                    item_type=item_type,
                    platform=platform,
                    item_id=item_id,
                    keyword=text[position:position + keyword_len] or scenario,
                    position=position,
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
        category: str,
        scenarios: list[str],
        invalid_evidence_count: int,
        dropped_items: int,
        raw_evidence_total: int,
        sensitive_filtered_count: int,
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
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        labels_by_key: dict[tuple[str, str], str] = {}
        for entry in entries:
            entity_type = entry.get("entity_type")
            if entity_type not in PERSONA_ENTITY_TYPES:
                continue
            label = _clean_text(entry.get("label"), max_len=40)
            if not label:
                continue
            key = (entity_type, normalize_for_match(label))
            grouped.setdefault(key, []).append(entry)
            labels_by_key.setdefault(key, label)

        section_items: dict[str, list[TemplateItem]] = {
            key: [] for key, _title in self.section_order
        }
        observation_count = 0
        main_count = 0
        unspecified_persona_count = 0

        for (entity_type, _label_key), entries_group in grouped.items():
            evidence = dedupe_evidence(
                ev for entry in entries_group for ev in entry["evidence"]
            )
            if not evidence:
                continue
            label = labels_by_key[(entity_type, _label_key)]
            independent = len(evidence)
            related_personas: list[str] = []
            related_scenarios: list[str] = []
            details: list[str] = []
            for entry in entries_group:
                persona_value = _clean_text(entry.get("persona"), max_len=40)
                if persona_value and persona_value not in related_personas:
                    related_personas.append(persona_value)
                scenario_value = _clean_text(entry.get("scenario"), max_len=40)
                if scenario_value and scenario_value not in related_scenarios:
                    related_scenarios.append(scenario_value)
                detail_value = _clean_text(entry.get("detail"), max_len=120)
                if detail_value and detail_value not in details:
                    details.append(detail_value)
            if entity_type == "persona":
                if label not in related_personas:
                    related_personas.insert(0, label)
            elif entity_type == "scenario" and label not in related_scenarios:
                related_scenarios.insert(0, label)

            platforms = platform_distribution(evidence)
            tier = (
                "main"
                if threshold_met and independent >= min_evidence
                else "observation"
            )
            in_main = tier == "main"
            tier_label = "主排行" if in_main else "样本观察"
            if not in_main:
                observation_count += 1
            else:
                main_count += 1
            unspecified = label == UNSPECIFIED_PERSONA

            if entity_type == "persona":
                if unspecified:
                    unspecified_persona_count += 1
                    summary = "未标注明确人群身份，按使用场景描述"
                    if related_scenarios:
                        summary += f"：{'、'.join(related_scenarios[:4])}"
                else:
                    summary = f"原文明确提到的人群：{label}"
                    if related_scenarios:
                        summary += f"；相关场景：{'、'.join(related_scenarios[:3])}"
                if details:
                    summary += f"；样本表达：{details[0][:60]}"
                summary += f"。独立证据 {independent} 条。"
            else:
                type_label = ENTITY_TYPE_LABELS.get(entity_type, entity_type)
                base = details[0][:80] if details else f"样本中出现的{type_label}"
                summary = f"{base}。独立证据 {independent} 条。"
                if related_personas:
                    summary += f"关联人群：{'、'.join(related_personas[:3])}。"
                if related_scenarios and entity_type != "scenario":
                    summary += f"关联场景：{'、'.join(related_scenarios[:3])}。"
            if not in_main:
                reason = (
                    "样本量未达门槛"
                    if not threshold_met
                    else f"独立证据不足 {min_evidence} 条"
                )
                summary += f"（样本观察：{reason}）"

            payload: dict[str, Any] = {
                "kind": entity_type,
                "kind_label": ENTITY_TYPE_LABELS.get(entity_type, entity_type),
                "label": label,
                "detail": details[0][:120] if details else "",
                "details": details[:3],
                "related_personas": related_personas[:6],
                "related_scenarios": related_scenarios[:6],
                "platform_distribution": platforms,
                "independent_evidence_count": independent,
                "evidence_count": independent,
                "entry_count": len(entries_group),
                "tier": tier,
                "tier_label": tier_label,
                "in_main_rank": in_main,
                "observation": not in_main,
                "tags": [tier_label],
            }
            if entity_type == "persona":
                payload.update(
                    {
                        "persona": label,
                        "unspecified": unspecified,
                        "declared_identity": not unspecified,
                    }
                )
            item_type = entity_type if entity_type != "persona" else "persona"
            item = TemplateItem(
                item_key=stable_key("persona-journey", entity_type, label),
                item_type=item_type,
                title=label,
                summary=summary,
                entity=label if entity_type == "persona" else "、".join(related_personas[:3]),
                category=ENTITY_TYPE_LABELS.get(entity_type, entity_type),
                frequency=independent,
                payload=payload,
                evidence=evidence[:20],
                tags=[tier_label],
            )
            section_key = ENTITY_TO_SECTION.get(entity_type, "personas")
            section_items.setdefault(section_key, []).append(item)

        # 输入关注场景匹配情况
        all_source_norm = ""
        source_texts: list[str] = []
        for entry in entries:
            for ev in entry["evidence"]:
                text = index.source_text(ev.type, ev.platform, ev.id) or ev.quote
                if text:
                    source_texts.append(text)
        all_source_norm = " ".join(normalize_for_match(text) for text in source_texts)
        matched_scenarios = [
            scenario
            for scenario in scenarios
            if normalize_for_match(scenario)
            and normalize_for_match(scenario) in all_source_norm
        ]
        unmatched_scenarios = [
            scenario for scenario in scenarios if scenario not in matched_scenarios
        ]

        sections: list[TemplateSection] = []
        entity_counts: dict[str, int] = {}
        for key, title in self.section_order:
            items = sorted(
                section_items.get(key, []),
                key=lambda item: (
                    0 if item.payload.get("in_main_rank") else 1,
                    -int(item.frequency or 0),
                    item.payload.get("entry_count", 0) * -1,
                    item.title.casefold(),
                ),
            )
            entity_counts[key] = len(items)
            sections.append(TemplateSection(key=key, title=title, items=items))

        persona_items = next(
            (section.items for section in sections if section.key == "personas"), []
        )
        main_persona_count = sum(
            1 for item in persona_items if item.payload.get("in_main_rank")
        )
        persona_observation_count = sum(
            1 for item in persona_items if item.payload.get("observation")
        )
        total_observation = sum(
            1
            for section in sections
            for item in section.items
            if item.payload.get("observation")
        )
        no_personas = not persona_items
        metrics: dict[str, Any] = {
            "notes": samples["notes"],
            "comments": samples["comments"],
            "platforms": samples["platforms"],
            "total_platforms": total_platforms,
            "category": category,
            "scenarios": list(scenarios),
            "matched_scenarios": matched_scenarios,
            "unmatched_scenarios": unmatched_scenarios,
            "threshold_met": threshold_met,
            "missing_thresholds": list(missing or []),
            "min_evidence_per_item": min_evidence,
            "persona_count": len(persona_items),
            "main_persona_count": main_persona_count,
            "persona_observation_count": persona_observation_count,
            "entity_counts": entity_counts,
            "entity_total_count": sum(entity_counts.values()),
            "main_count": main_count,
            "observation_count": total_observation,
            "unspecified_persona_count": unspecified_persona_count,
            "sensitive_filtered_count": sensitive_filtered_count,
            "no_personas": no_personas,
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
            observation_count=total_observation,
            no_personas=no_personas,
            unspecified_persona_count=unspecified_persona_count,
            sensitive_filtered_count=sensitive_filtered_count,
            unmatched_scenarios=unmatched_scenarios,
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
    def _section_titles(result: TemplateResult, key: str, limit: int = 3) -> list[str]:
        for section in result.sections:
            if section.key == key:
                return [item.title for item in section.items if item.payload.get("in_main_rank")][:limit]
        return []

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
                "模型抽取的画像与购买路径条目均未通过证据校验，已全部剔除，本次未形成可展示结论；"
                f"共分析 {notes} 篇笔记与 {comments} 条评论，建议补充样本或重试。"
            )
        persona_section = next(
            (section for section in sections if section.key == "personas"), None
        )
        persona_items = persona_section.items if persona_section else []
        if not threshold_met:
            titles = "、".join(item.title for item in persona_items[:3])
            prefix = (
                "样本量未达到用户画像与购买路径门槛（有效笔记数不足），以下仅作样本观察"
                + (f"：{titles}" if titles else "")
                + f"；共分析 {notes} 篇笔记与 {comments} 条评论，不形成完整画像结论。"
            )
            if not persona_items:
                prefix += "当前样本未识别到可展示的人群画像。"
            if metrics.get("unmatched_scenarios"):
                prefix += (
                    f"指定场景「{'、'.join(metrics['unmatched_scenarios'][:4])}」在当前样本中未找到直接匹配。"
                )
            return prefix
        main_personas = [
            item for item in persona_items if item.payload.get("in_main_rank")
        ]
        if not main_personas and not persona_items:
            return (
                "当前样本未识别到可展示的人群画像与购买路径信息；"
                f"共分析 {notes} 篇笔记与 {comments} 条评论，结论仅代表本次公开样本。"
            )
        if not main_personas:
            titles = "、".join(item.title for item in persona_items[:3])
            text = (
                f"当前样本中的人群画像证据均不足 {min_evidence} 条，已标注为样本观察（{titles}）；"
                f"共分析 {notes} 篇笔记与 {comments} 条评论。"
            )
            if metrics.get("unmatched_scenarios"):
                text += (
                    f"指定场景「{'、'.join(metrics['unmatched_scenarios'][:4])}」在当前样本中未找到直接匹配。"
                )
            return text
        persona_titles = "、".join(item.title for item in main_personas[:3])
        scenario_items = next(
            (section.items for section in sections if section.key == "scenarios"), []
        )
        decision_items = next(
            (section.items for section in sections if section.key == "decision_factors"), []
        )
        scenario_titles = [
            item.title
            for item in scenario_items
            if item.payload.get("in_main_rank")
        ][:3]
        decision_titles = [
            item.title
            for item in decision_items
            if item.payload.get("in_main_rank")
        ][:3]
        text = f"本次样本中识别到 {len(main_personas)} 类人群：{persona_titles}。"
        if scenario_titles:
            text += f"常见场景：{'、'.join(scenario_titles)}。"
        if decision_titles:
            text += f"主要决策因素：{'、'.join(decision_titles)}。"
        if metrics.get("unspecified_persona_count"):
            text += "部分样本未标注明确人群身份，已按使用场景描述并归为「未标注人群」。"
        if metrics.get("observation_count"):
            text += f"另有 {metrics['observation_count']} 个画像或路径条目证据不足，标注为样本观察。"
        if metrics.get("unmatched_scenarios"):
            text += (
                f"指定场景「{'、'.join(metrics['unmatched_scenarios'][:4])}」在当前样本中未找到直接匹配。"
            )
        text += f"结论基于 {notes} 篇笔记与 {comments} 条评论，仅代表本次公开样本。"
        return text

    @staticmethod
    def _build_limitations(
        *,
        threshold_met: bool,
        missing: list[dict[str, Any]],
        min_evidence: int,
        observation_count: int,
        no_personas: bool,
        unspecified_persona_count: int,
        sensitive_filtered_count: int,
        unmatched_scenarios: list[str],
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
            limits.append("模型抽取的画像与路径条目均未通过证据校验，已被全部剔除，本次结论不完整。")
        if invalid_evidence_count:
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {invalid_evidence_count} 条，相关条目不纳入画像结果。"
            )
        if observation_count:
            limits.append(
                f"单个画像或路径条目少于 {min_evidence} 条独立证据或样本量未达门槛时已标注为样本观察，"
                "不作为完整结论。"
            )
        if no_personas and not evidence_all_invalid:
            limits.append("当前样本未识别到可展示的人群画像信息。")
        if sensitive_filtered_count:
            limits.append(
                f"已过滤模型返回的原文未出现人口属性描述 {sensitive_filtered_count} 处，"
                "相关人群归为「未标注人群」。"
            )
        if unspecified_persona_count:
            limits.append(
                "部分样本未出现明确人群身份，已按使用场景标签描述并归为「未标注人群」。"
            )
        if unmatched_scenarios:
            limits.append(
                f"指定场景「{'、'.join(unmatched_scenarios[:5])}」在当前样本中未找到直接匹配样本，"
                "未生成对应场景结论。"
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
            limits.append("样本未达到用户画像与购买路径门槛，结果仅作观察参考。")
        limits.append(
            "人群画像仅依据原文明确提到的身份与使用场景，不推断原文未出现的人口属性，"
            "无法确认时统一标注为「未标注人群」。"
        )
        limits.append(
            "用户画像与购买路径仅反映公开样本中的自我表达，不代表全部消费者，"
            "不构成对任何人群的刻板推断。"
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

        for section in result.sections:
            tag_type = SECTION_TO_TAG_TYPE.get(section.key, section.key)
            for item in section.items:
                payload = item.payload or {}
                for ev in item.evidence:
                    if item.title:
                        add(ev, tag_type, item.title)
                    for persona in payload.get("related_personas") or []:
                        add(ev, "persona", persona)
                    for scenario in payload.get("related_scenarios") or []:
                        add(ev, "scenario", scenario)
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
                raise AnalysisFailed("未找到可用的用户画像分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
            )
            result = result.model_copy(
                update={
                    "summary": "以下为样本内用户画像与购买路径观察结果，结论受样本量限制，仅代表本次公开样本。",
                    "metrics": {
                        "threshold_met": True,
                        "llm_degraded": bool(ctx.task.get("llm_degraded")),
                    },
                }
            )
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成用户画像与购买路径报告结构", 94
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={
                "personas": sum(
                    1
                    for section in result.sections
                    if section.key == "personas"
                    for _item in section.items
                )
            },
        )


__all__ = [
    "PersonaJourneyStrategy",
    "PersonaJourneyExtractionResult",
    "PersonaJourneyItemSchema",
    "PERSONA_ENTITY_TYPES",
    "ENTITY_TYPE_LABELS",
    "UNSPECIFIED_PERSONA",
    "canonical_entity_type",
]
