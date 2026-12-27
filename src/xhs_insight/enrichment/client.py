"""DeepSeek 网页搜索与抓取 API 客户端。"""

from __future__ import annotations

import asyncio
import json
import random
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from .models import WebApiError, WebFetchResult, WebSearchResult

_STATUS_CODE_MAP: dict[int, tuple[str, bool]] = {
    400: ("invalid_request", False),
    401: ("auth_failed", False),
    402: ("billing_insufficient", False),
    403: ("forbidden", False),
    404: ("not_found", False),
    408: ("timeout", True),
    413: ("payload_too_large", False),
    429: ("rate_limited", True),
    500: ("upstream_error", True),
    502: ("upstream_error", True),
    503: ("upstream_error", True),
    504: ("upstream_timeout", True),
}


def _error_message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except Exception:  # noqa: BLE001
        return (response.text or "").strip()[:300]
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or "").strip()[:300]
        if error:
            return str(error)[:300]
    return (response.text or "").strip()[:300]


class DeepSeekWebClient:
    """封装 `POST /v1/tools/search` 与 `POST /v1/tools/fetch`。

    只做协议层工作：鉴权、参数校验、错误码映射与有限重试；业务筛选和缓存由上层处理。
    """

    SEARCH_PATH = "/v1/tools/search"
    FETCH_PATH = "/v1/tools/fetch"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        timeout_s: float = 10.0,
        retry_max: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        jitter: Callable[[], float] | None = None,
    ) -> None:
        self.api_key = str(api_key or "").strip()
        self.base_url = (base_url or "https://api.deepseek.com").rstrip("/")
        self.timeout_s = float(timeout_s)
        self.retry_max = max(0, int(retry_max))
        self._sleep = sleep or asyncio.sleep
        self._jitter = jitter or (lambda: random.uniform(0.0, 0.2))
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout_s,
            transport=transport,
        )
        self.request_count = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "DeepSeekWebClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    def _delay(self, attempt: int) -> float:
        base = 0.6 if attempt == 0 else 1.5
        return base + max(0.0, float(self._jitter()))

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.api_key:
            raise WebApiError("missing_api_key", "未配置 DeepSeek API Key")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        last_error: WebApiError | None = None
        for attempt in range(self.retry_max + 1):
            error: WebApiError | None = None
            try:
                self.request_count += 1
                response = await self._client.post(path, json=payload, headers=headers)
            except httpx.TimeoutException as exc:
                error = WebApiError("timeout", str(exc) or "请求超时", retryable=True)
            except httpx.RequestError as exc:
                error = WebApiError("network_error", str(exc) or "网络请求失败", retryable=True)
            else:
                status = int(response.status_code)
                if status == 200:
                    try:
                        data = response.json()
                    except ValueError as exc:
                        raise WebApiError("invalid_response", f"响应不是合法 JSON：{exc}") from exc
                    if not isinstance(data, dict):
                        raise WebApiError("invalid_response", "响应 JSON 结构不是对象")
                    return data
                code, retryable = _STATUS_CODE_MAP.get(
                    status, ("http_error", status >= 500 or status == 429)
                )
                error = WebApiError(
                    code,
                    _error_message(response) or f"HTTP {status}",
                    status_code=status,
                    retryable=retryable,
                )
            last_error = error
            if error is None or not error.retryable or attempt >= self.retry_max:
                break
            await self._sleep(self._delay(attempt))
        raise last_error or WebApiError("unknown_error", "DeepSeek 网页接口调用失败")

    async def search(
        self,
        query: str,
        *,
        count: int = 5,
        need_content: bool = False,
        ori_question: str | None = None,
        localization: str | None = None,
    ) -> list[WebSearchResult]:
        cleaned = " ".join(str(query or "").split())
        if not cleaned:
            raise WebApiError("invalid_request", "搜索词不能为空")
        clamped_count = max(1, min(50, int(count or 5)))
        payload: dict[str, Any] = {
            "query": cleaned[:10000],
            "count": clamped_count,
            "need_content": bool(need_content),
        }
        if ori_question:
            payload["ori_question"] = str(ori_question).strip()[:10000]
        if localization:
            payload["localization"] = str(localization).strip()
        data = await self._post(self.SEARCH_PATH, payload)
        results = data.get("results")
        if not isinstance(results, list):
            return []
        parsed: list[WebSearchResult] = []
        for raw in results:
            item = WebSearchResult.from_api(raw)
            if item is not None:
                parsed.append(item)
        return parsed

    async def fetch(self, url: str) -> WebFetchResult:
        raw_url = str(url or "").strip()
        if len(raw_url) > 8192:
            raise WebApiError("invalid_request", "URL 长度不能超过 8192")
        parts = urlsplit(raw_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise WebApiError("invalid_request", "仅支持带 host 的 HTTP/HTTPS URL")
        if parts.username or parts.password:
            raise WebApiError("invalid_request", "URL 不能携带用户名或密码")
        data = await self._post(self.FETCH_PATH, {"url": raw_url})
        return WebFetchResult(
            url=raw_url,
            title=str(data.get("title") or "").strip(),
            content=str(data.get("content") or "").strip(),
        )


__all__ = ["DeepSeekWebClient"]
