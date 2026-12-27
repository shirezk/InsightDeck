"""错误分类与策略表（对应 PRD 4.5 与 F-10）。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ErrorType(str, Enum):
    TIMEOUT = "TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"
    RATE_LIMITED = "RATE_LIMITED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    CAPTCHA_REQUIRED = "CAPTCHA_REQUIRED"
    POLICY_BLOCKED = "POLICY_BLOCKED"
    EMPTY_RESULT = "EMPTY_RESULT"
    SCHEMA_INVALID = "SCHEMA_INVALID"
    MCP_CRASH = "MCP_CRASH"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"


@dataclass(frozen=True)
class ErrorPolicy:
    retryable: bool
    max_retries: int
    counts_breaker: bool
    soft_failure: bool
    cooldown_kind: str  # default | rate_limit | auth
    manual_reset: bool
    label: str


ERROR_POLICIES: dict[ErrorType, ErrorPolicy] = {
    ErrorType.TIMEOUT: ErrorPolicy(True, 2, True, False, "default", False, "调用超时"),
    ErrorType.NETWORK_ERROR: ErrorPolicy(True, 2, True, False, "default", False, "网络错误"),
    ErrorType.RATE_LIMITED: ErrorPolicy(True, 1, True, False, "rate_limit", False, "被限流"),
    ErrorType.AUTH_REQUIRED: ErrorPolicy(False, 0, True, False, "auth", True, "需要登录"),
    ErrorType.CAPTCHA_REQUIRED: ErrorPolicy(False, 0, True, False, "auth", True, "需要验证码"),
    ErrorType.POLICY_BLOCKED: ErrorPolicy(False, 0, True, False, "auth", True, "策略拦截"),
    ErrorType.QUOTA_EXCEEDED: ErrorPolicy(False, 0, True, False, "auth", True, "额度不足"),
    ErrorType.EMPTY_RESULT: ErrorPolicy(False, 0, True, True, "default", False, "空结果"),
    ErrorType.SCHEMA_INVALID: ErrorPolicy(False, 0, True, False, "default", False, "返回结构不符"),
    ErrorType.MCP_CRASH: ErrorPolicy(True, 1, True, False, "default", False, "MCP 进程异常"),
}


def policy_for(error_type: ErrorType | str) -> ErrorPolicy:
    try:
        key = error_type if isinstance(error_type, ErrorType) else ErrorType(str(error_type))
    except ValueError:
        key = ErrorType.SCHEMA_INVALID
    return ERROR_POLICIES[key]


class PassthroughError(Exception):
    """不应被重试与分类包装的内部流程控制异常。"""


class LocalRateLimited(PassthroughError):
    """本地限流窗口已满：跳过当前源，不计入熔断失败。"""


class ClassifiedError(Exception):
    """经过分类的外部调用错误。"""

    def __init__(
        self,
        error_type: ErrorType | str,
        detail: str = "",
        retry_after: float | None = None,
    ) -> None:
        self.error_type = (
            error_type if isinstance(error_type, ErrorType) else ErrorType(str(error_type))
        )
        self.detail = detail
        self.retry_after = retry_after
        super().__init__(f"{self.error_type.value}: {detail}" if detail else self.error_type.value)


class AdapterError(Exception):
    """适配器抛出的原始错误，带建议分类。"""

    def __init__(
        self,
        message: str,
        error_type: ErrorType | str = ErrorType.SCHEMA_INVALID,
        retry_after: float | None = None,
    ) -> None:
        self.error_type = (
            error_type if isinstance(error_type, ErrorType) else ErrorType(str(error_type))
        )
        self.message = message
        self.retry_after = retry_after
        super().__init__(message)


def classify_exception(exc: BaseException) -> ClassifiedError:
    if isinstance(exc, ClassifiedError):
        return exc
    if isinstance(exc, AdapterError):
        return ClassifiedError(exc.error_type, exc.message, exc.retry_after)
    name = type(exc).__name__
    text = str(exc)
    if isinstance(exc, TimeoutError) or "Timeout" in name:
        return ClassifiedError(ErrorType.TIMEOUT, text or name)
    if isinstance(exc, (ConnectionError, OSError)):
        return ClassifiedError(ErrorType.NETWORK_ERROR, text or name)
    # 文本信号兜底识别
    lowered = text.lower()
    if any(k in lowered for k in ("captcha", "验证码", "人机校验", "滑块")):
        return ClassifiedError(ErrorType.CAPTCHA_REQUIRED, text)
    if any(k in lowered for k in ("未登录", "登录失效", "login expired", "unauthorized", "401")):
        return ClassifiedError(ErrorType.AUTH_REQUIRED, text)
    if any(k in lowered for k in ("quota", "额度", "余额不足", "insufficient balance")):
        return ClassifiedError(ErrorType.QUOTA_EXCEEDED, text)
    if any(k in lowered for k in ("rate limit", "too many requests", "429", "限流")):
        return ClassifiedError(ErrorType.RATE_LIMITED, text)
    return ClassifiedError(ErrorType.SCHEMA_INVALID, f"{name}: {text}"[:300])
