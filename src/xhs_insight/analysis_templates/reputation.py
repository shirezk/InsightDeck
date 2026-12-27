"""内置模板：品牌与单品口碑体检（reputation）定义。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

REPUTATION_DEFINITION = TemplateDefinition(
    template_id="reputation",
    version="1.0",
    name="品牌与单品口碑体检",
    description="围绕品牌或单品汇总公开样本中的正向主题、负向主题、争议点与平台分布",
    priority="P1",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="brands",
                label="品牌或产品名",
                type="string_list",
                required=True,
                min_items=1,
                max_items=8,
                max_length=40,
                unique=True,
                placeholder="例如：某品牌、某型号",
                help="必填，1–8 个不重复的品牌或产品名，支持括号内别名写法",
            ),
            TemplateFieldSpec(
                name="dimensions",
                label="关注维度",
                type="string_list",
                required=False,
                default=[],
                max_items=9,
                max_length=20,
                unique=True,
                placeholder="例如：品质、价格感知、外观",
                help="可选，最多 9 个；填写后会重点核对对应维度是否被样本覆盖",
            ),
            TemplateFieldSpec(
                name="period",
                label="时间范围",
                type="string",
                required=False,
                max_length=30,
                placeholder="例如：近 30 天",
                help="可选，最多 30 字，仅用于分析说明与报告标注",
            ),
        ]
    ),
    thresholds={
        "min_notes": 15,
        "min_comments": 15,
        "min_evidence_per_item": 2,
    },
    result_label="口碑主题",
    supports_demo=False,
    prompt_version="reputation-2026.12-v1",
    output_schema_version="1.0",
    sort_order=3,
)
