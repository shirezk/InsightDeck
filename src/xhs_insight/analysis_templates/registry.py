"""分析模板注册表：内置模板清单、输入 Schema 校验、启停同步。"""

from __future__ import annotations

import copy
import math
import re
import unicodedata
from typing import Any, Sequence

from ..utils import dumps_json
from .buying_compare import BUYING_COMPARE_DEFINITION
from .category_landscape import CATEGORY_LANDSCAPE_DEFINITION
from .company_reputation import COMPANY_REPUTATION_DEFINITION
from .content_insight import CONTENT_INSIGHT_DEFINITION
from .definition import TemplateDefinition, TemplateFieldSpec
from .errors import TemplateDisabledError, TemplateNotFoundError, TemplateParamsError
from .faq import FAQ_DEFINITION
from .monitoring import MONITORING_DEFINITION
from .pain_point import PAIN_POINT_DEFINITION
from .persona_journey import PERSONA_JOURNEY_DEFINITION
from .pitfall import PITFALL_DEFINITION
from .recommendation import RECOMMENDATION_DEFINITION
from .reputation import REPUTATION_DEFINITION
from .voc import VOC_DEFINITION

PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2}

_BUILTIN_DEFINITIONS: tuple[TemplateDefinition, ...] = (
    PAIN_POINT_DEFINITION,
    PITFALL_DEFINITION,
    BUYING_COMPARE_DEFINITION,
    REPUTATION_DEFINITION,
    COMPANY_REPUTATION_DEFINITION,
    FAQ_DEFINITION,
    PERSONA_JOURNEY_DEFINITION,
    CONTENT_INSIGHT_DEFINITION,
    RECOMMENDATION_DEFINITION,
    VOC_DEFINITION,
    CATEGORY_LANDSCAPE_DEFINITION,
    MONITORING_DEFINITION,
)

_MAX_PARAM_FIELDS = 32


def _norm_text(value: str) -> str:
    return " ".join(str(value).strip().split())


def _norm_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", normalized).casefold()


def _fmt_number(value: float) -> str:
    if isinstance(value, int):
        return str(value)
    if float(value).is_integer():
        return str(int(value))
    return str(value)


def _error(field: str, code: str, message: str) -> dict[str, str]:
    return {"field": field, "code": code, "message": message}


