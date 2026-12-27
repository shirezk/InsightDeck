"""知乎 / 抖音浏览器窗口登录流程、平台选择与多平台链路测试。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from tests.conftest import default_request, make_runtime, make_settings
from xhs_insight.adapters.base import AdapterFetchStats
from xhs_insight.models import (
    Comment,
    Evidence,
    HealthStatus,
    Note,
    PainPoint,
    PlatformQuota,
    QualityGate,
    SourceCapability,
)
from xhs_insight.pipeline.report import build_platform_matrix
from xhs_insight.utils import loads_json
from xhs_insight.web.app import create_app

BROWSER_SOURCES = [
    {
        "id": "zhihu_free",
        "type": "mcp",
        "enabled": True,
        "priority": 4,
        "platform": "zhihu",
        "transport": "stdio",
        "command": ["python", "-m", "xhs_insight.adapters.zhihu_mcp_server"],
        "tools_allowlist": ["search_content", "get_comments", "session_status", "login_start", "login_status"],
        "timeout_s": 30,
        "auth": {"mode": "browser_login"},
        "browser": {
            "profile_dir": "data/browser_profiles/zhihu",
            "login_ttl_s": 300,
            "allowed_hosts": ["www.zhihu.com", "zhihu.com"],
        },
    },
    {
        "id": "douyin_free",
        "type": "mcp",
        "enabled": True,
        "priority": 5,
        "platform": "douyin",
        "transport": "stdio",
        "command": ["python", "-m", "xhs_insight.adapters.douyin_mcp_server"],
        "tools_allowlist": ["search_content", "get_comments", "session_status", "login_start", "login_status"],
        "timeout_s": 30,
        "auth": {"mode": "browser_login"},
        "browser": {
            "profile_dir": "data/browser_profiles/douyin",
            "login_ttl_s": 300,
            "allowed_hosts": ["www.douyin.com", "douyin.com"],
        },
    },
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]


class FakeBrowserLoginClient:
    def __init__(
        self,
        *,
        start_payload: dict[str, Any] | None = None,
        status_payloads: list[dict[str, Any]] | None = None,
    ) -> None:
        self.tool_names = ["login_start", "login_status"]
        self.start_payload = start_payload or {
            "status": "opened",
            "message": "已打开知乎登录窗口，请在浏览器中完成登录",
        }
        self.status_payloads = list(
            status_payloads
            or [
                {"status": "pending", "logged_in": False, "message": "等待在浏览器窗口中完成登录…"},
                {"status": "ok", "logged_in": True, "message": "登录成功，登录态已保存"},
            ]
        )
        self.calls: list[str] = []
        self.closed = False

    async def connect(self) -> None:
        return None

    async def call_tool_result(self, name: str, arguments: dict, timeout_s: float):
        self.calls.append(name)
        if name == "login_start":
            return self.start_payload, []
        if name == "login_status":
            return self.status_payloads.pop(0) if self.status_payloads else {"status": "ok", "logged_in": True}, []
        raise AssertionError(f"unexpected tool {name}")

    async def close(self) -> None:
        self.closed = True


def test_browser_login_flow_and_health_entry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=BROWSER_SOURCES)
    app = create_app(settings)
    created_clients: list[FakeBrowserLoginClient] = []

    def factory(source):
        client = FakeBrowserLoginClient()
        created_clients.append(client)
        return client

    app.state.login_manager.client_factory = factory
    resets: list[str] = []
    monkeypatch.setattr(app.state.orchestrator, "reset_source", lambda sid: resets.append(sid))
    monkeypatch.setattr(app.state.orchestrator, "clear_health_probe_cache", lambda sid: None)

    with TestClient(app) as client:
        page = client.get("/health")
        assert page.status_code == 200
        assert 'data-login-qr="zhihu_free"' in page.text
        assert 'data-login-qr="douyin_free"' in page.text
        assert 'data-qr-panel="zhihu_free"' in page.text

        assert app.state.login_manager.supports(settings.source("zhihu_free"))
        assert app.state.login_manager.supports(settings.source("douyin_free"))
        assert set(app.state.login_manager.supported_source_ids()) == {"zhihu_free", "douyin_free"}

        created = client.post("/api/sources/zhihu_free/login-qr")
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["status"] == "qrcode_ready"
        assert body["mode"] == "browser_window"
        assert body["image"] == ""
        assert "登录窗口" in body["message"]

        pending = client.get("/api/sources/zhihu_free/login-qr/status")
        assert pending.json()["status"] == "pending"
        assert pending.json()["logged_in"] is False
        done = client.get("/api/sources/zhihu_free/login-qr/status")
        assert done.json()["status"] == "ok"
        assert done.json()["logged_in"] is True
        assert resets == ["zhihu_free"]
        assert created_clients and created_clients[0].closed is True
        assert client.get("/api/sources/zhihu_free/login-qr/status").json()["status"] == "no_session"


def test_browser_login_already_logged_in_error_and_cancel(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=BROWSER_SOURCES)
    app = create_app(settings)
    clients: list[FakeBrowserLoginClient] = []

    def factory(source):
        kind = getattr(factory, "kind", "ok")
        if kind == "already":
            client = FakeBrowserLoginClient(
                start_payload={"status": "already_logged_in", "message": "知乎已登录，无需重复登录"}
            )
        elif kind == "error":
            client = FakeBrowserLoginClient(
                start_payload={
                    "error": {
                        "code": "BROWSER_UNAVAILABLE",
                        "message": "未安装 Playwright，请先安装浏览器依赖",
                    }
                }
            )
        else:
            client = FakeBrowserLoginClient(
                status_payloads=[{"status": "pending", "logged_in": False, "message": "等待登录…"}]
            )
        clients.append(client)
        return client

    app.state.login_manager.client_factory = factory
    resets: list[str] = []
    monkeypatch.setattr(app.state.orchestrator, "reset_source", lambda sid: resets.append(sid))
    monkeypatch.setattr(app.state.orchestrator, "clear_health_probe_cache", lambda sid: None)

    with TestClient(app) as client:
        factory.kind = "already"
        response = client.post("/api/sources/douyin_free/login-qr")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "already_logged_in"
        assert response.json()["logged_in"] is True
        assert clients[-1].closed is True
        assert "douyin_free" in resets

        factory.kind = "error"
        failed = client.post("/api/sources/zhihu_free/login-qr")
        assert failed.status_code == 400
        assert "打开登录窗口失败" in failed.json()["detail"]
        assert "Playwright" in failed.json()["detail"]
        assert clients[-1].closed is True

        factory.kind = "ok"
        created = client.post("/api/sources/zhihu_free/login-qr")
        assert created.status_code == 200
        active = clients[-1]
        cancelled = client.delete("/api/sources/zhihu_free/login-qr")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert active.closed is True

        created2 = client.post("/api/sources/zhihu_free/login-qr")
        assert created2.status_code == 200
        active2 = clients[-1]
        app.state.login_manager._sessions["zhihu_free"]["created_at"] = time.monotonic() - 1000
        expired = client.get("/api/sources/zhihu_free/login-qr/status")
        assert expired.json()["status"] == "expired"
        assert "登录窗口已过期" in expired.json()["message"]
        assert active2.closed is True


def test_browser_login_web_qr_passthrough_and_expiry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=BROWSER_SOURCES)
    app = create_app(settings)
    qr_image = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"
    clients: list[FakeBrowserLoginClient] = []

    def factory(source):
        client = FakeBrowserLoginClient(
            start_payload={
                "status": "opened",
                "mode": "web_qr",
                "image": qr_image,
                "message": "请使用知乎 App 扫码登录（二维码已在页面内展示）",
            },
            status_payloads=[
                {"status": "pending", "logged_in": False, "message": "等待完成知乎扫码登录…"},
                {"status": "ok", "logged_in": True, "message": "登录成功"},
            ],
        )
        clients.append(client)
        return client

    app.state.login_manager.client_factory = factory
    monkeypatch.setattr(app.state.orchestrator, "reset_source", lambda sid: None)
    monkeypatch.setattr(app.state.orchestrator, "clear_health_probe_cache", lambda sid: None)

    with TestClient(app) as client:
        created = client.post("/api/sources/zhihu_free/login-qr")
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["status"] == "qrcode_ready"
        assert body["mode"] == "web_qr"
        assert body["image"] == qr_image
        assert "扫码登录" in body["message"]
        pending = client.get("/api/sources/zhihu_free/login-qr/status").json()
        assert pending["status"] == "pending"
        assert "扫码" in pending["message"]
        done = client.get("/api/sources/zhihu_free/login-qr/status").json()
        assert done["status"] == "ok"
        assert clients[0].closed is True

        # web_qr 会话过期提示为二维码过期，而不是登录窗口过期
        created2 = client.post("/api/sources/zhihu_free/login-qr")
        assert created2.status_code == 200
        app.state.login_manager._sessions["zhihu_free"]["created_at"] = time.monotonic() - 1000
        expired = client.get("/api/sources/zhihu_free/login-qr/status").json()
        assert expired["status"] == "expired"
        assert "二维码已过期" in expired["message"]
        assert clients[-1].closed is True


def test_platform_choices_show_auto_when_enabled_and_manual_when_disabled(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    enabled_sources = [BROWSER_SOURCES[0], BROWSER_SOURCES[1], BROWSER_SOURCES[2]]
    settings = make_settings(tmp_path, sources=enabled_sources)
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "zhihu_free" in page.text and "douyin_free" in page.text
        assert 'data-platform-mode="auto" value="zhihu"' in page.text
        assert 'data-platform-mode="auto" value="douyin"' in page.text
        assert 'data-platform-mode="manual" value="zhihu"' not in page.text
        assert "抖音" in page.text and "知乎" in page.text

    disabled_sources = [
        {**BROWSER_SOURCES[0], "enabled": False},
        {**BROWSER_SOURCES[1], "enabled": False},
        BROWSER_SOURCES[2],
    ]
    settings2 = make_settings(tmp_path / "b", sources=disabled_sources)
    app2 = create_app(settings2)
    with TestClient(app2) as client2:
        page2 = client2.get("/")
        assert page2.status_code == 200
        assert 'data-platform-mode="manual" value="zhihu"' in page2.text
        assert 'data-platform-mode="manual" value="douyin"' in page2.text
        assert "手动导入兜底" in page2.text


class FakePlatformAdapter:
    def __init__(self, cfg, platform: str) -> None:
        self.source_id = cfg.id
        self.platform = platform
        self.stats = AdapterFetchStats(raw_notes=2, raw_comments=2)
        self.capability = SourceCapability(
            transport="stdio",
            platform=platform,
            content_types=["answer"] if platform == "zhihu" else ["video"],
            supports_transcript=False,
            max_comments_per_note_hint=20,
            supports_pagination=True,
            requires_transient_handle=False,
            auth_mode="browser_login",
        )
        self.closed = False

    async def health_check(self) -> HealthStatus:
        return HealthStatus(status="ok", detail="已登录")

    async def search_notes(self, keyword: str, limit: int) -> list[Note]:
        prefix = "zhihu:answer:" if self.platform == "zhihu" else "douyin:"
        content_type = "answer" if self.platform == "zhihu" else "video"
        notes = []
        for index in range(1, min(limit, 2) + 1):
            notes.append(
                Note(
                    note_id=f"{prefix}{index}",
                    source=self.source_id,
                    platform=self.platform,
                    title=f"{self.platform} 标题 {index}",
                    content=f"{self.platform} 正文 {index}：后仰腰托悬空",
                    content_type=content_type,
                    content_hash=f"hash-{self.platform}-{index}",
                    collected_at="2026-12-16T00:00:00Z",
                )
            )
        return notes

    async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
        if limit <= 0:
            return []
        return [
            Comment(
                comment_id=f"comment-{note_id}",
                note_id=note_id,
                source=self.source_id,
                platform=self.platform,
                content=f"{self.platform} 评论：确实腰托悬空",
                content_hash=f"chash-{note_id}",
                collected_at="2026-12-16T00:00:00Z",
            )
        ]

    async def close(self) -> None:
        self.closed = True


def test_browser_platform_quality_gate_defaults_and_quota_precedence(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    request = default_request(runtime.settings, keyword="测试", platforms=["zhihu"])
    scoped, gate = runtime.orchestrator._scoped_request(request, "zhihu")
    assert gate.min_notes == 5
    assert gate.min_total_comments == 20
    assert scoped.quality_gate.min_notes == 5
    assert gate.min_quality_score == 60  # 未覆盖字段沿用全局默认

    quota_request = default_request(
        runtime.settings,
        keyword="测试",
        platforms=["zhihu"],
        platform_quotas={
            "zhihu": PlatformQuota(
                min_notes=2,
                min_total_comments=8,
                min_quality_score=55,
            )
        },
    )
    _scoped, gate2 = runtime.orchestrator._scoped_request(quota_request, "zhihu")
    assert gate2.min_notes == 2
    assert gate2.min_total_comments == 8
    assert gate2.min_quality_score == 55

    request_douyin = default_request(runtime.settings, keyword="测试", platforms=["douyin"])
    _scoped3, gate3 = runtime.orchestrator._scoped_request(request_douyin, "douyin")
    assert gate3.min_notes == 5
    assert gate3.min_total_comments == 20


class FailingPlatformAdapter(FakePlatformAdapter):
    async def search_notes(self, keyword: str, limit: int) -> list[Note]:
        from xhs_insight.resilience.errors import AdapterError, ErrorType

        raise AdapterError("CAPTCHA_REQUIRED: 页面出现安全验证", ErrorType.CAPTCHA_REQUIRED)


def test_multi_platform_failure_isolated_and_new_platform_stats(tmp_path: Path, monkeypatch) -> None:
    runtime = make_runtime(
        tmp_path,
        sources=[
            {
                "id": "zhihu_free",
                "type": "mcp",
                "enabled": True,
                "priority": 0,
                "platform": "zhihu",
                "transport": "stdio",
                "command": ["python", "-m", "xhs_insight.adapters.zhihu_mcp_server"],
                "tools_allowlist": ["search_content", "get_comments", "session_status"],
            },
            {
                "id": "douyin_free",
                "type": "mcp",
                "enabled": True,
                "priority": 1,
                "platform": "douyin",
                "transport": "stdio",
                "command": ["python", "-m", "xhs_insight.adapters.douyin_mcp_server"],
                "tools_allowlist": ["search_content", "get_comments", "session_status"],
            },
            {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
        ],
    )

    def make_adapter(src):
        if src.platform_name == "douyin":
            return FailingPlatformAdapter(src, "douyin")
        return FakePlatformAdapter(src, "zhihu")

    monkeypatch.setattr(runtime.orchestrator, "_create_adapter", make_adapter)
    request = default_request(
        runtime.settings,
        keyword="人体工学椅",
        platforms=["zhihu", "douyin"],
        max_notes=2,
        max_comments_per_note=2,
        max_total_comments=10,
        quality_gate=QualityGate(
            min_notes=1,
            min_total_comments=1,
            min_comments_ratio=0,
            min_quality_score=0,
        ),
        platform_quotas={
            "zhihu": PlatformQuota(min_notes=1, min_total_comments=1, min_comments_ratio=0, min_quality_score=0),
            "douyin": PlatformQuota(min_notes=1, min_total_comments=1, min_comments_ratio=0, min_quality_score=0),
        },
    )
    task = runtime.orchestrator.prepare_task(request, mode="collect")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "collected"
    saved = runtime.repo.get_task(task["id"])
    assert saved is not None
    assert saved["notes_count"] == 2
    assert saved["comments_count"] == 2
    stats = loads_json(saved["platform_stats_json"], []) or []
    by_platform = {row["platform"]: row for row in stats}
    assert by_platform["zhihu"]["status"] == "ok"
    assert by_platform["douyin"]["status"] != "ok"
    attempts = runtime.repo.list_attempts(task["id"])
    by_source = {row["source_id"]: row for row in attempts}
    assert by_source["zhihu_free"]["outcome"] == "success"
    assert by_source["douyin_free"]["outcome"] == "failed"
    assert by_source["douyin_free"]["error_type"] == "CAPTCHA_REQUIRED"
    snap = runtime.orchestrator.breaker.snapshot("douyin_free")
    assert snap["last_error_type"] == "CAPTCHA_REQUIRED"
    assert snap["consecutive_failures"] >= 1
    assert runtime.repo.load_notes(task["id"])


def test_multi_platform_collect_with_zhihu_and_douyin_adapters(tmp_path: Path, monkeypatch) -> None:
    runtime = make_runtime(
        tmp_path,
        sources=[
            {
                "id": "zhihu_free",
                "type": "mcp",
                "enabled": True,
                "priority": 0,
                "platform": "zhihu",
                "transport": "stdio",
                "command": ["python", "-m", "xhs_insight.adapters.zhihu_mcp_server"],
                "tools_allowlist": ["search_content", "get_comments", "session_status"],
            },
            {
                "id": "douyin_free",
                "type": "mcp",
                "enabled": True,
                "priority": 1,
                "platform": "douyin",
                "transport": "stdio",
                "command": ["python", "-m", "xhs_insight.adapters.douyin_mcp_server"],
                "tools_allowlist": ["search_content", "get_comments", "session_status"],
            },
            {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
        ],
    )
    monkeypatch.setattr(
        runtime.orchestrator,
        "_create_adapter",
        lambda src: FakePlatformAdapter(src, src.platform_name),
    )
    request = default_request(
        runtime.settings,
        keyword="人体工学椅",
        platforms=["zhihu", "douyin"],
        max_notes=2,
        max_comments_per_note=2,
        max_total_comments=10,
        quality_gate=QualityGate(
            min_notes=1,
            min_total_comments=1,
            min_comments_ratio=0,
            min_quality_score=0,
        ),
        platform_quotas={
            "zhihu": PlatformQuota(min_notes=1, min_total_comments=1, min_comments_ratio=0, min_quality_score=0),
            "douyin": PlatformQuota(min_notes=1, min_total_comments=1, min_comments_ratio=0, min_quality_score=0),
        },
    )
    task = runtime.orchestrator.prepare_task(request, mode="collect")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "collected"
    saved = runtime.repo.get_task(task["id"])
    assert saved is not None
    assert saved["notes_count"] == 4
    assert saved["comments_count"] == 4
    stats = loads_json(saved["platform_stats_json"], []) or []
    by_platform = {row["platform"]: row for row in stats}
    assert set(by_platform) == {"zhihu", "douyin"}
    assert by_platform["zhihu"]["status"] == "ok"
    assert by_platform["douyin"]["status"] == "ok"
    attempts = runtime.repo.list_attempts(task["id"])
    assert {row["source_id"] for row in attempts} == {"zhihu_free", "douyin_free"}
    assert all(row["outcome"] == "success" for row in attempts)
    assert runtime.repo.load_notes(task["id"])


def test_supplement_douyin_platform_after_login_recovers(tmp_path: Path, monkeypatch) -> None:
    runtime = make_runtime(tmp_path, sources=BROWSER_SOURCES)
    state = {"douyin_ok": False}

    def make_adapter(src):
        if src.platform_name == "douyin" and not state["douyin_ok"]:
            return FailingPlatformAdapter(src, "douyin")
        return FakePlatformAdapter(src, src.platform_name)

    monkeypatch.setattr(runtime.orchestrator, "_create_adapter", make_adapter)
    request = default_request(
        runtime.settings,
        keyword="人体工学椅",
        platforms=["zhihu", "douyin"],
        max_notes=2,
        max_comments_per_note=2,
        max_total_comments=10,
        quality_gate=QualityGate(
            min_notes=1,
            min_total_comments=1,
            min_comments_ratio=0,
            min_quality_score=0,
        ),
        platform_quotas={
            "zhihu": PlatformQuota(
                min_notes=1, min_total_comments=1, min_comments_ratio=0, min_quality_score=0
            ),
            "douyin": PlatformQuota(
                min_notes=1, min_total_comments=1, min_comments_ratio=0, min_quality_score=0
            ),
        },
    )
    task = runtime.orchestrator.prepare_task(request, mode="collect")
    assert asyncio.run(runtime.orchestrator.execute_task(task["id"])) == "collected"
    saved = runtime.repo.get_task(task["id"])
    assert saved is not None
    stats = {
        row["platform"]: row for row in (loads_json(saved["platform_stats_json"], []) or [])
    }
    assert stats["zhihu"]["status"] == "ok"
    assert stats["douyin"]["status"] != "ok"
    assert saved["notes_count"] == 2
    assert runtime.orchestrator.supplement_targets(task["id"]) == ["douyin"]

    state["douyin_ok"] = True
    result = asyncio.run(runtime.orchestrator.supplement_task(task["id"], ["douyin"]))
    assert result["platforms"] == ["douyin"]
    assert result["notes_added"] == 2
    assert result["comments_added"] == 2
    final = runtime.repo.get_task(task["id"])
    assert final is not None
    assert final["notes_count"] == 4
    assert final["comments_count"] == 4
    final_stats = {
        row["platform"]: row for row in (loads_json(final["platform_stats_json"], []) or [])
    }
    assert final_stats["zhihu"]["status"] == "ok"
    assert final_stats["douyin"]["status"] == "ok"
    final_attempts = runtime.repo.list_attempts(task["id"])
    assert any(
        row["source_id"] == "douyin_free" and row["outcome"] == "success"
        for row in final_attempts
    )


def test_watch_rule_supports_zhihu_and_douyin_with_quotas(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=BROWSER_SOURCES)
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post(
            "/api/watch-rules",
            json={
                "name": "知乎抖音观察",
                "keyword": "人体工学椅",
                "interval_minutes": 1440,
                "max_notes": 10,
                "platforms": ["zhihu", "douyin"],
                "platform_quotas": {
                    "zhihu": {"max_notes": 8},
                    "douyin": {"max_notes": 6, "max_comments_per_note": 4},
                },
            },
        )
        assert created.status_code == 201, created.text
        rule = created.json()["rule"]
        assert rule["platforms"] == ["zhihu", "douyin"]
        assert rule["platform_labels"] == ["知乎", "抖音"]
        assert rule["platform_quotas"]["zhihu"]["max_notes"] == 8
        assert rule["platform_quotas"]["douyin"]["max_comments_per_note"] == 4

        stored = app.state.repo.get_watch_rule(rule["id"])
        assert stored is not None
        params = json.loads(stored["params_json"])
        assert params["platforms"] == ["zhihu", "douyin"]
        assert params["platform_quotas"]["douyin"]["max_notes"] == 6
        built, mode = app.state.scheduler._build_request(stored)
        assert mode == "run"
        assert built.platforms == ["zhihu", "douyin"]
        assert built.platform_quotas["zhihu"].max_notes == 8
        assert built.platform_quotas["douyin"].max_comments_per_note == 4


def test_three_platform_collection_and_report_includes_zhihu_douyin(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    sources = [
        {
            "id": "demo_xhs",
            "type": "fixture",
            "enabled": True,
            "priority": 0,
            "platform": "xiaohongshu",
        },
        BROWSER_SOURCES[0],
        BROWSER_SOURCES[1],
        BROWSER_SOURCES[2],
    ]
    runtime = make_runtime(tmp_path, sources=sources)
    original = runtime.orchestrator._create_adapter

    def make_adapter(src):
        if src.type == "fixture":
            return original(src)
        return FakePlatformAdapter(src, src.platform_name)

    monkeypatch.setattr(runtime.orchestrator, "_create_adapter", make_adapter)
    low_quota = dict(
        min_notes=1,
        min_total_comments=1,
        min_comments_ratio=0,
        min_quality_score=0,
    )
    request = default_request(
        runtime.settings,
        keyword="人体工学椅",
        platforms=["xiaohongshu", "zhihu", "douyin"],
        max_notes=14,
        max_comments_per_note=2,
        max_total_comments=50,
        quality_gate=QualityGate(
            **low_quota, max_duplicate_ratio=1, max_noise_ratio=1
        ),
        platform_quotas={
            "zhihu": PlatformQuota(**low_quota),
            "douyin": PlatformQuota(**low_quota),
        },
    )
    task = runtime.orchestrator.prepare_task(request, mode="run")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status in ("report_ready", "partial_report")
    final = runtime.repo.get_task(task["id"])
    assert final is not None
    stats = {
        row["platform"]: row for row in (loads_json(final["platform_stats_json"], []) or [])
    }
    assert set(stats) == {"xiaohongshu", "zhihu", "douyin"}
    assert all(row["status"] == "ok" for row in stats.values())
    report = runtime.repo.get_report(task["id"])
    assert report is not None
    doc = json.loads(report["json"])
    assert {row["platform"] for row in doc["platform_stats"]} == {
        "xiaohongshu",
        "zhihu",
        "douyin",
    }
    assert "知乎" in report["markdown"] and "抖音" in report["markdown"]


def test_comment_error_keeps_collected_notes(tmp_path: Path, monkeypatch) -> None:
    from xhs_insight.resilience.errors import AdapterError, ErrorType

    class CommentFailAdapter(FakePlatformAdapter):
        async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
            raise AdapterError("POLICY_BLOCKED: 评论接口访问限制", ErrorType.POLICY_BLOCKED)

    runtime = make_runtime(
        tmp_path,
        sources=[
            {
                "id": "zhihu_free",
                "type": "mcp",
                "enabled": True,
                "priority": 0,
                "platform": "zhihu",
                "transport": "stdio",
                "command": ["python", "-m", "xhs_insight.adapters.zhihu_mcp_server"],
                "tools_allowlist": ["search_content", "get_comments", "session_status"],
            },
            {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
        ],
    )
    monkeypatch.setattr(
        runtime.orchestrator,
        "_create_adapter",
        lambda src: CommentFailAdapter(src, "zhihu"),
    )
    request = default_request(
        runtime.settings,
        keyword="人体工学椅",
        platforms=["zhihu"],
        max_notes=2,
        max_comments_per_note=2,
        max_total_comments=10,
        quality_gate=QualityGate(
            min_notes=1,
            min_total_comments=0,
            min_comments_ratio=0,
            min_quality_score=0,
        ),
        platform_quotas={
            "zhihu": PlatformQuota(
                min_notes=1,
                min_total_comments=0,
                min_comments_ratio=0,
                min_quality_score=0,
            )
        },
    )
    task = runtime.orchestrator.prepare_task(request, mode="collect")
    status = asyncio.run(runtime.orchestrator.execute_task(task["id"]))
    assert status == "collected"
    saved = runtime.repo.get_task(task["id"])
    assert saved is not None
    assert saved["notes_count"] == 2
    assert saved["comments_count"] == 0
    notes = runtime.repo.load_notes(task["id"])
    assert {note.platform for note in notes} == {"zhihu"}


def test_report_platform_matrix_includes_zhihu_and_douyin() -> None:
    points = [
        PainPoint(
            rank=1,
            title="腰托悬空",
            intensity=4,
            evidence=[
                Evidence(
                    type="note", id="zhihu:answer:1", quote="后仰腰托悬空", platform="zhihu"
                ),
                Evidence(
                    type="comment",
                    id="douyin:comment:2",
                    quote="腰托顶不到",
                    platform="douyin",
                ),
            ],
        ),
        PainPoint(
            rank=2,
            title="头枕顶脖子",
            intensity=3,
            evidence=[
                Evidence(
                    type="note", id="zhihu:answer:3", quote="头枕顶脖子", platform="zhihu"
                )
            ],
        ),
    ]
    stats = [
        {"platform": "zhihu", "status": "ok", "notes": 1},
        {"platform": "douyin", "status": "ok", "notes": 1},
    ]
    matrix, summary = build_platform_matrix(points, stats)
    assert summary["platforms"] == ["zhihu", "douyin"]
    assert summary["multi_platform"] is True
    assert summary["consensus"][0]["title"] == "腰托悬空"
    assert summary["platform_specific"][0] == {
        "rank": 2,
        "title": "头枕顶脖子",
        "platform": "zhihu",
    }
    assert matrix[0]["platform_counts"] == {"zhihu": 1, "douyin": 1}
    assert "跨平台" in matrix[0]["platform_interpretation"]
