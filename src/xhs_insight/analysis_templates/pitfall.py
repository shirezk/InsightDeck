"""内置模板：避雷与踩坑（pitfall）定义；抽取与聚合策略在后续任务实现。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

PITFALL_DEFINITION = TemplateDefinition(
    template_id="pitfall",
    version="1.0",
    name="避雷与踩坑报告",
    description="整理公开样本中的高频雷点、触发条件与购前确认项",
    priority="P0",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="brands",
                label="品牌或型号",
                type="string_list",
                required=False,
                default=[],
                max_items=8,
                max_length=40,
                unique=True,
                placeholder="例如：某品牌、某型号",
                help="可选，最多 8 个，单个不超过 40 字；未填时由系统从语料提取高频实体",
            ),
            TemplateFieldSpec(
                name="scenario",
                label="关注场景",
                type="string_list",
                required=False,
                default=[],
                max_items=5,
                max_length=30,
                unique=True,
                placeholder="例如：小户型、通勤、送礼",
                help="可选，最多 5 个",
            ),
        ]
    ),
    thresholds={
        "min_notes": 10,
        "min_comments": 10,
        "min_evidence_per_item": 2,
        "weight_frequency": 0.35,
        "weight_severity": 0.30,
        "weight_platform": 0.20,
        "weight_evidence": 0.15,
    },
    result_label="识别雷点",
    supports_demo=False,
    prompt_version="pitfall-2026.12-v1",
    output_schema_version="1.0",
    sort_order=1,
)
