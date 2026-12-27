"""内置模板：FAQ 与购前问题库（faq）定义。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

FAQ_DEFINITION = TemplateDefinition(
    template_id="faq",
    version="1.0",
    name="FAQ 与购前问题库",
    description="从评论和笔记中的真实提问、疑问与异议中整理高频问题、回答要点与原文证据",
    priority="P1",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="product",
                label="产品名",
                type="string",
                required=False,
                max_length=40,
                placeholder="例如：某型号洗地机",
                help="可选，最多 40 字，仅用于限定问题所属产品与标签",
            ),
            TemplateFieldSpec(
                name="topics",
                label="关注话题",
                type="string_list",
                required=False,
                default=[],
                max_items=8,
                max_length=30,
                unique=True,
                placeholder="例如：尺寸、安装、保修",
                help="可选，最多 8 个，用于标注命中话题",
            ),
        ]
    ),
    thresholds={
        "min_notes": 0,
        "min_comments": 10,
        "min_evidence_per_item": 2,
    },
    result_label="问题条目",
    supports_demo=False,
    prompt_version="faq-2026.12-v1",
    output_schema_version="1.0",
    sort_order=4,
)
