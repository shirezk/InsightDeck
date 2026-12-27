"""pain_point 模板策略：封装现有痛点抽取、聚类、机会评分与报告构建。

保持现有输出字段（pain_points / opportunities）、评分、聚类、降级与旧报告导出行为不变。
"""

from __future__ import annotations

from ...models import (
    ReportStatus,
    TemplateResult,
)
from ..analyze import AnalysisFailed, AnalysisOutcome
from ..report import (
    apply_writer_output,
    build_document,
    build_platform_matrix,
    compose_limitations,
    render_markdown,
)
from .base import TemplateReportResult, TemplateRunContext, TemplateStrategy


class PainPointStrategy(TemplateStrategy):
    template_id = "pain_point"

    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        outcome: AnalysisOutcome = await ctx.analyzer.run(
            task=ctx.task,
            request=ctx.request,
            notes=ctx.notes,
            comments=ctx.comments,
            demo_mode=ctx.demo_mode,
            progress=ctx.emit,
            template_id=self.definition.template_id,
            prompt_version=self.definition.prompt_version,
            llm_config=ctx.settings.llm,
        )
        if outcome.template_result is None:
            outcome.template_result = TemplateResult(
                template_id=self.definition.template_id,
                version=self.definition.version,
                sections=[],
                metrics={
                    "pain_points": len(outcome.pain_points),
                    "invalid_evidence_count": outcome.invalid_evidence_count,
                },
            )
        return outcome

    async def build_report(self, ctx: TemplateRunContext) -> TemplateReportResult:
        orchestrator = ctx.orchestrator
        task_id = ctx.task_id
        request = ctx.request
        pain_points = ctx.repo.list_pain_points(task_id)
        if not pain_points:
            raise AnalysisFailed(
                ctx.task.get("error_summary")
                or "未找到可用的结构化痛点，无法生成完整报告"
            )

        orchestrator._emit(task_id, ctx.progress, "report", "生成报告结构、摘要与机会建议", 94)
        writer_result, writer_failed = await orchestrator._run_writer(
            task_id, request, pain_points
        )
        summary, overrides, opportunities, writer_ok = apply_writer_output(
            writer_result, request.keyword, pain_points
        )
        if overrides:
            pain_points = [
                point.model_copy(
                    update={"description": overrides.get(point.rank, point.description)}
                )
                for point in pain_points
            ]
        if not writer_ok:
            writer_failed = True
        task = ctx.repo.get_task(task_id)
        assert task is not None
        llm_degraded = bool(task.get("llm_degraded")) or writer_failed
        stats = orchestrator._build_stats(task)
        platform_stats = orchestrator._platform_stats_for_task(task_id, request)
        platform_matrix, cross_summary = build_platform_matrix(pain_points, platform_stats)
        limitations = compose_limitations(
            task=task,
            stats=stats,
            demo_mode=request.demo_mode,
            llm_degraded=llm_degraded,
            writer_failed=writer_failed,
            budget_truncated=False,
            failure_reason=None,
            platform_stats=platform_stats,
        )
        llm_info = orchestrator._build_llm_info(
            task_id, demo_mode=request.demo_mode, degraded=llm_degraded
        )
        report_status = ReportStatus.COMPLETE if writer_ok else ReportStatus.PARTIAL
        doc = build_document(
            task=task,
            status=report_status,
            pain_points=pain_points,
            opportunities=opportunities,
            summary=summary,
            stats=stats,
            attempts=ctx.repo.list_attempts(task_id),
            limitations=limitations,
            llm=llm_info,
            generated_at=orchestrator._generated_at(),
            platform_stats=platform_stats,
            platform_matrix=platform_matrix,
            cross_platform_summary=cross_summary,
            prompt_version=self.definition.prompt_version,
            template_id=self.definition.template_id,
            template_name=self.definition.name,
            template_version=self.definition.version,
            template_params=ctx.params,
        )
        try:
            await orchestrator.web_supplement.enrich_pain_point(
                ctx, doc, pain_points, opportunities
            )
        except Exception:  # noqa: BLE001
            pass
        markdown = render_markdown(doc)
        return TemplateReportResult(
            doc=doc,
            markdown=markdown,
            log_fields={"pain_points": len(pain_points)},
            llm_degraded=llm_degraded,
        )
