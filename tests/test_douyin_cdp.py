"""抖音 CDP 外部浏览器只读采集：路由守卫、启动/关闭、新版 DOM 解析与降级顺序测试。"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from xhs_insight.adapters import browser_worker as bw
from xhs_insight.adapters import douyin_worker as dy
from xhs_insight.adapters.browser_worker import (
    BROWSER_UNAVAILABLE,
    CAPTCHA_REQUIRED,
    SCHEMA_INVALID,
    BrowserSession,
    BrowserWorkerError,
    build_search_url,
    cdp_request_decision,
    open_browser_session,
)
from xhs_insight.config import BrowserWorkerConfig, SourceConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROFILE = REPO_ROOT / "dist" / "xhs-insight" / "data" / "browser_profiles" / "douyin"
LIVE = os.environ.get("XHS_LIVE_DOUYIN_CDP", "").strip() == "1"


def test_build_search_url_uses_jingxuan_entry_for_douyin() -> None:
    url = build_search_url("douyin", "人体工学椅")
    assert url == (
        "https://www.douyin.com/jingxuan/search/"
        "%E4%BA%BA%E4%BD%93%E5%B7%A5%E5%AD%A6%E6%A4%85?type=video"
    )
    assert build_search_url("zhihu", "人体工学椅").startswith(
        "https://www.zhihu.com/search?type=content&q="
    )


def test_cdp_request_decision_readonly_guard_matrix() -> None:
    hosts = ["www.douyin.com", "douyin.com"]

    def decide(method: str, url: str, resource_type: str) -> str:
        return cdp_request_decision(
            method=method,
            url=url,
            resource_type=resource_type,
            allowed_hosts=hosts,
        )

    # 白名单域名：只读放行，媒体/下载阻断
    assert decide("GET", "https://www.douyin.com/search/x?type=video", "document") == "allow"
    assert decide("GET", "https://www.douyin.com/aweme/v1/web/comment/list/", "xhr") == "allow"
    assert decide("HEAD", "https://www.douyin.com/", "other") == "allow"
    assert decide("GET", "https://www.douyin.com/aweme/v1/play/?video_id=1", "media") == "block"
    assert decide("GET", "https://www.douyin.com/download/1", "download") == "block"
    assert decide("POST", "https://www.douyin.com/aweme/v1/web/comment/list/", "xhr") == "block"
    assert decide("GET", "https://www.douyin.com/x", "image") == "allow"

    # 外域：仅放行只读静态资源
    assert decide("GET", "https://p3-pc-sign.douyinpic.com/a.jpeg", "image") == "allow"
    assert decide("GET", "https://sf3-cdn-tos.douyinpic.com/app.js", "script") == "allow"
    assert decide("GET", "https://cdn.example.com/a.css", "stylesheet") == "allow"
    assert decide("GET", "https://cdn.example.com/a.woff2", "font") == "allow"
    assert decide("GET", "https://evil.example.com/collect", "xhr") == "block"
    assert decide("GET", "https://evil.example.com/collect", "fetch") == "block"
    assert decide("GET", "https://evil.example.com/login", "document") == "block"
    assert decide("GET", "https://evil.example.com/v.mp4", "media") == "block"
    assert decide("GET", "https://evil.example.com/ping", "ping") == "block"
    assert decide("POST", "https://cdn.example.com/a.js", "script") == "block"
    assert decide("GET", "data:image/png;base64,aaa", "image") == "allow"


def test_browser_session_cdp_route_uses_cdp_decision_and_stats() -> None:
    class FakeRoute:
        def __init__(self) -> None:
            self.aborted = False
            self.continued = False

        async def abort(self) -> None:
            self.aborted = True

        async def continue_(self) -> None:
            self.continued = True

    class FakeRequest:
        def __init__(self, method: str, url: str, resource_type: str) -> None:
            self.method = method
            self.url = url
            self.resource_type = resource_type

    cfg = BrowserWorkerConfig(
        profile_dir="unused",
        allowed_hosts=["www.douyin.com", "douyin.com"],
    )
    session = BrowserSession(profile_dir=Path("unused"), config=cfg, launch_mode="cdp")

    async def run() -> None:
        image_route = FakeRoute()
        await session._handle_route(
            image_route,
            FakeRequest("GET", "https://p3-pc-sign.douyinpic.com/a.jpeg", "image"),
        )
        assert image_route.continued is True and image_route.aborted is False

        media_route = FakeRoute()
        await session._handle_route(
            media_route,
            FakeRequest("GET", "https://www.douyin.com/aweme/v1/play/?video_id=1", "media"),
        )
        assert media_route.aborted is True

        write_route = FakeRoute()
        await session._handle_route(
            write_route,
            FakeRequest("POST", "https://www.douyin.com/aweme/v1/web/comment/list/", "xhr"),
        )
        assert write_route.aborted is True

        external_route = FakeRoute()
        await session._handle_route(
            external_route,
            FakeRequest("GET", "https://evil.example.com/collect", "xhr"),
        )
        assert external_route.aborted is True

    asyncio.run(run())
    stats = session.readonly_stats()
    assert stats == {
        "blocked_requests": 3,
        "blocked_writes": 1,
        "blocked_write_methods": ["POST"],
    }


def test_browser_session_cdp_start_and_close_with_fake_browser(tmp_path: Path, monkeypatch) -> None:
    class FakeContext:
        def __init__(self) -> None:
            self.routes: list[str] = []
            self.closed = False

        async def route(self, pattern: str, handler) -> None:
            self.routes.append(pattern)

        async def close(self) -> None:
            self.closed = True

    class FakeBrowser:
        def __init__(self) -> None:
            self.contexts = [FakeContext()]
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    class FakeChromium:
        def __init__(self) -> None:
            self.cdp_url = ""
            self.browser = FakeBrowser()

        async def connect_over_cdp(self, url: str) -> FakeBrowser:
            self.cdp_url = url
            return self.browser

    class FakePlaywright:
        def __init__(self) -> None:
            self.chromium = FakeChromium()
            self.stopped = False

        async def stop(self) -> None:
            self.stopped = True

    class FakeAsyncPlaywright:
        def __init__(self) -> None:
            self.instance: FakePlaywright | None = None

        async def start(self) -> FakePlaywright:
            self.instance = FakePlaywright()
            return self.instance

    created: list[FakeAsyncPlaywright] = []

    def factory() -> FakeAsyncPlaywright:
        item = FakeAsyncPlaywright()
        created.append(item)
        return item

    fake_api = types.ModuleType("playwright.async_api")
    fake_api.async_playwright = factory  # type: ignore[attr-defined]
    pkg = types.ModuleType("playwright")
    pkg.async_api = fake_api  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", pkg)
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_api)

    class FakeProc:
        def __init__(self, args: list[str]) -> None:
            self.args = args
            self.pid = 43210
            self.terminated = False
            self.killed = False
            self.returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 0

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            return 0 if self.returncode is None else self.returncode

    procs: list[FakeProc] = []

    def fake_popen(args, **kwargs) -> FakeProc:
        proc = FakeProc([str(item) for item in args])
        procs.append(proc)
        return proc

    monkeypatch.setattr(bw, "find_system_browser", lambda channel="auto": (r"C:\fake\msedge.exe", "msedge"))
    monkeypatch.setattr(bw.subprocess, "Popen", fake_popen)

    async def fake_wait_ready(self, port: int, proc: Any, **kwargs) -> None:
        self._wait_args = (port, proc)

    monkeypatch.setattr(BrowserSession, "_wait_cdp_ready", fake_wait_ready)

    async def run() -> None:
        profile = tmp_path / "profile_douyin"
        cfg = BrowserWorkerConfig(
            profile_dir=str(profile),
            channel="auto",
            headless=True,
            allowed_hosts=["www.douyin.com", "douyin.com"],
        )
        session = BrowserSession(profile_dir=profile, config=cfg, launch_mode="cdp")
        started = await session.start()
        assert started is session
        assert session.active_launch_mode == "cdp"
        assert session.browser_channel == "msedge"
        assert session._context is not None and session._context.routes == ["**/*"]
        assert procs and procs[0].args[0] == r"C:\fake\msedge.exe"
        joined = " ".join(procs[0].args)
        assert "--remote-debugging-port=" in joined
        assert f"--user-data-dir={profile}" in joined
        assert "--no-first-run" in joined
        assert "--no-default-browser-check" in joined
        assert "--headless" not in joined
        pw = created[0].instance
        assert pw is not None
        assert pw.chromium.cdp_url.startswith("http://127.0.0.1:")
        assert (profile / ".worker.lock").exists()
        # 幂等 start
        assert await session.start() is session
        await session.close()
        assert procs[0].terminated is True
        assert session._context is None and session._browser is None
        assert pw.chromium.browser.closed is True
        assert pw.stopped is True
        assert not (profile / ".worker.lock").exists()
        await session.close()

    asyncio.run(run())


def test_browser_session_cdp_unavailable_does_not_keep_lock(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(bw, "find_system_browser", lambda channel="auto": ("", ""))
    profile = tmp_path / "profile_douyin"
    cfg = BrowserWorkerConfig(profile_dir=str(profile), allowed_hosts=["www.douyin.com"])
    session = BrowserSession(profile_dir=profile, config=cfg, launch_mode="cdp")

    async def run() -> None:
        with pytest.raises(BrowserWorkerError) as exc_info:
            await session.start()
        assert exc_info.value.code == BROWSER_UNAVAILABLE

    asyncio.run(run())
    assert not (profile / ".worker.lock").exists()


def test_open_browser_session_launch_mode_default_and_cdp(tmp_path: Path) -> None:
    source = SourceConfig(
        id="douyin_free",
        type="mcp",
        platform="douyin",
        browser=BrowserWorkerConfig(
            profile_dir="data/browser_profiles/douyin",
            headless=True,
            allowed_hosts=["www.douyin.com"],
        ),
    )
    default_session = asyncio.run(open_browser_session(source, "douyin", base_dir=tmp_path))
    assert default_session.launch_mode == "persistent"
    assert default_session.headless is True
    cdp_session = asyncio.run(
        open_browser_session(source, "douyin", base_dir=tmp_path, launch_mode="cdp")
    )
    assert cdp_session.launch_mode == "cdp"
    assert cdp_session.headless is False
    with pytest.raises(BrowserWorkerError) as exc_info:
        asyncio.run(open_browser_session(source, "douyin", base_dir=tmp_path, launch_mode="bad"))
    assert exc_info.value.code == SCHEMA_INVALID


def _new_card_html(aweme_id: str, duration: str, like: str, desc: str, author: str, time_text: str, badge: str = "") -> str:
    badge_html = f'<span class="badge">{badge}</span>' if badge else ""
    return f"""
    <div class="search-result-card">
      <a href="//www.douyin.com/video/{aweme_id}" class="hY8lWHgA _4furHfW ALink-a" target="_blank">
        <div>
          <div data-home-video-id="" class="qe7sV8w4 videoImage">
            <div class="ZzX17tOV">
              <div class="qac2bCBB">
                {badge_html}
                <div class="ckopQfVu">{duration}</div>
                <div class="z2lFLtJ0"><svg width="24" height="24"></svg><span class="cIiU4Muu">{like}</span></div>
              </div>
            </div>
          </div>
          <div class="DCS6T_qh"><div class="qv25ZNOB">
            <div class="VDYK8Xd7">{desc}</div>
            <div class="dW_QmDH1">
              <span class="E3Qz9sDw"><span class="AQ45enhU">@</span><span class="MZNczJmS">{author}</span></span>
              <span class="faDtinfi">{time_text}</span>
            </div>
          </div></div>
        </div>
      </a>
    </div>
    """


def test_douyin_new_search_card_dom_parsing() -> None:
    html = (
        _new_card_html("7300000000000000001", "06:48", "5349", "年底啦！！桌面改造清单 #圣诞礼物 #好物分享", "满哥要早睡", "1周前")
        + _new_card_html("7300000000000000002", "03:15", "1538", "全价位工学椅推荐 #工学椅", "失语肘开", "5天前", badge="合集")
        + _new_card_html("7300000000000000003", "00:36", "51.8万", "桌面好物分享", "小张", "刚刚")
    )
    items = dy.parse_search_html(html, limit=5)
    by_id = {item["id"]: item for item in items}
    assert set(by_id) == {
        "7300000000000000001",
        "7300000000000000002",
        "7300000000000000003",
    }
    first = by_id["7300000000000000001"]
    assert first["title"] == "年底啦！！桌面改造清单 #圣诞礼物 #好物分享"
    assert first["content"] == "年底啦！！桌面改造清单 #圣诞礼物 #好物分享"
    assert first["author"] == "满哥要早睡"
    assert first["like_count"] == 5349
    assert first["comment_count"] == 0
    assert first["url"] == "https://www.douyin.com/video/7300000000000000001"
    assert first["published_at"] and first["published_at"].startswith("20")

    second = by_id["7300000000000000002"]
    assert second["title"] == "全价位工学椅推荐 #工学椅"
    assert second["author"] == "失语肘开"
    assert second["like_count"] == 1538

    third = by_id["7300000000000000003"]
    assert third["title"] == "桌面好物分享"
    assert third["author"] == "小张"
    assert third["like_count"] == 518000
    assert third["published_at"]


def test_douyin_relative_time_or_absolute_time_helper() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    assert dy._relative_time_to_iso("刚刚", now=now) == "2026-12-22T12:00:00+08:00"
    assert dy._relative_time_to_iso("2天前", now=now) == "2026-12-20T12:00:00+08:00"
    assert dy._relative_time_to_iso("1周前", now=now) == "2026-12-15T12:00:00+08:00"
    assert dy._relative_time_to_iso("发布时间：2026-10-21 17:44", now=now) == "2026-10-21T17:44:00+08:00"
    assert dy._relative_time_to_iso("未知时间", now=now) is None


def test_douyin_new_detail_dom_parsing() -> None:
    html = """
    <div data-e2e="detail-video-info" data-e2e-aweme-id="73001">
      <h1 class="p0KxhPuQ"><span><span class="m53pwJvW">工学椅半年真实体验 #人体工学椅</span></span></h1>
    </div>
    <div data-e2e="user-info">
      <a href="//www.douyin.com/user/abc"><span class="avatar"></span></a>
      <a href="//www.douyin.com/user/abc"><div data-click-from="title"><span>老王</span></div></a>
    </div>
    <div data-e2e="video-player-digg"><div class="x">2.5万</div></div>
    <div data-e2e="feed-comment-icon"><div class="x">2109</div></div>
    <div data-e2e="video-player-share"><div class="x">1074</div></div>
    <span data-e2e="detail-video-publish-time">发布时间：2026-10-21 17:44</span>
    <meta name="description" content="旧描述 - 老王于20261021发布在抖音，已经收获了1.8万个喜欢">
    """
    item = {
        "id": "73001",
        "title": "旧标题",
        "content": "旧摘要",
        "author": "",
        "like_count": 0,
        "comment_count": 0,
        "share_count": 0,
    }
    updated = dy.parse_detail_html(html, item)
    assert "工学椅半年真实体验" in updated["content"]
    assert "1.8万个喜欢" not in updated["content"]
    assert updated["author"] == "老王"
    assert updated["like_count"] == 25000
    assert updated["comment_count"] == 2109
    assert updated["share_count"] == 1074
    assert updated["published_at"] == "2026-10-21T17:44:00+08:00"
    assert item["content"] == "旧摘要"


def test_douyin_new_comment_dom_parsing_with_nested_reply() -> None:
    html = """
    <div class="GP4F3oOp comment-mainContent" data-e2e="comment-list">
      <div>
        <div class="Eh0a5CD4" data-e2e="comment-item">
          <div class="xUjvrHoz comment-item-avatar"><div></div></div>
          <div class="JPoP3Ezg">
            <div class="dIlRe7ZV xvIrNQth">
              <div class="xRxUIIMP comment-item-info-wrap">
                <div class="vlTNLkdG"><a href="//www.douyin.com/user/u1"><span><span>吃货小李</span></span></a></div>
                <div data-e2e="video-comment-more"><div id="tooltip_1">...</div></div>
              </div>
              <div class="FduGc_lz"><span><span><span>这个桌垫真的好用，桌面整理一下清爽多了</span></span></span></div>
              <div class="VAQA49VP"><span>1月前·福建</span></div>
              <div class="Ctt1baq8"><div class="kz17Mrdw comment-item-stats-container">
                <div><p><svg></svg><span>128</span></p></div><div>分享</div><div>回复</div>
              </div></div>
            </div>
            <div class="jHIdiiVr replyContainer">
              <div class="Eh0a5CD4" data-e2e="comment-item">
                <div class="xUjvrHoz comment-item-avatar"><div></div></div>
                <div class="JPoP3Ezg"><div class="dIlRe7ZV">
                  <div class="xRxUIIMP comment-item-info-wrap">
                    <div class="vlTNLkdG"><a href="//www.douyin.com/user/u2"><span><span>小王</span></span><div class="comment-item-tag"><span>作者</span></div></a></div>
                    <div data-e2e="video-comment-more"><div id="tooltip_2">...</div></div>
                  </div>
                  <div class="FduGc_lz"><span><span><span>谢谢支持</span></span></span></div>
                  <div class="VAQA49VP"><span>2天前·上海</span></div>
                  <div class="Ctt1baq8"><div class="comment-item-stats-container">
                    <div><p><svg></svg><span>3</span></p></div><div>分享</div><div>回复</div>
                  </div></div>
                </div></div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
    """
    comments = dy.parse_comments_html(html, "douyin:73001")
    assert len(comments) == 2
    parent, reply = comments
    assert parent["content"] == "这个桌垫真的好用，桌面整理一下清爽多了"
    assert parent["author"] == "吃货小李"
    assert parent["like_count"] == 128
    assert parent["created_at"] == "1月前·福建"
    assert "谢谢支持" not in parent["content"]
    assert reply["content"] == "谢谢支持"
    assert reply["author"] == "小王"
    assert reply["like_count"] == 3
    assert reply["created_at"] == "2天前·上海"
    assert parent["id"] and reply["id"] and parent["id"] != reply["id"]


class _FakeSession:
    def __init__(self, launch_mode: str, *, fail_start: bool = False) -> None:
        self.launch_mode = launch_mode
        self._launch_mode = launch_mode if not fail_start else ""
        self.fail_start = fail_start
        self.closed = False

    @property
    def active_launch_mode(self) -> str:
        return self._launch_mode or self.launch_mode

    async def start(self):
        if self.fail_start:
            raise BrowserWorkerError(BROWSER_UNAVAILABLE, "模拟 CDP 不可用")
        return self

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        self.closed = True

    def readonly_stats(self) -> dict[str, Any]:
        return {"blocked_requests": 0, "blocked_writes": 0, "blocked_write_methods": []}


def test_douyin_search_prefers_cdp_and_falls_back_to_persistent(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[str, bool]] = []

    async def fake_open_browser_session(
        source,
        platform,
        *,
        base_dir=None,
        headless=None,
        login_mode=False,
        launch_mode="persistent",
    ):
        calls.append((launch_mode, bool(headless)))
        return _FakeSession(launch_mode, fail_start=launch_mode == "cdp")

    monkeypatch.setattr(dy, "open_browser_session", fake_open_browser_session)
    worker = dy.DouyinWorker(
        SourceConfig(
            id="douyin_free",
            type="mcp",
            platform="douyin",
            browser=BrowserWorkerConfig(profile_dir=str(tmp_path / "douyin"), headless=True),
        )
    )

    async def fake_search(session, keyword_text, max_items, page_num):
        assert session.active_launch_mode == "persistent"
        return {
            "items": [{"id": "73001", "title": "标题", "content": "正文"}],
            "page": page_num,
            "has_more": False,
            "detail_blocked": 0,
            "readonly_guard": session.readonly_stats(),
        }

    monkeypatch.setattr(worker, "_search_with_session", fake_search)
    result = asyncio.run(worker.search_content("人体工学椅", limit=5))
    assert result["items"][0]["id"] == "73001"
    assert calls == [("cdp", False), ("persistent", True)]


def test_douyin_comments_per_video_captcha_skips_without_raising(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[str, bool]] = []

    async def fake_open_browser_session(
        source,
        platform,
        *,
        base_dir=None,
        headless=None,
        login_mode=False,
        launch_mode="persistent",
    ):
        calls.append((launch_mode, bool(headless)))
        return _FakeSession(launch_mode)

    monkeypatch.setattr(dy, "open_browser_session", fake_open_browser_session)
    worker = dy.DouyinWorker(
        SourceConfig(
            id="douyin_free",
            type="mcp",
            platform="douyin",
            browser=BrowserWorkerConfig(profile_dir=str(tmp_path / "douyin"), headless=True),
        )
    )

    async def fake_comments(session, **kwargs):
        raise BrowserWorkerError(CAPTCHA_REQUIRED, "模拟单视频详情验证码")

    monkeypatch.setattr(worker, "_comments_with_session", fake_comments)
    result = asyncio.run(worker.get_comments("douyin:73001", limit=5))
    assert result["items"] == []
    assert result["blocked"] is True
    assert calls == [("cdp", False), ("persistent", True), ("persistent", False)]


def test_douyin_comments_auth_required_still_raises(tmp_path: Path, monkeypatch) -> None:
    async def fake_open_browser_session(
        source,
        platform,
        *,
        base_dir=None,
        headless=None,
        login_mode=False,
        launch_mode="persistent",
    ):
        return _FakeSession(launch_mode)

    monkeypatch.setattr(dy, "open_browser_session", fake_open_browser_session)
    worker = dy.DouyinWorker(
        SourceConfig(
            id="douyin_free",
            type="mcp",
            platform="douyin",
            browser=BrowserWorkerConfig(profile_dir=str(tmp_path / "douyin"), headless=True),
        )
    )

    async def fake_comments(session, **kwargs):
        raise BrowserWorkerError("AUTH_REQUIRED", "登录已失效")

    monkeypatch.setattr(worker, "_comments_with_session", fake_comments)
    with pytest.raises(BrowserWorkerError) as exc_info:
        asyncio.run(worker.get_comments("douyin:73001", limit=5))
    assert exc_info.value.code == "AUTH_REQUIRED"


@pytest.mark.skipif(
    not LIVE,
    reason="设置 XHS_LIVE_DOUYIN_CDP=1 后使用临时 Profile 副本运行真实抖音 CDP 采集验证",
)
def test_live_douyin_cdp_search_and_comments(tmp_path: Path) -> None:
    source_profile = Path(os.environ.get("XHS_LIVE_DOUYIN_PROFILE") or DEFAULT_PROFILE)
    if not source_profile.exists():
        pytest.skip("未找到本机抖音 Profile，跳过多真实 CDP 验证")
    profile = tmp_path / "douyin"
    shutil.copytree(source_profile, profile, ignore=shutil.ignore_patterns(".worker.lock"))
    keyword = os.environ.get("XHS_LIVE_DOUYIN_KEYWORD") or "人体工学椅"
    source = SourceConfig(
        id="douyin_free",
        type="mcp",
        platform="douyin",
        browser=BrowserWorkerConfig(
            profile_dir=str(profile),
            headless=True,
            scroll_delay_ms=2200,
            max_scrolls=6,
            allowed_hosts=["www.douyin.com", "douyin.com"],
        ),
    )
    worker = dy.DouyinWorker(source)

    async def run() -> None:
        try:
            payload = await worker.search_content(keyword, limit=5, page=1)
            items = list(payload.get("items") or [])
            assert len(items) >= 1
            first = items[0]
            assert first.get("id") and first.get("title") and str(first.get("url")).startswith(
                "https://www.douyin.com/video/"
            )
            assert isinstance(payload.get("readonly_guard"), dict)
            comments = await worker.get_comments(f"douyin:{first['id']}", limit=5, page=1)
            assert isinstance(comments.get("items"), list)
        finally:
            await worker.close()

    asyncio.run(run())
