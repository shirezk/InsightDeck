"""分析模板注册表、输入参数校验与 GET /api/templates 接口测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.analysis_templates import (
    TemplateDisabledError,
    TemplateNotFoundError,
    TemplateParamsError,
    default_registry,
)
from xhs_insight.analysis_templates.registry import TemplateRegistry
from xhs_insight.models import CollectRequest
from xhs_insight.web.app import create_app


def _error_codes(exc: TemplateParamsError) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for item in exc.errors:
        result.setdefault(str(item["field"]), set()).add(str(item["code"]))
    return result


def test_builtin_templates_registry_and_api(tmp_path: Path) -> None:
    registry = default_registry()
    definitions = registry.list_definitions()
    assert [item.template_id for item in definitions] == [
        "pain_point",
        "pitfall",
        "buying_compare",
        "reputation",
        "company_reputation",
        "faq",
        "persona_journey",
        "content_insight",
        "recommendation",
        "voc",
        "category_landscape",
        "monitoring",
    ]

    by_id = {item.template_id: item for item in definitions}
    for definition in definitions:
        public = definition.public_dict()
        assert public["version"] == "1.0"
        assert public["name"]
        assert public["description"]
        assert public["priority"] in ("P0", "P1", "P2")
        assert isinstance(public["input_schema"]["fields"], list)
        assert isinstance(public["thresholds"], dict)
        assert public["result_label"]
        assert public["prompt_version"]
        assert public["output_schema_version"] == "1.0"
    for template_id in ("pain_point", "pitfall", "buying_compare"):
        assert by_id[template_id].priority == "P0"
    for template_id in (
        "reputation",
        "company_reputation",
        "faq",
        "persona_journey",
        "content_insight",
        "recommendation",
    ):
        assert by_id[template_id].priority == "P1"
        assert by_id[template_id].supports_demo is False
    for template_id in ("voc", "category_landscape", "monitoring"):
        assert by_id[template_id].priority == "P2"
        assert by_id[template_id].supports_demo is False

    assert by_id["pain_point"].supports_demo is True
    assert by_id["pain_point"].result_label == "识别痛点"
    assert by_id["pain_point"].input_schema.fields == []
    assert by_id["pitfall"].supports_demo is False
    assert by_id["pitfall"].result_label == "识别雷点"
    assert by_id["pitfall"].thresholds["min_notes"] == 10
    assert by_id["pitfall"].thresholds["min_comments"] == 10
    assert by_id["pitfall"].thresholds["min_evidence_per_item"] == 2
    assert by_id["pitfall"].thresholds["weight_frequency"] == 0.35
    assert by_id["pitfall"].thresholds["weight_severity"] == 0.30
    assert by_id["pitfall"].thresholds["weight_platform"] == 0.20
    assert by_id["pitfall"].thresholds["weight_evidence"] == 0.15

    pitfall_fields = {field.name: field for field in by_id["pitfall"].input_schema.fields}
    assert pitfall_fields["brands"].type == "string_list"
    assert pitfall_fields["brands"].required is False
    assert pitfall_fields["brands"].max_items == 8
    assert pitfall_fields["brands"].max_length == 40
    assert pitfall_fields["brands"].default == []
    assert "scenario" in pitfall_fields

    compare_fields = {field.name: field for field in by_id["buying_compare"].input_schema.fields}
    assert compare_fields["targets"].required is True
    assert compare_fields["targets"].min_items == 2
    assert compare_fields["targets"].max_items == 5
    assert compare_fields["targets"].max_length == 40
    assert compare_fields["targets"].unique is True
    assert compare_fields["scenario"].max_items == 3
    assert {"budget_min", "budget_max"} <= set(compare_fields)
    assert by_id["buying_compare"].thresholds["min_object_notes"] == 3
    assert by_id["buying_compare"].thresholds["min_object_comments"] == 10
    assert by_id["buying_compare"].result_label == "对比维度"

    # 阶段 2 新模板：reputation / faq / persona_journey
    reputation_fields = {
        field.name: field for field in by_id["reputation"].input_schema.fields
    }
    assert reputation_fields["brands"].type == "string_list"
    assert reputation_fields["brands"].required is True
    assert reputation_fields["brands"].min_items == 1
    assert reputation_fields["brands"].max_items == 8
    assert reputation_fields["brands"].max_length == 40
    assert reputation_fields["brands"].unique is True
    assert reputation_fields["dimensions"].max_items == 9
    assert reputation_fields["dimensions"].max_length == 20
    assert reputation_fields["period"].type == "string"
    assert reputation_fields["period"].max_length == 30
    assert by_id["reputation"].thresholds == {
        "min_notes": 15,
        "min_comments": 15,
        "min_evidence_per_item": 2,
    }
    assert by_id["reputation"].result_label == "口碑主题"
    assert by_id["reputation"].prompt_version == "reputation-2026.12-v1"

    faq_fields = {field.name: field for field in by_id["faq"].input_schema.fields}
    assert faq_fields["product"].type == "string"
    assert faq_fields["product"].required is False
    assert faq_fields["product"].max_length == 40
    assert faq_fields["topics"].type == "string_list"
    assert faq_fields["topics"].max_items == 8
    assert faq_fields["topics"].max_length == 30
    assert by_id["faq"].thresholds == {
        "min_notes": 0,
        "min_comments": 10,
        "min_evidence_per_item": 2,
    }
    assert by_id["faq"].result_label == "问题条目"
    assert by_id["faq"].prompt_version == "faq-2026.12-v1"

    persona_fields = {
        field.name: field for field in by_id["persona_journey"].input_schema.fields
    }
    assert persona_fields["category"].type == "string"
    assert persona_fields["category"].max_length == 40
    assert persona_fields["scenarios"].type == "string_list"
    assert persona_fields["scenarios"].max_items == 8
    assert persona_fields["scenarios"].max_length == 30
    assert by_id["persona_journey"].thresholds == {
        "min_notes": 10,
        "min_comments": 0,
        "min_evidence_per_item": 2,
    }
    assert by_id["persona_journey"].result_label == "人群画像"
    assert by_id["persona_journey"].prompt_version == "persona_journey-2026.12-v1"

    # 阶段 3 新模板：content_insight / voc / category_landscape
    content_fields = {
        field.name: field for field in by_id["content_insight"].input_schema.fields
    }
    assert content_fields["content_types"].type == "string_list"
    assert content_fields["content_types"].required is False
    assert content_fields["content_types"].default == []
    assert content_fields["content_types"].max_items == 4
    assert content_fields["content_types"].max_length == 20
    assert content_fields["focus"].type == "string"
    assert content_fields["focus"].max_length == 40
    assert by_id["content_insight"].thresholds == {
        "min_notes": 10,
        "min_comments": 0,
        "min_evidence_per_item": 2,
    }
    assert by_id["content_insight"].result_label == "选题角度"
    assert by_id["content_insight"].prompt_version == "content_insight-2026.12-v1"
    assert by_id["content_insight"].priority == "P1"

    voc_fields = {field.name: field for field in by_id["voc"].input_schema.fields}
    assert voc_fields["product"].type == "string"
    assert voc_fields["product"].required is False
    assert voc_fields["product"].max_length == 40
    assert voc_fields["need_topics"].type == "string_list"
    assert voc_fields["need_topics"].required is False
    assert voc_fields["need_topics"].default == []
    assert voc_fields["need_topics"].max_items == 8
    assert voc_fields["need_topics"].max_length == 30
    assert by_id["voc"].thresholds == {
        "min_notes": 10,
        "min_comments": 15,
        "min_evidence_per_item": 2,
    }
    assert by_id["voc"].result_label == "功能需求"
    assert by_id["voc"].prompt_version == "voc-2026.12-v1"
    assert by_id["voc"].priority == "P2"

    category_fields = {
        field.name: field for field in by_id["category_landscape"].input_schema.fields
    }
    assert category_fields["category"].type == "string"
    assert category_fields["category"].required is False
    assert category_fields["category"].max_length == 40
    assert category_fields["brands"].type == "string_list"
    assert category_fields["brands"].required is False
    assert category_fields["brands"].default == []
    assert category_fields["brands"].max_items == 10
    assert category_fields["brands"].max_length == 40
    assert category_fields["brands"].unique is True
    assert by_id["category_landscape"].thresholds == {
        "min_notes": 20,
        "min_comments": 30,
        "min_evidence_per_item": 2,
    }
    assert by_id["category_landscape"].result_label == "品牌提及"
    assert by_id["category_landscape"].prompt_version == "category_landscape-2026.12-v1"
    assert by_id["category_landscape"].priority == "P2"

    monitoring_fields = {
        field.name: field for field in by_id["monitoring"].input_schema.fields
    }
    assert monitoring_fields["compare_mode"].type == "enum"
    assert monitoring_fields["compare_mode"].required is False
    assert monitoring_fields["compare_mode"].default == "previous_success"
    assert monitoring_fields["compare_mode"].enum == ["previous_success", "fixed_window"]
    assert monitoring_fields["compare_window"].type == "integer"
    assert monitoring_fields["compare_window"].default == 1
    assert monitoring_fields["compare_window"].min == 1
    assert monitoring_fields["compare_window"].max == 30
    assert monitoring_fields["min_samples"].type == "integer"
    assert monitoring_fields["min_samples"].default == 10
    assert monitoring_fields["min_samples"].min == 0
    assert monitoring_fields["min_samples"].max == 200
    assert monitoring_fields["focus"].type == "string"
    assert monitoring_fields["focus"].max_length == 40
    assert by_id["monitoring"].thresholds == {
        "min_samples": 10,
        "min_evidence_per_item": 1,
    }
    assert by_id["monitoring"].result_label == "变化主题"
    assert by_id["monitoring"].prompt_version == "monitoring-2026.12-v1"
    assert by_id["monitoring"].priority == "P2"
    assert by_id["monitoring"].supports_demo is False

    # 阶段 4 新模板：recommendation（好物与礼物推荐）
    recommendation = by_id["recommendation"]
    recommendation_fields = {
        field.name: field for field in recommendation.input_schema.fields
    }
    assert recommendation.name == "好物与礼物推荐"
    assert recommendation.description
    assert recommendation.priority == "P1"
    assert recommendation.supports_demo is False
    assert recommendation.version == "1.0"
    assert recommendation.output_schema_version == "1.0"
    assert recommendation.result_label == "推荐好物"
    assert recommendation.prompt_version == "recommendation-2026.12-v1"
    assert recommendation.thresholds["min_notes"] == 10
    assert recommendation.thresholds["min_comments"] == 15
    assert recommendation.thresholds["min_evidence_per_item"] == 2
    assert recommendation.thresholds["weight_frequency"] == 0.20
    assert recommendation.thresholds["weight_evidence"] == 0.15
    assert recommendation.thresholds["weight_positive"] == 0.10
    assert recommendation.thresholds["weight_platform"] == 0.10
    assert recommendation.thresholds["weight_match"] == 0.25
    assert recommendation.thresholds["weight_budget"] == 0.20
    assert recommendation_fields["recipients"].type == "string_list"
    assert recommendation_fields["recipients"].required is False
    assert recommendation_fields["recipients"].default == []
    assert recommendation_fields["recipients"].max_items == 5
    assert recommendation_fields["recipients"].max_length == 30
    assert recommendation_fields["recipients"].unique is True
    assert recommendation_fields["occasion"].type == "string"
    assert recommendation_fields["occasion"].required is False
    assert recommendation_fields["occasion"].max_length == 30
    assert recommendation_fields["budget_min"].type == "number"
    assert recommendation_fields["budget_min"].min == 0
    assert recommendation_fields["budget_min"].max == 10000000
    assert recommendation_fields["budget_max"].type == "number"
    assert recommendation_fields["budget_max"].min == 0
    assert recommendation_fields["budget_max"].max == 10000000
    assert recommendation_fields["preferences"].type == "string_list"
    assert recommendation_fields["preferences"].required is False
    assert recommendation_fields["preferences"].default == []
    assert recommendation_fields["preferences"].max_items == 8
    assert recommendation_fields["preferences"].max_length == 20
    assert recommendation_fields["preferences"].unique is True
    assert any(rule.get("type") == "min_le_max" for rule in recommendation.input_schema.rules)

    # 参数默认值：未提交可选参数时补齐默认值
    assert registry.validate_params("pain_point", {}) == {}
    assert registry.validate_params("pitfall", {}) == {"brands": [], "scenario": []}
    assert registry.validate_params("buying_compare", {"targets": ["A", "B"]}) == {
        "targets": ["A", "B"],
        "scenario": [],
    }
    assert registry.validate_params("reputation", {"brands": ["某品牌A"]}) == {
        "brands": ["某品牌A"],
        "dimensions": [],
    }
    assert registry.validate_params("faq", {}) == {"topics": []}
    assert registry.validate_params("persona_journey", {}) == {"scenarios": []}
    assert registry.validate_params("content_insight", {}) == {"content_types": []}
    assert registry.validate_params("voc", {}) == {"need_topics": []}
    assert registry.validate_params("category_landscape", {}) == {"brands": []}
    assert registry.validate_params("recommendation", {}) == {
        "recipients": [],
        "preferences": [],
    }
    assert registry.validate_params("monitoring", {}) == {
        "compare_mode": "previous_success",
        "compare_window": 1,
        "min_samples": 10,
    }

    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/api/templates")
        assert response.status_code == 200
        payload = response.json()
        templates = payload["templates"]
        assert [item["template_id"] for item in templates] == [
            "pain_point",
            "pitfall",
            "buying_compare",
            "reputation",
            "company_reputation",
            "faq",
            "persona_journey",
            "content_insight",
            "recommendation",
            "voc",
            "category_landscape",
            "monitoring",
        ]
        api_by_id = {item["template_id"]: item for item in templates}
        assert api_by_id["pain_point"]["supports_demo"] is True
        assert api_by_id["pitfall"]["supports_demo"] is False
        assert api_by_id["pitfall"]["result_label"] == "识别雷点"
        assert api_by_id["pitfall"]["version"] == "1.0"
        assert api_by_id["pitfall"]["input_schema"]["fields"][0]["name"] == "brands"
        assert api_by_id["pitfall"]["input_schema"]["fields"][0]["max_items"] == 8
        assert api_by_id["pitfall"]["thresholds"]["min_evidence_per_item"] == 2
        assert api_by_id["buying_compare"]["input_schema"]["fields"][0]["required"] is True
        assert api_by_id["reputation"]["result_label"] == "口碑主题"
        assert api_by_id["reputation"]["input_schema"]["fields"][0]["name"] == "brands"
        assert api_by_id["reputation"]["input_schema"]["fields"][0]["required"] is True
        assert api_by_id["reputation"]["thresholds"]["min_notes"] == 15
        assert api_by_id["faq"]["result_label"] == "问题条目"
        assert api_by_id["faq"]["thresholds"]["min_comments"] == 10
        assert api_by_id["persona_journey"]["result_label"] == "人群画像"
        assert api_by_id["persona_journey"]["thresholds"]["min_notes"] == 10
        assert api_by_id["content_insight"]["result_label"] == "选题角度"
        assert api_by_id["content_insight"]["priority"] == "P1"
        assert api_by_id["content_insight"]["thresholds"]["min_notes"] == 10
        assert api_by_id["recommendation"]["result_label"] == "推荐好物"
        assert api_by_id["recommendation"]["priority"] == "P1"
        assert api_by_id["recommendation"]["supports_demo"] is False
        assert api_by_id["recommendation"]["thresholds"]["min_notes"] == 10
        assert api_by_id["recommendation"]["thresholds"]["min_comments"] == 15
        assert api_by_id["recommendation"]["input_schema"]["fields"][0]["name"] == "recipients"
        assert api_by_id["recommendation"]["input_schema"]["fields"][0]["required"] is False
        assert api_by_id["voc"]["result_label"] == "功能需求"
        assert api_by_id["voc"]["priority"] == "P2"
        assert api_by_id["voc"]["thresholds"]["min_comments"] == 15
        assert api_by_id["category_landscape"]["result_label"] == "品牌提及"
        assert api_by_id["category_landscape"]["priority"] == "P2"
        assert api_by_id["category_landscape"]["thresholds"]["min_notes"] == 20
        assert api_by_id["category_landscape"]["thresholds"]["min_comments"] == 30
        assert api_by_id["monitoring"]["result_label"] == "变化主题"
        assert api_by_id["monitoring"]["priority"] == "P2"
        assert api_by_id["monitoring"]["thresholds"]["min_samples"] == 10
        assert api_by_id["monitoring"]["input_schema"]["fields"][0]["name"] == "compare_mode"
        for item in templates:
            assert item["prompt_version"]
            assert item["output_schema_version"] == "1.0"
            assert item["enabled"] is True

    # 启动时同步到 report_templates
    rows = app.state.repo.list_report_templates()
    assert {row["template_id"] for row in rows} == {
        "pain_point",
        "pitfall",
        "buying_compare",
        "reputation",
        "company_reputation",
        "faq",
        "persona_journey",
        "content_insight",
        "recommendation",
        "voc",
        "category_landscape",
        "monitoring",
    }
    assert all(row["is_current"] == 1 and row["enabled"] == 1 for row in rows)
    pitfall_row = app.state.repo.get_report_template("pitfall", "1.0")
    assert pitfall_row["name"] == "避雷与踩坑报告"
    assert pitfall_row["prompt_version"] == "pitfall-2026.12-v1"
    assert "brands" in pitfall_row["input_schema_json"]


def test_buying_compare_param_validation_covers_all_error_types() -> None:
    registry = default_registry()

    with pytest.raises(TemplateParamsError) as missing:
        registry.validate_params("buying_compare", {})
    assert _error_codes(missing.value) == {"targets": {"required"}}
    assert missing.value.code == "TEMPLATE_PARAMS_INVALID"

    with pytest.raises(TemplateParamsError) as unknown:
        registry.validate_params("pain_point", {"foo": "bar"})
    assert _error_codes(unknown.value) == {"foo": {"unknown_field"}}

    with pytest.raises(TemplateParamsError) as unknown_with_missing:
        registry.validate_params("buying_compare", {"targets": ["A", "A"], "extra": 1})
    codes = _error_codes(unknown_with_missing.value)
    assert "extra" in codes and "unknown_field" in codes["extra"]
    assert "duplicate" in codes["targets"]

    with pytest.raises(TemplateParamsError) as wrong_type:
        registry.validate_params("buying_compare", {"targets": "A,B"})
    assert _error_codes(wrong_type.value) == {"targets": {"type"}}

    with pytest.raises(TemplateParamsError) as too_few:
        registry.validate_params("buying_compare", {"targets": ["A"]})
    assert _error_codes(too_few.value) == {"targets": {"min_items"}}

    with pytest.raises(TemplateParamsError) as too_many:
        registry.validate_params("buying_compare", {"targets": ["A", "B", "C", "D", "E", "F"]})
    assert _error_codes(too_many.value) == {"targets": {"max_items"}}

    with pytest.raises(TemplateParamsError) as too_long:
        registry.validate_params("buying_compare", {"targets": ["A" * 41, "B"]})
    assert _error_codes(too_long.value) == {"targets": {"too_long"}}

    with pytest.raises(TemplateParamsError) as duplicate_case:
        registry.validate_params("buying_compare", {"targets": ["某品牌", "某品牌 "]})
    assert _error_codes(duplicate_case.value) == {"targets": {"duplicate"}}

    with pytest.raises(TemplateParamsError) as brands:
        registry.validate_params("pitfall", {"brands": [f"品牌{i}" for i in range(9)]})
    assert _error_codes(brands.value) == {"brands": {"max_items"}}

    with pytest.raises(TemplateParamsError) as brand_type:
        registry.validate_params("pitfall", {"brands": ["ok", 123]})
    assert "type" in _error_codes(brand_type.value)["brands"]

    with pytest.raises(TemplateParamsError) as scenario:
        registry.validate_params("buying_compare", {"targets": ["A", "B"], "scenario": ["1", "2", "3", "4"]})
    assert _error_codes(scenario.value) == {"scenario": {"max_items"}}

    with pytest.raises(TemplateParamsError) as budget_range:
        registry.validate_params(
            "buying_compare", {"targets": ["A", "B"], "budget_min": -1}
        )
    assert _error_codes(budget_range.value) == {"budget_min": {"out_of_range"}}

    with pytest.raises(TemplateParamsError) as budget_max:
        registry.validate_params(
            "buying_compare", {"targets": ["A", "B"], "budget_max": 100000001}
        )
    assert _error_codes(budget_max.value) == {"budget_max": {"out_of_range"}}

    with pytest.raises(TemplateParamsError) as budget_order:
        registry.validate_params(
            "buying_compare",
            {"targets": ["A", "B"], "budget_min": 2000, "budget_max": 1000},
        )
    assert "预算下限不能大于预算上限" in str(budget_order.value)

    normalized = registry.validate_params(
        "buying_compare",
        {
            "targets": ["  人体工学椅A ", "人体工学椅B"],
            "scenario": [" 小户型 ", "通勤"],
            "budget_min": 200,
            "budget_max": 1500.5,
        },
    )
    assert normalized == {
        "targets": ["人体工学椅A", "人体工学椅B"],
        "scenario": ["小户型", "通勤"],
        "budget_min": 200.0,
        "budget_max": 1500.5,
    }

    with pytest.raises(TemplateNotFoundError) as not_found:
        registry.validate_params("unknown_template", {})
    assert not_found.value.code == "TEMPLATE_NOT_FOUND"


def test_stage2_template_param_validation() -> None:
    registry = default_registry()

    # reputation：brands 必填、数量与长度受限、不允许重复
    with pytest.raises(TemplateParamsError) as missing:
        registry.validate_params("reputation", {})
    assert _error_codes(missing.value) == {"brands": {"required"}}

    with pytest.raises(TemplateParamsError) as empty:
        registry.validate_params("reputation", {"brands": []})
    assert _error_codes(empty.value) == {"brands": {"min_items"}}

    with pytest.raises(TemplateParamsError) as too_many:
        registry.validate_params(
            "reputation", {"brands": [f"品牌{i}" for i in range(9)]}
        )
    assert _error_codes(too_many.value) == {"brands": {"max_items"}}

    with pytest.raises(TemplateParamsError) as too_long:
        registry.validate_params("reputation", {"brands": ["品" * 41]})
    assert _error_codes(too_long.value) == {"brands": {"too_long"}}

    with pytest.raises(TemplateParamsError) as duplicate:
        registry.validate_params("reputation", {"brands": ["某品牌A", "某品牌A "]})
    assert _error_codes(duplicate.value) == {"brands": {"duplicate"}}

    with pytest.raises(TemplateParamsError) as dims:
        registry.validate_params(
            "reputation",
            {"brands": ["某品牌A"], "dimensions": [f"维度{i}" for i in range(10)]},
        )
    assert _error_codes(dims.value) == {"dimensions": {"max_items"}}

    with pytest.raises(TemplateParamsError) as period:
        registry.validate_params(
            "reputation", {"brands": ["某品牌A"], "period": "近" * 31}
        )
    assert _error_codes(period.value) == {"period": {"too_long"}}

    normalized_reputation = registry.validate_params(
        "reputation",
        {
            "brands": ["  某品牌A（小A） ", "某品牌B"],
            "dimensions": [" 品质 ", "价格感知"],
            "period": " 近 30 天 ",
        },
    )
    assert normalized_reputation == {
        "brands": ["某品牌A（小A）", "某品牌B"],
        "dimensions": ["品质", "价格感知"],
        "period": "近 30 天",
    }

    # faq：product 可选文本，topics 可选列表
    with pytest.raises(TemplateParamsError) as product:
        registry.validate_params("faq", {"product": "产" * 41})
    assert _error_codes(product.value) == {"product": {"too_long"}}

    with pytest.raises(TemplateParamsError) as topics:
        registry.validate_params("faq", {"topics": [f"话题{i}" for i in range(9)]})
    assert _error_codes(topics.value) == {"topics": {"max_items"}}

    with pytest.raises(TemplateParamsError) as topic_type:
        registry.validate_params("faq", {"topics": ["尺寸", 123]})
    assert "type" in _error_codes(topic_type.value)["topics"]

    assert registry.validate_params(
        "faq", {"product": " 某型号洗地机 ", "topics": [" 尺寸 ", "安装"]}
    ) == {"product": "某型号洗地机", "topics": ["尺寸", "安装"]}

    # persona_journey：category 可选文本，scenarios 可选列表
    with pytest.raises(TemplateParamsError) as category:
        registry.validate_params("persona_journey", {"category": "品" * 41})
    assert _error_codes(category.value) == {"category": {"too_long"}}

    with pytest.raises(TemplateParamsError) as scenarios:
        registry.validate_params(
            "persona_journey", {"scenarios": [f"场景{i}" for i in range(9)]}
        )
    assert _error_codes(scenarios.value) == {"scenarios": {"max_items"}}

    assert registry.validate_params(
        "persona_journey",
        {"category": " 人体工学椅 ", "scenarios": [" 小户型 ", "办公久坐"]},
    ) == {"category": "人体工学椅", "scenarios": ["小户型", "办公久坐"]}

    with pytest.raises(TemplateParamsError) as unknown:
        registry.validate_params("faq", {"foo": "bar"})
    assert _error_codes(unknown.value) == {"foo": {"unknown_field"}}


def test_stage3_template_param_validation() -> None:
    registry = default_registry()

    # content_insight：content_types 可选列表，focus 可选文本
    with pytest.raises(TemplateParamsError) as too_many:
        registry.validate_params(
            "content_insight",
            {"content_types": ["图文", "视频", "测评", "教程", "其他"]},
        )
    assert _error_codes(too_many.value) == {"content_types": {"max_items"}}

    with pytest.raises(TemplateParamsError) as too_long:
        registry.validate_params("content_insight", {"focus": "关" * 41})
    assert _error_codes(too_long.value) == {"focus": {"too_long"}}

    with pytest.raises(TemplateParamsError) as content_item:
        registry.validate_params("content_insight", {"content_types": ["视" * 21]})
    assert _error_codes(content_item.value) == {"content_types": {"too_long"}}

    assert registry.validate_params(
        "content_insight",
        {"content_types": [" 图文 ", "视频"], "focus": " 新手选购 "},
    ) == {"content_types": ["图文", "视频"], "focus": "新手选购"}

    # voc：product 可选文本，need_topics 可选列表
    with pytest.raises(TemplateParamsError) as product:
        registry.validate_params("voc", {"product": "产" * 41})
    assert _error_codes(product.value) == {"product": {"too_long"}}

    with pytest.raises(TemplateParamsError) as need_topics:
        registry.validate_params(
            "voc", {"need_topics": [f"主题{i}" for i in range(9)]}
        )
    assert _error_codes(need_topics.value) == {"need_topics": {"max_items"}}

    with pytest.raises(TemplateParamsError) as need_topic_type:
        registry.validate_params("voc", {"need_topics": ["续航", 1]})
    assert "type" in _error_codes(need_topic_type.value)["need_topics"]

    assert registry.validate_params(
        "voc", {"product": " 某型号洗地机 ", "need_topics": [" 续航 ", "清洁"]}
    ) == {"product": "某型号洗地机", "need_topics": ["续航", "清洁"]}

    # category_landscape：category 可选文本，brands 可选、最多 10 个且去重
    with pytest.raises(TemplateParamsError) as category:
        registry.validate_params("category_landscape", {"category": "品" * 41})
    assert _error_codes(category.value) == {"category": {"too_long"}}

    with pytest.raises(TemplateParamsError) as brands_many:
        registry.validate_params(
            "category_landscape",
            {"brands": [f"品牌{i}" for i in range(11)]},
        )
    assert _error_codes(brands_many.value) == {"brands": {"max_items"}}

    with pytest.raises(TemplateParamsError) as brands_long:
        registry.validate_params("category_landscape", {"brands": ["品" * 41]})
    assert _error_codes(brands_long.value) == {"brands": {"too_long"}}

    with pytest.raises(TemplateParamsError) as brands_dup:
        registry.validate_params(
            "category_landscape", {"brands": ["某品牌A（小A）", "某品牌A（小A） "]}
        )
    assert _error_codes(brands_dup.value) == {"brands": {"duplicate"}}

    assert registry.validate_params(
        "category_landscape",
        {"category": " 人体工学椅 ", "brands": [" 某品牌A（小A） ", "某品牌B"]},
    ) == {"category": "人体工学椅", "brands": ["某品牌A（小A）", "某品牌B"]}

    with pytest.raises(TemplateParamsError) as unknown:
        registry.validate_params("voc", {"foo": "bar"})
    assert _error_codes(unknown.value) == {"foo": {"unknown_field"}}

    # monitoring：compare_mode 枚举、compare_window/min_samples 范围、focus 长度
    with pytest.raises(TemplateParamsError) as compare_mode:
        registry.validate_params("monitoring", {"compare_mode": "latest"})
    assert _error_codes(compare_mode.value) == {"compare_mode": {"invalid_enum"}}

    with pytest.raises(TemplateParamsError) as compare_window_low:
        registry.validate_params("monitoring", {"compare_window": 0})
    assert _error_codes(compare_window_low.value) == {"compare_window": {"out_of_range"}}

    with pytest.raises(TemplateParamsError) as compare_window_high:
        registry.validate_params("monitoring", {"compare_window": 31})
    assert _error_codes(compare_window_high.value) == {"compare_window": {"out_of_range"}}

    with pytest.raises(TemplateParamsError) as min_samples_low:
        registry.validate_params("monitoring", {"min_samples": -1})
    assert _error_codes(min_samples_low.value) == {"min_samples": {"out_of_range"}}

    with pytest.raises(TemplateParamsError) as min_samples_high:
        registry.validate_params("monitoring", {"min_samples": 201})
    assert _error_codes(min_samples_high.value) == {"min_samples": {"out_of_range"}}

    with pytest.raises(TemplateParamsError) as min_samples_type:
        registry.validate_params("monitoring", {"min_samples": 1.5})
    assert _error_codes(min_samples_type.value) == {"min_samples": {"type"}}

    with pytest.raises(TemplateParamsError) as monitoring_focus:
        registry.validate_params("monitoring", {"focus": "关" * 41})
    assert _error_codes(monitoring_focus.value) == {"focus": {"too_long"}}

    assert registry.validate_params(
        "monitoring",
        {
            "compare_mode": " fixed_window ",
            "compare_window": 3,
            "min_samples": 0,
            "focus": " 售后 ",
        },
    ) == {
        "compare_mode": "fixed_window",
        "compare_window": 3,
        "min_samples": 0,
        "focus": "售后",
    }

    with pytest.raises(TemplateParamsError) as monitoring_unknown:
        registry.validate_params("monitoring", {"foo": "bar"})
    assert _error_codes(monitoring_unknown.value) == {"foo": {"unknown_field"}}


def test_recommendation_param_validation() -> None:
    registry = default_registry()

    with pytest.raises(TemplateParamsError) as recipients_many:
        registry.validate_params(
            "recommendation",
            {"recipients": [f"对象{i}" for i in range(6)]},
        )
    assert _error_codes(recipients_many.value) == {"recipients": {"max_items"}}

    with pytest.raises(TemplateParamsError) as recipients_long:
        registry.validate_params("recommendation", {"recipients": ["对" * 31]})
    assert _error_codes(recipients_long.value) == {"recipients": {"too_long"}}

    with pytest.raises(TemplateParamsError) as recipients_dup:
        registry.validate_params(
            "recommendation", {"recipients": ["送女生", "送女生 "]}
        )
    assert _error_codes(recipients_dup.value) == {"recipients": {"duplicate"}}

    with pytest.raises(TemplateParamsError) as occasion_long:
        registry.validate_params("recommendation", {"occasion": "节" * 31})
    assert _error_codes(occasion_long.value) == {"occasion": {"too_long"}}

    with pytest.raises(TemplateParamsError) as budget_low:
        registry.validate_params("recommendation", {"budget_min": -1})
    assert _error_codes(budget_low.value) == {"budget_min": {"out_of_range"}}

    with pytest.raises(TemplateParamsError) as budget_high:
        registry.validate_params("recommendation", {"budget_max": 10000001})
    assert _error_codes(budget_high.value) == {"budget_max": {"out_of_range"}}

    with pytest.raises(TemplateParamsError) as budget_order:
        registry.validate_params(
            "recommendation", {"budget_min": 500, "budget_max": 100}
        )
    assert _error_codes(budget_order.value) == {"budget_max": {"out_of_range"}}
    assert "预算下限不能大于预算上限" in str(budget_order.value)

    with pytest.raises(TemplateParamsError) as preferences_many:
        registry.validate_params(
            "recommendation",
            {"preferences": [f"偏好{i}" for i in range(9)]},
        )
    assert _error_codes(preferences_many.value) == {"preferences": {"max_items"}}

    with pytest.raises(TemplateParamsError) as preferences_long:
        registry.validate_params("recommendation", {"preferences": ["偏" * 21]})
    assert _error_codes(preferences_long.value) == {"preferences": {"too_long"}}

    with pytest.raises(TemplateParamsError) as preferences_dup:
        registry.validate_params(
            "recommendation", {"preferences": ["实用", " 实用 "]}
        )
    assert _error_codes(preferences_dup.value) == {"preferences": {"duplicate"}}

    assert registry.validate_params(
        "recommendation",
        {
            "recipients": [" 送女生 ", "送男友"],
            "occasion": " 圣诞节 ",
            "budget_min": 100,
            "budget_max": 500.5,
            "preferences": [" 实用 ", "仪式感"],
        },
    ) == {
        "recipients": ["送女生", "送男友"],
        "occasion": "圣诞节",
        "budget_min": 100.0,
        "budget_max": 500.5,
        "preferences": ["实用", "仪式感"],
    }

    with pytest.raises(TemplateParamsError) as unknown:
        registry.validate_params("recommendation", {"foo": "bar"})
    assert _error_codes(unknown.value) == {"foo": {"unknown_field"}}


def test_disabled_template_hidden_and_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    registry: TemplateRegistry = app.state.template_registry

    before = len(repo.list_tasks())
    assert repo.set_report_template_enabled("pitfall", False) is True

    assert [item.template_id for item in registry.list_definitions(repo)] == [
        "pain_point",
        "buying_compare",
        "reputation",
        "company_reputation",
        "faq",
        "persona_journey",
        "content_insight",
        "recommendation",
        "voc",
        "category_landscape",
        "monitoring",
    ]
    assert [item["template_id"] for item in registry.export_templates(repo)] == [
        "pain_point",
        "buying_compare",
        "reputation",
        "company_reputation",
        "faq",
        "persona_journey",
        "content_insight",
        "recommendation",
        "voc",
        "category_landscape",
        "monitoring",
    ]
    with_disabled = registry.export_templates(repo, include_disabled=True)
    disabled_item = next(item for item in with_disabled if item["template_id"] == "pitfall")
    assert disabled_item["enabled"] is False

    with pytest.raises(TemplateDisabledError) as disabled:
        registry.require("pitfall", repo)
    assert disabled.value.code == "TEMPLATE_DISABLED"

    with pytest.raises(TemplateDisabledError):
        registry.validate_params("pitfall", {}, repo=repo)

    # 创建任务路径同样拒绝停用模板，且不产生任务
    request = CollectRequest(keyword="人体工学椅", quality_gate=settings.quality_gate, template_id="pitfall")
    with pytest.raises(TemplateDisabledError):
        app.state.orchestrator.prepare_task(request, mode="run")
    assert len(repo.list_tasks()) == before

    with pytest.raises(TemplateNotFoundError):
        app.state.orchestrator.prepare_task(
            CollectRequest(
                keyword="人体工学椅",
                quality_gate=settings.quality_gate,
                template_id="not-exists",
            ),
            mode="run",
        )
    assert len(repo.list_tasks()) == before

    with TestClient(app) as client:
        hidden = client.get("/api/templates")
        assert hidden.status_code == 200
        assert "pitfall" not in [item["template_id"] for item in hidden.json()["templates"]]
        shown = client.get("/api/templates", params={"include_disabled": "true"})
        assert shown.status_code == 200
        items = {item["template_id"]: item for item in shown.json()["templates"]}
        assert items["pitfall"]["enabled"] is False

    # 恢复启用后重新出现在列表并可创建任务
    assert repo.set_report_template_enabled("pitfall", True, version="1.0") is True
    assert registry.require("pitfall", repo).template_id == "pitfall"
    created = app.state.orchestrator.prepare_task(request, mode="run")
    assert created["template_id"] == "pitfall"
    assert created["template_version"] == "1.0"
    assert created["template_params_json"] == '{"brands":[],"scenario":[]}'
