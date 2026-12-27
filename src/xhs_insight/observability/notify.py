"""任务提醒：可选 Webhook（JSON POST），不配置时保持静默。"""

from __future__ import annotations

import os
import re
from typing import Any

import httpx

_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


class WebhookNotifier:
    def __init__(
        self,
        settings: Any,
        logger: Any,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.logger = logger
        self.transport = transport
        raw = str(getattr(settings.notifications, "webhook_url", "") or "").strip()
        match = _ENV_REF_RE.match(raw)
        if match:
            raw = os.environ.get(match.group(1), "").strip()
        self.url = raw

    @property
    def configured(self) -> bool:
        return bool(self.url)

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.configured:
            return {"sent": False, "skipped": True, "reason": "未配置 Webhook"}
        try:
            async with httpx.AsyncClient(
                timeout=float(self.settings.notifications.timeout_s),
                transport=self.transport,
            ) as client:
                response = await client.post(self.url, json=payload)
            ok = 200 <= response.status_code < 300
            result: dict[str, Any] = {
                "sent": ok,
                "status_code": response.status_code,
                "url": self.url,
            }
            if not ok:
                result["error"] = f"Webhook 返回 HTTP {response.status_code}"
        except Exception as exc:  # noqa: BLE001
            result = {
                "sent": False,
                "url": self.url,
                "error": f"{type(exc).__name__}: {exc}"[:200],
            }
        try:
            self.logger.log(
                "notification_sent" if result.get("sent") else "notification_failed",
                event=payload.get("event"),
                task_id=payload.get("task_id"),
                status=payload.get("status"),
                error=result.get("error"),
            )
        except Exception:  # noqa: BLE001
            pass
        return result
