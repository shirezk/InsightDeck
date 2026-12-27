"""内置模板：品类与竞品格局（category_landscape）定义。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

CATEGORY_LANDSCAPE_DEFINITION = TemplateDefinition(
    template_id="category_landscape",
    version="1.0",
    name="品类与竞品格局",
    description="围绕品类词梳理样本内品牌提及分布、价位带、核心卖点与常见对比组合，仅反映样本内讨论",
    priority="P2",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="category",
                label="品类",
                type="string",
                required=False,
                max_length=40,
                placeholder="例如：人体工学椅",
                help="可选，最多 40 字，留空时使用研究关键词",
            ),
            TemplateFieldSpec(
                name="brands",
                label="关注品牌",
                type="string_list",
                required=False,
                default=[],
                max_items=10,
                max_length=40,
                unique=True,
                placeholder="例如：某品牌A（小A）、某品牌B",
                help="可选，最多 10 个不重复品牌，支持括号内别名写法；留空时从语料抽取高频实体",
            ),
        ]
    ),
    thresholds={
        "min_notes": 20,
        "min_comments": 30,
        "min_evidence_per_item": 2,
    },
    result_label="品牌提及",
    supports_demo=False,
    prompt_version="category_landscape-2026.12-v1",
    output_schema_version="1.0",
    sort_order=8,
)
