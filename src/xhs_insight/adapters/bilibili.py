"""B站（Bilibili）免费 MCP 适配器（只读白名单：搜索 / 评论 / 字幕）。

对应外部工具：adoresever/bilibili-mcp（MIT，FastMCP）。
写操作工具（bili_reply、bili_send_dynamic、bili_upload_video 等）不会出现在白名单里。
"""

from __future__ import annotations

import html
import re
from typing import Any

from ..config import SourceConfig
from ..models import Comment, HealthStatus, Note, SourceCapability
from ..pipeline.normalize import Normalizer
from ..resilience.errors import AdapterError, ErrorType
from .base import AdapterFetchStats
from .mcp_client import MCPClient
from .parse_utils import find_record_list, first_value, payload_error_text

_TAG_RE = re.compile(r"<[^>]+>")


def _clean_text(value: Any) -> str:
    text = html.unescape(_TAG_RE.sub("", str(value or "")))
    return " ".join(text.split())


class BilibiliAdapter:
    def __init__(self, cfg: SourceConfig, normalizer: Normalizer, client: MCPClient) -> None:
        self.cfg = cfg
        self.source_id = cfg.id
        self.normalizer = normalizer
        self.client = client
        self.stats = AdapterFetchStats()
        self.capability = SourceCapability(
            transport=cfg.transport or ("http" if cfg.url else "stdio"),  # type: ignore[arg-type]
            platform=cfg.platform_name,
            content_types=["video"],
            supports_transcript=True,
            max_comments_per_note_hint=20,
            supports_pagination=False,
            requires_transient_handle=False,
            auth_mode="qr_login",
        )
        self._allowlist = set(cfg.tools_allowlist or [])
        self._comments_unavailable = False
        self._transcript_unavailable = False

    async def _ensure_tool(self, tool_name: str) -> None:
        if tool_name not in self._allowlist:
            raise AdapterError(f"工具 {tool_name} 不在白名单内", ErrorType.POLICY_BLOCKED)
        await self.client.connect()
        if tool_name not in self.client.tool_names:
            raise AdapterError(
                f"服务器未提供工具 {tool_name}（实际工具：{', '.join(self.client.tool_names) or '无'}）",
                ErrorType.SCHEMA_INVALID,
            )

    async def _call(self, tool_name: str, arguments: dict[str, Any], timeout_s: float | None = None) -> Any:
        await self._ensure_tool(tool_name)
        payload = await self.client.call_tool(
            tool_name, arguments, timeout_s or self.cfg.timeout_s
        )
        if isinstance(payload, dict):
            error_text = payload_error_text(
                {k: v for k, v in payload.items() if k != "message"}
            )
            if error_text:
                raise AdapterError(f"B站工具 {tool_name} 返回错误：{error_text[:200]}", ErrorType.SCHEMA_INVALID)
        return payload

    async def health_check(self) -> HealthStatus:
        try:
            await self.client.connect()
            if (
                "bili_check_credential" in self._allowlist
                and "bili_check_credential" in self.client.tool_names
            ):
                payload, _images = await self.client.call_tool_result(
                    "bili_check_credential", {}, self.cfg.timeout_s
                )
                if isinstance(payload, dict) and payload.get("logged_in") is False:
                    detail = str(payload.get("message") or "B站未登录，评论与字幕需要先扫码登录")[:160]
                    return HealthStatus(status="auth_required", detail=detail)
            return HealthStatus(status="ok", detail=None)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "error_type", None) == ErrorType.AUTH_REQUIRED or "未登录" in str(exc):
                return HealthStatus(status="auth_required", detail=str(exc)[:160])
            return HealthStatus(status="unavailable", detail=str(exc)[:160])

    async def search_notes(self, keyword: str, limit: int) -> list[Note]:
        self.stats = AdapterFetchStats()
        num = max(1, min(int(limit), 50))
        payload = await self._call(
            "bili_search",
            {"keyword": keyword, "num": num, "order": "totalrank"},
        )
        records = find_record_list(
            payload,
            preferred_keys=("videos", "items", "results", "list"),
            record_hints=("bvid", "title"),
        )
        if records is None:
            raise AdapterError(
                f"B站搜索返回结构无法识别：{str(payload)[:200]}", ErrorType.SCHEMA_INVALID
            )
        raw_items = [item for item in records if isinstance(item, dict)][:num]
        self.stats.raw_notes = len(raw_items)
        notes: list[Note] = []
        for item in raw_items:
            if len(notes) >= limit:
                break
            bvid = str(first_value(item, "bvid", "bv_id", "id", default="")).strip()
            if not bvid:
                self.stats.invalid_notes += 1
                continue
            title = _clean_text(first_value(item, "title", "name", default=""))
            description = _clean_text(
                first_value(item, "description", "desc", "content", default="")
            )
            note = self.normalizer.finalize_note(
                source=self.source_id,
                platform=self.cfg.platform_name or "bilibili",
                note_id=bvid,
                title=title or f"B站视频 {bvid}",
                content=description,
                content_type="video",
                url=f"https://www.bilibili.com/video/{bvid}",
                author=first_value(item, "author", "up_name", "owner", default=None),
                published_at=first_value(item, "pubdate", "created_at", "ctime", default=None),
                liked=first_value(item, "play", "view", "likes", default=0),
                collected=first_value(item, "danmaku", "video_review", "favorites", default=0),
                commented=first_value(item, "review", "comment", "comments", default=0),
            )
            if note is None:
                self.stats.invalid_notes += 1
                continue
            notes.append(note)
        return notes

    async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
        if limit <= 0 or self._comments_unavailable:
            return []
        try:
            payload = await self._call(
                "bili_comments",
                {"bvid": note_id, "num": max(1, min(int(limit), 100))},
            )
        except AdapterError as exc:
            auth_missing = exc.error_type == ErrorType.AUTH_REQUIRED
            if not auth_missing and "Error executing tool bili_comments" in str(exc):
                # MCP SDK v2 会隐藏工具内部异常；通过凭证检查确认是否为未登录
                auth_missing = (await self.health_check()).status == "auth_required"
            if auth_missing:
                # 未登录时保留搜索结果，仅跳过评论，由平台质量门槛标记降级
                self._comments_unavailable = True
                return []
            raise
        records = find_record_list(
            payload,
            preferred_keys=("comments", "items", "results", "list"),
            record_hints=("rpid", "content"),
        )
        raw_items = [item for item in (records or []) if isinstance(item, dict)]
        self.stats.raw_comments += len(raw_items)
        comments: list[Comment] = []
        for item in raw_items:
            if len(comments) >= limit:
                break
            rpid = first_value(item, "rpid", "id", "comment_id", default=None)
            content = _clean_text(first_value(item, "content", "text", "message", default=""))
            if rpid is None or not content:
                self.stats.invalid_comments += 1
                continue
            comment = self.normalizer.finalize_comment(
                source=self.source_id,
                platform=self.cfg.platform_name or "bilibili",
                note_id=note_id,
                comment_id=str(rpid),
                content=content,
                like_count=first_value(item, "like", "like_count", "likes", default=0),
                created_at=first_value(item, "time", "ctime", "created_at", default=None),
                author=first_value(item, "user", "author", "uname", default=None),
            )
            if comment is not None:
                comments.append(comment)
            else:
                self.stats.invalid_comments += 1
            # 附带少量高赞楼中楼回复，作为独立评论参与证据抽取
            for reply_index, reply in enumerate(item.get("top_replies") or [], start=1):
                if len(comments) >= limit or not isinstance(reply, dict):
                    break
                reply_content = _clean_text(first_value(reply, "content", "text", default=""))
                if not reply_content:
                    continue
                reply_comment = self.normalizer.finalize_comment(
                    source=self.source_id,
                    platform=self.cfg.platform_name or "bilibili",
                    note_id=note_id,
                    comment_id=f"{rpid}_reply_{reply_index}",
                    content=reply_content,
                    like_count=first_value(reply, "like", "like_count", default=0),
                    created_at=first_value(item, "time", "ctime", "created_at", default=None),
                    author=first_value(reply, "user", "author", "uname", default=None),
                )
                if reply_comment is not None:
                    comments.append(reply_comment)
        return comments[:limit]

    async def get_transcript(self, note_id: str) -> str | None:
        """读取视频 AI 字幕文本；没有字幕或未登录时返回 None。"""
        if self._transcript_unavailable:
            return None
        try:
            payload = await self._call("bili_subtitle", {"bvid": note_id})
        except AdapterError as exc:
            text = str(exc)
            if "没有字幕" in text or "无法获取" in text:
                return None
            if "Error executing tool bili_subtitle" in text:
                if (await self.health_check()).status == "auth_required":
                    self._transcript_unavailable = True
                    return None
            raise
        if isinstance(payload, dict):
            text = str(payload.get("text") or "").strip()
            return text or None
        return None

    async def close(self) -> None:
        await self.client.close()
