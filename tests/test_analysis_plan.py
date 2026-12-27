"""自动分块规划、费用预估与报告前确认流程测试。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.pipeline.corpus import build_corpus
from xhs_insight.pipeline.planner import build_plan_bundle
from xhs_insight.web.app import create_app


def _wait_status(client: TestClient, task_id: str, target: set[str], timeout: float = 15.0) -> str:
    deadline = time.time() + timeout
    status = ""
    while time.time() < deadline:
        status = client.get(f"/api/tasks/{task_id}").json()["task"]["status"]
        if status in target:
            return status
        time.sleep(0.05)
    return status


def _create_collected_demo_task(client: TestClient, monkeypatch) -> str:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    created = client.post(
        "/api/tasks",
        json={
            "keyword": "人体工学椅",
            "demo": True,
            "mode": "collect",
            "template_id": "pain_point",
        },
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["task_id"]
    status = _wait_status(client, task_id, {"collected", "failed", "needs_manual_input"})
    assert status == "collected", status
    return task_id


def test_analysis_plan_options_and_confirm_flow(tmp_path: Path, monkeypatch) -> None:
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        task_id = _create_collected_demo_task(client, monkeypatch)

        plan_resp = client.post(f"/api/tasks/{task_id}/analysis-plan", json={})
        assert plan_resp.status_code == 200, plan_resp.text
        bundle = plan_resp.json()
        assert bundle["recommended_mode"] == "balanced"
        assert bundle["digest"]
        options = {item["mode"]: item for item in bundle["options"]}
        assert set(options) == {"fast", "balanced", "quality"}
        assert options["fast"]["chunks"] <= options["balanced"]["chunks"] <= options["quality"]["chunks"]
        assert all(opt["feasible"] for opt in options.values())
        assert all(opt["max_calls"] >= 0 for opt in options.values())
        # 演示模式不调用 LLM，预计调用与预计费用都应为 0
        assert options["fast"]["calls"] == 0
        assert options["fast"]["estimated_cost"] is None
        # 三档都启用时，分块越小计划输入 token 不应反而更少
        assert options["quality"]["input_tokens"] >= options["fast"]["input_tokens"]

        # 错误的方案摘要应被拒绝，提示重新获取方案
        stale = client.post(
            f"/api/tasks/{task_id}/analyze",
            json={"mode": "fast", "confirm": True, "plan_digest": "stale-digest"},
        )
        assert stale.status_code == 409
        assert "重新获取方案" in stale.text

        # 按所选档位确认执行
        confirmed = client.post(
            f"/api/tasks/{task_id}/analyze",
            json={
                "mode": "fast",
                "confirm": True,
                "plan_digest": bundle["digest"],
            },
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["mode"] == "fast"
        status = _wait_status(client, task_id, {"report_ready", "partial_report", "failed"})
        assert status == "report_ready", status

        raw = app.state.repo.get_task(task_id)
        assert raw["analysis_mode"] == "fast"
        plan_snapshot = json.loads(raw["analysis_plan_json"])
        assert plan_snapshot["kind"] == "final"
        assert plan_snapshot["mode"] == "fast"
        assert plan_snapshot["execution"]["chunk_token_budget"] == 40000

        report = json.loads(app.state.repo.get_report(task_id)["json"])
        assert report["analysis_plan"]["mode"] == "fast"
        assert report["analysis_plan"]["label"] == "快速"
        assert report["analysis_plan"]["chunks"] == options["fast"]["chunks"]
        assert report["analysis_plan"]["actual"]["calls"] >= 0

        page = client.get(f"/reports/{task_id}")
        assert page.status_code == 200
        assert "分析方案" in page.text
        assert "分析费用估算" in page.text
        md = client.get(f"/reports/{task_id}/download/md").text
        assert "| 分析方案 |" in md
        assert "| 分块与调用 |" in md
        exported_html = client.get(f"/reports/{task_id}/download/html").text
        assert "分析方案" in exported_html


def test_analysis_plan_safety_cap_blocks_infeasible_mode(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        analysis_plan={"safety": {"max_calls_per_task": 1}},
    )
    runtime_settings = settings
    from tests.conftest import default_request, make_runtime

    runtime = make_runtime(
        tmp_path / "unit",
        analysis_plan={"safety": {"max_calls_per_task": 1}},
    )
    request = default_request(runtime_settings, keyword="宠物出行")
    task = {"id": "task-plan", "keyword": "宠物出行", "template_id": "pain_point", "notes_count": 2, "comments_count": 4}
    from xhs_insight.models import Comment, Note

    notes = [
        Note(note_id=f"n{i}", source="demo", platform="xiaohongshu", title=f"标题{i}", content="内容" * 200, content_hash=f"h{i}")
        for i in range(2)
    ]
    comments = [
        Comment(comment_id=f"c{i}", note_id="n0", source="demo", platform="xiaohongshu", content="评论内容" * 20, content_hash=f"ch{i}")
        for i in range(4)
    ]
    bundle = build_plan_bundle(notes, comments, task=task, settings=runtime.settings, template_id="pain_point")
    options = {item["mode"]: item for item in bundle["options"]}
    assert options["fast"]["feasible"] is False
    assert any("安全上限" in warning for warning in options["fast"]["warnings"])


def test_data_page_exposes_default_mode_and_advanced_override(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/data")
        assert page.status_code == 200
        assert 'id="llmAnalysisDefaultMode"' in page.text
        assert 'id="llmManualBudget"' in page.text
        assert 'id="llmManualOverrideEnabled"' in page.text
        assert "普通使用无需修改" in page.text


def test_planner_output_budget_covers_extraction_output_tokens(tmp_path: Path) -> None:
    from tests.conftest import make_runtime
    from xhs_insight.config import LLMPricingConfig
    from xhs_insight.models import Note

    runtime = make_runtime(tmp_path)
    runtime.settings.llm.stage_max_tokens.extract = 100000
    runtime.settings.llm.pricing = LLMPricingConfig(
        currency="CNY", input_per_million=2.0, output_per_million=8.0
    )
    notes = [
        Note(
            note_id=f"n{i}",
            source="demo",
            platform="xiaohongshu",
            title=f"标题{i}",
            content="正文内容" * 1500,
            content_hash=f"h{i}",
        )
        for i in range(4)
    ]
    task = {
        "id": "t-output",
        "keyword": "测试",
        "template_id": "reputation",
        "notes_count": len(notes),
        "comments_count": 0,
    }
    bundle = build_plan_bundle(
        notes, [], task=task, settings=runtime.settings, template_id="reputation"
    )
    for option in bundle["options"]:
        assert option["max_output_tokens"] >= option["chunks"] * option["chunk_token_budget"]
        assert option["max_output_tokens"] <= runtime.settings.analysis_plan.safety.max_output_tokens_per_task
        assert option["execution"]["stage_max_tokens"]["extract"] >= 16000
        assert option["estimated_cost_upper"] >= option["estimated_cost"]


def test_planner_exposes_peak_offpeak_and_cache_cost_breakdown(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from tests.conftest import make_runtime
    from xhs_insight.config import LLMPricingConfig, ModelEndpointConfig
    from xhs_insight.models import Note

    runtime = make_runtime(tmp_path)
    runtime.settings.llm.primary = ModelEndpointConfig(
        model="deepseek-flash", base_url="https://api.deepseek.com", api_key_env="DEEPSEEK_API_KEY"
    )
    runtime.settings.llm.pricing = LLMPricingConfig(source="deepseek_official", currency="CNY")
    notes = [
        Note(
            note_id=f"n{i}",
            source="demo",
            platform="xiaohongshu",
            title=f"标题{i}",
            content="正文内容" * 1200,
            content_hash=f"h{i}",
        )
        for i in range(6)
    ]
    task = {
        "id": "t-cost-period",
        "keyword": "测试",
        "template_id": "reputation",
        "notes_count": len(notes),
        "comments_count": 0,
    }
    peak_time = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)  # 北京周一 10:00 高峰
    bundle = build_plan_bundle(
        notes, [], task=task, settings=runtime.settings, template_id="reputation", now=peak_time
    )
    for option in bundle["options"]:
        assert option["pricing_period"] == "peak"
        assert option["pricing_configured"] is True
        assert option["peak_cost"] == pytest.approx(option["estimated_cost"])
        assert option["off_peak_cost"] == pytest.approx(option["peak_cost"] / 2, rel=1e-3)
        assert option["worst_case_cost"] >= option["estimated_cost"]
        assert option["cache_hit_tokens"] <= option["input_tokens"]
        assert option["cost_breakdown"]["period"] == "peak"

    offpeak_time = datetime(2026, 12, 26, 2, 0, tzinfo=timezone.utc)  # 北京周六 10:00 空闲
    off_bundle = build_plan_bundle(
        notes, [], task=task, settings=runtime.settings, template_id="reputation", now=offpeak_time
    )
    assert off_bundle["options"][0]["pricing_period"] == "off_peak"
    assert off_bundle["options"][0]["estimated_cost"] == pytest.approx(
        off_bundle["options"][0]["off_peak_cost"]
    )


def test_planner_matches_corpus_chunking(tmp_path: Path) -> None:
    from tests.conftest import make_runtime
    from xhs_insight.models import Comment, Note

    runtime = make_runtime(tmp_path)
    notes = [
        Note(
            note_id=f"n{i}",
            source="demo",
            platform="xiaohongshu" if i % 2 == 0 else "bilibili",
            title=f"笔记{i}",
            content="正文内容" * 800,
            content_hash=f"hn{i}",
        )
        for i in range(6)
    ]
    comments = [
        Comment(
            comment_id=f"c{i}",
            note_id=f"n{i % 6}",
            source="demo",
            platform="xiaohongshu" if i % 2 == 0 else "bilibili",
            content="评论内容" * 30,
            content_hash=f"hc{i}",
        )
        for i in range(30)
    ]
    task = {"id": "t-match", "keyword": "测试", "template_id": "pain_point", "notes_count": len(notes), "comments_count": len(comments)}
    bundle = build_plan_bundle(notes, comments, task=task, settings=runtime.settings, template_id="pain_point")
    for option in bundle["options"]:
        corpus = build_corpus(
            notes,
            comments,
            chunk_token_budget=option["execution"]["chunk_token_budget"],
            max_chunks=option["execution"]["max_extract_chunks"],
            max_note_chars=option["execution"]["max_note_chars"],
            max_comments_per_note=option["execution"]["corpus_max_comments_per_note"],
        )
        assert option["chunks"] == len(corpus.chunks)
        assert option["analyzed_notes"] == corpus.notes_included
        assert option["analyzed_comments"] == corpus.comments_included
