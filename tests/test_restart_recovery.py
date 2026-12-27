"""服务重启恢复测试：已采集数据保留并支持直接重新分析。"""

from __future__ import annotations

import asyncio
import time

from fastapi.testclient import TestClient

from tests.conftest import default_request, make_runtime, make_settings
from xhs_insight.models import Comment, Note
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


def test_recover_interrupted_tasks_keeps_data_for_reanalysis(tmp_path) -> None:
    runtime = make_runtime(tmp_path)
    repo = runtime.repo
    request = default_request(runtime.settings, keyword="宠物 出行", demo_mode=True)

    with_data = runtime.orchestrator.prepare_task(request, mode="run")
    repo.save_notes_comments(
        with_data["id"],
        [
            Note(
                note_id="n1",
                source="demo_xhs",
                title="带宠出行笔记",
                content="带狗坐高铁只能托运",
                content_hash="h1",
                collected_at="2026-12-16T00:00:00Z",
            )
        ],
        [
            Comment(
                comment_id="c1",
                note_id="n1",
                source="demo_xhs",
                content="宠物托运价格不透明，问了三家都不一样",
                content_hash="ch1",
                collected_at="2026-12-16T00:00:00Z",
            )
        ],
    )
    repo.update_task(with_data["id"], status="collecting", notes_count=1, comments_count=1)

    pending_empty = runtime.orchestrator.prepare_task(request, mode="run")

    # 旧版本重启时被误标为 failed 的任务，若已有样本也应恢复为待分析
    legacy_failed = runtime.orchestrator.prepare_task(request, mode="run")
    repo.save_notes_comments(
        legacy_failed["id"],
        [
            Note(
                note_id="n2",
                source="demo_xhs",
                title="旧任务笔记",
                content="宠物友好酒店难找",
                content_hash="h2",
                collected_at="2026-12-16T00:00:00Z",
            )
        ],
        [],
    )
    repo.update_task(
        legacy_failed["id"],
        status="failed",
        notes_count=1,
        error_summary="服务重启导致任务中断，请重新发起任务",
    )

    recovered = repo.recover_interrupted_tasks()
    assert recovered == 3

    first = repo.get_task(with_data["id"])
    assert first["status"] == "collected"
    assert "保留了已采集数据" in first["error_summary"]
    assert first["finished_at"] is None
    assert repo.load_notes(with_data["id"]) and repo.load_comments(with_data["id"])

    second = repo.get_task(pending_empty["id"])
    assert second["status"] == "failed"
    assert "尚未采集到可用数据" in second["error_summary"]

    legacy = repo.get_task(legacy_failed["id"])
    assert legacy["status"] == "collected"
    assert "保留了已采集数据" in legacy["error_summary"]

    # 恢复后的任务可直接分析，不需要重新采集
    status = asyncio.run(runtime.orchestrator.analyze_and_report(with_data["id"], force=True))
    assert status in ("report_ready", "partial_report")
    final = repo.get_task(with_data["id"])
    assert final["status"] in ("report_ready", "partial_report")
    assert final["notes_count"] == 1


def test_failed_task_with_data_can_be_reanalyzed_via_api(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    with TestClient(app) as client:
        created = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        first = _wait_for_task(client, task_id)
        assert first["task"]["status"] == "report_ready"
        original_notes = first["task"]["notes_count"]
        original_comments = first["task"]["comments_count"]

        # 模拟旧版本重启遗留：任务被标为失败，但笔记与评论仍在
        with app.state.db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'failed', cancelled = 0, finished_at = ?, "
                "error_summary = ? WHERE id = ?",
                (
                    "2026-12-16T00:00:00Z",
                    "服务重启导致任务中断，请重新发起任务",
                    task_id,
                ),
            )
            conn.execute("DELETE FROM reports WHERE task_id = ?", (task_id,))

        failed_page = client.get(f"/tasks/{task_id}")
        assert failed_page.status_code == 200
        assert "基于已采集数据重新分析" in failed_page.text
        assert "无需重新采集" in failed_page.text

        # 失败但无数据的任务仍然不允许分析
        empty_task = app.state.orchestrator.prepare_task(
            default_request(settings, keyword="空任务", demo_mode=True), mode="run"
        )
        repo.update_task(empty_task["id"], status="failed", error_summary="测试失败")
        rejected = client.post(f"/api/tasks/{empty_task['id']}/analyze", json={"force": True})
        assert rejected.status_code == 400

        analyze = client.post(f"/api/tasks/{task_id}/analyze", json={"force": True})
        assert analyze.status_code == 200, analyze.text
        done = _wait_for_task(client, task_id)
        assert done["task"]["status"] == "report_ready"
        assert done["task"]["notes_count"] == original_notes
        assert done["task"]["comments_count"] == original_comments
        report = repo.get_report(task_id)
        assert report is not None and report["status"] == "complete"


def test_app_startup_recovers_interrupted_task_with_data(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    task = app.state.orchestrator.prepare_task(
        default_request(settings, keyword="宠物 出行", demo_mode=True), mode="run"
    )
    repo.save_notes_comments(
        task["id"],
        [
            Note(
                note_id="n-startup",
                source="demo_xhs",
                title="重启恢复笔记",
                content="带狗坐高铁只能托运，流程不透明",
                content_hash="hs1",
                collected_at="2026-12-16T00:00:00Z",
            )
        ],
        [],
    )
    repo.update_task(task["id"], status="analyzing", notes_count=1)

    # 模拟服务重启重新创建应用，启动时应自动把任务恢复为 collected
    app2 = create_app(settings)
    recovered = app2.state.repo.get_task(task["id"])
    assert recovered["status"] == "collected"
    assert "保留了已采集数据" in recovered["error_summary"]
    with TestClient(app2) as client:
        page = client.get(f"/tasks/{task['id']}")
        assert page.status_code == 200
        assert "已保留采集数据" in page.text
        assert "开始分析并生成报告" in page.text
