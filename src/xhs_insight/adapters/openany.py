"""OpenAny 小红书研究 MCP 适配器（P0，无 Cookie）。"""

from __future__ import annotations

from typing import Any

import httpx

from ..config import SourceConfig
from ..models import Comment, HealthStatus, Note, SourceCapability
from ..pipeline.normalize import Normalizer
from ..resilience.errors import AdapterError, ErrorType
from .base import AdapterFetchStats
from .mcp_client import MCPClient
from .parse_utils import find_first_list, find_record_list, first_value, payload_error_text


def _unwrap_openany_payload(payload: Any) -> Any:
    """拆开 OpenAny MCP 网关信封：payload.data.output.data -> 业务结果。"""
    data = payload
    if isinstance(data, dict) and isinstance(data.get("payload"), dict):
        inner = data["payload"]
        data = inner.get("data", inner)
    for _ in range(4):
        if not isinstance(data, dict):
            break
        if isinstance(data.get("output"), dict):
            output = data["output"]
            data = output.get("data", output)
            continue
        if (
            isinstance(data.get("data"), (dict, list))
            and not any(k in data for k in ("comments", "notes", "items", "list", "results"))
        ):
            data = data["data"]
            continue
        break
    return data


class OpenAnyAdapter:
    def __init__(
        self,
        cfg: SourceConfig,
        normalizer: Normalizer,
        client: MCPClient,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self.source_id = cfg.id
        self.normalizer = normalizer
        self.client = client
        self._http_transport = http_transport
        self.stats = AdapterFetchStats()
        self.capability = SourceCapability(
            transport=cfg.transport or "stdio",  # type: ignore[arg-type]
            platform=cfg.platform_name,
            content_types=["note", "video"],
            max_comments_per_note_hint=5,
            supports_pagination=False,
            requires_transient_handle=True,
            auth_mode="api_key",
        )
        self._allowlist = set(cfg.tools_allowlist or [])
        self._handles: dict[str, dict[str, str]] = {}
        self._contracted: set[str] = set()
        self._contract_session: int | None = None

    def _api_key(self) -> str:
        return (self.cfg.env or {}).get("OPENANY_API_KEY", "").strip()

    async def health_check(self) -> HealthStatus:
        if not self._api_key():
            return HealthStatus(status="auth_required", detail="未配置 OPENANY_API_KEY")
        return HealthStatus(status="ok", detail=None)

    async def _call(self, tool_name: str, args: dict[str, Any], timeout_s: float) -> Any:
        if tool_name not in self._allowlist:
            raise AdapterError(f"工具 {tool_name} 不在白名单内", ErrorType.POLICY_BLOCKED)
        if not self._api_key():
            raise AdapterError("未配置 OPENANY_API_KEY，请在 .env 中填写", ErrorType.AUTH_REQUIRED)
        await self.client.connect()
        if tool_name not in self.client.tool_names:
            raise AdapterError(
                f"OpenAny MCP 服务器未提供工具 {tool_name}（实际工具：{', '.join(self.client.tool_names) or '无'}）",
                ErrorType.SCHEMA_INVALID,
            )
        # OpenAny 要求同一会话内先读取 get_tool_info 契约，否则数据工具会返回
        # openany_core_contract_required（未计费）。
        if self.client.session_generation != self._contract_session:
            self._contracted.clear()
            self._contract_session = self.client.session_generation
        if (
            tool_name in ("search_notes", "get_note", "get_comments")
            and tool_name not in self._contracted
            and "get_tool_info" in self._allowlist
            and "get_tool_info" in self.client.tool_names
        ):
            contract = await self.client.call_tool(
                "get_tool_info", {"tool_name": tool_name}, timeout_s
            )
            error_text = payload_error_text(contract)
            if error_text:
                raise AdapterError(
                    f"读取 {tool_name} 工具契约失败：{error_text[:200]}",
                    ErrorType.SCHEMA_INVALID,
                )
            self._contracted.add(tool_name)
        return await self.client.call_tool(tool_name, args, timeout_s)

    async def search_notes(self, keyword: str, limit: int) -> list[Note]:
        self.stats = AdapterFetchStats()
        self._handles.clear()
        param = self.client.pick_param("search_notes", ["query", "keyword", "q"], "query")
        payload = await self._call("search_notes", {param: keyword}, self.cfg.timeout_s)
        error_text = payload_error_text(payload)
        if error_text:
            raise AdapterError(f"OpenAny 搜索失败：{error_text[:200]}", self._classify_error_text(error_text))
        unwrapped = _unwrap_openany_payload(payload)
        raw_items = find_record_list(
            unwrapped,
            preferred_keys=("notes", "items", "results", "list", "records"),
            record_hints=("noteId", "note_id", "noteCard", "title", "desc", "description"),
        )
        if raw_items is None:
            message = str(payload)[:200]
            raise AdapterError(f"OpenAny 搜索返回结构无法识别：{message}", ErrorType.SCHEMA_INVALID)

        raw_items = [item for item in raw_items if isinstance(item, dict)][: max(0, limit)]
        self.stats.raw_notes = len(raw_items)
        notes: list[Note] = []
        for item in raw_items:
            title = first_value(item, "title", "noteTitle", default="")
            content = first_value(item, "description", "desc", "content", default="")
            author = first_value(item, "authorNickname", "author", "nickname", default=None)
            raw_url = first_value(item, "url", "link", "shareUrl", default=None)
            xsec_token = first_value(item, "xsecToken", "xsec_token", default="")
            note = self.normalizer.finalize_note(
                source=self.source_id,
                platform=self.cfg.platform_name,
                note_id=first_value(item, "noteId", "note_id", "id", default=None),
                title=title,
                content=content,
                url=raw_url,
                author=author,
                published_at=first_value(item, "createdUtc", "created_at", "publishTime", default=None),
                liked=first_value(item, "likeCount", "likedCount", "liked_count", default=0),
                collected=first_value(item, "collectCount", "collectedCount", "collected_count", default=0),
                commented=first_value(item, "commentCount", "commentsCount", "commented_count", default=0),
            )
            if note is None:
                self.stats.invalid_notes += 1
                continue
            self._handles[note.note_id] = {
                "xsec_token": str(xsec_token or ""),
                "url": str(raw_url or ""),
            }
            notes.append(note)
        return notes

    async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
        handle = self._handles.get(note_id, {})
        properties = self.client.tool_properties("get_comments")
        args: dict[str, Any] = {}
        raw_url = handle.get("url", "")
        xsec_token = handle.get("xsec_token", "")
        valid_note_id = len(note_id) == 24 and all(ch in "0123456789abcdefABCDEF" for ch in note_id)
        # 主路径：24 位 hex note_id + xsec_token，或含 token 的完整链接（单次约 $0.002）
        if valid_note_id and xsec_token and ("note_id" in properties and "xsec_token" in properties):
            args["note_id"] = note_id
            args["xsec_token"] = xsec_token
        elif raw_url and ("url" in properties or not properties):
            args["url"] = raw_url
        elif raw_url and "xsec_token=" in raw_url:
            args["url"] = raw_url

        if not args:
            # 当前无 Cookie 搜索主路由不返回 xsecToken，按 noteId 走 OpenAny 网关评论接口兜底（固定 $0.012/次）
            if getattr(self.cfg, "gateway_comments_enabled", False) and self._api_key():
                return await self._fetch_gateway_comments(note_id, limit)
            return []

        if "allow_fallback" in properties:
            args["allow_fallback"] = True
        if "max_total_cost_usd" in properties and self.cfg.max_total_cost_usd_per_call:
            args["max_total_cost_usd"] = f"{self.cfg.max_total_cost_usd_per_call:.2f}"
        payload = await self._call("get_comments", args, self.cfg.timeout_s)
        error_text = payload_error_text(payload)
        if error_text:
            raise AdapterError(error_text[:300], self._classify_error_text(error_text))
        unwrapped = _unwrap_openany_payload(payload)
        raw_comments = find_record_list(
            unwrapped,
            preferred_keys=("comments", "items", "results", "list", "records"),
            record_hints=("content", "text", "commentId", "comment_id", "likes"),
        )
        if raw_comments is None:
            raw_comments = []
        raw_comments = [item for item in raw_comments if isinstance(item, dict)]
        self.stats.raw_comments += len(raw_comments)
        comments: list[Comment] = []
        for item in raw_comments:
            user = item.get("user")
            author = None
            if isinstance(user, dict):
                author = first_value(user, "nickname", "nickName", "name", default=None)
            elif isinstance(user, str):
                author = user
            comment = self.normalizer.finalize_comment(
                source=self.source_id,
                platform=self.cfg.platform_name,
                note_id=note_id,
                comment_id=first_value(item, "id", "comment_id", "commentId", default=None),
                content=first_value(item, "content", "text", default=""),
                like_count=first_value(item, "likes", "likeCount", "likedCount", "like_count", default=0),
                created_at=first_value(item, "created_at", "createdAt", "time", default=None),
                author=author,
            )
            if comment is None:
                self.stats.invalid_comments += 1
                continue
            comments.append(comment)
            if len(comments) >= max(0, limit):
                break
        return comments

    @staticmethod
    def _classify_error_text(text: str) -> ErrorType:
        lowered = (text or "").lower()
        if any(k in lowered for k in ("captcha", "验证码", "人机", "滑块")):
            return ErrorType.CAPTCHA_REQUIRED
        if any(k in lowered for k in ("未登录", "登录", "login", "unauthor", "401", "403")):
            return ErrorType.AUTH_REQUIRED
        if any(k in lowered for k in ("quota", "balance", "insufficient", "余额", "额度", "credit")):
            return ErrorType.QUOTA_EXCEEDED
        if any(k in lowered for k in ("rate limit", "too many", "429", "限流", "频繁")):
            return ErrorType.RATE_LIMITED
        if any(k in lowered for k in ("timeout", "超时")):
            return ErrorType.TIMEOUT
        return ErrorType.SCHEMA_INVALID

    async def _fetch_gateway_comments(self, note_id: str, limit: int) -> list[Comment]:
        """按 noteId 调用 OpenAny 网关评论接口（10 条/页，固定 $0.012/次，可配置最大页数）。"""
        base_url = str(getattr(self.cfg, "gateway_base_url", "https://api.openany.si")).rstrip("/")
        path = str(
            getattr(
                self.cfg,
                "gateway_comments_path",
                "/v1/agent-apis/anyapi/v1/run/rednote.note_comments",
            )
        )
        url = base_url + (path if path.startswith("/") else "/" + path)
        max_pages = max(1, int(getattr(self.cfg, "gateway_comments_max_pages", 1)))
        headers = {
            "Authorization": f"Bearer {self._api_key()}",
            "Content-Type": "application/json",
        }
        comments: list[Comment] = []
        cursor: str | None = None
        timeout = float(self.cfg.timeout_s or 25)
        async with httpx.AsyncClient(timeout=timeout, transport=self._http_transport) as http:
            for page in range(max_pages):
                if len(comments) >= max(0, limit):
                    break
                body: dict[str, Any] = {"noteId": note_id}
                if cursor:
                    body["cursor"] = cursor
                try:
                    response = await http.post(url, headers=headers, json=body)
                except httpx.TimeoutException as exc:
                    raise AdapterError("OpenAny 网关评论请求超时", ErrorType.TIMEOUT) from exc
                except httpx.HTTPError as exc:
                    raise AdapterError(f"OpenAny 网关评论请求失败：{exc}", ErrorType.NETWORK_ERROR) from exc

                if response.status_code in (401, 403):
                    raise AdapterError("OpenAny 网关鉴权失败", ErrorType.AUTH_REQUIRED)
                if response.status_code == 402:
                    raise AdapterError("OpenAny 余额不足", ErrorType.QUOTA_EXCEEDED)
                if response.status_code == 429:
                    raise AdapterError("OpenAny 网关限流", ErrorType.RATE_LIMITED)
                if response.status_code >= 500:
                    raise AdapterError(
                        f"OpenAny 网关错误（{response.status_code}）", ErrorType.NETWORK_ERROR
                    )
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise AdapterError("OpenAny 网关返回非 JSON", ErrorType.SCHEMA_INVALID) from exc
                if response.status_code >= 400:
                    message = payload_error_text(payload) or f"HTTP {response.status_code}"
                    raise AdapterError(message[:300], self._classify_error_text(message))

                envelope = payload.get("body", payload) if isinstance(payload, dict) else {}
                error_text = payload_error_text(payload) or (
                    payload_error_text(envelope) if isinstance(envelope, dict) else ""
                )
                if error_text:
                    raise AdapterError(error_text[:300], self._classify_error_text(error_text))
                output = (envelope.get("output") or {}) if isinstance(envelope, dict) else {}
                data = output.get("data") if isinstance(output, dict) else {}
                if not isinstance(data, dict):
                    data = {}
                raw_comments = data.get("comments") or []
                if not isinstance(raw_comments, list):
                    raw_comments = []
                self.stats.raw_comments += len(raw_comments)
                for item in raw_comments:
                    if not isinstance(item, dict):
                        continue
                    comment = self.normalizer.finalize_comment(
                        source=self.source_id,
                        platform=self.cfg.platform_name,
                        note_id=note_id,
                        comment_id=first_value(item, "commentId", "id", "comment_id", default=None),
                        content=first_value(item, "text", "content", default=""),
                        like_count=first_value(item, "likeCount", "likes", "like_count", default=0),
                        created_at=first_value(item, "createdUtc", "created_at", "time", default=None),
                        author=first_value(item, "nickname", default=None),
                    )
                    if comment is None:
                        self.stats.invalid_comments += 1
                        continue
                    comments.append(comment)
                    if len(comments) >= max(0, limit):
                        break
                has_more = bool(data.get("hasMore"))
                next_cursor = data.get("nextCursor")
                if not has_more or not next_cursor:
                    break
                cursor = str(next_cursor)
                if page + 1 >= max_pages:
                    break
        return comments

    async def close(self) -> None:
        await self.client.close()
