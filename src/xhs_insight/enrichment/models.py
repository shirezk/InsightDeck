"""第三方网页补充的数据模型：Search/Fetch 结果、查询、条目和汇总。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class WebApiError(RuntimeError):
    """DeepSeek Search / Fetch 调用错误。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        self.code = code
        self.message = message or code
        self.status_code = status_code
        self.retryable = retryable
        super().__init__(f"{code}: {self.message}" if message else code)


class WebSearchResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = ""
    url: str = ""
    snippet: str = ""
    summary: str = ""
    content: str = ""
    site_name: str | None = None
    site_icon: str | None = None
    date: str | None = None
    authority: int = -1
    rerank_score: float = 0.0

    @classmethod
    def from_api(cls, raw: Any) -> "WebSearchResult | None":
        if not isinstance(raw, dict):
            return None
        url = str(raw.get("url") or "").strip()
        if not url:
            return None
        try:
            authority = int(raw.get("authority", -1))
        except (TypeError, ValueError):
            authority = -1
        try:
            rerank_score = float(raw.get("rerank_score") or 0)
        except (TypeError, ValueError):
            rerank_score = 0.0
        date_value = raw.get("date")
        return cls(
            title=str(raw.get("title") or "").strip(),
            url=url,
            snippet=str(raw.get("snippet") or "").strip(),
            summary=str(raw.get("summary") or "").strip(),
            content=str(raw.get("content") or "").strip(),
            site_name=(str(raw.get("site_name")).strip() if raw.get("site_name") else None),
            site_icon=(str(raw.get("site_icon")).strip() if raw.get("site_icon") else None),
            date=str(date_value).strip() if date_value else None,
            authority=authority,
            rerank_score=rerank_score,
        )

    def display_site(self) -> str:
        if self.site_name:
            return self.site_name
        return domain_of(self.url) or "网页来源"


class WebFetchResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    url: str = ""
    title: str = ""
    content: str = ""


class WebSearchQuery(BaseModel):
    """一次网页搜索请求及过滤条件。"""

    kind: str = "context"
    query: str
    count: int | None = None
    need_content: bool | None = None
    ori_question: str | None = None
    min_rerank_score: float | None = None
    min_authority: int | None = None
    authoritative_authority: int | None = None
    max_age_days: int | None = None
    require_date: bool = False
    max_per_domain: int = 1
    aliases: list[str] = Field(default_factory=list)
    require_entity: str | None = None
    exclude_keywords: list[str] = Field(default_factory=list)
    cache_ttl_s: int | None = None
    localization: str | None = None


class SupplementEntry(BaseModel):
    entity_key: str
    entity_label: str
    entity_type: str = "item"
    target_rank: int | None = None
    attached: bool = False
    third_party: dict[str, Any] = Field(default_factory=dict)


class WebSupplementOutcome(BaseModel):
    entries: list[SupplementEntry] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def domain_of(url: str) -> str:
    try:
        from urllib.parse import urlparse

        host = (urlparse(str(url or "")).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host
