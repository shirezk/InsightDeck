"""本机 MCP 进程托管：自动启动、状态查询、重启/停止与健康页展示测试。"""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.process_manager import ProcessManager, ProcessManagerError
from xhs_insight.web.app import create_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _dummy_source(port: int, *, binary: str | None = None, auto_start: bool = True) -> dict:
    code = (
        "import socket, time; "
        "s = socket.socket(); "
        "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
        f"s.bind(('127.0.0.1', {port})); "
        "s.listen(5); "
        "time.sleep(60)"
    )
    command = [binary or sys.executable, "-c", code]
    return {
        "id": "managed_xhs",
        "type": "mcp",
        "enabled": True,
        "priority": 0,
        "platform": "xiaohongshu",
        "transport": "http",
        "url": f"http://127.0.0.1:{port}/mcp",
        "tools_allowlist": ["search_feeds"],
        "timeout_s": 5,
        "managed_process": {
            "command": command,
            "auto_start": auto_start,
            "startup_timeout_s": 8,
            "stop_timeout_s": 3,
        },
    }


def _sources(managed: dict) -> list[dict]:
    return [
        managed,
        {
            "id": "manual_import",
            "type": "manual",
            "enabled": True,
            "priority": 9,
            "platform": "manual",
            "transport": "manual",
        },
    ]


def test_process_manager_auto_start_status_stop_restart(tmp_path: Path) -> None:
    port = _free_port()
    settings = make_settings(tmp_path, sources=_sources(_dummy_source(port)))
    manager = ProcessManager(settings)
    started = manager.auto_start()
    assert started == ["managed_xhs"]
    status = manager.status("managed_xhs")
    assert status["running"] is True
    assert status["owned"] is True
    assert status["pid"]
    assert status["binary_exists"] is True
    try:
        restarted = manager.restart("managed_xhs")
        assert restarted["running"] is True
        assert restarted["pid"] != status["pid"]
        stopped = manager.stop("managed_xhs")
        assert stopped["running"] is False
        assert stopped["owned"] is False
    finally:
        if manager.get("managed_xhs") and manager.get("managed_xhs").owned:
            manager.shutdown()


def test_managed_process_api_and_health_page(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("XHS_ACCESS_TOKEN", raising=False)
    port = _free_port()
    settings = make_settings(tmp_path, sources=_sources(_dummy_source(port)))
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/health")
        assert page.status_code == 200
        assert 'data-process-panel="managed_xhs"' in page.text
        assert "运行中 · PID" in page.text
        assert 'data-process-action="stop"' in page.text
        # 支持扫码登录的平台展示登录入口与二维码面板
        assert 'data-login-qr="managed_xhs"' in page.text
        assert 'data-qr-panel="managed_xhs"' in page.text

        api_status = client.get("/api/sources/managed_xhs/process")
        assert api_status.status_code == 200
        assert api_status.json()["process"]["running"] is True

        stopped = client.post("/api/sources/managed_xhs/process/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["process"]["running"] is False
        started = client.post("/api/sources/managed_xhs/process/start")
        assert started.status_code == 200, started.text
        assert started.json()["process"]["running"] is True
        restarted = client.post("/api/sources/managed_xhs/process/restart")
        assert restarted.status_code == 200, restarted.text
        assert restarted.json()["process"]["running"] is True

        missing = client.get("/api/sources/not-managed/process")
        assert missing.status_code == 404
        bad_action = client.post("/api/sources/managed_xhs/process/destroy")
        assert bad_action.status_code == 404


def test_process_manager_missing_binary_does_not_crash_startup(tmp_path: Path) -> None:
    port = _free_port()
    settings = make_settings(
        tmp_path, sources=_sources(_dummy_source(port, binary="missing-mcp-binary-xyz"))
    )
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/health")
        assert page.status_code == 200
        assert "未找到启动程序" in page.text
        api_status = client.get("/api/sources/managed_xhs/process")
        assert api_status.status_code == 200
        body = api_status.json()["process"]
        assert body["running"] is False
        assert body["binary_exists"] is False
        assert "未找到启动程序" in (body["last_error"] or "")
        failed = client.post("/api/sources/managed_xhs/process/start")
        assert failed.status_code == 400
        assert "未找到启动程序" in failed.json()["detail"]


def test_process_manager_refuses_stopping_external_listener(tmp_path: Path) -> None:
    port = _free_port()
    external = socket.socket()
    external.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    external.bind(("127.0.0.1", port))
    external.listen(5)
    try:
        settings = make_settings(tmp_path, sources=_sources(_dummy_source(port)))
        manager = ProcessManager(settings)
        status = manager.start("managed_xhs")
        assert status["running"] is True
        assert status["external"] is True
        assert status["owned"] is False
        with pytest.raises(ProcessManagerError, match="外部启动"):
            manager.stop("managed_xhs")
    finally:
        external.close()
