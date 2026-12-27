"""B站网页扫码登录：生成二维码、轮询状态并把跨域 ticket 换成真实 Cookie。

B站已把扫码登录拆成两步：扫码确认后轮询只返回带 ticket 的跨域确认地址，
需要再访问该地址收集 Set-Cookie，才能拿到 SESSDATA / bili_jct / DedeUserID。
"""

from __future__ import annotations

import base64
import io
import re
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx

GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"
EXCHANGE_URLS = (
    "https://passport.biligame.com/x/passport-login/web/crossDomain",
    "https://passport.bilibili.com/x/passport-login/web/crossDomain",
    "https://passport.biligame.com/crossDomain",
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class BilibiliQrError(RuntimeError):
    """B站扫码登录接口异常或换取 Cookie 失败。"""


class BilibiliQrLogin:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": "https://passport.bilibili.com/",
            },
            transport=transport,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def start(self) -> dict[str, str]:
        try:
            response = await self._client.get(
                GENERATE_URL, params={"source": "main-fe-header"}
            )
            payload = response.json()
        except Exception as exc:  # noqa: BLE001
            raise BilibiliQrError(f"请求 B站二维码接口失败：{exc}") from exc
        if int(payload.get("code") or 0) != 0:
            raise BilibiliQrError(str(payload.get("message") or "B站二维码接口返回错误"))
        data = payload.get("data") or {}
        qr_url = str(data.get("url") or "")
        qr_key = str(data.get("qrcode_key") or "")
        if not qr_url or not qr_key:
            raise BilibiliQrError("B站二维码接口未返回有效二维码")
        try:
            import qrcode

            image = qrcode.make(qr_url)
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            image_data = base64.b64encode(buffer.getvalue()).decode("ascii")
        except Exception as exc:  # noqa: BLE001
            raise BilibiliQrError(f"生成二维码图片失败：{exc}") from exc
        return {
            "url": qr_url,
            "qrcode_key": qr_key,
            "image": f"data:image/png;base64,{image_data}",
        }

    async def poll(self, qr_key: str) -> dict[str, Any]:
        try:
            response = await self._client.get(
                POLL_URL, params={"qrcode_key": qr_key, "source": "main-fe-header"}
            )
            payload = response.json()
        except Exception as exc:  # noqa: BLE001
            raise BilibiliQrError(f"轮询 B站登录状态失败：{exc}") from exc
        if int(payload.get("code") or 0) != 0:
            raise BilibiliQrError(str(payload.get("message") or "B站登录状态接口返回错误"))
        data = payload.get("data") or {}
        code = data.get("code")
        if code == 86101:
            return {"status": "pending", "message": "等待使用哔哩哔哩 App 扫码…"}
        if code == 86090:
            return {"status": "pending", "message": "已扫码，请在手机上确认登录…"}
        if code == 86038:
            return {"status": "expired", "message": "二维码已过期，请重新获取"}
        if code in (0, "0"):
            cookies = await self._exchange(str(data.get("url") or ""))
            return {
                "status": "ok",
                "message": "B站扫码登录成功，凭证已保存",
                "cookies": cookies,
            }
        return {"status": "pending", "message": f"B站登录状态：{code}"}

    @staticmethod
    def _collect_cookies(response: httpx.Response, cookies: dict[str, str]) -> None:
        responses = [*response.history, response]
        for item in responses:
            values: list[str] = []
            try:
                values = list(item.headers.get_list("set-cookie"))
            except Exception:  # noqa: BLE001
                raw = item.headers.get("set-cookie")
                if raw:
                    values = [raw]
            for header in values:
                pair = header.split(";", 1)[0]
                if "=" not in pair:
                    continue
                name, value = pair.split("=", 1)
                name = name.strip()
                value = value.strip()
                if name and value:
                    cookies[name] = value

    async def _exchange(self, success_url: str) -> dict[str, str]:
        if not success_url:
            raise BilibiliQrError("B站登录成功但未返回确认地址")
        parsed = urlparse(success_url)
        params = parse_qs(parsed.query)
        cookies: dict[str, str] = {}
        if "SESSDATA" in params:
            for key in ("SESSDATA", "bili_jct", "DedeUserID", "buvid3", "buvid4"):
                if key in params and params[key]:
                    cookies[key] = params[key][0]
        elif "ticket" in params:
            ticket = params["ticket"][0]
            gourl = params.get("gourl", ["https://www.bilibili.com"])[0]
            for base in EXCHANGE_URLS:
                url = (
                    f"{base}?ticket={quote(ticket, safe='')}"
                    f"&gourl={quote(gourl, safe='')}"
                )
                try:
                    response = await self._client.get(url)
                except Exception:  # noqa: BLE001
                    continue
                self._collect_cookies(response, cookies)
                for link in re.findall(r"https?://[^\"'\s<>]+", response.text or ""):
                    link = link.replace("\\u0026", "&").replace("&amp;", "&")
                    if "sso" not in link.lower() or not any(
                        host in link.lower() for host in ("bilibili", "biligame")
                    ):
                        continue
                    try:
                        sso_response = await self._client.get(link)
                        self._collect_cookies(sso_response, cookies)
                    except Exception:  # noqa: BLE001
                        pass
                if "SESSDATA" in cookies:
                    break
        else:
            raise BilibiliQrError("无法识别的 B站登录确认地址")

        sessdata = cookies.get("SESSDATA") or ""
        bili_jct = cookies.get("bili_jct") or ""
        dedeuserid = cookies.get("DedeUserID") or cookies.get("dedeuserid") or ""
        buvid3 = cookies.get("buvid3") or ""
        if not sessdata or not dedeuserid:
            raise BilibiliQrError("B站登录成功但未换取到完整 Cookie，请重试")
        if not buvid3:
            buvid3 = await self._fetch_buvid3()
        return {
            "sessdata": sessdata,
            "bili_jct": bili_jct,
            "buvid3": buvid3,
            "dedeuserid": dedeuserid,
        }

    async def _fetch_buvid3(self) -> str:
        try:
            response = await self._client.get(SPI_URL)
            payload = response.json()
            data = payload.get("data") or {}
            return str(data.get("b_3") or "")
        except Exception:  # noqa: BLE001
            return ""
