"""数据源登录状态探测测试。"""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from tests.conftest import make_runtime, make_settings
from xhs_insight.models import HealthStatus
from xhs_insight.web.app import create_app

SOURCES = [
    {"id": "fixture_src", "type": "fixture", "enabled": True, "priority": 0, "platform": "xiaohongshu"},
    {
        "id": "fake_bili",
        "type": "mcp",
        "enabled": True,
        "priority": 1,
        "platform": "bilibili",
        "transport": "http",
        "url": "http://127.0.0.1:9/mcp",
        "timeout_s": 3,
    },
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "platform": "manual"},
]


def test_login_statuses_probe_and_cache(tmp_path) -> None:
    runtime = make_runtime(tmp_path, sources=SOURCES)
    probe_calls: list[str] = []

    class FakeAdapter:
        def __init__(self, source_id: str) -> None:
            self.source_id = source_id

        async def health_check(self) -> HealthStatus:
            probe_calls.append(self.source_id)
            return HealthStatus(status="auth_required", detail="未登录，请先扫码")

        async def close(self) -> None:
            return None

    runtime.orchestrator._create_adapter = lambda src: FakeAdapter(src.id)  # type: ignore[method-assign]

    statuses = asyncio.run(runtime.orchestrator.login_statuses())
    by_id = {row["source_id"]: row for row in statuses}
    assert by_id["fixture_src"]["status"] == "ok"
    assert by_id["fixture_src"]["label"] == "演示数据源"
    assert by_id["manual_import"]["status"] == "ok"
    assert by_id["manual_import"]["label"] == "无需登录"
    assert by_id["fake_bili"]["status"] == "auth_required"
    assert by_id["fake_bili"]["label"] == "需要登录"
    assert by_id["fake_bili"]["detail"] == "未登录，请先扫码"
    assert probe_calls == ["fake_bili"]

    # 60 秒内命中缓存，不重复探测；force 强制刷新
    asyncio.run(runtime.orchestrator.login_statuses())
    assert probe_calls == ["fake_bili"]
    asyncio.run(runtime.orchestrator.login_statuses(force=True))
    assert probe_calls == ["fake_bili", "fake_bili"]


def test_login_status_api_and_health_page(tmp_path, monkeypatch) -> None:
    settings = make_settings(tmp_path)
    app = create_app(settings)
    calls: list[bool] = []

    async def fake_statuses(*, force: bool = False):
        calls.append(force)
        return [
            {
                "source_id": "xpzouying_xhs",
                "platform": "xiaohongshu",
                "enabled": True,
                "type": "mcp",
                "status": "auth_required",
                "label": "需要登录",
                "detail": "登录态已失效，请扫码后重置",
                "checked_at": "2026-12-16T00:00:00Z",
            }
        ]

    app.state.orchestrator.login_statuses = fake_statuses
    with TestClient(app) as client:
        page = client.get("/health")
        assert page.status_code == 200
        assert 'data-login-status="xpzouying_xhs"' in page.text
        assert 'id="checkLoginStatus"' in page.text
        assert "检查登录状态" in page.text

        first = client.get("/api/health/login-status")
        assert first.status_code == 200
        body = first.json()
        assert body["sources"][0]["status"] == "auth_required"
        assert body["sources"][0]["label"] == "需要登录"

        refreshed = client.get("/api/health/login-status?refresh=1")
        assert refreshed.status_code == 200
        assert calls == [False, True]
