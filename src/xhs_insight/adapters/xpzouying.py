"""xpzouying/xiaohongshu-mcp 适配器（P1，本机浏览器登录，只读白名单）。"""

from __future__ import annotations

from typing import Any

from ..config import SourceConfig
from ..models import Comment, HealthStatus, Note, SourceCapability
from ..pipeline.normalize import Normalizer
from ..resilience.errors import AdapterError, ErrorType
from .base import AdapterFetchStats
from .mcp_client import MCPClient
from .parse_utils import find_first_list, find_record_list, first_value, payload_error_text

# xpzouying/xiaohongshu-mcp v2.8.0 默认只返回前 10 条一级评论（load_all_comments=false）
DEFAULT_FEED_DETAIL_COMMENT_SAMPLE = 10

# search_feeds 只读取搜索页首屏（约 18-20 篇），没有分页/滚动参数。
# 通过不同筛选排序做多路搜索并按 noteId 去重，直到达到 max_notes 或变体耗尽。
SEARCH_FILTER_VARIANTS: tuple[dict[str, str] | None, ...] = (
    None,
    {"sort_by": "最多点赞"},
    {"sort_by": "最新"},
    {"sort_by": "最多评论"},
    {"sort_by": "最多收藏"},
    {"note_type": "图文", "sort_by": "最多点赞"},
    {"note_type": "视频", "sort_by": "最多点赞"},
    {"publish_time": "半年内", "sort_by": "最多点赞"},
)


