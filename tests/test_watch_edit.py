"""订阅规则编辑（PUT）测试。"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.resilience.clock import FakeClock
from xhs_insight.web.app import create_app

MULTI_SOURCES = [
    {"id": "demo_xhs", "type": "fixture", "enabled": True, "priority": 0, "platform": "xiaohongshu"},
    {"id": "demo_bili", "type": "fixture", "enabled": True, "priority": 1, "platform": "bilibili"},
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]


def test_update_watch_rule_and_render_edit_controls(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    clock = FakeClock(datetime(2026, 12, 17, 4, 0, tzinfo=timezone.utc))
    settings = make_settings(tmp_path, sources=MULTI_SOURCES)
    app = create_app(settings, clock=clock)
    with TestClient(app) as client:
        created = client.post(
            "/api/watch-rules",
            json={
                "name": "旧规则",
                "keyword": "宠物 出行",
                "interval_minutes": 60,
                "max_notes": 10,
                "platforms": ["xiaohongshu"],
            },
        )
        assert created.status_code == 201, created.text
        rule_id = created.json()["rule"]["id"]

        updated = client.put(
            f"/api/watch-rules/{rule_id}",
            json={
                "name": "新规则",
                "keyword": "露营 装备",
                "interval_minutes": 120,
                "max_notes": 5,
                "platforms": ["xiaohongshu", "bilibili"],
                "enabled": False,
            },
        )
        assert updated.status_code == 200, updated.text
        rule = updated.json()["rule"]
        assert rule["name"] == "新规则"
        assert rule["keyword"] == "露营 装备"
        assert rule["interval_minutes"] == 120
        assert rule["interval_label"] == "每 2 小时"
        assert rule["params"]["max_notes"] == 5
        assert rule["params"]["source_policy"] == "multi_platform"
        assert rule["platforms"] == ["xiaohongshu", "bilibili"]
        assert rule["platform_labels"] == ["小红书", "B站"]
        assert rule["enabled"] is False
        stored = app.state.repo.get_watch_rule(rule_id)
        assert stored["next_run_at"] == "2026-12-17T06:00:00Z"

        page = client.get("/watch")
        assert page.status_code == 200
        assert "新规则" in page.text
        assert "露营 装备" in page.text
        assert 'data-watch-edit="' + rule_id + '"' in page.text
        assert 'data-watch-platforms="xiaohongshu,bilibili"' in page.text
        assert 'id="watchMaxCommentsPerNote"' in page.text
        assert 'id="watchMaxTotalComments"' in page.text
        assert 'data-watch-quota-platform="xiaohongshu"' in page.text
        assert "watchCancelEdit" in page.text

        # 不可用平台被拒绝，原规则不被修改
        rejected = client.put(
            f"/api/watch-rules/{rule_id}",
            json={"keyword": "露营 装备", "platforms": ["weibo"]},
        )
        assert rejected.status_code == 400
        assert app.state.repo.get_watch_rule(rule_id)["keyword"] == "露营 装备"

        # 演示模式忽略平台选择
        demo = client.put(
            f"/api/watch-rules/{rule_id}",
            json={"keyword": "露营 装备", "platforms": ["weibo"], "demo": True},
        )
        assert demo.status_code == 200, demo.text
        assert demo.json()["rule"]["platforms"] == []
        assert demo.json()["rule"]["params"]["demo_mode"] is True

        missing = client.put("/api/watch-rules/not-exist", json={"keyword": "任意"})
        assert missing.status_code == 404


def test_watch_rule_platform_quotas_and_manual_run_queues(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=MULTI_SOURCES)
    app = create_app(settings)
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    async def fake_execute(task_id: str) -> str:
        calls.append(task_id)
        app.state.repo.update_task(task_id, status="collecting")
        if len(calls) == 1:
            started.set()
            await asyncio.to_thread(release.wait, 5)
        app.state.repo.update_task(
            task_id, status="report_ready", finished_at="2026-12-17T04:00:00Z"
        )
        return "report_ready"

    app.state.orchestrator.execute_task = fake_execute
    try:
        with TestClient(app) as client:
            created_rule = client.post(
                "/api/watch-rules",
                json={
                    "name": "配额观察",
                    "keyword": "宠物 出行",
                    "interval_minutes": 1440,
                    "max_notes": 10,
                    "platforms": ["xiaohongshu", "bilibili"],
                    "platform_quotas": {
                        "BILIBILI": {"max_notes": 4, "min_quality_score": 90},
                        "weibo": {"max_notes": 2},
                    },
                },
            )
            assert created_rule.status_code == 201, created_rule.text
            rule = created_rule.json()["rule"]
            stored_rule = app.state.repo.get_watch_rule(rule["id"])
            stored_params = json.loads(stored_rule["params_json"])
            assert set(stored_params["platform_quotas"]) == {"bilibili"}
            assert stored_params["platform_quotas"]["bilibili"]["max_notes"] == 4
            assert stored_params["platform_quotas"]["bilibili"]["min_quality_score"] == 90

            # 通过页面/接口编辑规则且未提交配额时，保留原平台配额模板
            edited = client.put(
                f"/api/watch-rules/{rule['id']}",
                json={
                    "name": "配额观察-改",
                    "keyword": "宠物 出行",
                    "interval_minutes": 720,
                    "max_notes": 12,
                    "platforms": ["xiaohongshu", "bilibili"],
                },
            )
            assert edited.status_code == 200, edited.text
            edited_params = json.loads(
                app.state.repo.get_watch_rule(rule["id"])["params_json"]
            )
            assert edited_params["max_notes"] == 12
            assert edited_params["platform_quotas"]["bilibili"]["max_notes"] == 4
            assert edited_params["platform_quotas"]["bilibili"]["min_quality_score"] == 90

            first = client.post("/api/tasks", json={"keyword": "排队 一", "demo": True})
            assert first.status_code == 201, first.text
            first_id = first.json()["task_id"]
            assert started.wait(5)

            run = client.post(f"/api/watch-rules/{rule['id']}/run")
            assert run.status_code == 201, run.text
            watch_task_id = run.json()["task_id"]
            assert watch_task_id != first_id
            assert app.state.runner.queue_position(watch_task_id) == 1
            watch_task = app.state.repo.get_task(watch_task_id)
            watch_params = json.loads(watch_task["params_json"])
            assert watch_params["platforms"] == ["xiaohongshu", "bilibili"]
            assert watch_params["platform_quotas"]["bilibili"]["max_notes"] == 4
            assert "weibo" not in watch_params["platform_quotas"]

            release.set()
            deadline = time.time() + 5
            while time.time() < deadline:
                statuses = [
                    app.state.repo.get_task(task_id)["status"]
                    for task_id in (first_id, watch_task_id)
                ]
                if statuses == ["report_ready", "report_ready"]:
                    break
                time.sleep(0.02)
            assert [
                app.state.repo.get_task(task_id)["status"]
                for task_id in (first_id, watch_task_id)
            ] == ["report_ready", "report_ready"]
            assert calls == [first_id, watch_task_id]
    finally:
        release.set()


def test_watch_rule_edit_payload_clears_quotas_and_page_exposes_fields(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=MULTI_SOURCES)
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post(
            "/api/watch-rules",
            json={
                "name": "模板规则",
                "keyword": "宠物 出行",
                "interval_minutes": 1440,
                "max_notes": 18,
                "max_comments_per_note": 12,
                "max_total_comments": 220,
                "platforms": ["xiaohongshu", "bilibili"],
                "platform_quotas": {
                    "xiaohongshu": {
                        "max_notes": 20,
                        "max_comments_per_note": 8,
                        "min_quality_score": 65.5,
                    },
                    "bilibili": {"max_notes": 15},
                },
            },
        )
        assert created.status_code == 201, created.text
        rule = created.json()["rule"]
        rule_id = rule["id"]
        assert rule["platform_quotas"]["xiaohongshu"]["max_notes"] == 20
        stored = json.loads(app.state.repo.get_watch_rule(rule_id)["params_json"])
        assert stored["max_comments_per_note"] == 12
        assert stored["max_total_comments"] == 220
        assert stored["platform_quotas"]["xiaohongshu"]["min_quality_score"] == 65.5

        page = client.get("/watch")
        assert page.status_code == 200
        assert 'id="watchMaxCommentsPerNote"' in page.text
        assert 'id="watchMaxTotalComments"' in page.text
        assert 'data-watch-quota-platform="xiaohongshu"' in page.text
        assert 'data-watch-max-comments-per-note="12"' in page.text
        assert 'data-watch-max-total-comments="220"' in page.text
        assert "data-watch-quotas='" in page.text
        assert "65.5" in page.text
        assert "评论 12/篇 · 总 220" in page.text

        # 显式提交空配额表示清空（区别于未提交配额时沿用原模板）
        cleared = client.put(
            f"/api/watch-rules/{rule_id}",
            json={
                "name": "模板规则",
                "keyword": "宠物 出行",
                "interval_minutes": 1440,
                "max_notes": 18,
                "max_comments_per_note": 40,
                "max_total_comments": 600,
                "platforms": ["xiaohongshu"],
                "platform_quotas": {},
            },
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["rule"]["platform_quotas"] == {}
        cleared_params = json.loads(app.state.repo.get_watch_rule(rule_id)["params_json"])
        assert cleared_params["max_comments_per_note"] == 40
        assert cleared_params["max_total_comments"] == 600
        assert cleared_params["platform_quotas"] == {}
        assert cleared.json()["rule"]["platforms"] == ["xiaohongshu"]

        built, mode = app.state.scheduler._build_request(app.state.repo.get_watch_rule(rule_id))
        assert mode == "run"
        assert built.max_comments_per_note == 40
        assert built.max_total_comments == 600

