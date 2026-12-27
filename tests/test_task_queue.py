"""任务队列（FIFO 排队与取消）测试。"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app


def _wait_status(client: TestClient, task_id: str, statuses: tuple[str, ...], timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] in statuses:
            return data
        time.sleep(0.02)
    return data


def _install_blocking_executor(app):
    first_started = threading.Event()
    release_first = threading.Event()
    calls: list[str] = []

    async def fake_execute(task_id: str) -> str:
        calls.append(task_id)
        app.state.repo.update_task(task_id, status="collecting")
        if len(calls) == 1:
            first_started.set()
            await asyncio.to_thread(release_first.wait, 5)
        app.state.repo.update_task(
            task_id, status="report_ready", finished_at="2026-12-17T04:00:00Z"
        )
        return "report_ready"

    app.state.orchestrator.execute_task = fake_execute
    return first_started, release_first, calls


def test_tasks_queue_fifo_and_report_queue_position(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    first_started, release_first, calls = _install_blocking_executor(app)
    try:
        with TestClient(app) as client:
            first = client.post("/api/tasks", json={"keyword": "排队 一", "demo": True})
            assert first.status_code == 201, first.text
            first_id = first.json()["task_id"]
            assert first_started.wait(5)
            assert client.get(f"/api/tasks/{first_id}").json()["task"]["status"] == "collecting"

            second = client.post("/api/tasks", json={"keyword": "排队 二", "demo": True})
            assert second.status_code == 201, second.text
            second_id = second.json()["task_id"]
            assert second.json()["queue_position"] == 1
            second_api = client.get(f"/api/tasks/{second_id}").json()
            assert second_api["task"]["status"] == "pending"
            assert second_api["queue_position"] == 1

            third = client.post("/api/tasks", json={"keyword": "排队 三", "demo": True})
            assert third.status_code == 201, third.text
            third_id = third.json()["task_id"]
            assert third.json()["queue_position"] == 2
            assert app.state.runner.queued_ids == [second_id, third_id]

            release_first.set()
            for task_id in (first_id, second_id, third_id):
                data = _wait_status(client, task_id, ("report_ready",))
                assert data["task"]["status"] == "report_ready", data
            assert calls == [first_id, second_id, third_id]
    finally:
        release_first.set()


def test_cancel_queued_task_marks_cancelled_without_blocking_queue(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    first_started, release_first, calls = _install_blocking_executor(app)
    try:
        with TestClient(app) as client:
            first = client.post("/api/tasks", json={"keyword": "排队 一", "demo": True})
            assert first.status_code == 201, first.text
            first_id = first.json()["task_id"]
            assert first_started.wait(5)

            second = client.post("/api/tasks", json={"keyword": "排队 二", "demo": True})
            assert second.status_code == 201, second.text
            second_id = second.json()["task_id"]
            assert second.json()["queue_position"] == 1

            cancelled = client.post(f"/api/tasks/{second_id}/cancel")
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["cancel_mode"] == "queued"
            second_data = _wait_status(client, second_id, ("failed",))
            assert second_data["task"]["status"] == "failed"
            assert second_data["task"]["cancelled"] is True
            assert "排队时被取消" in (second_data["task"]["error_summary"] or "")
            assert app.state.runner.queued_ids == []

            release_first.set()
            first_data = _wait_status(client, first_id, ("report_ready",))
            assert first_data["task"]["status"] == "report_ready", first_data
            assert calls == [first_id]
    finally:
        release_first.set()
