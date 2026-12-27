"""演示模式下的本地规则分析器。

不调用任何 LLM：从合成语料中按关键词词组命中抽取痛点，再聚类并生成机会建议。
报告会明确标注“演示模式”，不代表真实平台调研结论。
"""

from __future__ import annotations

import re
from typing import Any

from ..adapters.fixture import PET_HINTS, _generic_categories, _pet_categories
from ..models import (
    ClusterItem,
    ClusterResult,
    Evidence,
    ExtractedItem,
    ExtractionResult,
    PainPoint,
    ReportWriterOpportunity,
    ReportWriterPainPoint,
    ReportWriterResult,
    Willingness,
)
from .corpus import ChunkEntry, CorpusChunk

SENTENCE_DELIMS = "。！？!?；;\n"


def _extract_quote(text: str, trigger: str, max_len: int = 110) -> str | None:
    """从文本中截取包含触发词的连续片段，保证是原文子串。"""
    idx = text.find(trigger)
    if idx < 0:
        return None
    left = 0
    for i in range(idx - 1, -1, -1):
        if text[i] in SENTENCE_DELIMS:
            left = i + 1
            break
    right = len(text)
    for i in range(idx + len(trigger), len(text)):
        if text[i] in SENTENCE_DELIMS:
            right = i + 1
            break
    candidate = text[left:right].strip()
    if len(candidate) <= max_len and trigger in candidate:
        return candidate
    # 句子过长时围绕触发词截取窗口，仍是连续子串
    start = max(left, idx - 30)
    end = min(right, idx + len(trigger) + max_len - len(trigger) - 20)
    if end - start > max_len:
        end = start + max_len
    candidate = text[start:end].strip()
    if trigger not in candidate:
        candidate = text[idx : idx + min(max_len, len(trigger) + 40)].strip()
    return candidate if candidate and trigger in candidate else None


class DemoRuleExtractor:
    def __init__(self, keyword: str) -> None:
        lowered = keyword.lower()
        is_pet = any(hint in lowered for hint in PET_HINTS)
        self.categories: list[dict[str, Any]] = _pet_categories() if is_pet else _generic_categories()

    def extract(self, chunk: CorpusChunk) -> ExtractionResult:
        items_by_title: dict[str, ExtractedItem] = {}
        for entry in chunk.entries:
            text = entry.text
            for category in self.categories:
                matched = next((t for t in category["triggers"] if t in text), None)
                if not matched:
                    continue
                title = category["title"]
                quote = _extract_quote(text, matched)
                if not quote:
                    continue
                existing = items_by_title.get(title)
                if existing is None:
                    if len(items_by_title) >= 8:
                        continue
                    items_by_title[title] = ExtractedItem(
                        pain_point=title,
                        persona=category["persona"],
                        scenario=category["scenario"],
                        current_alternative=category["alternative"],
                        complaint=category["complaint"],
                        willingness_signal=Willingness(category["willingness"]),
                        evidence=[
                            Evidence(
                                type=entry.type,
                                id=entry.id,
                                quote=quote,
                                platform=entry.platform,
                            )
                        ],
                    )
                elif len(existing.evidence) < 3 and all(
                    ev.id != entry.id or ev.platform != entry.platform
                    for ev in existing.evidence
                ):
                    existing.evidence.append(
                        Evidence(
                            type=entry.type,
                            id=entry.id,
                            quote=quote,
                            platform=entry.platform,
                        )
                    )
        items = list(items_by_title.values())[:8]
        used_ids = {ev.id for item in items for ev in item.evidence}
        unaddressed = [entry.id for entry in chunk.entries if entry.id not in used_ids][:30]
        return ExtractionResult(chunk_id=chunk.chunk_id, items=items, unaddressed_ids=unaddressed)