class XpzouyingAdapter:
    def __init__(self, cfg: SourceConfig, normalizer: Normalizer, client: MCPClient) -> None:
        self.cfg = cfg
        self.source_id = cfg.id
        self.normalizer = normalizer
        self.client = client
        self.stats = AdapterFetchStats()
        self.capability = SourceCapability(
            transport=cfg.transport or ("http" if cfg.url else "stdio"),  # type: ignore[arg-type]
            platform=cfg.platform_name,
            content_types=["note", "video"],
            max_comments_per_note_hint=DEFAULT_FEED_DETAIL_COMMENT_SAMPLE,
            supports_pagination=False,
            requires_transient_handle=False,
            auth_mode="qr_login",
        )
        self._allowlist = set(cfg.tools_allowlist or [])
        self._handles: dict[str, dict[str, Any]] = {}
        self._notes_by_id: dict[str, Note] = {}

    async def _ensure_tool(self, tool_name: str) -> None:
        if tool_name not in self._allowlist:
            raise AdapterError(f"工具 {tool_name} 不在白名单内", ErrorType.POLICY_BLOCKED)
        if tool_name not in self.client.tool_names:
            raise AdapterError(
                f"服务器未提供工具 {tool_name}（实际工具：{', '.join(self.client.tool_names) or '无'}）",
                ErrorType.SCHEMA_INVALID,
            )

    async def health_check(self) -> HealthStatus:
        try:
            await self.client.connect()
            if "check_login_status" in self._allowlist:
                status_tool = "check_login_status"
            else:
                status_tool = next(
                    (name for name in self._allowlist if "login" in name),
                    "check_login_status",
                )
            if status_tool not in self.client.tool_names:
                return HealthStatus(status="ok", detail="未提供登录状态检查工具")
            payload = await self.client.call_tool(status_tool, {}, self.cfg.timeout_s)
            if isinstance(payload, dict):
                for key in ("logged_in", "is_logged_in", "isLogin", "is_logged"):
                    if key in payload and isinstance(payload[key], bool) and not payload[key]:
                        return HealthStatus(status="auth_required", detail="本机登录态已失效，请扫码后重置")
                text = str(payload.get("_text", "") or payload_error_text(payload))
                if "未登录" in text or "登录失效" in text:
                    return HealthStatus(status="auth_required", detail=text[:120])
            return HealthStatus(status="ok", detail=None)
        except Exception as exc:  # noqa: BLE001
            return HealthStatus(status="unavailable", detail=str(exc)[:160])

    def _collect_feed_items(
        self,
        raw_items: list[Any],
        notes: list[Note],
        seen_ids: set[str],
        limit: int,
    ) -> None:
        for item in raw_items:
            if len(notes) >= limit:
                break
            if not isinstance(item, dict):
                continue
            base = dict(item)
            for nested_key in ("noteCard", "note_card", "note"):
                nested = item.get(nested_key)
                if isinstance(nested, dict):
                    base = {**base, **nested}
                    break
            user = base.get("user")
            author = None
            if isinstance(user, dict):
                author = first_value(user, "nickname", "nickName", "name", "userName", default=None)
            elif isinstance(user, str):
                author = user
            interact = base.get("interactInfo") or base.get("interact_info") or {}
            if not isinstance(interact, dict):
                interact = {}
            note_id = first_value(
                base, "noteId", "note_id", "id", "feedId", "feed_id", default=None
            )
            if note_id and str(note_id) in seen_ids:
                continue
            self.stats.raw_notes += 1
            note = self.normalizer.finalize_note(
                source=self.source_id,
                platform=self.cfg.platform_name,
                note_id=note_id,
                title=first_value(base, "displayTitle", "title", "name", default=""),
                content=first_value(base, "desc", "description", "content", default=""),
                url=first_value(base, "url", "link", "shareUrl", default=None),
                author=author or first_value(base, "nickname", "userName", default=None),
                published_at=first_value(base, "time", "publishTime", "createdAt", "created_at", default=None),
                liked=first_value(interact, "likedCount", "likeCount", default=None)
                or first_value(base, "likedCount", "likeCount", "likes", default=0),
                collected=first_value(interact, "collectedCount", "collectCount", default=None)
                or first_value(base, "collectedCount", "collectCount", default=0),
                commented=first_value(interact, "commentCount", "commentsCount", default=None)
                or first_value(base, "commentCount", "commentsCount", default=0),
            )
            if note is None:
                self.stats.invalid_notes += 1
                continue
            raw_url = first_value(base, "url", "link", default="")
            xsec_token = first_value(base, "xsecToken", "xsec_token", default="")
            self._handles[note.note_id] = {"url": raw_url, "xsec_token": xsec_token}
            self._notes_by_id[note.note_id] = note
            notes.append(note)
            seen_ids.add(note.note_id)

    async def search_notes(self, keyword: str, limit: int) -> list[Note]:
        self.stats = AdapterFetchStats()
        self._handles.clear()
        self._notes_by_id.clear()
        await self.client.connect()
        tool_name = next(
            (name for name in self._allowlist if "search" in name),
            "search_feeds",
        )
        await self._ensure_tool(tool_name)
        properties = self.client.tool_properties(tool_name)
        param = self.client.pick_param(
            tool_name, ["keyword", "query", "search_keyword", "key"], "keyword"
        )
        target = max(0, limit)
        supports_filters = "filters" in properties
        variants: tuple[dict[str, str] | None, ...] = SEARCH_FILTER_VARIANTS if supports_filters else (None,)
        notes: list[Note] = []
        seen_ids: set[str] = set()
        for index, filters in enumerate(variants):
            if len(notes) >= target:
                break
            args: dict[str, Any] = {param: keyword}
            if filters:
                args["filters"] = filters
            if "limit" in properties and index == 0:
                args["limit"] = target
            try:
                payload = await self.client.call_tool(tool_name, args, self.cfg.timeout_s)
            except AdapterError as exc:
                # 首路失败直接抛出；后续筛选变体失败时若已有结果则停止扩展
                if index == 0 or not notes:
                    raise
                if exc.error_type in (
                    ErrorType.AUTH_REQUIRED,
                    ErrorType.CAPTCHA_REQUIRED,
                    ErrorType.RATE_LIMITED,
                    ErrorType.QUOTA_EXCEEDED,
                    ErrorType.TIMEOUT,
                ):
                    break
                continue
            raw_items = self._extract_feed_items(payload)
            if raw_items is None:
                message = payload_error_text(payload) or str(payload)[:200]
                if index == 0 or not notes:
                    raise AdapterError(
                        f"搜索返回结构无法识别：{message}", ErrorType.SCHEMA_INVALID
                    )
                continue
            self._collect_feed_items(raw_items, notes, seen_ids, target)
        return notes

    @staticmethod
    def _extract_feed_items(payload: Any) -> list[Any] | None:
        """兼容 search_feeds 原生结构 {search:{feeds:{_value:[...]}}} 与通用列表结构。"""
        if isinstance(payload, dict):
            search_obj = payload.get("search")
            if isinstance(search_obj, dict):
                feeds_obj = search_obj.get("feeds")
                if isinstance(feeds_obj, dict) and isinstance(feeds_obj.get("_value"), list):
                    return feeds_obj["_value"]
                if isinstance(feeds_obj, list):
                    return feeds_obj
            for key in ("feeds", "items", "notes", "results", "list"):
                value = payload.get(key)
                if isinstance(value, list):
                    return value
        if isinstance(payload, list):
            return payload
        return find_record_list(
            payload,
            preferred_keys=("feeds", "items", "notes", "results", "list", "data"),
            record_hints=("noteCard", "xsecToken", "noteId"),
        )

    @staticmethod
    def _extract_detail_note(payload: Any) -> dict[str, Any] | None:
        """提取 get_feed_detail 中的笔记详情；兼容 data.note 与顶层 note 两种返回结构。"""
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, dict):
                for key in ("note", "noteCard", "note_card"):
                    value = data.get(key)
                    if isinstance(value, dict):
                        return value
            for key in ("note", "noteCard", "note_card"):
                value = payload.get(key)
                if isinstance(value, dict):
                    return value
        return None

    def _backfill_note_detail(self, note_id: str, payload: Any) -> None:
        """搜索接口只返回标题，评论阶段同一 get_feed_detail 响应里带正文，回填避免正文缺失。"""
        note = self._notes_by_id.get(note_id)
        detail = self._extract_detail_note(payload)
        if note is None or detail is None:
            return
        user = detail.get("user") if isinstance(detail.get("user"), dict) else {}
        interact = detail.get("interactInfo") or detail.get("interact_info") or {}
        if not isinstance(interact, dict):
            interact = {}
        title = first_value(detail, "title", "displayTitle", "name", default="") or note.title
        content = first_value(detail, "desc", "description", "content", default="") or note.content
        if not content and not title:
            return
        author = first_value(user, "nickname", "nickName", "name", "userName", default=None)
        refreshed = self.normalizer.finalize_note(
            source=self.source_id,
            platform=self.cfg.platform_name,
            note_id=note.note_id,
            title=title,
            content=content,
            url=note.url or f"https://www.xiaohongshu.com/explore/{note.note_id}",
            author=author if author else None,
            author_hash=note.author_hash if not author else None,
            published_at=first_value(
                detail, "time", "publishTime", "lastUpdateTime", default=None
            )
            or note.published_at,
            liked=first_value(interact, "likedCount", "likeCount", default=None) or note.liked,
            collected=first_value(interact, "collectedCount", "collectCount", default=None)
            or note.collected,
            commented=first_value(interact, "commentCount", "commentsCount", default=None)
            or note.commented,
        )
        if refreshed is None:
            return
        for field in (
            "title",
            "content",
            "content_truncated",
            "url",
            "author_hash",
            "published_at",
            "liked",
            "collected",
            "commented",
            "content_hash",
        ):
            setattr(note, field, getattr(refreshed, field))

    @staticmethod
    def _extract_comment_items(payload: Any) -> list[Any] | None:
        """兼容 get_feed_detail 的 comments.list 结构与旧的 comments 列表结构。"""
        if isinstance(payload, dict):
            comments_obj = payload.get("comments")
            if isinstance(comments_obj, dict):
                if isinstance(comments_obj.get("list"), list):
                    return comments_obj["list"]
                nested = find_first_list(comments_obj, ("list", "comments", "items", "results", "data"))
                if nested is not None:
                    return nested
            elif isinstance(comments_obj, list):
                return comments_obj
            nested = find_first_list(payload, ("comments", "list", "items", "results", "data"))
            if nested is not None:
                return nested
        if isinstance(payload, list):
            return payload
        return find_record_list(
            payload,
            preferred_keys=("comments", "list", "items", "results", "data"),
            record_hints=("content", "commentId", "id", "likeCount"),
        )

    async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
        await self.client.connect()
        handle = self._handles.get(note_id, {})
        use_feed_detail = "get_feed_detail" in self.client.tool_names and (
            not self._allowlist or "get_feed_detail" in self._allowlist
        )
        if use_feed_detail:
            tool_name = "get_feed_detail"
            await self._ensure_tool(tool_name)
            properties = self.client.tool_properties(tool_name)
            param = self.client.pick_param(
                tool_name, ["feed_id", "note_id", "noteId", "id"], "feed_id"
            )
            xsec_token = str(handle.get("xsec_token") or "")
            if not xsec_token:
                raise AdapterError(
                    f"笔记 {note_id} 缺少 xsec_token，无法获取详情评论", ErrorType.SCHEMA_INVALID
                )
            args: dict[str, Any] = {param: note_id, "xsec_token": xsec_token}
            # 默认 load_all_comments=false 仅返回前 10 条一级评论，避免长滚动导致超时
            if "load_all_comments" in properties:
                args["load_all_comments"] = False
        else:
            tool_name = "get_comments"
            await self._ensure_tool(tool_name)
            properties = self.client.tool_properties(tool_name)
            param = self.client.pick_param(
                tool_name, ["feed_id", "note_id", "noteId", "id"], "feed_id"
            )
            args = {param: note_id}
            if "xsec_token" in properties and handle.get("xsec_token"):
                args["xsec_token"] = handle["xsec_token"]

        payload = await self.client.call_tool(tool_name, args, self.cfg.timeout_s)
        if use_feed_detail:
            self._backfill_note_detail(note_id, payload)
        raw_comments = self._extract_comment_items(payload)
        if raw_comments is None:
            if payload_error_text(payload):
                raise AdapterError(payload_error_text(payload)[:300], ErrorType.SCHEMA_INVALID)
            raw_comments = []
        raw_comments = [item for item in raw_comments if isinstance(item, dict)]
        self.stats.raw_comments += len(raw_comments)
        comments: list[Comment] = []
        for item in raw_comments:
            user = item.get("userInfo") or item.get("user") or item.get("user_info")
            author = None
            if isinstance(user, dict):
                author = first_value(user, "nickname", "nickName", "name", "userName", default=None)
            elif isinstance(user, str):
                author = user
            comment = self.normalizer.finalize_comment(
                source=self.source_id,
                platform=self.cfg.platform_name,
                note_id=note_id,
                comment_id=first_value(item, "id", "commentId", "comment_id", default=None),
                content=first_value(item, "content", "text", "note", default=""),
                like_count=first_value(item, "likeCount", "likedCount", "likes", "like_count", default=0),
                created_at=first_value(item, "createTime", "time", "createdAt", "created_at", default=None),
                author=author or first_value(item, "nickname", "userName", default=None),
            )
            if comment is None:
                self.stats.invalid_comments += 1
                continue
            comments.append(comment)
            if len(comments) >= max(0, limit):
                break
        return comments

    async def close(self) -> None:
        await self.client.close()
