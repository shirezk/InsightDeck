import time

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.models import CollectRequest
from xhs_insight.web.app import create_app


def _wait_for_task(client: TestClient, task_id: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    data = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] not in ("pending", "collecting", "analyzing"):
            return data
        time.sleep(0.05)
    return data


def test_web_pages_demo_flow_downloads_health_and_import(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert "把评论区里的抱怨" in home.text
        assert client.get("/tasks").status_code == 200
        assert client.get("/health").status_code == 200
        assert client.get("/import").status_code == 200
        assert client.get("/static/app.css").status_code == 200

        created = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]

        data = _wait_for_task(client, task_id)
        assert data["task"]["status"] == "report_ready", data
        assert data["task"]["degraded"] == 0
        assert data["pain_points_count"] >= 5
        assert data["report_status"] == "complete"

        detail = client.get(f"/tasks/{task_id}")
        assert detail.status_code == 200
        assert "痛点排行榜" in detail.text
        assert "宠物" in detail.text

        report_page = client.get(f"/reports/{task_id}")
        assert report_page.status_code == 200
        assert "痛点机会报告" in report_page.text
        assert "机会与内容选题建议" in report_page.text

        md = client.get(f"/reports/{task_id}/download/md")
        assert md.status_code == 200
        assert "# 宠物 出行" in md.text
        js = client.get(f"/reports/{task_id}/download/json")
        assert js.status_code == 200
        assert js.json()["status"] == "complete"

        listed = client.get("/tasks").text
        assert "宠物 出行" in listed

        reset = client.post("/api/health/reset/xpzouying_xhs")
        assert reset.status_code == 200
        assert reset.json()["snapshot"]["state"] == "CLOSED"

        reset_limit = client.post("/api/health/reset-rate-limit/xpzouying_xhs")
        assert reset_limit.status_code == 200
        assert reset_limit.json()["usage"] == {"minute": 0, "hour": 0, "day": 0}

        health_api = client.get("/api/health")
        assert health_api.status_code == 200
        assert any(row["source_id"] == "demo_xhs" for row in health_api.json()["sources"])

        # 手动导入 API：直接构造一个 needs_manual_input 任务
        task2 = app.state.orchestrator.prepare_task(
            CollectRequest(keyword="手动导入测试", quality_gate=settings.quality_gate),
            mode="run",
        )
        app.state.repo.update_task(
            task2["id"], status="needs_manual_input", degraded=1, fallback_reason="ALL_SOURCES_FAILED"
        )
        csv_text = (
            "note_id,comment_id,content,like_count,created_at,author\n"
            ',,"带狗坐高铁不让进车厢，只能办托运",128,2026-11-02,"小猫"\n'
            ',,"晕车药根本喂不进去，一路吐了三次",64,2026-11-03,"阿黄"\n'
        )
        imported = client.post(
            f"/api/tasks/{task2['id']}/import",
            files={"file": ("comments.csv", csv_text.encode("utf-8"), "text/csv")},
            data={"format": "auto"},
        )
        assert imported.status_code == 200, imported.text
        body = imported.json()
        assert body["comments_imported"] == 2
        assert body["status"] == "collected"
        t2 = client.get(f"/api/tasks/{task2['id']}").json()["task"]
        assert t2["status"] == "collected"
        assert "manual_import" in (t2["source_used"] or "")

        bad = client.post(f"/api/tasks/{task2['id']}/import", data={"format": "auto"})
        assert bad.status_code == 400

        missing = client.get("/api/tasks/not-exist")
        assert missing.status_code == 404
