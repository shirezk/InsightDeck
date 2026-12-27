"""内置模板：选购对比（buying_compare）定义；抽取与聚合策略在后续任务实现。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

BUYING_COMPARE_DEFINITION = TemplateDefinition(
    template_id="buying_compare",
    version="1.0",
    name="选购对比报告",
    description="按维度对比多个候选对象，整理优缺点、适用场景与购前问题",
    priority="P0",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="targets",
                label="对比对象",
                type="string_list",
                required=True,
                min_items=2,
                max_items=5,
                max_length=40,
                unique=True,
                placeholder="填写 2–5 个不重复的产品、型号或品牌",
                help="必填，2–5 个不重复对象",
            ),
            TemplateFieldSpec(
                name="scenario",
                label="使用场景",
                type="string_list",
                required=False,
                default=[],
                max_items=3,
                max_length=30,
                unique=True,
                placeholder="例如：小户型、差旅、游戏",
                help="可选，最多 3 个",
            ),
            TemplateFieldSpec(
                name="budget_min",
                label="预算下限",
                type="number",
                required=False,
                min=0,
                max=100000000,
                placeholder="可选，仅用于分档展示",
            ),
            TemplateFieldSpec(
                name="budget_max",
                label="预算上限",
                type="number",
                required=False,
                min=0,
                max=100000000,
                placeholder="可选，仅用于分档展示",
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
        "min_comments": 10,
        "min_evidence_per_item": 2,
        "min_object_notes": 3,
        "min_object_comments": 10,
        "min_objects_per_dimension": 2,
    },
    result_label="对比维度",
    supports_demo=False,
    prompt_version="buying_compare-2026.12-v1",
    output_schema_version="1.0",
    sort_order=2,
)
