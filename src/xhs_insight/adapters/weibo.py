"""微博（Weibo）免费 MCP 适配器（访客接口，只读：搜索 / 评论 / 热搜）。

对应外部工具：qinyuanpei/mcp-server-weibo（MIT，FastMCP）。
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


class WeiboAdapter:
    def __init__(self, cfg: SourceConfig, normalizer: Normalizer, client: MCPClient) -> None:
        self.cfg = cfg
        self.source_id = cfg.id
        self.normalizer = normalizer
        self.client = client
        self.stats = AdapterFetchStats()
        self.capability = SourceCapability(
            transport=cfg.transport or ("http" if cfg.url else "stdio"),  # type: ignore[arg-type]
            platform=cfg.platform_name,
            content_types=["post"],
            supports_transcript=False,
            max_comments_per_note_hint=20,
            supports_pagination=True,
            requires_transient_handle=False,
            auth_mode="qr_login",
        )
        self._allowlist = set(cfg.tools_allowlist or [])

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
            error_text = payload_error_text(payload)
            if error_text:
                raise AdapterError(f"微博工具 {tool_name} 返回错误：{error_text[:200]}", ErrorType.SCHEMA_INVALID)
        return payload

    async def health_check(self) -> HealthStatus:
        try:
            await self.client.connect()
            if "session_status" in self._allowlist and "session_status" in self.client.tool_names:
                payload = await self.client.call_tool("session_status", {}, self.cfg.timeout_s)
                data = payload if isinstance(payload, dict) else {}
                if bool(data.get("logged_in")):
                    return HealthStatus(status="ok", detail="已登录，搜索可尝试翻页")
                return HealthStatus(
                    status="auth_required",
                    detail="当前为访客模式：微博搜索仅返回首页几条，扫码登录后可尝试翻页",
                )
            tool = "get_trendings" if "get_trendings" in self._allowlist else "search_content"
            if tool not in self.client.tool_names:
                return HealthStatus(status="unavailable", detail=f"服务器未提供工具 {tool}")
            args = {"limit": 1} if tool == "get_trendings" else {"keyword": "测试", "limit": 1, "page": 1}
            await self.client.call_tool(tool, args, self.cfg.timeout_s)
            return HealthStatus(status="ok", detail=None)
        except Exception as exc:  # noqa: BLE001
            classified = getattr(exc, "error_type", None)
            if classified == ErrorType.AUTH_REQUIRED:
                return HealthStatus(status="auth_required", detail=str(exc)[:160])
            return HealthStatus(status="unavailable", detail=str(exc)[:160])

    async def search_notes(self, keyword: str, limit: int) -> list[Note]:
        self.stats = AdapterFetchStats()
        payload = await self._call(
            "search_content",
            {"keyword": keyword, "limit": max(1, min(int(limit), 50)), "page": 1},
        )
        records = find_record_list(
            payload,
            preferred_keys=("results", "feeds", "items", "data", "list"),
            record_hints=("id", "text", "created_at"),
        )
        if records is None:
            raise AdapterError(
                f"微博搜索返回结构无法识别：{str(payload)[:200]}", ErrorType.SCHEMA_INVALID
            )
        raw_items = [item for item in records if isinstance(item, dict)][:limit]
        self.stats.raw_notes = len(raw_items)
        notes: list[Note] = []
        for item in raw_items:
            if len(notes) >= limit:
                break
            feed_id = first_value(item, "id", "mid", "mblogid", default=None)
            if feed_id is None or str(feed_id).strip() == "":
                self.stats.invalid_notes += 1
                continue
            feed_id_text = str(feed_id).strip()
            text = _clean_text(
                first_value(item, "text", "raw_text", "content", default="")
            )
            if not text:
                self.stats.invalid_notes += 1
                continue
            user = item.get("user")
            author = None
            if isinstance(user, dict):
                author = first_value(user, "screen_name", "name", "nickname", default=None)
            elif isinstance(user, str):
                author = user
            note = self.normalizer.finalize_note(
                source=self.source_id,
                platform=self.cfg.platform_name or "weibo",
                note_id=feed_id_text,
                title=text[:60],
                content=text,
                content_type="post",
                url=f"https://m.weibo.cn/detail/{feed_id_text}",
                author=author,
                published_at=first_value(item, "created_at", "created", "time", default=None),
                liked=first_value(item, "attitudes_count", "like_count", "likes", default=0),
                collected=first_value(item, "reposts_count", "repost_count", "reposts", default=0),
                commented=first_value(item, "comments_count", "comment_count", "comments", default=0),
            )
            if note is None:
                self.stats.invalid_notes += 1
                continue
            notes.append(note)
        return notes

    async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
        if limit <= 0:
            return []
        comments: list[Comment] = []
        seen_ids: set[str] = set()
        max_pages = max(1, min(5, (int(limit) + 19) // 20))
        feed_arg = str(note_id)
        for page in range(1, max_pages + 1):
            if len(comments) >= limit:
                break
            payload = await self._call(
                "get_comments", {"feed_id": feed_arg, "page": page}
            )
            records = find_record_list(
                payload,
                preferred_keys=("comments", "items", "results", "data", "list"),
                record_hints=("id", "text"),
            )
            raw_items = [item for item in (records or []) if isinstance(item, dict)]
            if not raw_items:
                break
            self.stats.raw_comments += len(raw_items)
            for item in raw_items:
                if len(comments) >= limit:
                    break
                comment_id = first_value(item, "id", "cid", "comment_id", default=None)
                content = _clean_text(first_value(item, "text", "content", default=""))
                if comment_id is None or not content:
                    self.stats.invalid_comments += 1
                    continue
                comment_id_text = str(comment_id)
                if comment_id_text in seen_ids:
                    continue
                seen_ids.add(comment_id_text)
                user = item.get("user")
                author = None
                if isinstance(user, dict):
                    author = first_value(user, "screen_name", "name", "nickname", default=None)
                comment = self.normalizer.finalize_comment(
                    source=self.source_id,
                    platform=self.cfg.platform_name or "weibo",
                    note_id=note_id,
                    comment_id=comment_id_text,
                    content=content,
                    like_count=first_value(item, "like_count", "like", "likes", default=0),
                    created_at=first_value(item, "created_at", "created", "time", default=None),
                    author=author,
                )
                if comment is None:
                    self.stats.invalid_comments += 1
                    continue
                comments.append(comment)
                reply_text = _clean_text(item.get("reply_text") or "")
                if reply_text and len(comments) < limit:
                    reply_id = f"{comment_id_text}_reply"
                    if reply_id not in seen_ids:
                        seen_ids.add(reply_id)
                        reply_comment = self.normalizer.finalize_comment(
                            source=self.source_id,
                            platform=self.cfg.platform_name or "weibo",
                            note_id=note_id,
                            comment_id=reply_id,
                            content=reply_text,
                            like_count=0,
                            created_at=first_value(
                                item, "created_at", "created", "time", default=None
                            ),
                            author=author,
                        )
                        if reply_comment is not None:
                            comments.append(reply_comment)
        return comments[:limit]

    async def close(self) -> None:
        await self.client.close()
