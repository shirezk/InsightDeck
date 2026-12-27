"""多平台任务缺失平台补采（续跑）测试。"""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.config import SourceConfig
from xhs_insight.web.app import create_app

SOURCES = [
    {"id": "demo_xhs", "type": "fixture", "enabled": True, "priority": 0, "platform": "xiaohongshu"},
    {
        "id": "broken_bili",
        "type": "mcp",
        "enabled": True,
        "priority": 1,
        "platform": "bilibili",
        "transport": "http",
        "url": "http://127.0.0.1:9/mcp",
        "tools_allowlist": ["search_feeds"],
        "timeout_s": 1,
    },
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]


def _wait_state(client: TestClient, task_id: str, predicate, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if predicate(data):
            return data
        time.sleep(0.05)
    return data


def test_supplement_failed_platform_and_reanalyze(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(
        tmp_path,
        sources=SOURCES,
        resilience={
            "retry": {"max_attempts": 1, "base_delay_ms": 1, "max_delay_ms": 1, "jitter_ms": 0},
            "rate_limit": {"per_source": {"min_interval_ms": 0, "max_random_delay_ms": 0}},
        },
    )
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post(
            "/api/tasks",
            json={
                "keyword": "宠物 出行",
                "platforms": ["xiaohongshu", "bilibili"],
                "mode": "collect",
            },
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        data = _wait_state(
            client,
            task_id,
            lambda item: item["task"]["status"] not in ("pending", "collecting", "analyzing"),
        )
        task = data["task"]
        assert task["status"] == "collected", task
        stats = {row["platform"]: row for row in task["platform_stats"]}
        assert stats["xiaohongshu"]["status"] == "ok"
        assert stats["bilibili"]["status"] == "failed"
        assert task["notes_count"] == 14

        detail = client.get(f"/tasks/{task_id}")
        assert detail.status_code == 200
        assert "补采缺失平台" in detail.text
        assert 'data-action="supplement"' in detail.text
        assert 'data-platforms="bilibili"' in detail.text

        # 模拟修复 B站：停用故障源并加入可用的 fixture 源
        app.state.settings.source("broken_bili").enabled = False
        app.state.settings.sources.append(
            SourceConfig(
                id="demo_bili_recovered",
                type="fixture",
                enabled=True,
                priority=2,
                platform="bilibili",
            )
        )
        # enabled 优先级保持唯一（demo_xhs 0, demo_bili_recovered 2, manual 9）
        supplemented = client.post(
            f"/api/tasks/{task_id}/supplement", json={"platforms": ["bilibili"]}
        )
        assert supplemented.status_code == 200, supplemented.text
        assert supplemented.json()["platforms"] == ["bilibili"]

        finished = _wait_state(
            client,
            task_id,
            lambda item: item["task"]["status"] == "collected"
            and any(
                row["platform"] == "bilibili" and row["status"] == "ok"
                for row in item["task"]["platform_stats"]
            )
            and item["task"]["notes_count"] == 28,
        )
        final_task = finished["task"]
        assert final_task["status"] == "collected", final_task
        final_stats = {row["platform"]: row for row in final_task["platform_stats"]}
        assert final_stats["xiaohongshu"]["status"] == "ok"
        assert final_stats["bilibili"]["status"] == "ok"
        assert final_stats["bilibili"]["notes"] == 14
        assert final_task["notes_count"] == 28
        assert "demo_bili_recovered" in (final_task.get("source_used") or "")
        attempts = app.state.repo.list_attempts(task_id)
        assert any(
            item["source_id"] == "demo_bili_recovered" and item["outcome"] == "success"
            for item in attempts
        )
        # 临时补采任务已清理，仅保留原任务
        assert len(app.state.repo.list_tasks(keyword="宠物 出行")) == 1

        analyze = client.post(f"/api/tasks/{task_id}/analyze", json={"force": False})
        assert analyze.status_code == 200, analyze.text
        reported = _wait_state(
            client,
            task_id,
            lambda item: item["task"]["status"] in ("report_ready", "partial_report"),
        )
        assert reported["task"]["status"] in ("report_ready", "partial_report")
        report = app.state.repo.get_report(task_id)
        assert report is not None
        doc = json.loads(report["json"])
        report_stats = {row["platform"]: row for row in doc["platform_stats"]}
        assert report_stats["bilibili"]["status"] == "ok"
        assert report_stats["bilibili"]["notes"] == 14
        assert report_stats["xiaohongshu"]["status"] == "ok"

        # 所有平台达标后默认补采被拒绝
        nothing = client.post(f"/api/tasks/{task_id}/supplement", json={})
        assert nothing.status_code == 400
        assert "无需补采" in nothing.json()["detail"]
        invalid = client.post(
            f"/api/tasks/{task_id}/supplement", json={"platforms": ["weibo"]}
        )
        assert invalid.status_code == 400
        assert "不在原任务平台列表" in invalid.json()["detail"]

    with TestClient(app) as client:
        missing_resp = client.post("/api/tasks/not-exist/supplement", json={})
        assert missing_resp.status_code == 404


def test_supplement_rejects_demo_and_running_tasks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    app.state.repo.create_task(
        task_id="task-demo",
        keyword="宠物 出行",
        mode="run",
        status="report_ready",
        params_json=json.dumps({"keyword": "宠物 出行", "demo_mode": True}),
    )
    app.state.repo.create_task(
        task_id="task-running",
        keyword="宠物 出行",
        mode="run",
        status="collecting",
        params_json=json.dumps(
            {"keyword": "宠物 出行", "platforms": ["xiaohongshu", "bilibili"]}
        ),
    )
    with TestClient(app) as client:
        demo = client.post("/api/tasks/task-demo/supplement", json={})
        assert demo.status_code == 400
        assert "演示任务" in demo.json()["detail"]
        running = client.post("/api/tasks/task-running/supplement", json={})
        assert running.status_code == 400
        assert "正在运行" in running.json()["detail"]
