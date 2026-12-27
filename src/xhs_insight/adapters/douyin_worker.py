"""抖音本地只读 worker：解析函数与 Playwright 浏览器流程。

抖音风控与签名变化快，页面选择器与接口路径需在 POC 阶段用真实登录态确认。
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote

from bs4 import BeautifulSoup

from ..config import SourceConfig
from .browser_worker import (
    AUTH_REQUIRED,
    BROWSER_UNAVAILABLE,
    CAPTCHA_REQUIRED,
    EMPTY_RESULT,
    POLICY_BLOCKED,
    PROFILE_BUSY,
    SCHEMA_INVALID,
    TIMEOUT,
    BrowserSession,
    BrowserWorkerError,
    browser_config,
    build_search_url,
    capture_qr_from_page,
    click_visible_text_button,
    open_browser_session,
    pace,
    validate_paging,
    visible_text_from_html,
)

DEFAULT_ALLOWED_HOSTS = ["www.douyin.com", "douyin.com"]
# 仅使用真正代表登录态的 Cookie；passport_csrf_token 等访客也会下发，不能作为登录依据
_LOGIN_COOKIE_NAMES = {"sessionid", "sessionid_ss", "sid_guard", "sid_tt"}
_CAPTCHA_HINTS = (
    "安全验证",
    "滑块验证",
    "人机验证",
    "完成验证",
    "验证码中间页",
    "验证中间页",
    "verify-center",
    "captcha",
)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_COUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(万|亿|w|W)?")
_VIDEO_RE = re.compile(r"/video/(\d+)")
_TIME_TOKEN_RE = (
    r"(?:刚刚|昨天|前天|"
    r"\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}日?(?:[ T]\d{1,2}:\d{2})?|"
    r"\d+\s*(?:秒|分钟|小时|天|周|月|年)前)"
)
_AUTHOR_SUFFIX_RE = re.compile(r"@\s*([^@\n]{1,30}?)\s+(" + _TIME_TOKEN_RE + r")\s*$")
_DURATION_PREFIX_RE = re.compile(r"^\s*(?:合集|直播|置顶|广告)?\s*\d{1,2}:\d{2}(?::\d{2})?\s*")
_COMMENT_TIME_RE = re.compile(
    r"^(?:刚刚|昨天|前天|\d+\s*(?:秒|分钟|小时|天|周|月|年)前)(?:\s*[·•]\s*.{1,20})?$"
)
# 新版搜索卡片没有评论数，详情页仅用于补齐 comment_count；限制次数避免超出单次搜索超时
_DETAIL_COUNT_ENRICH_LIMIT = 6
_AVATAR_SELECTORS = (
    "[data-e2e='user-avatar']",
    ".avatar--wR1l5",
    ".user-info-avatar",
)
_DOUYIN_QR_SELECTORS = (
    "[data-e2e='login-qrcode']",
    "[data-e2e='qrcode']",
    "[class*='qrcode'] canvas",
    "[class*='qrcode'] img",
    "[class*='qrcode']",
    "[class*='qr-code'] img",
    "[class*='qr-code']",
    "img[src*='qrcode']",
)


def _clean_text(value: Any) -> str:
    text = str(value or "")
    text = _TAG_RE.sub(" ", text)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    return _SPACE_RE.sub(" ", text).strip()


def parse_count_text(value: Any) -> int:
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = _clean_text(value)
    match = _COUNT_RE.search(text)
    if not match:
        return 0
    number = float(match.group(1))
    unit = (match.group(2) or "").lower()
    if unit in ("万", "w"):
        number *= 10000
    elif unit == "亿":
        number *= 100000000
    return max(0, int(number))


def _walk_json(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_json(child)


def _extract_json_scripts(html_text: str) -> list[Any]:
    payloads: list[Any] = []
    patterns = (
        r'<script[^>]*id=["\']RENDER_DATA["\'][^>]*>(.*?)</script>',
        r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        r'<script[^>]*id=["\']__INITIAL_STATE__["\'][^>]*>(.*?)</script>',
    )
    for pattern in patterns:
        match = re.search(pattern, html_text or "", re.S | re.I)
        if not match:
            continue
        raw = match.group(1).strip()
        if not raw:
            continue
        candidates = [raw]
        try:
            candidates.insert(0, unquote(html_lib.unescape(raw)))
        except Exception:  # noqa: BLE001
            pass
        for candidate in candidates:
            try:
                payloads.append(json.loads(candidate))
                break
            except ValueError:
                continue
    return payloads


def _first_int(item: dict[str, Any], *keys: str) -> int:
    for key in keys:
        if key in item and item[key] is not None:
            return parse_count_text(item[key])
    return 0


def _to_iso_from_ts(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        if ts > 0:
            try:
                return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            except (OSError, OverflowError, ValueError):
                return None
    text = _clean_text(value)
    return text or None


def _author_name(item: dict[str, Any]) -> str:
    author = item.get("author")
    if isinstance(author, dict):
        return _clean_text(author.get("nickname") or author.get("name") or author.get("unique_id") or "")
    if author:
        return _clean_text(author)
    return _clean_text(item.get("author_name") or item.get("nickname") or "")


def _raw_aweme_to_item(aweme: dict[str, Any]) -> dict[str, Any] | None:
    aweme_id = aweme.get("aweme_id") or aweme.get("awemeId") or aweme.get("id")
    if aweme_id is None or str(aweme_id).strip() == "":
        return None
    aweme_id_text = str(aweme_id).strip()
    if not aweme_id_text.isdigit():
        return None
    desc = _clean_text(aweme.get("desc") or aweme.get("description") or aweme.get("title") or "")
    stats = aweme.get("statistics") if isinstance(aweme.get("statistics"), dict) else {}
    if not stats and isinstance(aweme.get("stats"), dict):
        stats = aweme["stats"]
    like_count = _first_int(stats, "digg_count", "diggCount", "like_count", "likeCount") or _first_int(
        aweme, "digg_count", "like_count", "likeCount"
    )
    comment_count = _first_int(
        stats, "comment_count", "commentCount"
    ) or _first_int(aweme, "comment_count", "commentCount")
    share_count = _first_int(stats, "share_count", "shareCount") or _first_int(
        aweme, "share_count", "shareCount"
    )
    create_time = (
        aweme.get("create_time")
        or aweme.get("createTime")
        or aweme.get("publish_time")
    )
    url = aweme.get("share_url") or aweme.get("shareUrl") or f"https://www.douyin.com/video/{aweme_id_text}"
    return {
        "id": aweme_id_text,
        "title": desc[:80] or f"抖音视频 {aweme_id_text}",
        "content": desc,
        "author": _author_name(aweme),
        "url": str(url),
        "published_at": _to_iso_from_ts(create_time),
        "like_count": like_count,
        "comment_count": comment_count,
        "share_count": share_count,
        "content_type": "video",
    }


def _awemes_from_payloads(html_text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for payload in _extract_json_scripts(html_text):
        for node in _walk_json(payload):
            if not any(key in node for key in ("aweme_id", "awemeId")):
                continue
            item = _raw_aweme_to_item(node)
            if item is None or item["id"] in seen:
                continue
            if not item["title"]:
                continue
            seen.add(item["id"])
            items.append(item)
    return items


def _comments_from_payloads(html_text: str) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    seen: set[str] = set()
    for payload in _extract_json_scripts(html_text):
        for node in _walk_json(payload):
            if not ("cid" in node and ("text" in node or "content" in node)):
                continue
            parsed = _comment_from_dict(node)
            if parsed is None or parsed["id"] in seen:
                continue
            seen.add(parsed["id"])
            comments.append(parsed)
    return comments


def _comment_from_dict(item: dict[str, Any]) -> dict[str, Any] | None:
    content = _clean_text(item.get("text") or item.get("content") or "")
    if not content:
        return None
    raw_id = item.get("cid") or item.get("comment_id") or item.get("commentId") or item.get("id")
    author = ""
    user = item.get("user") or item.get("author")
    if isinstance(user, dict):
        author = _clean_text(user.get("nickname") or user.get("name") or "")
    elif user:
        author = _clean_text(user)
    if raw_id is None or str(raw_id).strip() == "":
        raw_id = "h" + hashlib.sha1(f"{author}|{content}".encode("utf-8")).hexdigest()[:16]
    return {
        "id": str(raw_id).strip(),
        "content": content,
        "author": author,
        "like_count": _first_int(item, "digg_count", "like_count", "likeCount", "diggCount"),
        "created_at": _to_iso_from_ts(
            item.get("create_time") or item.get("createTime") or item.get("created_at")
        ),
    }


def _find_card(link: Any) -> Any:
    node = link
    best = None
    for _ in range(6):
        if node is None:
            break
        node = getattr(node, "parent", None)
        if node is None:
            break
        if getattr(node, "name", "") in ("body", "html", "[document]"):
            break
        try:
            text = node.get_text(" ", strip=True)
        except Exception:  # noqa: BLE001
            continue
        if len(text) < 10:
            continue
        if len(text) > 2500:
            break
        best = node
        classes = " ".join(node.get("class") or []) + " " + str(node.get("id") or "")
        if re.search(r"(video|search|card|result|item)", classes, re.I):
            return node
    return best or link


def _normalize_douyin_url(href: str) -> str:
    text = str(href or "").strip()
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("/"):
        return "https://www.douyin.com" + text
    return text


def _parse_published_from_text(text: str) -> str | None:
    match = re.search(r"(20\d{2}[-年/.]\d{1,2}[-月/.]\d{1,2})", text)
    if match:
        raw = match.group(1).replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-").replace(".", "-")
        parts = raw.split("-")
        if len(parts) == 3:
            try:
                return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}T00:00:00+08:00"
            except ValueError:
                return None
    return None


def _parse_datetime_from_text(text: str) -> str | None:
    """解析「发布时间：2026-10-21 17:44」等绝对时间，返回带 +08:00 的 ISO 时间。"""
    raw = _clean_text(text)
    match = re.search(
        r"(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})日?(?:[ T](\d{1,2}):(\d{2}))?",
        raw,
    )
    if not match:
        return None
    try:
        dt = datetime(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4) or 0),
            int(match.group(5) or 0),
            tzinfo=timezone(timedelta(hours=8)),
        )
    except ValueError:
        return None
    return dt.isoformat()


def _relative_time_to_iso(value: Any, *, now: datetime | None = None) -> str | None:
    """把抖音「2月前/3天前/刚刚/昨天」等相对时间尽量换算为 ISO 时间；无法识别返回 None。"""
    text = _clean_text(value)
    if not text:
        return None
    absolute = _parse_datetime_from_text(text)
    if absolute:
        return absolute
    tz = timezone(timedelta(hours=8))
    current = now or datetime.now(tz)
    if current.tzinfo is None:
        current = current.replace(tzinfo=tz)
    current = current.astimezone(tz).replace(microsecond=0)
    if text.startswith("刚刚"):
        return current.isoformat()
    if text.startswith("昨天"):
        return (current - timedelta(days=1)).isoformat()
    if text.startswith("前天"):
        return (current - timedelta(days=2)).isoformat()
    match = re.match(r"(\d+)\s*(秒|分钟|小时|天|周|月|年)前", text)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2)
    delta = {
        "秒": timedelta(seconds=amount),
        "分钟": timedelta(minutes=amount),
        "小时": timedelta(hours=amount),
        "天": timedelta(days=amount),
        "周": timedelta(weeks=amount),
        "月": timedelta(days=30 * amount),
        "年": timedelta(days=365 * amount),
    }[unit]
    return (current - delta).isoformat()


def _split_search_card_text(card_text: str) -> dict[str, Any]:
    """拆解新版抖音搜索卡片文本。

    实测卡片文本形如「26:51 4550 标题/描述... @作者 2月前」或「合集 03:15 1538 ...」，
    需要去掉开头时长+点赞数与末尾 @作者+时间，剩下的才是标题/描述。
    """
    text = _clean_text(card_text)
    result: dict[str, Any] = {
        "title": text,
        "author": "",
        "like_count": 0,
        "published_at": None,
        "has_duration": False,
    }
    suffix = _AUTHOR_SUFFIX_RE.search(text)
    if suffix:
        result["author"] = _clean_text(suffix.group(1))
        result["published_at"] = _relative_time_to_iso(suffix.group(2))
        text = text[: suffix.start()].strip()
    duration_match = _DURATION_PREFIX_RE.match(text)
    if duration_match:
        result["has_duration"] = True
        rest = text[duration_match.end():]
        like_match = re.match(r"(\d[\d,.]*\s*[万亿wW]?)(?:\s+|$)", rest)
        if like_match:
            result["like_count"] = parse_count_text(like_match.group(1))
            rest = rest[like_match.end():]
        text = rest.strip()
    result["title"] = text
    return result


def parse_search_html(html_text: str, *, limit: int = 15) -> list[dict[str, Any]]:
    """解析抖音搜索结果页，优先内嵌 JSON，其次通用视频链接卡片。"""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(item: dict[str, Any] | None) -> None:
        if not item:
            return
        if item["id"] in seen:
            return
        if not str(item.get("content") or "").strip():
            return
        seen.add(item["id"])
        items.append(item)

    for item in _awemes_from_payloads(html_text):
        add(item)

    soup = BeautifulSoup(html_text or "", "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    for anchor in soup.find_all("a", href=True):
        href = _normalize_douyin_url(str(anchor.get("href") or ""))
        match = _VIDEO_RE.search(href)
        if not match:
            continue
        aweme_id = match.group(1)
        card = _find_card(anchor)
        card_text = _clean_text(card.get_text(" ", strip=True) if card else "")
        selector_title = ""
        img_alt = ""
        if card:
            for selector in ("h3", "h2", "p", "[class*='title']", "[class*='desc']"):
                try:
                    node = card.select_one(selector)
                except Exception:  # noqa: BLE001
                    node = None
                if node is not None:
                    selector_title = _clean_text(node.get_text(" ", strip=True))
                    if selector_title:
                        break
            if not selector_title:
                img = card.find("img")
                if img is not None:
                    img_alt = _clean_text(img.get("alt") or "")
        card_info = _split_search_card_text(card_text) if card_text else {
            "title": "",
            "author": "",
            "like_count": 0,
            "published_at": None,
            "has_duration": False,
        }
        if selector_title:
            content_text = selector_title
        else:
            content_text = (
                card_info["title"]
                or img_alt
                or _clean_text(anchor.get_text(" ", strip=True))
                or f"抖音视频 {aweme_id}"
            )
        author = ""
        if card:
            for link in card.find_all("a", href=True):
                link_href = str(link.get("href") or "")
                if "/user/" in link_href:
                    author = _clean_text(link.get_text(" ", strip=True))
                    if author:
                        break
        if not author:
            author = str(card_info.get("author") or "")
        if card_info.get("has_duration") or card_info.get("author"):
            # 新版卡片：时长前缀后的独立计数才是点赞数，不能把头部的时长当点赞
            like_count = int(card_info.get("like_count") or 0)
        else:
            like_match = re.search(r"(\d[\d,.]*\s*[万亿wW]?)\s*(?:点赞|赞)?", card_text)
            like_count = parse_count_text(like_match.group(1)) if like_match else 0
        comment_match = re.search(r"(\d[\d,.]*\s*[万亿wW]?)\s*评论", card_text)
        combined_text = "".join(part for part in (card_text, content_text) if part)
        add(
            {
                "id": aweme_id,
                "title": content_text[:80],
                "content": content_text,
                "author": author,
                "url": f"https://www.douyin.com/video/{aweme_id}",
                "published_at": card_info.get("published_at")
                or _parse_published_from_text(combined_text),
                "like_count": like_count,
                "comment_count": parse_count_text(comment_match.group(1)) if comment_match else 0,
                "share_count": 0,
                "content_type": "video",
            }
        )
        if len(items) >= max(limit * 2, limit + 5):
            break
    return items[: max(limit, 0)]


def _merge_detail_dom(soup: BeautifulSoup, updated: dict[str, Any]) -> None:
    """从新版抖音详情页 DOM 提取标题、作者、发布时间与互动计数。"""
    info = soup.select_one("[data-e2e='detail-video-info']")
    desc_text = ""
    if info is not None:
        dom_id = str(info.get("data-e2e-aweme-id") or "").strip()
        current_id = str(updated.get("id") or "").strip()
        if dom_id and current_id and dom_id != current_id:
            return
        title_node = info.find("h1")
        if title_node is not None:
            desc_text = _clean_text(title_node.get_text(" ", strip=True))
    if not desc_text:
        h1 = soup.find("h1")
        if h1 is not None:
            desc_text = _clean_text(h1.get_text(" ", strip=True))
    if desc_text:
        existing_content = str(updated.get("content") or "").strip()
        if not existing_content or len(desc_text) >= len(existing_content):
            updated["content"] = desc_text[:2000]
        if not str(updated.get("title") or "").strip() or info is not None:
            updated["title"] = desc_text[:80]

    author_box = soup.select_one("[data-e2e='user-info']") or info
    if author_box is not None:
        for link in author_box.find_all("a", href=True):
            if "/user/" not in str(link.get("href") or ""):
                continue
            name = _clean_text(link.get_text(" ", strip=True))
            name = re.sub(r"\s*作者\s*$", "", name).strip()
            if name:
                updated["author"] = name
                break

    def _stat(selectors: tuple[str, ...]) -> int:
        for selector in selectors:
            node = soup.select_one(selector)
            if node is None:
                continue
            value = parse_count_text(node.get_text(" ", strip=True))
            if value > 0:
                return value
        return 0

    like_count = _stat(("[data-e2e='video-player-digg']",))
    if like_count:
        updated["like_count"] = like_count
    comment_count = _stat(("[data-e2e='feed-comment-icon']", "[data-e2e='comment-count']"))
    if comment_count:
        updated["comment_count"] = comment_count
    share_count = _stat(("[data-e2e='video-player-share']",))
    if share_count:
        updated["share_count"] = share_count

    time_node = soup.select_one("[data-e2e='detail-video-publish-time']")
    if time_node is not None:
        published = _parse_datetime_from_text(time_node.get_text(" ", strip=True))
        if published:
            updated["published_at"] = published


def parse_detail_html(html_text: str, item: dict[str, Any]) -> dict[str, Any]:
    updated = dict(item)
    aweme_id = str(updated.get("id") or "")
    for candidate in _awemes_from_payloads(html_text):
        if candidate.get("id") == aweme_id:
            merged = dict(updated)
            for key, value in candidate.items():
                if value not in (None, "", 0) or key not in merged:
                    merged[key] = value
            if not str(merged.get("content") or "").strip():
                merged["content"] = merged.get("title") or ""
            return merged
    soup = BeautifulSoup(html_text or "", "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    _merge_detail_dom(soup, updated)
    meta = soup.find("meta", attrs={"property": "og:description"}) or soup.find(
        "meta", attrs={"name": "description"}
    )
    if meta and meta.get("content"):
        text = _clean_text(meta.get("content"))
        if text and not str(updated.get("content") or "").strip():
            updated["content"] = text[:2000]
            if not updated.get("title"):
                updated["title"] = text[:80]
    return updated


def parse_comments_payload(payload: Any) -> tuple[list[dict[str, Any]], bool]:
    data_list: list[Any] = []
    has_more = False
    if isinstance(payload, list):
        data_list = payload
    elif isinstance(payload, dict):
        for key in ("comments", "data", "items"):
            if isinstance(payload.get(key), list):
                data_list = payload[key]
                break
        has_more = bool(payload.get("has_more") or payload.get("hasMore"))
    comments: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in data_list:
        if not isinstance(raw, dict):
            continue
        parsed = _comment_from_dict(raw)
        if parsed is None or parsed["id"] in seen:
            continue
        seen.add(parsed["id"])
        comments.append(parsed)
    return comments, has_more


def parse_comments_html(html_text: str, content_id: str) -> list[dict[str, Any]]:
    comments = _comments_from_payloads(html_text)
    seen = {item["id"] for item in comments}
    soup = BeautifulSoup(html_text or "", "html.parser")
    nodes: list[Any] = []
    for selector in (
        "[data-e2e='comment-item']",
        "[data-e2e='comment-list-item']",
        "[class*='CommentItem']",
        "[class*='comment-item']",
    ):
        try:
            found = soup.select(selector)
        except Exception:  # noqa: BLE001
            found = []
        if found:
            nodes = found
            break
    for node in nodes:
        raw_text = _clean_text(node.get_text(" ", strip=True))
        raw_id = node.get("data-cid") or node.get("data-id") or node.get("id")
        # 逐条在独立树上处理，避免嵌套回复子节点被父评论拆解时破坏原始列表
        tree = BeautifulSoup(str(node), "html.parser")
        root = tree.find(True)
        if root is None:
            continue

        author = ""
        link = root.find("a", href=re.compile(r"/user/"))
        if link is not None:
            author = _clean_text(link.get_text(" ", strip=True))
            author = re.sub(r"\s*作者\s*$", "", author).strip()

        # 旧版语义选择器优先；新版 DOM 类名混淆，改用结构清理后的剩余文本
        content = ""
        content_node = None
        for selector in (
            "[data-e2e='comment-level-1']",
            "[class*='comment-content']",
            "[class*='CommentContent']",
            ".comment-content",
        ):
            try:
                content_node = root.select_one(selector)
            except Exception:  # noqa: BLE001
                content_node = None
            if content_node is not None:
                break
        if content_node is not None:
            content = _clean_text(content_node.get_text(" ", strip=True))
            content_node.decompose()

        like_count = 0
        stats_node = root.select_one("[class*='comment-item-stats-container']")
        if stats_node is not None:
            stats_text = _clean_text(stats_node.get_text(" ", strip=True))
            like_match = re.search(r"(\d[\d,.]*\s*[万亿wW]?)", stats_text)
            if like_match:
                like_count = parse_count_text(like_match.group(1))

        created = None
        time_node = root.find("time")
        if time_node is not None:
            created = str(
                time_node.get("datetime") or time_node.get_text(" ", strip=True)
            ).strip() or None

        # 移除头像、作者信息、更多按钮、点赞统计、回复容器和嵌套评论，只留下正文与时间
        for selector in (
            "[class*='comment-item-avatar']",
            "[class*='comment-item-info-wrap']",
            "[data-e2e='video-comment-more']",
            "[class*='comment-item-stats-container']",
            "[class*='replyContainer']",
        ):
            try:
                extras = list(root.select(selector))
            except Exception:  # noqa: BLE001
                extras = []
            for extra in extras:
                extra.decompose()
        try:
            nested_nodes = list(root.select("[data-e2e='comment-item']"))
        except Exception:  # noqa: BLE001
            nested_nodes = []
        for nested in nested_nodes:
            if nested is not root:
                nested.decompose()
        if created is None:
            for candidate in reversed(root.find_all(["span", "div"])):
                text = _clean_text(candidate.get_text(" ", strip=True))
                if text and len(text) <= 24 and _COMMENT_TIME_RE.match(text):
                    created = text
                    candidate.decompose()
                    break
        if not content:
            content = _clean_text(root.get_text(" ", strip=True))
        if not content:
            content = raw_text
        if not content:
            continue
        if stats_node is None and content:
            # 旧版 DOM 没有独立统计容器：去掉正文后剩余文本中的第一个数字视为点赞数
            fallback_text = raw_text.replace(content, " ") if content in raw_text else raw_text
            like_match = re.search(r"(\d[\d,.]*\s*[万亿wW]?)", fallback_text)
            if like_match:
                like_count = parse_count_text(like_match.group(1))
        if not raw_id:
            raw_id = "h" + hashlib.sha1(f"{author}|{content}".encode("utf-8")).hexdigest()[:16]
        comment_id = str(raw_id)
        if comment_id in seen:
            continue
        seen.add(comment_id)
        comments.append(
            {
                "id": comment_id,
                "content": content,
                "author": author,
                "like_count": like_count,
                "created_at": created,
            }
        )
    return comments


def detect_block(html_text: str, url: str = "") -> None:
    lowered_url = str(url or "").lower()
    visible = visible_text_from_html(html_text).lower()
    if any(hint.lower() in visible for hint in _CAPTCHA_HINTS) or "captcha" in lowered_url or "/verify" in lowered_url:
        raise BrowserWorkerError(CAPTCHA_REQUIRED, "抖音页面出现安全验证，请人工处理后再试")
    if "passport.douyin" in lowered_url or "/login" in lowered_url:
        raise BrowserWorkerError(AUTH_REQUIRED, "抖音登录已失效，请在健康页重新打开登录窗口")


def douyin_logged_in_html(html_text: str) -> bool:
    soup = BeautifulSoup(html_text or "", "html.parser")
    for selector in _AVATAR_SELECTORS:
        try:
            if soup.select_one(selector):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def cookies_logged_in(cookies: list[dict[str, Any]]) -> bool:
    names = {str(item.get("name") or "") for item in cookies or []}
    return bool(names & _LOGIN_COOKIE_NAMES)


class DouyinWorker:
    def __init__(self, source: SourceConfig, *, base_dir: Path | None = None) -> None:
        self.source = source
        self.base_dir = base_dir
        cfg = browser_config(source)
        if not cfg.allowed_hosts:
            cfg = cfg.model_copy(update={"allowed_hosts": list(DEFAULT_ALLOWED_HOSTS)})
        self.source = source.model_copy(update={"browser": cfg})
        self.config = cfg
        self._login_session: BrowserSession | None = None
        self._login_payload: dict[str, Any] | None = None

    async def _open_session(
        self,
        *,
        headless: bool = True,
        login_mode: bool = False,
        launch_mode: str = "persistent",
    ) -> BrowserSession:
        return await open_browser_session(
            self.source,
            "douyin",
            base_dir=self.base_dir,
            headless=headless,
            login_mode=login_mode,
            launch_mode=launch_mode,
        )

    def _collection_attempts(self) -> list[tuple[str, bool]]:
        """只读采集尝试顺序：优先 CDP（复用系统已登录浏览器），失败再降级持久化上下文。"""
        attempts: list[tuple[str, bool]] = [("cdp", False)]
        headless = bool(self.config.headless)
        attempts.append(("persistent", headless))
        if headless:
            attempts.append(("persistent", False))
        return attempts

    async def close(self) -> None:
        session = self._login_session
        self._login_session = None
        self._login_payload = None
        if session is not None:
            await session.close()

    async def _goto(self, page: Any, url: str) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=self.config.navigation_timeout_s * 1000)
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if "Timeout" in name:
                raise BrowserWorkerError(TIMEOUT, f"打开抖音页面超时：{url[:80]}") from exc
            raise BrowserWorkerError(BROWSER_UNAVAILABLE, f"打开抖音页面失败：{name}") from exc

    async def _wait_page(self, page: Any, ms: int) -> None:
        try:
            await page.wait_for_timeout(ms)
        except Exception:  # noqa: BLE001
            pass

    async def _wait_selector(self, page: Any, selector: str, timeout_ms: int) -> bool:
        waiter = getattr(page, "wait_for_selector", None)
        if not callable(waiter):
            return False
        try:
            await waiter(selector, timeout=timeout_ms)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _wait_search_ready(self, page: Any, *, is_cdp: bool) -> None:
        if is_cdp:
            # CDP 下页面要等前端渲染出结果卡片，约 5-7 秒；先等视频链接出现再解析
            await self._wait_selector(page, 'a[href*="/video/"]', 9000)
            await self._wait_page(page, 700)
        else:
            await self._wait_page(page, 1000)

    async def _cookies_logged_in(self, session: BrowserSession) -> bool:
        try:
            cookies = await session.cookies()
        except Exception:  # noqa: BLE001
            cookies = []
        return cookies_logged_in(cookies)

    async def _captcha_visible(self, page: Any) -> bool:
        url = str(getattr(page, "url", "")).lower()
        if "captcha" in url or "/verify" in url:
            return True
        try:
            html = await page.content()
        except Exception:  # noqa: BLE001
            html = ""
        visible = visible_text_from_html(html).lower()
        return any(hint.lower() in visible for hint in _CAPTCHA_HINTS)

    async def _page_logged_in(self, page: Any, session: BrowserSession) -> bool:
        try:
            cookies = await session.cookies()
        except Exception:  # noqa: BLE001
            cookies = []
        if cookies_logged_in(cookies):
            return True
        try:
            html = await page.content()
        except Exception:  # noqa: BLE001
            html = ""
        return douyin_logged_in_html(html)

    async def session_status(self) -> dict[str, Any]:
        async with await self._open_session(headless=True) as session:
            cookies = await session.cookies()
            if cookies_logged_in(cookies):
                return {
                    "logged_in": True,
                    "detail": "已登录，可进行抖音只读采集（仍受平台频率限制）",
                }
            page = await session.first_page()
            await self._goto(page, "https://www.douyin.com/")
            try:
                await page.wait_for_timeout(700)
            except Exception:  # noqa: BLE001
                pass
            logged_in = await self._page_logged_in(page, session)
            html = await page.content() if hasattr(page, "content") else ""
            blocked = any(hint.lower() in visible_text_from_html(html).lower() for hint in _CAPTCHA_HINTS)
            return {
                "logged_in": bool(logged_in),
                "detail": (
                    "已登录，可进行抖音只读采集（仍受平台频率限制）"
                    if logged_in
                    else ("检测到抖音安全验证，请打开登录窗口人工处理"
                          if blocked
                          else "未登录或登录已失效：请在健康页打开登录窗口扫码")
                ),
            }

    async def login_start(self) -> dict[str, Any]:
        if self._login_session is not None and self._login_payload is not None:
            return dict(self._login_payload)

        fallback_reason = ""
        headless = await self._open_session(headless=True, login_mode=True)
        keep_headless = False
        try:
            await headless.start()
            if await self._cookies_logged_in(headless):
                await headless.close()
                return {"status": "already_logged_in", "message": "抖音已登录，无需重复登录"}
            page = await headless.first_page()
            await self._goto(page, "https://www.douyin.com/")
            await self._wait_page(page, 1500)
            if await self._page_logged_in(page, headless):
                await headless.close()
                return {"status": "already_logged_in", "message": "抖音已登录，无需重复登录"}
            if await self._captcha_visible(page):
                fallback_reason = "检测到抖音安全验证"
            else:
                await click_visible_text_button(page, ("登录", "立即登录"))
                await self._wait_page(page, 1200)
                if await self._captcha_visible(page):
                    fallback_reason = "检测到抖音安全验证"
                else:
                    image = await capture_qr_from_page(page, _DOUYIN_QR_SELECTORS)
                    if image:
                        self._login_session = headless
                        keep_headless = True
                        payload = {
                            "status": "opened",
                            "mode": "web_qr",
                            "image": image,
                            "message": "请使用抖音 App 扫码登录（二维码已在页面内展示）",
                        }
                        self._login_payload = dict(payload)
                        return payload
                    fallback_reason = "未能在抖音登录页提取二维码"
        except BrowserWorkerError as exc:
            if exc.code in (BROWSER_UNAVAILABLE, PROFILE_BUSY):
                raise
            fallback_reason = exc.message or "抖音登录页加载失败"
        except Exception as exc:  # noqa: BLE001
            fallback_reason = f"抖音登录页加载失败：{type(exc).__name__}"
        finally:
            if not keep_headless:
                await headless.close()

        session = await self._open_session(headless=False, login_mode=True)
        try:
            await session.start()
            if await self._cookies_logged_in(session):
                await session.close()
                return {"status": "already_logged_in", "message": "抖音已登录，无需重复登录"}
            page = await session.first_page()
            await self._goto(page, "https://www.douyin.com/")
            await self._wait_page(page, 800)
            if await self._page_logged_in(page, session):
                await session.close()
                return {"status": "already_logged_in", "message": "抖音已登录，无需重复登录"}
            self._login_session = session
            message = "已打开抖音浏览器登录窗口，请在浏览器中点击登录并扫码确认；如出现验证码请在窗口内手动完成"
            if fallback_reason:
                message = f"{fallback_reason}，已切换为抖音浏览器登录窗口，请在窗口内完成验证并登录"
            payload = {
                "status": "opened",
                "mode": "browser_window",
                "image": "",
                "message": message,
            }
            self._login_payload = dict(payload)
            return payload
        except Exception:
            await session.close()
            raise

    async def login_status(self) -> dict[str, Any]:
        session = self._login_session
        if session is None:
            return {"status": "pending", "logged_in": False, "message": "请先打开抖音登录窗口"}
        mode = str((self._login_payload or {}).get("mode") or "browser_window")
        try:
            page = await session.first_page()
            if await self._page_logged_in(page, session):
                await self.close()
                return {
                    "status": "ok",
                    "logged_in": True,
                    "message": "抖音登录成功，登录态已保存在本机 Profile",
                }
            html = await page.content() if hasattr(page, "content") else ""
            visible = visible_text_from_html(html).lower()
            if any(hint.lower() in visible for hint in _CAPTCHA_HINTS):
                if mode == "web_qr":
                    await self.close()
                    return {
                        "status": "error",
                        "logged_in": False,
                        "message": "检测到抖音安全验证，请重新点击登录打开浏览器窗口完成验证",
                    }
                return {
                    "status": "pending",
                    "logged_in": False,
                    "message": "检测到抖音安全验证，请在浏览器窗口中手动完成后继续等待…",
                }
            return {
                "status": "pending",
                "logged_in": False,
                "message": (
                    "等待完成抖音扫码登录…"
                    if mode == "web_qr"
                    else "等待在浏览器窗口中完成抖音登录…"
                ),
            }
        except Exception as exc:  # noqa: BLE001
            await self.close()
            return {
                "status": "error",
                "logged_in": False,
                "message": f"检查抖音登录状态失败：{type(exc).__name__}",
            }

    async def _search_with_session(
        self,
        session: BrowserSession,
        keyword_text: str,
        max_items: int,
        page_num: int,
    ) -> dict[str, Any]:
        tab = await session.first_page()
        is_cdp = getattr(session, "active_launch_mode", "persistent") == "cdp"
        await self._goto(tab, build_search_url("douyin", keyword_text))
        await self._wait_search_ready(tab, is_cdp=is_cdp)
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        stagnant = 0
        for round_index in range(self.config.max_scrolls + 1):
            html = await tab.content()
            detect_block(html, str(getattr(tab, "url", "")))
            parsed = parse_search_html(html, limit=max_items)
            added = 0
            for item in parsed:
                key = str(item.get("id") or "")
                if key and key not in seen:
                    seen.add(key)
                    collected.append(item)
                    added += 1
            if len(collected) >= max_items:
                break
            if round_index > 0 and added == 0:
                stagnant += 1
                if stagnant >= 2:
                    break
            try:
                await tab.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            except Exception:  # noqa: BLE001
                pass
            await pace(self.config)
        enriched: list[dict[str, Any]] = []
        detail_blocked = 0
        skip_details = False
        count_only_visits = 0
        for item in collected[:max_items]:
            content_missing = not str(item.get("content") or "").strip()
            count_missing = not item.get("comment_count")
            need_detail = content_missing or (
                count_missing and count_only_visits < _DETAIL_COUNT_ENRICH_LIMIT
            )
            if not skip_details and need_detail:
                detail_url = str(item.get("url") or "")
                if detail_url:
                    if count_missing and not content_missing:
                        count_only_visits += 1
                    try:
                        await self._goto(tab, detail_url)
                        await pace(self.config)
                        detail_html = await tab.content()
                        detect_block(detail_html, str(getattr(tab, "url", "")))
                        item = parse_detail_html(detail_html, item)
                    except BrowserWorkerError as exc:
                        detail_blocked += 1
                        if exc.code in (AUTH_REQUIRED, CAPTCHA_REQUIRED, POLICY_BLOCKED):
                            # 单条详情受限不能丢弃已拿到的搜索结果，跳过后续详情补齐
                            skip_details = True
            if not str(item.get("content") or "").strip():
                continue
            enriched.append(item)
        if not enriched:
            if not await self._page_logged_in(tab, session):
                raise BrowserWorkerError(
                    AUTH_REQUIRED, "抖音未登录或登录已失效，请在健康页打开登录窗口"
                )
            raise BrowserWorkerError(EMPTY_RESULT, f"抖音关键词「{keyword_text}」未获取到有效内容")
        return {
            "items": enriched,
            "page": page_num,
            "has_more": len(collected) >= max_items,
            "detail_blocked": detail_blocked,
            "readonly_guard": session.readonly_stats(),
        }

    async def search_content(self, keyword: str, limit: int = 15, page: int = 1) -> dict[str, Any]:
        keyword_text = str(keyword or "").strip()
        if not keyword_text:
            raise BrowserWorkerError(SCHEMA_INVALID, "keyword 不能为空")
        max_items, page_num = validate_paging(limit, page)
        last_error: BrowserWorkerError | None = None
        for launch_mode, headless in self._collection_attempts():
            try:
                async with await self._open_session(
                    headless=headless, launch_mode=launch_mode
                ) as session:
                    return await self._search_with_session(session, keyword_text, max_items, page_num)
            except BrowserWorkerError as exc:
                last_error = exc
                if exc.code in (PROFILE_BUSY, AUTH_REQUIRED, SCHEMA_INVALID):
                    raise
                if launch_mode == "cdp":
                    # CDP 不可用/遇到验证时保留原有持久化 headless/headed 降级路径
                    continue
                if headless and exc.code in (
                    POLICY_BLOCKED,
                    CAPTCHA_REQUIRED,
                    BROWSER_UNAVAILABLE,
                    TIMEOUT,
                ):
                    continue
                raise
        if last_error is not None:
            raise last_error
        raise BrowserWorkerError(EMPTY_RESULT, "抖音搜索没有返回结果")

    async def _click_comment_icon(self, tab: Any) -> None:
        for selector in (
            "[data-e2e='feed-comment-icon']",
            "[data-e2e='comment-icon']",
            "[data-e2e='video-comment-icon']",
        ):
            try:
                button = await tab.query_selector(selector)
            except Exception:  # noqa: BLE001
                button = None
            if button is None:
                continue
            try:
                await button.click(timeout=2500)
            except Exception:  # noqa: BLE001
                # 实测图标可能被浮层遮挡或不可见，改用脚本触发点击打开评论区
                try:
                    await tab.evaluate(
                        """(selector) => {
                            const el = document.querySelector(selector);
                            if (el) el.click();
                        }""",
                        selector,
                    )
                except Exception:  # noqa: BLE001
                    pass
            await self._wait_page(tab, 700)
            return

    async def _scroll_comments(self, tab: Any) -> None:
        try:
            await tab.evaluate(
                """() => {
                    const list = document.querySelector("[data-e2e='comment-list']");
                    if (list) list.scrollTop = list.scrollHeight;
                    window.scrollTo(0, document.body.scrollHeight);
                }"""
            )
        except Exception:  # noqa: BLE001
            pass

    async def _comments_with_session(
        self,
        session: BrowserSession,
        *,
        aweme_id: str,
        content_id: str,
        endpoint: str,
        max_items: int,
        page_num: int,
    ) -> dict[str, Any]:
        tab = await session.first_page()
        is_cdp = getattr(session, "active_launch_mode", "persistent") == "cdp"
        detail_url = f"https://www.douyin.com/video/{aweme_id}"
        await self._goto(tab, detail_url)
        if is_cdp:
            await self._wait_selector(
                tab,
                "[data-e2e='feed-comment-icon'], [data-e2e='detail-video-info'], [data-e2e='comment-item']",
                9000,
            )
            await self._wait_page(tab, 800)
        else:
            await self._wait_page(tab, 1200)
        html = await tab.content()
        detect_block(html, str(getattr(tab, "url", "")))
        await self._click_comment_icon(tab)
        await self._wait_selector(
            tab,
            "[data-e2e='comment-item'], [data-e2e='comment-list-item']",
            5000 if is_cdp else 1500,
        )
        result: dict[str, Any] | None = None
        try:
            fetched = await tab.evaluate(
                """async ({url}) => {
                    try {
                        const resp = await fetch(url, {credentials: 'include', headers: {'accept': 'application/json'}});
                        return {status: resp.status, text: await resp.text()};
                    } catch (err) {
                        return {status: 0, text: String(err)};
                    }
                }""",
                {"url": endpoint},
            )
            if isinstance(fetched, dict) and int(fetched.get("status") or 0) == 200:
                payload = json.loads(str(fetched.get("text") or "{}"))
                items, has_more = parse_comments_payload(payload)
                # 评论接口缺签名时可能返回 200 但无 comments，不能因此跳过 DOM 兜底
                if items:
                    result = {"items": items[:max_items], "page": page_num, "has_more": has_more}
        except Exception:  # noqa: BLE001
            result = None
        if result is None:
            try:
                html = await tab.content()
                detect_block(html, str(getattr(tab, "url", "")))
                items = parse_comments_html(html, content_id)
                if len(items) < max_items:
                    # 首屏不足时滚动评论区加载一页再解析一次
                    await self._scroll_comments(tab)
                    await self._wait_page(tab, 1200 if is_cdp else 700)
                    html_after = await tab.content()
                    detect_block(html_after, str(getattr(tab, "url", "")))
                    merged: list[dict[str, Any]] = []
                    seen_ids: set[str] = set()
                    for item in list(items) + list(parse_comments_html(html_after, content_id)):
                        key = str(item.get("id") or "")
                        if key and key not in seen_ids:
                            seen_ids.add(key)
                            merged.append(item)
                    items = merged
                result = {"items": items[:max_items], "page": page_num, "has_more": False}
            except BrowserWorkerError as exc:
                if exc.code in (AUTH_REQUIRED, CAPTCHA_REQUIRED, POLICY_BLOCKED):
                    raise
                result = {"items": [], "page": page_num, "has_more": False}
        result["readonly_guard"] = session.readonly_stats()
        return result

    async def get_comments(self, content_id: str, limit: int = 20, page: int = 1) -> dict[str, Any]:
        max_items, page_num = validate_paging(limit, page)
        raw = str(content_id or "").strip()
        match = re.match(r"^(?:douyin:)?(\d+)$", raw)
        if not match:
            raise BrowserWorkerError(
                SCHEMA_INVALID,
                "content_id 不合法，应形如 douyin:7300000000000000000 或数字 ID",
            )
        aweme_id = match.group(1)
        cursor = max(0, (page_num - 1) * max_items)
        endpoint = (
            "https://www.douyin.com/aweme/v1/web/comment/list/"
            f"?aweme_id={aweme_id}&cursor={cursor}&count={max_items}"
        )
        last_error: BrowserWorkerError | None = None
        for launch_mode, headless in self._collection_attempts():
            try:
                async with await self._open_session(
                    headless=headless, launch_mode=launch_mode
                ) as session:
                    return await self._comments_with_session(
                        session,
                        aweme_id=aweme_id,
                        content_id=content_id,
                        endpoint=endpoint,
                        max_items=max_items,
                        page_num=page_num,
                    )
            except BrowserWorkerError as exc:
                last_error = exc
                if exc.code in (PROFILE_BUSY, AUTH_REQUIRED, SCHEMA_INVALID):
                    raise
                retryable = exc.code in (
                    POLICY_BLOCKED,
                    CAPTCHA_REQUIRED,
                    BROWSER_UNAVAILABLE,
                    TIMEOUT,
                    EMPTY_RESULT,
                )
                if launch_mode == "cdp":
                    if retryable:
                        continue
                    raise
                if headless and retryable:
                    continue
                if exc.code in (POLICY_BLOCKED, CAPTCHA_REQUIRED):
                    # 由循环结束后的统一处理返回空结果，跳过该视频评论
                    continue
                raise
        if last_error is not None:
            if last_error.code in (CAPTCHA_REQUIRED, POLICY_BLOCKED):
                # 单条视频详情受限时跳过其评论，避免中断其他视频的评论抓取
                return {
                    "items": [],
                    "page": page_num,
                    "has_more": False,
                    "blocked": True,
                    "readonly_guard": {
                        "blocked_requests": 0,
                        "blocked_writes": 0,
                        "blocked_write_methods": [],
                    },
                }
            raise last_error
        raise BrowserWorkerError(EMPTY_RESULT, "抖音评论没有返回结果")
