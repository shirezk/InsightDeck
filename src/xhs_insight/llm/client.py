"""OpenAI 兼容 LLM 客户端：JSON 模式、预算、重试、主备切换与记账（F-26、7.8）。"""

from __future__ import annotations

import json
import math
import os
import time
from typing import Any, Callable

import httpx

from ..config import LLMConfig, ModelEndpointConfig
from ..resilience.clock import Clock
from ..resilience.errors import classify_exception  # noqa: F401  (保留统一错误分类入口)
from ..storage.repository import Repository
from ..utils import to_iso


class BudgetExhausted(Exception):
    pass


class LLMOutputError(Exception):
    def __init__(self, message: str, raw_text: str = "", *, truncated: bool = False) -> None:
        self.message = message
        self.raw_text = raw_text
        self.truncated = truncated
        super().__init__(message)


class LLMUnavailableError(Exception):
    pass


class _HTTPFailure(Exception):
    def __init__(
        self,
        status: str,
        message: str,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        self.status = status  # timeout | rate_limited | http_error
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after
        super().__init__(message)


def estimate_tokens(text: str) -> int:
    """保守 token 估算：按字符数 × 0.8 再留出消息结构开销。"""
    if not text:
        return 0
    return int(math.ceil(len(text) * 0.8)) + 120


class LLMTaskBudget:
    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.calls = 0
        self.repairs = 0
        self.fallback_active = False
        self.fallback_used = False
        self.models_used: list[str] = []
        self.degraded = False

    @property
    def remaining_output(self) -> int:
        return max(0, int(self.cfg.output_token_budget) - self.completion_tokens)

    @property
    def remaining_input(self) -> int:
        return max(0, int(self.cfg.input_token_budget) - self.prompt_tokens)

    @property
    def remaining_calls(self) -> int:
        return max(0, int(self.cfg.max_calls) - self.calls)


class LLMClient:
    def __init__(
        self,
        *,
        task_id: str,
        cfg: LLMConfig,
        repo: Repository,
        clock: Clock,
        http_transport: httpx.AsyncBaseTransport | None = None,
        template_id: str = "pain_point",
        prompt_version: str = "",
    ) -> None:
        self.task_id = task_id
        self.cfg = cfg
        self.repo = repo
        self.clock = clock
        self.template_id = template_id or "pain_point"
        self.prompt_version = prompt_version or ""
        self.budget = LLMTaskBudget(cfg)
        self._hydrate_budget()
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(cfg.timeout_s),
            transport=http_transport,
        )

    def _hydrate_budget(self) -> None:
        """从数据库恢复本任务已用的 token 与调用次数，保证跨阶段累计预算。"""
        try:
            usage = self.repo.llm_usage(self.task_id)
            calls = self.repo.list_llm_calls(self.task_id)
        except Exception:  # noqa: BLE001
            return
        self.budget.prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        self.budget.completion_tokens = int(usage.get("completion_tokens", 0) or 0)
        self.budget.calls = sum(
            1 for c in calls if c.get("status") != "budget_exceeded"
        )
        self.budget.fallback_used = int(usage.get("fallback_calls", 0) or 0) > 0
        self.budget.models_used = list(usage.get("models") or [])
        self.budget.repairs = sum(1 for c in calls if c.get("stage") == "repair")

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---------- model routing ----------

    def _fallback_available(self) -> bool:
        fb = self.cfg.fallback
        if not fb.enabled or not fb.base_url.strip():
            return False
        return bool(os.environ.get(fb.api_key_env, "").strip())

    def _activate_fallback(self) -> None:
        if not self.budget.fallback_active:
            self.budget.fallback_active = True
            self.budget.fallback_used = True

    def _model_sequence(self) -> list[tuple[ModelEndpointConfig, bool]]:
        primary = (self.cfg.primary, False)
        fallback = (self.cfg.fallback, True)
        if self.budget.fallback_active:
            return [fallback]
        if self._fallback_available() or self.cfg.fallback.enabled:
            return [primary, fallback]
        return [primary]

    # ---------- accounting ----------

    def _record(
        self,
        *,
        stage: str,
        chunk_index: int | None,
        model: str,
        is_fallback: bool,
        attempt: int,
        prompt_tokens: int,
        completion_tokens: int,
        latency_ms: int,
        status: str,
        error_detail: str | None,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int | None = None,
    ) -> None:
        cost_estimate = None
        pricing_period = None
        pricing_snapshot_json = None
        pricing = self.cfg.pricing
        hit_tokens = max(0, int(cache_hit_tokens or 0))
        miss_tokens = (
            max(0, int(prompt_tokens or 0) - hit_tokens)
            if cache_miss_tokens is None
            else max(0, int(cache_miss_tokens or 0))
        )
        now = self.clock.now()
        if pricing is not None and (prompt_tokens or completion_tokens):
            pricing_period = pricing.period_for(now)
            details = pricing.estimate_details(
                model,
                cache_hit_tokens=hit_tokens,
                cache_miss_tokens=miss_tokens,
                completion_tokens=completion_tokens,
                period=pricing_period,
            )
            if details is not None:
                cost_estimate = details.get("cost")
                pricing_snapshot_json = json.dumps(details, ensure_ascii=False)
        self.repo.insert_llm_call(
            task_id=self.task_id,
            stage=stage,
            chunk_index=chunk_index,
            model=model,
            is_fallback=1 if is_fallback else 0,
            attempt=attempt,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
            status=status,
            error_detail=(error_detail or None) and str(error_detail)[:400],
            cost_estimate=cost_estimate,
            created_at=to_iso(now),
            template_id=self.template_id,
            cache_hit_tokens=hit_tokens,
            cache_miss_tokens=miss_tokens,
            pricing_period=pricing_period,
            pricing_snapshot_json=pricing_snapshot_json,
        )

    def _record_budget_exceeded(self, stage: str, chunk_index: int | None, detail: str) -> None:
        self._record(
            stage=stage,
            chunk_index=chunk_index,
            model="(budget)",
            is_fallback=self.budget.fallback_active,
            attempt=1,
            prompt_tokens=0,
            completion_tokens=0,
            latency_ms=0,
            status="budget_exceeded",
            error_detail=detail,
        )

    # ---------- transport ----------

    async def _post(
        self,
        endpoint: ModelEndpointConfig,
        api_key: str,
        system: str,
        user: str,
        max_tokens: int,
        temperature: float,
    ) -> tuple[str, int, int, str | None, int, int]:
        url = endpoint.base_url.rstrip("/") + "/chat/completions"
        payload = {
            "model": endpoint.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "stream": False,
        }
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        try:
            response = await self._http.post(
                url, headers=headers, json=payload, timeout=self.cfg.timeout_s
            )
        except httpx.TimeoutException as exc:
            raise _HTTPFailure("timeout", f"模型响应超时（{self.cfg.timeout_s:.0f}s）", True) from exc
        except httpx.HTTPError as exc:
            raise _HTTPFailure("http_error", str(exc), True) from exc

        if response.status_code == 429:
            retry_after = None
            header_value = response.headers.get("Retry-After")
            if header_value:
                try:
                    retry_after = float(header_value)
                except ValueError:
                    retry_after = None
            raise _HTTPFailure("rate_limited", "模型接口限流（429）", True, retry_after)
        if response.status_code in (401, 403):
            raise _HTTPFailure("http_error", f"模型鉴权失败（{response.status_code}）", False)
        if response.status_code >= 500:
            raise _HTTPFailure("http_error", f"模型接口错误（{response.status_code}）", True)
        if response.status_code >= 400:
            raise _HTTPFailure(
                "http_error",
                f"模型请求失败（{response.status_code}）：{response.text[:200]}",
                False,
            )
        try:
            data = response.json()
            choice = data["choices"][0]
            content = choice["message"]["content"]
            finish_reason = choice.get("finish_reason")
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise _HTTPFailure("http_error", "模型响应结构异常", True) from exc
        prompt_tokens = int(usage.get("prompt_tokens") or estimate_tokens(system + user))
        completion_tokens = int(usage.get("completion_tokens") or estimate_tokens(str(content)))
        cache_hit_raw = usage.get("prompt_cache_hit_tokens")
        if cache_hit_raw is None:
            details = usage.get("prompt_tokens_details") or {}
            cache_hit_raw = details.get("cached_tokens") if isinstance(details, dict) else 0
        cache_hit_tokens = min(prompt_tokens, max(0, int(cache_hit_raw or 0)))
        cache_miss_raw = usage.get("prompt_cache_miss_tokens")
        if cache_miss_raw is None:
            cache_miss_tokens = max(0, prompt_tokens - cache_hit_tokens)
        else:
            cache_miss_tokens = max(0, int(cache_miss_raw or 0))
        return (
            str(content or ""),
            prompt_tokens,
            completion_tokens,
            finish_reason,
            cache_hit_tokens,
            cache_miss_tokens,
        )

    # ---------- public API ----------

    async def complete_json(
        self,
        *,
        stage: str,
        system: str,
        user: str,
        chunk_index: int | None = None,
        schema_validator: Callable[[Any], Any] | None = None,
    ) -> Any:
        cfg = self.cfg
        if stage == "repair" and self.budget.repairs >= cfg.max_repairs:
            raise BudgetExhausted("修复次数已达上限")

        if self.budget.remaining_calls <= 0:
            self._record_budget_exceeded(stage, chunk_index, "LLM 调用次数已达上限")
            raise BudgetExhausted("LLM 调用次数已达上限")

        remaining_out = self.budget.remaining_output
        if remaining_out <= 0:
            self._record_budget_exceeded(stage, chunk_index, "输出 token 预算已用尽")
            raise BudgetExhausted("输出 token 预算已用尽")

        estimated_in = estimate_tokens(system + user)
        if estimated_in > self.budget.remaining_input:
            self._record_budget_exceeded(stage, chunk_index, "输入 token 预算不足")
            raise BudgetExhausted("输入 token 预算不足")

        stage_cap = int(getattr(cfg.stage_max_tokens, stage, 800))
        temperature = getattr(cfg.temperature, stage, 0.2) if stage != "repair" else 0.1
        last_failure: Exception | None = None

        for endpoint, is_fallback in self._model_sequence():
            api_key = os.environ.get(endpoint.api_key_env, "").strip()
            if not api_key:
                last_failure = LLMUnavailableError(f"未配置环境变量 {endpoint.api_key_env}")
                if not is_fallback and self._fallback_available():
                    self._activate_fallback()
                    continue
                break

            retries = 0
            while True:
                if self.budget.remaining_calls <= 0:
                    self._record_budget_exceeded(stage, chunk_index, "LLM 调用次数已达上限")
                    raise BudgetExhausted("LLM 调用次数已达上限")
                remaining_out = self.budget.remaining_output
                if remaining_out <= 0:
                    self._record_budget_exceeded(stage, chunk_index, "输出 token 预算已用尽")
                    raise BudgetExhausted("输出 token 预算已用尽")
                max_tokens = max(16, min(stage_cap, remaining_out))
                if stage == "repair":
                    if self.budget.repairs >= cfg.max_repairs:
                        raise BudgetExhausted("修复次数已达上限")
                    self.budget.repairs += 1

                self.budget.calls += 1
                attempt_no = retries + 1
                started = time.perf_counter()
                try:
                    (
                        content,
                        prompt_tokens,
                        completion_tokens,
                        finish_reason,
                        cache_hit_tokens,
                        cache_miss_tokens,
                    ) = await self._post(
                        endpoint, api_key, system, user, max_tokens, temperature
                    )
                except _HTTPFailure as failure:
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    self._record(
                        stage=stage,
                        chunk_index=chunk_index,
                        model=endpoint.model,
                        is_fallback=is_fallback,
                        attempt=attempt_no,
                        prompt_tokens=0,
                        completion_tokens=0,
                        latency_ms=latency_ms,
                        status=failure.status,
                        error_detail=failure.message,
                    )
                    last_failure = failure
                    can_retry = failure.retryable and retries < cfg.max_retries
                    if failure.status == "rate_limited" and failure.retry_after is not None:
                        if failure.retry_after > 30:
                            can_retry = False
                    if can_retry:
                        delay = (
                            failure.retry_after
                            if failure.retry_after is not None
                            else min(0.5 * (2 ** retries), 4.0)
                        )
                        await self.clock.sleep(float(delay))
                        retries += 1
                        continue
                    break

                latency_ms = int((time.perf_counter() - started) * 1000)
                self.budget.prompt_tokens += prompt_tokens
                self.budget.completion_tokens += completion_tokens
                if endpoint.model not in self.budget.models_used:
                    self.budget.models_used.append(endpoint.model)
                if finish_reason == "length":
                    self._record(
                        stage=stage,
                        chunk_index=chunk_index,
                        model=endpoint.model,
                        is_fallback=is_fallback,
                        attempt=attempt_no,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        latency_ms=latency_ms,
                        status="invalid_output",
                        error_detail=(
                            f"模型输出达到 max_tokens={max_tokens} 上限被截断（finish_reason=length）"
                        ),
                        cache_hit_tokens=cache_hit_tokens,
                        cache_miss_tokens=cache_miss_tokens,
                    )
                    raise LLMOutputError(
                        f"模型输出被截断（max_tokens={max_tokens}，finish_reason=length）",
                        raw_text=content,
                        truncated=True,
                    )
                text = content.strip()
                if text.startswith("```"):
                    lines = text.splitlines()
                    if lines and lines[0].startswith("```"):
                        lines = lines[1:]
                    if lines and lines[-1].strip() == "```":
                        lines = lines[:-1]
                    text = "\n".join(lines).strip()
                try:
                    data = json.loads(text)
                    result = schema_validator(data) if schema_validator is not None else data
                except Exception as exc:  # noqa: BLE001 - 包含 JSON 与 Schema 校验错误
                    self._record(
                        stage=stage,
                        chunk_index=chunk_index,
                        model=endpoint.model,
                        is_fallback=is_fallback,
                        attempt=attempt_no,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        latency_ms=latency_ms,
                        status="invalid_output",
                        error_detail=str(exc),
                        cache_hit_tokens=cache_hit_tokens,
                        cache_miss_tokens=cache_miss_tokens,
                    )
                    raise LLMOutputError(str(exc), raw_text=content) from exc

                self._record(
                    stage=stage,
                    chunk_index=chunk_index,
                    model=endpoint.model,
                    is_fallback=is_fallback,
                    attempt=attempt_no,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    latency_ms=latency_ms,
                    status="ok",
                    error_detail=None,
                    cache_hit_tokens=cache_hit_tokens,
                    cache_miss_tokens=cache_miss_tokens,
                )
                return result
            # 当前模型失败后尝试切换备用
            if not is_fallback and self._fallback_available():
                self._activate_fallback()
                continue
            break

        if isinstance(last_failure, LLMUnavailableError):
            raise last_failure
        raise LLMUnavailableError(str(last_failure) if last_failure else "所有模型均不可用")
