"""报告痛点人工反馈与提示词版本统计测试。"""

from __future__ import annotations

import csv
import io
import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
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


def test_pain_feedback_lifecycle_and_usage_summary(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        data = _wait_for_task(client, task_id)
        assert data["task"]["status"] == "report_ready", data

        report = app.state.repo.get_report(task_id)
        assert report is not None
        doc = json.loads(report["json"])
        assert doc["prompt_version"] == "2026.12-v1"
        assert "提示词版本：2026.12-v1" in report["markdown"]
        assert len(doc["pain_points"]) >= 2

        page = client.get(f"/reports/{task_id}")
        assert page.status_code == 200
        assert "data-pain-feedback" in page.text
        assert 'data-pain-verdict="useful"' in page.text
        assert "提示词版本" in page.text and "2026.12-v1" in page.text
        assert "人工反馈：有用" in page.text

        first = client.post(
            f"/api/tasks/{task_id}/feedback",
            json={"pain_rank": 1, "verdict": "useful", "pain_title": "自定义标题"},
        )
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["feedback"]["verdict"] == "useful"
        assert body["feedback"]["prompt_version"] == "2026.12-v1"
        assert body["feedback"]["pain_title"] == "自定义标题"
        assert body["counts"] == {"useful": 1, "useless": 0}

        # 同一痛点改为无用：更新而不是新增
        second = client.post(
            f"/api/tasks/{task_id}/feedback",
            json={"pain_rank": 1, "verdict": "useless"},
        )
        assert second.status_code == 200, second.text
        assert second.json()["counts"] == {"useful": 0, "useless": 1}
        assert second.json()["feedback"]["pain_title"] == doc["pain_points"][0]["title"]

        third = client.post(
            f"/api/tasks/{task_id}/feedback",
            json={"pain_rank": 2, "verdict": "useful"},
        )
        assert third.status_code == 200, third.text
        assert third.json()["counts"] == {"useful": 1, "useless": 1}

        page = client.get(f"/reports/{task_id}")
        assert 'feedback-btn is-active' in page.text
        assert "有用 <strong>1</strong>" in page.text
        assert "无用 <strong>1</strong>" in page.text

        usage = client.get("/usage")
        assert usage.status_code == 200
        assert "提示词版本与人工反馈" in usage.text
        assert "2026.12-v1" in usage.text
        assert "报告数" in usage.text
        assert "平均痛点数" in usage.text
        assert "50.0%" in usage.text
        expected_avg = f"{round(float(len(doc['pain_points'])), 1)}"
        assert expected_avg in usage.text
        assert "/data/feedback-export" in usage.text

        export = client.get("/data/feedback-export")
        assert export.status_code == 200
        assert export.headers["content-type"].startswith("text/csv")
        assert "attachment" in export.headers["content-disposition"]
        export_rows = list(csv.reader(io.StringIO(export.content.decode("utf-8-sig"))))
        assert export_rows[0] == [
            "task_id",
            "keyword",
            "prompt_version",
            "pain_rank",
            "pain_title",
            "verdict",
            "updated_at",
        ]
        assert len(export_rows) == 3
        verdicts = {row[3]: row[5] for row in export_rows[1:]}
        assert verdicts == {"1": "useless", "2": "useful"}
        assert all(
            row[0] == task_id and row[1] == "宠物 出行" and row[2] == "2026.12-v1"
            for row in export_rows[1:]
        )

        deleted = client.delete(f"/api/tasks/{task_id}/feedback/2")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert deleted.json()["counts"] == {"useful": 0, "useless": 1}
        assert app.state.repo.list_pain_feedback(task_id)[0]["pain_rank"] == 1

        bad_verdict = client.post(
            f"/api/tasks/{task_id}/feedback",
            json={"pain_rank": 1, "verdict": "maybe"},
        )
        assert bad_verdict.status_code == 400
        bad_rank = client.post(
            f"/api/tasks/{task_id}/feedback",
            json={"pain_rank": 99, "verdict": "useful"},
        )
        assert bad_rank.status_code == 400
        missing = client.post(
            "/api/tasks/missing/feedback",
            json={"pain_rank": 1, "verdict": "useful"},
        )
        assert missing.status_code == 404

    # 删除任务时反馈随外键级联清理
    with app.state.db.connection() as conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    assert app.state.repo.pain_feedback_summary() == []


def test_feedback_without_report_returns_400(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    app.state.repo.create_task(
        task_id="task-noreport",
        keyword="宠物 出行",
        mode="collect",
        status="collected",
        params_json="{}",
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/tasks/task-noreport/feedback",
            json={"pain_rank": 1, "verdict": "useful"},
        )
        assert resp.status_code == 400
        assert "尚未生成报告" in resp.json()["detail"]
