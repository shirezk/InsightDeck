"""分析模板注册与输入校验（阶段 0 模板基础）。"""

from .definition import TemplateDefinition, TemplateFieldSpec, TemplateInputSchema
from .errors import (
    TemplateDisabledError,
    TemplateError,
    TemplateNotFoundError,
    TemplateParamsError,
)
from .registry import TemplateRegistry, default_registry, get_registry

__all__ = [
    "TemplateDefinition",
    "TemplateFieldSpec",
    "TemplateInputSchema",
    "TemplateError",
    "TemplateNotFoundError",
    "TemplateDisabledError",
    "TemplateParamsError",
    "TemplateRegistry",
    "default_registry",
    "get_registry",
]
