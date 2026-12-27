"""内置模板：功能需求与 VOC 报告（voc）定义。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

VOC_DEFINITION = TemplateDefinition(
    template_id="voc",
    version="1.0",
    name="功能需求与 VOC 报告",
    description="提取用户对产品或品类的功能需求、使用障碍、改进建议与抱怨，按必须具备、加分项、小众需求和抱怨分层",
    priority="P2",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="product",
                label="产品名",
                type="string",
                required=False,
                max_length=40,
                placeholder="例如：某型号洗地机",
                help="可选，最多 40 字，仅用于限定需求所属产品与标签",
            ),
            TemplateFieldSpec(
                name="need_topics",
                label="需求主题",
                type="string_list",
                required=False,
                default=[],
                max_items=8,
                max_length=30,
                placeholder="例如：续航、清洁、安装",
                help="可选，最多 8 个、每项最多 30 字，用于归并需求主题与标签",
            ),
        ]
    ),
    thresholds={
        "min_notes": 10,
        "min_comments": 15,
        "min_evidence_per_item": 2,
    },
    result_label="功能需求",
    supports_demo=False,
    prompt_version="voc-2026.12-v1",
    output_schema_version="1.0",
    sort_order=7,
)
