"""monitoring（舆情监控与异动预警）模板策略：主题快照、确定性对比与缺历史降级。

主题/负面计数、变化量、变化率与平台分布变化全部由 Python 确定性计算；
LLM 仅负责从当前语料抽取主题与情感，不可用时回退到规则主题词典。
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...llm.prompts import (
    MONITORING_SCHEMA_SUMMARY,
    build_monitoring_extract_messages,
)
from ...models import (
    CorpusTag,
    Evidence,
    TemplateItem,
    TemplateResult,
    TemplateSection,
    platform_label,
)
from ...utils import to_iso
from ..analyze import AnalysisFailed, AnalysisOutcome
from ..corpus import build_corpus, normalize_for_match
from ..template_support import THRESHOLD_LABELS, EvidenceIndex, validate_evidence
from .base import TemplateReportResult, TemplateRunContext, TemplateStrategy
from .common import (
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

DISCLAIMER = (
    "舆情监控仅反映同一订阅规则历史样本快照的频次变化，不代表全平台舆情或事实定性；"
    "第一阶段仅生成站内记录与报告，不自动对外发送通知。"
)

CHANGE_TYPE_LABELS = {
    "overview": "本期概览",
    "baseline": "基线快照",
    "insufficient": "样本不足",
    "new": "新增主题",
    "rising_negative": "负面上升",
    "rising": "主题上升",
    "falling": "主题下降",
    "platform_change": "平台变化",
}

# 确定性规则降级使用的主题词表（按关键词命中，同一来源最多 4 个主题）
TOPIC_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("质量与做工", ("质量", "做工", "开胶", "断裂", "坏了", "损坏")),
    ("尺寸与适配", ("尺寸", "偏小", "偏大", "不合适", "不合脚")),
    ("异味与材质", ("异味", "气味", "味道大", "甲醛", "材质")),
    ("物流与发货", ("物流", "快递", "发货", "包装破损", "配送")),
    ("售后服务", ("售后", "客服", "退款", "退货", "保修", "质保", "维修")),
    ("价格与性价比", ("涨价", "降价", "太贵", "价格", "性价比", "划算", "便宜")),
    ("安全与风险", ("安全", "危险", "隐患", "漏电", "起火", "过敏")),
    ("使用体验", ("好用", "难用", "不好用", "体验", "操作")),
    ("虚假宣传", ("虚假", "夸大", "货不对板", "图文不符", "宣传")),
    ("热点与争议", ("热点", "热搜", "事件", "回应", "声明", "争议")),
)

# 规则降级的负面词典：原文出现这些表达时视为负面样本
NEGATIVE_WORDS: tuple[str, ...] = (
    "差",
    "烂",
    "坑",
    "踩雷",
    "避雷",
    "投诉",
    "退款",
    "退货",
    "骗",
    "垃圾",
    "失望",
    "后悔",
    "危险",
    "隐患",
    "漏电",
    "起火",
    "过敏",
    "异味",
    "偏小",
    "偏大",
    "不合适",
    "太贵",
    "涨价",
    "难用",
    "不好用",
    "不行",
    "断裂",
    "开胶",
    "损坏",
    "破损",
    "超时",
    "拖延",
    "推诿",
    "不理",
    "敷衍",
)


def _clean_text(value: Any, *, max_len: int = 60) -> str:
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
    return str(value or "xiaohongshu").strip().lower() or "xiaohongshu"


def _snippet(text: str, position: int, keyword_len: int, *, radius: int = 18) -> str:
    start = max(0, position - radius)
    end = min(len(text), position + keyword_len + radius)
    return text[start:end].strip()[:200]


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _text_is_negative(text: str) -> bool:
    content = str(text or "")
    return any(word in content for word in NEGATIVE_WORDS)


def _is_negative_sentiment(value: Any) -> bool:
    text = _clean_text(value, max_len=20).lower()
    if not text:
        return False
    if text in ("negative", "neg", "负向", "负面", "负", "风险", "抱怨", "差评"):
        return True
    return "negative" in text or "负面" in text or "负向" in text


class MonitoringTopicItemSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    topic: Any = ""
    sentiment: Any = ""
    evidence: Any = None


class MonitoringExtractionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunk_id: str = ""
    topics: list[Any] = Field(default_factory=list)


class _TopicAggregator:
    """按归一主题聚合来源、负面标记与当前证据；同一来源对同一主题只计一次。"""

    def __init__(self) -> None:
        self.topics: dict[str, dict[str, Any]] = {}

    def add(
        self,
        topic: str,
        source_key: tuple[str, str, str],
        negative: bool,
        evidence: Evidence | None = None,
    ) -> None:
        cleaned = _clean_text(topic, max_len=30)
        key = normalize_for_match(cleaned)
        if not key or len(key) < 2:
            return
        entry = self.topics.get(key)
        if entry is None:
            entry = {"key": key, "topic": cleaned, "sources": {}, "evidence": []}
            self.topics[key] = entry
        sources = entry["sources"]
        current = sources.get(source_key)
        if current is None:
            sources[source_key] = {"platform": _platform_of(source_key[1]), "negative": bool(negative)}
        elif negative and not current.get("negative"):
            current["negative"] = True
        if evidence is not None:
            entry["evidence"].append(evidence)

    def snapshot_topics(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for entry in self.topics.values():
            sources = entry["sources"]
            if not sources:
                continue
            negative_count = sum(1 for meta in sources.values() if meta.get("negative"))
            platforms: dict[str, int] = {}
            for meta in sources.values():
                platform = _platform_of(meta.get("platform"))
                platforms[platform] = platforms.get(platform, 0) + 1
            count = len(sources)
            rows.append(
                {
                    "key": entry["key"],
                    "topic": entry["topic"],
                    "title": entry["topic"],
                    "count": count,
                    "negative_count": negative_count,
                    "negative": negative_count > 0,
                    "platform_distribution": dict(
                        sorted(platforms.items(), key=lambda pair: (-pair[1], pair[0]))
                    ),
                    "sample_count": count,
                }
            )
        rows.sort(
            key=lambda row: (
                -int(row["count"]),
                -int(row["negative_count"]),
                str(row["topic"]).casefold(),
            )
        )
        return rows


def _current_platform_samples(ctx: TemplateRunContext) -> dict[str, int]:
    counts: dict[str, int] = {}
    for note in ctx.notes or []:
        platform = _platform_of(note.platform)
        counts[platform] = counts.get(platform, 0) + 1
    for comment in ctx.comments or []:
        if comment.is_noise:
            continue
        platform = _platform_of(comment.platform)
        counts[platform] = counts.get(platform, 0) + 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


class MonitoringStrategy(TemplateStrategy):
    template_id = "monitoring"

    section_order = (
        ("overview_changes", "本期概览与变化"),
        ("new_topics", "新增主题"),
        ("rising_negative", "负面上升主题"),
        ("platform_changes", "平台分布变化"),
    )

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        params = ctx.params or {}
        compare_mode = str(params.get("compare_mode") or "previous_success").strip()
        if compare_mode not in ("previous_success", "fixed_window"):
            compare_mode = "previous_success"
        compare_window = max(1, min(30, _as_int(params.get("compare_window"), 1) or 1))
        focus = _clean_text(params.get("focus"), max_len=40)
        thresholds = dict(ctx.definition.thresholds or {})
        default_min_samples = max(0, _as_int(thresholds.get("min_samples"), 10))
        if params.get("min_samples") is None:
            min_samples = default_min_samples
        else:
            min_samples = max(0, min(200, _as_int(params.get("min_samples"), default_min_samples)))
        min_evidence = max(1, _as_int(thresholds.get("min_evidence_per_item"), 1))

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

        samples = sample_metrics(ctx)
        current_samples = int(samples["notes"]) + int(samples["comments"])
        current_platform_counts = _current_platform_samples(ctx)
        index = EvidenceIndex.from_corpus(ctx.notes, ctx.comments)

        aggregator = _TopicAggregator()
        invalid_evidence_count = 0
        dropped_items = 0
        raw_evidence_total = 0
        llm_topic_entries = 0

        def consume_parsed(parsed: Any) -> None:
            nonlocal invalid_evidence_count, dropped_items, raw_evidence_total, llm_topic_entries
            raw_items = parsed.topics if isinstance(parsed.topics, list) else []
            for raw in raw_items:
                if not isinstance(raw, dict):
                    dropped_items += 1
                    continue
                try:
                    item = MonitoringTopicItemSchema.model_validate(raw)
                except Exception:  # noqa: BLE001
                    dropped_items += 1
                    continue
                validation = validate_evidence(_evidence_raw(item.evidence), index)
                raw_evidence_total += validation.total
                invalid_evidence_count += validation.invalid_count
                if not validation.kept:
                    dropped_items += 1
                    continue
                topic = _clean_text(item.topic, max_len=30)
                if len(normalize_for_match(topic)) < 2:
                    dropped_items += 1
                    continue
                negative = _is_negative_sentiment(item.sentiment)
                for ev in validation.kept:
                    source_key = (ev.type, _platform_of(ev.platform), ev.id)
                    aggregator.add(topic, source_key, negative, ev)
                llm_topic_entries += 1

        extraction = await run_chunk_extraction(
            ctx,
            progress_label="舆情监控主题抽取",
            chunks=corpus.chunks,
            build_messages=lambda chunk: build_monitoring_extract_messages(
                ctx.request.keyword, chunk.chunk_id, chunk.text, focus
            ),
            model_cls=MonitoringExtractionResult,
            schema_summary=MONITORING_SCHEMA_SUMMARY,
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
            or (llm_degraded and llm_topic_entries == 0)
            or (llm_topic_entries == 0 and invalid_evidence_count > 0)
        )
        fallback_entry_count = 0
        if need_fallback:
            fallback_used = True
            llm_degraded = True
            fallback_entries = self._rule_entries(index)
            fallback_entry_count = len(fallback_entries)
            for entry in fallback_entries:
                for ev in entry["evidence"]:
                    aggregator.add(
                        entry["topic"],
                        (ev.type, _platform_of(ev.platform), ev.id),
                        bool(entry["negative"]),
                        ev,
                    )

        evidence_all_invalid = (
            llm_topic_entries == 0
            and invalid_evidence_count > 0
            and not fallback_used
            and bool(raw_evidence_total)
        )
        if evidence_all_invalid:
            llm_degraded = True

        # 当前期主题快照（不保存原文长文，仅保存归一主题与计数）
        current_topics = aggregator.snapshot_topics()
        snapshot: dict[str, Any] = {
            "version": 1,
            "task_id": ctx.task_id,
            "keyword": ctx.request.keyword,
            "focus": focus,
            "created_at": to_iso(ctx.clock.now()),
            "sample_count": current_samples,
            "notes": int(samples["notes"]),
            "comments": int(samples["comments"]),
            "platforms": list(samples["platforms"]),
            "platform_sample_counts": current_platform_counts,
            "topics": current_topics,
        }
        current_topic_map = {str(row["key"]): row for row in current_topics}

        # 当前期证据按主题再做一次校验并去重（LLM 证据与规则证据均需回溯当前语料）
        topic_evidence: dict[str, list[Evidence]] = {}
        for key, entry in aggregator.topics.items():
            raw_list = dedupe_evidence(entry.get("evidence") or [])
            validation = validate_evidence(raw_list, index)
            invalid_evidence_count += validation.invalid_count
            topic_evidence[key] = validation.kept

        # 定位当前任务的订阅规则与上期成功快照
        resolved = self._resolve_previous_snapshot(ctx, compare_mode, compare_window)
        previous_snapshot = resolved.get("previous_snapshot")
        baseline_reason = str(resolved.get("baseline_reason") or "")
        previous_samples = 0
        if isinstance(previous_snapshot, dict):
            previous_samples = _as_int(previous_snapshot.get("sample_count"), 0)
            if previous_samples <= 0:
                previous_samples = _as_int(previous_snapshot.get("notes"), 0) + _as_int(
                    previous_snapshot.get("comments"), 0
                )

        missing_thresholds: list[dict[str, Any]] = []
        sample_label = THRESHOLD_LABELS.get("samples", "每期有效样本数")
        current_insufficient = min_samples > 0 and current_samples < min_samples
        if current_insufficient:
            missing_thresholds.append(
                {
                    "key": "samples",
                    "label": sample_label,
                    "required": min_samples,
                    "actual": current_samples,
                    "message": f"当前期有效样本数未达门槛：当前 {current_samples}，要求至少 {min_samples}",
                }
            )
        previous_insufficient = False
        if isinstance(previous_snapshot, dict) and min_samples > 0 and previous_samples < min_samples:
            previous_insufficient = True
            missing_thresholds.append(
                {
                    "key": "previous_samples",
                    "label": "上期有效样本数",
                    "required": min_samples,
                    "actual": previous_samples,
                    "message": f"上期有效样本数未达门槛：上期 {previous_samples}，要求至少 {min_samples}",
                }
            )
        if previous_snapshot is None:
            missing_thresholds.append(self._previous_missing_item(baseline_reason))

        comparable = isinstance(previous_snapshot, dict) and not missing_thresholds
        threshold_met = comparable
        baseline = previous_snapshot is None

        sections_map: dict[str, list[TemplateItem]] = {
            key: [] for key, _title in self.section_order
        }
        new_rows: list[dict[str, Any]] = []
        rising_negative_rows: list[dict[str, Any]] = []
        topic_change_rows: list[dict[str, Any]] = []
        disappeared_topics: list[dict[str, Any]] = []
        platform_change_rows: list[dict[str, Any]] = []
        platform_items: list[TemplateItem] = []
        new_topic_titles: list[str] = []
        rising_count = 0
        falling_count = 0
        rising_negative_titles: list[str] = []

        def topic_ev(key: str, limit: int = 12) -> list[Evidence]:
            return list(topic_evidence.get(key) or [])[:limit]

        if comparable and isinstance(previous_snapshot, dict):
            previous_topic_rows = previous_snapshot.get("topics") or []
            previous_topic_map: dict[str, dict[str, Any]] = {}
            for row in previous_topic_rows:
                if not isinstance(row, dict):
                    continue
                key = str(row.get("key") or normalize_for_match(str(row.get("topic") or "")))
                if key:
                    previous_topic_map[key] = row

            for key, cur_row in current_topic_map.items():
                prev_row = previous_topic_map.get(key)
                cur_count = _as_int(cur_row.get("count"), 0)
                cur_neg = _as_int(cur_row.get("negative_count"), 0)
                prev_count = _as_int(prev_row.get("count"), 0) if prev_row else 0
                prev_neg = _as_int(prev_row.get("negative_count"), 0) if prev_row else 0
                delta = cur_count - prev_count
                change_rate = round(delta / prev_count, 4) if prev_count > 0 else None
                if prev_row is None:
                    new_rows.append(
                        {
                            "key": key,
                            "topic": str(cur_row.get("topic") or key),
                            "current_count": cur_count,
                            "previous_count": 0,
                            "delta": cur_count,
                            "change_rate": None,
                            "negative_count": cur_neg,
                            "previous_negative_count": 0,
                            "platform_distribution": cur_row.get("platform_distribution") or {},
                            "sample_count": cur_count,
                        }
                    )
                else:
                    if delta > 0:
                        rising_count += 1
                    elif delta < 0:
                        falling_count += 1
                    if delta != 0:
                        topic_change_rows.append(
                            {
                                "key": key,
                                "topic": str(cur_row.get("topic") or key),
                                "current_count": cur_count,
                                "previous_count": prev_count,
                                "delta": delta,
                                "change_rate": change_rate,
                                "negative_count": cur_neg,
                                "previous_negative_count": prev_neg,
                                "platform_distribution": cur_row.get("platform_distribution") or {},
                                "sample_count": cur_count,
                            }
                        )
                if cur_neg > prev_neg:
                    rising_negative_rows.append(
                        {
                            "key": key,
                            "topic": str(cur_row.get("topic") or key),
                            "current_count": cur_count,
                            "previous_count": prev_count,
                            "delta": delta,
                            "change_rate": change_rate,
                            "negative_count": cur_neg,
                            "previous_negative_count": prev_neg,
                            "platform_distribution": cur_row.get("platform_distribution") or {},
                            "sample_count": cur_count,
                        }
                    )
            disappeared_topics = [
                {
                    "key": key,
                    "topic": str(row.get("topic") or row.get("title") or key),
                    "previous_count": _as_int(row.get("count"), 0),
                }
                for key, row in previous_topic_map.items()
                if key not in current_topic_map
            ]
            disappeared_topics.sort(key=lambda row: (-int(row["previous_count"]), row["topic"]))

            # 平台分布变化（当前平台样本计数对上期快照）
            prev_platform_counts_raw = previous_snapshot.get("platform_sample_counts")
            prev_platform_counts = (
                prev_platform_counts_raw if isinstance(prev_platform_counts_raw, dict) else {}
            )
            union_platforms = sorted(set(current_platform_counts) | set(prev_platform_counts))
            for platform in union_platforms:
                cur_count = _as_int(current_platform_counts.get(platform), 0)
                prev_count = _as_int(prev_platform_counts.get(platform), 0)
                if cur_count == prev_count:
                    continue
                kind = (
                    "new_platform"
                    if prev_count == 0
                    else ("missing_platform" if cur_count == 0 else "changed")
                )
                platform_change_rows.append(
                    {
                        "platform": platform,
                        "label": platform_label(platform),
                        "current_samples": cur_count,
                        "previous_samples": prev_count,
                        "delta": cur_count - prev_count,
                        "change_type": kind,
                    }
                )
            platform_change_rows.sort(
                key=lambda row: (-abs(int(row["delta"])), str(row["platform"]))
            )

        # 新增主题条目
        new_rows.sort(
            key=lambda row: (
                -int(row["current_count"]),
                -int(row["negative_count"]),
                str(row["topic"]).casefold(),
            )
        )
        for row in new_rows:
            key = str(row["key"])
            evidence = topic_ev(key)
            if len(evidence) < min_evidence:
                continue
            label = CHANGE_TYPE_LABELS["new"]
            negative_text = (
                f"，其中负向样本 {row['negative_count']} 条" if row.get("negative_count") else ""
            )
            summary = (
                f"新增主题「{row['topic']}」：本期 {row['current_count']} 条独立样本提及"
                f"（上期 0 条）{negative_text}。"
            )
            payload = {
                "topic": row["topic"],
                "topic_key": key,
                "change_type": "new",
                "change_label": label,
                "current_count": row["current_count"],
                "previous_count": 0,
                "delta": row["current_count"],
                "change_rate": None,
                "negative_count": row["negative_count"],
                "previous_negative_count": 0,
                "platform_distribution": row["platform_distribution"],
                "sample_count": row["sample_count"],
                "comparable": True,
                "tags": [label, row["topic"]],
            }
            sections_map["new_topics"].append(
                TemplateItem(
                    item_key=stable_key("monitoring-new", key),
                    item_type="new_topic",
                    title=row["topic"],
                    summary=summary,
                    entity=row["topic"],
                    category=label,
                    frequency=int(row["current_count"]),
                    payload=payload,
                    evidence=evidence[:12],
                    tags=[label, row["topic"]],
                )
            )
            new_topic_titles.append(row["topic"])

        # 负面上升主题条目
        rising_negative_rows.sort(
            key=lambda row: (
                -int(row["negative_count"]),
                -int(row["current_count"]),
                str(row["topic"]).casefold(),
            )
        )
        for row in rising_negative_rows:
            key = str(row["key"])
            evidence = topic_ev(key)
            if len(evidence) < min_evidence:
                continue
            label = CHANGE_TYPE_LABELS["rising_negative"]
            delta = int(row["negative_count"]) - int(row["previous_negative_count"])
            rate = (
                round(delta / int(row["previous_negative_count"]), 4)
                if int(row["previous_negative_count"]) > 0
                else None
            )
            summary = (
                f"负面主题「{row['topic']}」负面样本由上期 {row['previous_negative_count']} 条"
                f"升至本期 {row['negative_count']} 条（总提及 {row['previous_count']} → "
                f"{row['current_count']} 条）。"
            )
            payload = {
                "topic": row["topic"],
                "topic_key": key,
                "change_type": "rising_negative",
                "change_label": label,
                "current_count": row["current_count"],
                "previous_count": row["previous_count"],
                "delta": row["delta"],
                "change_rate": row["change_rate"],
                "negative_count": row["negative_count"],
                "previous_negative_count": row["previous_negative_count"],
                "negative_delta": delta,
                "negative_change_rate": rate,
                "platform_distribution": row["platform_distribution"],
                "sample_count": row["sample_count"],
                "comparable": True,
                "tags": [label, row["topic"]],
            }
            sections_map["rising_negative"].append(
                TemplateItem(
                    item_key=stable_key("monitoring-negative", key),
                    item_type="rising_negative",
                    title=row["topic"],
                    summary=summary,
                    entity=row["topic"],
                    category=label,
                    frequency=int(row["negative_count"]),
                    payload=payload,
                    evidence=evidence[:12],
                    tags=[label, row["topic"]],
                )
            )
            rising_negative_titles.append(row["topic"])

        # 概览中的主题频次变化条目（新增主题已在 new_topics 单独展示）
        topic_change_rows.sort(
            key=lambda row: (-abs(int(row["delta"])), str(row["topic"]).casefold())
        )
        overview_change_items: list[TemplateItem] = []
        for row in topic_change_rows:
            key = str(row["key"])
            evidence = topic_ev(key, 8)
            if len(evidence) < min_evidence:
                continue
            kind = "rising" if int(row["delta"]) > 0 else "falling"
            label = CHANGE_TYPE_LABELS[kind]
            rate_text = (
                f"，变化率 {round(float(row['change_rate']) * 100, 1)}%"
                if isinstance(row.get("change_rate"), (int, float))
                else ""
            )
            summary = (
                f"主题「{row['topic']}」提及由上期 {row['previous_count']} 条变为本期 "
                f"{row['current_count']} 条（Δ{'+' if row['delta'] > 0 else ''}{row['delta']}{rate_text}）。"
            )
            payload = {
                "topic": row["topic"],
                "topic_key": key,
                "change_type": kind,
                "change_label": label,
                "current_count": row["current_count"],
                "previous_count": row["previous_count"],
                "delta": row["delta"],
                "change_rate": row["change_rate"],
                "negative_count": row["negative_count"],
                "previous_negative_count": row["previous_negative_count"],
                "platform_distribution": row["platform_distribution"],
                "sample_count": row["sample_count"],
                "comparable": True,
                "tags": [label, row["topic"]],
            }
            overview_change_items.append(
                TemplateItem(
                    item_key=stable_key("monitoring-change", key),
                    item_type="topic_change",
                    title=row["topic"],
                    summary=summary,
                    entity=row["topic"],
                    category="主题变化",
                    frequency=int(row["current_count"]),
                    payload=payload,
                    evidence=evidence[:8],
                    tags=[label, row["topic"]],
                )
            )

        # 平台变化条目（仅当前平台存在有效证据时输出）
        for row in platform_change_rows:
            platform = str(row["platform"])
            cur_count = int(row["current_samples"])
            prev_count = int(row["previous_samples"])
            if cur_count <= 0:
                continue
            platform_evidence: list[Evidence] = []
            seen_keys: set[tuple[str, str, str]] = set()
            for key in current_topic_map:
                for ev in topic_evidence.get(key) or []:
                    if _platform_of(ev.platform) != platform:
                        continue
                    source_key = (ev.type, _platform_of(ev.platform), ev.id)
                    if source_key in seen_keys:
                        continue
                    seen_keys.add(source_key)
                    platform_evidence.append(ev)
                    if len(platform_evidence) >= 8:
                        break
                if len(platform_evidence) >= 8:
                    break
            if len(platform_evidence) < min_evidence:
                continue
            label = CHANGE_TYPE_LABELS["platform_change"]
            plat_label = platform_label(platform)
            if prev_count == 0:
                summary = f"平台「{plat_label}」为本期新出现平台，有效样本 {cur_count} 条（上期 0 条）。"
            else:
                summary = (
                    f"平台「{plat_label}」有效样本由上期 {prev_count} 条变为本期 {cur_count} 条"
                    f"（Δ{row['delta']:+d}）。"
                )
            topic_count = sum(
                1
                for topic in current_topics
                if platform in (topic.get("platform_distribution") or {})
            )
            payload = {
                "platform": platform,
                "platform_label": plat_label,
                "change_type": "platform_change",
                "change_label": label,
                "platform_change_type": row["change_type"],
                "current_sample_count": cur_count,
                "previous_sample_count": prev_count,
                "delta": int(row["delta"]),
                "topic_count": topic_count,
                "platform_distribution": {platform: cur_count},
                "sample_count": cur_count,
                "comparable": True,
                "tags": [label, plat_label],
            }
            platform_items.append(
                TemplateItem(
                    item_key=stable_key("monitoring-platform", platform),
                    item_type="platform_change",
                    title=f"平台变化：{plat_label}",
                    summary=summary,
                    entity=plat_label,
                    category=label,
                    frequency=cur_count,
                    payload=payload,
                    evidence=platform_evidence[:8],
                    tags=[label, plat_label],
                )
            )

        # 缺失平台：请求平台、上期平台与抖音（未覆盖时明确标注）
        requested_platforms = [
            _platform_of(item) for item in (ctx.request.platforms or []) if str(item or "").strip()
        ]
        prev_platforms: set[str] = set()
        if isinstance(previous_snapshot, dict):
            prev_platforms = {_platform_of(item) for item in (previous_snapshot.get("platforms") or [])}
        expected_platforms = set(requested_platforms) | prev_platforms | {"douyin"}
        missing_platforms = sorted(
            platform for platform in expected_platforms if platform not in current_platform_counts
        )
        missing_platform_labels = [platform_label(platform) for platform in missing_platforms]

        # 概览统计条目（始终输出；无变化或基线时只给样本概况，不伪造变化）
        if comparable:
            overview_change_type = "overview"
            overview_title = "本期概览与变化"
        elif baseline:
            overview_change_type = "baseline" if not current_insufficient else "insufficient"
            overview_title = (
                "基线快照" if not current_insufficient else "基线快照（样本不足）"
            )
        else:
            overview_change_type = "insufficient"
            overview_title = "本期概览（样本不足）"
        overview_label = CHANGE_TYPE_LABELS.get(overview_change_type, "本期概览")
        new_item_count = len(sections_map["new_topics"])
        rising_negative_item_count = len(sections_map["rising_negative"])
        platform_without_evidence = [
            row
            for row in platform_change_rows
            if int(row["current_samples"]) > 0
            and not any(
                item.payload.get("platform") == row["platform"] for item in platform_items
            )
        ]
        overview_evidence = dedupe_evidence(
            [
                *[ev for item in sections_map["new_topics"] for ev in item.evidence],
                *[ev for item in sections_map["rising_negative"] for ev in item.evidence],
                *[ev for item in platform_items for ev in item.evidence],
            ],
            limit=8,
        )
        overview_summary = self._overview_summary(
            comparable=comparable,
            baseline=baseline,
            baseline_reason=baseline_reason,
            current_insufficient=current_insufficient,
            previous_insufficient=previous_insufficient,
            current_samples=current_samples,
            previous_samples=previous_samples,
            topic_count=len(current_topics),
            new_count=new_item_count,
            disappeared_count=len(disappeared_topics),
            rising_count=rising_count,
            falling_count=falling_count,
            rising_negative_count=rising_negative_item_count,
            platform_change_count=len(platform_change_rows),
        )
        overview_payload = {
            "topic": "",
            "change_type": overview_change_type,
            "change_label": overview_label,
            "is_overview": True,
            "comparable": comparable,
            "baseline": baseline,
            "baseline_reason": baseline_reason,
            "previous_snapshot_status": str(resolved.get("previous_snapshot_status") or ""),
            "watch_rule_id": str(resolved.get("rule_id") or ""),
            "watch_rule_name": str(resolved.get("rule_name") or ""),
            "previous_task_id": str(resolved.get("previous_task_id") or ""),
            "compare_mode": compare_mode,
            "compare_window": compare_window,
            "min_samples": min_samples,
            "samples": current_samples,
            "current_samples": current_samples,
            "previous_samples": previous_samples,
            "notes": int(samples["notes"]),
            "comments": int(samples["comments"]),
            "current_topic_count": len(current_topics),
            "previous_topic_count": len(
                (previous_snapshot or {}).get("topics") or []
            )
            if isinstance(previous_snapshot, dict)
            else 0,
            "new_topic_count": new_item_count,
            "disappeared_topic_count": len(disappeared_topics),
            "rising_topic_count": rising_count,
            "falling_topic_count": falling_count,
            "rising_negative_count": rising_negative_item_count,
            "platform_change_count": len(platform_change_rows),
            "new_topics": new_topic_titles,
            "rising_negative_topics": rising_negative_titles,
            "disappeared_topics": [row["topic"] for row in disappeared_topics],
            "platform_changes": platform_change_rows,
            "platform_changes_without_evidence": platform_without_evidence,
            "missing_platforms": missing_platforms,
            "missing_platform_labels": missing_platform_labels,
            "missing_thresholds": missing_thresholds,
            "tags": [overview_label],
        }
        overview_item = TemplateItem(
            item_key=stable_key("monitoring-overview", ctx.task_id),
            item_type="overview",
            title=overview_title,
            summary=overview_summary,
            entity=ctx.request.keyword,
            category=overview_label,
            frequency=0,
            payload=overview_payload,
            evidence=overview_evidence,
            tags=[overview_label],
        )
        sections_map["overview_changes"] = [overview_item, *overview_change_items]
        sections_map["platform_changes"] = platform_items

        # 分区排序与构建
        for key, items in sections_map.items():
            if key == "overview_changes":
                head = [item for item in items if item.payload.get("is_overview")]
                tail = [item for item in items if not item.payload.get("is_overview")]
                tail.sort(
                    key=lambda item: (
                        -abs(_as_int(item.payload.get("delta"), 0)),
                        item.title.casefold(),
                    )
                )
                sections_map[key] = head + tail
            elif key == "new_topics":
                items.sort(key=lambda item: (-int(item.frequency or 0), item.title.casefold()))
            elif key == "rising_negative":
                items.sort(
                    key=lambda item: (
                        -_as_int(item.payload.get("negative_count"), 0),
                        -int(item.frequency or 0),
                        item.title.casefold(),
                    )
                )
            elif key == "platform_changes":
                items.sort(
                    key=lambda item: (
                        -abs(_as_int(item.payload.get("delta"), 0)),
                        item.title.casefold(),
                    )
                )
        sections: list[TemplateSection] = []
        section_counts: dict[str, int] = {}
        for key, title in self.section_order:
            items = sections_map.get(key, [])
            section_counts[key] = len(items)
            sections.append(TemplateSection(key=key, title=title, items=items))

        summary = self._summary_text(
            comparable=comparable,
            baseline=baseline,
            baseline_reason=baseline_reason,
            current_insufficient=current_insufficient,
            previous_insufficient=previous_insufficient,
            current_samples=current_samples,
            previous_samples=previous_samples,
            topic_count=len(current_topics),
            new_count=len(sections_map["new_topics"]),
            disappeared_count=len(disappeared_topics),
            rising_count=rising_count,
            falling_count=falling_count,
            rising_negative_count=len(sections_map["rising_negative"]),
            platform_change_count=len(platform_change_rows),
            missing_platform_labels=missing_platform_labels,
            missing_thresholds=missing_thresholds,
        )
        metrics: dict[str, Any] = {
            "notes": int(samples["notes"]),
            "comments": int(samples["comments"]),
            "samples": current_samples,
            "current_samples": current_samples,
            "previous_samples": previous_samples,
            "platforms": list(samples["platforms"]),
            "total_platforms": int(samples["total_platforms"]),
            "platform_sample_counts": current_platform_counts,
            "compare_mode": compare_mode,
            "compare_window": compare_window,
            "min_samples": min_samples,
            "min_evidence_per_item": min_evidence,
            "focus": focus,
            "threshold_met": threshold_met,
            "threshold_rule": "both_periods_min_samples",
            "missing_thresholds": missing_thresholds,
            "comparable": comparable,
            "baseline": baseline,
            "baseline_reason": baseline_reason,
            "previous_snapshot_status": str(resolved.get("previous_snapshot_status") or ""),
            "watch_rule_id": str(resolved.get("rule_id") or ""),
            "watch_rule_name": str(resolved.get("rule_name") or ""),
            "previous_task_id": str(resolved.get("previous_task_id") or ""),
            "new_topic_count": len(sections_map["new_topics"]),
            "disappeared_topic_count": len(disappeared_topics),
            "rising_topic_count": rising_count,
            "falling_topic_count": falling_count,
            "rising_negative_count": len(sections_map["rising_negative"]),
            "platform_change_count": len(platform_change_rows),
            "disappeared_topics": disappeared_topics,
            "platform_changes": platform_change_rows,
            "missing_platforms": missing_platforms,
            "missing_platform_labels": missing_platform_labels,
            "uncovered_platforms": ["douyin"]
            if "douyin" not in current_platform_counts
            else [],
            "section_counts": section_counts,
            "top_topics": current_topics[:10],
            "snapshot": snapshot,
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
            "corpus_truncated": corpus.truncated,
            "last_error": last_error[:160],
        }
        limitations = self._build_limitations(
            missing_thresholds=missing_thresholds,
            comparable=comparable,
            baseline=baseline,
            baseline_reason=baseline_reason,
            current_insufficient=current_insufficient,
            previous_insufficient=previous_insufficient,
            missing_platform_labels=missing_platform_labels,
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
        findings = findings_from_template_result(result)
        remember_template_state(ctx, result=result, findings=findings, tags=tags)
        ctx.emit(
            "analyze",
            f"完成：识别 {len(current_topics)} 个主题，变化条目 {len(findings)} 条",
            92,
        )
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
    def _rule_entries(index: EvidenceIndex) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, tuple[str, str, str]]] = set()
        for source_key, text in index.entries.items():
            if not text:
                continue
            item_type, platform, item_id = source_key
            negative = _text_is_negative(text)
            added = 0
            for topic, keywords in TOPIC_RULES:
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
                seen_key = (normalize_for_match(topic), source_key)
                if seen_key in seen:
                    continue
                quote = _snippet(text, position, len(matched))
                if len(normalize_for_match(quote)) < 2:
                    continue
                evidence = Evidence(
                    type=item_type,  # type: ignore[arg-type]
                    id=item_id,
                    platform=_platform_of(platform),
                    quote=quote,
                )
                validation = validate_evidence([evidence], index)
                if not validation.kept:
                    continue
                seen.add(seen_key)
                entries.append(
                    {
                        "topic": topic,
                        "negative": negative,
                        "evidence": validation.kept,
                    }
                )
                added += 1
        return entries

    # ---------- 上期快照解析 ----------

    @staticmethod
    def _load_snapshot(repo: Any, task_id: str) -> tuple[dict[str, Any] | None, str]:
        report = repo.get_report(task_id)
        if report is None:
            return None, "missing_report"
        raw = report.get("json") or ""
        try:
            doc = json.loads(raw)
        except (TypeError, ValueError):
            return None, "corrupt_report"
        if not isinstance(doc, dict):
            return None, "corrupt_report"
        payload = doc.get("template_payload")
        if not isinstance(payload, dict):
            return None, "missing_snapshot"
        metrics = payload.get("metrics")
        snapshot = metrics.get("snapshot") if isinstance(metrics, dict) else None
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("topics"), list):
            return None, "missing_snapshot"
        return snapshot, "ok"

    def _resolve_previous_snapshot(
        self, ctx: TemplateRunContext, compare_mode: str, compare_window: int
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "rule": None,
            "rule_id": "",
            "rule_name": "",
            "previous_run": None,
            "previous_task_id": "",
            "previous_snapshot": None,
            "previous_snapshot_status": "no_rule",
            "baseline_reason": "no_rule",
        }
        getter = getattr(ctx.repo, "get_watch_rule_for_task", None)
        rule = None
        if callable(getter):
            try:
                rule = getter(ctx.task_id)
            except Exception:  # noqa: BLE001
                rule = None
        if not isinstance(rule, dict):
            return result
        rule_id = str(rule.get("rule_id") or "")
        rule_name = str(rule.get("rule_name") or rule.get("name") or "")
        result.update({"rule": rule, "rule_id": rule_id, "rule_name": rule_name})
        if not rule_id:
            return result

        runs: list[dict[str, Any]] = []
        lister = getattr(ctx.repo, "list_watch_rule_runs", None)
        if callable(lister):
            try:
                runs = lister(rule_id, limit=max(compare_window + 5, 30))
            except Exception:  # noqa: BLE001
                runs = []
        candidates = [
            row
            for row in (runs or [])
            if isinstance(row, dict) and str(row.get("task_id") or "") != ctx.task_id
        ]
        prev_run: dict[str, Any] | None = None
        index = max(0, compare_window - 1)
        if compare_mode == "fixed_window":
            if len(candidates) > index:
                prev_run = candidates[index]
            if prev_run is not None and str(prev_run.get("status") or "") not in (
                "succeeded",
                "degraded",
            ):
                result.update(
                    {
                        "previous_run": prev_run,
                        "previous_task_id": str(prev_run.get("task_id") or ""),
                        "previous_snapshot_status": "previous_failed",
                        "baseline_reason": "previous_failed",
                    }
                )
                return result
        else:
            successful = [
                row
                for row in candidates
                if str(row.get("status") or "") in ("succeeded", "degraded")
            ]
            if len(successful) > index:
                prev_run = successful[index]
        if prev_run is None:
            result.update(
                {
                    "previous_snapshot_status": "no_previous",
                    "baseline_reason": "no_previous",
                }
            )
            return result
        prev_task_id = str(prev_run.get("task_id") or "")
        snapshot, status = self._load_snapshot(ctx.repo, prev_task_id)
        if snapshot is None:
            result.update(
                {
                    "previous_run": prev_run,
                    "previous_task_id": prev_task_id,
                    "previous_snapshot_status": status,
                    "baseline_reason": status,
                }
            )
            return result
        result.update(
            {
                "previous_run": prev_run,
                "previous_task_id": prev_task_id,
                "previous_snapshot": snapshot,
                "previous_snapshot_status": "ok",
                "baseline_reason": "",
            }
        )
        return result

    @staticmethod
    def _previous_missing_item(reason: str) -> dict[str, Any]:
        if reason == "no_rule":
            message = "当前任务未关联订阅规则，无法定位上期成功快照，本次仅输出基线统计，不输出涨跌结论"
        elif reason == "previous_failed":
            message = "上一期运行失败或未生成成功快照，本次仅输出基线统计，不输出涨跌结论"
        elif reason in ("missing_report", "corrupt_report", "missing_snapshot"):
            message = "上期报告缺失或解析失败，无法读取对比快照，本次仅输出基线统计，不输出涨跌结论"
        else:
            message = "缺少同一规则的上期成功快照，本次仅输出基线统计，不输出涨跌结论"
        return {
            "key": "previous_snapshot",
            "label": "上期成功快照",
            "required": 1,
            "actual": 0,
            "message": message,
        }

    @staticmethod
    def _overview_summary(
        *,
        comparable: bool,
        baseline: bool,
        baseline_reason: str,
        current_insufficient: bool,
        previous_insufficient: bool,
        current_samples: int,
        previous_samples: int,
        topic_count: int,
        new_count: int,
        disappeared_count: int,
        rising_count: int,
        falling_count: int,
        rising_negative_count: int,
        platform_change_count: int,
    ) -> str:
        if not comparable:
            if baseline:
                if current_insufficient:
                    prefix = "当前期有效样本数未达最低门槛；"
                else:
                    prefix = ""
                if baseline_reason == "no_rule":
                    return (
                        f"{prefix}当前任务未关联订阅规则，未找到可对比的上期快照；本期有效样本 "
                        f"{current_samples} 条，识别 {topic_count} 个主题，仅输出基线统计与快照，不输出涨跌结论。"
                    )
                if baseline_reason == "previous_failed":
                    return (
                        f"{prefix}上一期运行失败或未生成成功快照；本期有效样本 {current_samples} 条，"
                        f"识别 {topic_count} 个主题，仅输出基线统计与快照，不输出涨跌结论。"
                    )
                if baseline_reason in ("missing_report", "corrupt_report", "missing_snapshot"):
                    return (
                        f"{prefix}上期报告缺失或解析失败，无法读取对比快照；本期有效样本 "
                        f"{current_samples} 条，识别 {topic_count} 个主题，仅输出基线统计与快照，不输出涨跌结论。"
                    )
                return (
                    f"{prefix}首次生成监控基线快照：本期有效样本 {current_samples} 条，"
                    f"识别 {topic_count} 个主题；尚无上期成功快照，不输出涨跌结论。"
                )
            if current_insufficient or previous_insufficient:
                return (
                    f"两期样本未同时达到最低样本数要求（当前期 {current_samples} 条，"
                    f"上期 {previous_samples} 条），本期仅输出基础统计与缺失说明，不输出涨跌结论。"
                )
            return (
                f"缺少可对比的上期有效快照，本期有效样本 {current_samples} 条，"
                f"识别 {topic_count} 个主题，仅输出基础统计，不输出涨跌结论。"
            )
        parts: list[str] = []
        if new_count:
            parts.append(f"新增主题 {new_count} 个")
        if disappeared_count:
            parts.append(f"消失主题 {disappeared_count} 个")
        if rising_count:
            parts.append(f"上升主题 {rising_count} 个")
        if falling_count:
            parts.append(f"下降主题 {falling_count} 个")
        if rising_negative_count:
            parts.append(f"负面上升主题 {rising_negative_count} 个")
        if platform_change_count:
            parts.append(f"平台变化 {platform_change_count} 项")
        change_text = "、".join(parts) if parts else "未发现主题新增、负面上升或平台变化"
        return (
            f"本期有效样本 {current_samples} 条（上期 {previous_samples} 条），识别 {topic_count} 个主题；"
            f"{change_text}。"
        )

    @staticmethod
    def _summary_text(
        *,
        comparable: bool,
        baseline: bool,
        baseline_reason: str,
        current_insufficient: bool,
        previous_insufficient: bool,
        current_samples: int,
        previous_samples: int,
        topic_count: int,
        new_count: int,
        disappeared_count: int,
        rising_count: int,
        falling_count: int,
        rising_negative_count: int,
        platform_change_count: int,
        missing_platform_labels: list[str],
        missing_thresholds: list[dict[str, Any]],
    ) -> str:
        base = MonitoringStrategy._overview_summary(
            comparable=comparable,
            baseline=baseline,
            baseline_reason=baseline_reason,
            current_insufficient=current_insufficient,
            previous_insufficient=previous_insufficient,
            current_samples=current_samples,
            previous_samples=previous_samples,
            topic_count=topic_count,
            new_count=new_count,
            disappeared_count=disappeared_count,
            rising_count=rising_count,
            falling_count=falling_count,
            rising_negative_count=rising_negative_count,
            platform_change_count=platform_change_count,
        )
        extras: list[str] = []
        if missing_platform_labels:
            extras.append(f"当前未覆盖平台：{'、'.join(missing_platform_labels)}（未覆盖不代表没有讨论）。")
        if not comparable and missing_thresholds:
            first = str(missing_thresholds[0].get("message") or "")
            if first:
                extras.append(first + "。")
        extras.append(DISCLAIMER)
        return base + "".join(extras)

    @staticmethod
    def _build_limitations(
        *,
        missing_thresholds: list[dict[str, Any]],
        comparable: bool,
        baseline: bool,
        baseline_reason: str,
        current_insufficient: bool,
        previous_insufficient: bool,
        missing_platform_labels: list[str],
        invalid_evidence_count: int,
        evidence_all_invalid: bool,
        fallback_used: bool,
        llm_degraded: bool,
        failed_chunks: int,
        last_error: str,
    ) -> list[str]:
        limits: list[str] = []
        for item in missing_thresholds or []:
            message = str(item.get("message") or "")
            if message:
                limits.append(message)
        if not comparable:
            if baseline:
                limits.append(
                    "缺少可对比的上期成功快照，本次仅输出基线统计与主题快照，不输出上升或下降结论。"
                )
            elif current_insufficient or previous_insufficient:
                limits.append("两期样本量未同时达到最低样本数要求，不输出上升或下降结论，仅作基础统计参考。")
            else:
                limits.append("缺少可对比的上期快照，不输出上升或下降结论。")
        if baseline_reason in ("missing_report", "corrupt_report", "missing_snapshot"):
            limits.append("上期报告缺失、损坏或缺少快照数据，无法恢复对比期。")
        if missing_platform_labels:
            limits.append(
                f"当前样本未覆盖平台：{'、'.join(missing_platform_labels)}；缺失平台不代表没有讨论。"
            )
        if evidence_all_invalid:
            limits.append("模型抽取的主题条目均未通过证据校验，已全部剔除，本次未形成主题快照。")
        if invalid_evidence_count:
            limits.append(
                f"已剔除无效或无法回溯原文的证据 {invalid_evidence_count} 条，相关条目不纳入变化结论。"
            )
        if fallback_used:
            reason = f"（{last_error}）" if last_error else ""
            limits.append(
                f"模型不可用或输出不可用，本次采用规则降级抽取主题{reason}，仅作观察参考，"
                "建议配置模型后重新分析。"
            )
        elif llm_degraded:
            detail = f"：{last_error}" if last_error else ""
            limits.append(
                f"部分语料块抽取失败或输出不合法（共 {failed_chunks} 块）{detail}，"
                "主题快照完整性可能受影响。"
            )
        limits.append(DISCLAIMER)
        limits.append("缺历史快照或任一期样本不足时只输出基础统计和缺失说明，不输出涨跌结论。")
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
                change_label = str(payload.get("change_label") or "")
                topic = str(payload.get("topic") or "")
                for ev in item.evidence:
                    if change_label:
                        add(ev, "change_type", change_label)
                    if topic:
                        add(ev, "topic", topic)
                    add(ev, "platform", platform_label(_platform_of(ev.platform)))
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
                raise AnalysisFailed("未找到可用的舆情监控分析结果，请先完成分析")
            sections_rows = [row for row in rows if row.get("section_key") != "meta"]
            existing_doc: dict[str, Any] = {}
            existing_report = ctx.repo.get_report(ctx.task_id)
            if existing_report is not None:
                try:
                    loaded = json.loads(existing_report.get("json") or "{}")
                    if isinstance(loaded, dict):
                        existing_doc = loaded
                except (TypeError, ValueError):
                    existing_doc = {}
            existing_metrics: dict[str, Any] = {}
            existing_limitations: list[Any] = []
            if str(existing_doc.get("template_id") or "") == self.definition.template_id:
                payload = existing_doc.get("template_payload")
                if isinstance(payload, dict):
                    if isinstance(payload.get("metrics"), dict):
                        existing_metrics = dict(payload.get("metrics") or {})
                    if isinstance(payload.get("limitations"), list):
                        existing_limitations = list(payload.get("limitations") or [])
                if not existing_limitations and isinstance(existing_doc.get("limitations"), list):
                    existing_limitations = list(existing_doc.get("limitations") or [])
            result = result_from_findings(
                sections_rows,
                template_id=self.definition.template_id,
                version=self.definition.version,
                section_order=self.section_order,
                summary=str(existing_doc.get("summary") or ""),
                metrics=existing_metrics,
                limitations=existing_limitations,
            )
            if not result.metrics:
                result = result.model_copy(
                    update={
                        "metrics": {
                            "threshold_met": True,
                            "llm_degraded": bool(ctx.task.get("llm_degraded")),
                            "comparable": False,
                            "baseline": True,
                            "snapshot": {},
                        }
                    }
                )
            if not result.summary:
                result = result.model_copy(
                    update={
                        "summary": "以下为舆情监控主题快照与变化观察结果，仅反映同一订阅规则样本频次变化。"
                    }
                )
            if not result.limitations:
                result = result.model_copy(update={"limitations": [DISCLAIMER]})
            findings = findings_from_template_result(result)
        ctx.orchestrator._emit(
            ctx.task_id, ctx.progress, "report", "生成舆情监控主题快照与变化对比报告", 94
        )
        return await build_template_report_result(
            ctx,
            result=result,
            findings=findings,
            tags=tags,
            extra_log={
                "topics": len((result.metrics or {}).get("snapshot", {}).get("topics") or []),
                "comparable": bool((result.metrics or {}).get("comparable")),
            },
        )


__all__ = [
    "MonitoringStrategy",
    "MonitoringExtractionResult",
    "CHANGE_TYPE_LABELS",
    "DISCLAIMER",
    "TOPIC_RULES",
]
