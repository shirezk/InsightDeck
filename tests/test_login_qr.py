"""二维码登录会话测试：小红书图片二维码与 B站登录工具（使用假 MCP 客户端）。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.adapters.mcp_client import MCPClient
from xhs_insight.bilibili_login import BilibiliQrError, BilibiliQrLogin
from xhs_insight.config import SourceConfig
from xhs_insight.web.app import create_app


def test_mcp_call_tool_result_keeps_success_message_payload() -> None:
    """B站登录/检查工具正常响应也带 message 字段，不能被启发式错误分类拦截。"""
    import asyncio
    import json
    from types import SimpleNamespace

    cfg = SourceConfig(
        id="bilibili_free",
        type="mcp",
        enabled=True,
        priority=1,
        platform="bilibili",
        transport="stdio",
        command=["python", "tools/bilibili-mcp/mcp_server.py"],
        tools_allowlist=["bili_login", "bili_login_check"],
    )
    client = MCPClient(cfg)

    async def fake_call(name: str, arguments: dict, timeout_s: float):
        return SimpleNamespace(
            isError=False,
            content=[
                SimpleNamespace(
                    type="text",
                    text=json.dumps(
                        {
                            "status": "qrcode_ready",
                            "message": "请用B站App扫描二维码登录（180秒内有效）",
                            "qrcode_image": "data:image/png;base64,QUJD",
                        },
                        ensure_ascii=False,
                    ),
                )
            ],
        )

    client._call_tool_result = fake_call  # type: ignore[method-assign]
    payload, images = asyncio.run(client.call_tool_result("bili_login", {}, 5))
    assert payload["status"] == "qrcode_ready"
    assert payload["qrcode_image"].startswith("data:image/png;base64,")
    assert images == []

SOURCES = [
    {
        "id": "xpzouying_xhs",
        "type": "mcp",
        "enabled": True,
        "priority": 0,
        "platform": "xiaohongshu",
        "transport": "http",
        "url": "http://127.0.0.1:18060/mcp",
        "tools_allowlist": ["check_login_status", "get_login_qrcode", "search_feeds"],
        "timeout_s": 10,
    },
    {
        "id": "bilibili_free",
        "type": "mcp",
        "enabled": True,
        "priority": 1,
        "platform": "bilibili",
        "transport": "stdio",
        "command": ["python", "tools/bilibili-mcp/mcp_server.py"],
        "tools_allowlist": ["bili_search", "bili_login", "bili_login_check"],
        "timeout_s": 10,
    },
    {
        "id": "weibo_free",
        "type": "mcp",
        "enabled": True,
        "priority": 2,
        "platform": "weibo",
        "transport": "stdio",
        "command": ["python", "-m", "xhs_insight.adapters.weibo_mcp_server"],
        "tools_allowlist": ["search_content"],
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


class FakeXhsClient:
    def __init__(self) -> None:
        self.tool_names = ["get_login_qrcode", "check_login_status"]
        self.closed = False
        self.connected = False
        self.statuses: list[Any] = []

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.closed = True

    async def call_tool_result(self, name: str, arguments: dict, timeout_s: float):
        if name == "get_login_qrcode":
            return (
                {"_text": "请用小红书 App 在 2026-12-17 20:00:00 前扫码登录 👇"},
                [{"mime_type": "image/png", "data": "QUJD"}],
            )
        assert name == "check_login_status"
        payload = self.statuses.pop(0) if self.statuses else {"_text": "❌ 未登录"}
        return payload, []


class FakeBiliQr:
    def __init__(self, *, fail_start: bool = False) -> None:
        self.closed = False
        self.fail_start = fail_start
        self.polls: list[dict[str, Any]] = [
            {"status": "pending", "message": "等待使用哔哩哔哩 App 扫码…"},
            {
                "status": "ok",
                "message": "B站扫码登录成功，凭证已保存",
                "cookies": {
                    "sessdata": "SESS",
                    "bili_jct": "JCT",
                    "buvid3": "B3",
                    "dedeuserid": "12345",
                },
            },
        ]

    async def start(self) -> dict[str, str]:
        if self.fail_start:
            raise RuntimeError("network down")
        return {
            "url": "https://example.com/qr",
            "qrcode_key": "KEY123",
            "image": "data:image/png;base64,QkJC",
        }

    async def poll(self, qr_key: str) -> dict[str, Any]:
        assert qr_key == "KEY123"
        return self.polls.pop(0) if self.polls else {"status": "expired", "message": "二维码已过期"}

    async def close(self) -> None:
        self.closed = True


def test_xhs_qr_login_flow_and_cancel(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=SOURCES)
    app = create_app(settings)
    xhs = FakeXhsClient()
    app.state.login_manager.client_factory = lambda src: xhs
    resets: list[str] = []
    monkeypatch.setattr(app.state.orchestrator, "reset_source", lambda sid: resets.append(sid))
    with TestClient(app) as client:
        page = client.get("/health")
        assert page.status_code == 200
        assert 'data-login-qr="xpzouying_xhs"' in page.text
        assert 'data-login-qr="bilibili_free"' in page.text
        assert 'data-login-qr="weibo_free"' in page.text
        assert 'data-qr-panel="xpzouying_xhs"' in page.text

        created = client.post("/api/sources/xpzouying_xhs/login-qr")
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["status"] == "qrcode_ready"
        assert body["image"] == "data:image/png;base64,QUJD"
        assert "扫码" in body["message"]
        assert xhs.connected is True
        assert xhs.closed is False

        xhs.statuses = [{"_text": "❌ 未登录"}, {"_text": "✅ 已登录"}]
        pending = client.get("/api/sources/xpzouying_xhs/login-qr/status")
        assert pending.status_code == 200
        assert pending.json()["status"] == "pending"
        assert pending.json()["logged_in"] is False

        success = client.get("/api/sources/xpzouying_xhs/login-qr/status")
        assert success.status_code == 200
        assert success.json()["status"] == "ok"
        assert success.json()["logged_in"] is True
        assert xhs.closed is True
        assert resets == ["xpzouying_xhs"]

        after = client.get("/api/sources/xpzouying_xhs/login-qr/status")
        assert after.status_code == 200
        assert after.json()["status"] == "no_session"

        # 取消会话会关闭客户端
        second = FakeXhsClient()
        app.state.login_manager.client_factory = lambda src: second
        created_again = client.post("/api/sources/xpzouying_xhs/login-qr")
        assert created_again.status_code == 200
        cancelled = client.delete("/api/sources/xpzouying_xhs/login-qr")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert second.closed is True

        # 手动导入源不支持扫码登录
        unsupported = client.post("/api/sources/manual_import/login-qr")
        assert unsupported.status_code == 400
        assert "不支持二维码登录" in unsupported.json()["detail"]


def test_xhs_qr_already_logged_in_returns_status(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=SOURCES)
    app = create_app(settings)

    class AlreadyLoggedInXhsClient(FakeXhsClient):
        async def call_tool_result(self, name: str, arguments: dict, timeout_s: float):
            assert name == "get_login_qrcode"
            return {"_text": "你当前已处于登录状态"}, []

    xhs = AlreadyLoggedInXhsClient()
    app.state.login_manager.client_factory = lambda src: xhs
    resets: list[str] = []
    monkeypatch.setattr(app.state.orchestrator, "reset_source", lambda sid: resets.append(sid))
    with TestClient(app) as client:
        response = client.post("/api/sources/xpzouying_xhs/login-qr")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "already_logged_in"
        assert body["logged_in"] is True
        assert "已处于登录状态" in body["message"]
        assert xhs.closed is True
        assert resets == ["xpzouying_xhs"]
        assert client.get("/api/sources/xpzouying_xhs/login-qr/status").json()["status"] == "no_session"


def test_bilibili_qr_login_flow_writes_credential_and_expiry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=SOURCES)
    app = create_app(settings)
    bili = FakeBiliQr()
    app.state.login_manager.bilibili_qr_factory = lambda: bili
    resets: list[str] = []
    monkeypatch.setattr(app.state.orchestrator, "reset_source", lambda sid: resets.append(sid))
    cred_path = tmp_path / "tools" / "bilibili-mcp" / "bili_credential.json"
    with TestClient(app) as client:
        created = client.post("/api/sources/bilibili_free/login-qr")
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["status"] == "qrcode_ready"
        assert body["image"] == "data:image/png;base64,QkJC"

        pending = client.get("/api/sources/bilibili_free/login-qr/status")
        assert pending.status_code == 200
        assert pending.json()["status"] == "pending"
        assert "等待" in pending.json()["message"]
        done = client.get("/api/sources/bilibili_free/login-qr/status")
        assert done.status_code == 200
        assert done.json()["status"] == "ok"
        assert done.json()["logged_in"] is True
        assert bili.closed is True
        assert resets == ["bilibili_free"]
        assert cred_path.exists()
        saved = json.loads(cred_path.read_text(encoding="utf-8"))
        assert saved == {
            "sessdata": "SESS",
            "bili_jct": "JCT",
            "buvid3": "B3",
            "dedeuserid": "12345",
        }

        # 二维码过期后自动清理会话
        expired_client = FakeBiliQr()
        expired_client.polls = [{"status": "expired", "message": "二维码已过期，请重新获取"}]
        app.state.login_manager.bilibili_qr_factory = lambda: expired_client
        client.post("/api/sources/bilibili_free/login-qr")
        expired = client.get("/api/sources/bilibili_free/login-qr/status")
        assert expired.status_code == 200
        assert expired.json()["status"] == "expired"
        assert expired_client.closed is True

        # 本地 TTL 超时也会标记过期
        ttl_client = FakeBiliQr()
        app.state.login_manager.bilibili_qr_factory = lambda: ttl_client
        client.post("/api/sources/bilibili_free/login-qr")
        app.state.login_manager._sessions["bilibili_free"]["created_at"] = time.monotonic() - 999
        ttl = client.get("/api/sources/bilibili_free/login-qr/status")
        assert ttl.json()["status"] == "expired"
        assert ttl_client.closed is True

        # 获取二维码失败时返回明确错误并关闭 HTTP 客户端
        failing = FakeBiliQr(fail_start=True)
        app.state.login_manager.bilibili_qr_factory = lambda: failing
        failed = client.post("/api/sources/bilibili_free/login-qr")
        assert failed.status_code == 400
        assert "获取登录二维码失败" in failed.json()["detail"]
        assert failing.closed is True


def test_bilibili_qr_login_exchanges_ticket_for_cookies() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if "qrcode/generate" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"url": "https://example.com/qr", "qrcode_key": "K1"},
                },
            )
        if "qrcode/poll" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "code": 0,
                        "url": "https://passport.biligame.com/crossDomain?ticket=T1&gourl=https%3A%2F%2Fwww.bilibili.com",
                    },
                },
            )
        if "crossDomain" in url:
            return httpx.Response(
                200,
                headers=[
                    ("set-cookie", "SESSDATA=abc%2Cdef; Path=/"),
                    ("set-cookie", "bili_jct=jct123; Path=/"),
                    ("set-cookie", "DedeUserID=321; Path=/"),
                ],
                text="ok",
            )
        if "frontend/finger/spi" in url:
            return httpx.Response(
                200, json={"code": 0, "data": {"b_3": "b3val", "b_4": "b4val"}}
            )
        return httpx.Response(404)

    async def run() -> None:
        login = BilibiliQrLogin(transport=httpx.MockTransport(handler))
        try:
            started = await login.start()
            assert started["qrcode_key"] == "K1"
            assert started["image"].startswith("data:image/png;base64,")
            result = await login.poll("K1")
            assert result["status"] == "ok"
            assert result["cookies"] == {
                "sessdata": "abc%2Cdef",
                "bili_jct": "jct123",
                "buvid3": "b3val",
                "dedeuserid": "321",
            }
        finally:
            await login.close()

    asyncio.run(run())
    assert any("crossDomain" in url and "ticket=T1" in url for url in seen)


def test_bilibili_qr_login_old_flow_and_poll_states() -> None:
    def old_flow_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "qrcode/poll" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "code": 0,
                        "url": "https://passport.biligame.com/crossDomain?DedeUserID=77&SESSDATA=xyz&bili_jct=jjj",
                    },
                },
            )
        if "frontend/finger/spi" in url:
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "b3"}})
        return httpx.Response(404)

    async def run_old() -> None:
        login = BilibiliQrLogin(transport=httpx.MockTransport(old_flow_handler))
        try:
            result = await login.poll("K2")
            assert result["status"] == "ok"
            assert result["cookies"] == {
                "sessdata": "xyz",
                "bili_jct": "jjj",
                "buvid3": "b3",
                "dedeuserid": "77",
            }
        finally:
            await login.close()

    asyncio.run(run_old())

    codes = iter([86101, 86090, 86038, 0])

    def state_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "qrcode/poll" in url:
            code = next(codes)
            data: dict[str, Any] = {"code": code}
            if code == 0:
                data["url"] = "https://passport.biligame.com/crossDomain?ticket=T2&gourl=x"
            return httpx.Response(200, json={"code": 0, "data": data})
        if "crossDomain" in url:
            return httpx.Response(200, text="no cookies")
        return httpx.Response(404)

    async def run_states() -> None:
        login = BilibiliQrLogin(transport=httpx.MockTransport(state_handler))
        try:
            assert (await login.poll("k"))["status"] == "pending"
            confirming = await login.poll("k")
            assert confirming["status"] == "pending" and "确认" in confirming["message"]
            assert (await login.poll("k"))["status"] == "expired"
            with pytest.raises(BilibiliQrError, match="未换取到完整 Cookie"):
                await login.poll("k")
        finally:
            await login.close()

    asyncio.run(run_states())
