"""模板公共支撑工具：证据校验、频次合并、平台分布、确定性排序与门槛判定。

供 pain_point、pitfall、buying_compare 等模板策略复用；所有数值与排序都在 Python 中
确定性计算，不依赖 LLM 输出。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..models import (
    Comment,
    Evidence,
    Note,
    TemplateItem,
    TemplateResult,
    TemplateSection,
)
from .corpus import normalize_for_match


def normalize_merge_key(text: str) -> str:
    """合并同类项使用的归一化键：全半角统一、去空白、忽略大小写。"""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"\s+", "", normalized).casefold()


def _field_value(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _as_mapping(item: Any) -> dict[str, Any]:
    if hasattr(item, "model_dump"):
        return item.model_dump(mode="json")
    if isinstance(item, dict):
        return dict(item)
    raise TypeError(f"无法序列化的条目类型：{type(item).__name__}")


# ---------- 证据索引与校验 ----------

@dataclass
class EvidenceIndex:
    """任务语料的证据索引：key 为 (内容类型, 平台, 原文 ID)，value 为可匹配文本。"""

    entries: dict[tuple[str, str, str], str] = field(default_factory=dict)

    @classmethod
    def from_corpus(
        cls,
        notes: Sequence[Note],
        comments: Sequence[Comment],
        *,
        include_noise: bool = False,
    ) -> "EvidenceIndex":
        entries: dict[tuple[str, str, str], str] = {}
        for note in notes:
            platform = (note.platform or "xiaohongshu").strip().lower()
            parts = [note.title or "", note.content or ""]
            if note.transcript:
                parts.append(note.transcript)
            entries[("note", platform, note.note_id)] = "\n".join(parts).strip()
        for comment in comments:
            if comment.is_noise and not include_noise:
                continue
            platform = (comment.platform or "xiaohongshu").strip().lower()
            entries[("comment", platform, comment.comment_id)] = (comment.content or "").strip()
        return cls(entries=entries)

    @classmethod
    def from_lookup(cls, lookup: Mapping[tuple[str, str, str], str]) -> "EvidenceIndex":
        if isinstance(lookup, EvidenceIndex):
            return lookup
        return cls(entries=dict(lookup))

    @property
    def platforms(self) -> set[str]:
        return {key[1] for key in self.entries}

    def source_text(self, item_type: str, platform: str, item_id: str) -> str | None:
        return self.entries.get((item_type.strip().lower(), platform.strip().lower(), item_id))


@dataclass
class EvidenceValidationResult:
    kept: list[Evidence] = field(default_factory=list)
    invalid: list[dict[str, Any]] = field(default_factory=list)
    duplicates: int = 0
    total: int = 0

    @property
    def invalid_count(self) -> int:
        return len(self.invalid)


def _evidence_fields(raw: Any) -> tuple[str, str, str, str] | None:
    if isinstance(raw, Evidence):
        return raw.type, raw.platform, raw.id, raw.quote
    if isinstance(raw, dict):
        return (
            str(raw.get("type") or ""),
            str(raw.get("platform") or ""),
            str(raw.get("id") or ""),
            str(raw.get("quote") or ""),
        )
    item_type = getattr(raw, "type", None)
    if item_type is None:
        return None
    return (
        str(item_type or ""),
        str(getattr(raw, "platform", "") or ""),
        str(getattr(raw, "id", "") or ""),
        str(getattr(raw, "quote", "") or ""),
    )


def validate_evidence(
    evidence: Sequence[Any] | None,
    index: EvidenceIndex | Mapping[tuple[str, str, str], str],
    *,
    allowed_types: Sequence[str] = ("note", "comment"),
    min_quote_len: int = 2,
    max_quote_len: int = 200,
) -> EvidenceValidationResult:
    """逐条校验证据的平台、类型、原文 ID 存在性与引文匹配，并剔除无效与重复证据。

    校验规则：
    - 平台与内容类型必须在允许范围内，且 (类型, 平台, ID) 必须在语料中存在；
    - 引文去掉空白、统一全半角与大小写后必须是原文的连续子串；
    - 同一 (类型, 平台, ID, 归一化引文) 重复时只保留第一条并计入 duplicates。
    """
    resolved = EvidenceIndex.from_lookup(index)
    result = EvidenceValidationResult()
    raw_items = list(evidence or [])
    result.total = len(raw_items)
    seen: set[tuple[str, str, str, str]] = set()
    allowed = {str(item).strip().lower() for item in allowed_types}
    for raw in raw_items:
        fields = _evidence_fields(raw)
        if fields is None:
            result.invalid.append({"reason": "invalid_shape", "evidence": raw})
            continue
        item_type, platform, item_id, quote = fields
        item_type = item_type.strip().lower()
        platform = platform.strip().lower()
        item_id = item_id.strip()
        quote = quote.strip()
        payload = {"type": item_type, "platform": platform, "id": item_id, "quote": quote[:120]}
        if item_type not in allowed:
            result.invalid.append({"reason": "invalid_type", "evidence": payload})
            continue
        if not platform:
            result.invalid.append({"reason": "platform_missing", "evidence": payload})
            continue
        if not item_id:
            result.invalid.append({"reason": "id_missing", "evidence": payload})
            continue
        source_text = resolved.source_text(item_type, platform, item_id)
        if source_text is None:
            same_id_platforms = {
                key[1]
                for key in resolved.entries
                if key[0] == item_type and key[2] == item_id
            }
            reason = "platform_mismatch" if same_id_platforms else "id_not_found"
            result.invalid.append({"reason": reason, "evidence": payload})
            continue
        normalized_quote = normalize_for_match(quote)
        if len(normalized_quote) < min_quote_len:
            result.invalid.append({"reason": "quote_too_short", "evidence": payload})
            continue
        if normalized_quote not in normalize_for_match(source_text):
            result.invalid.append({"reason": "quote_mismatch", "evidence": payload})
            continue
        dedupe_key = (item_type, platform, item_id, normalized_quote)
        if dedupe_key in seen:
            result.duplicates += 1
            continue
        seen.add(dedupe_key)
        result.kept.append(
            Evidence(
                type=item_type,
                id=item_id,
                quote=quote[:max_quote_len],
                platform=platform,
            )
        )
    return result


def validate_template_items(
    items: Sequence[Any],
    index: EvidenceIndex | Mapping[tuple[str, str, str], str],
    *,
    min_evidence: int = 1,
) -> "ItemValidationResult":
    """校验一组模板条目的证据；证据数低于 min_evidence 的条目不进入主结果。"""
    stats = EvidenceStats()
    kept_items: list[dict[str, Any]] = []
    for raw in items:
        data = _as_mapping(raw)
        validation = validate_evidence(data.get("evidence") or [], index)
        stats.total += validation.total
        stats.valid += len(validation.kept)
        stats.invalid += validation.invalid_count
        stats.duplicates += validation.duplicates
        data["evidence"] = [item.model_dump(mode="json") for item in validation.kept]
        if len(validation.kept) < min_evidence:
            stats.dropped_items += 1
            continue
        kept_items.append(data)
    return ItemValidationResult(items=kept_items, stats=stats)


@dataclass
class EvidenceStats:
    total: int = 0
    valid: int = 0
    invalid: int = 0
    duplicates: int = 0
    dropped_items: int = 0

    @property
    def invalid_evidence_count(self) -> int:
        return self.invalid

    def merge(self, other: "EvidenceStats") -> "EvidenceStats":
        self.total += other.total
        self.valid += other.valid
        self.invalid += other.invalid
        self.duplicates += other.duplicates
        self.dropped_items += other.dropped_items
        return self


@dataclass
class ItemValidationResult:
    items: list[dict[str, Any]]
    stats: EvidenceStats


def validate_template_result_evidence(
    result: TemplateResult,
    index: EvidenceIndex | Mapping[tuple[str, str, str], str],
    *,
    min_evidence_per_item: int = 1,
) -> tuple[TemplateResult, EvidenceStats]:
    """对 TemplateResult 的所有 section 条目做证据校验，并写入 invalid_evidence_count。"""
    stats = EvidenceStats()
    sections: list[TemplateSection] = []
    for section in result.sections:
        raw_items = [item.model_dump(mode="json") for item in section.items]
        validated = validate_template_items(
            raw_items, index, min_evidence=min_evidence_per_item
        )
        stats.merge(validated.stats)
        sections.append(
            TemplateSection(
                key=section.key,
                title=section.title,
                items=[TemplateItem.model_validate(item) for item in validated.items],
            )
        )
    metrics = dict(result.metrics)
    metrics["invalid_evidence_count"] = stats.invalid
    metrics["dropped_items"] = stats.dropped_items
    updated = result.model_copy(update={"sections": sections, "metrics": metrics})
    return updated, stats


# ---------- 频次合并与确定性排序 ----------

def count_independent_evidence(evidence: Sequence[Any]) -> int:
    """独立证据数：按 (类型, 平台, 原文 ID) 去重后的来源数量。"""
    sources: set[tuple[str, str, str]] = set()
    for raw in evidence or []:
        item_type = str(_field_value(raw, "type", "") or "").strip().lower()
        platform = str(_field_value(raw, "platform", "") or "xiaohongshu").strip().lower()
        item_id = str(_field_value(raw, "id", "") or "").strip()
        if item_type and item_id:
            sources.add((item_type, platform, item_id))
    return len(sources)


def platform_distribution(
    evidence: Sequence[Any], *, unique_sources: bool = True
) -> dict[str, int]:
    """按证据平台统计分布；默认按独立来源计数，避免同一原文重复引用放大占比。"""
    counts: dict[str, int] = {}
    seen_sources: set[tuple[str, str, str]] = set()
    for raw in evidence or []:
        platform = str(_field_value(raw, "platform", "") or "xiaohongshu").strip().lower()
        if unique_sources:
            item_type = str(_field_value(raw, "type", "") or "").strip().lower()
            item_id = str(_field_value(raw, "id", "") or "").strip()
            key = (platform, item_type, item_id)
            if key in seen_sources:
                continue
            seen_sources.add(key)
        counts[platform] = counts.get(platform, 0) + 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


def platform_coverage(distribution: Mapping[str, int], total_platforms: int) -> float:
    if total_platforms <= 0:
        return 0.0
    covered = len([platform for platform, count in distribution.items() if int(count or 0) > 0])
    return round(min(1.0, covered / total_platforms), 4)


@dataclass
class MergedGroup:
    key: str
    label: str
    entries: list[Any] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.entries)


def merge_entries(
    entries: Iterable[Any],
    *,
    key_fn: Callable[[Any], str],
    label_fn: Callable[[Any], str] | None = None,
    aliases: Mapping[str, str] | None = None,
    normalizer: Callable[[str], str] = normalize_merge_key,
    sort: bool = True,
) -> list[MergedGroup]:
    """把同类表达按归一化键合并；aliases 的键值都会经过 normalizer 归一化。"""
    normalized_aliases: dict[str, str] = {}
    if aliases:
        normalized_aliases = {
            normalizer(key): normalizer(value) for key, value in aliases.items()
        }
    groups: dict[str, MergedGroup] = {}
    order: dict[str, int] = {}
    for index, entry in enumerate(entries):
        raw_label = label_fn(entry) if label_fn is not None else str(entry)
        label = str(raw_label or "").strip()
        raw_key = key_fn(entry) if key_fn is not None else label
        key = normalizer(str(raw_key or label))
        key = normalized_aliases.get(key, key)
        if not key:
            continue
        group = groups.get(key)
        if group is None:
            group = MergedGroup(key=key, label=label or key)
            groups[key] = group
            order[key] = index
        group.entries.append(entry)
    result = list(groups.values())
    if sort:
        result.sort(key=lambda group: (-group.count, order[group.key], group.label))
    return result


def merge_frequency(
    labels: Sequence[str],
    *,
    aliases: Mapping[str, str] | None = None,
    normalizer: Callable[[str], str] = normalize_merge_key,
) -> list[dict[str, Any]]:
    """按归一化键合并标签并统计频次，返回按频次降序、首次出现顺序排列的列表。"""
    groups = merge_entries(
        labels,
        key_fn=lambda item: str(item),
        label_fn=lambda item: str(item),
        aliases=aliases,
        normalizer=normalizer,
    )
    return [
        {"label": group.label, "key": group.key, "count": group.count}
        for group in groups
    ]


def rank_items(
    items: Iterable[Any],
    *,
    score_key: str = "score",
    frequency_key: str = "frequency",
    title_key: str = "title",
    limit: int | None = None,
    tie_break_fn: Callable[[Any], Any] | None = None,
) -> list[Any]:
    """确定性排序：分数降序、频次降序、标题升序（忽略大小写），最后保留原顺序。"""
    indexed = list(enumerate(items))

    def sort_key(pair: tuple[int, Any]) -> tuple[Any, ...]:
        index, item = pair
        score = _field_value(item, score_key, 0.0) or 0.0
        frequency = _field_value(item, frequency_key, 0) or 0
        title = str(_field_value(item, title_key, "") or "").casefold()
        try:
            score_value = -float(score)
        except (TypeError, ValueError):
            score_value = 0.0
        try:
            frequency_value = -int(frequency)
        except (TypeError, ValueError):
            frequency_value = 0
        extra = tie_break_fn(item) if tie_break_fn is not None else ()
        return (score_value, frequency_value, title, extra, index)

    ordered = [item for _, item in sorted(indexed, key=sort_key)]
    return ordered[:limit] if limit is not None else ordered


def weighted_score(values: Mapping[str, float], weights: Mapping[str, float]) -> float:
    """按权重计算 0–100 综合分；只统计同时给出值与权重的维度。"""
    keys = [key for key in weights if key in values]
    if not keys:
        return 0.0
    total_weight = sum(float(weights[key]) for key in keys)
    if total_weight <= 0:
        return 0.0
    total = sum(float(values[key]) * float(weights[key]) for key in keys)
    return round(total / total_weight, 1)


# ---------- 样本门槛判定 ----------

THRESHOLD_LABELS = {
    "notes": "有效笔记数",
    "comments": "有效评论数",
    "quality_score": "样本质量分",
    "evidence": "有效证据数",
    "object_notes": "对比对象匹配笔记数",
    "object_comments": "对比对象匹配评论数",
    "objects_per_dimension": "对比维度覆盖对象数",
    "samples": "每期有效样本数",
    "min_samples": "每期有效样本数",
}


@dataclass
class ThresholdCheck:
    met: bool
    missing: list[dict[str, Any]] = field(default_factory=list)

    @property
    def reasons(self) -> list[str]:
        return [str(item["message"]) for item in self.missing]


def check_thresholds(
    thresholds: Mapping[str, Any], metrics: Mapping[str, Any]
) -> ThresholdCheck:
    """按 thresholds 中的 min_<指标> 与 metrics 比较；单条证据门槛不在此判定。"""
    missing: list[dict[str, Any]] = []
    for key, required in (thresholds or {}).items():
        key_text = str(key)
        if not key_text.startswith("min_"):
            continue
        metric_key = key_text[4:]
        if metric_key == "evidence_per_item":
            continue
        if metric_key not in metrics:
            continue
        actual = metrics.get(metric_key)
        try:
            required_value = float(required)
            actual_value = float(actual if actual is not None else 0)
        except (TypeError, ValueError):
            continue
        if actual_value < required_value:
            label = THRESHOLD_LABELS.get(metric_key, metric_key)
            actual_display: Any = actual if actual is not None else 0
            if isinstance(required, float) and required.is_integer():
                required_display: Any = int(required)
            else:
                required_display = required
            missing.append(
                {
                    "key": metric_key,
                    "label": label,
                    "required": required_display,
                    "actual": actual_display,
                    "message": f"{label}未达门槛：当前 {actual_display}，要求至少 {required_display}",
                }
            )
    return ThresholdCheck(met=not missing, missing=missing)
