"""微博扫码登录与登录态复用测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.adapters.weibo import WeiboAdapter
from xhs_insight.pipeline.normalize import Normalizer
from xhs_insight.weibo_login import WeiboQrError, WeiboQrLogin, weibo_cookie_file
from xhs_insight.web.app import create_app

SOURCES = [
    {
        "id": "weibo_free",
        "type": "mcp",
        "enabled": True,
        "priority": 2,
        "platform": "weibo",
        "transport": "stdio",
        "command": ["python", "-m", "xhs_insight.adapters.weibo_mcp_server"],
        "tools_allowlist": ["search_content", "session_status"],
        "timeout_s": 10,
    },
    {
        "id": "manual_import",
        "type": "manual",
        "enabled": True,
        "priority": 9,
        "platform": "manual",
        "transport": "manual",
    },
]


def test_weibo_cookie_file_env_override(tmp_path: Path, monkeypatch) -> None:
    override = tmp_path / "weibo_cookies.json"
    monkeypatch.setenv("XHS_WEIBO_COOKIE_FILE", str(override))
    assert weibo_cookie_file() == override


def test_weibo_qr_login_start_poll_and_cookie_records() -> None:
    polls = iter([50114001, 50114002, 20000000])

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "sso/signin" in url:
            return httpx.Response(
                200,
                headers={"set-cookie": "X-CSRF-TOKEN=csrf123; Domain=.weibo.com; Path=/"},
                text="ok",
            )
        if "qrcode/image" in url:
            return httpx.Response(
                200,
                json={
                    "retcode": 20000000,
                    "data": {
                        "qrid": "Q123",
                        "image": "https://passport.weibo.com/qrcode.jpg?data=https%3A%2F%2Fpassport.weibo.cn%2Fsignin%2Fqrcode%2Fscan%3Fqr%3DQ123",
                    },
                },
            )
        if "qrcode/check" in url:
            code = next(polls)
            data: dict[str, Any] = {}
            if code == 20000000:
                data["url"] = "https://passport.weibo.com/sso/v2/login?flow=1"
            return httpx.Response(200, json={"retcode": code, "data": data})
        if "sso/v2/login" in url:
            return httpx.Response(
                200,
                headers=[
                    ("set-cookie", "SUB=sub123; Domain=.weibo.com; Path=/"),
                    ("set-cookie", "SUBP=subp456; Domain=.weibo.com; Path=/"),
                ],
                text="ok",
            )
        if "api/config" in url:
            return httpx.Response(
                200,
                json={"data": {"login": True, "uid": "778899", "st": "st-token"}},
            )
        return httpx.Response(404)

    async def run() -> None:
        login = WeiboQrLogin(transport=httpx.MockTransport(handler))
        try:
            started = await login.start()
            assert started["qrid"] == "Q123"
            assert started["image"].startswith("data:image/png;base64,")
            first = await login.poll("Q123")
            assert first["status"] == "pending"
            second = await login.poll("Q123")
            assert second["status"] == "pending" and "确认" in second["message"]
            done = await login.poll("Q123")
            assert done["status"] == "ok"
            assert done["uid"] == "778899"
            records = {(item["name"], item["domain"]): item["value"] for item in done["cookies"]}
            assert records[("SUB", ".weibo.com")] == "sub123"
            assert records[("SUBP", ".weibo.com")] == "subp456"
            assert records[("XSRF-TOKEN", "m.weibo.cn")] == "st-token"
        finally:
            await login.close()

    asyncio.run(run())


def test_weibo_qr_login_invalid_session_raises() -> None:
    checks = iter([50114004, 20000000])

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "qrcode/check" in url:
            code = next(checks)
            data = {"url": "https://passport.weibo.com/sso/v2/login?x=1"} if code == 20000000 else {}
            return httpx.Response(200, json={"retcode": code, "data": data})
        if "api/config" in url:
            return httpx.Response(200, json={"data": {"login": False}})
        return httpx.Response(200, text="ok")

    async def run() -> None:
        login = WeiboQrLogin(transport=httpx.MockTransport(handler))
        try:
            expired = await login.poll("Q1")
            assert expired["status"] == "expired"
            with pytest.raises(WeiboQrError, match="未获得有效会话"):
                await login.poll("Q2")
        finally:
            await login.close()

    asyncio.run(run())


class FakeWeiboQr:
    def __init__(self) -> None:
        self.closed = False
        self.polls: list[dict[str, Any]] = [
            {"status": "pending", "message": "等待使用微博 App 扫码…"},
            {
                "status": "ok",
                "message": "微博扫码登录成功，登录凭证已保存",
                "uid": "123",
                "cookies": [
                    {
                        "name": "SUB",
                        "value": "SUBVAL",
                        "domain": ".weibo.com",
                        "path": "/",
                    }
                ],
            },
        ]

    async def start(self) -> dict[str, str]:
        return {"qrid": "Q1", "image": "data:image/png;base64,QUJD"}

    async def poll(self, qrid: str) -> dict[str, Any]:
        assert qrid == "Q1"
        return self.polls.pop(0) if self.polls else {"status": "expired", "message": "二维码已过期"}

    async def close(self) -> None:
        self.closed = True


def test_weibo_qr_login_flow_saves_cookie_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    cookie_path = tmp_path / "weibo_cookies.json"
    monkeypatch.setenv("XHS_WEIBO_COOKIE_FILE", str(cookie_path))
    settings = make_settings(tmp_path, sources=SOURCES)
    app = create_app(settings)
    qr = FakeWeiboQr()
    app.state.login_manager.weibo_qr_factory = lambda: qr
    resets: list[str] = []
    monkeypatch.setattr(app.state.orchestrator, "reset_source", lambda sid: resets.append(sid))
    with TestClient(app) as client:
        page = client.get("/health")
        assert page.status_code == 200
        assert 'data-login-qr="weibo_free"' in page.text
        assert 'data-qr-panel="weibo_free"' in page.text

        created = client.post("/api/sources/weibo_free/login-qr")
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["status"] == "qrcode_ready"
        assert body["image"] == "data:image/png;base64,QUJD"

        pending = client.get("/api/sources/weibo_free/login-qr/status")
        assert pending.json()["status"] == "pending"
        done = client.get("/api/sources/weibo_free/login-qr/status")
        assert done.json()["status"] == "ok"
        assert done.json()["logged_in"] is True
        assert qr.closed is True
        assert resets == ["weibo_free"]
        saved = json.loads(cookie_path.read_text(encoding="utf-8"))
        assert saved == {
            "cookies": [
                {"name": "SUB", "value": "SUBVAL", "domain": ".weibo.com", "path": "/"}
            ]
        }
        assert "SUBVAL" not in done.text


class FakeWeiboMCPClient:
    def __init__(self, logged_in: bool) -> None:
        self.tool_names = ["session_status", "search_content"]
        self.logged_in = logged_in

    async def connect(self) -> None:
        return None

    async def call_tool(self, name: str, arguments: dict, timeout_s: float) -> Any:
        assert name == "session_status"
        return {"logged_in": self.logged_in, "uid": "123" if self.logged_in else ""}

    async def close(self) -> None:
        return None


def test_weibo_adapter_health_reports_guest_vs_logged_in() -> None:
    from xhs_insight.config import SourceConfig

    cfg = SourceConfig(
        id="weibo_free",
        type="mcp",
        platform="weibo",
        transport="stdio",
        tools_allowlist=["session_status", "search_content"],
    )
    guest = WeiboAdapter(cfg, Normalizer("test-salt", ["互粉"]), FakeWeiboMCPClient(False))
    logged = WeiboAdapter(cfg, Normalizer("test-salt", ["互粉"]), FakeWeiboMCPClient(True))
    guest_health = asyncio.run(guest.health_check())
    logged_health = asyncio.run(logged.health_check())
    assert guest_health.status == "auth_required"
    assert "访客模式" in (guest_health.detail or "")
    assert logged_health.status == "ok"
    assert "已登录" in (logged_health.detail or "")
