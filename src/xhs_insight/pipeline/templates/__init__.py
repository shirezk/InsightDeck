"""模板策略注册与分派：内置 pain_point、pitfall、buying_compare、reputation、faq、persona_journey、content_insight、recommendation、voc、category_landscape、monitoring。"""

from __future__ import annotations

from typing import Callable

from ...analysis_templates.definition import TemplateDefinition
from .base import (
    TemplateReportResult,
    TemplateRunContext,
    TemplateStrategy,
    TemplateStrategyError,
    TemplateStrategyNotImplemented,
)
from .buying_compare import BuyingCompareStrategy
from .category_landscape import CategoryLandscapeStrategy
from .company_reputation import CompanyReputationStrategy
from .content_insight import ContentInsightStrategy
from .faq import FaqStrategy
from .monitoring import MonitoringStrategy
from .pain_point import PainPointStrategy
from .persona_journey import PersonaJourneyStrategy
from .pitfall import PitfallStrategy
from .recommendation import RecommendationStrategy
from .reputation import ReputationStrategy
from .voc import VocStrategy

StrategyFactory = Callable[[TemplateDefinition], TemplateStrategy]

_STRATEGY_FACTORIES: dict[str, StrategyFactory] = {
    PainPointStrategy.template_id: PainPointStrategy,
    PitfallStrategy.template_id: PitfallStrategy,
    BuyingCompareStrategy.template_id: BuyingCompareStrategy,
    ReputationStrategy.template_id: ReputationStrategy,
    CompanyReputationStrategy.template_id: CompanyReputationStrategy,
    FaqStrategy.template_id: FaqStrategy,
    PersonaJourneyStrategy.template_id: PersonaJourneyStrategy,
    ContentInsightStrategy.template_id: ContentInsightStrategy,
    RecommendationStrategy.template_id: RecommendationStrategy,
    VocStrategy.template_id: VocStrategy,
    CategoryLandscapeStrategy.template_id: CategoryLandscapeStrategy,
    MonitoringStrategy.template_id: MonitoringStrategy,
}


def register_strategy(template_id: str, factory: StrategyFactory) -> None:
    """注册模板策略（pitfall / buying_compare 等后续模板使用）。"""
    _STRATEGY_FACTORIES[str(template_id)] = factory


def get_strategy(
    template_id: str | None, definition: TemplateDefinition | None = None
) -> TemplateStrategy:
    """按模板标识获取策略实例；未指定时回退 pain_point。"""
    key = str(template_id or "").strip() or "pain_point"
    factory = _STRATEGY_FACTORIES.get(key)
    if factory is None:
        raise TemplateStrategyNotImplemented(key)
    if definition is None:
        from ...analysis_templates import get_registry

        definition = get_registry().require(key)
    return factory(definition)


__all__ = [
    "TemplateRunContext",
    "TemplateReportResult",
    "TemplateStrategy",
    "TemplateStrategyError",
    "TemplateStrategyNotImplemented",
    "PainPointStrategy",
    "PitfallStrategy",
    "BuyingCompareStrategy",
    "ReputationStrategy",
    "CompanyReputationStrategy",
    "FaqStrategy",
    "PersonaJourneyStrategy",
    "ContentInsightStrategy",
    "RecommendationStrategy",
    "VocStrategy",
    "CategoryLandscapeStrategy",
    "MonitoringStrategy",
    "register_strategy",
    "get_strategy",
]
