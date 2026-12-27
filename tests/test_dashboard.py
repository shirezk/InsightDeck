"""工作台展示测试：平台接入状态与订阅变化摘要。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import default_request, make_settings
from xhs_insight.web.app import create_app


def _pain(title: str, score: float) -> dict:
    return {
        "rank": 1,
        "title": title,
        "description": f"{title}描述",
        "opportunity_score": score,
        "frequency": 5,
        "intensity": 3,
        "solution_gap": 3,
        "evidence": [],
    }


def _seed_report(app, keyword: str, created_at: str, pain_points: list[dict]) -> str:
    settings = app.state.settings
    repo = app.state.repo
    task = app.state.orchestrator.prepare_task(
        default_request(settings, keyword=keyword, demo_mode=True), mode="run"
    )
    task_id = task["id"]
    with repo.db.transaction() as conn:
        conn.execute(
            "UPDATE tasks SET created_at = ?, status = 'report_ready', quality_score = 80, "
            "notes_count = 10, comments_count = 50, finished_at = ? WHERE id = ?",
            (created_at, created_at, task_id),
        )
    doc = {
        "schema_version": "1.1",
        "task_id": task_id,
        "keyword": keyword,
        "status": "complete",
        "pain_points": pain_points,
        "opportunities": [],
    }
    repo.upsert_report(
        report_id=f"report-{task_id}",
        task_id=task_id,
        status="complete",
        markdown=f"# {keyword}",
        json_text=json.dumps(doc, ensure_ascii=False),
        file_path_md=str(settings.reports_dir_path / f"{task_id}.md"),
        file_path_json=str(settings.reports_dir_path / f"{task_id}.json"),
        created_at=created_at,
    )
    return task_id


def test_dashboard_shows_platform_status_and_watch_change_summary(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("XHS_ACCESS_TOKEN", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    first_id = _seed_report(
        app, "宠物 出行", "2026-12-10T00:00:00Z", [_pain("带宠乘车规则不透明", 70)]
    )
    second_id = _seed_report(
        app,
        "宠物 出行",
        "2026-12-16T00:00:00Z",
        [_pain("带宠乘车规则不透明", 82), _pain("宠物友好酒店难找", 72)],
    )
    rule = app.state.repo.create_watch_rule(
        rule_id="rule-dashboard",
        name="每周观察",
        keyword="宠物 出行",
        params_json=json.dumps({"mode": "run", "demo_mode": True}),
        interval_minutes=10080,
        enabled=True,
        # 设为远期时间，避免测试日期变化后调度器在启动时自动执行该规则
        next_run_at="2099-12-20T00:00:00Z",
    )
    app.state.repo.mark_watch_rule_run(
        rule["id"],
        task_id=second_id,
        last_run_at="2026-12-16T00:00:00Z",
        next_run_at="2099-12-27T00:00:00Z",
    )
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "平台接入状态" in page.text
        assert 'data-dashboard-platform="xiaohongshu"' in page.text
        assert 'id="launchEstimate"' in page.text
        assert "手动导入兜底" in page.text
        assert "每周观察" in page.text
        assert "较上次：+1 新 · −0 消失 · 1 持续" in page.text
        assert f"/compare?left={first_id}&right={second_id}" in page.text
        # 健康页登录状态接口保持可用
        assert client.get("/health").status_code == 200


def test_collection_ranges_are_shown_and_invalid_values_explained(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert "每项都标注了允许的最小–最大范围" in home.text
        assert "最小 1、最大 100" in home.text
        assert "最小 0、最大 2000" in home.text
        assert "最小 0、最大 100" in home.text
        assert 'class="range-badge">0–2000</span>' in home.text

        watch = client.get("/watch")
        assert watch.status_code == 200
        assert "最小 1、最大 100，默认 30 篇" in watch.text
        assert "最小 0、最大 2000，默认 500 条" in watch.text

        too_many_comments = client.post(
            "/api/tasks",
            json={"keyword": "宠物 出行", "max_total_comments": 3000},
        )
        assert too_many_comments.status_code == 422
        detail = too_many_comments.json()["detail"]
        assert "总评论上限需在 0–2000 之间（当前输入 3000）" in detail
        assert "Input should be" not in detail

        too_many_notes = client.post(
            "/api/tasks",
            json={"keyword": "宠物 出行", "max_notes": 150},
        )
        assert too_many_notes.status_code == 422
        notes_detail = too_many_notes.json()["detail"]
        assert "笔记上限需在 1–100 之间（当前输入 150）" in notes_detail
        assert "Input should be" not in notes_detail

        bad_quota = client.post(
            "/api/tasks",
            json={
                "keyword": "宠物 出行",
                "platforms": ["xiaohongshu"],
                "platform_quotas": {"xiaohongshu": {"min_quality_score": 150}},
            },
        )
        assert bad_quota.status_code == 422
        quota_detail = bad_quota.json()["detail"]
        assert "小红书 · 质量分门槛需在 0–100 之间（当前输入 150）" in quota_detail
        assert "Input should be" not in quota_detail

        bad_rule = client.post(
            "/api/watch-rules",
            json={"keyword": "宠物 出行", "max_total_comments": 3000},
        )
        assert bad_rule.status_code == 422
        rule_detail = bad_rule.json()["detail"]
        assert "总评论上限需在 0–2000 之间（当前输入 3000）" in rule_detail
        assert "Input should be" not in rule_detail
