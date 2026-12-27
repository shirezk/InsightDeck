"""内置模板：内容选题与爆款拆解（content_insight）定义。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

CONTENT_INSIGHT_DEFINITION = TemplateDefinition(
    template_id="content_insight",
    version="1.0",
    name="内容选题与爆款拆解",
    description="拆解样本中高频选题角度、标题模式、内容结构、评论区问题与平台差异，辅助内容选题参考",
    priority="P1",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="content_types",
                label="内容类型",
                type="string_list",
                required=False,
                default=[],
                max_items=4,
                max_length=20,
                placeholder="例如：图文、视频、测评、教程",
                help="可选，最多 4 个、每项最多 20 字，可填图文/视频/测评/教程等，用于标注与匹配样本",
            ),
            TemplateFieldSpec(
                name="focus",
                label="关注方向",
                type="string",
                required=False,
                max_length=40,
                placeholder="例如：新手选购、避坑",
                help="可选，最多 40 字，仅用于限定选题分析语境与报告标注",
            ),
        ]
    ),
    thresholds={
        "min_notes": 10,
        "min_comments": 0,
        "min_evidence_per_item": 2,
    },
    result_label="选题角度",
    supports_demo=False,
    prompt_version="content_insight-2026.12-v1",
    output_schema_version="1.0",
    sort_order=6,
)
