"""MCP 客户端封装：stdio / Streamable HTTP、超时、白名单与错误映射（F-04）。

MCP Python SDK 基于 anyio，其取消作用域必须在进入时的同一个 asyncio 任务里退出，
因此这里把连接与会话放在一个专用后台任务中，调用方通过队列提交请求并等待 Future；
外部超时只放弃等待，不会跨任务取消 anyio 作用域。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from contextlib import AsyncExitStack, suppress
from typing import Any
from urllib.parse import urlparse

from ..config import SourceConfig
from ..resilience.errors import AdapterError, ErrorType, classify_exception
from .parse_utils import payload_error_text

ESSENTIAL_ENV_KEYS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "APPDATA",
    "LOCALAPPDATA",
    "PATHEXT",
    "COMSPEC",
)


def _is_loopback_url(url: str) -> bool:
    """本机 MCP 服务不应被系统代理接管，否则 127.0.0.1 请求会被转发到代理端口。"""
    host = (urlparse(url).hostname or "").strip().lower()
    return host in ("localhost", "::1") or host.startswith("127.")


def _unwrap_exception(exc: BaseException) -> BaseException:
    current: BaseException = exc
    guard = 0
    while guard < 5 and hasattr(current, "exceptions"):
        children = getattr(current, "exceptions", None)
        if not children:
            break
        child = next(
            (c for c in children if not isinstance(c, asyncio.CancelledError)),
            children[0],
        )
        if isinstance(child, BaseException):
            current = child
        guard += 1
    return current


class MCPClient:
    def __init__(
        self,
        cfg: SourceConfig,
        connect_timeout: float = 10.0,
        base_dir: Any = None,
    ) -> None:
        self.cfg = cfg
        self.connect_timeout = connect_timeout
        self.base_dir = base_dir
        self.tool_names: list[str] = []
        self.tools: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._queue: asyncio.Queue | None = None
        self._worker: asyncio.Task | None = None
        self._pending: set[asyncio.Future] = set()
        self._closing = False
        self.session_generation = 0

    # ---------- connection ----------

    def _build_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        for key in ESSENTIAL_ENV_KEYS:
            value = os.environ.get(key)
            if value is not None:
                env[key] = value
        for key in ("XHS_HOME", "XHS_BASE_DIR"):
            value = os.environ.get(key)
            if value:
                env[key] = value
        for key, value in (self.cfg.env or {}).items():
            if value:
                env[key] = str(value)
        if self.base_dir:
            env["XHS_BASE_DIR"] = str(self.base_dir)
        return env

    def _load_tools(self, tools_result: Any) -> None:
        self.tools.clear()
        self.tool_names = []
        tools = getattr(tools_result, "tools", None) or []
        for tool in tools:
            name = getattr(tool, "name", None)
            if not name:
                continue
            schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None)
            if schema is None:
                props: list[str] = []
            elif hasattr(schema, "model_dump"):
                dumped = schema.model_dump()
                props = (
                    list((dumped.get("properties") or {}).keys())
                    if isinstance(dumped, dict)
                    else []
                )
            elif isinstance(schema, dict):
                props = list((schema.get("properties") or {}).keys())
            else:
                props = []
            self.tool_names.append(name)
            self.tools[name] = {"name": name, "properties": props}

    @staticmethod
    def _map_connect_error(exc: BaseException) -> ErrorType:
        if isinstance(exc, AdapterError):
            return exc.error_type
        name = type(exc).__name__
        text = str(exc)
        lowered = text.lower()
        if (
            "Connect" in name
            or "Connection" in name
            or "refused" in lowered
            or "connection" in lowered
            or isinstance(exc, (ConnectionError, OSError))
        ):
            return ErrorType.NETWORK_ERROR
        if "Timeout" in name or isinstance(exc, TimeoutError):
            return ErrorType.TIMEOUT
        if any(k in lowered for k in ("captcha", "验证码", "人机校验", "滑块")):
            return ErrorType.CAPTCHA_REQUIRED
        if any(k in lowered for k in ("未登录", "登录失效", "unauthorized", "401")):
            return ErrorType.AUTH_REQUIRED
        return classify_exception(exc).error_type

    @staticmethod
    def _frozen_worker_args(raw_command: list[str]) -> list[str]:
        """打包版把内置 MCP 模块命令映射为 mcp-serve 子命令。"""
        joined = " ".join(str(item) for item in raw_command).lower()
        for key in ("bilibili", "weibo", "zhihu", "douyin"):
            if key in joined:
                return ["mcp-serve", key]
        return list(raw_command[1:])

    async def _session_worker(self, ready: asyncio.Future) -> None:
        """在专用任务内进入/退出 MCP 会话，避免 anyio 取消作用域跨任务。"""
        stack = AsyncExitStack()
        try:
            import mcp  # noqa: F401
            from mcp import ClientSession

            transport = self.cfg.transport or ("http" if self.cfg.url else "stdio")
            if transport == "http":
                if not self.cfg.url:
                    raise AdapterError(
                        f"数据源 {self.cfg.id} 缺少 url 配置", ErrorType.SCHEMA_INVALID
                    )
                from mcp.client.streamable_http import streamable_http_client

                http_client = None
                if _is_loopback_url(self.cfg.url):
                    try:
                        import httpx2

                        # 与 MCP SDK 默认超时保持一致：长连接/浏览器类工具可能耗时数十秒
                        http_client = httpx2.AsyncClient(
                            trust_env=False, timeout=httpx2.Timeout(30.0, read=300.0)
                        )
                        await stack.enter_async_context(http_client)
                    except ImportError:  # pragma: no cover - 依赖随 mcp SDK 安装
                        http_client = None
                streams = await stack.enter_async_context(
                    streamable_http_client(self.cfg.url, http_client=http_client)
                )
                # MCP SDK v1 返回 (read, write, get_session_id)，v2 返回 (read, write)
                if isinstance(streams, tuple) and len(streams) >= 2:
                    read, write = streams[0], streams[1]
                else:  # pragma: no cover - 防御性分支
                    read = getattr(streams, "read_stream")
                    write = getattr(streams, "write_stream")
            else:
                if not self.cfg.command:
                    raise AdapterError(
                        f"数据源 {self.cfg.id} 缺少 command 配置", ErrorType.SCHEMA_INVALID
                    )
                from mcp import StdioServerParameters
                from mcp.client.stdio import stdio_client

                raw_command = list(self.cfg.command)
                if raw_command[0] in ("python", "python.exe", "{python}"):
                    if getattr(sys, "frozen", False):
                        # 打包版没有独立 Python 解释器：复用主程序内置的 mcp-serve 子命令
                        args = self._frozen_worker_args(raw_command)
                        resolved = sys.executable
                    else:
                        resolved = sys.executable
                        args = raw_command[1:]
                else:
                    resolved = shutil.which(raw_command[0]) or raw_command[0]
                    args = raw_command[1:]
                params = StdioServerParameters(
                    command=resolved,
                    args=args,
                    env=self._build_env(),
                )
                read, write = await stack.enter_async_context(stdio_client(params))

            session = await stack.enter_async_context(
                ClientSession(read, write, read_timeout_seconds=120.0)
            )
            await session.initialize()
            tools_result = await session.list_tools()
            self._load_tools(tools_result)
            if not ready.done():
                ready.set_result(True)

            queue = self._queue
            assert queue is not None
            while True:
                request = await queue.get()
                if request is None:
                    break
                name, arguments, future = request
                if isinstance(future, asyncio.Future) and future.done():
                    continue
                try:
                    result = await session.call_tool(name, arguments=arguments)
                    if not future.done():
                        future.set_result(result)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if not future.done():
                        future.set_exception(exc)
        except asyncio.CancelledError as exc:
            # 连接阶段被取消：HTTP 传输按网络错误处理，stdio 子进程按 MCP 进程异常处理
            transport = self.cfg.transport or ("http" if self.cfg.url else "stdio")
            if not ready.done():
                if transport == "http":
                    ready.set_exception(
                        AdapterError(
                            f"无法连接 MCP 服务 {self.cfg.url}（连接失败或中断）",
                            ErrorType.NETWORK_ERROR,
                        )
                    )
                else:
                    ready.set_exception(
                        AdapterError("MCP 子进程连接被中断", ErrorType.MCP_CRASH)
                    )
            raise
        except BaseException as exc:  # noqa: BLE001 - 包含 ExceptionGroup
            if not ready.done():
                ready.set_exception(exc)
        finally:
            pending, self._pending = self._pending, set()
            for future in pending:
                if not future.done():
                    future.set_exception(
                        AdapterError("MCP 连接已关闭或断开", ErrorType.MCP_CRASH)
                    )
            with suppress(Exception, asyncio.CancelledError):
                await stack.aclose()

    async def _stop_worker(self) -> None:
        worker, self._worker = self._worker, None
        queue, self._queue = self._queue, None
        if worker is None:
            return
        if not worker.done():
            if queue is not None:
                with suppress(Exception):
                    queue.put_nowait(None)
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout=2.0)
            except asyncio.TimeoutError:
                worker.cancel()
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    if not worker.done():
                        worker.cancel()
                    raise
                # 工作线程自身被取消，继续走清理
            except Exception:
                pass
        if not worker.done():
            worker.cancel()
        try:
            await asyncio.gather(worker, return_exceptions=True)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    async def connect(self) -> None:
        async with self._lock:
            if self._worker is not None and not self._worker.done():
                return
            if self.cfg.type == "mcp" and self.cfg.transport not in ("stdio", "http", None):
                raise AdapterError(
                    f"不支持的 MCP 传输方式：{self.cfg.transport}", ErrorType.SCHEMA_INVALID
                )
            try:
                import mcp  # noqa: F401
            except ImportError as exc:  # pragma: no cover - 依赖缺失路径
                raise AdapterError(
                    "未安装 mcp Python SDK，请执行 pip install \"xhs-insight[mcp]\"",
                    ErrorType.NETWORK_ERROR,
                ) from exc

            loop = asyncio.get_running_loop()
            ready: asyncio.Future = loop.create_future()
            self._queue = asyncio.Queue()
            self._closing = False
            self._worker = asyncio.create_task(self._session_worker(ready))
            try:
                await asyncio.wait_for(asyncio.shield(ready), timeout=self.connect_timeout + 2.0)
                self.session_generation += 1
            except asyncio.TimeoutError as exc:
                await self._stop_worker()
                raise AdapterError(
                    f"MCP 连接超时（{self.connect_timeout + 2.0:.0f}s）", ErrorType.TIMEOUT
                ) from exc
            except asyncio.CancelledError as exc:
                await self._stop_worker()
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                raise AdapterError("MCP 连接被取消或中断", ErrorType.MCP_CRASH) from exc
            except BaseException as exc:  # noqa: BLE001
                root = _unwrap_exception(exc)
                await self._stop_worker()
                if isinstance(root, AdapterError):
                    raise root from exc
                error_type = self._map_connect_error(root)
                raise AdapterError(str(root)[:300], error_type) from exc

    async def close(self) -> None:
        async with self._lock:
            self._closing = True
            await self._stop_worker()

    # ---------- tool calls ----------

    def tool_properties(self, tool_name: str) -> list[str]:
        info = self.tools.get(tool_name)
        return list(info.get("properties") or []) if info else []

    def pick_param(self, tool_name: str, candidates: list[str], default: str) -> str:
        properties = self.tool_properties(tool_name)
        for candidate in candidates:
            if candidate in properties:
                return candidate
        return default

    @staticmethod
    def _content_text(result: Any) -> str:
        pieces: list[str] = []
        for item in getattr(result, "content", None) or []:
            text = getattr(item, "text", None)
            if text:
                pieces.append(text)
            elif isinstance(item, dict) and item.get("text"):
                pieces.append(str(item["text"]))
        return "\n".join(pieces).strip()

    @staticmethod
    def _unwrap_result_payload(payload: Any) -> Any:
        """MCP SDK v2 MCPServer 会把返回的字符串/标量包成 {"result": "..."}，这里统一解包。"""
        if isinstance(payload, dict) and set(payload.keys()) == {"result"}:
            inner = payload["result"]
            if isinstance(inner, str):
                try:
                    return json.loads(inner)
                except ValueError:
                    return {"_text": inner}
            return inner
        return payload

    def _extract_payload(self, result: Any) -> Any:
        structured = getattr(result, "structuredContent", None)
        if structured is None:
            structured = getattr(result, "structured_content", None)
        if isinstance(structured, (dict, list)):
            return self._unwrap_result_payload(structured)
        if structured is not None and hasattr(structured, "model_dump"):
            return self._unwrap_result_payload(structured.model_dump())
        text = self._content_text(result)
        if not text:
            return {}
        try:
            return self._unwrap_result_payload(json.loads(text))
        except ValueError:
            return {"_text": text}

    async def _call_tool_result(
        self, name: str, arguments: dict[str, Any], timeout_s: float
    ) -> Any:
        if self._worker is None or self._worker.done():
            await self.connect()
        queue = self._queue
        if queue is None:
            raise AdapterError("MCP 会话不可用", ErrorType.MCP_CRASH)
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending.add(future)
        try:
            await queue.put((name, arguments, future))
            try:
                result = await asyncio.wait_for(
                    asyncio.shield(future), timeout=max(0.1, timeout_s)
                )
            except asyncio.TimeoutError as exc:
                raise AdapterError(
                    f"工具 {name} 调用超时（{timeout_s:.0f}s）", ErrorType.TIMEOUT
                ) from exc
        except AdapterError:
            raise
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001
            root = _unwrap_exception(exc)
            if isinstance(root, AdapterError):
                raise root from exc
            classified = classify_exception(root)
            raise AdapterError(str(classified.detail or root)[:300], classified.error_type) from exc
        finally:
            self._pending.discard(future)
            future.cancel()
        return result

    def _handle_tool_result(self, name: str, result: Any) -> Any:
        is_error = bool(getattr(result, "isError", False) or getattr(result, "is_error", False))
        payload = self._extract_payload(result)
        if is_error:
            text = self._content_text(result) or payload_error_text(payload) or f"工具 {name} 返回错误"
            raise AdapterError(text[:300], self._classify_text(text))
        payload_error = payload_error_text(payload)
        if (
            payload_error
            and isinstance(payload, dict)
            and "logged_in" in payload
            and not any(key in payload for key in ("error", "error_message", "err_msg"))
        ):
            # 登录态查询等正常载荷也会带 detail/message（如“已登录…”），不能当成错误
            payload_error = ""
        if payload_error:
            error_type = self._classify_payload_error(payload)
            if error_type is not None:
                raise AdapterError(payload_error[:300], error_type)
            lowered = payload_error.lower()
            if any(k in lowered for k in ("captcha", "验证码", "人机", "滑块")):
                raise AdapterError(payload_error[:300], ErrorType.CAPTCHA_REQUIRED)
            if any(k in lowered for k in ("未登录", "登录", "login", "unauthor", "401")):
                raise AdapterError(payload_error[:300], ErrorType.AUTH_REQUIRED)
            if any(k in lowered for k in ("限额", "额度", "quota", "余额", "balance")):
                raise AdapterError(payload_error[:300], ErrorType.QUOTA_EXCEEDED)
            if any(k in lowered for k in ("限流", "rate", "429", "频繁")):
                raise AdapterError(payload_error[:300], ErrorType.RATE_LIMITED)
        return payload

    @staticmethod
    def _classify_payload_error(payload: Any) -> ErrorType | None:
        """识别 worker 返回的结构化 error.code，映射到既有错误类型。"""
        if not isinstance(payload, dict):
            return None
        err = payload.get("error")
        code = ""
        if isinstance(err, dict):
            code = str(err.get("code") or "")
        elif isinstance(err, str):
            code = err
        if not code:
            code = str(payload.get("error_code") or "")
        code = code.strip().upper()
        mapping = {
            "AUTH_REQUIRED": ErrorType.AUTH_REQUIRED,
            "CAPTCHA_REQUIRED": ErrorType.CAPTCHA_REQUIRED,
            "RATE_LIMITED": ErrorType.RATE_LIMITED,
            "POLICY_BLOCKED": ErrorType.POLICY_BLOCKED,
            "EMPTY_RESULT": ErrorType.EMPTY_RESULT,
            "TIMEOUT": ErrorType.TIMEOUT,
            "NETWORK_ERROR": ErrorType.NETWORK_ERROR,
            "QUOTA_EXCEEDED": ErrorType.QUOTA_EXCEEDED,
            "SCHEMA_INVALID": ErrorType.SCHEMA_INVALID,
            "BROWSER_UNAVAILABLE": ErrorType.SCHEMA_INVALID,
            "PROFILE_BUSY": ErrorType.NETWORK_ERROR,
        }
        return mapping.get(code)

    @staticmethod
    def _extract_images(result: Any) -> list[dict[str, str]]:
        images: list[dict[str, str]] = []
        for item in getattr(result, "content", None) or []:
            if isinstance(item, dict):
                item_type = item.get("type")
                mime = item.get("mimeType") or item.get("mime_type")
                data = item.get("data")
            else:
                item_type = getattr(item, "type", None)
                mime = getattr(item, "mimeType", None) or getattr(item, "mime_type", None)
                data = getattr(item, "data", None)
            if item_type == "image" and data:
                images.append({"mime_type": str(mime or "image/png"), "data": str(data)})
        return images

    async def call_tool(self, name: str, arguments: dict[str, Any], timeout_s: float) -> Any:
        result = await self._call_tool_result(name, arguments, timeout_s)
        return self._handle_tool_result(name, result)

    async def call_tool_result(
        self, name: str, arguments: dict[str, Any], timeout_s: float
    ) -> tuple[Any, list[dict[str, str]]]:
        """返回解析后的 payload 与图片块，不做业务 message 字段的启发式错误分类。

        适用于登录二维码 / 登录状态检查等正常响应里也带 message 的工具。
        """
        result = await self._call_tool_result(name, arguments, timeout_s)
        payload = self._extract_payload(result)
        is_error = bool(getattr(result, "isError", False) or getattr(result, "is_error", False))
        if is_error:
            text = self._content_text(result) or payload_error_text(payload) or f"工具 {name} 返回错误"
            raise AdapterError(text[:300], self._classify_text(text))
        return payload, self._extract_images(result)

    async def call_tool_with_images(
        self, name: str, arguments: dict[str, Any], timeout_s: float
    ) -> tuple[Any, list[dict[str, str]]]:
        """调用工具并同时返回图片内容块（如登录二维码）。"""
        return await self.call_tool_result(name, arguments, timeout_s)

    @staticmethod
    def _classify_text(text: str) -> ErrorType:
        lowered = text.lower()
        if any(k in lowered for k in ("captcha", "验证码", "人机校验", "滑块")):
            return ErrorType.CAPTCHA_REQUIRED
        if any(k in lowered for k in ("未登录", "登录失效", "login expired", "unauthorized", "401")):
            return ErrorType.AUTH_REQUIRED
        if any(
            k in lowered
            for k in ("quota", "额度", "余额", "balance", "insufficient_balance", "insufficient balance")
        ):
            return ErrorType.QUOTA_EXCEEDED
        if any(k in lowered for k in ("rate limit", "too many requests", "429", "限流", "操作频繁")):
            return ErrorType.RATE_LIMITED
        if any(k in lowered for k in ("timeout", "超时")):
            return ErrorType.TIMEOUT
        return ErrorType.SCHEMA_INVALID
