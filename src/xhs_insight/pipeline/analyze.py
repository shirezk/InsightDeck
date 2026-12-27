"""分析流水线：分块 → 抽取 → 证据校验 → 聚类 → 程序打分（PRD 7.4、7.6）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from ..config import Settings
from ..llm.client import BudgetExhausted, LLMClient, LLMOutputError, LLMUnavailableError
from ..llm.prompts import (
    CLUSTER_SCHEMA_SUMMARY,
    EXTRACT_SCHEMA_SUMMARY,
    build_cluster_messages,
    build_extract_messages,
    build_repair_messages,
)
from ..models import (
    ClusterItem,
    ClusterResult,
    CollectRequest,
    Comment,
    CorpusTag,
    Evidence,
    ExtractionResult,
    Note,
    PainPoint,
    TemplateResult,
)
from ..resilience.clock import Clock
from ..storage.repository import Repository
from .corpus import build_corpus, verify_evidence
from .demo_analyzer import DemoRuleClusterer, DemoRuleExtractor

ProgressCallback = Callable[[str, str, int], None]


class AnalysisFailed(Exception):
    """分析阶段失败：由编排器转为统计型兜底报告。"""


@dataclass
class AnalysisOutcome:
    pain_points: list[PainPoint] = field(default_factory=list)
    models_used: list[str] = field(default_factory=list)
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    fallback_used: bool = False
    llm_degraded: bool = False
    truncated: bool = False
    demo_mode: bool = False
    skipped_chunks: int = 0
    notes_used: int = 0
    comments_used: int = 0
    # 通用模板结果：pain_point 继续写旧结果表，其他模板写 findings / tags
    template_result: TemplateResult | None = None
    findings: list[Any] = field(default_factory=list)
    tags: list[CorpusTag] = field(default_factory=list)
    invalid_evidence_count: int = 0


def score_and_rank(
    clusters: list[ClusterItem],
    max_items: int = 8,
    *,
    platform_count: int = 1,
) -> list[PainPoint]:
    """按 PRD 7.6 公式计算频次归一化、强度、解决缺口与机会分并排序。

    多平台任务在原有三项之外增加平台覆盖广度权重（0.12），单平台任务保持原公式。
    """
    platform_count = max(1, int(platform_count))
    prepared: list[dict] = []
    for cluster in clusters:
        dedup_evidence: list[Evidence] = []
        seen: set[tuple[str, str, str]] = set()
        distribution: dict[str, int] = {}
        for ev in cluster.evidence:
            key = (ev.type, ev.platform, ev.id)
            if key in seen:
                continue
            seen.add(key)
            dedup_evidence.append(ev)
            platform = (ev.platform or "xiaohongshu").strip().lower()
            distribution[platform] = distribution.get(platform, 0) + 1
        frequency = len(dedup_evidence)
        if frequency <= 0:
            continue
        intensity = max(1, min(5, int(cluster.intensity)))
        solution_gap = max(1, min(5, int(cluster.solution_gap)))
        prepared.append(
            {
                "cluster": cluster,
                "evidence": dedup_evidence,
                "frequency": frequency,
                "intensity": intensity,
                "solution_gap": solution_gap,
                "platforms": distribution,
            }
        )
    if not prepared:
        return []
    max_frequency = max(item["frequency"] for item in prepared)
    for item in prepared:
        f_score = 100.0 * item["frequency"] / max_frequency if max_frequency else 0.0
        i_score = item["intensity"] / 5.0 * 100.0
        g_score = item["solution_gap"] / 5.0 * 100.0
        if platform_count > 1:
            breadth = min(1.0, len(item["platforms"]) / platform_count)
            item["score"] = round(
                0.36 * f_score + 0.22 * i_score + 0.30 * g_score + 0.12 * breadth * 100.0,
                1,
            )
        else:
            item["score"] = round(0.40 * f_score + 0.25 * i_score + 0.35 * g_score, 1)
    prepared.sort(
        key=lambda item: (
            -item["score"],
            -item["frequency"],
            -item["intensity"],
            -item["solution_gap"],
            item["cluster"].title,
        )
    )
    results: list[PainPoint] = []
    for rank, item in enumerate(prepared[:max_items], start=1):
        cluster: ClusterItem = item["cluster"]
        distribution = item["platforms"]
        if platform_count > 1:
            scope = "consensus" if len(distribution) >= 2 else "platform_specific"
        else:
            scope = "single_platform"
        results.append(
            PainPoint(
                rank=rank,
                title=cluster.title,
                description=cluster.description,
                persona=cluster.persona,
                scenario=cluster.scenario,
                complaint=cluster.complaint,
                current_alternative=cluster.current_alternative,
                willingness_signal=cluster.willingness_signal,
                frequency=item["frequency"],
                intensity=item["intensity"],
                solution_gap=item["solution_gap"],
                opportunity_score=item["score"],
                evidence=item["evidence"][:5],
                platform_distribution=distribution,
                platform_scope=scope,
            )
        )
    return results


class AnalysisPipeline:
    def __init__(self, settings: Settings, repo: Repository, clock: Clock) -> None:
        self.settings = settings
        self.repo = repo
        self.clock = clock

    async def run(
        self,
        *,
        task: dict,
        request: CollectRequest,
        notes: list[Note],
        comments: list[Comment],
        demo_mode: bool,
        progress: ProgressCallback | None = None,
        template_id: str = "pain_point",
        prompt_version: str = "",
        llm_config: Any = None,
    ) -> AnalysisOutcome:
        def emit(stage: str, message: str, percent: int) -> None:
            if progress is not None:
                progress(stage, message, percent)

        cfg = llm_config or self.settings.llm
        corpus = build_corpus(
            notes,
            comments,
            chunk_token_budget=cfg.chunk_token_budget,
            max_chunks=cfg.max_extract_chunks,
            max_note_chars=cfg.max_note_chars,
            max_comments_per_note=cfg.corpus_max_comments_per_note,
        )
        if not corpus.chunks:
            raise AnalysisFailed("没有可用于分析的匿名语料")
        platforms = {
            (note.platform or "xiaohongshu").strip().lower() for note in notes
        } | {
            (comment.platform or "xiaohongshu").strip().lower() for comment in comments
        }
        platform_count = max(1, len(platforms))
        if demo_mode:
            return self._run_demo(request, corpus, emit, platform_count=platform_count)
        return await self._run_llm(
            task,
            request,
            corpus,
            emit,
            platform_count=platform_count,
            template_id=template_id,
            prompt_version=prompt_version,
            llm_config=cfg,
        )

    # ---------- 演示规则分析 ----------

    def _run_demo(
        self,
        request: CollectRequest,
        corpus,
        emit: ProgressCallback,
        *,
        platform_count: int = 1,
    ) -> AnalysisOutcome:
        emit("analyze", f"演示规则抽取：共 {len(corpus.chunks)} 个语料块", 62)
        extractor = DemoRuleExtractor(request.keyword)
        clusterer = DemoRuleClusterer(request.keyword)
        all_items = []
        for chunk in corpus.chunks:
            result = extractor.extract(chunk)
            lookup = chunk.text_lookup
            for item in result.items:
                kept, _, _ = verify_evidence(item.evidence, lookup)
                if not kept:
                    continue
                item.evidence = kept[:4]
                all_items.append(item)
        if not all_items:
            raise AnalysisFailed("样本中未抽取到符合证据规则的痛点")
        emit("analyze", "演示规则聚类与机会打分", 82)
        cluster_result = clusterer.cluster(all_items)
        valid_clusters: list[ClusterItem] = []
        for cluster in cluster_result.clusters:
            kept, _, _ = verify_evidence(cluster.evidence, corpus.text_lookup)
            if not kept:
                continue
            cluster.evidence = kept[:12]
            valid_clusters.append(cluster)
        if not valid_clusters:
            raise AnalysisFailed("聚类结果未通过证据校验")
        pain_points = score_and_rank(valid_clusters, platform_count=platform_count)
        if not pain_points:
            raise AnalysisFailed("样本中未抽取到符合证据规则的痛点")
        emit("analyze", f"完成：{len(pain_points)} 个痛点", 92)
        return AnalysisOutcome(
            pain_points=pain_points,
            models_used=["local-demo-rules"],
            demo_mode=True,
            truncated=corpus.truncated,
            notes_used=corpus.notes_included,
            comments_used=corpus.comments_included,
        )

    # ---------- 真实 LLM 分析 ----------

    @staticmethod
    def _compact_retry_system(stage: str, system: str) -> str:
        if stage == "cluster":
            hint = (
                "\n\n注意：上一次输出因超过长度上限被截断。本次请显著精简输出："
                "聚类数量不超过 8 个；每个聚类只保留必要字段，evidence 最多 3 条最有力的原文引文，"
                "引文必须与输入条目完全一致，确保输出完整闭合 JSON。"
            )
        else:
            hint = (
                "\n\n注意：上一次输出因超过长度上限被截断。本次请显著精简输出："
                "items 最多 5 项；每项只保留必要字段，evidence 最多 1 条最有力的原文引文，"
                "引文必须与文本块完全一致，确保输出完整闭合 JSON。"
            )
        return system + hint

    async def _call_with_repair(
        self,
        client: LLMClient,
        *,
        stage: str,
        system: str,
        user: str,
        model_cls,
        schema_summary: str,
        chunk_index: int | None = None,
    ):
        try:
            return await client.complete_json(
                stage=stage,
                system=system,
                user=user,
                chunk_index=chunk_index,
                schema_validator=model_cls.model_validate,
            )
        except LLMOutputError as exc:
            if exc.truncated:
                # 截断的 JSON 无法靠截取片段修复，直接要求模型用紧凑输出重试一次
                try:
                    return await client.complete_json(
                        stage=stage,
                        system=self._compact_retry_system(stage, system),
                        user=user,
                        chunk_index=chunk_index,
                        schema_validator=model_cls.model_validate,
                    )
                except LLMOutputError as retry_exc:
                    exc = retry_exc
            repair_system, repair_user = build_repair_messages(
                exc.message, exc.raw_text, schema_summary
            )
            repaired = await client.complete_json(
                stage="repair",
                system=repair_system,
                user=repair_user,
                chunk_index=chunk_index,
                schema_validator=model_cls.model_validate,
            )
            # 抽取因 max_tokens 截断时，修复阶段若只返回空 items 不能当成“有效抽取”
            if (
                stage == "extract"
                and exc.truncated
                and hasattr(repaired, "items")
                and not repaired.items
            ):
                raise LLMOutputError(
                    "抽取输出被截断且修复结果为空（需增大 stage_max_tokens.extract 或减小 chunk_token_budget）",
                    raw_text=exc.raw_text,
                    truncated=True,
                )
            return repaired

    async def _run_llm(
        self,
        task: dict,
        request: CollectRequest,
        corpus,
        emit: ProgressCallback,
        *,
        platform_count: int = 1,
        template_id: str = "pain_point",
        prompt_version: str = "",
        llm_config: Any = None,
    ) -> AnalysisOutcome:
        cfg = llm_config or self.settings.llm
        client = LLMClient(
            task_id=task["id"],
            cfg=cfg,
            repo=self.repo,
            clock=self.clock,
            template_id=template_id,
            prompt_version=prompt_version,
        )
        total_chunks = len(corpus.chunks)
        kept_items = []
        failed_chunks = 0
        budget_truncated = False
        llm_degraded = False
        quote_total = 0
        quote_kept = 0
        last_error = ""
        try:
            for index, chunk in enumerate(corpus.chunks, start=1):
                emit(
                    "analyze",
                    f"痛点抽取：第 {index}/{total_chunks} 块",
                    60 + int(20 * (index - 1) / max(1, total_chunks)),
                )
                system, user = build_extract_messages(
                    request.keyword, chunk.chunk_id, chunk.text
                )
                try:
                    parsed: ExtractionResult = await self._call_with_repair(
                        client,
                        stage="extract",
                        system=system,
                        user=user,
                        model_cls=ExtractionResult,
                        schema_summary=EXTRACT_SCHEMA_SUMMARY,
                        chunk_index=index,
                    )
                except LLMOutputError as exc:
                    failed_chunks += 1
                    last_error = f"第 {index} 块输出不合法：{exc.message[:100]}"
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
                    if not kept_items:
                        raise AnalysisFailed(f"LLM 抽取失败：{exc}") from exc
                    break

                lookup = chunk.text_lookup
                for item in parsed.items:
                    kept, total_ev, kept_count = verify_evidence(item.evidence, lookup)
                    quote_total += total_ev
                    quote_kept += kept_count
                    if not kept:
                        continue
                    item.evidence = kept[:4]
                    kept_items.append(item)

            if not kept_items:
                if failed_chunks >= total_chunks:
                    raise AnalysisFailed(last_error or "抽取阶段全部失败")
                raise AnalysisFailed("样本中未抽取到符合证据规则的痛点")

            emit("analyze", f"聚类与强度评分：合并 {len(kept_items)} 条候选痛点", 84)
            items_payload = [
                item.model_dump(mode="json") for item in kept_items[:40]
            ]
            cluster_system, cluster_user = build_cluster_messages(
                request.keyword, json.dumps(items_payload, ensure_ascii=False)
            )
            try:
                cluster_result: ClusterResult = await self._call_with_repair(
                    client,
                    stage="cluster",
                    system=cluster_system,
                    user=cluster_user,
                    model_cls=ClusterResult,
                    schema_summary=CLUSTER_SCHEMA_SUMMARY,
                )
            except (LLMOutputError, BudgetExhausted, LLMUnavailableError) as exc:
                raise AnalysisFailed(f"聚类阶段失败：{str(exc)[:140]}") from exc

            if not cluster_result.clusters:
                raise AnalysisFailed("聚类结果为空（模型未返回任何聚类）")
            valid_clusters: list[ClusterItem] = []
            for cluster in cluster_result.clusters:
                kept, total_ev, kept_count = verify_evidence(
                    cluster.evidence, corpus.text_lookup
                )
                quote_total += total_ev
                quote_kept += kept_count
                if not kept:
                    continue
                cluster.evidence = kept[:20]
                valid_clusters.append(cluster)
            if not valid_clusters:
                raise AnalysisFailed(
                    f"聚类结果未通过证据校验（{len(cluster_result.clusters)} 个聚类的引文均无法匹配原文）"
                )

            retention = (quote_kept / quote_total) if quote_total else 1.0
            if quote_total and retention < cfg.min_evidence_keep_ratio:
                llm_degraded = True
            if failed_chunks > 0 or budget_truncated or client.budget.fallback_used:
                llm_degraded = True

            emit("analyze", "机会打分与排序", 90)
            pain_points = score_and_rank(
                valid_clusters, platform_count=platform_count
            )
            if not pain_points:
                raise AnalysisFailed("样本中未抽取到符合证据规则的痛点")

            return AnalysisOutcome(
                pain_points=pain_points,
                models_used=list(client.budget.models_used),
                calls=client.budget.calls,
                prompt_tokens=client.budget.prompt_tokens,
                completion_tokens=client.budget.completion_tokens,
                fallback_used=client.budget.fallback_used,
                llm_degraded=llm_degraded,
                truncated=corpus.truncated or budget_truncated,
                demo_mode=False,
                skipped_chunks=failed_chunks,
                notes_used=corpus.notes_included,
                comments_used=corpus.comments_included,
            )
        finally:
            await client.aclose()