def _validate_field(field: TemplateFieldSpec, value: Any) -> tuple[Any, list[dict[str, str]]]:
    """按字段声明校验单个参数值；返回 (规范化值, 错误列表)。"""
    label = field.label or field.name
    errors: list[dict[str, str]] = []

    if field.type == "string":
        if not isinstance(value, str):
            return None, [_error(field.name, "type", f"{label}必须为文本")]
        cleaned = _norm_text(value)
        if field.required and not cleaned:
            return None, [_error(field.name, "required", f"{label}不能为空")]
        if field.min_length is not None and len(cleaned) < field.min_length:
            errors.append(_error(field.name, "too_short", f"{label}长度不能少于 {field.min_length} 个字符"))
        if field.max_length is not None and len(cleaned) > field.max_length:
            errors.append(_error(field.name, "too_long", f"{label}长度不能超过 {field.max_length} 个字符"))
        return cleaned, errors

    if field.type == "string_list":
        if not isinstance(value, list):
            return None, [_error(field.name, "type", f"{label}必须为文本列表")]
        if field.required and len(value) == 0 and field.min_items is None:
            errors.append(_error(field.name, "required", f"{label}不能为空"))
        if field.min_items is not None and len(value) < field.min_items:
            errors.append(_error(field.name, "min_items", f"{label}至少需要 {field.min_items} 个"))
        if field.max_items is not None and len(value) > field.max_items:
            errors.append(_error(field.name, "max_items", f"{label}最多 {field.max_items} 个"))
        cleaned_items: list[str] = []
        for index, raw in enumerate(value, start=1):
            if not isinstance(raw, str):
                errors.append(_error(field.name, "type", f"{label}第 {index} 项必须为文本"))
                continue
            item = _norm_text(raw)
            if not item:
                errors.append(_error(field.name, "empty_item", f"{label}第 {index} 项不能为空"))
                continue
            if field.min_length is not None and len(item) < field.min_length:
                errors.append(
                    _error(field.name, "too_short", f"{label}第 {index} 项长度不能少于 {field.min_length} 个字符")
                )
                continue
            if field.max_length is not None and len(item) > field.max_length:
                errors.append(
                    _error(field.name, "too_long", f"{label}第 {index} 项长度不能超过 {field.max_length} 个字符")
                )
                continue
            if field.enum and item not in field.enum:
                errors.append(
                    _error(
                        field.name,
                        "invalid_enum",
                        f"{label}第 {index} 项只能取：{'、'.join(field.enum)}",
                    )
                )
                continue
            cleaned_items.append(item)
        if field.unique:
            seen: set[str] = set()
            reported: set[str] = set()
            for item in cleaned_items:
                key = _norm_key(item)
                if key in seen:
                    if key not in reported:
                        errors.append(_error(field.name, "duplicate", f"{label}不能包含重复项：{item}"))
                        reported.add(key)
                    continue
                seen.add(key)
        return cleaned_items, errors

    if field.type in ("number", "integer"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            expected = "整数" if field.type == "integer" else "数字"
            return None, [_error(field.name, "type", f"{label}必须为{expected}")]
        if field.type == "integer":
            if isinstance(value, float) and not value.is_integer():
                return None, [_error(field.name, "type", f"{label}必须为整数")]
            number: int | float = int(value)
        else:
            number = float(value)
            if not math.isfinite(number):
                return None, [_error(field.name, "type", f"{label}必须为有效数字")]
        if field.min is not None and number < field.min:
            errors.append(
                _error(field.name, "out_of_range", f"{label}不能小于 {_fmt_number(field.min)}")
            )
        if field.max is not None and number > field.max:
            errors.append(
                _error(field.name, "out_of_range", f"{label}不能大于 {_fmt_number(field.max)}")
            )
        return number, errors

    if field.type == "boolean":
        if not isinstance(value, bool):
            return None, [_error(field.name, "type", f"{label}必须为布尔值")]
        return value, errors

    if field.type == "enum":
        if not isinstance(value, str):
            return None, [_error(field.name, "type", f"{label}必须为文本")]
        cleaned = _norm_text(value)
        allowed = list(field.enum or [])
        if allowed and cleaned not in allowed:
            return None, [
                _error(field.name, "invalid_enum", f"{label}只能取：{'、'.join(allowed)}")
            ]
        return cleaned, errors

    return value, [_error(field.name, "type", f"{label}类型不受支持")]


class TemplateRegistry:
    """模板注册表：默认加载全部内置模板；可按数据库记录判断启用状态。"""

    def __init__(self, definitions: Sequence[TemplateDefinition] | None = None) -> None:
        items = list(definitions) if definitions is not None else list(_BUILTIN_DEFINITIONS)
        self._definitions: dict[str, TemplateDefinition] = {}
        for definition in items:
            if definition.template_id in self._definitions:
                raise ValueError(f"模板标识重复：{definition.template_id}")
            self._definitions[definition.template_id] = definition

    # ---------- 读取 ----------

    def get(self, template_id: str | None) -> TemplateDefinition | None:
        key = str(template_id or "").strip() or "pain_point"
        return self._definitions.get(key)

    def template_ids(self) -> list[str]:
        return list(self._sorted_definitions())

    def _sorted_definitions(self) -> list[TemplateDefinition]:
        return sorted(
            self._definitions.values(),
            key=lambda item: (
                PRIORITY_ORDER.get(item.priority, 9),
                item.sort_order,
                item.template_id,
            ),
        )

    def _enabled_map(self, repo: Any) -> dict[str, bool]:
        result: dict[str, bool] = {}
        if repo is None:
            return result
        rows = repo.list_report_templates(include_disabled=True, current_only=True)
        for row in rows:
            template_id = str(row.get("template_id") or "")
            definition = self._definitions.get(template_id)
            if definition is None:
                continue
            if str(row.get("version") or "") != definition.version:
                continue
            result[template_id] = bool(int(row.get("enabled", 1)))
        return result

    def require(self, template_id: str | None, repo: Any = None) -> TemplateDefinition:
        definition = self.get(template_id)
        if definition is None:
            raise TemplateNotFoundError(str(template_id or ""))
        if repo is not None:
            row = repo.get_current_report_template(definition.template_id)
            if row is not None and int(row.get("enabled", 1)) == 0:
                raise TemplateDisabledError(definition.template_id)
        return definition

    def list_definitions(
        self, repo: Any = None, *, include_disabled: bool = False
    ) -> list[TemplateDefinition]:
        enabled_map = self._enabled_map(repo)
        result: list[TemplateDefinition] = []
        for definition in self._sorted_definitions():
            enabled = enabled_map.get(definition.template_id, True)
            if not enabled and not include_disabled:
                continue
            result.append(definition)
        return result

    def export_templates(
        self, repo: Any = None, *, include_disabled: bool = False
    ) -> list[dict[str, Any]]:
        """生成 GET /api/templates 的模板列表结构。"""
        enabled_map = self._enabled_map(repo)
        data: list[dict[str, Any]] = []
        for definition in self._sorted_definitions():
            enabled = enabled_map.get(definition.template_id, True)
            if not enabled and not include_disabled:
                continue
            data.append(definition.public_dict(enabled=enabled))
        return data

    # ---------- 写入与同步 ----------

    def sync_to_repo(self, repo: Any) -> None:
        """应用启动时把内置模板当前版本同步到 report_templates 表。"""
        for definition in self._sorted_definitions():
            repo.upsert_report_template(
                template_id=definition.template_id,
                version=definition.version,
                name=definition.name,
                description=definition.description,
                priority=definition.priority,
                supports_demo=definition.supports_demo,
                result_label=definition.result_label,
                input_schema_json=dumps_json(definition.input_schema_dict()),
                thresholds_json=dumps_json(definition.thresholds),
                prompt_version=definition.prompt_version,
                output_schema_version=definition.output_schema_version,
                is_current=True,
                enabled=True,
            )

    # ---------- 参数校验 ----------

    def validate_params(
        self, template_id: str | None, params: Any, *, repo: Any = None
    ) -> dict[str, Any]:
        """按模板输入 Schema 校验并返回规范化参数；非法时抛出 TemplateParamsError。"""
        definition = self.require(template_id, repo)
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise TemplateParamsError(
                definition.template_id,
                [_error("", "type", "模板参数必须为对象")],
            )
        schema = definition.input_schema
        known = {field.name: field for field in schema.fields}
        errors: list[dict[str, str]] = []
        normalized: dict[str, Any] = {}
        if len(params) > _MAX_PARAM_FIELDS:
            errors.append(_error("", "too_many_fields", f"模板参数不能超过 {_MAX_PARAM_FIELDS} 个字段"))
        for key in params:
            if key not in known:
                errors.append(_error(str(key), "unknown_field", f"未知参数：{key}"))
        for field in schema.fields:
            if field.name in params:
                value, field_errors = _validate_field(field, params[field.name])
                if field_errors:
                    errors.extend(field_errors)
                else:
                    normalized[field.name] = value
            elif field.default is not None:
                normalized[field.name] = copy.deepcopy(field.default)
            elif field.required:
                errors.append(
                    _error(field.name, "required", f"缺少必填参数：{field.label or field.name}")
                )
        for rule in schema.rules:
            if str(rule.get("type") or "") != "min_le_max":
                continue
            min_field = str(rule.get("min_field") or "")
            max_field = str(rule.get("max_field") or "")
            if min_field in normalized and max_field in normalized:
                min_value = normalized[min_field]
                max_value = normalized[max_field]
                if (
                    isinstance(min_value, (int, float))
                    and isinstance(max_value, (int, float))
                    and min_value > max_value
                ):
                    field_name = str(rule.get("field") or max_field)
                    errors.append(
                        _error(
                            field_name,
                            str(rule.get("code") or "out_of_range"),
                            str(rule.get("message") or f"{min_field} 不能大于 {max_field}"),
                        )
                    )
        if errors:
            raise TemplateParamsError(definition.template_id, errors)
        return normalized


_DEFAULT_REGISTRY: TemplateRegistry | None = None


def default_registry() -> TemplateRegistry:
    """进程级默认注册表（仅内置定义，不持有数据库连接）。"""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        _DEFAULT_REGISTRY = TemplateRegistry()
    return _DEFAULT_REGISTRY


get_registry = default_registry
