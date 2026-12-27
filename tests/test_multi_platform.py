"""阶段 B1 多平台底座测试：platform 主键、联合采集、平台分解与失败隔离。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import default_request, make_runtime, make_settings
from xhs_insight.models import Comment, Evidence, Note
from xhs_insight.pipeline.corpus import build_corpus, verify_evidence
from xhs_insight.utils import dumps_json
from xhs_insight.web.app import create_app

MULTI_SOURCES = [
    {"id": "demo_xhs", "type": "fixture", "enabled": True, "priority": 0, "platform": "xiaohongshu"},
    {"id": "demo_bili", "type": "fixture", "enabled": True, "priority": 1, "platform": "bilibili"},
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]

FAIL_SOURCES = [
    {
        "id": "broken_weibo",
        "type": "mcp",
        "enabled": True,
        "priority": 0,
        "platform": "weibo",
        "transport": "http",
        "url": "http://127.0.0.1:9/mcp",
        "tools_allowlist": ["search_feeds"],
        "timeout_s": 2,
    },
    {"id": "demo_bili", "type": "fixture", "enabled": True, "priority": 1, "platform": "bilibili"},
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]


def _wait_for_task(client: TestClient, task_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    data = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] not in ("pending", "collecting", "analyzing"):
            return data
        time.sleep(0.05)
    return data


def test_repository_platform_primary_key_copy_and_attempts(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    repo = runtime.repo
    task = runtime.orchestrator.prepare_task(
        default_request(runtime.settings, keyword="平台测试"), mode="collect"
    )
    notes = [
        Note(
            note_id="same-id",
            source="demo_xhs",
            platform="xiaohongshu",
            title="小红书笔记",
            content="带狗坐高铁只能托运",
            content_hash="hash-xhs",
            collected_at="2026-12-16T00:00:00Z",
        ),
        Note(
            note_id="same-id",
            source="demo_bili",
            platform="bilibili",
            title="B站视频",
            content="视频里讲了宠物托运流程",
            content_type="video",
            transcript="字幕内容：宠物托运需要检疫证明",
            content_hash="hash-bili",
            collected_at="2026-12-16T00:00:00Z",
        ),
    ]
    comments = [
        Comment(
            comment_id="same-comment",
            note_id="same-id",
            source="demo_xhs",
            platform="xiaohongshu",
            content="小红书评论：托运太麻烦",
            content_hash="chash-xhs",
            collected_at="2026-12-16T00:00:00Z",
        ),
        Comment(
            comment_id="same-comment",
            note_id="same-id",
            source="demo_bili",
            platform="bilibili",
            content="B站评论：希望有详细攻略",
            content_hash="chash-bili",
            collected_at="2026-12-16T00:00:00Z",
        ),
    ]
    assert repo.save_notes_comments(task["id"], notes, comments) == (2, 2)
    assert repo.save_notes_comments(task["id"], notes, comments) == (0, 0)

    loaded_notes = repo.load_notes(task["id"])
    assert {(note.platform, note.note_id) for note in loaded_notes} == {
        ("xiaohongshu", "same-id"),
        ("bilibili", "same-id"),
    }
    bili = next(note for note in loaded_notes if note.platform == "bilibili")
    assert bili.content_type == "video"
    assert bili.transcript == "字幕内容：宠物托运需要检疫证明"
    loaded_comments = repo.load_comments(task["id"])
    assert len(loaded_comments) == 2
    assert {comment.platform for comment in loaded_comments} == {"xiaohongshu", "bilibili"}

    new_task = runtime.orchestrator.prepare_task(
        default_request(runtime.settings, keyword="平台测试"), mode="collect"
    )
    assert repo.copy_task_data(task["id"], new_task["id"]) == (2, 2)
    copied = repo.load_notes(new_task["id"])
    assert {note.platform for note in copied} == {"xiaohongshu", "bilibili"}
    assert any(note.transcript for note in copied if note.platform == "bilibili")

    repo.insert_attempt(
        task_id=task["id"],
        source_id="demo_bili",
        platform="bilibili",
        attempt_order=1,
        started_at="2026-12-16T00:00:00Z",
        finished_at="2026-12-16T00:00:01Z",
        outcome="success",
        notes_valid=1,
        comments_valid=1,
    )
    attempts = repo.list_attempts(task["id"])
    assert attempts[0]["platform"] == "bilibili"

    repo.update_task(task["id"], platform_stats_json=dumps_json([{"platform": "bilibili"}]))
    assert json.loads(repo.get_task(task["id"])["platform_stats_json"])[0]["platform"] == "bilibili"


def test_corpus_and_evidence_keep_platform_when_ids_collide() -> None:
    notes = [
        Note(
            note_id="same-note",
            source="demo_xhs",
            platform="xiaohongshu",
            title="小红书标题",
            content="小红书正文",
            content_hash="h1",
        ),
        Note(
            note_id="same-note",
            source="demo_bili",
            platform="bilibili",
            title="B站标题",
            content="B站正文",
            content_hash="h2",
        ),
    ]
    comments = [
        Comment(
            comment_id="same-comment",
            note_id="same-note",
            source="demo_xhs",
            platform="xiaohongshu",
            content="小红书评论内容足够长",
            content_hash="c1",
        ),
        Comment(
            comment_id="same-comment",
            note_id="same-note",
            source="demo_bili",
            platform="bilibili",
            content="B站评论内容也足够长",
            content_hash="c2",
        ),
    ]
    corpus = build_corpus(notes, comments, chunk_token_budget=10000, max_chunks=5)
    assert ("comment", "xiaohongshu", "same-comment") in corpus.text_lookup
    assert ("comment", "bilibili", "same-comment") in corpus.text_lookup
    assert corpus.text_lookup[("comment", "bilibili", "same-comment")] == "B站评论内容也足够长"

    kept, total, passed = verify_evidence(
        [
            Evidence(
                type="comment",
                id="same-comment",
                quote="B站评论内容也足够长",
                platform="bilibili",
            )
        ],
        corpus.text_lookup,
    )
    assert (total, passed) == (1, 1)
    assert kept[0].platform == "bilibili"

    wrong, _, passed_wrong = verify_evidence(
        [
            Evidence(
                type="comment",
                id="same-comment",
                quote="小红书评论内容足够长",
                platform="bilibili",
            )
        ],
        corpus.text_lookup,
    )
    assert passed_wrong == 0 and wrong == []


def test_corpus_interleaves_platforms_and_caps_comments_per_note() -> None:
    notes = [
        Note(
            note_id="dy-top",
            source="demo_douyin",
            platform="douyin",
            title="抖音高赞视频",
            content="抖音正文",
            liked=100000,
            content_hash="n-dy-1",
        ),
        Note(
            note_id="xhs-1",
            source="demo_xhs",
            platform="xiaohongshu",
            title="小红书笔记一",
            content="小红书正文一",
            liked=500,
            content_hash="n-xhs-1",
        ),
        Note(
            note_id="xhs-2",
            source="demo_xhs",
            platform="xiaohongshu",
            title="小红书笔记二",
            content="小红书正文二",
            liked=300,
            content_hash="n-xhs-2",
        ),
        Note(
            note_id="zhihu-1",
            source="demo_zhihu",
            platform="zhihu",
            title="知乎回答",
            content="知乎正文",
            liked=80,
            content_hash="n-zh-1",
        ),
    ]
    comments = [
        Comment(
            comment_id=f"dy-c{i}",
            note_id="dy-top",
            source="demo_douyin",
            platform="douyin",
            content=f"抖音评论{i}",
            like_count=100 - i,
            content_hash=f"c-dy-{i}",
        )
        for i in range(1, 21)
    ]
    corpus = build_corpus(
        notes, comments, chunk_token_budget=5000, max_chunks=5, max_comments_per_note=6
    )
    keys = set(corpus.text_lookup)
    for key in (
        ("note", "douyin", "dy-top"),
        ("note", "xiaohongshu", "xhs-1"),
        ("note", "xiaohongshu", "xhs-2"),
        ("note", "zhihu", "zhihu-1"),
    ):
        assert key in keys
    dy_comments = [key for key in keys if key[0] == "comment" and key[2].startswith("dy-c")]
    assert len(dy_comments) == 6
    assert ("comment", "douyin", "dy-c7") not in keys
    assert corpus.truncated is True
    unlimited = build_corpus(notes, comments, chunk_token_budget=5000, max_chunks=5)
    unlimited_comments = [
        key for key in unlimited.text_lookup if key[0] == "comment" and key[2].startswith("dy-c")
    ]
    assert len(unlimited_comments) == 20
    assert unlimited.truncated is False
    note_order = [
        (entry.platform, entry.id)
        for chunk in corpus.chunks
        for entry in chunk.entries
        if entry.type == "note"
    ]
    assert note_order[:4] == [
        ("douyin", "dy-top"),
        ("xiaohongshu", "xhs-1"),
        ("zhihu", "zhihu-1"),
        ("xiaohongshu", "xhs-2"),
    ]


def test_multi_platform_collection_report_and_failure_isolation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime = make_runtime(tmp_path, sources=MULTI_SOURCES)
    request = default_request(
        runtime.settings,
        keyword="宠物 出行",
        platforms=["xiaohongshu", "bilibili"],
    )
    task = runtime.orchestrator.prepare_task(request, mode="run")
    assert task["source_policy"] == "multi_platform"
    params = json.loads(task["params_json"])
    assert params["platforms"] == ["xiaohongshu", "bilibili"]

    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "partial_report"
    final = runtime.repo.get_task(task["id"])
    assert final["status"] == "partial_report"
    assert final["degraded"] == 0
    assert final["fallback_reason"] == "NONE"
    assert set((final["source_used"] or "").split(",")) == {"demo_xhs", "demo_bili"}
    assert final["notes_count"] == 28
    assert final["comments_count"] >= 200

    notes = runtime.repo.load_notes(task["id"])
    assert sum(1 for note in notes if note.platform == "xiaohongshu") == 14
    assert sum(1 for note in notes if note.platform == "bilibili") == 14
    assert all(note.platform in ("xiaohongshu", "bilibili") for note in notes)

    attempts = runtime.repo.list_attempts(task["id"])
    assert [(a["source_id"], a["platform"]) for a in attempts] == [
        ("demo_xhs", "xiaohongshu"),
        ("demo_bili", "bilibili"),
    ]

    stats = json.loads(final["platform_stats_json"])
    by_platform = {row["platform"]: row for row in stats}
    assert set(by_platform) == {"xiaohongshu", "bilibili"}
    assert by_platform["xiaohongshu"]["status"] == "ok"
    assert by_platform["bilibili"]["status"] == "ok"
    assert by_platform["xiaohongshu"]["notes"] == 14
    assert by_platform["bilibili"]["notes"] == 14
    assert by_platform["xiaohongshu"]["quality_score"] >= 60
    assert by_platform["xiaohongshu"]["label"] == "小红书"
    assert by_platform["bilibili"]["label"] == "B站"

    report = runtime.repo.get_report(task["id"])
    assert report is not None
    doc = json.loads(report["json"])
    assert doc["schema_version"] == "1.1"
    assert len(doc["platform_stats"]) == 2
    assert {row["platform"] for row in doc["platform_stats"]} == {"xiaohongshu", "bilibili"}
    assert doc["platform_breakdown"] == []
    assert {item["platform"] for item in doc["excerpts"]} == {"xiaohongshu", "bilibili"}
    assert "## 平台分解" in report["markdown"]
    assert "小红书" in report["markdown"] and "B站" in report["markdown"]

    # 单平台失败只标记该平台，不影响其他平台
    runtime_fail = make_runtime(tmp_path / "fail", sources=FAIL_SOURCES)
    fail_request = default_request(
        runtime_fail.settings,
        keyword="宠物 出行",
        platforms=["weibo", "bilibili"],
    )
    fail_task = runtime_fail.orchestrator.prepare_task(fail_request, mode="collect")
    fail_status = asyncio.run(runtime_fail.orchestrator.execute_task(fail_task["id"]))
    assert fail_status == "collected"
    fail_final = runtime_fail.repo.get_task(fail_task["id"])
    assert fail_final["degraded"] == 0
    fail_notes = runtime_fail.repo.load_notes(fail_task["id"])
    assert {note.platform for note in fail_notes} == {"bilibili"}
    fail_stats = {row["platform"]: row for row in json.loads(fail_final["platform_stats_json"])}
    assert fail_stats["bilibili"]["status"] == "ok"
    assert fail_stats["weibo"]["status"] == "failed"
    assert fail_stats["weibo"]["notes"] == 0
    assert fail_stats["weibo"]["error"]
    fail_attempts = runtime_fail.repo.list_attempts(fail_task["id"])
    assert any(a["platform"] == "weibo" and a["outcome"] == "failed" for a in fail_attempts)


def test_platform_quota_marks_only_that_platform_degraded(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, sources=MULTI_SOURCES)
    request = default_request(
        runtime.settings,
        keyword="宠物 出行",
        platforms=["xiaohongshu", "bilibili"],
        platform_quotas={"bilibili": {"max_notes": 5}},
    )
    task = runtime.orchestrator.prepare_task(request, mode="collect")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "collected"
    final = runtime.repo.get_task(task["id"])
    assert final["degraded"] == 0
    stats = {row["platform"]: row for row in json.loads(final["platform_stats_json"])}
    assert stats["xiaohongshu"]["status"] == "ok"
    assert stats["xiaohongshu"]["notes"] == 14
    assert stats["bilibili"]["status"] == "degraded"
    assert stats["bilibili"]["notes"] == 5
    assert stats["bilibili"]["error"]


def test_platform_quota_gate_overrides_apply_to_scope_and_refresh(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path, sources=MULTI_SOURCES)
    request = default_request(
        runtime.settings,
        keyword="宠物 出行",
        platforms=["xiaohongshu", "bilibili"],
        platform_quotas={
            "bilibili": {
                "min_quality_score": 100,
                "min_comments_ratio": 0.8,
                "max_noise_ratio": 0.0,
                "max_duplicate_ratio": 0.2,
                "noise_keywords": ["互粉互关", "打卡"],
            }
        },
    )
    scoped, gate = runtime.orchestrator._scoped_request(request, "bilibili")
    assert gate.min_quality_score == 100
    assert gate.min_comments_ratio == 0.8
    assert gate.max_noise_ratio == 0.0
    assert gate.max_duplicate_ratio == 0.2
    assert gate.noise_keywords == ["互粉互关", "打卡"]
    # 未配置覆盖的平台仍使用全局门槛
    other_scoped, other_gate = runtime.orchestrator._scoped_request(request, "xiaohongshu")
    assert other_gate is request.quality_gate
    assert other_scoped is request

    task = runtime.orchestrator.prepare_task(request, mode="collect")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "collected"
    final = runtime.repo.get_task(task["id"])
    stats = {row["platform"]: row for row in json.loads(final["platform_stats_json"])}
    assert stats["xiaohongshu"]["status"] == "ok"
    assert stats["bilibili"]["status"] == "degraded"
    assert "noise_high" in (stats["bilibili"]["error"] or "")

    refreshed = {
        row["platform"]: row for row in runtime.orchestrator.refresh_platform_stats(task["id"])
    }
    assert refreshed["xiaohongshu"]["status"] == "ok"
    assert refreshed["bilibili"]["status"] == "degraded"
    assert refreshed["bilibili"]["quality_score"] == stats["bilibili"]["quality_score"]


def test_platform_quota_ui_and_api_filters_quotas(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=MULTI_SOURCES)
    app = create_app(settings)
    with TestClient(app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert "平台独立配额" in home.text
        assert 'data-quota-platform="bilibili"' in home.text
        assert 'data-quota-field="max_notes"' in home.text
        assert 'data-quota-field="min_quality_score"' in home.text
        # 未配置自动源的平台不出现配额输入
        assert 'data-quota-platform="weibo"' not in home.text

        created = client.post(
            "/api/tasks",
            json={
                "keyword": "宠物 出行",
                "platforms": ["xiaohongshu", "bilibili"],
                "mode": "collect",
                "platform_quotas": {
                    "BILIBILI": {"max_notes": 4, "min_quality_score": 95},
                    "weibo": {"max_notes": 2},
                },
            },
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        data = _wait_for_task(client, task_id)
        assert data["task"]["status"] == "collected", data
        params = json.loads(app.state.repo.get_task(task_id)["params_json"])
        assert set(params["platform_quotas"]) == {"bilibili"}
        assert params["platform_quotas"]["bilibili"]["max_notes"] == 4
        assert params["platform_quotas"]["bilibili"]["min_quality_score"] == 95
        stats = {row["platform"]: row for row in data["task"]["platform_stats"]}
        assert stats["xiaohongshu"]["status"] == "ok"
        assert stats["xiaohongshu"]["notes"] == 14
        assert stats["bilibili"]["status"] == "degraded"
        assert stats["bilibili"]["notes"] == 4

        invalid = client.post(
            "/api/tasks",
            json={
                "keyword": "宠物 出行",
                "platforms": ["xiaohongshu"],
                "mode": "collect",
                "platform_quotas": {"xiaohongshu": {"min_quality_score": 150}},
            },
        )
        assert invalid.status_code == 422


def test_demo_report_contains_platform_breakdown(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    request = default_request(runtime.settings, keyword="宠物 出行", demo_mode=True)
    task = runtime.orchestrator.prepare_task(request, mode="run")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "report_ready"
    report = runtime.repo.get_report(task["id"])
    assert report is not None
    doc = json.loads(report["json"])
    assert doc["schema_version"] == "1.1"
    assert len(doc["platform_stats"]) == 1
    assert doc["platform_stats"][0]["platform"] == "xiaohongshu"
    assert doc["platform_stats"][0]["status"] == "ok"
    assert len(doc["platform_breakdown"]) == len(doc["pain_points"])
    assert all("xiaohongshu" in row["platforms"] for row in doc["platform_breakdown"])
    assert "## 平台分解" in report["markdown"]
    assert "痛点证据的平台来源" in report["markdown"]
    assert "小红书" in report["markdown"]


def test_multi_platform_api_and_pages(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=MULTI_SOURCES)
    app = create_app(settings)
    with TestClient(app) as client:
        platforms = client.get("/api/platforms")
        assert platforms.status_code == 200
        rows = {row["id"]: row for row in platforms.json()["platforms"]}
        assert rows["xiaohongshu"]["available"] is True
        assert rows["bilibili"]["available"] is True
        assert rows["bilibili"]["sources"] == ["demo_bili"]
        assert rows["weibo"]["available"] is False

        home = client.get("/")
        assert home.status_code == 200
        assert "采集平台" in home.text
        assert "B站" in home.text

        rejected = client.post(
            "/api/tasks", json={"keyword": "宠物 出行", "platforms": ["weibo"], "mode": "collect"}
        )
        assert rejected.status_code == 400
        assert "暂无可用的自动数据源" in rejected.json()["detail"]

        created = client.post(
            "/api/tasks",
            json={
                "keyword": "宠物 出行",
                "platforms": ["xiaohongshu", "bilibili"],
                "mode": "collect",
            },
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        data = _wait_for_task(client, task_id)
        assert data["task"]["status"] == "collected", data
        assert data["task"]["platforms"] == ["xiaohongshu", "bilibili"]
        assert len(data["task"]["platform_stats"]) == 2

        detail = client.get(f"/tasks/{task_id}")
        assert detail.status_code == 200
        assert "平台采集分解" in detail.text
        assert "B站" in detail.text
        assert "达标" in detail.text

        data_page = client.get(f"/tasks/{task_id}/data?kind=notes")
        assert data_page.status_code == 200
        assert "小红书" in data_page.text
        assert "B站" in data_page.text
        assert 'name="platform"' in data_page.text
        assert 'data-platform-filter' in data_page.text

        only_xhs = client.get(f"/tasks/{task_id}/data?platform=xiaohongshu")
        assert only_xhs.status_code == 200
        assert 'value="xiaohongshu" selected' in only_xhs.text
        assert "带宠出行实测" in only_xhs.text
        assert "【B站】" not in only_xhs.text
        assert "笔记（14）" in only_xhs.text

        only_bili = client.get(f"/tasks/{task_id}/data?platform=bilibili&kind=comments")
        assert only_bili.status_code == 200
        assert 'value="bilibili" selected' in only_bili.text
        assert "【B站】" not in only_bili.text  # 只看评论时不渲染笔记标题
        assert "笔记（" not in only_bili.text
        assert "评论（" in only_bili.text
        assert "带宠出行实测" not in only_bili.text

        invalid_platform = client.get(f"/tasks/{task_id}/data?platform=not-exist")
        assert invalid_platform.status_code == 200
        assert 'value="" selected' in invalid_platform.text
        assert "带宠出行实测" in invalid_platform.text
