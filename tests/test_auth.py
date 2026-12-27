"""阶段 D2 可选访问令牌认证测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app


def test_access_token_protects_pages_and_api(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("XHS_ACCESS_TOKEN", "s3cret-token")
    settings = make_settings(tmp_path)
    app = create_app(settings)
    assert app.state.access_token_enabled is True
    with TestClient(app) as client:
        # 健康检查公开
        assert client.get("/healthz").status_code == 200
        assert client.get("/healthz").json() == {"status": "ok"}

        # 未登录页面跳转登录页，API 返回 401
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 303
        assert home.headers["location"].startswith("/login")
        api = client.get("/api/tasks")
        assert api.status_code == 401
        assert "访问令牌" in api.json()["detail"]
        download = client.get("/reports/abc/download/md", follow_redirects=False)
        assert download.status_code == 303
        assert download.headers["location"].startswith("/login")

        login_page = client.get("/login")
        assert login_page.status_code == 200
        assert "访问验证" in login_page.text
        assert "XHS_ACCESS_TOKEN" in login_page.text

        # 错误令牌
        wrong = client.post(
            "/login",
            data={"token": "wrong", "next": "/"},
            follow_redirects=False,
        )
        assert wrong.status_code == 401
        assert "访问令牌不正确" in wrong.text

        # 正确令牌登录并种下 Cookie
        ok = client.post(
            "/login",
            data={"token": "s3cret-token", "next": "/trends"},
            follow_redirects=False,
        )
        assert ok.status_code == 303
        assert ok.headers["location"] == "/trends"
        assert "xhs_access_token" in ok.cookies or "xhs_access_token" in client.cookies

        # 携带 Cookie 后页面可访问
        assert client.get("/").status_code == 200
        assert client.get("/trends").status_code == 200
        assert client.get("/api/tasks").status_code == 200

        # Header 令牌也可直接访问 API
        bearer = client.get(
            "/api/platforms", headers={"Authorization": "Bearer s3cret-token"}
        )
        assert bearer.status_code == 200
        alt = client.get(
            "/api/platforms", headers={"X-Access-Token": "s3cret-token"}
        )
        assert alt.status_code == 200

        # 防止开放重定向
        redirect = client.post(
            "/login",
            data={"token": "s3cret-token", "next": "//evil.example"},
            follow_redirects=False,
        )
        assert redirect.status_code == 303
        assert redirect.headers["location"] == "/"

        # 退出清除 Cookie
        logout = client.get("/logout", follow_redirects=False)
        assert logout.status_code == 303
        assert client.get("/api/tasks").status_code == 401


def test_auth_disabled_by_default(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("XHS_ACCESS_TOKEN", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    assert app.state.access_token_enabled is False
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/api/tasks").status_code == 200
        assert client.get("/healthz").status_code == 200
        page = client.get("/data")
        assert page.status_code == 200
        assert "XHS_ACCESS_TOKEN" in page.text
        assert "对外访问与合规提示" in page.text
