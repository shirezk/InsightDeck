"""事件日志查看测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app


def test_event_logger_recent_and_api(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    logger = app.state.orchestrator.logger
    logger.log("task_started", task_id="t1", keyword="宠物 出行")
    logger.log("source_attempt", task_id="t1", source_id="demo_xhs", outcome="success")
    logger.log("task_started", task_id="t2", keyword="小个子 穿搭")

    recent = logger.recent(limit=10)
    assert len(recent) >= 3
    assert recent[0]["event"] == "task_started"
    assert "task_id=t2" in recent[0]["detail"]
    assert recent[0]["ts"]

    only_started = logger.recent(limit=10, event="task_started")
    assert len(only_started) >= 2
    assert all(item["event"] == "task_started" for item in only_started)
    assert len(logger.recent(limit=1)) == 1

    with TestClient(app) as client:
        page = client.get("/data")
        assert page.status_code == 200
        assert "最近事件日志" in page.text
        assert "source_attempt" in page.text
        assert "运行配置概览" in page.text
        assert "deepseek-flash" in page.text
        assert "提示词版本" in page.text
        assert "2026.12-v1" in page.text

        api = client.get("/api/logs?limit=5&event=source_attempt")
        assert api.status_code == 200
        rows = api.json()["logs"]
        assert rows and all(row["event"] == "source_attempt" for row in rows)
