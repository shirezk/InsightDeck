"""模板注册与参数校验异常；Web 层可据 code / status_code 映射到错误响应。"""

from __future__ import annotations

from typing import Any


class TemplateError(Exception):
    code = "TEMPLATE_ERROR"
    status_code = 422

    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None) -> None:
        if code:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        super().__init__(message)


class TemplateNotFoundError(TemplateError):
    code = "TEMPLATE_NOT_FOUND"

    def __init__(self, template_id: str) -> None:
        self.template_id = template_id
        super().__init__(f"模板不存在：{template_id}")


class TemplateDisabledError(TemplateError):
    code = "TEMPLATE_DISABLED"

    def __init__(self, template_id: str) -> None:
        self.template_id = template_id
        super().__init__(f"当前模板不可用：{template_id}")


class TemplateParamsError(TemplateError):
    code = "TEMPLATE_PARAMS_INVALID"

    def __init__(self, template_id: str, errors: list[dict[str, Any]]) -> None:
        self.template_id = template_id
        self.errors = list(errors)
        message = "；".join(
            str(item.get("message") or item.get("code") or "") for item in self.errors
        ) or "模板参数不合法"
        super().__init__(message)

    def to_detail(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "template_id": self.template_id,
            "errors": self.errors,
        }
