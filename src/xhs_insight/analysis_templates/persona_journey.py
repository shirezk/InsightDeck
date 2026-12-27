"""内置模板：用户画像与购买路径（persona_journey）定义。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

PERSONA_JOURNEY_DEFINITION = TemplateDefinition(
    template_id="persona_journey",
    version="1.0",
    name="用户画像与购买路径",
    description="整理公开样本中的典型使用者、使用场景、购买动机、决策因素、替代方案与主要障碍",
    priority="P1",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="category",
                label="品类",
                type="string",
                required=False,
                max_length=40,
                placeholder="例如：人体工学椅",
                help="可选，最多 40 字，仅用于限定品类语境",
            ),
            TemplateFieldSpec(
                name="scenarios",
                label="关注场景",
                type="string_list",
                required=False,
                default=[],
                max_items=8,
                max_length=30,
                unique=True,
                placeholder="例如：小户型、办公久坐、送礼",
                help="可选，最多 8 个，用于匹配和标注关注场景",
            ),
        ]
    ),
    thresholds={
        "min_notes": 10,
        "min_comments": 0,
        "min_evidence_per_item": 2,
    },
    result_label="人群画像",
    supports_demo=False,
    prompt_version="persona_journey-2026.12-v1",
    output_schema_version="1.0",
    sort_order=5,
)
