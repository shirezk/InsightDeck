"""报告后补充导入与报告中心筛选测试。"""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app


def _wait_report(client: TestClient, task_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] not in ("pending", "collecting", "analyzing"):
            return data
        time.sleep(0.05)
    return data


def test_manual_import_allowed_after_report_ready(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        finished = _wait_report(client, task_id)
        assert finished["task"]["status"] in ("report_ready", "partial_report")
        assert app.state.repo.get_report(task_id) is not None

        csv_text = (
            "content,like_count\n"
            "抖音：宠物出行酒店太难订，写着宠物友好到店又拒收,30\n"
            "抖音：托运价格不透明，中介临时加价,22\n"
        )
        imported = client.post(
            f"/api/tasks/{task_id}/import",
            files={"file": ("douyin.csv", csv_text.encode("utf-8"), "text/csv")},
            data={"format": "auto", "platform": "douyin"},
        )
        assert imported.status_code == 200, imported.text
        after = client.get(f"/api/tasks/{task_id}").json()["task"]
        assert after["status"] == "collected"
        assert "重新分析" in (after["error_summary"] or "")
        stats = {row["platform"]: row for row in after["platform_stats"]}
        assert "douyin" in stats

        detail = client.get(f"/tasks/{task_id}")
        assert detail.status_code == 200
        assert f"/import?task_id={task_id}" in detail.text
        assert "重新分析并更新报告" in detail.text

        import_page = client.get(f"/import?task_id={task_id}")
        assert import_page.status_code == 200
        assert f'value="{task_id}"' in import_page.text


def test_reports_page_filters_by_keyword_and_status(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        task_ids = {}
        for keyword in ("宠物 出行", "露营 装备"):
            created = client.post("/api/tasks", json={"keyword": keyword, "demo": True})
            assert created.status_code == 201, created.text
            task_id = created.json()["task_id"]
            _wait_report(client, task_id)
            task_ids[keyword] = task_id

        filtered = client.get("/reports", params={"q": "宠物"})
        assert filtered.status_code == 200
        assert "宠物 出行" in filtered.text
        assert "露营 装备" not in filtered.text
        assert "筛选" in filtered.text

        complete = client.get("/reports", params={"status": "complete"})
        assert complete.status_code == 200
        assert "完整报告" in complete.text

        empty = client.get("/reports", params={"q": "完全不存在的关键词"})
        assert empty.status_code == 200
        assert "当前筛选条件下没有报告" in empty.text
