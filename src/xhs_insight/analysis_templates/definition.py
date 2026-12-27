"""模板定义与输入 Schema 数据契约（阶段 0 模板基础）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

FieldType = Literal["string", "string_list", "number", "integer", "boolean", "enum"]


class TemplateFieldSpec(BaseModel):
    """模板输入参数字段声明；前端据此渲染动态表单，服务端据此校验。"""

    name: str = Field(min_length=1, max_length=64)
    label: str
    type: FieldType
    required: bool = False
    default: Any = None
    min_items: int | None = None
    max_items: int | None = None
    min_length: int | None = None
    max_length: int | None = None
    unique: bool = False
    min: float | None = None
    max: float | None = None
    enum: list[str] | None = None
    options: list[dict[str, str]] | None = None
    placeholder: str = ""
    help: str = ""

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class TemplateInputSchema(BaseModel):
    """模板输入声明：字段列表与跨字段校验规则。"""

    fields: list[TemplateFieldSpec] = Field(default_factory=list)
    rules: list[dict[str, Any]] = Field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"fields": [field.as_dict() for field in self.fields]}
        if self.rules:
            data["rules"] = [dict(rule) for rule in self.rules]
        return data


class TemplateDefinition(BaseModel):
    """内置分析模板定义：版本、输入 Schema、样本门槛、结果标签与提示词版本。"""

    template_id: str = Field(min_length=1, max_length=64)
    version: str = "1.0"
    name: str
    description: str = ""
    priority: Literal["P0", "P1", "P2"] = "P1"
    input_schema: TemplateInputSchema = Field(default_factory=TemplateInputSchema)
    thresholds: dict[str, Any] = Field(default_factory=dict)
    result_label: str = "核心发现"
    supports_demo: bool = False
    prompt_version: str
    output_schema_version: str = "1.0"
    # 仅用于列表排序，不写入数据库或对外响应
    sort_order: int = Field(default=100, exclude=True)

    def input_schema_dict(self) -> dict[str, Any]:
        return self.input_schema.as_dict()

    def public_dict(self, *, enabled: bool = True) -> dict[str, Any]:
        """GET /api/templates 返回的单项结构。"""
        return {
            "template_id": self.template_id,
            "version": self.version,
            "name": self.name,
            "description": self.description,
            "priority": self.priority,
            "supports_demo": self.supports_demo,
            "result_label": self.result_label,
            "input_schema": self.input_schema_dict(),
            "thresholds": dict(self.thresholds),
            "prompt_version": self.prompt_version,
            "output_schema_version": self.output_schema_version,
            "enabled": enabled,
        }
