"""阶段 D3 抖音/知乎手动导入平台兜底测试。"""

from __future__ import annotations

import json
import time

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app

MULTI_SOURCES = [
    {"id": "demo_xhs", "type": "fixture", "enabled": True, "priority": 0, "platform": "xiaohongshu"},
    {"id": "demo_bili", "type": "fixture", "enabled": True, "priority": 1, "platform": "bilibili"},
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]


def _wait_for_status(client: TestClient, task_id: str, statuses: tuple[str, ...], timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    data = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] in statuses:
            return data
        time.sleep(0.05)
    return data


def test_manual_fallback_platforms_and_import_platform_selection(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=MULTI_SOURCES)
    app = create_app(settings)
    with TestClient(app) as client:
        platforms = client.get("/api/platforms").json()["platforms"]
        rows = {row["id"]: row for row in platforms}
        assert rows["xiaohongshu"]["available"] is True
        assert rows["douyin"]["available"] is True
        assert rows["douyin"]["mode"] == "manual"
        assert rows["zhihu"]["available"] is True
        assert rows["zhihu"]["mode"] == "manual"
        assert rows["weibo"]["available"] is False

        home = client.get("/")
        assert "手动导入兜底" in home.text

        # 只选抖音：允许创建任务，但需要人工导入
        created = client.post(
            "/api/tasks",
            json={"keyword": "宠物 出行", "platforms": ["douyin"], "mode": "collect"},
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        waiting = _wait_for_status(client, task_id, ("needs_manual_input", "failed", "collected"))
        task = waiting["task"]
        assert task["status"] == "needs_manual_input"
        assert task["platforms"] == ["douyin"]
        assert task["platform_stats"][0]["platform"] == "douyin"
        assert task["platform_stats"][0]["status"] == "failed"

        detail = client.get(f"/tasks/{task_id}")
        assert detail.status_code == 200
        assert "手动导入" in detail.text

        import_page = client.get(f"/import?task_id={task_id}")
        assert import_page.status_code == 200
        assert 'data-platforms="douyin"' in import_page.text
        assert "数据归属平台" in import_page.text
        assert "/import/template.csv" in import_page.text

        template = client.get("/import/template.csv")
        assert template.status_code == 200
        assert template.headers["content-type"].startswith("text/csv")
        assert template.content.decode("utf-8-sig").splitlines()[0].startswith("note_id,comment_id,content")

        csv_text = (
            "comment_id,note_id,content,like_count\n"
            'd1,douyin_note_1,"抖音评论区：宠物托运报价太乱，问了三家都不一样",88\n'
            'd2,douyin_note_1,"带狗坐高铁只能托运，流程一点都不透明",45\n'
            'd3,douyin_note_1,"希望有人整理一份宠物出行避坑清单",12\n'
        )
        imported = client.post(
            f"/api/tasks/{task_id}/import",
            files={"file": ("douyin_comments.csv", csv_text.encode("utf-8"), "text/csv")},
            data={"format": "auto"},
        )
        assert imported.status_code == 200, imported.text
        assert imported.json()["comments_imported"] == 3

        after = client.get(f"/api/tasks/{task_id}").json()["task"]
        assert after["status"] == "collected"
        stats = {row["platform"]: row for row in after["platform_stats"]}
        assert "douyin" in stats
        assert stats["douyin"]["notes"] == 1
        assert stats["douyin"]["comments"] == 3
        notes = app.state.repo.load_notes(task_id)
        assert notes[0].platform == "douyin"
        comments = app.state.repo.load_comments(task_id)
        assert {comment.platform for comment in comments} == {"douyin"}

        # 导入后分析可生成带抖音平台分解的报告
        analyze = client.post(f"/api/tasks/{task_id}/analyze", json={"force": False})
        assert analyze.status_code == 200, analyze.text
        finished = _wait_for_status(client, task_id, ("partial_report", "report_ready"))
        assert finished["task"]["status"] == "partial_report"
        report = app.state.repo.get_report(task_id)
        assert report is not None
        doc = json.loads(report["json"])
        assert {row["platform"] for row in doc["platform_stats"]} == {"douyin"}
        assert "抖音" in report["markdown"]

        invalid = client.post(
            f"/api/tasks/{task_id}/import",
            files={"file": ("x.csv", b"content\nfoo\n", "text/csv")},
            data={"format": "auto", "platform": "unknown_platform"},
        )
        assert invalid.status_code == 400


def test_multi_platform_auto_plus_manual_douyin(tmp_path) -> None:
    settings = make_settings(tmp_path, sources=MULTI_SOURCES)
    app = create_app(settings)
    repo = app.state.repo
    with TestClient(app) as client:
        created = client.post(
            "/api/tasks",
            json={
                "keyword": "宠物 出行",
                "platforms": ["xiaohongshu", "douyin"],
                "mode": "collect",
            },
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        collected = _wait_for_status(client, task_id, ("collected", "needs_manual_input", "failed"))
        task = collected["task"]
        assert task["status"] == "collected"
        stats_before = {row["platform"]: row for row in task["platform_stats"]}
        assert stats_before["xiaohongshu"]["status"] == "ok"
        assert stats_before["douyin"]["status"] == "failed"
        assert stats_before["douyin"]["notes"] == 0

        # 补充导入抖音数据，指定 platform=douyin
        csv_text = (
            "content,like_count\n"
            "抖音：宠物出行酒店太难订，写了宠物友好到店又拒收,30\n"
            "抖音：托运价格不透明，中介临时加价,22\n"
        )
        imported = client.post(
            f"/api/tasks/{task_id}/import",
            files={"file": ("douyin.csv", csv_text.encode("utf-8"), "text/csv")},
            data={"format": "auto", "platform": "douyin"},
        )
        assert imported.status_code == 200, imported.text

        detail = client.get(f"/api/tasks/{task_id}").json()["task"]
        assert detail["status"] == "collected"
        stats_after = {row["platform"]: row for row in detail["platform_stats"]}
        assert set(stats_after) == {"xiaohongshu", "douyin"}
        assert stats_after["douyin"]["notes"] == 1
        assert stats_after["douyin"]["comments"] == 2
        assert stats_after["xiaohongshu"]["notes"] == 14

        notes = repo.load_notes(task_id)
        assert {note.platform for note in notes} == {"xiaohongshu", "douyin"}
        comments = repo.load_comments(task_id)
        assert any(c.platform == "douyin" and "临时加价" in c.content for c in comments)
