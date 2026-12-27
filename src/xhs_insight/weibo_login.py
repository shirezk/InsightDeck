"""微博网页扫码登录：生成二维码、轮询状态并把登录 Cookie 保存给本机 MCP 包装器复用。

微博访客 Cookie 调搜索接口只有第一页，第二页会 302 到 passport 登录页；
扫码登录后的 Cookie 交给 mcp-server-weibo 的 WeiboCrawler 加载，可继续尝试翻页。
"""

from __future__ import annotations

import base64
import io
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

SIGNIN_URL = "https://passport.weibo.com/sso/signin"
QR_IMAGE_URL = "https://passport.weibo.com/sso/v2/qrcode/image"
QR_CHECK_URL = "https://passport.weibo.com/sso/v2/qrcode/check"
QR_LOGIN_URL = "https://passport.weibo.com/sso/v2/login"
CONFIG_URL = "https://m.weibo.cn/api/config"
DEFAULT_COOKIE_FILE = Path.home() / ".config" / "mcp-server-weibo" / "cookies.json"

DEFAULT_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15",
    "Referer": "https://m.weibo.cn/",
}
PASSPORT_HEADERS = {
    **DEFAULT_HEADERS,
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog&url=https://weibo.com/",
    "X-Requested-With": "XMLHttpRequest",
}


def weibo_cookie_file() -> Path:
    """返回本机微博登录 Cookie 文件路径；可用 XHS_WEIBO_COOKIE_FILE 覆盖。"""
    override = os.environ.get("XHS_WEIBO_COOKIE_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_COOKIE_FILE


class WeiboQrError(RuntimeError):
    """微博扫码登录接口异常或换取会话失败。"""


class WeiboQrLogin:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers=DEFAULT_HEADERS,
            trust_env=False,
            transport=transport,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def start(self) -> dict[str, str]:
        try:
            signin = await self._client.get(
                SIGNIN_URL,
                params={
                    "entry": "miniblog",
                    "source": "miniblog",
                    "url": "https://weibo.com/",
                },
                headers=PASSPORT_HEADERS,
            )
            signin.raise_for_status()
            csrf = self._cookie_value("X-CSRF-TOKEN")
            if csrf:
                self._client.headers["X-CSRF-TOKEN"] = csrf
            image_response = await self._client.get(
                QR_IMAGE_URL,
                params={"entry": "miniblog", "size": "180"},
                headers=PASSPORT_HEADERS,
            )
            image_response.raise_for_status()
            payload = image_response.json()
        except Exception as exc:  # noqa: BLE001
            raise WeiboQrError(f"请求微博登录二维码失败：{exc}") from exc
        if not isinstance(payload, dict) or int(payload.get("retcode") or 0) != 20000000:
            raise WeiboQrError(str((payload or {}).get("msg") or "微博二维码接口返回错误"))
        data = payload.get("data") or {}
        qrid = str(data.get("qrid") or "").strip()
        image_url = str(data.get("image") or "").strip()
        if not qrid:
            raise WeiboQrError("微博二维码接口未返回有效 qrid")
        scan_url = parse_qs(urlparse(image_url).query).get("data", [None])[0]
        if not scan_url:
            scan_url = f"https://passport.weibo.cn/signin/qrcode/scan?qr={qrid}"
        try:
            import qrcode

            image = qrcode.make(scan_url)
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            image_data = base64.b64encode(buffer.getvalue()).decode("ascii")
        except Exception as exc:  # noqa: BLE001
            raise WeiboQrError(f"生成微博二维码图片失败：{exc}") from exc
        return {
            "qrid": qrid,
            "scan_url": scan_url,
            "image": f"data:image/png;base64,{image_data}",
        }

    async def poll(self, qrid: str) -> dict[str, Any]:
        if not qrid:
            raise WeiboQrError("缺少微博登录 qrid")
        try:
            response = await self._client.get(
                QR_CHECK_URL,
                params={
                    "entry": "miniblog",
                    "qrid": qrid,
                    "rid": "",
                    "ver": "20250520",
                },
                headers=PASSPORT_HEADERS,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:  # noqa: BLE001
            raise WeiboQrError(f"轮询微博登录状态失败：{exc}") from exc
        retcode = int((payload or {}).get("retcode") or 0)
        if retcode == 20000000:
            data = (payload or {}).get("data") or {}
            try:
                if data.get("url"):
                    login = await self._client.get(str(data["url"]))
                elif data.get("alt"):
                    login = await self._client.get(
                        QR_LOGIN_URL,
                        params={
                            "entry": "miniblog",
                            "alt": data["alt"],
                            "returntype": "META",
                        },
                        headers=PASSPORT_HEADERS,
                    )
                else:
                    raise WeiboQrError("微博登录确认未返回登录地址")
                login.raise_for_status()
                uid = await self._fetch_session_uid()
            except WeiboQrError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise WeiboQrError(f"换取微博登录会话失败：{exc}") from exc
            if not uid:
                raise WeiboQrError("微博登录确认后未获得有效会话，请重试")
            return {
                "status": "ok",
                "message": "微博扫码登录成功，登录凭证已保存",
                "uid": uid,
                "cookies": self._cookie_records(),
            }
        if retcode == 50114002:
            return {"status": "pending", "message": "已扫码，请在微博 App 上确认登录…"}
        if retcode == 50114004:
            return {"status": "expired", "message": "二维码已过期，请重新获取"}
        if retcode == 50114001:
            return {"status": "pending", "message": "等待使用微博 App 扫码…"}
        message = str((payload or {}).get("msg") or "").strip()
        return {"status": "pending", "message": message or f"微博登录状态：{retcode}"}

    def _cookie_value(self, name: str) -> str | None:
        for cookie in self._client.cookies.jar:
            if cookie.name == name:
                return str(cookie.value)
        return None

    async def _fetch_session_uid(self) -> str:
        response = await self._client.get(CONFIG_URL, headers=DEFAULT_HEADERS)
        response.raise_for_status()
        data = (response.json() or {}).get("data") or {}
        login = bool(data.get("login"))
        uid = str(data.get("uid") or "").strip()
        if not login or not uid:
            return ""
        st = str(data.get("st") or "").strip()
        if st:
            self._client.cookies.set("XSRF-TOKEN", st, domain="m.weibo.cn", path="/")
        return uid

    def _cookie_records(self) -> list[dict[str, str]]:
        records: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for cookie in self._client.cookies.jar:
            name = str(cookie.name or "").strip()
            value = str(cookie.value or "")
            domain = str(cookie.domain or "").strip()
            path = str(cookie.path or "/").strip() or "/"
            if not name or not value or not domain:
                continue
            key = (name, domain, path)
            if key in seen:
                continue
            seen.add(key)
            records.append({"name": name, "value": value, "domain": domain, "path": path})
        return records
