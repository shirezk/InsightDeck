"""内置模板：痛点与机会（pain_point，沿用现有痛点分析流程）。"""

from __future__ import annotations

from ..llm.prompts import PROMPT_VERSION
from .definition import TemplateDefinition, TemplateInputSchema

PAIN_POINT_DEFINITION = TemplateDefinition(
    template_id="pain_point",
    version="1.0",
    name="痛点与机会报告",
    description="整理公开样本中反复出现的用户痛点、目标人群与机会建议",
    priority="P0",
    input_schema=TemplateInputSchema(fields=[]),
    thresholds={
        "min_notes": 10,
        "min_comments": 100,
        "min_quality_score": 60,
        "min_evidence_per_item": 1,
    },
    result_label="识别痛点",
    supports_demo=True,
    # 与现有痛点流程保持同一提示词版本，兼容历史报告与反馈统计
    prompt_version=PROMPT_VERSION,
    output_schema_version="1.0",
    sort_order=0,
)