class DemoRuleClusterer:
    def __init__(self, keyword: str) -> None:
        lowered = keyword.lower()
        is_pet = any(hint in lowered for hint in PET_HINTS)
        categories = _pet_categories() if is_pet else _generic_categories()
        self.categories_by_title = {category["title"]: category for category in categories}

    def cluster(self, items: list[ExtractedItem]) -> ClusterResult:
        groups: dict[str, list[ExtractedItem]] = {}
        for item in items:
            groups.setdefault(item.pain_point.strip(), []).append(item)
        clusters: list[ClusterItem] = []
        for title, group in groups.items():
            category = self.categories_by_title.get(title, {})
            first = group[0]
            evidence: list[Evidence] = []
            seen: set[tuple[str, str, str]] = set()
            for item in group:
                for ev in item.evidence:
                    key = (ev.type, ev.platform, ev.id)
                    if key in seen:
                        continue
                    seen.add(key)
                    evidence.append(ev)
            description = (
                f"{title}：{first.complaint}，用户目前主要依靠{first.current_alternative}。"
                if first.complaint and first.current_alternative
                else title
            )
            clusters.append(
                ClusterItem(
                    title=title,
                    description=description,
                    persona=first.persona,
                    scenario=first.scenario,
                    complaint=first.complaint,
                    current_alternative=first.current_alternative,
                    willingness_signal=first.willingness_signal,
                    intensity=int(category.get("intensity", 3)),
                    solution_gap=int(category.get("gap", 3)),
                    evidence=evidence[:20],
                )
            )
        return ClusterResult(clusters=clusters[:12])


class DemoRuleWriter:
    """基于规则的报告写作：不使用阿拉伯数字，避免与数字护栏冲突。"""

    def __init__(self, keyword: str) -> None:
        self.keyword = keyword

    def write(self, pain_points: list[PainPoint]) -> ReportWriterResult:
        if not pain_points:
            return ReportWriterResult(summary="", pain_points=[], opportunities=[])
        top_titles = "、".join(f"「{p.title}」" for p in pain_points[:3])
        summary = (
            f"围绕“{self.keyword}”的样本讨论集中在{top_titles}等方向，"
            "抱怨主要来自规则与价格不透明、缺少可靠参考；现有替代方案多靠碰运气或零散经验。"
        )
        kw = self.keyword
        p1 = pain_points[0]
        p2 = pain_points[1] if len(pain_points) > 1 else p1
        p3 = pain_points[2] if len(pain_points) > 2 else p1
        opportunities = [
            ReportWriterOpportunity(
                title=f"《{kw}避坑实操指南》",
                target_persona=p1.persona or "第一次尝试的用户",
                rationale=f"对应机会分靠前的痛点「{p1.title}」，抱怨集中且证据充分。",
                content_angle="按场景逐项列出规则、价格与真实流程，做成可收藏的对照清单",
                pain_ranks=[p1.rank],
            ),
            ReportWriterOpportunity(
                title=f"{kw}方案对比与选择清单",
                target_persona=p2.persona or "正在比较方案的用户",
                rationale=f"承接痛点「{p2.title}」，帮助用户降低选择成本。",
                content_angle="把常见替代方案按价格、门槛与风险做横向对比",
                pain_ranks=[p2.rank],
            ),
            ReportWriterOpportunity(
                title=f"第一次做{kw}前要弄明白的事",
                target_persona=p3.persona or "新手用户",
                rationale=f"围绕痛点「{p3.title}」，覆盖新手最容易被忽略的环节。",
                content_angle="用新手视角讲清流程、材料与常见踩坑点",
                pain_ranks=[p3.rank],
            ),
        ]
        # 合并排名引用，保证 pain_ranks 唯一
        deduped: list[ReportWriterOpportunity] = []
        for opp in opportunities:
            ranks: list[int] = []
            for r in opp.pain_ranks:
                if r not in ranks and any(p.rank == r for p in pain_points):
                    ranks.append(r)
            if not ranks:
                ranks = [p1.rank]
            opp.pain_ranks = ranks
            deduped.append(opp)
        return ReportWriterResult(
            summary=summary,
            pain_points=[],
            opportunities=deduped,
        )
