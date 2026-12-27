"""本地浏览器 worker 公共层：Profile 锁、系统浏览器启动、只读守卫与节奏控制。

设计目标：
- 仅在本机运行，使用系统已安装的 Edge/Chrome 持久化用户目录，不下载 Chromium；
- Playwright 采用延迟导入：未安装时给出结构化错误，不影响其他平台与测试；
- 采集阶段仅允许白名单域名与只读请求，登录窗口仅放开登录所需页面。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import html as html_lib
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Literal
from urllib.parse import quote, urlparse

from ..config import BrowserWorkerConfig, SourceConfig

BROWSER_UNAVAILABLE = "BROWSER_UNAVAILABLE"
PROFILE_BUSY = "PROFILE_BUSY"
AUTH_REQUIRED = "AUTH_REQUIRED"
CAPTCHA_REQUIRED = "CAPTCHA_REQUIRED"
RATE_LIMITED = "RATE_LIMITED"
POLICY_BLOCKED = "POLICY_BLOCKED"
EMPTY_RESULT = "EMPTY_RESULT"
TIMEOUT = "TIMEOUT"
SCHEMA_INVALID = "SCHEMA_INVALID"

_READONLY_METHODS = {"GET", "HEAD", "OPTIONS"}


class BrowserWorkerError(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message or code
        super().__init__(f"{code}: {self.message}" if message else code)


def error_payload(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def error_payload_json(error: BrowserWorkerError) -> str:
    return json.dumps(error_payload(error.code, error.message), ensure_ascii=False)


def app_base_dir() -> Path:
    env = (os.environ.get("XHS_BASE_DIR") or os.environ.get("XHS_HOME") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd().resolve()


def resolve_profile_dir(
    source: SourceConfig,
    platform: str,
    *,
    base_dir: Path | None = None,
) -> Path:
    browser = source.browser or BrowserWorkerConfig()
    raw = (browser.profile_dir or "data/browser_profiles").strip()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base_dir or app_base_dir()) / path
    if path.name != platform:
        path = path / platform
    return path.resolve()


def browser_config(source: SourceConfig) -> BrowserWorkerConfig:
    return source.browser or BrowserWorkerConfig()


def host_allowed(url: str, allowed_hosts: list[str]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    for allowed in allowed_hosts:
        rule = str(allowed or "").strip().lower().lstrip(".")
        if not rule:
            continue
        if host == rule or host.endswith("." + rule):
            return True
    return False


def request_decision(
    *,
    method: str,
    url: str,
    resource_type: str,
    allowed_hosts: list[str],
    login_mode: bool = False,
    allow_media: bool = False,
) -> Literal["allow", "block"]:
    """判断一次网络请求是否放行；采集阶段默认只读且阻断媒体资源。"""
    if url.startswith(("data:", "blob:", "about:", "chrome:", "edge:")):
        return "allow"
    method_upper = (method or "GET").upper()
    is_allowed_host = host_allowed(url, allowed_hosts)
    if login_mode:
        # 登录页需要加载 CDN 静态资源；文档导航仅限白名单域名，外域写请求阻断
        if resource_type == "document":
            return "allow" if is_allowed_host else "block"
        if is_allowed_host:
            return "allow"
        if method_upper in _READONLY_METHODS and resource_type in (
            "script",
            "stylesheet",
            "image",
            "font",
            "media",
            "fetch",
            "xhr",
        ):
            return "allow"
        return "block"
    if not is_allowed_host:
        return "block"
    if method_upper not in _READONLY_METHODS:
        return "block"
    if not allow_media and resource_type in (
        "image",
        "media",
        "font",
        "download",
    ):
        return "block"
    return "allow"


_CDP_ALLOWED_EXTERNAL_STATIC = {"script", "stylesheet", "font", "image"}
_CDP_BLOCKED_MEDIA_TYPES = {"media", "download"}


def cdp_request_decision(
    *,
    method: str,
    url: str,
    resource_type: str,
    allowed_hosts: list[str],
) -> Literal["allow", "block"]:
    """CDP 外部浏览器只读守卫决策（仅用于复用本机已登录浏览器）。

    - 白名单域名：只允许 GET/HEAD/OPTIONS，阻断 media/download 避免下载视频；
    - 外域：只允许只读静态资源（script/stylesheet/font/image），阻断外域文档、
      fetch/xhr、媒体与 ping/beacon，以及任何写请求，避免采集过程向第三方发数据。
    """
    if url.startswith(("data:", "blob:", "about:", "chrome:", "edge:")):
        return "allow"
    method_upper = (method or "GET").upper()
    if method_upper not in _READONLY_METHODS:
        return "block"
    resource_type_lower = (resource_type or "").lower()
    if host_allowed(url, allowed_hosts):
        if resource_type_lower in _CDP_BLOCKED_MEDIA_TYPES:
            return "block"
        return "allow"
    if resource_type_lower in _CDP_ALLOWED_EXTERNAL_STATIC:
        return "allow"
    return "block"


_WINDOWS_BROWSER_PATHS: dict[str, tuple[str, ...]] = {
    "msedge": (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
    ),
    "chrome": (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    ),
}
_MAC_BROWSER_PATHS: dict[str, tuple[str, ...]] = {
    "msedge": ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",),
    "chrome": ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",),
}
_POSIX_BROWSER_NAMES: dict[str, tuple[str, ...]] = {
    "msedge": ("microsoft-edge", "microsoft-edge-stable", "msedge"),
    "chrome": ("google-chrome", "google-chrome-stable", "chrome", "chromium", "chromium-browser"),
}


def _browser_candidates(channel: str) -> list[str]:
    if channel == "chromium":
        return []
    channels = ["msedge", "chrome"] if channel == "auto" else [channel]
    return [name for name in channels if name in ("msedge", "chrome")]


def find_system_browser(channel: str = "auto") -> tuple[str, str]:
    """定位本机系统 Edge/Chrome，返回 (可执行文件路径, 浏览器类型)；找不到返回 ("", "")。"""
    for name in _browser_candidates(channel):
        if os.name == "nt":
            for raw_path in _WINDOWS_BROWSER_PATHS.get(name, ()):
                path = os.path.expandvars(raw_path)
                if path and Path(path).is_file():
                    return path, name
            for binary in (f"{name}.exe", name):
                located = shutil.which(binary)
                if located:
                    return located, name
        else:
            for path in _MAC_BROWSER_PATHS.get(name, ()):
                if path and Path(path).is_file():
                    return path, name
            for binary in _POSIX_BROWSER_NAMES.get(name, ()):
                located = shutil.which(binary)
                if located:
                    return located, name
    return "", ""


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cdp_http_json(url: str, timeout: float = 1.0) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", errors="replace"))


def build_cdp_browser_args(executable: str, profile_dir: Path, port: int) -> list[str]:
    """构造外部系统浏览器（headed）的 CDP 启动参数；不使用 --headless，避免验证码页。"""
    return [
        str(executable),
        f"--remote-debugging-port={int(port)}",
        f"--user-data-dir={Path(profile_dir)}",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1366,900",
        "--locale=zh-CN",
        "about:blank",
    ]


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        except Exception:  # noqa: BLE001
            return True
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


class ProfileLock:
    """同一平台 Profile 的进程互斥锁，避免登录窗口与采集上下文同时占用。"""

    def __init__(self, profile_dir: Path, *, stale_after_s: float = 900.0) -> None:
        self.profile_dir = Path(profile_dir)
        self.lock_path = self.profile_dir / ".worker.lock"
        self.stale_after_s = stale_after_s
        self._held = False

    def acquire(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"pid": os.getpid(), "created_at": time.time()},
            ensure_ascii=False,
        )
        for attempt in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if attempt == 0 and self._is_stale():
                    with contextlib.suppress(OSError):
                        self.lock_path.unlink()
                    continue
                raise BrowserWorkerError(
                    PROFILE_BUSY,
                    "该平台的浏览器登录窗口或采集任务正在占用本机 Profile，请先关闭登录窗口或等待任务结束",
                )
            try:
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
            self._held = True
            return
        raise BrowserWorkerError(PROFILE_BUSY, "无法获取浏览器 Profile 锁")

    def _is_stale(self) -> bool:
        try:
            raw = json.loads(self.lock_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            try:
                age = time.time() - self.lock_path.stat().st_mtime
            except OSError:
                return True
            return age > self.stale_after_s
        pid = int(raw.get("pid") or 0)
        created_at = float(raw.get("created_at") or 0)
        if pid and pid != os.getpid() and _pid_alive(pid):
            return False
        if pid == os.getpid():
            return False
        if created_at and time.time() - created_at > self.stale_after_s:
            return True
        return not pid or not _pid_alive(pid)

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        with contextlib.suppress(OSError):
            self.lock_path.unlink()

    def __enter__(self) -> "ProfileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


@dataclass
class BrowserSession:
    profile_dir: Path
    config: BrowserWorkerConfig
    headless: bool = True
    login_mode: bool = False
    launch_mode: str = "persistent"
    _lock: ProfileLock | None = field(default=None, init=False, repr=False)
    _playwright: Any = field(default=None, init=False, repr=False)
    _context: Any = field(default=None, init=False, repr=False)
    _browser: Any = field(default=None, init=False, repr=False)
    _proc: Any = field(default=None, init=False, repr=False)
    _port: int = field(default=0, init=False, repr=False)
    _launch_mode: str = field(default="", init=False, repr=False)
    _browser_channel: str = field(default="", init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _blocked: list[str] = field(default_factory=list, init=False, repr=False)
    _blocked_writes: list[tuple[str, str]] = field(default_factory=list, init=False, repr=False)

    @property
    def active_launch_mode(self) -> str:
        if self._launch_mode:
            return self._launch_mode
        return "cdp" if str(self.launch_mode or "").lower() == "cdp" else "persistent"

    async def start(self) -> "BrowserSession":
        if self._context is not None:
            return self
        mode = "cdp" if str(self.launch_mode or "").lower() == "cdp" else "persistent"
        if mode == "cdp":
            return await self._start_cdp()
        async_playwright = _load_async_playwright()
        self._closed = False
        self._launch_mode = "persistent"

        lock = ProfileLock(self.profile_dir)
        lock.acquire()
        self._lock = lock
        try:
            self._playwright = await async_playwright().start()
            channels = (
                ["msedge", "chrome"]
                if self.config.channel == "auto"
                else [self.config.channel]
            )
            errors: list[str] = []
            for channel in channels:
                try:
                    launch_kwargs: dict[str, Any] = {
                        "user_data_dir": str(self.profile_dir),
                        "headless": self.headless,
                        "locale": "zh-CN",
                        "timezone_id": "Asia/Shanghai",
                        "viewport": {"width": 1366, "height": 900},
                        "accept_downloads": False,
                    }
                    if channel != "chromium":
                        launch_kwargs["channel"] = channel
                    context = await self._playwright.chromium.launch_persistent_context(
                        **launch_kwargs
                    )
                    self._context = context
                    self._browser_channel = channel
                    break
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{channel}: {type(exc).__name__}")
            if self._context is None:
                detail = "；".join(errors) or "未找到可用浏览器"
                raise BrowserWorkerError(
                    BROWSER_UNAVAILABLE,
                    f"未找到可用的系统 Edge/Chrome 浏览器（{detail}）",
                )
            await self._context.route("**/*", self._handle_route)
            return self
        except Exception:
            await self.close()
            raise

    async def _start_cdp(self) -> "BrowserSession":
        """以外部进程启动系统 Edge/Chrome（headed），再通过 CDP 连接复用登录态。"""
        async_playwright = _load_async_playwright()
        executable, channel = find_system_browser(self.config.channel)
        if not executable:
            raise BrowserWorkerError(
                BROWSER_UNAVAILABLE,
                "未找到可用的系统 Edge/Chrome 浏览器（CDP 模式）",
            )
        lock = ProfileLock(self.profile_dir)
        lock.acquire()
        self._lock = lock
        self._closed = False
        self._launch_mode = "cdp"
        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            port = _find_free_port()
            args = build_cdp_browser_args(executable, self.profile_dir, port)
            self._proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._port = port
            await self._wait_cdp_ready(port, self._proc)
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.connect_over_cdp(
                f"http://127.0.0.1:{port}"
            )
            contexts = list(getattr(self._browser, "contexts", None) or [])
            context = contexts[0] if contexts else await self._browser.new_context()
            self._context = context
            self._browser_channel = channel or executable
            await context.route("**/*", self._handle_route)
            return self
        except Exception as exc:
            await self.close()
            if isinstance(exc, BrowserWorkerError):
                raise
            raise BrowserWorkerError(
                BROWSER_UNAVAILABLE,
                f"启动或连接外部系统浏览器 CDP 失败：{type(exc).__name__}",
            ) from exc

    async def _wait_cdp_ready(
        self,
        port: int,
        proc: Any,
        *,
        timeout_s: float = 15.0,
    ) -> None:
        endpoint = f"http://127.0.0.1:{port}/json/version"
        deadline = time.monotonic() + timeout_s
        last_error = ""
        while time.monotonic() < deadline:
            if proc is not None:
                exit_code = proc.poll()
                if exit_code is not None:
                    raise BrowserWorkerError(
                        BROWSER_UNAVAILABLE,
                        f"外部浏览器进程启动后提前退出（code={exit_code}），无法连接 CDP",
                    )
            try:
                version = await asyncio.to_thread(_cdp_http_json, endpoint, 0.8)
                if isinstance(version, dict) and version.get("webSocketDebuggerUrl"):
                    return
            except Exception as exc:  # noqa: BLE001
                last_error = type(exc).__name__
            await asyncio.sleep(0.25)
        raise BrowserWorkerError(
            TIMEOUT,
            f"等待浏览器 CDP 调试端口就绪超时（{last_error or '无响应'}）",
        )

    async def _handle_route(self, route: Any, request: Any) -> None:
        method = str(getattr(request, "method", "GET"))
        url = str(getattr(request, "url", ""))
        resource_type = str(getattr(request, "resource_type", "document"))
        if self.active_launch_mode == "cdp":
            decision = cdp_request_decision(
                method=method,
                url=url,
                resource_type=resource_type,
                allowed_hosts=list(self.config.allowed_hosts or []),
            )
        else:
            decision = request_decision(
                method=method,
                url=url,
                resource_type=resource_type,
                allowed_hosts=list(self.config.allowed_hosts or []),
                login_mode=self.login_mode,
            )
        if decision == "block":
            method_upper = method.upper()
            self._blocked.append(url[:200])
            if method_upper not in _READONLY_METHODS:
                self._blocked_writes.append((method_upper, url[:200]))
            with contextlib.suppress(Exception):
                await route.abort()
            return
        with contextlib.suppress(Exception):
            await route.continue_()

    @property
    def blocked_requests(self) -> list[str]:
        return list(self._blocked)

    def readonly_stats(self) -> dict[str, Any]:
        """返回只读守卫统计（不包含原始 URL，便于 POC 记录且不泄露页面参数）。"""
        return {
            "blocked_requests": len(self._blocked),
            "blocked_writes": len(self._blocked_writes),
            "blocked_write_methods": sorted({method for method, _url in self._blocked_writes}),
        }

    @property
    def browser_channel(self) -> str:
        return self._browser_channel

    async def first_page(self) -> Any:
        if self._context is None:
            raise BrowserWorkerError(BROWSER_UNAVAILABLE, "浏览器上下文未启动")
        pages = list(getattr(self._context, "pages", []) or [])
        if pages:
            return pages[0]
        return await self._context.new_page()

    async def new_page(self) -> Any:
        if self._context is None:
            raise BrowserWorkerError(BROWSER_UNAVAILABLE, "浏览器上下文未启动")
        return await self._context.new_page()

    async def cookies(self) -> list[dict[str, Any]]:
        if self._context is None:
            return []
        try:
            return list(await self._context.cookies())
        except Exception:  # noqa: BLE001
            return []

    async def _stop_cdp_process(self) -> None:
        proc = self._proc
        self._proc = None
        self._port = 0
        if proc is None:
            return
        try:
            if proc.poll() is None:
                with contextlib.suppress(Exception):
                    proc.terminate()
                try:
                    await asyncio.to_thread(proc.wait, 4.0)
                except Exception:  # noqa: BLE001
                    pass
            if proc.poll() is None:
                if os.name == "nt":
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            subprocess.run,
                            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                            capture_output=True,
                            check=False,
                        )
                else:
                    with contextlib.suppress(Exception):
                        proc.kill()
                try:
                    await asyncio.to_thread(proc.wait, 3.0)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        mode = self._launch_mode
        context = self._context
        self._context = None
        browser = self._browser
        self._browser = None
        if mode == "cdp":
            if context is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(context.close(), timeout=3.0)
            if browser is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(browser.close(), timeout=5.0)
            playwright = self._playwright
            self._playwright = None
            if playwright is not None:
                with contextlib.suppress(Exception):
                    await playwright.stop()
            await self._stop_cdp_process()
        else:
            if context is not None:
                with contextlib.suppress(Exception):
                    await context.close()
            playwright = self._playwright
            self._playwright = None
            if playwright is not None:
                with contextlib.suppress(Exception):
                    await playwright.stop()
        lock = self._lock
        self._lock = None
        if lock is not None:
            lock.release()

    async def __aenter__(self) -> "BrowserSession":
        return await self.start()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()


def _load_async_playwright() -> Any:
    try:
        from playwright.async_api import async_playwright
    except Exception as exc:  # noqa: BLE001
        raise BrowserWorkerError(
            BROWSER_UNAVAILABLE,
            "未安装 Playwright，请先安装浏览器依赖（pip install -e .[browser]）",
        ) from exc
    return async_playwright


async def open_browser_session(
    source: SourceConfig,
    platform: str,
    *,
    base_dir: Path | None = None,
    headless: bool | None = None,
    login_mode: bool = False,
    launch_mode: str = "persistent",
) -> BrowserSession:
    cfg = browser_config(source)
    profile_dir = resolve_profile_dir(source, platform, base_dir=base_dir)
    use_headless = (
        bool(headless)
        if headless is not None
        else (cfg.login_headless if login_mode else cfg.headless)
    )
    mode = str(launch_mode or "persistent").lower()
    if mode not in ("persistent", "cdp"):
        raise BrowserWorkerError(SCHEMA_INVALID, f"不支持的浏览器启动模式：{launch_mode}")
    if mode == "cdp":
        # CDP 模式始终启动可见的系统浏览器（headless 容易命中验证码）
        use_headless = False
    # 返回未启动的会话，由调用方通过 `async with session` 触发一次 start()；
    # 避免既在工厂里 start 又在 async with 的 __aenter__ 里重复启动导致 Profile 锁冲突。
    return BrowserSession(
        profile_dir=profile_dir,
        config=cfg,
        headless=use_headless,
        login_mode=login_mode,
        launch_mode=mode,
    )


async def pace(config: BrowserWorkerConfig) -> None:
    delay_ms = max(0, int(config.scroll_delay_ms))
    if delay_ms <= 0:
        await asyncio.sleep(0)
        return
    await asyncio.sleep(delay_ms / 1000.0 + random.uniform(0.0, 0.8))


def page_text(page: Any) -> str:
    """测试与页面解析需要时，调用 Playwright 页面 content 的安全包装。"""
    getter = getattr(page, "content", None)
    if not callable(getter):
        return str(page or "")
    return getter()


_SCRIPT_RE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def visible_text_from_html(html_text: str) -> str:
    """去除脚本/样式/标签后的可见文本，避免 JS 包内关键词误判验证码。"""
    text = _SCRIPT_RE.sub(" ", str(html_text or ""))
    text = html_lib.unescape(_TAG_RE.sub(" ", text))
    return _SPACE_RE.sub(" ", text).strip()


async def capture_qr_from_page(
    page: Any,
    selectors: tuple[str, ...],
    *,
    attempts: int = 4,
    delay_ms: int = 600,
) -> str | None:
    """从登录页截取二维码元素并返回 PNG data URL；找不到时返回 None。"""
    for attempt in range(max(1, attempts)):
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                if not await locator.count():
                    continue
                if not await locator.is_visible():
                    continue
                box = await locator.bounding_box()
                if not box:
                    continue
                width = float(box.get("width") or 0)
                height = float(box.get("height") or 0)
                if width < 60 or height < 60 or width > 600 or height > 600:
                    continue
                raw = await locator.screenshot(type="png", timeout=5000)
                if raw and len(raw) >= 200:
                    encoded = base64.b64encode(bytes(raw)).decode("ascii")
                    return f"data:image/png;base64,{encoded}"
            except Exception:  # noqa: BLE001
                continue
        if attempt < attempts - 1:
            with contextlib.suppress(Exception):
                await page.wait_for_timeout(delay_ms)
    return None


async def click_visible_text_button(page: Any, labels: tuple[str, ...]) -> bool:
    """点击页面中文本匹配的可见按钮（用于打开平台登录弹窗）。"""
    try:
        clicked = await page.evaluate(
            """(labels) => {
                const wanted = new Set(labels);
                let best = null;
                for (const el of Array.from(document.querySelectorAll('button, [role="button"], a, div'))) {
                    const text = (el.innerText || '').trim();
                    if (!wanted.has(text)) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) continue;
                    if (!best || el.tagName === 'BUTTON') best = el;
                }
                if (!best) return false;
                best.click();
                return true;
            }""",
            list(labels),
        )
        return bool(clicked)
    except Exception:  # noqa: BLE001
        return False


def validate_paging(limit: Any, page: Any) -> tuple[int, int]:
    """校验分页参数：limit 限制在 1-50，page 至少为 1；非法时返回结构化错误。"""
    try:
        limit_value = int(limit)
        page_value = int(page)
    except (TypeError, ValueError) as exc:
        raise BrowserWorkerError(SCHEMA_INVALID, "limit 与 page 必须为整数") from exc
    if limit_value <= 0:
        raise BrowserWorkerError(SCHEMA_INVALID, "limit 必须为正整数")
    if page_value <= 0:
        raise BrowserWorkerError(SCHEMA_INVALID, "page 必须为正整数")
    return min(limit_value, 50), page_value


def build_search_url(platform: str, keyword: str) -> str:
    encoded = quote(keyword, safe="")
    if platform == "zhihu":
        return f"https://www.zhihu.com/search?type=content&q={encoded}"
    if platform == "douyin":
        # 实测 CDP 模式需从精选搜索入口进入，页面会重定向到 /search/{kw}?type=video 并渲染结果
        return f"https://www.douyin.com/jingxuan/search/{encoded}?type=video"
    raise BrowserWorkerError(SCHEMA_INVALID, f"不支持的平台：{platform}")
