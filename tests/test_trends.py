"""阶段 C3 趋势监控测试：跨多份报告的痛点变化序列与页面。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import default_request, make_runtime, make_settings
from xhs_insight.pipeline.compare import build_trend_series, list_report_keywords
from xhs_insight.web.app import create_app


def _pain(title: str, score: float, description: str = "") -> dict:
    return {
        "rank": 1,
        "title": title,
        "description": description or f"{title}的详细描述",
        "opportunity_score": score,
        "frequency": 5,
        "intensity": 3,
        "solution_gap": 3,
        "evidence": [],
    }


def _seed_report(repo, settings, orchestrator, keyword: str, created_at: str, pain_points: list[dict]):
    task = orchestrator.prepare_task(default_request(settings, keyword=keyword, demo_mode=True), mode="run")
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


def test_build_trend_series_tracks_changes_across_reports(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    ids = []
    ids.append(
        _seed_report(
            runtime.repo,
            runtime.settings,
            runtime.orchestrator,
            "宠物出行",
            "2026-12-01T00:00:00Z",
            [_pain("带宠乘车规则不透明", 70), _pain("托运报价差距大", 65)],
        )
    )
    ids.append(
        _seed_report(
            runtime.repo,
            runtime.settings,
            runtime.orchestrator,
            "宠物出行",
            "2026-12-08T00:00:00Z",
            [_pain("带宠乘车规则不透明", 80), _pain("宠物友好酒店难找", 72)],
        )
    )
    ids.append(
        _seed_report(
            runtime.repo,
            runtime.settings,
            runtime.orchestrator,
            "宠物出行",
            "2026-12-15T00:00:00Z",
            [_pain("宠物友好酒店难找", 60), _pain("托运报价差距大", 78)],
        )
    )
    _seed_report(
        runtime.repo,
        runtime.settings,
        runtime.orchestrator,
        "小个子穿搭",
        "2026-12-10T00:00:00Z",
        [_pain("尺码难选", 70)],
    )

    series = build_trend_series(runtime.repo, "宠物出行")
    assert series["report_count"] == 3
    points = series["points"]
    assert [point["task_id"] for point in points] == ids
    assert points[0]["previous_task_id"] is None
    assert points[0]["new"] == 0 and points[0]["pain_points"] == 2

    assert points[1]["previous_task_id"] == ids[0]
    assert points[1]["new"] == 1
    assert points[1]["removed"] == 1
    assert points[1]["persistent"] == 1
    assert points[1]["rising"] == 1
    assert points[1]["new_titles"] == ["宠物友好酒店难找"]
    assert points[1]["removed_titles"] == ["托运报价差距大"]

    assert points[2]["previous_task_id"] == ids[1]
    assert points[2]["new"] == 1
    assert points[2]["removed"] == 1
    assert points[2]["persistent"] == 1
    assert points[2]["falling"] == 1

    keywords = list_report_keywords(runtime.repo)
    by_keyword = {item["keyword"]: item for item in keywords}
    assert by_keyword["宠物出行"]["reports"] == 3
    assert by_keyword["小个子穿搭"]["reports"] == 1
    # 最近报告的关键词排在前面
    assert keywords[0]["keyword"] == "宠物出行"


def test_trends_page_and_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    orchestrator = app.state.orchestrator
    first_id = _seed_report(
        repo,
        settings,
        orchestrator,
        "宠物出行",
        "2026-12-01T00:00:00Z",
        [_pain("带宠乘车规则不透明", 70), _pain("宠物托运价格不透明", 65)],
    )
    second_id = _seed_report(
        repo,
        settings,
        orchestrator,
        "宠物出行",
        "2026-12-08T00:00:00Z",
        [_pain("带宠乘车规则不透明", 82), _pain("宠物友好酒店难找", 72)],
    )

    with TestClient(app) as client:
        page = client.get("/trends")
        assert page.status_code == 200
        assert "趋势监控" in page.text
        assert "宠物出行" in page.text
        assert "2 份报告" in page.text

        detail = client.get("/trends?keyword=宠物出行")
        assert detail.status_code == 200
        assert "报告时间线" in detail.text
        assert "宠物友好酒店难找" in detail.text
        assert "宠物托运价格不透明" in detail.text
        assert f"/compare?left={first_id}&right={second_id}" in detail.text

        api = client.get("/api/trends?keyword=宠物出行")
        assert api.status_code == 200
        body = api.json()
        assert body["keyword"] == "宠物出行"
        assert body["report_count"] == 2
        assert body["points"][1]["new"] == 1
        assert body["points"][1]["removed"] == 1
        assert body["points"][1]["persistent"] == 1

        bad = client.get("/api/trends")
        assert bad.status_code == 400

        reports_page = client.get("/reports")
        assert reports_page.status_code == 200
        assert 'href="/trends"' in reports_page.text
