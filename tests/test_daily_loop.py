"""阶段 A 日常闭环测试：报告对比、订阅规则、任务操作、数据与用量页面。"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import default_request, make_runtime, make_settings
from xhs_insight.models import Comment, Note
from xhs_insight.pipeline.compare import compare_documents, compare_report_tasks
from xhs_insight.utils import dumps_json, to_iso
from xhs_insight.web.app import create_app
from xhs_insight.web.scheduler import WatchScheduler


def _pain(title: str, description: str, **extra) -> dict:
    data = {
        "rank": 1,
        "title": title,
        "description": description,
        "opportunity_score": 70.0,
        "frequency": 10,
        "intensity": 3,
        "solution_gap": 3,
        "evidence": [],
    }
    data.update(extra)
    return data


def _report_doc(keyword: str, pain_points: list[dict]) -> dict:
    return {"keyword": keyword, "status": "complete", "pain_points": pain_points, "opportunities": []}


def _wait_for_task(client: TestClient, task_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    data = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] not in ("pending", "collecting", "analyzing"):
            return data
        time.sleep(0.05)
    return data


def test_compare_documents_matches_persistent_new_and_removed() -> None:
    left = _report_doc(
        "宠物 出行",
        [
            _pain("带宠物坐高铁手续繁琐", "需要办理托运和检疫证明", opportunity_score=70, frequency=10),
            _pain("宠物晕车药喂不进去", "喂药困难一路呕吐", opportunity_score=65, frequency=8, intensity=4),
            _pain("宠物托运舱位环境差", "托运环境闷热不透明", opportunity_score=60, frequency=6),
        ],
    )
    right = _report_doc(
        "宠物 出行",
        [
            _pain("带宠物坐高铁手续繁琐", "需要办理托运和检疫证明 流程复杂", opportunity_score=80, frequency=12, intensity=4),
            _pain("宠物晕车药喂不进去", "喂药困难一路呕吐", opportunity_score=55, frequency=5, intensity=3),
            _pain("带宠物住酒店被拒", "很多酒店不让带宠物入住", opportunity_score=72, frequency=9),
        ],
    )

    result = compare_documents(left, right)

    assert result["summary"]["persistent"] == 2
    assert result["summary"]["new"] == 1
    assert result["summary"]["removed"] == 1
    assert result["summary"]["rising"] == 1
    assert result["summary"]["falling"] == 1
    persistent = {item["title"]: item for item in result["persistent"]}
    rail = persistent["带宠物坐高铁手续繁琐"]
    assert rail["score_delta"] == 10
    assert rail["frequency_delta"] == 2
    assert rail["similarity"] >= 0.28
    assert [item["title"] for item in result["new"]] == ["带宠物住酒店被拒"]
    assert [item["title"] for item in result["removed"]] == ["宠物托运舱位环境差"]


def test_compare_report_tasks_and_delete_task_cascade(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    repo = runtime.repo
    settings = runtime.settings
    files: list[Path] = []

    docs = [
        ("2026-12-10T00:00:00Z", "complete", _report_doc("宠物 出行", [_pain("带宠物坐高铁手续繁琐", "需要办理托运")])),
        (
            "2026-12-15T00:00:00Z",
            "complete",
            _report_doc(
                "宠物 出行",
                [_pain("带宠物坐高铁手续繁琐", "需要办理托运", opportunity_score=85)],
            ),
        ),
    ]
    task_ids: list[str] = []
    for index, (created_at, status, doc) in enumerate(docs):
        task = runtime.orchestrator.prepare_task(
            default_request(settings, keyword="宠物 出行", demo_mode=True), mode="run"
        )
        task_id = task["id"]
        task_ids.append(task_id)
        with runtime.db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET created_at = ?, status = 'report_ready', finished_at = ? WHERE id = ?",
                (created_at, created_at, task_id),
            )
        md_path = tmp_path / "reports" / f"{task_id}.md"
        json_path = tmp_path / "reports" / f"{task_id}.json"
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(f"# 宠物 出行 {index}", encoding="utf-8")
        json_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        files.extend([md_path, json_path])
        repo.upsert_report(
            report_id=f"report-{index}",
            task_id=task_id,
            status=status,
            markdown=md_path.read_text(encoding="utf-8"),
            json_text=json.dumps(doc, ensure_ascii=False),
            file_path_md=str(md_path),
            file_path_json=str(json_path),
            created_at=created_at,
        )
        repo.save_notes_comments(
            task_id,
            [
                Note(
                    note_id=f"note-{index}",
                    source="demo_xhs",
                    title=f"宠物出行笔记 {index}",
                    content="带狗坐高铁只能托运，希望有更清楚的流程说明",
                    content_hash=f"hash-note-{index}",
                    collected_at=created_at,
                )
            ],
            [
                Comment(
                    comment_id=f"comment-{index}",
                    note_id=f"note-{index}",
                    source="demo_xhs",
                    content="托运手续太麻烦了",
                    content_hash=f"hash-comment-{index}",
                    collected_at=created_at,
                )
            ],
        )

    rows = repo.list_report_tasks(limit=10)
    assert [row["id"] for row in rows] == [task_ids[1], task_ids[0]]
    previous = repo.list_report_tasks(
        keyword="宠物 出行", exclude_task_id=task_ids[1], before_created_at="2026-12-15T00:00:00Z", limit=1
    )
    assert previous[0]["id"] == task_ids[0]

    comparison = compare_report_tasks(repo, task_ids[0], task_ids[1])
    assert comparison["summary"]["persistent"] == 1
    assert comparison["persistent"][0]["score_delta"] == 15.0

    try:
        compare_report_tasks(repo, task_ids[0], "missing")
    except ValueError as exc:
        assert "不存在" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("缺少任务时应抛 ValueError")

    deleted = repo.delete_task(task_ids[1])
    assert deleted["deleted"] is True
    assert len(deleted["report_files"]) == 2
    assert repo.get_task(task_ids[1]) is None
    assert repo.get_report(task_ids[1]) is None
    assert repo.load_notes(task_ids[1]) == []
    assert repo.load_comments(task_ids[1]) == []
    for path in files[2:]:
        assert str(path) in deleted["report_files"]
        path.unlink()
        assert not path.exists()

    stats = repo.usage_summary(14, datetime.now(timezone.utc))
    assert stats["totals"]["tasks"] == 1
    assert len(stats["days"]) == 14
    storage = repo.storage_stats()
    assert storage["counts"]["tasks"] == 1
    assert storage["counts"]["reports"] == 1


def test_watch_scheduler_tick_and_rule_lifecycle(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    repo = runtime.repo

    class StubRunner:
        def __init__(self) -> None:
            self.busy = False
            self.scheduled: list[str] = []

        def schedule(self, task_id, factory) -> bool:
            if self.busy:
                return False
            self.busy = True
            self.scheduled.append(task_id)
            return True

    runner = StubRunner()
    scheduler = WatchScheduler(runtime.orchestrator, runner, repo, runtime.settings, runtime.clock)
    now = runtime.clock.now()

    enabled = repo.create_watch_rule(
        rule_id="rule-enabled",
        name="每日观察",
        keyword="宠物 出行",
        params_json=dumps_json({"mode": "run", "demo_mode": True, "max_notes": 10}),
        interval_minutes=60,
        enabled=True,
        next_run_at=to_iso(now - timedelta(minutes=1)),
    )
    repo.create_watch_rule(
        rule_id="rule-disabled",
        name="暂停规则",
        keyword="宠物 出行",
        params_json=dumps_json({"mode": "run", "demo_mode": True}),
        interval_minutes=60,
        enabled=False,
        next_run_at=to_iso(now - timedelta(minutes=1)),
    )
    repo.create_watch_rule(
        rule_id="rule-future",
        name="未到期规则",
        keyword="宠物 出行",
        params_json=dumps_json({"mode": "run", "demo_mode": True}),
        interval_minutes=60,
        enabled=True,
        next_run_at=to_iso(now + timedelta(minutes=30)),
    )
    assert len(repo.list_due_watch_rules(to_iso(now))) == 1

    created = asyncio.run(scheduler.tick())
    assert len(created) == 1
    updated = repo.get_watch_rule(enabled["id"])
    assert updated is not None
    assert updated["last_task_id"] == created[0]
    assert updated["last_run_at"] == to_iso(now)
    assert updated["next_run_at"] == to_iso(now + timedelta(minutes=60))

    # 执行器忙碌时不会重复创建任务
    assert asyncio.run(scheduler.tick()) == []
    assert len(runner.scheduled) == 1

    # 时间推进一个周期后再次触发
    runtime.clock.advance(3600)
    runner.busy = False
    created_again = asyncio.run(scheduler.tick())
    assert len(created_again) == 1
    assert created_again[0] != created[0]

    assert repo.delete_watch_rule(enabled["id"]) is True
    assert repo.get_watch_rule(enabled["id"]) is None


def test_daily_loop_pages_apis_watch_and_task_actions(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    with TestClient(app) as client:
        first = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert first.status_code == 201, first.text
        first_id = first.json()["task_id"]
        assert _wait_for_task(client, first_id)["task"]["status"] == "report_ready"
        with app.state.db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET created_at = '2026-12-10T00:00:00Z' WHERE id = ?", (first_id,)
            )

        second = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert second.status_code == 201, second.text
        second_id = second.json()["task_id"]
        assert _wait_for_task(client, second_id)["task"]["status"] == "report_ready"
        with app.state.db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET created_at = '2026-12-15T00:00:00Z' WHERE id = ?", (second_id,)
            )

        reports = client.get("/reports")
        assert reports.status_code == 200
        assert "宠物 出行" in reports.text
        assert "报告中心" in reports.text

        compare_page = client.get(f"/compare?left={first_id}&right={second_id}")
        assert compare_page.status_code == 200
        assert "持续存在的痛点" in compare_page.text
        assert "新出现的痛点" in compare_page.text

        compare_api = client.get(f"/api/reports/compare?left={first_id}&right={second_id}")
        assert compare_api.status_code == 200
        body = compare_api.json()
        assert set(body["summary"]) >= {"new", "removed", "persistent"}
        assert body["left"]["task_id"] == first_id

        bad_compare = client.get(f"/api/reports/compare?left={first_id}&right=missing")
        assert bad_compare.status_code == 400

        data_page = client.get(f"/tasks/{second_id}/data")
        assert data_page.status_code == 200
        assert "采集原文" in data_page.text
        filtered = client.get(f"/tasks/{second_id}/data?q=宠物&kind=comments")
        assert filtered.status_code == 200
        assert "笔记（" not in filtered.text

        report_page = client.get(f"/reports/{second_id}")
        assert report_page.status_code == 200
        assert f"/compare?left={first_id}" in report_page.text
        assert f"/tasks/{second_id}/data" in report_page.text

        watch_page = client.get("/watch")
        assert watch_page.status_code == 200
        assert "新增订阅规则" in watch_page.text

        created_rule = client.post(
            "/api/watch-rules",
            json={
                "name": "每日观察",
                "keyword": "宠物 出行",
                "interval_minutes": 60,
                "max_notes": 10,
                "demo": True,
            },
        )
        assert created_rule.status_code == 201, created_rule.text
        rule_id = created_rule.json()["rule"]["id"]
        rules_api = client.get("/api/watch-rules")
        assert rules_api.status_code == 200
        assert any(rule["id"] == rule_id for rule in rules_api.json()["rules"])

        toggled = client.post(f"/api/watch-rules/{rule_id}/toggle", json={"enabled": False})
        assert toggled.status_code == 200
        assert toggled.json()["rule"]["enabled"] is False
        toggled_on = client.post(f"/api/watch-rules/{rule_id}/toggle", json={"enabled": True})
        assert toggled_on.status_code == 200
        assert toggled_on.json()["rule"]["enabled"] is True

        run_rule = client.post(f"/api/watch-rules/{rule_id}/run")
        assert run_rule.status_code == 201, run_rule.text
        rule_task_id = run_rule.json()["task_id"]
        assert _wait_for_task(client, rule_task_id)["task"]["status"] in (
            "report_ready",
            "failed",
            "needs_manual_input",
        )
        rule_after = next(
            rule for rule in client.get("/api/watch-rules").json()["rules"] if rule["id"] == rule_id
        )
        assert rule_after["last_task"]["id"] == rule_task_id
        assert rule_after["interval_label"] == "每 1 小时"

        watch_with_rule = client.get("/watch")
        assert watch_with_rule.status_code == 200
        assert "每日观察" in watch_with_rule.text
        deleted_rule = client.delete(f"/api/watch-rules/{rule_id}")
        assert deleted_rule.status_code == 200

        usage_page = client.get("/usage")
        assert usage_page.status_code == 200
        assert "用量统计" in usage_page.text
        assert "最近 14 天" in usage_page.text

        data_storage = client.get("/data")
        assert data_storage.status_code == 200
        assert "数据与备份" in data_storage.text

        backup = client.get("/data/backup")
        assert backup.status_code == 200
        assert backup.content[:16].startswith(b"SQLite format 3")

        purge_dry = client.post("/api/data/purge", json={"days": 0, "dry_run": True})
        assert purge_dry.status_code == 200
        assert purge_dry.json()["dry_run"] is True

        # 重试：按原参数创建新任务
        retry = client.post(f"/api/tasks/{second_id}/retry")
        assert retry.status_code == 201, retry.text
        retried_id = retry.json()["task_id"]
        assert _wait_for_task(client, retried_id)["task"]["status"] == "report_ready"

        # 删除：清理任务、级联数据与报告文件
        report_before = repo.get_report(first_id)
        file_md = Path(report_before["file_path_md"])
        file_json = Path(report_before["file_path_json"])
        deleted = client.delete(f"/api/tasks/{first_id}")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert not file_md.exists()
        assert not file_json.exists()
        assert client.get(f"/api/tasks/{first_id}").status_code == 404


def test_cancel_running_task(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    app = create_app(settings)

    async def slow_execute(task_id: str) -> None:
        app.state.repo.update_task(task_id, status="collecting")
        await asyncio.sleep(30)

    app.state.orchestrator.execute_task = slow_execute
    with TestClient(app) as client:
        created = client.post("/api/tasks", json={"keyword": "取消测试", "demo": True})
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]

        deadline = time.time() + 5
        while time.time() < deadline:
            task = client.get(f"/api/tasks/{task_id}").json()["task"]
            if task["status"] == "collecting":
                break
            time.sleep(0.03)
        assert task["status"] == "collecting"

        cancelled = client.post(f"/api/tasks/{task_id}/cancel")
        assert cancelled.status_code == 200, cancelled.text

        deadline = time.time() + 5
        final = {}
        while time.time() < deadline:
            final = client.get(f"/api/tasks/{task_id}").json()["task"]
            if final["status"] == "failed":
                break
            time.sleep(0.03)
        assert final["status"] == "failed"
        assert final["cancelled"] is True
        assert final["status_label"] == "已取消"

        detail = client.get(f"/tasks/{task_id}")
        assert detail.status_code == 200
        assert "已取消" in detail.text

        deleted = client.delete(f"/api/tasks/{task_id}")
        assert deleted.status_code == 200


WATCH_MULTI_SOURCES = [
    {"id": "demo_xhs", "type": "fixture", "enabled": True, "priority": 0, "platform": "xiaohongshu"},
    {"id": "demo_bili", "type": "fixture", "enabled": True, "priority": 1, "platform": "bilibili"},
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]


def test_watch_rule_multi_platform_ui_and_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=WATCH_MULTI_SOURCES)
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/watch")
        assert page.status_code == 200
        assert "data-watch-platform" in page.text
        assert 'value="xiaohongshu"' in page.text
        assert 'value="bilibili"' in page.text
        # 未配置自动源的平台禁用且仍展示
        assert 'value="weibo"' in page.text
        assert "未配置数据源" in page.text

        created = client.post(
            "/api/watch-rules",
            json={
                "name": "双平台观察",
                "keyword": "宠物 出行",
                "interval_minutes": 120,
                "max_notes": 10,
                "platforms": ["xiaohongshu", "bilibili"],
            },
        )
        assert created.status_code == 201, created.text
        rule = created.json()["rule"]
        assert rule["params"]["source_policy"] == "multi_platform"
        assert rule["platforms"] == ["xiaohongshu", "bilibili"]
        assert rule["platform_labels"] == ["小红书", "B站"]
        rule_id = rule["id"]

        page_with_rule = client.get("/watch")
        assert "双平台观察" in page_with_rule.text
        assert "平台：小红书 / B站" in page_with_rule.text

        run_rule = client.post(f"/api/watch-rules/{rule_id}/run")
        assert run_rule.status_code == 201, run_rule.text
        task_id = run_rule.json()["task_id"]
        task = _wait_for_task(client, task_id)["task"]
        assert task["status"] in ("report_ready", "partial_report"), task
        assert task["platforms"] == ["xiaohongshu", "bilibili"]
        stats = {row["platform"]: row for row in task["platform_stats"]}
        assert set(stats) >= {"xiaohongshu", "bilibili"}
        assert stats["xiaohongshu"]["status"] == "ok"
        assert stats["bilibili"]["status"] == "ok"

        rejected = client.post(
            "/api/watch-rules",
            json={"keyword": "宠物 出行", "platforms": ["weibo"]},
        )
        assert rejected.status_code == 400

        demo_rule = client.post(
            "/api/watch-rules",
            json={"keyword": "宠物 出行", "platforms": ["weibo"], "demo": True},
        )
        assert demo_rule.status_code == 201, demo_rule.text
        assert demo_rule.json()["rule"]["platforms"] == []
