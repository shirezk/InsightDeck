"""知乎本地只读 worker：解析函数与 Playwright 浏览器流程。

解析函数与浏览器解耦，可使用脱敏 HTML/JSON 夹具在无浏览器环境测试；
真实页面选择器与接口路径需在 POC 阶段用登录账号确认。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from bs4 import BeautifulSoup

from ..config import SourceConfig
from .browser_worker import (
    AUTH_REQUIRED,
    BROWSER_UNAVAILABLE,
    CAPTCHA_REQUIRED,
    EMPTY_RESULT,
    POLICY_BLOCKED,
    SCHEMA_INVALID,
    TIMEOUT,
    BrowserSession,
    BrowserWorkerError,
    browser_config,
    build_search_url,
    capture_qr_from_page,
    open_browser_session,
    pace,
    validate_paging,
    visible_text_from_html,
)

DEFAULT_ALLOWED_HOSTS = ["www.zhihu.com", "zhihu.com"]

_ANSWER_RE = re.compile(r"(?:https?://(?:www\.)?zhihu\.com)?/question/(\d+)/answer/(\d+)")
_ARTICLE_RE = re.compile(r"(?:https?://(?:www\.)?zhihu\.com)?/p/(\d+)")
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_COUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(万|亿)?")
_CAPTCHA_HINTS = ("安全验证", "人机验证", "滑块验证", "验证中心", "unhuman", "captcha")
_SIGNIN_HINTS = ("/signin", "signin")
# 知乎搜索结果接口临时失败时会展示“似乎出了点问题 / 重新加载”占位，并非真正无结果
_SEARCH_ERROR_TEXT = "似乎出了点问题"
_SEARCH_RELOAD_TEXT = "重新加载"
_ZHIHU_QR_SELECTORS = (
    ".Qrcode-qrcode",
    ".Qrcode-img canvas",
    ".Qrcode-img img",
    ".Qrcode-img",
    ".SignFlow-qrcode img",
    ".SignFlow-qrcode",
    "img[alt*='二维码']",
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
    unit = match.group(2) or ""
    if unit == "万":
        number *= 10000
    elif unit == "亿":
        number *= 100000000
    return max(0, int(number))


def _extract_script_json(html_text: str, script_id: str) -> Any:
    pattern = re.compile(
        rf"<script[^>]*id=[\"']{re.escape(script_id)}[\"'][^>]*>(.*?)</script>",
        re.S | re.I,
    )
    match = pattern.search(html_text or "")
    if not match:
        return None
    raw = match.group(1).strip()
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _walk_json(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_json(child)


def _entities_from_initial_data(html_text: str) -> list[dict[str, Any]]:
    data = _extract_script_json(html_text, "js-initialData")
    if not isinstance(data, dict):
        return []
    answers: dict[str, dict[str, Any]] = {}
    articles: dict[str, dict[str, Any]] = {}
    questions: dict[str, dict[str, Any]] = {}

    def collect(obj: Any) -> None:
        if isinstance(obj, dict):
            for key, target in (
                ("answers", answers),
                ("articles", articles),
                ("questions", questions),
            ):
                block = obj.get(key)
                if isinstance(block, dict):
                    for item_id, item in block.items():
                        if isinstance(item, dict):
                            target[str(item_id)] = item
            for child in obj.values():
                collect(child)
        elif isinstance(obj, list):
            for child in obj:
                collect(child)

    collect(data)
    items: list[dict[str, Any]] = []
    for answer_id, answer in answers.items():
        question = answer.get("question") if isinstance(answer.get("question"), dict) else {}
        question_id = str(question.get("id") or answer.get("questionId") or "").strip()
        title = _clean_text(question.get("title") or answer.get("title") or "")
        content = _clean_text(answer.get("content") or answer.get("excerpt") or "")
        if not content:
            continue
        author = answer.get("author") if isinstance(answer.get("author"), dict) else {}
        items.append(
            {
                "id": str(answer.get("id") or answer_id),
                "type": "answer",
                "question_id": question_id,
                "title": title or content[:60],
                "content": content,
                "author": _clean_text(author.get("name") or answer.get("authorName") or ""),
                "url": (
                    f"https://www.zhihu.com/question/{question_id}/answer/{answer.get('id') or answer_id}"
                    if question_id
                    else f"https://www.zhihu.com/answer/{answer.get('id') or answer_id}"
                ),
                "published_at": answer.get("createdTime") or answer.get("created_time"),
                "updated_at": answer.get("updatedTime") or answer.get("updated_time"),
                "voteup_count": parse_count_text(answer.get("voteupCount") or answer.get("voteup_count") or 0),
                "comment_count": parse_count_text(answer.get("commentCount") or answer.get("comment_count") or 0),
                "content_type": "answer",
            }
        )
    for article_id, article in articles.items():
        content = _clean_text(article.get("content") or article.get("excerpt") or "")
        title = _clean_text(article.get("title") or "")
        if not content:
            continue
        author = article.get("author") if isinstance(article.get("author"), dict) else {}
        items.append(
            {
                "id": str(article.get("id") or article_id),
                "type": "article",
                "question_id": "",
                "title": title or content[:60],
                "content": content,
                "author": _clean_text(author.get("name") or article.get("authorName") or ""),
                "url": f"https://zhuanlan.zhihu.com/p/{article.get('id') or article_id}",
                "published_at": article.get("createdTime") or article.get("created_time"),
                "updated_at": article.get("updatedTime") or article.get("updated_time"),
                "voteup_count": parse_count_text(article.get("voteupCount") or article.get("voteup_count") or 0),
                "comment_count": parse_count_text(article.get("commentCount") or article.get("comment_count") or 0),
                "content_type": "article",
            }
        )
    return items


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
        if len(text) < 12:
            continue
        if len(text) > 3000:
            break
        classes = " ".join(node.get("class") or []) + " " + str(node.get("id") or "")
        # 标题节点（如 ContentItem-title / h2）只包含标题，不能当成整张结果卡片
        if getattr(node, "name", "") in ("h1", "h2", "h3", "h4") or re.search(
            r"ContentItem-title", classes, re.I
        ):
            continue
        best = node
        if re.search(r"(ContentItem|SearchResult|List-item|Card|AnswerItem|ArticleItem)", classes, re.I):
            return node
    return best or link


def _normalize_zhihu_url(href: str) -> str:
    text = str(href or "").strip()
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("/"):
        return "https://www.zhihu.com" + text
    return text


def _extract_author_text(card: Any) -> str:
    try:
        for anchor in card.find_all("a", href=True):
            href = str(anchor.get("href") or "")
            if "/people/" in href or "/org/" in href:
                text = _clean_text(anchor.get_text(" ", strip=True))
                if text and len(text) <= 40:
                    return text
    except Exception:  # noqa: BLE001
        pass
    return ""


def _extract_vote_and_comments(text: str) -> tuple[int, int]:
    votes = 0
    comments = 0
    vote_match = re.search(r"(\d[\d,.]*\s*[万亿]?)\s*赞同", text)
    if not vote_match:
        vote_match = re.search(r"赞同\s*(\d[\d,.]*\s*[万亿]?)", text)
    if vote_match:
        votes = parse_count_text(vote_match.group(1).replace(",", ""))
    comment_match = re.search(r"(\d[\d,.]*\s*[万亿]?)\s*条评论", text)
    if not comment_match:
        comment_match = re.search(r"评论\s*(\d[\d,.]*\s*[万亿]?)", text)
    if comment_match:
        comments = parse_count_text(comment_match.group(1).replace(",", ""))
    return votes, comments


def _parse_published_from_card(card: Any) -> str | None:
    try:
        time_tag = card.find("time")
        if time_tag is not None:
            value = time_tag.get("datetime") or time_tag.get("dateTime") or time_tag.get_text(" ", strip=True)
            if value:
                return str(value).strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def _clean_card_content(card_text: str, title: str) -> str:
    text = _clean_text(card_text)
    if title and text.startswith(title):
        text = text[len(title) :].strip()
    for marker in ("...阅读全文", "…阅读全文", "阅读全文", "收起"):
        index = text.find(marker)
        if index >= 0:
            text = text[:index].strip()
    text = re.sub(
        r"\s*(?:赞同\s*\d[\d,.\s万亿]*|\d[\d,.\s万亿]*\s*赞同|"
        r"\d[\d,.\s万亿]*\s*条评论|\d{2,4}-\d{1,2}-\d{1,2})\s*$",
        "",
        text,
    ).strip()
    return text


def parse_search_html(html_text: str, *, limit: int = 15) -> list[dict[str, Any]]:
    """解析知乎搜索结果页 HTML，兼容内嵌 initialData 与通用链接卡片。"""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(item: dict[str, Any]) -> None:
        key = f"{item.get('type')}:{item.get('id')}"
        if key in seen:
            return
        if not item.get("content") or not item.get("title"):
            return
        seen.add(key)
        items.append(item)

    for item in _entities_from_initial_data(html_text):
        add(item)

    soup = BeautifulSoup(html_text or "", "html.parser")
    for script in soup(["script", "style", "noscript"]):
        script.decompose()
    for anchor in soup.find_all("a", href=True):
        href = _normalize_zhihu_url(str(anchor.get("href") or ""))
        answer_match = _ANSWER_RE.search(href)
        article_match = _ARTICLE_RE.search(href)
        if not answer_match and not article_match:
            continue
        card = _find_card(anchor)
        card_text = _clean_text(card.get_text(" ", strip=True) if card else "")
        if answer_match:
            question_id, answer_id = answer_match.group(1), answer_match.group(2)
            heading = card.find(["h1", "h2", "h3"]) if card else None
            title = _clean_text(heading.get_text(" ", strip=True)) if heading else ""
            if not title:
                question_anchor = card.find("a", href=re.compile(r"/question/\d+(?:[/?#]|$)")) if card else None
                title = _clean_text(question_anchor.get_text(" ", strip=True)) if question_anchor else ""
            if not title:
                title = _clean_text(anchor.get_text(" ", strip=True)) or f"知乎回答 {answer_id}"
            content = _clean_card_content(card_text, title) or card_text
            if len(content) > 600:
                content = content[:600]
            votes, comments = _extract_vote_and_comments(card_text)
            add(
                {
                    "id": answer_id,
                    "type": "answer",
                    "question_id": question_id,
                    "title": title,
                    "content": content,
                    "author": _extract_author_text(card) if card else "",
                    "url": f"https://www.zhihu.com/question/{question_id}/answer/{answer_id}",
                    "published_at": _parse_published_from_card(card) if card else None,
                    "updated_at": None,
                    "voteup_count": votes,
                    "comment_count": comments,
                    "content_type": "answer",
                }
            )
        elif article_match:
            article_id = article_match.group(1)
            heading = card.find(["h1", "h2", "h3"]) if card else None
            title = _clean_text(heading.get_text(" ", strip=True)) if heading else ""
            if not title:
                title = _clean_text(anchor.get_text(" ", strip=True)) or f"知乎文章 {article_id}"
            content = _clean_card_content(card_text, title) or card_text
            content = content[:600] if content else ""
            votes, comments = _extract_vote_and_comments(card_text)
            add(
                {
                    "id": article_id,
                    "type": "article",
                    "question_id": "",
                    "title": title,
                    "content": content,
                    "author": _extract_author_text(card) if card else "",
                    "url": f"https://zhuanlan.zhihu.com/p/{article_id}",
                    "published_at": _parse_published_from_card(card) if card else None,
                    "updated_at": None,
                    "voteup_count": votes,
                    "comment_count": comments,
                    "content_type": "article",
                }
            )
        if len(items) >= max(limit * 2, limit + 5):
            break
    return items[: max(limit, 0)]


def _longest_text(soup: BeautifulSoup, selectors: tuple[str, ...], *, min_len: int = 60) -> str:
    """按选择器优先级取正文：前面的专用正文选择器足够长时，不再用 article/main 兜底覆盖。"""
    fallback = ""
    for selector in selectors:
        best = ""
        try:
            nodes = soup.select(selector)
        except Exception:  # noqa: BLE001
            continue
        for node in nodes:
            text = _clean_text(node.get_text(" ", strip=True))
            if len(text) > len(best):
                best = text
        if len(best) >= min_len:
            return best
        if len(best) > len(fallback):
            fallback = best
    return fallback


def parse_detail_html(html_text: str, item: dict[str, Any]) -> dict[str, Any]:
    """在搜索摘要基础上补充详情页正文、作者与计数。"""
    updated = dict(item)
    soup = BeautifulSoup(html_text or "", "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    content = _longest_text(
        soup,
        (
            ".RichContent-inner",
            ".RichText",
            ".AnswerItem .RichText",
            "article .RichText",
            "article",
            ".Post-RichText",
            "main",
        ),
    )
    if content and len(content) >= len(str(updated.get("content") or "")):
        updated["content"] = content[:4000]
    heading = soup.find("h1")
    if heading:
        title = _clean_text(heading.get_text(" ", strip=True))
        if title:
            updated["title"] = title
    else:
        meta_title = soup.find("meta", attrs={"property": "og:title"})
        if meta_title and meta_title.get("content"):
            updated["title"] = _clean_text(meta_title.get("content"))
    author = ""
    for selector in (".AuthorInfo-name", ".AuthorInfo", "meta[name=author]", "meta[property='article:author']"):
        node = soup.select_one(selector)
        if node is None:
            continue
        if node.name == "meta":
            author = _clean_text(node.get("content") or "")
        else:
            author = _clean_text(node.get_text(" ", strip=True))
        if author:
            break
    if author:
        updated["author"] = author
    page_text = _clean_text(soup.get_text(" ", strip=True))
    votes, comments = _extract_vote_and_comments(page_text)
    if votes:
        updated["voteup_count"] = votes
    if comments:
        updated["comment_count"] = comments
    for selector in ("meta[property='article:published_time']", "meta[name='pubdate']"):
        node = soup.select_one(selector)
        if node and node.get("content"):
            updated["published_at"] = str(node.get("content")).strip()
            break
    else:
        time_tag = soup.find("time")
        if time_tag and (time_tag.get("datetime") or time_tag.get_text(" ", strip=True)):
            updated["published_at"] = str(
                time_tag.get("datetime") or time_tag.get_text(" ", strip=True)
            ).strip()
    return updated


def _comment_id(item: dict[str, Any], content: str, author: str) -> str:
    raw_id = item.get("id") or item.get("comment_id") or item.get("commentId")
    if raw_id is not None and str(raw_id).strip():
        return str(raw_id).strip()
    digest = hashlib.sha1(f"{author}|{content}".encode("utf-8")).hexdigest()[:16]
    return f"h{digest}"


def _author_from_comment(item: dict[str, Any]) -> str:
    author = item.get("author") or item.get("member") or item.get("user")
    if isinstance(author, dict):
        member = author.get("member") if isinstance(author.get("member"), dict) else author
        return _clean_text(member.get("name") or member.get("nickname") or author.get("name") or "")
    return _clean_text(author or item.get("author_name") or "")


_COMMENT_CHILD_KEYS = ("child_comments", "children", "replies", "reply_comments")


def _iter_comment_tree(
    items: list[Any],
    *,
    parent_key: str | None = None,
    depth: int = 0,
) -> Iterator[tuple[dict[str, Any], str]]:
    """深度优先展开评论及嵌套回复，回复 ID 以 `{父评论}:reply-{回复}` 避免冲突。"""
    if depth > 4:
        return
    for raw in items:
        if not isinstance(raw, dict):
            continue
        content = _clean_text(raw.get("content") or raw.get("text") or "")
        author = _author_from_comment(raw)
        base_id = _comment_id(raw, content, author)
        comment_id = f"{parent_key}:reply-{base_id}" if parent_key else base_id
        if content:
            yield raw, comment_id
        children: list[Any] = []
        for key in _COMMENT_CHILD_KEYS:
            block = raw.get(key)
            if isinstance(block, list):
                children.extend(block)
            elif isinstance(block, dict):
                children.extend(list(block.values()))
        if children:
            yield from _iter_comment_tree(children, parent_key=comment_id, depth=depth + 1)


def parse_comments_payload(payload: Any) -> tuple[list[dict[str, Any]], bool]:
    """解析知乎评论接口 JSON（兼容 data 列表与 paging，并展平嵌套回复）。"""
    data_list: list[Any] = []
    has_more = False
    if isinstance(payload, list):
        data_list = payload
    elif isinstance(payload, dict):
        for key in ("data", "comments", "items"):
            if isinstance(payload.get(key), list):
                data_list = payload[key]
                break
        paging = payload.get("paging") if isinstance(payload.get("paging"), dict) else {}
        has_more = bool(paging.get("is_end") is False)
    comments: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item, comment_id in _iter_comment_tree(data_list):
        content = _clean_text(item.get("content") or item.get("text") or "")
        if not content or comment_id in seen:
            continue
        seen.add(comment_id)
        author = _author_from_comment(item)
        comments.append(
            {
                "id": comment_id,
                "content": content,
                "author": author,
                "like_count": parse_count_text(
                    item.get("like_count")
                    or item.get("vote_count")
                    or item.get("voteCount")
                    or 0
                ),
                "created_at": (
                    item.get("created_time")
                    or item.get("createdTime")
                    or item.get("created_at")
                    or None
                ),
            }
        )
    return comments, has_more


def parse_comments_html(html_text: str, content_id: str) -> list[dict[str, Any]]:
    """从详情页内嵌数据或 DOM 中解析评论。"""
    comments: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(comment: dict[str, Any]) -> None:
        if comment["id"] in seen:
            return
        seen.add(comment["id"])
        comments.append(comment)

    initial = _extract_script_json(html_text, "js-initialData")
    if initial is not None:
        for node in _walk_json(initial):
            for key in ("comments",):
                block = node.get(key)
                if isinstance(block, dict):
                    payload = list(block.values())
                elif isinstance(block, list):
                    payload = block
                else:
                    continue
                parsed, _ = parse_comments_payload(payload)
                for item in parsed:
                    add(item)

    soup = BeautifulSoup(html_text or "", "html.parser")
    selectors = (
        ".CommentItemV2",
        ".CommentItem",
        "[data-za-detail-view-element_name='CommentItem']",
        "[data-za-detail-view-name='Comment']",
        ".CommentContent",
    )
    nodes: list[Any] = []
    for selector in selectors:
        try:
            found = soup.select(selector)
        except Exception:  # noqa: BLE001
            found = []
        if found:
            nodes = found
            break
    for node in nodes:
        if "CommentContent" in (node.get("class") or []):
            container = node.find_parent(class_=re.compile("CommentItem", re.I)) or node
        else:
            container = node
        text_node = container.select_one(".CommentContent, .RichText") or container
        content = _clean_text(text_node.get_text(" ", strip=True))
        if not content:
            continue
        full_text = _clean_text(container.get_text(" ", strip=True))
        author = ""
        for anchor in container.find_all("a", href=True):
            if "/people/" in str(anchor.get("href") or ""):
                author = _clean_text(anchor.get_text(" ", strip=True))
                if author:
                    break
        like_match = re.search(r"(\d[\d,.]*\s*[万亿]?)\s*赞同|赞同\s*(\d[\d,.]*\s*[万亿]?)", full_text)
        like_count = parse_count_text(like_match.group(1) or like_match.group(2)) if like_match else 0
        time_tag = container.find("time")
        created_at = None
        if time_tag is not None:
            created_at = str(time_tag.get("datetime") or time_tag.get_text(" ", strip=True)).strip()
        raw_id = container.get("data-id") or container.get("id") or node.get("data-id") or node.get("id")
        comment_id = str(raw_id) if raw_id else _comment_id({}, content, author)
        add(
            {
                "id": comment_id,
                "content": content,
                "author": author,
                "like_count": like_count,
                "created_at": created_at,
            }
        )
    return comments


def detect_block(html_text: str, url: str = "") -> None:
    lowered_url = str(url or "").lower()
    visible = visible_text_from_html(html_text).lower()
    if "40362" in visible or "请求存在异常" in visible or "暂时限制本次访问" in visible:
        raise BrowserWorkerError(
            POLICY_BLOCKED,
            "知乎返回访问限制（40362），请稍后重试或在登录窗口人工处理",
        )
    if any(hint.lower() in visible for hint in _CAPTCHA_HINTS):
        raise BrowserWorkerError(CAPTCHA_REQUIRED, "知乎页面出现安全验证，请人工处理后再试")
    if any(hint in lowered_url for hint in _SIGNIN_HINTS) and "/search" not in lowered_url:
        raise BrowserWorkerError(AUTH_REQUIRED, "知乎登录已失效，请在健康页重新登录")


def search_error_visible(html_text: str) -> bool:
    """识别知乎搜索页临时错误占位（“似乎出了点问题”），避免误判为无结果。"""
    return _SEARCH_ERROR_TEXT in visible_text_from_html(html_text)


def zhihu_logged_in_html(html_text: str) -> bool:
    soup = BeautifulSoup(html_text or "", "html.parser")
    selectors = (
        ".AppHeader-profileAvatar",
        ".Avatar--user",
        "[data-za-detail-view-element_name='UserAvatar']",
        ".Popover-content .UserLink-link",
        ".AppHeaderUserInfo",
    )
    for selector in selectors:
        try:
            if soup.select_one(selector):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _parse_time_to_iso(value: Any) -> str | None:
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


class ZhihuWorker:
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
        self._collect_session: BrowserSession | None = None
        self._collect_headless: bool | None = None
        self._prefer_headless: bool | None = None

    async def _open_session(
        self,
        *,
        headless: bool = True,
        login_mode: bool = False,
    ) -> BrowserSession:
        return await open_browser_session(
            self.source,
            "zhihu",
            base_dir=self.base_dir,
            headless=headless,
            login_mode=login_mode,
        )

    async def _close_collection_session(self) -> None:
        session = self._collect_session
        self._collect_session = None
        self._collect_headless = None
        if session is not None:
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass

    async def _collection_session(self, headless: bool) -> BrowserSession:
        """同一 worker 进程内复用采集会话，减少重复启动浏览器与重复访问首页。"""
        if self._collect_session is not None and self._collect_headless == headless:
            return self._collect_session
        if self._collect_session is not None:
            await self._close_collection_session()
        session = await self._open_session(headless=headless)
        await session.start()
        self._collect_session = session
        self._collect_headless = headless
        return session

    async def close(self) -> None:
        session = self._login_session
        self._login_session = None
        self._login_payload = None
        if session is not None:
            await session.close()
        await self._close_collection_session()

    async def _goto(self, page: Any, url: str) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=self.config.navigation_timeout_s * 1000)
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if "Timeout" in name:
                raise BrowserWorkerError(TIMEOUT, f"打开知乎页面超时：{url[:80]}") from exc
            raise BrowserWorkerError(BROWSER_UNAVAILABLE, f"打开知乎页面失败：{name}") from exc

    async def _wait_page(self, page: Any, ms: int) -> None:
        try:
            await page.wait_for_timeout(ms)
        except Exception:  # noqa: BLE001
            pass

    async def _cookies_logged_in(self, session: BrowserSession) -> bool:
        try:
            cookies = await session.cookies()
        except Exception:  # noqa: BLE001
            cookies = []
        names = {str(item.get("name") or "") for item in cookies}
        return "z_c0" in names

    async def _page_logged_in(self, page: Any, session: BrowserSession) -> bool:
        try:
            html = await page.content()
        except Exception:  # noqa: BLE001
            html = ""
        if zhihu_logged_in_html(html):
            return True
        return await self._cookies_logged_in(session)

    async def session_status(self) -> dict[str, Any]:
        async with await self._open_session(headless=True) as session:
            cookies = await session.cookies()
            names = {str(item.get("name") or "") for item in cookies}
            if "z_c0" in names:
                return {"logged_in": True, "detail": "已登录，可进行知乎只读采集"}
            page = await session.first_page()
            await self._goto(page, "https://www.zhihu.com/")
            try:
                await page.wait_for_timeout(700)
            except Exception:  # noqa: BLE001
                pass
            logged_in = await self._page_logged_in(page, session)
            html = await page.content() if hasattr(page, "content") else ""
            visible = visible_text_from_html(html)
            if "40362" in visible or "请求存在异常" in visible:
                raise BrowserWorkerError(
                    POLICY_BLOCKED,
                    "知乎返回访问限制（40362），请稍后重试或在登录窗口人工处理",
                )
            blocked = any(hint.lower() in visible.lower() for hint in _CAPTCHA_HINTS)
            return {
                "logged_in": bool(logged_in),
                "detail": (
                    "已登录，可进行知乎只读采集"
                    if logged_in
                    else ("检测到知乎安全验证，请打开登录窗口人工处理"
                          if blocked
                          else "未登录或登录已失效：请在健康页打开登录窗口扫码")
                ),
            }

    async def login_start(self) -> dict[str, Any]:
        if self._login_session is not None and self._login_payload is not None:
            return dict(self._login_payload)
        await self._close_collection_session()

        fallback_reason = ""
        headless = await self._open_session(headless=True, login_mode=True)
        keep_headless = False
        try:
            await headless.start()
            if await self._cookies_logged_in(headless):
                await headless.close()
                return {"status": "already_logged_in", "message": "知乎已登录，无需重复登录"}
            page = await headless.first_page()
            await self._goto(page, "https://www.zhihu.com/signin")
            await self._wait_page(page, 1200)
            if await self._page_logged_in(page, headless):
                await headless.close()
                return {"status": "already_logged_in", "message": "知乎已登录，无需重复登录"}
            html = await page.content() if hasattr(page, "content") else ""
            visible = visible_text_from_html(html)
            if "40362" in visible or "请求存在异常" in visible:
                fallback_reason = "知乎返回访问限制"
            elif any(hint.lower() in visible.lower() for hint in _CAPTCHA_HINTS):
                fallback_reason = "检测到知乎安全验证"
            else:
                image = await capture_qr_from_page(page, _ZHIHU_QR_SELECTORS)
                if image:
                    self._login_session = headless
                    keep_headless = True
                    payload = {
                        "status": "opened",
                        "mode": "web_qr",
                        "image": image,
                        "message": "请使用知乎 App 扫码登录（二维码已在页面内展示）",
                    }
                    self._login_payload = dict(payload)
                    return payload
                fallback_reason = "未能在知乎登录页提取二维码"
        except BrowserWorkerError as exc:
            if exc.code in (BROWSER_UNAVAILABLE, PROFILE_BUSY):
                raise
            fallback_reason = exc.message or "知乎登录页加载失败"
        except Exception as exc:  # noqa: BLE001
            fallback_reason = f"知乎登录页加载失败：{type(exc).__name__}"
        finally:
            if not keep_headless:
                await headless.close()

        session = await self._open_session(headless=False, login_mode=True)
        try:
            await session.start()
            if await self._cookies_logged_in(session):
                await session.close()
                return {"status": "already_logged_in", "message": "知乎已登录，无需重复登录"}
            page = await session.first_page()
            await self._goto(page, "https://www.zhihu.com/")
            await self._wait_page(page, 800)
            if await self._page_logged_in(page, session):
                await session.close()
                return {"status": "already_logged_in", "message": "知乎已登录，无需重复登录"}
            await self._goto(page, "https://www.zhihu.com/signin")
            self._login_session = session
            message = "已打开知乎浏览器登录窗口，请在浏览器中扫码或输入账号完成登录；如出现安全验证请在窗口内手动完成"
            if fallback_reason:
                message = f"{fallback_reason}，已切换为知乎浏览器登录窗口，请在窗口内完成登录或验证"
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
            return {"status": "pending", "logged_in": False, "message": "请先打开知乎登录窗口"}
        mode = str((self._login_payload or {}).get("mode") or "browser_window")
        try:
            page = await session.first_page()
            if await self._page_logged_in(page, session):
                await self.close()
                return {
                    "status": "ok",
                    "logged_in": True,
                    "message": "知乎登录成功，登录态已保存在本机 Profile",
                }
            html = await page.content() if hasattr(page, "content") else ""
            visible = visible_text_from_html(html).lower()
            if any(hint.lower() in visible for hint in _CAPTCHA_HINTS):
                if mode == "web_qr":
                    await self.close()
                    return {
                        "status": "error",
                        "logged_in": False,
                        "message": "检测到知乎安全验证，请重新点击登录打开浏览器窗口完成验证",
                    }
                return {
                    "status": "pending",
                    "logged_in": False,
                    "message": "检测到知乎安全验证，请在浏览器窗口中手动完成后继续等待…",
                }
            return {
                "status": "pending",
                "logged_in": False,
                "message": (
                    "等待完成知乎扫码登录…"
                    if mode == "web_qr"
                    else "等待在浏览器窗口中完成知乎登录…"
                ),
            }
        except Exception as exc:  # noqa: BLE001
            await self.close()
            return {
                "status": "error",
                "logged_in": False,
                "message": f"检查知乎登录状态失败：{type(exc).__name__}",
            }

    async def _recover_search_page(self, page: Any, html: str) -> str:
        """搜索页出现临时错误占位时点击“重新加载”重试，仍失败再整页重载。"""
        if not search_error_visible(html):
            return html
        for attempt in range(2):
            reloaded = False
            try:
                button = page.get_by_role("button", name=_SEARCH_RELOAD_TEXT)
                if await button.count() > 0:
                    await button.first.click(timeout=3000)
                    reloaded = True
            except Exception:  # noqa: BLE001
                reloaded = False
            if not reloaded:
                try:
                    await page.reload(
                        wait_until="domcontentloaded",
                        timeout=self.config.navigation_timeout_s * 1000,
                    )
                    reloaded = True
                except Exception:  # noqa: BLE001
                    reloaded = False
            if not reloaded:
                break
            await self._wait_page(page, 1400 + attempt * 800)
            html = await page.content()
            if not search_error_visible(html):
                return html
        return html

    async def _search_with_session(
        self,
        session: BrowserSession,
        keyword_text: str,
        max_items: int,
        page_num: int,
    ) -> dict[str, Any]:
        tab = await session.first_page()
        await self._goto(tab, build_search_url("zhihu", keyword_text))
        await self._wait_page(tab, 900)
        # 真实任务中搜索接口偶发失败会显示“似乎出了点问题 / 重新加载”，先重载再解析
        await self._recover_search_page(tab, await tab.content())
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        stagnant = 0
        blocked_mid_search = False
        for round_index in range(self.config.max_scrolls + 1):
            html = await tab.content()
            try:
                detect_block(html, str(getattr(tab, "url", "")))
            except BrowserWorkerError as exc:
                if collected and exc.code == POLICY_BLOCKED:
                    # 已有关键词结果后翻页被限制：保留已有摘要，避免整源失败
                    blocked_mid_search = True
                    break
                raise
            parsed = parse_search_html(html, limit=max_items)
            added = 0
            for item in parsed:
                key = f"{item.get('type')}:{item.get('id')}"
                if key not in seen:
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
        skip_details = blocked_mid_search
        for item in collected[:max_items]:
            detail_url = str(item.get("url") or "")
            item_type = str(item.get("type") or "answer")
            # 真实 POC 确认回答详情页在自动化访问下稳定返回 40362；直接使用搜索摘要，
            # 仅对专栏文章尝试提取完整正文，避免反复触发风控。
            if item_type == "article" and detail_url and not skip_details:
                try:
                    await self._goto(tab, detail_url)
                    await pace(self.config)
                    detail_html = await tab.content()
                    detect_block(detail_html, str(getattr(tab, "url", "")))
                    item = parse_detail_html(detail_html, item)
                except BrowserWorkerError as exc:
                    if exc.code in (AUTH_REQUIRED, CAPTCHA_REQUIRED):
                        raise
                    # 文章详情被限制时保留搜索摘要，跳过后续详情访问
                    detail_blocked += 1
                    if exc.code == POLICY_BLOCKED:
                        skip_details = True
            if not str(item.get("content") or "").strip():
                continue
            item["published_at"] = _parse_time_to_iso(item.get("published_at"))
            item["updated_at"] = _parse_time_to_iso(item.get("updated_at"))
            enriched.append(item)
        if not enriched:
            if not await self._page_logged_in(tab, session):
                raise BrowserWorkerError(
                    AUTH_REQUIRED, "知乎未登录或登录已失效，请在健康页打开登录窗口"
                )
            raise BrowserWorkerError(EMPTY_RESULT, f"知乎关键词「{keyword_text}」未获取到有效内容")
        return {
            "items": enriched,
            "page": page_num,
            "has_more": len(collected) >= max_items,
            "detail_blocked": detail_blocked,
            "blocked_mid_search": blocked_mid_search,
            "readonly_guard": session.readonly_stats(),
        }

    async def search_content(self, keyword: str, limit: int = 15, page: int = 1) -> dict[str, Any]:
        keyword_text = str(keyword or "").strip()
        if not keyword_text:
            raise BrowserWorkerError(SCHEMA_INVALID, "keyword 不能为空")
        max_items, page_num = validate_paging(limit, page)
        preferred = (
            self._prefer_headless
            if self._prefer_headless is not None
            else bool(self.config.headless)
        )
        modes = [preferred]
        if preferred:
            # 无头自动化更容易触发知乎 40362/安全验证，失败时自动切换可见模式重试一次
            modes.append(False)
        last_error: BrowserWorkerError | None = None
        for mode in modes:
            session: BrowserSession | None = None
            try:
                session = await self._collection_session(mode)
                result = await self._search_with_session(session, keyword_text, max_items, page_num)
                self._prefer_headless = mode
                return result
            except BrowserWorkerError as exc:
                last_error = exc
                if session is not None:
                    await self._close_collection_session()
                if mode and exc.code in (POLICY_BLOCKED, CAPTCHA_REQUIRED):
                    continue
                raise
        if last_error is not None:
            raise last_error
        raise BrowserWorkerError(EMPTY_RESULT, "知乎搜索没有返回结果")

    async def _comments_with_session(
        self,
        session: BrowserSession,
        *,
        kind: str,
        identifier: str,
        content_id: str,
        endpoint: str,
        max_items: int,
        page_num: int,
    ) -> dict[str, Any]:
        tab = await session.first_page()
        current_url = str(getattr(tab, "url", "") or "")
        if not current_url.startswith("https://www.zhihu.com"):
            await self._goto(tab, "https://www.zhihu.com/")
            await self._wait_page(tab, 700)
        result: dict[str, Any] | None = None
        api_blocked = False

        async def fetch_json(url: str) -> dict[str, Any] | None:
            fetched = await tab.evaluate(
                """async ({url}) => {
                    try {
                        const resp = await fetch(url, {credentials: 'include', headers: {'accept': 'application/json'}});
                        return {status: resp.status, text: await resp.text()};
                    } catch (err) {
                        return {status: 0, text: String(err)};
                    }
                }""",
                {"url": url},
            )
            if not isinstance(fetched, dict) or int(fetched.get("status") or 0) != 200:
                return None
            try:
                payload = json.loads(str(fetched.get("text") or "{}"))
            except Exception:  # noqa: BLE001
                return None
            return payload if isinstance(payload, dict) else None

        try:
            payload = await fetch_json(endpoint)
            if payload is not None:
                if payload.get("error"):
                    err = payload.get("error") or {}
                    if "40362" in str(err) or "请求存在异常" in str(err):
                        api_blocked = True
                    else:
                        raise ValueError("unexpected zhihu comments error payload")
                else:
                    # 知乎文章评论已迁移到 comment_v5，offset 参数会返回空数据，翻页需跟随 paging.next
                    if kind == "article" and page_num > 1:
                        current_page = 1
                        while current_page < page_num:
                            paging = payload.get("paging") if isinstance(payload.get("paging"), dict) else {}
                            next_url = str(paging.get("next") or "").strip()
                            if paging.get("is_end") or not next_url:
                                break
                            next_payload = await fetch_json(next_url)
                            if next_payload is None:
                                break
                            payload = next_payload
                            current_page += 1
                    items, has_more = parse_comments_payload(payload)
                    result = {"items": items[:max_items], "page": page_num, "has_more": has_more}
        except Exception:  # noqa: BLE001
            result = None
        if api_blocked:
            result = {"items": [], "page": page_num, "has_more": False, "blocked": True}
        elif result is None:
            detail_url = (
                f"https://www.zhihu.com/answer/{identifier}"
                if kind == "answer"
                else f"https://zhuanlan.zhihu.com/p/{identifier}"
            )
            try:
                await self._goto(tab, detail_url)
                await pace(self.config)
                html = await tab.content()
                detect_block(html, str(getattr(tab, "url", "")))
                items = parse_comments_html(html, content_id)
                result = {"items": items[:max_items], "page": page_num, "has_more": False}
            except BrowserWorkerError as exc:
                if exc.code in (AUTH_REQUIRED, CAPTCHA_REQUIRED):
                    raise
                result = {"items": [], "page": page_num, "has_more": False, "blocked": True}
        result["readonly_guard"] = session.readonly_stats()
        return result

    async def get_comments(self, content_id: str, limit: int = 20, page: int = 1) -> dict[str, Any]:
        max_items, page_num = validate_paging(limit, page)
        raw = str(content_id or "").strip()
        match = re.match(r"^(?:zhihu:)?(answer|article):(\d+)$", raw)
        if match:
            kind, identifier = match.group(1), match.group(2)
        elif raw.isdigit():
            kind, identifier = "answer", raw
        else:
            raise BrowserWorkerError(
                SCHEMA_INVALID,
                "content_id 不合法，应形如 zhihu:answer:123 或 zhihu:article:456",
            )
        if kind == "answer":
            offset = max(0, (page_num - 1) * max_items)
            endpoint = (
                f"https://www.zhihu.com/api/v4/answers/{identifier}/comments"
                f"?limit={max_items}&offset={offset}"
            )
        else:
            # 文章旧接口已下线（404/40362），新版 comment_v5 首页不能带 offset 数字参数
            endpoint = (
                f"https://www.zhihu.com/api/v4/comment_v5/articles/{identifier}/root_comment"
                f"?order_by=score&limit={max_items}"
            )
        preferred = (
            self._prefer_headless
            if self._prefer_headless is not None
            else bool(self.config.headless)
        )
        modes = [preferred]
        if preferred:
            modes.append(False)
        last_error: BrowserWorkerError | None = None
        for index, mode in enumerate(modes):
            session: BrowserSession | None = None
            try:
                session = await self._collection_session(mode)
                result = await self._comments_with_session(
                    session,
                    kind=kind,
                    identifier=identifier,
                    content_id=content_id,
                    endpoint=endpoint,
                    max_items=max_items,
                    page_num=page_num,
                )
                if result.get("blocked") and mode and index == 0 and len(modes) > 1:
                    # 无头模式被单篇评论接口限制时，切到可见模式再试一次
                    await self._close_collection_session()
                    continue
                self._prefer_headless = mode
                return result
            except BrowserWorkerError as exc:
                last_error = exc
                if session is not None:
                    await self._close_collection_session()
                if mode and exc.code in (POLICY_BLOCKED, CAPTCHA_REQUIRED):
                    continue
                raise
        if last_error is not None:
            raise last_error
        raise BrowserWorkerError(EMPTY_RESULT, "知乎评论没有返回结果")
