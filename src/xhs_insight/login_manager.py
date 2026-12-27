"""数据源扫码登录会话管理：小红书（MCP 图片二维码）与 B站（MCP 登录工具）。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Callable

from .adapters.mcp_client import MCPClient
from .bilibili_login import BilibiliQrLogin
from .config import Settings, SourceConfig
from .weibo_login import WeiboQrLogin, weibo_cookie_file

DEFAULT_QR_TTL_S = {
    "xiaohongshu": 240.0,
    "bilibili": 180.0,
    "weibo": 240.0,
    "zhihu": 300.0,
    "douyin": 300.0,
}


class LoginManagerError(RuntimeError):
    """数据源不支持扫码登录、二维码获取失败或登录会话异常。"""


class LoginManager:
    def __init__(
        self,
        settings: Settings,
        orchestrator: Any,
        *,
        client_factory: Callable[[SourceConfig], MCPClient] | None = None,
        bilibili_qr_factory: Callable[[], BilibiliQrLogin] | None = None,
        weibo_qr_factory: Callable[[], WeiboQrLogin] | None = None,
    ) -> None:
        self.settings = settings
        self.orchestrator = orchestrator
        self.client_factory = client_factory or (
            lambda src: MCPClient(
                src, connect_timeout=12.0, base_dir=self.settings.base_dir
            )
        )
        self.bilibili_qr_factory = bilibili_qr_factory or BilibiliQrLogin
        self.weibo_qr_factory = weibo_qr_factory or WeiboQrLogin
        self._sessions: dict[str, dict[str, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def supports(self, source: SourceConfig) -> bool:
        return source.type == "mcp" and source.platform_name in (
            "xiaohongshu",
            "bilibili",
            "weibo",
            "zhihu",
            "douyin",
        )

    def supported_source_ids(self) -> list[str]:
        return [source.id for source in self.settings.sources if self.supports(source)]

    def _lock(self, source_id: str) -> asyncio.Lock:
        lock = self._locks.get(source_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[source_id] = lock
        return lock

    def _log(self, event: str, **fields: Any) -> None:
        logger = getattr(self.orchestrator, "logger", None)
        if logger is not None:
            try:
                logger.log(event, **fields)
            except Exception:  # noqa: BLE001
                pass

    def _source(self, source_id: str) -> SourceConfig:
        source = self.settings.source(source_id)
        if source is None:
            raise LoginManagerError("数据源不存在")
        if not self.supports(source):
            raise LoginManagerError("该数据源不支持二维码登录")
        return source

    @staticmethod
    def _error_message(exc: BaseException) -> str:
        text = str(exc).strip()
        return text[:300] or type(exc).__name__

    @staticmethod
    def _image_from_blocks(images: list[dict[str, Any]]) -> str | None:
        for image in images or []:
            data = str(image.get("data") or "").strip()
            if not data:
                continue
            if data.startswith("data:"):
                return data
            mime = str(image.get("mime_type") or "image/png")
            return f"data:{mime};base64,{data}"
        return None

    @staticmethod
    def _text_payload(payload: Any) -> str:
        if isinstance(payload, dict):
            for key in ("_text", "text", "message"):
                value = payload.get(key)
                if value:
                    return str(value).strip()
            return ""
        return str(payload or "").strip()

    @staticmethod
    def _payload_dict(payload: Any) -> dict[str, Any]:
        if isinstance(payload, dict):
            return payload
        if isinstance(payload, str):
            try:
                parsed = json.loads(payload)
            except ValueError:
                return {"_text": payload}
            return parsed if isinstance(parsed, dict) else {"_text": payload}
        return {}

    @staticmethod
    def _xhs_logged_in(payload: Any) -> bool:
        if isinstance(payload, dict):
            for key in ("logged_in", "is_logged_in", "isLogin", "is_logged"):
                value = payload.get(key)
                if isinstance(value, bool):
                    return value
            text = str(
                payload.get("_text")
                or payload.get("text")
                or payload.get("message")
                or ""
            )
        else:
            text = str(payload or "")
        lowered = text.lower()
        if any(
            key in text
            for key in ("未登录", "登录失效", "请使用 get_login_qrcode", "login expired", "unauthorized")
        ):
            return False
        return any(key in text for key in ("已登录", "登录成功", "登录正常", "扫码成功", "✅")) or (
            "logged in" in lowered
        )

    def _reset_source(self, source_id: str) -> None:
        try:
            self.orchestrator.reset_source(source_id)
        except Exception:  # noqa: BLE001
            pass
        clear_cache = getattr(self.orchestrator, "clear_health_probe_cache", None)
        if callable(clear_cache):
            try:
                clear_cache(source_id)
            except Exception:  # noqa: BLE001
                pass

    async def _close_session(self, source_id: str) -> None:
        session = self._sessions.pop(source_id, None)
        if not session:
            return
        client = session.get("client")
        if client is not None:
            closer = getattr(client, "close", None) or getattr(client, "aclose", None)
            if callable(closer):
                try:
                    await closer()
                except Exception:  # noqa: BLE001
                    pass

    async def close_all(self) -> None:
        for source_id in list(self._sessions):
            await self._close_session(source_id)

    def _bilibili_credential_path(self, source: SourceConfig) -> Path:
        for token in source.command or []:
            text = str(token)
            if not text.lower().endswith(".py"):
                continue
            path = Path(text)
            if not path.is_absolute():
                path = (self.settings.base_dir / path).resolve()
            return path.parent / "bili_credential.json"
        return (
            self.settings.base_dir / "tools" / "bilibili-mcp" / "bili_credential.json"
        ).resolve()

    def _save_bilibili_credential(self, path: Path, cookies: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "sessdata": str(cookies.get("sessdata") or ""),
            "bili_jct": str(cookies.get("bili_jct") or ""),
            "buvid3": str(cookies.get("buvid3") or ""),
            "dedeuserid": str(cookies.get("dedeuserid") or ""),
        }
        temp_path = path.with_name(f"{path.name}.tmp")
        temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temp_path.replace(path)

    async def create_qr(self, source_id: str) -> dict[str, Any]:
        source = self._source(source_id)
        async with self._lock(source_id):
            await self._close_session(source_id)
            if source.platform_name == "bilibili":
                try:
                    return await self._create_bilibili_qr(source)
                except LoginManagerError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    message = self._error_message(exc)
                    self._log(
                        "qr_login_failed",
                        source_id=source_id,
                        stage="create",
                        error=message[:200],
                    )
                    raise LoginManagerError(f"获取登录二维码失败：{message}") from exc
            if source.platform_name == "weibo":
                try:
                    return await self._create_weibo_qr(source)
                except LoginManagerError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    message = self._error_message(exc)
                    self._log(
                        "qr_login_failed",
                        source_id=source_id,
                        stage="create",
                        error=message[:200],
                    )
                    raise LoginManagerError(f"获取登录二维码失败：{message}") from exc
            if source.platform_name in ("zhihu", "douyin"):
                try:
                    return await self._create_browser_login(source)
                except LoginManagerError as exc:
                    message = str(exc)
                    if not message.startswith("打开登录窗口失败"):
                        raise LoginManagerError(f"打开登录窗口失败：{message}") from exc
                    raise
                except Exception as exc:  # noqa: BLE001
                    message = self._error_message(exc)
                    self._log(
                        "qr_login_failed",
                        source_id=source_id,
                        stage="create",
                        error=message[:200],
                    )
                    raise LoginManagerError(f"打开登录窗口失败：{message}") from exc
            client = self.client_factory(source)
            try:
                await client.connect()
                return await self._create_xhs_qr(source, client)
            except LoginManagerError:
                await client.close()
                raise
            except Exception as exc:  # noqa: BLE001
                await client.close()
                message = self._error_message(exc)
                self._log("qr_login_failed", source_id=source_id, stage="create", error=message[:200])
                raise LoginManagerError(f"获取登录二维码失败：{message}") from exc

    async def _create_xhs_qr(self, source: SourceConfig, client: MCPClient) -> dict[str, Any]:
        if "get_login_qrcode" not in client.tool_names:
            raise LoginManagerError("小红书 MCP 未提供 get_login_qrcode 工具，请确认服务版本")
        # 小红书 MCP 冷启动/浏览器加载可能耗时 20 秒以上，且可能排在登录检查之后
        qr_timeout = max(60.0, min(float(source.timeout_s or 60.0), 90.0))
        payload, images = await client.call_tool_result("get_login_qrcode", {}, qr_timeout)
        text = self._text_payload(payload)
        image = self._image_from_blocks(images)
        if not image and text and "未登录" not in text and (
            "已登录" in text or "已处于登录状态" in text or "处于登录状态" in text
        ):
            # 小红书工具在已登录时不会生成新二维码，而是返回“你当前已处于登录状态”
            await client.close()
            self._reset_source(source.id)
            return {
                "source_id": source.id,
                "platform": source.platform_name,
                "status": "already_logged_in",
                "logged_in": True,
                "message": text or "小红书已登录，无需重复扫码",
            }
        if not image:
            raise LoginManagerError(
                f"登录工具未返回二维码图片：{text}" if text else "登录工具未返回二维码图片"
            )
        message = text or "请使用小红书 App 扫码登录"
        ttl_s = DEFAULT_QR_TTL_S["xiaohongshu"]
        self._sessions[source.id] = {
            "source": source,
            "platform": "xiaohongshu",
            "client": client,
            "created_at": time.monotonic(),
            "ttl_s": ttl_s,
            "message": message,
        }
        self._log("qr_login_started", source_id=source.id, platform="xiaohongshu")
        return {
            "source_id": source.id,
            "platform": "xiaohongshu",
            "status": "qrcode_ready",
            "image": image,
            "message": message,
            "expires_in_s": int(ttl_s),
        }

    async def _create_bilibili_qr(self, source: SourceConfig) -> dict[str, Any]:
        qr_client = self.bilibili_qr_factory()
        try:
            started = await qr_client.start()
        except Exception:
            try:
                await qr_client.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        image = str(started.get("image") or "").strip()
        if not image:
            await qr_client.close()
            raise LoginManagerError("B站登录接口未返回二维码图片")
        message = "请使用哔哩哔哩 App 扫码登录（180秒内有效）"
        ttl_s = DEFAULT_QR_TTL_S["bilibili"]
        self._sessions[source.id] = {
            "source": source,
            "platform": "bilibili",
            "client": qr_client,
            "qr_key": str(started.get("qrcode_key") or ""),
            "created_at": time.monotonic(),
            "ttl_s": ttl_s,
            "message": message,
        }
        self._log("qr_login_started", source_id=source.id, platform="bilibili")
        return {
            "source_id": source.id,
            "platform": "bilibili",
            "status": "qrcode_ready",
            "image": image,
            "message": message,
            "expires_in_s": int(ttl_s),
        }

    async def _create_weibo_qr(self, source: SourceConfig) -> dict[str, Any]:
        qr_client = self.weibo_qr_factory()
        try:
            started = await qr_client.start()
        except Exception:
            try:
                await qr_client.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        image = str(started.get("image") or "").strip()
        if not image:
            await qr_client.close()
            raise LoginManagerError("微博登录接口未返回二维码图片")
        message = "请使用微博 App 扫码登录（240秒内有效）"
        ttl_s = DEFAULT_QR_TTL_S["weibo"]
        self._sessions[source.id] = {
            "source": source,
            "platform": "weibo",
            "client": qr_client,
            "qr_key": str(started.get("qrid") or ""),
            "created_at": time.monotonic(),
            "ttl_s": ttl_s,
            "message": message,
        }
        self._log("qr_login_started", source_id=source.id, platform="weibo")
        return {
            "source_id": source.id,
            "platform": "weibo",
            "status": "qrcode_ready",
            "image": image,
            "message": message,
            "expires_in_s": int(ttl_s),
        }

    @staticmethod
    def _payload_error(data: dict[str, Any]) -> str:
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or "").strip()
        if isinstance(err, str):
            return err.strip()
        return ""

    async def _create_browser_login(self, source: SourceConfig) -> dict[str, Any]:
        client = self.client_factory(source)
        try:
            await client.connect()
        except Exception:
            await client.close()
            raise
        try:
            if "login_start" not in client.tool_names:
                raise LoginManagerError("登录 worker 未提供 login_start 工具")
            timeout_s = max(20.0, min(float(source.timeout_s or 60.0), 90.0))
            payload, _images = await client.call_tool_result("login_start", {}, timeout_s)
            data = self._payload_dict(payload)
            error_message = self._payload_error(data)
            if error_message:
                raise LoginManagerError(error_message)
            status = str(data.get("status") or "").strip()
            message = str(data.get("message") or "").strip()
            if status == "already_logged_in":
                await client.close()
                self._reset_source(source.id)
                return {
                    "source_id": source.id,
                    "platform": source.platform_name,
                    "status": "already_logged_in",
                    "logged_in": True,
                    "message": message or "已登录，无需重复登录",
                }
            if status == "error":
                raise LoginManagerError(message or "打开登录窗口失败")
            ttl_s = float(
                (source.browser.login_ttl_s if source.browser else None)
                or DEFAULT_QR_TTL_S.get(source.platform_name, 300.0)
            )
            mode = str(data.get("mode") or "browser_window").strip() or "browser_window"
            image = str(data.get("image") or "").strip()
            if image and not image.startswith("data:image/"):
                image = ""
            if not image and mode == "web_qr":
                mode = "browser_window"
            default_message = (
                "请在页面内使用对应 App 扫码登录"
                if mode == "web_qr"
                else "已打开浏览器登录窗口，请在窗口内扫码或确认登录"
            )
            self._sessions[source.id] = {
                "source": source,
                "platform": source.platform_name,
                "mode": mode,
                "client": client,
                "created_at": time.monotonic(),
                "ttl_s": ttl_s,
                "message": message,
            }
            self._log(
                "qr_login_started",
                source_id=source.id,
                platform=source.platform_name,
                mode=mode,
            )
            return {
                "source_id": source.id,
                "platform": source.platform_name,
                "status": "qrcode_ready",
                "mode": mode,
                "image": image,
                "message": message or default_message,
                "expires_in_s": int(ttl_s),
            }
        except Exception:
            await self._close_session(source.id)
            closer = getattr(client, "close", None) or getattr(client, "aclose", None)
            if callable(closer):
                try:
                    await closer()
                except Exception:  # noqa: BLE001
                    pass
            raise

    async def _check_browser_login(
        self,
        source: SourceConfig,
        session: dict[str, Any],
    ) -> dict[str, Any]:
        client: MCPClient = session["client"]
        payload, _images = await client.call_tool_result("login_status", {}, 25.0)
        data = self._payload_dict(payload)
        error_message = self._payload_error(data)
        if error_message:
            await self._close_session(source.id)
            return {
                "source_id": source.id,
                "status": "error",
                "logged_in": False,
                "message": error_message,
            }
        status = str(data.get("status") or "pending").strip()
        message = str(data.get("message") or "").strip()
        if status == "ok" or bool(data.get("logged_in")):
            await self._close_session(source.id)
            self._reset_source(source.id)
            self._log(
                "qr_login_success",
                source_id=source.id,
                platform=source.platform_name,
                mode="browser_window",
            )
            return {
                "source_id": source.id,
                "status": "ok",
                "logged_in": True,
                "message": message or "登录成功，登录状态已刷新",
            }
        if status == "expired":
            await self._close_session(source.id)
            return {
                "source_id": source.id,
                "status": "expired",
                "logged_in": False,
                "message": message or "登录会话已过期，请重新打开登录窗口",
            }
        if status == "error":
            await self._close_session(source.id)
            return {
                "source_id": source.id,
                "status": "error",
                "logged_in": False,
                "message": message or "登录状态检查失败",
            }
        return {
            "source_id": source.id,
            "status": "pending",
            "logged_in": False,
            "message": message or "等待在浏览器窗口中完成登录…",
        }

    def _save_weibo_cookies(self, path: Path, records: list[dict[str, Any]]) -> None:
        cleaned: list[dict[str, str]] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            name = str(record.get("name") or "").strip()
            value = str(record.get("value") or "")
            domain = str(record.get("domain") or "").strip()
            path_value = str(record.get("path") or "/").strip() or "/"
            if not name or not value or not domain:
                continue
            cleaned.append(
                {"name": name, "value": value, "domain": domain, "path": path_value}
            )
        if not cleaned:
            raise LoginManagerError("微博登录成功但未返回有效 Cookie，请重试")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f"{path.name}.tmp")
        temp_path.write_text(
            json.dumps({"cookies": cleaned}, ensure_ascii=False),
            encoding="utf-8",
        )
        temp_path.replace(path)

    async def check_qr(self, source_id: str) -> dict[str, Any]:
        source = self._source(source_id)
        async with self._lock(source_id):
            session = self._sessions.get(source_id)
            if not session:
                return {
                    "source_id": source.id,
                    "status": "no_session",
                    "logged_in": False,
                    "message": "没有进行中的登录会话，请先获取二维码",
                }
            if time.monotonic() - float(session.get("created_at") or 0) > float(
                session.get("ttl_s") or 180.0
            ):
                mode = session.get("mode")
                await self._close_session(source_id)
                return {
                    "source_id": source.id,
                    "status": "expired",
                    "logged_in": False,
                    "message": (
                        "登录窗口已过期，请重新打开登录窗口"
                        if mode == "browser_window"
                        else "二维码已过期，请重新获取"
                    ),
                }
            try:
                if session.get("platform") == "bilibili":
                    return await self._check_bilibili(source, session)
                if session.get("platform") == "weibo":
                    return await self._check_weibo(source, session)
                if session.get("platform") in ("zhihu", "douyin"):
                    return await self._check_browser_login(source, session)
                return await self._check_xhs(source, session)
            except Exception as exc:  # noqa: BLE001
                message = self._error_message(exc)
                await self._close_session(source_id)
                self._log("qr_login_failed", source_id=source.id, stage="check", error=message[:200])
                return {
                    "source_id": source.id,
                    "status": "error",
                    "logged_in": False,
                    "message": f"检查登录状态失败：{message}",
                }

    async def _check_xhs(self, source: SourceConfig, session: dict[str, Any]) -> dict[str, Any]:
        client: MCPClient = session["client"]
        payload, _images = await client.call_tool_result("check_login_status", {}, 20.0)
        if self._xhs_logged_in(payload):
            await self._close_session(source.id)
            self._reset_source(source.id)
            self._log("qr_login_success", source_id=source.id, platform="xiaohongshu")
            return {
                "source_id": source.id,
                "status": "ok",
                "logged_in": True,
                "message": "小红书扫码登录成功，登录状态已刷新",
            }
        message = self._text_payload(payload) or "等待扫码并在手机上确认…"
        return {
            "source_id": source.id,
            "status": "pending",
            "logged_in": False,
            "message": message,
        }

    async def _check_bilibili(self, source: SourceConfig, session: dict[str, Any]) -> dict[str, Any]:
        client: BilibiliQrLogin = session["client"]
        result = await client.poll(str(session.get("qr_key") or ""))
        status = str(result.get("status") or "pending")
        message = str(result.get("message") or "").strip()
        if status == "ok":
            cookies = result.get("cookies") or {}
            cred_path = self._bilibili_credential_path(source)
            self._save_bilibili_credential(cred_path, cookies)
            await self._close_session(source.id)
            self._reset_source(source.id)
            self._log("qr_login_success", source_id=source.id, platform="bilibili")
            return {
                "source_id": source.id,
                "status": "ok",
                "logged_in": True,
                "message": message or "B站扫码登录成功，凭证已保存",
            }
        if status == "expired":
            await self._close_session(source.id)
            return {
                "source_id": source.id,
                "status": "expired",
                "logged_in": False,
                "message": message or "二维码已过期，请重新获取",
            }
        return {
            "source_id": source.id,
            "status": "pending",
            "logged_in": False,
            "message": message or "等待扫码并在手机上确认…",
        }

    async def _check_weibo(self, source: SourceConfig, session: dict[str, Any]) -> dict[str, Any]:
        client: WeiboQrLogin = session["client"]
        result = await client.poll(str(session.get("qr_key") or ""))
        status = str(result.get("status") or "pending")
        message = str(result.get("message") or "").strip()
        if status == "ok":
            records = result.get("cookies") or []
            try:
                self._save_weibo_cookies(weibo_cookie_file(), records)
            except LoginManagerError as exc:
                await self._close_session(source.id)
                return {
                    "source_id": source.id,
                    "status": "error",
                    "logged_in": False,
                    "message": str(exc),
                }
            await self._close_session(source.id)
            self._reset_source(source.id)
            self._log("qr_login_success", source_id=source.id, platform="weibo")
            return {
                "source_id": source.id,
                "status": "ok",
                "logged_in": True,
                "message": message or "微博扫码登录成功，登录凭证已保存",
            }
        if status == "expired":
            await self._close_session(source.id)
            return {
                "source_id": source.id,
                "status": "expired",
                "logged_in": False,
                "message": message or "二维码已过期，请重新获取",
            }
        return {
            "source_id": source.id,
            "status": "pending",
            "logged_in": False,
            "message": message or "等待扫码并在手机上确认…",
        }

    async def cancel(self, source_id: str) -> dict[str, Any]:
        source = self._source(source_id)
        async with self._lock(source_id):
            await self._close_session(source_id)
        return {"source_id": source.id, "status": "cancelled"}
