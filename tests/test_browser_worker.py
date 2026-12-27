"""浏览器 worker 公共层、配置与错误映射测试。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from xhs_insight.adapters.browser_worker import (
    CAPTCHA_REQUIRED,
    PROFILE_BUSY,
    SCHEMA_INVALID,
    BrowserWorkerError,
    ProfileLock,
    resolve_profile_dir,
    request_decision,
    validate_paging,
    visible_text_from_html,
)
from xhs_insight.adapters.mcp_client import MCPClient
from xhs_insight.adapters.zhihu_worker import detect_block as zhihu_detect_block
from xhs_insight.adapters.douyin_worker import detect_block as douyin_detect_block
from xhs_insight.config import BrowserWorkerConfig, SourceConfig
from xhs_insight.resilience.errors import AdapterError, ErrorType
from pydantic import ValidationError


def test_browser_config_and_profile_dir_resolution(tmp_path: Path) -> None:
    cfg = SourceConfig(
        id="zhihu_free",
        type="mcp",
        platform="zhihu",
        browser=BrowserWorkerConfig(profile_dir="data/browser_profiles/zhihu", scroll_delay_ms=0),
    )
    path = resolve_profile_dir(cfg, "zhihu", base_dir=tmp_path)
    assert path == (tmp_path / "data" / "browser_profiles" / "zhihu").resolve()
    default_cfg = SourceConfig(id="douyin_free", type="mcp", platform="douyin")
    default_path = resolve_profile_dir(default_cfg, "douyin", base_dir=tmp_path)
    assert default_path == (tmp_path / "data" / "browser_profiles" / "douyin").resolve()


def test_browser_config_rejects_unknown_channel() -> None:
    with pytest.raises(ValidationError):
        BrowserWorkerConfig(channel="safari")  # type: ignore[arg-type]


def test_validate_paging_clamps_limit_and_rejects_invalid() -> None:
    assert validate_paging(10, 2) == (10, 2)
    assert validate_paging(100, 1) == (50, 1)
    with pytest.raises(BrowserWorkerError) as exc_info:
        validate_paging(0, 1)
    assert exc_info.value.code == SCHEMA_INVALID
    with pytest.raises(BrowserWorkerError) as exc_info2:
        validate_paging(5, 0)
    assert exc_info2.value.code == SCHEMA_INVALID
    with pytest.raises(BrowserWorkerError) as exc_info3:
        validate_paging("abc", 1)
    assert exc_info3.value.code == SCHEMA_INVALID


def test_browser_workers_validate_arguments_before_browser_launch() -> None:
    from xhs_insight.adapters.douyin_worker import DouyinWorker
    from xhs_insight.adapters.zhihu_worker import ZhihuWorker

    zh = ZhihuWorker(SourceConfig(id="zhihu_free", type="mcp", platform="zhihu"))
    dy = DouyinWorker(SourceConfig(id="douyin_free", type="mcp", platform="douyin"))
    with pytest.raises(BrowserWorkerError) as exc1:
        asyncio.run(zh.search_content("   ", limit=5))
    assert exc1.value.code == SCHEMA_INVALID
    with pytest.raises(BrowserWorkerError) as exc2:
        asyncio.run(zh.get_comments("bad-id", limit=5))
    assert exc2.value.code == SCHEMA_INVALID
    with pytest.raises(BrowserWorkerError) as exc3:
        asyncio.run(dy.get_comments("douyin:abc", limit=5))
    assert exc3.value.code == SCHEMA_INVALID
    with pytest.raises(BrowserWorkerError) as exc4:
        asyncio.run(dy.search_content("测试", limit=0))
    assert exc4.value.code == SCHEMA_INVALID


def test_worker_login_start_web_qr_fallback_and_status(monkeypatch) -> None:
    from xhs_insight.adapters.douyin_worker import DouyinWorker
    from xhs_insight.adapters.zhihu_worker import ZhihuWorker

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 300

    class FakeLocator:
        def __init__(self, screenshot: bytes) -> None:
            self._screenshot = screenshot

        @property
        def first(self):
            return self

        async def count(self) -> int:
            return 1 if self._screenshot else 0

        async def is_visible(self) -> bool:
            return bool(self._screenshot)

        async def bounding_box(self):
            return {"width": 120, "height": 120} if self._screenshot else None

        async def screenshot(self, **kwargs) -> bytes:
            return self._screenshot

    class FakePage:
        def __init__(self, html: str, screenshot: bytes = b"") -> None:
            self.url = "about:blank"
            self.html = html
            self.screenshot = screenshot

        async def goto(self, url: str, **kwargs) -> None:
            self.url = url

        async def content(self) -> str:
            return self.html

        async def wait_for_timeout(self, ms: int) -> None:
            return None

        async def evaluate(self, script: str, *args):
            return True

        def locator(self, selector: str):
            if "Qrcode" in selector or "qrcode" in selector or "data-e2e" in selector:
                return FakeLocator(self.screenshot)
            return FakeLocator(b"")

    class FakeSession:
        def __init__(self, logged_cookie: str, page: FakePage) -> None:
            self.page = page
            self.logged_cookie = logged_cookie
            self.calls: list[str] = []
            self.started = 0
            self.closed = False
            self.logged_in = False

        async def start(self):
            self.started += 1
            self.calls.append("start")
            return self

        async def first_page(self):
            if self.started == 0:
                raise AssertionError("first_page called before start")
            self.calls.append("first_page")
            return self.page

        async def cookies(self):
            return [{"name": self.logged_cookie, "value": "x"}] if self.logged_in else []

        async def close(self) -> None:
            self.closed = True

    def install(worker, headless_session, headed_session=None):
        calls: list[bool] = []

        async def fake_open(*, headless: bool = True, login_mode: bool = False):
            assert login_mode is True
            calls.append(headless)
            if headless:
                return headless_session
            assert headed_session is not None
            return headed_session

        monkeypatch.setattr(worker, "_open_session", fake_open)
        return calls

    async def run_web_qr(worker, cookie_name: str, benign_html: str) -> None:
        headless = FakeSession(cookie_name, FakePage(benign_html, png_bytes))
        headed = FakeSession(cookie_name, FakePage(benign_html, png_bytes))
        calls = install(worker, headless, headed)
        started = await worker.login_start()
        assert started["status"] == "opened"
        assert started["mode"] == "web_qr"
        assert started["image"].startswith("data:image/png;base64,")
        assert "扫码" in started["message"]
        assert calls == [True]
        assert headless.started == 1 and headless.closed is False
        assert headed.started == 0
        pending = await worker.login_status()
        assert pending["status"] == "pending"
        assert "扫码" in pending["message"]
        headless.logged_in = True
        done = await worker.login_status()
        assert done["status"] == "ok"
        assert headless.closed is True

    async def run_fallback(worker, cookie_name: str, headed_url: str, expected_final_url: str) -> None:
        headless = FakeSession(cookie_name, FakePage("<html><body>请完成安全验证</body></html>", png_bytes))
        headed = FakeSession(cookie_name, FakePage("<html><body>正常登录页</body></html>", png_bytes))
        calls = install(worker, headless, headed)
        started = await worker.login_start()
        assert started["status"] == "opened"
        assert started["mode"] == "browser_window"
        assert started["image"] == ""
        assert "安全验证" in started["message"]
        assert "浏览器登录窗口" in started["message"]
        assert calls == [True, False]
        assert headless.closed is True
        assert headed.started == 1 and headed.closed is False
        assert headed.page.url == expected_final_url
        pending = await worker.login_status()
        assert pending["status"] == "pending"
        assert "浏览器窗口" in pending["message"]
        headed.logged_in = True
        done = await worker.login_status()
        assert done["status"] == "ok"
        assert headed.closed is True

    async def run() -> None:
        await run_web_qr(
            ZhihuWorker(SourceConfig(id="zhihu_free", type="mcp", platform="zhihu")),
            "z_c0",
            "<html><body>请使用知乎 App 扫码</body></html>",
        )
        await run_fallback(
            ZhihuWorker(SourceConfig(id="zhihu_free", type="mcp", platform="zhihu")),
            "z_c0",
            "https://www.zhihu.com/",
            "https://www.zhihu.com/signin",
        )
        await run_web_qr(
            DouyinWorker(SourceConfig(id="douyin_free", type="mcp", platform="douyin")),
            "sessionid",
            "<html><body>抖音-记录美好生活</body></html>",
        )
        await run_fallback(
            DouyinWorker(SourceConfig(id="douyin_free", type="mcp", platform="douyin")),
            "sessionid",
            "https://www.douyin.com/",
            "https://www.douyin.com/",
        )

    asyncio.run(run())


def test_mcp_client_build_env_injects_base_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("XHS_HOME", raising=False)
    monkeypatch.delenv("XHS_BASE_DIR", raising=False)
    client = MCPClient(
        SourceConfig(id="zhihu_free", type="mcp", platform="zhihu"),
        base_dir=tmp_path,
    )
    env = client._build_env()
    assert env["XHS_BASE_DIR"] == str(tmp_path)
    plain = MCPClient(SourceConfig(id="douyin_free", type="mcp", platform="douyin"))
    assert "XHS_BASE_DIR" not in plain._build_env()


def test_request_decision_readonly_and_login_mode() -> None:
    hosts = ["www.zhihu.com", "zhihu.com"]
    assert (
        request_decision(
            method="GET",
            url="https://www.zhihu.com/search?q=test",
            resource_type="document",
            allowed_hosts=hosts,
        )
        == "allow"
    )
    assert (
        request_decision(
            method="POST",
            url="https://www.zhihu.com/api/v4/answers",
            resource_type="xhr",
            allowed_hosts=hosts,
        )
        == "block"
    )
    assert (
        request_decision(
            method="GET",
            url="https://www.zhihu.com/static/a.png",
            resource_type="image",
            allowed_hosts=hosts,
        )
        == "block"
    )
    assert (
        request_decision(
            method="GET",
            url="https://evil.example.com/collect",
            resource_type="xhr",
            allowed_hosts=hosts,
        )
        == "block"
    )
    assert (
        request_decision(
            method="GET",
            url="https://static.zhihu.com/heifetz/main.js",
            resource_type="script",
            allowed_hosts=hosts,
            login_mode=True,
        )
        == "allow"
    )
    assert (
        request_decision(
            method="POST",
            url="https://evil.example.com/collect",
            resource_type="xhr",
            allowed_hosts=hosts,
            login_mode=True,
        )
        == "block"
    )
    assert (
        request_decision(
            method="GET",
            url="https://evil.example.com/login",
            resource_type="document",
            allowed_hosts=hosts,
            login_mode=True,
        )
        == "block"
    )
    assert (
        request_decision(
            method="POST",
            url="https://www.zhihu.com/api/v4/login",
            resource_type="xhr",
            allowed_hosts=hosts,
            login_mode=True,
        )
        == "allow"
    )


def test_zhihu_search_reloads_transient_error_placeholder() -> None:
    from xhs_insight.adapters.zhihu_worker import ZhihuWorker

    error_html = (
        "<html><body><div>似乎出了点问题</div>"
        '<button type="button">重新加载</button></body></html>'
    )
    results_html = """
    <div class="Card SearchResult-Card">
      <div class="List-item">
        <div class="ContentItem AnswerItem">
          <h2 class="ContentItem-title">
            <a href="/question/100/answer/200">送女生香水怎么选</a>
          </h2>
          <div class="RichContent">祖玛珑英国梨与小苍兰，干净淡雅适合送礼</div>
          <button>赞同 84</button><button>6 条评论</button>
        </div>
      </div>
    </div>
    """

    class FakeReloadButton:
        def __init__(self, page: "FakePage") -> None:
            self.page = page

        @property
        def first(self) -> "FakeReloadButton":
            return self

        async def count(self) -> int:
            return 1 if self.page.error_visible else 0

        async def click(self, timeout=None) -> None:
            self.page.clicks += 1
            self.page.error_visible = False

    class FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"
            self.error_visible = True
            self.clicks = 0
            self.reloads = 0
            self.waits: list[int] = []

        async def goto(self, url: str, **kwargs) -> None:
            self.url = url

        async def content(self) -> str:
            return error_html if self.error_visible else results_html

        async def wait_for_timeout(self, ms: int) -> None:
            self.waits.append(ms)

        async def evaluate(self, script: str, *args):
            return None

        def get_by_role(self, role: str, name: str | None = None):
            raise RuntimeError("button not available")

        async def reload(self, **kwargs) -> None:
            self.reloads += 1
            self.error_visible = False

    class ButtonPage(FakePage):
        def get_by_role(self, role: str, name: str | None = None):
            assert role == "button" and name == "重新加载"
            return FakeReloadButton(self)

    class FakeSession:
        def __init__(self, page: FakePage) -> None:
            self.page = page

        async def first_page(self) -> FakePage:
            return self.page

        async def cookies(self):
            return [{"name": "z_c0", "value": "x"}]

        def readonly_stats(self) -> dict:
            return {
                "blocked_requests": 0,
                "blocked_writes": 0,
                "blocked_write_methods": [],
            }

    source = SourceConfig(
        id="zhihu_free",
        type="mcp",
        platform="zhihu",
        browser=BrowserWorkerConfig(scroll_delay_ms=0, max_scrolls=1),
    )
    worker = ZhihuWorker(source)
    page = ButtonPage()
    result = asyncio.run(
        worker._search_with_session(FakeSession(page), "送女生香水品牌", 5, 1)
    )
    assert page.clicks == 1 and page.reloads == 0
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == "200"
    assert "祖玛珑" in result["items"][0]["content"]

    fallback_page = FakePage()
    result2 = asyncio.run(
        worker._search_with_session(FakeSession(fallback_page), "送女生香水品牌", 5, 1)
    )
    assert fallback_page.reloads == 1
    assert len(result2["items"]) == 1


def test_profile_lock_busy_and_stale_cleanup(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    lock1 = ProfileLock(profile)
    lock2 = ProfileLock(profile)
    lock1.acquire()
    try:
        with pytest.raises(BrowserWorkerError) as exc_info:
            lock2.acquire()
        assert exc_info.value.code == PROFILE_BUSY
    finally:
        lock1.release()
    assert not lock1.lock_path.exists()

    profile.mkdir(parents=True, exist_ok=True)
    stale = profile / ".worker.lock"
    stale.write_text(json.dumps({"pid": 999999, "created_at": 0}), encoding="utf-8")
    old = time.time() - 5000
    os.utime(stale, (old, old))
    lock3 = ProfileLock(profile)
    lock3.acquire()
    lock3.release()
    assert not stale.exists()


def test_browser_session_readonly_stats_tracks_blocked_writes() -> None:
    from xhs_insight.adapters.browser_worker import BrowserSession

    class FakeRoute:
        def __init__(self) -> None:
            self.aborted = False

        async def abort(self) -> None:
            self.aborted = True

        async def continue_(self) -> None:
            return None

    class FakeRequest:
        def __init__(self, method: str, url: str, resource_type: str = "xhr") -> None:
            self.method = method
            self.url = url
            self.resource_type = resource_type

    cfg = BrowserWorkerConfig(profile_dir="unused", allowed_hosts=["www.zhihu.com"])
    session = BrowserSession(profile_dir=Path("unused"), config=cfg)
    blocked_route = FakeRoute()
    asyncio.run(
        session._handle_route(
            blocked_route,
            FakeRequest("POST", "https://www.zhihu.com/api/v4/answers/1/voters"),
        )
    )
    assert blocked_route.aborted is True
    allowed_route = FakeRoute()
    asyncio.run(
        session._handle_route(
            allowed_route,
            FakeRequest("GET", "https://www.zhihu.com/search?q=test", "document"),
        )
    )
    assert allowed_route.aborted is False
    stats = session.readonly_stats()
    assert stats == {
        "blocked_requests": 1,
        "blocked_writes": 1,
        "blocked_write_methods": ["POST"],
    }


def test_visible_text_ignores_scripts_and_detects_captcha() -> None:
    html = "<html><script>const captcha = '安全验证';</script><body>正常内容</body></html>"
    assert "安全验证" not in visible_text_from_html(html)
    zhihu_detect_block(html)
    douyin_detect_block(html)
    with pytest.raises(BrowserWorkerError) as exc_info:
        zhihu_detect_block("<html><body>请完成安全验证后继续访问</body></html>")
    assert exc_info.value.code == CAPTCHA_REQUIRED
    with pytest.raises(BrowserWorkerError) as exc_blocked:
        zhihu_detect_block(
            '<html><body>{"error":{"message":"您当前请求存在异常，暂时限制本次访问。243011e8","code":40362}}</body></html>'
        )
    assert exc_blocked.value.code == "POLICY_BLOCKED"
    with pytest.raises(BrowserWorkerError) as exc_info2:
        douyin_detect_block("<html><body>请完成安全验证</body></html>")
    assert exc_info2.value.code == CAPTCHA_REQUIRED
    with pytest.raises(BrowserWorkerError) as exc_info3:
        douyin_detect_block("<html><head><title>验证码中间页</title></head><body>验证码中间页</body></html>")
    assert exc_info3.value.code == CAPTCHA_REQUIRED


def test_browser_session_channel_fallback_and_lock_release(tmp_path: Path, monkeypatch) -> None:
    import sys
    import types

    from xhs_insight.adapters.browser_worker import BROWSER_UNAVAILABLE, BrowserSession

    class FakeContext:
        def __init__(self) -> None:
            self.routes: list[str] = []
            self.pages: list[object] = []
            self.closed = False

        async def route(self, pattern: str, handler) -> None:
            self.routes.append(pattern)

        async def close(self) -> None:
            self.closed = True

    class FakeChromium:
        def __init__(self, succeed: set[str]) -> None:
            self.succeed = succeed
            self.kwargs: dict | None = None

        async def launch_persistent_context(self, **kwargs):
            channel = str(kwargs.get("channel") or "")
            if channel not in self.succeed:
                raise RuntimeError(f"missing browser {channel}")
            self.kwargs = kwargs
            return FakeContext()

    class FakePlaywright:
        def __init__(self, succeed: set[str]) -> None:
            self.chromium = FakeChromium(succeed)
            self.stopped = False

        async def stop(self) -> None:
            self.stopped = True

    class FakeAsyncPlaywright:
        def __init__(self, succeed: set[str]) -> None:
            self.succeed = succeed
            self.instance: FakePlaywright | None = None

        async def start(self) -> FakePlaywright:
            self.instance = FakePlaywright(self.succeed)
            return self.instance

    def patch_playwright(succeed: set[str]) -> list[FakeAsyncPlaywright]:
        created: list[FakeAsyncPlaywright] = []

        def factory():
            item = FakeAsyncPlaywright(succeed)
            created.append(item)
            return item

        fake_api = types.ModuleType("playwright.async_api")
        fake_api.async_playwright = factory  # type: ignore[attr-defined]
        pkg = types.ModuleType("playwright")
        pkg.async_api = fake_api  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "playwright", pkg)
        monkeypatch.setitem(sys.modules, "playwright.async_api", fake_api)
        return created

    async def run_fallback() -> None:
        created = patch_playwright({"chrome"})
        profile = tmp_path / "profile_zhihu"
        cfg = BrowserWorkerConfig(profile_dir=str(profile), channel="auto", allowed_hosts=["www.zhihu.com"])
        session = BrowserSession(profile_dir=profile, config=cfg, headless=True)
        started = await session.start()
        assert started is session
        assert session.browser_channel == "chrome"
        assert session._context is not None
        assert session._context.routes == ["**/*"]
        pw = created[0].instance
        assert pw is not None and pw.chromium.kwargs is not None
        assert pw.chromium.kwargs["channel"] == "chrome"
        assert pw.chromium.kwargs["accept_downloads"] is False
        # 重复 start 幂等，不会重复获取 Profile 锁
        again = await session.start()
        assert again is session
        await session.close()
        assert not (profile / ".worker.lock").exists()
        assert pw.stopped is True

    async def run_unavailable() -> None:
        patch_playwright(set())
        profile = tmp_path / "profile_douyin"
        cfg = BrowserWorkerConfig(profile_dir=str(profile), channel="auto", allowed_hosts=["www.douyin.com"])
        session = BrowserSession(profile_dir=profile, config=cfg, headless=True)
        with pytest.raises(BrowserWorkerError) as exc_info:
            await session.start()
        assert exc_info.value.code == BROWSER_UNAVAILABLE
        assert not (profile / ".worker.lock").exists()

    asyncio.run(run_fallback())
    asyncio.run(run_unavailable())


def test_frozen_mcp_worker_command_mapping() -> None:
    assert MCPClient._frozen_worker_args(
        ["python", "-m", "xhs_insight.adapters.zhihu_mcp_server"]
    ) == ["mcp-serve", "zhihu"]
    assert MCPClient._frozen_worker_args(
        ["python", "-m", "xhs_insight.adapters.douyin_mcp_server"]
    ) == ["mcp-serve", "douyin"]
    assert MCPClient._frozen_worker_args(
        ["python", "-m", "xhs_insight.adapters.weibo_mcp_server"]
    ) == ["mcp-serve", "weibo"]
    assert MCPClient._frozen_worker_args(["python", "custom.py", "--flag"]) == ["custom.py", "--flag"]


def test_mcp_client_session_status_payload_with_login_detail_is_not_error() -> None:
    client = MCPClient(SourceConfig(id="zhihu_free", type="mcp", platform="zhihu"))

    def fake_result(payload: dict) -> SimpleNamespace:
        return SimpleNamespace(
            isError=False,
            structuredContent=None,
            structured_content=None,
            content=[SimpleNamespace(text=json.dumps(payload, ensure_ascii=False))],
        )

    logged_in = client._handle_tool_result(
        "session_status",
        fake_result({"logged_in": True, "detail": "已登录，可进行知乎只读采集"}),
    )
    assert logged_in["logged_in"] is True
    logged_out = client._handle_tool_result(
        "session_status",
        fake_result({"logged_in": False, "detail": "未登录或登录已失效：请在健康页打开登录窗口扫码"}),
    )
    assert logged_out["logged_in"] is False
    with pytest.raises(AdapterError) as exc_info:
        client._handle_tool_result(
            "session_status",
            fake_result(
                {
                    "logged_in": False,
                    "error": {"code": "BROWSER_UNAVAILABLE", "message": "未找到可用浏览器"},
                }
            ),
        )
    assert exc_info.value.error_type == ErrorType.SCHEMA_INVALID


@pytest.mark.parametrize(
    "code, expected",
    [
        ("AUTH_REQUIRED", ErrorType.AUTH_REQUIRED),
        ("CAPTCHA_REQUIRED", ErrorType.CAPTCHA_REQUIRED),
        ("RATE_LIMITED", ErrorType.RATE_LIMITED),
        ("POLICY_BLOCKED", ErrorType.POLICY_BLOCKED),
        ("EMPTY_RESULT", ErrorType.EMPTY_RESULT),
        ("TIMEOUT", ErrorType.TIMEOUT),
        ("BROWSER_UNAVAILABLE", ErrorType.SCHEMA_INVALID),
        ("PROFILE_BUSY", ErrorType.NETWORK_ERROR),
    ],
)
def test_mcp_client_maps_structured_worker_errors(code: str, expected: ErrorType) -> None:
    client = MCPClient(SourceConfig(id="zhihu_free", type="mcp", platform="zhihu"))
    result = SimpleNamespace(
        isError=False,
        structuredContent=None,
        structured_content=None,
        content=[
            SimpleNamespace(
                text=json.dumps({"error": {"code": code, "message": "测试错误"}})
            )
        ],
    )
    with pytest.raises(AdapterError) as exc_info:
        client._handle_tool_result("search_content", result)
    assert exc_info.value.error_type == expected
