"""内置模板：好物与礼物推荐（recommendation）定义。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

RECOMMENDATION_DEFINITION = TemplateDefinition(
    template_id="recommendation",
    version="1.0",
    name="好物与礼物推荐",
    description=(
        "适用于“圣诞礼物/生日礼物/送女生/送男友/预算内好物”等推荐场景，"
        "也适用于普通好物清单；按公开样本整理推荐清单、适合对象、预算分档、推荐亮点与避坑提醒"
    ),
    priority="P1",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="recipients",
                label="适合对象",
                type="string_list",
                required=False,
                default=[],
                max_items=5,
                max_length=30,
                unique=True,
                placeholder="例如：送女生、送男友、送闺蜜、送父母",
                help="可选，最多 5 个不重复对象，单个不超过 30 字；用于按对象筛选与优先展示",
            ),
            TemplateFieldSpec(
                name="occasion",
                label="场景或节日",
                type="string",
                required=False,
                max_length=30,
                placeholder="例如：圣诞节、生日、毕业礼物",
                help="可选，最多 30 字；用于按场景/节日筛选与优先展示",
            ),
            TemplateFieldSpec(
                name="budget_min",
                label="预算下限（元）",
                type="number",
                required=False,
                min=0,
                max=10000000,
                placeholder="可选，例如 100",
                help="可选，0–10000000 元；仅用于预算分档与匹配度，不换算币种",
            ),
            TemplateFieldSpec(
                name="budget_max",
                label="预算上限（元）",
                type="number",
                required=False,
                min=0,
                max=10000000,
                placeholder="可选，例如 500",
                help="可选，0–10000000 元；不能小于预算下限",
            ),
            TemplateFieldSpec(
                name="preferences",
                label="偏好",
                type="string_list",
                required=False,
                default=[],
                max_items=8,
                max_length=20,
                unique=True,
                placeholder="例如：实用、平价、小众、仪式感",
                help="可选，最多 8 个不重复偏好，单个不超过 20 字；用于推荐匹配度排序",
            ),
        ],
        rules=[
            {
                "type": "min_le_max",
                "min_field": "budget_min",
                "max_field": "budget_max",
                "code": "out_of_range",
                "message": "预算下限不能大于预算上限",
            }
        ],
    ),
    thresholds={
        "min_notes": 10,
        "min_comments": 15,
        "min_evidence_per_item": 2,
        "weight_frequency": 0.20,
        "weight_evidence": 0.15,
        "weight_positive": 0.10,
        "weight_platform": 0.10,
        "weight_match": 0.25,
        "weight_budget": 0.20,
    },
    result_label="推荐好物",
    supports_demo=False,
    prompt_version="recommendation-2026.12-v1",
    output_schema_version="1.0",
    sort_order=10,
)
