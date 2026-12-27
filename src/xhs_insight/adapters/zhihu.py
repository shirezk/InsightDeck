"""知乎（Zhihu）本地只读浏览器 worker 适配器。"""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlparse

from ..config import SourceConfig
from ..models import Comment, HealthStatus, Note, SourceCapability
from ..pipeline.normalize import Normalizer
from ..resilience.errors import AdapterError, ErrorType
from .base import AdapterFetchStats
from .browser_worker import browser_config
from .mcp_client import MCPClient

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_ALLOWED_URL_HOSTS = ("zhihu.com", "zhuanlan.zhihu.com")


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
        member = value.get("member") if isinstance(value.get("member"), dict) else value
        return _clean_text(member.get("name") or member.get("nickname") or value.get("name") or "")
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


class ZhihuAdapter:
    def __init__(self, cfg: SourceConfig, normalizer: Normalizer, client: MCPClient) -> None:
        self.cfg = cfg
        self.source_id = cfg.id
        self.normalizer = normalizer
        self.client = client
        self.stats = AdapterFetchStats()
        self.capability = SourceCapability(
            transport=cfg.transport or ("http" if cfg.url else "stdio"),  # type: ignore[arg-type]
            platform=cfg.platform_name or "zhihu",
            content_types=["answer", "article"],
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
                return HealthStatus(status="unavailable", detail="知乎 worker 未提供 session_status 工具")
            payload = await self.client.call_tool("session_status", {}, self.cfg.timeout_s)
            data = payload if isinstance(payload, dict) else {}
            if bool(data.get("logged_in")):
                return HealthStatus(status="ok", detail=str(data.get("detail") or "已登录"))
            return HealthStatus(
                status="auth_required",
                detail=str(data.get("detail") or "未登录或登录已失效：请在健康页打开知乎登录窗口"),
            )
        except Exception as exc:  # noqa: BLE001
            error_type = getattr(exc, "error_type", None)
            text = str(exc)[:200]
            if error_type in (ErrorType.AUTH_REQUIRED, ErrorType.CAPTCHA_REQUIRED):
                return HealthStatus(status="auth_required", detail=text)
            if any(word in text for word in ("未安装 Playwright", "未找到可用", "浏览器", "不可用")):
                return HealthStatus(status="unavailable", detail=text)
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
                f"知乎搜索返回结构无法识别：{str(payload)[:200]}",
                ErrorType.SCHEMA_INVALID,
            )
        raw_items = records[:max_items]
        self.stats.raw_notes = len(raw_items)
        notes: list[Note] = []
        seen: set[str] = set()
        for item in raw_items:
            if len(notes) >= limit:
                break
            raw_id = str(item.get("id") or "").strip()
            content_type = str(item.get("type") or item.get("content_type") or "answer").strip().lower()
            content = _clean_text(item.get("content") or item.get("excerpt") or "")
            title = _clean_text(item.get("title") or "")
            if not raw_id or content_type not in ("answer", "article") or not title or not content:
                self.stats.invalid_notes += 1
                continue
            note_id = f"zhihu:{content_type}:{raw_id}"
            if note_id in seen:
                continue
            seen.add(note_id)
            question_id = str(item.get("question_id") or "").strip()
            fallback_url = (
                f"https://www.zhihu.com/question/{question_id}/answer/{raw_id}"
                if content_type == "answer" and question_id
                else (
                    f"https://www.zhihu.com/answer/{raw_id}"
                    if content_type == "answer"
                    else f"https://zhuanlan.zhihu.com/p/{raw_id}"
                )
            )
            note = self.normalizer.finalize_note(
                source=self.source_id,
                platform=self.cfg.platform_name or "zhihu",
                note_id=note_id,
                title=title[:200],
                content=content,
                content_type=content_type,
                url=_safe_url(item.get("url"), fallback_url),
                author=_extract_author(item.get("author")),
                published_at=item.get("published_at"),
                liked=item.get("voteup_count") or 0,
                collected=0,
                commented=item.get("comment_count") or 0,
            )
            if note is None:
                self.stats.invalid_notes += 1
                continue
            notes.append(note)
        return notes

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
                comment_id = raw_id if raw_id.startswith("zhihu:comment:") else f"zhihu:comment:{raw_id}"
                if comment_id in seen:
                    continue
                seen.add(comment_id)
                comment = self.normalizer.finalize_comment(
                    source=self.source_id,
                    platform=self.cfg.platform_name or "zhihu",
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
        return comments[: max_items]

    async def close(self) -> None:
        await self.client.close()
