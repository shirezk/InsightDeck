"""黄金集与离线评估：确定性匹配逻辑、页面展示、API 与持久化。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import default_request, make_settings
from xhs_insight.pipeline.evaluation import (
    evaluate_report_against_golden,
    normalize_eval_text,
    summarize_evaluations,
)
from xhs_insight.web.app import create_app


def _seed_report(
    app,
    *,
    keyword: str,
    created_at: str,
    pain_titles: list[str],
    prompt_version: str | None = "2026.12-v1",
) -> str:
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
    pain_points = [
        {
            "rank": index + 1,
            "title": title,
            "description": f"{title}描述",
            "opportunity_score": 80 - index,
            "frequency": 5,
            "intensity": 3,
            "solution_gap": 3,
            "evidence": [],
        }
        for index, title in enumerate(pain_titles)
    ]
    doc = {
        "schema_version": "1.1",
        "report_id": f"report-{task_id}",
        "task_id": task_id,
        "keyword": keyword,
        "status": "complete",
        "source_used": "demo_xhs",
        "generated_at": created_at,
        "stats": {
            "notes": 10,
            "comments": 50,
            "effective_comments": 45,
            "quality_score": 80,
            "duplicate_ratio": 0.05,
            "noise_ratio": 0.05,
            "stale": False,
            "truncated": False,
        },
        "summary": f"{keyword} 痛点摘要",
        "pain_points": pain_points,
        "opportunities": [],
        "limitations": ["仅基于本次采集样本"],
        "disclaimer": "本报告由 AI 辅助分析。",
        "llm": {
            "models_used": ["fake-model"],
            "calls": 1,
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "fallback_used": False,
        },
    }
    if prompt_version is not None:
        doc["prompt_version"] = prompt_version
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


def test_evaluate_matches_title_alias_and_punctuation() -> None:
    assert normalize_eval_text(" 带宠 乘车规则不透明！ ") == "带宠乘车规则不透明"
    golden = [
        {"id": 1, "title": "带宠乘车规则不透明", "aliases": ["带狗坐高铁"]},
        {"id": 2, "title": "宠物友好酒店难找", "aliases": []},
        {"id": 3, "title": "出行成本高", "aliases": ["太贵"]},
    ]
    result = evaluate_report_against_golden(
        ["带宠乘车规则不透明！", "宠物友好酒店难找又贵", "价格太贵", "酒店押金退还慢"],
        golden,
    )
    assert result["golden_total"] == 3
    assert result["golden_matched"] == 3
    assert result["coverage_pct"] == 100.0
    assert result["report_total"] == 4
    assert result["report_matched"] == 3
    assert result["precision_pct"] == 75.0
    assert result["matched_golden"] == ["带宠乘车规则不透明", "宠物友好酒店难找", "出行成本高"]
    assert result["missed_golden"] == []
    assert result["extra_pain_titles"] == ["酒店押金退还慢"]

    partial = evaluate_report_against_golden(["带狗坐高铁被拒"], golden)
    assert partial["golden_matched"] == 1
    assert partial["coverage_pct"] == 33.3
    assert partial["precision_pct"] == 100.0
    assert partial["missed_golden"] == ["宠物友好酒店难找", "出行成本高"]
    assert partial["extra_pain_titles"] == []

    empty_report = evaluate_report_against_golden([], golden)
    assert empty_report["coverage_pct"] == 0.0
    assert empty_report["precision_pct"] == 0.0
    empty_golden = evaluate_report_against_golden(["任意痛点"], [])
    assert empty_golden["coverage_pct"] == 0.0
    assert empty_golden["precision_pct"] == 0.0

    # 单字条目只做精确匹配，避免宽泛子串命中
    single_char = evaluate_report_against_golden(["贵", "价格贵"], [{"id": 1, "title": "贵"}])
    assert single_char["golden_matched"] == 1
    assert single_char["report_matched"] == 1
    assert single_char["extra_pain_titles"] == ["价格贵"]


def test_summarize_evaluations_by_prompt_version() -> None:
    rows = [
        {
            "prompt_version": "2026.12-v2",
            "coverage_pct": 100.0,
            "precision_pct": 75.0,
            "golden_matched": 3,
            "golden_total": 3,
        },
        {
            "prompt_version": "2026.12-v1",
            "coverage_pct": 50.0,
            "precision_pct": 100.0,
            "golden_matched": 1,
            "golden_total": 2,
        },
        {
            "prompt_version": "2026.12-v2",
            "coverage_pct": 60.0,
            "precision_pct": 45.0,
            "golden_matched": 3,
            "golden_total": 5,
        },
        {
            "prompt_version": None,
            "coverage_pct": 0.0,
            "precision_pct": 0.0,
            "golden_matched": 0,
            "golden_total": 2,
        },
    ]
    summary = summarize_evaluations(rows)
    assert [item["version"] for item in summary] == ["未记录", "2026.12-v2", "2026.12-v1"]
    v2 = next(item for item in summary if item["version"] == "2026.12-v2")
    assert v2["report_count"] == 2
    assert v2["avg_coverage_pct"] == 80.0
    assert v2["avg_precision_pct"] == 60.0
    assert v2["golden_matched"] == 6
    assert v2["golden_total"] == 8
    missing = next(item for item in summary if item["version"] == "未记录")
    assert missing["report_count"] == 1
    assert missing["golden_total"] == 2


def test_import_golden_items_from_report(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("XHS_ACCESS_TOKEN", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    task_id = _seed_report(
        app,
        keyword="宠物 出行",
        created_at="2026-12-17T00:00:00Z",
        pain_titles=["带宠乘车规则不透明", "宠物友好酒店难找", "带宠乘车规则不透明"],
        prompt_version="2026.12-v1",
    )
    app.state.repo.upsert_golden_item(
        keyword="宠物 出行", title="带宠乘车规则不透明", aliases=["宠物乘车"]
    )
    with TestClient(app) as client:
        report_page = client.get(f"/reports/{task_id}")
        assert report_page.status_code == 200
        assert f'data-report-golden="{task_id}"' in report_page.text

        imported = client.post(f"/api/golden-set/from-report/{task_id}")
        assert imported.status_code == 200, imported.text
        assert imported.json() == {
            "keyword": "宠物 出行",
            "added": 1,
            "skipped": 1,
            "total": 2,
        }
        items = app.state.repo.list_golden_items("宠物 出行")
        assert [item["title"] for item in items] == ["带宠乘车规则不透明", "宠物友好酒店难找"]
        # 已存在的黄金条目只跳过，不覆盖人工维护的别名
        kept = next(item for item in items if item["title"] == "带宠乘车规则不透明")
        assert kept["aliases"] == ["宠物乘车"]

        again = client.post(f"/api/golden-set/from-report/{task_id}")
        assert again.status_code == 200
        assert again.json()["added"] == 0
        assert again.json()["skipped"] == 2

        missing = client.post("/api/golden-set/from-report/not-exist")
        assert missing.status_code == 404
        empty_task = _seed_report(
            app,
            keyword="空关键词",
            created_at="2026-12-17T01:00:00Z",
            pain_titles=[],
            prompt_version="2026.12-v1",
        )
        empty = client.post(f"/api/golden-set/from-report/{empty_task}")
        assert empty.status_code == 400
        assert "没有可导入的痛点" in empty.json()["detail"]

        eval_page = client.get("/eval", params={"keyword": "宠物 出行"})
        assert eval_page.status_code == 200
        assert "带宠乘车规则不透明" in eval_page.text
        assert "宠物友好酒店难找" in eval_page.text
        assert "100.0%" in eval_page.text


def test_golden_set_page_api_and_persistence(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("XHS_ACCESS_TOKEN", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    task_v1 = _seed_report(
        app,
        keyword="宠物 出行",
        created_at="2026-12-10T00:00:00Z",
        pain_titles=["带宠乘车规则不透明", "酒店押金退还慢"],
        prompt_version="2026.12-v1",
    )
    task_v2 = _seed_report(
        app,
        keyword="宠物 出行",
        created_at="2026-12-16T00:00:00Z",
        pain_titles=["带宠乘车规则不透明", "宠物友好酒店难找", "价格太贵"],
        prompt_version="2026.12-v2",
    )
    task_other = _seed_report(
        app,
        keyword="小个子 穿搭",
        created_at="2026-12-15T00:00:00Z",
        pain_titles=["衣服尺码偏大"],
        prompt_version="2026.12-v2",
    )
    with TestClient(app) as client:
        page = client.get("/eval")
        assert page.status_code == 200
        assert "效果评估" in page.text
        assert 'id="goldenForm"' in page.text
        assert 'href="/eval"' in page.text
        assert "还没有黄金集条目" in page.text
        assert "暂无评估结果" in page.text

        # 空白折叠与别名去重
        saved = client.post(
            "/api/golden-set",
            json={
                "keyword": " 宠物  出行 ",
                "title": " 带宠乘车规则不透明 ",
                "aliases": ["带狗坐高铁", "带狗坐高铁", " ", "带宠乘车规则不透明"],
            },
        )
        assert saved.status_code == 201, saved.text
        item = saved.json()["item"]
        assert item["keyword"] == "宠物 出行"
        assert item["title"] == "带宠乘车规则不透明"
        assert item["aliases"] == ["带狗坐高铁"]

        # 同关键词同标题更新别名，不产生重复条目
        updated = client.post(
            "/api/golden-set",
            json={
                "keyword": "宠物 出行",
                "title": "带宠乘车规则不透明",
                "aliases": ["宠物乘车"],
            },
        )
        assert updated.status_code == 201
        assert updated.json()["item"]["id"] == item["id"]
        assert updated.json()["item"]["aliases"] == ["宠物乘车"]
        assert len(app.state.repo.list_golden_items("宠物 出行")) == 1

        second = client.post(
            "/api/golden-set",
            json={"keyword": "宠物 出行", "title": "宠物友好酒店难找", "aliases": []},
        )
        assert second.status_code == 201
        third = client.post(
            "/api/golden-set",
            json={"keyword": "宠物 出行", "title": "出行成本高", "aliases": ["太贵"]},
        )
        assert third.status_code == 201

        blank_keyword = client.post(
            "/api/golden-set", json={"keyword": "   ", "title": "标准痛点", "aliases": []}
        )
        assert blank_keyword.status_code == 400
        assert "关键词不能为空" in blank_keyword.json()["detail"]
        blank_title = client.post(
            "/api/golden-set", json={"keyword": "宠物 出行", "title": "   ", "aliases": []}
        )
        assert blank_title.status_code == 400
        assert "标准痛点标题不能为空" in blank_title.json()["detail"]
        missing_title = client.post(
            "/api/golden-set", json={"keyword": "宠物 出行", "title": "", "aliases": []}
        )
        assert missing_title.status_code == 422

        page = client.get("/eval")
        assert "带宠乘车规则不透明" in page.text
        assert "宠物友好酒店难找" in page.text
        assert "出行成本高" in page.text
        assert "宠物乘车" in page.text
        # 按提示词版本汇总与明细
        assert "2026.12-v1" in page.text
        assert "2026.12-v2" in page.text
        assert "33.3%" in page.text
        assert "50.0%" in page.text
        assert "100.0%" in page.text
        assert "宠物友好酒店难找、出行成本高" in page.text
        assert f"/reports/{task_v1}" in page.text
        assert f"/reports/{task_v2}" in page.text
        # 未维护黄金集的关键词不进入评估明细
        assert f"/reports/{task_other}" not in page.text
        # 报告页提供快捷入口并预填关键词
        report_page = client.get(f"/reports/{task_v1}")
        assert report_page.status_code == 200
        assert "/eval?keyword=" in report_page.text
        prefill = client.get("/eval", params={"keyword": "宠物 出行"})
        assert 'value="宠物 出行"' in prefill.text

        # 删除全部黄金集条目后页面回到空状态
        items = app.state.repo.list_golden_items()
        assert len(items) == 3
        for golden in items:
            deleted = client.delete(f"/api/golden-set/{golden['id']}")
            assert deleted.status_code == 200
            assert deleted.json()["deleted"] is True
        again = client.delete(f"/api/golden-set/{items[0]['id']}")
        assert again.status_code == 404
        assert "黄金集条目不存在" in again.json()["detail"]
        empty_page = client.get("/eval")
        assert "还没有黄金集条目" in empty_page.text
        assert "暂无评估结果" in empty_page.text

    # 模拟重启后仍能读取已保存的黄金集
    repo = app.state.repo
    repo.upsert_golden_item(keyword="宠物 出行", title="带宠乘车规则不透明", aliases=["宠物乘车"])
    reloaded_settings = make_settings(tmp_path)
    reloaded_app = create_app(reloaded_settings)
    reloaded_items = reloaded_app.state.repo.list_golden_items("宠物 出行")
    assert len(reloaded_items) == 1
    assert reloaded_items[0]["aliases"] == ["宠物乘车"]
