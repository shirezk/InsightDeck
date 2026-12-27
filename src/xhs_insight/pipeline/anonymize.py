"""脱敏、哈希与稳定 ID（F-18、F-19）。"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit

# 顺序敏感：先处理链接与身份证/邮箱，再处理手机号、微信与 @ 提及
URL_RE = re.compile(r"https?://[^\s<>\"'，。；、）)]+")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
IDCARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d[-\s]?\d{4}[-\s]?\d{4}(?!\d)")
WECHAT_RE = re.compile(
    r"(?i)(?:微信|薇信|v信|vx|wx|威信|qq|企鹅)\s*(?:号|同号)?\s*[:：]?\s*[A-Za-z0-9][A-Za-z0-9_\-]{4,19}"
)
MENTION_RE = re.compile(r"@[A-Za-z0-9_\-\u4e00-\u9fff]{1,20}")

CONTACT_PLACEHOLDER = "[联系方式已移除]"
ID_PLACEHOLDER = "[证件号已移除]"
LINK_PLACEHOLDER = "[链接已移除]"
USER_PLACEHOLDER = "[用户A]"


def mask_pii(text: str) -> str:
    """替换文本中的联系方式、证件号、链接与 @ 提及；幂等。"""
    if not text:
        return ""
    out = URL_RE.sub(LINK_PLACEHOLDER, text)
    out = EMAIL_RE.sub(CONTACT_PLACEHOLDER, out)
    out = IDCARD_RE.sub(ID_PLACEHOLDER, out)
    out = PHONE_RE.sub(CONTACT_PLACEHOLDER, out)
    out = WECHAT_RE.sub(CONTACT_PLACEHOLDER, out)
    out = MENTION_RE.sub(USER_PLACEHOLDER, out)
    return out


def _normalize_author(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).strip().lower().split())


def hash_author(name: str | None, salt: str) -> str | None:
    if not name or not name.strip():
        return None
    raw = f"{salt}:{_normalize_author(name)}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def normalize_text(text: str) -> str:
    """归一化正文：NFKC、去空白、合并空白、统一小写。"""
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", "", normalized).lower()


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_hash(text: str) -> str:
    return sha256_hex(normalize_text(text))


def stable_id(*parts: str) -> str:
    return sha256_hex("\x1f".join(parts))


def sanitize_url(url: str | None) -> str | None:
    """仅保留协议、域名与路径，去除 xsec_token 等查询参数。"""
    if not url:
        return None
    text = url.strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
