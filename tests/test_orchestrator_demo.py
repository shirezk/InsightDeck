import asyncio
import json
from pathlib import Path

from tests.conftest import FIXTURE_SOURCES, default_request, make_runtime
from xhs_insight.pipeline.corpus import normalize_for_match

BROKEN_SOURCES = [
    {
        "id": "broken_xhs",
        "type": "mcp",
        "enabled": True,
        "priority": 0,
        "transport": "http",
        "url": "http://127.0.0.1:9/mcp",
        "tools_allowlist": ["search_feeds", "get_comments"],
    },
    {"id": "fixture_src", "type": "fixture", "enabled": True, "priority": 1},
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "transport": "manual"},
]


def test_demo_mode_end_to_end_report(tmp_path) -> None:
    runtime = make_runtime(tmp_path)
    request = default_request(runtime.settings, keyword="宠物 出行", demo_mode=True)
    task = runtime.orchestrator.prepare_task(request, mode="run")
    events: list[str] = []
    status = asyncio.run(
        runtime.orchestrator.execute_task(
            task["id"], progress=lambda stage, message, percent: events.append(f"{percent}:{message}")
        )
    )
    assert status == "report_ready"
    final = runtime.repo.get_task(task["id"])
    assert final["degraded"] == 0
    assert final["fallback_reason"] == "NONE"
    assert final["source_used"] == "demo_xhs"
    assert final["quality_score"] >= 60
    assert final["notes_count"] == 14
    assert final["comments_count"] >= 100
    assert events, "应产生进度事件"

    points = runtime.repo.list_pain_points(task["id"])
    assert 5 <= len(points) <= 8
    assert points == sorted(points, key=lambda p: (-p.opportunity_score, p.rank))
    note_map = {n.note_id: f"{n.title}\n{n.content}" for n in runtime.repo.load_notes(task["id"])}
    comment_map = {c.comment_id: c.content for c in runtime.repo.load_comments(task["id"])}
    for point in points:
        assert point.opportunity_score > 0
        assert point.frequency >= 1
        assert 1 <= point.intensity <= 5 and 1 <= point.solution_gap <= 5
        assert point.evidence
        for ev in point.evidence:
            source_text = note_map.get(ev.id) if ev.type == "note" else comment_map.get(ev.id)
            assert source_text is not None
            assert normalize_for_match(ev.quote) in normalize_for_match(source_text)

    report = runtime.repo.get_report(task["id"])
    assert report is not None and report["status"] == "complete"
    doc = json.loads(report["json"])
    assert doc["schema_version"] == "1.1"
    assert doc["status"] == "complete"
    assert doc["stats"]["notes"] == 14
    assert len(doc["pain_points"]) == len(points)
    assert len(doc["opportunities"]) == 3
    assert doc["llm"]["models_used"] == ["local-demo-rules"]
    assert any("演示模式" in item for item in doc["limitations"])
    assert "AI 辅助分析" in doc["disclaimer"]
    assert "## 痛点排行榜" in report["markdown"]
    assert "## 机会与内容选题建议" in report["markdown"]
    assert "演示模式" in report["markdown"]
    assert Path(report["file_path_md"]).exists()
    assert Path(report["file_path_json"]).exists()


def test_collection_falls_back_when_primary_source_fails(tmp_path) -> None:
    runtime = make_runtime(tmp_path, sources=BROKEN_SOURCES)
    request = default_request(runtime.settings, keyword="宠物 出行")
    task = runtime.orchestrator.prepare_task(request, mode="collect")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "collected"
    final = runtime.repo.get_task(task["id"])
    assert final["degraded"] == 1
    assert final["fallback_reason"] == "PRIMARY_FAILED"
    assert final["source_used"] == "fixture_src"
    assert final["notes_count"] >= 10
    attempts = runtime.repo.list_attempts(task["id"])
    assert attempts[0]["source_id"] == "broken_xhs"
    assert attempts[0]["outcome"] == "failed"
    assert attempts[0]["error_type"] == "NETWORK_ERROR"
    assert attempts[1]["source_id"] == "fixture_src"
    assert attempts[1]["outcome"] == "success"
    # 主源失败一次，熔断未打开（阈值 3）
    assert runtime.orchestrator.breaker.snapshot("broken_xhs")["state"] == "CLOSED"
    assert runtime.orchestrator.breaker.snapshot("broken_xhs")["consecutive_failures"] == 1


def test_collection_cache_hit_copies_data(tmp_path) -> None:
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    request = default_request(runtime.settings, keyword="宠物 出行", max_notes=15, max_total_comments=200)
    first = runtime.orchestrator.prepare_task(request, mode="collect")
    status1 = asyncio.run(runtime.orchestrator.execute_task(first["id"]))
    assert status1 == "collected"
    first_final = runtime.repo.get_task(first["id"])
    assert first_final["degraded"] == 0
    assert first_final["cache_hit"] == 0

    second = runtime.orchestrator.prepare_task(request, mode="collect")
    status2 = asyncio.run(runtime.orchestrator.execute_task(second["id"]))
    assert status2 == "collected"
    second_final = runtime.repo.get_task(second["id"])
    assert second_final["cache_hit"] == 1
    assert second_final["cached_from_task_id"] == first["id"]
    assert second_final["notes_count"] == first_final["notes_count"]
    assert second_final["comments_count"] == first_final["comments_count"]
    assert runtime.repo.list_attempts(second["id"]) == []
    assert len(runtime.repo.load_notes(second["id"])) == first_final["notes_count"]


def test_missing_llm_key_falls_back_to_partial_report(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    request = default_request(runtime.settings, keyword="宠物 出行")
    task = runtime.orchestrator.prepare_task(request, mode="run")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "partial_report"
    final = runtime.repo.get_task(task["id"])
    assert final["llm_degraded"] == 1
    report = runtime.repo.get_report(task["id"])
    assert report is not None and report["status"] == "partial"
    doc = json.loads(report["json"])
    assert doc["status"] == "partial"
    assert doc["pain_points"] == []
    assert doc["opportunities"] == []
    assert len(doc["excerpts"]) > 0
    assert any("模型分析未完成" in item for item in doc["limitations"])
    assert "## 匿名原文摘录" in report["markdown"]
    assert runtime.repo.list_pain_points(task["id"]) == []
