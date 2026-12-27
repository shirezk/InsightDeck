"""抖音（Douyin）本地只读浏览器 worker 适配器。"""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlparse

from ..config import SourceConfig
from ..models import Comment, HealthStatus, Note, SourceCapability
from ..pipeline.normalize import Normalizer
from ..pipeline.relevance import filter_relevant_notes
from ..resilience.errors import AdapterError, ErrorType
from .base import AdapterFetchStats
from .browser_worker import browser_config
from .mcp_client import MCPClient

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_ALLOWED_URL_HOSTS = ("douyin.com", "www.douyin.com", "iesdouyin.com")


def _clean_text(value: Any) -> str:
    text = html.unescape(_TAG_RE.sub(" ", str(value or "")))
    text = text.replace("\u200b", "").replace("\ufeff", "")
    return _SPACE_RE.sub(" ", text).strip()


def _safe_url(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    if text:
        host = (urlparse(text).hostname or "").lower()
        if any(host == rule or host.endswith("." + rule) for rule in _ALLOWED_URL_HOSTS):
            return text
    return fallback


def _extract_author(value: Any) -> str:
    if isinstance(value, dict):
        return _clean_text(value.get("nickname") or value.get("name") or "")
    return _clean_text(value or "")


def _extract_items(payload: Any) -> list[dict[str, Any]] | None:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("items", "results", "data", "list"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return None


def _payload_has_more(payload: Any) -> bool | None:
    if isinstance(payload, dict) and "has_more" in payload:
        return bool(payload.get("has_more"))
    return None


class DouyinAdapter:
    def __init__(self, cfg: SourceConfig, normalizer: Normalizer, client: MCPClient) -> None:
        self.cfg = cfg
        self.source_id = cfg.id
        self.normalizer = normalizer
        self.client = client
        self.stats = AdapterFetchStats()
        self.capability = SourceCapability(
            transport=cfg.transport or ("http" if cfg.url else "stdio"),  # type: ignore[arg-type]
            platform=cfg.platform_name or "douyin",
            content_types=["video"],
            supports_transcript=False,
            max_comments_per_note_hint=20,
            supports_pagination=True,
            requires_transient_handle=False,
            auth_mode="browser_login",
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
        return await self.client.call_tool(tool_name, arguments, timeout_s or self.cfg.timeout_s)

    async def health_check(self) -> HealthStatus:
        try:
            await self.client.connect()
            if "session_status" not in self._allowlist or "session_status" not in self.client.tool_names:
                return HealthStatus(status="unavailable", detail="抖音 worker 未提供 session_status 工具")
            payload = await self.client.call_tool("session_status", {}, self.cfg.timeout_s)
            data = payload if isinstance(payload, dict) else {}
            if bool(data.get("logged_in")):
                return HealthStatus(status="ok", detail=str(data.get("detail") or "已登录"))
            return HealthStatus(
                status="auth_required",
                detail=str(data.get("detail") or "未登录或登录已失效：请在健康页打开抖音登录窗口"),
            )
        except Exception as exc:  # noqa: BLE001
            error_type = getattr(exc, "error_type", None)
            text = str(exc)[:200]
            if error_type in (ErrorType.AUTH_REQUIRED, ErrorType.CAPTCHA_REQUIRED):
                return HealthStatus(status="auth_required", detail=text)
            return HealthStatus(status="unavailable", detail=text)

    async def search_notes(self, keyword: str, limit: int) -> list[Note]:
        self.stats = AdapterFetchStats()
        max_items = max(1, min(int(limit), 50))
        payload = await self._call(
            "search_content",
            {"keyword": keyword, "limit": max_items, "page": 1},
        )
        records = _extract_items(payload)
        if records is None:
            raise AdapterError(
                f"抖音搜索返回结构无法识别：{str(payload)[:200]}",
                ErrorType.SCHEMA_INVALID,
            )
        raw_items = records[:max_items]
        self.stats.raw_notes = len(raw_items)
        notes: list[Note] = []
        seen: set[str] = set()
        for item in raw_items:
            if len(notes) >= limit:
                break
            raw_id = str(item.get("id") or item.get("aweme_id") or "").strip()
            content = _clean_text(item.get("content") or item.get("desc") or "")
            title = _clean_text(item.get("title") or "")
            if not title:
                title = content[:80]
            if not content:
                content = title
            if not raw_id or not title or not content:
                self.stats.invalid_notes += 1
                continue
            note_id = f"douyin:{raw_id}"
            if note_id in seen:
                continue
            seen.add(note_id)
            note = self.normalizer.finalize_note(
                source=self.source_id,
                platform=self.cfg.platform_name or "douyin",
                note_id=note_id,
                title=title[:200],
                content=content,
                content_type="video",
                url=_safe_url(item.get("url"), f"https://www.douyin.com/video/{raw_id}"),
                author=_extract_author(item.get("author")),
                published_at=item.get("published_at"),
                liked=item.get("like_count") or item.get("digg_count") or 0,
                collected=0,
                commented=item.get("comment_count") or 0,
            )
            if note is None:
                self.stats.invalid_notes += 1
                continue
            notes.append(note)
        # 抖音搜索页滚动后会混入与关键词无关的推荐视频，按关键词清洗后再返回
        notes, _dropped = filter_relevant_notes(keyword, notes)
        return notes[:limit]

    async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
        if limit <= 0:
            return []
        max_items = max(1, int(limit))
        cfg_browser = browser_config(self.cfg)
        page_size = 20
        max_pages = max(1, min(cfg_browser.max_comment_pages, (max_items + page_size - 1) // page_size))
        comments: list[Comment] = []
        seen: set[str] = set()
        content_id = str(note_id)
        for page in range(1, max_pages + 1):
            if len(comments) >= limit:
                break
            payload = await self._call(
                "get_comments",
                {"content_id": content_id, "limit": page_size, "page": page},
            )
            records = _extract_items(payload)
            if not records:
                break
            self.stats.raw_comments += len(records)
            for item in records:
                if len(comments) >= limit:
                    break
                raw_id = str(item.get("id") or "").strip()
                content = _clean_text(item.get("content") or "")
                if not raw_id or not content:
                    self.stats.invalid_comments += 1
                    continue
                comment_id = raw_id if raw_id.startswith("douyin:comment:") else f"douyin:comment:{raw_id}"
                if comment_id in seen:
                    continue
                seen.add(comment_id)
                comment = self.normalizer.finalize_comment(
                    source=self.source_id,
                    platform=self.cfg.platform_name or "douyin",
                    note_id=note_id,
                    comment_id=comment_id,
                    content=content,
                    like_count=item.get("like_count") or 0,
                    created_at=item.get("created_at"),
                    author=_extract_author(item.get("author")),
                )
                if comment is None:
                    self.stats.invalid_comments += 1
                    continue
                comments.append(comment)
            has_more = _payload_has_more(payload)
            if has_more is False:
                break
        return comments[:max_items]

    async def close(self) -> None:
        await self.client.close()
