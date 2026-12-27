"""阶段 D1 提醒渠道测试：Webhook 通知、测试接口与页面。"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
from fastapi.testclient import TestClient

from tests.conftest import default_request, make_runtime, make_settings
from xhs_insight.observability.notify import WebhookNotifier
from xhs_insight.web.app import create_app


def _wait_for_task(client: TestClient, task_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    data = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] not in ("pending", "collecting", "analyzing"):
            return data
        time.sleep(0.05)
    return data


def test_webhook_notifies_terminal_tasks_and_skips_others(tmp_path) -> None:
    runtime = make_runtime(
        tmp_path,
        notifications={"webhook_url": "http://notify.test/hook", "timeout_s": 3},
    )
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    runtime.orchestrator.notifier = WebhookNotifier(
        runtime.settings,
        runtime.orchestrator.logger,
        transport=httpx.MockTransport(handler),
    )
    request = default_request(runtime.settings, keyword="宠物 出行", demo_mode=True)
    task = runtime.orchestrator.prepare_task(request, mode="run")
    asyncio.run(runtime.orchestrator.execute_task(task["id"]))

    result = asyncio.run(runtime.orchestrator.notify_task(task["id"]))
    assert result is not None and result["sent"] is True
    assert len(captured) == 1
    payload = captured[0]
    assert payload["event"] == "task_finished"
    assert payload["task_id"] == task["id"]
    assert payload["keyword"] == "宠物 出行"
    assert payload["status"] == "report_ready"
    assert payload["report_url"].endswith(f"/reports/{task['id']}")
    assert payload["task_url"].endswith(f"/tasks/{task['id']}")

    # 非终态 / 已取消任务不发送
    pending = runtime.orchestrator.prepare_task(request, mode="run")
    assert asyncio.run(runtime.orchestrator.notify_task(pending["id"])) is None
    runtime.repo.update_task(
        pending["id"], status="failed", cancelled=1, error_summary="任务已手动取消"
    )
    assert asyncio.run(runtime.orchestrator.notify_task(pending["id"])) is None
    assert len(captured) == 1

    # 未配置 Webhook 时跳过且不报错
    runtime_unconfigured = make_runtime(tmp_path / "unconfigured")
    assert runtime_unconfigured.orchestrator.notifier.configured is False
    skipped = asyncio.run(runtime_unconfigured.orchestrator.test_notification())
    assert skipped["sent"] is False and skipped["skipped"] is True

    # 关闭失败提醒后，失败任务不发送
    runtime_quiet = make_runtime(
        tmp_path / "quiet",
        notifications={"webhook_url": "http://notify.test/hook", "notify_on_failure": False},
    )
    runtime_quiet.orchestrator.notifier = WebhookNotifier(
        runtime_quiet.settings,
        runtime_quiet.orchestrator.logger,
        transport=httpx.MockTransport(handler),
    )
    failed = runtime_quiet.orchestrator.prepare_task(request, mode="run")
    runtime_quiet.repo.update_task(failed["id"], status="failed", error_summary="测试失败")
    assert asyncio.run(runtime_quiet.orchestrator.notify_task(failed["id"])) is None


def test_watch_page_and_webhook_integration(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(
        tmp_path,
        notifications={"webhook_url": "http://notify.test/hook", "timeout_s": 3},
    )
    app = create_app(settings)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    app.state.orchestrator.notifier = WebhookNotifier(
        settings,
        app.state.orchestrator.logger,
        transport=httpx.MockTransport(handler),
    )
    with TestClient(app) as client:
        watch = client.get("/watch")
        assert watch.status_code == 200
        assert "任务提醒渠道" in watch.text
        assert "Webhook 已配置" in watch.text
        assert "发送测试提醒" in watch.text

        test_send = client.post("/api/notifications/test")
        assert test_send.status_code == 200
        body = test_send.json()
        assert body["configured"] is True
        assert body["result"]["sent"] is True
        assert captured[-1]["event"] == "test"

        created = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        data = _wait_for_task(client, task_id)
        assert data["task"]["status"] == "report_ready"

        deadline = time.time() + 5
        task_events = []
        while time.time() < deadline:
            task_events = [item for item in captured if item.get("task_id") == task_id]
            if task_events:
                break
            time.sleep(0.05)
        assert task_events, "任务完成后应通过 TaskRunner 触发 Webhook"
        assert task_events[-1]["status"] == "report_ready"
        assert task_events[-1]["keyword"] == "宠物 出行"
