"""内置模板：舆情监控与异动预警（monitoring）定义。"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

MONITORING_DEFINITION = TemplateDefinition(
    template_id="monitoring",
    version="1.0",
    name="舆情监控与异动预警",
    description="按同一订阅规则对比历史成功快照，提示新增主题、负面上升主题与平台分布变化；缺历史或样本不足时只输出基础统计",
    priority="P2",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="compare_mode",
                label="对比方式",
                type="enum",
                required=False,
                default="previous_success",
                enum=["previous_success", "fixed_window"],
                options=[
                    {"value": "previous_success", "label": "上一期成功快照（跳过失败运行）"},
                    {"value": "fixed_window", "label": "固定前 N 次运行快照"},
                ],
                help="可选，默认对比同一规则上一期成功/降级快照；固定窗口按前第 N 次运行快照对比",
            ),
            TemplateFieldSpec(
                name="compare_window",
                label="对比周期",
                type="integer",
                required=False,
                default=1,
                min=1,
                max=30,
                placeholder="1",
                help="可选，1–30，默认 1；表示固定窗口或对比前第 N 个成功快照",
            ),
            TemplateFieldSpec(
                name="min_samples",
                label="每期最低有效样本数",
                type="integer",
                required=False,
                default=10,
                min=0,
                max=200,
                placeholder="10",
                help="可选，0–200，默认 10；当前期或上期有效样本不足时只输出基础统计，不输出涨跌结论",
            ),
            TemplateFieldSpec(
                name="focus",
                label="关注方向",
                type="string",
                required=False,
                max_length=40,
                placeholder="例如：售后、质量、价格",
                help="可选，最多 40 字，仅用于限定监控主题语境与报告标注",
            ),
        ]
    ),
    thresholds={
        "min_samples": 10,
        "min_evidence_per_item": 1,
    },
    result_label="变化主题",
    supports_demo=False,
    prompt_version="monitoring-2026.12-v1",
    output_schema_version="1.0",
    sort_order=9,
)
