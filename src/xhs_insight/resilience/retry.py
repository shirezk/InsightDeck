"""带指数退避、抖动与 Retry-After 的重试执行器。"""

from __future__ import annotations

from typing import Awaitable, Callable, TypeVar

from .budget import Deadline
from .clock import Clock
from .errors import ClassifiedError, ErrorType, PassthroughError, classify_exception, policy_for

T = TypeVar("T")


class RetrySettings:
    def __init__(
        self,
        max_attempts: int = 3,
        base_delay_ms: int = 1000,
        factor: float = 2.0,
        max_delay_ms: int = 10000,
        jitter_ms: int = 500,
    ) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.base_delay_ms = int(base_delay_ms)
        self.factor = float(factor)
        self.max_delay_ms = int(max_delay_ms)
        self.jitter_ms = int(jitter_ms)


async def execute_with_retry(
    operation: Callable[[], Awaitable[T]],
    *,
    settings: RetrySettings,
    clock: Clock,
    deadline: Deadline | None = None,
) -> T:
    """执行一次逻辑调用；内部按错误类型决定是否重试。

    抛出 ClassifiedError（可能来自不可重试错误或重试耗尽）。
    """
    retries_done = 0
    while True:
        try:
            if deadline is not None and deadline.expired():
                raise ClassifiedError(ErrorType.TIMEOUT, "调用超出剩余时间预算")
            return await operation()
        except PassthroughError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一分类
            classified = classify_exception(exc)
            policy = policy_for(classified.error_type)
            allowed_retries = min(policy.max_retries, settings.max_attempts - 1)
            if not policy.retryable or retries_done >= allowed_retries:
                raise classified from exc

            if (
                classified.error_type == ErrorType.RATE_LIMITED
                and classified.retry_after is not None
            ):
                delay = max(0.0, float(classified.retry_after))
                if delay <= 0:
                    delay = settings.base_delay_ms / 1000.0
            else:
                delay_ms = min(
                    settings.base_delay_ms * (settings.factor ** retries_done),
                    settings.max_delay_ms,
                )
                delay_ms += clock.random() * settings.jitter_ms
                delay = delay_ms / 1000.0

            if deadline is not None and delay >= deadline.remaining():
                raise classified from exc
            await clock.sleep(delay)
            retries_done += 1
