"""模板策略接口约定：分析阶段与报告构建阶段由各模板策略实现。

约定：
- `analyze(ctx)` 负责模板抽取、证据校验与确定性聚合，返回 `AnalysisOutcome`：
  旧 pain_point 继续填充 `pain_points`；新模板填充 `findings`（写入 report_findings）、
  `tags`（写入 corpus_tags）与 `template_result`（通用 TemplateResult）。
- `build_report(ctx)` 负责生成通用报告外层与模板内容，返回 `TemplateReportResult`。
  未实现模板策略的新模板在阶段 0 之外逐步接入，未注册时抛出 `TemplateStrategyNotImplemented`。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar

from ...analysis_templates.definition import TemplateDefinition
from ...models import CollectRequest, Comment, Note, ReportDocument, TemplateResult
from ..analyze import AnalysisOutcome

ProgressCallback = Callable[[str, str, int], None]


class TemplateStrategyError(Exception):
    """模板策略不可用或执行失败。"""

    code = "TEMPLATE_STRATEGY_ERROR"


class TemplateStrategyNotImplemented(TemplateStrategyError):
    code = "TEMPLATE_STRATEGY_NOT_IMPLEMENTED"

    def __init__(self, template_id: str) -> None:
        self.template_id = template_id
        super().__init__(f"模板策略尚未实现：{template_id}")


@dataclass
class TemplateRunContext:
    """一次模板分析 / 报告构建所需的上下文与依赖。"""

    orchestrator: Any
    task: dict[str, Any]
    request: CollectRequest
    definition: TemplateDefinition
    params: dict[str, Any] = field(default_factory=dict)
    notes: list[Note] = field(default_factory=list)
    comments: list[Comment] = field(default_factory=list)
    demo_mode: bool = False
    progress: ProgressCallback | None = None

    @property
    def task_id(self) -> str:
        return str(self.task["id"])

    @property
    def settings(self) -> Any:
        orchestrator = self.orchestrator
        llm_override = None
        getter = getattr(orchestrator, "active_llm_config", None)
        if callable(getter):
            llm_override = getter(self.task_id)
        if llm_override is None:
            return orchestrator.settings
        return orchestrator.settings.model_copy(update={"llm": llm_override})

    @property
    def repo(self) -> Any:
        return self.orchestrator.repo

    @property
    def clock(self) -> Any:
        return self.orchestrator.clock

    @property
    def analyzer(self) -> Any:
        return self.orchestrator.analyzer

    @property
    def templates(self) -> Any:
        return self.orchestrator.templates

    def emit(self, stage: str, message: str, percent: int) -> None:
        self.orchestrator._emit(self.task_id, self.progress, stage, message, percent)


@dataclass
class TemplateReportResult:
    """模板报告构建结果：文档、Markdown 以及可选的 findings / tags 写入数据。"""

    doc: ReportDocument
    markdown: str
    template_result: TemplateResult | None = None
    findings: list[Any] | None = None
    tags: list[Any] | None = None
    log_fields: dict[str, Any] = field(default_factory=dict)
    llm_degraded: bool = False
    done_message: str | None = None


class TemplateStrategy(ABC):
    """模板策略基类：不同模板实现自己的抽取 Schema、聚合与报告内容。"""

    template_id: ClassVar[str] = ""

    def __init__(self, definition: TemplateDefinition) -> None:
        self.definition = definition

    @abstractmethod
    async def analyze(self, ctx: TemplateRunContext) -> AnalysisOutcome:
        """执行抽取、证据校验与确定性聚合。"""

    @abstractmethod
    async def build_report(self, ctx: TemplateRunContext) -> TemplateReportResult:
        """基于分析结果构建通用报告外层与模板内容区。"""
