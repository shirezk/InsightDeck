"""内置模板：公司口碑与背调报告（company_reputation）定义。

面向面试前/合作前的公司背景了解场景：从公开笔记与评论抽取职场维度口碑，
结合公开工商信息与核验状态生成公司研究报告。
"""

from __future__ import annotations

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema

COMPANY_DIMENSIONS: tuple[str, ...] = (
    "compensation",
    "workload",
    "management",
    "growth",
    "culture",
    "stability",
    "interview",
)

COMPANY_REPUTATION_DEFINITION = TemplateDefinition(
    template_id="company_reputation",
    version="1.0",
    name="公司口碑与背调报告",
    description="汇总公开笔记与评论中的职场口碑，结合公开工商信息，生成面试前公司研究报告",
    priority="P1",
    input_schema=TemplateInputSchema(
        fields=[
            TemplateFieldSpec(
                name="company_name",
                label="公司名称",
                type="string",
                required=True,
                min_length=1,
                max_length=80,
                placeholder="例如：某某科技有限公司",
                help="必填，公司全称或常用名；同名公司建议填写全称，并在下方补充别名/城市/行业线索",
            ),
            TemplateFieldSpec(
                name="company_aliases",
                label="公司别名/产品名",
                type="string_list",
                required=False,
                default=[],
                max_items=8,
                max_length=40,
                unique=True,
                placeholder="例如：某某科技、某某App、XX（英文名）",
                help="可选，最多 8 个；填写简称、品牌/产品名、英文名或曾用名，减少漏采与误采",
            ),
            TemplateFieldSpec(
                name="job_role",
                label="目标岗位/部门",
                type="string",
                required=False,
                default="",
                max_length=40,
                placeholder="例如：产品经理、研发、华东销售",
                help="可选；大公司强烈建议填写，用于区分公司共性与岗位/部门相关评价",
            ),
            TemplateFieldSpec(
                name="focus_dimensions",
                label="关注维度",
                type="string_list",
                required=False,
                default=[],
                max_items=7,
                max_length=24,
                unique=True,
                enum=list(COMPANY_DIMENSIONS),
                placeholder="每行一个，可留空使用全部 7 个维度",
                help="可选，留空使用全部维度；允许值：compensation、workload、management、growth、culture、stability、interview",
            ),
            TemplateFieldSpec(
                name="period",
                label="时间范围说明",
                type="string",
                required=False,
                default="",
                max_length=30,
                placeholder="例如：近 180 天",
                help="可选，仅用于分析说明与报告标注，不强制按发布时间过滤",
            ),
            TemplateFieldSpec(
                name="business_info_mode",
                label="工商信息获取方式",
                type="enum",
                required=False,
                default="web_search",
                enum=["web_search", "manual", "off"],
                options=[
                    {
                        "value": "web_search",
                        "label": "公开网页搜索候选（需核对官方公示）",
                    },
                    {"value": "manual", "label": "手动填写/核验"},
                    {"value": "off", "label": "不查询工商信息"},
                ],
                help="web_search 使用已启用的网页搜索补充查询公开网页候选值，标注为待核验；manual 在任务详情手动填写；off 关闭工商信息层",
            ),
            TemplateFieldSpec(
                name="business_info_confirm",
                label="已知悉网页搜索结果需核对官方公示",
                type="boolean",
                required=False,
                default=True,
                help="勾选表示知悉：网页搜索候选值需在国家企业信用信息公示系统等官方渠道核对后再作判断",
            ),
        ]
    ),
    thresholds={
        "min_notes": 8,
        "min_comments": 10,
        "min_evidence_per_item": 2,
    },
    result_label="口碑与背调发现",
    supports_demo=False,
    prompt_version="company_reputation-2026.12-v1",
    output_schema_version="1.0",
    sort_order=4,
)
