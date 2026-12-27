"""关键词库与概览预填关键词测试。"""

from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app


def _wait_report_ready(client: TestClient, task_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] not in ("pending", "collecting", "analyzing"):
            return data
        time.sleep(0.05)
    return data


def test_keyword_library_aggregates_tasks_reports_and_watch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    repo.create_task(
        task_id="task-older",
        keyword="宠物 出行",
        mode="collect",
        status="failed",
        params_json="{}",
    )
    with app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE tasks SET created_at = '2026-12-10T00:00:00Z' WHERE id = 'task-older'"
        )
    repo.create_watch_rule(
        rule_id="rule-camp",
        name="露营观察",
        keyword="露营 装备",
        params_json="{}",
        interval_minutes=1440,
        enabled=True,
        next_run_at="2099-01-01T00:00:00Z",
    )
    with TestClient(app) as client:
        created = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        data = _wait_report_ready(client, task_id)
        assert data["task"]["status"] == "report_ready", data

        library = repo.list_keyword_library()
        by_keyword = {item["keyword"]: item for item in library}
        assert by_keyword["宠物 出行"]["task_count"] == 2
        assert by_keyword["宠物 出行"]["report_count"] == 1
        assert by_keyword["宠物 出行"]["latest_task"]["id"] == task_id
        assert by_keyword["宠物 出行"]["latest_report_task_id"] == task_id

        page = client.get("/keywords")
        assert page.status_code == 200
        assert "关键词库" in page.text
        assert "宠物 出行" in page.text
        assert "露营 装备" in page.text
        assert "已订阅" in page.text
        assert "未订阅" in page.text
        assert f"/reports/{task_id}" in page.text
        assert "/?keyword=" in page.text
        assert "/trends?keyword=" in page.text

        home = client.get("/?keyword=%E5%AE%A0%E7%89%A9%20%E5%87%BA%E8%A1%8C")
        assert home.status_code == 200
        assert 'value="宠物 出行"' in home.text
