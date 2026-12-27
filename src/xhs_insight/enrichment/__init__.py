"""DeepSeek 网页搜索与抓取补充层。"""

from .models import (
    SupplementEntry,
    WebApiError,
    WebFetchResult,
    WebSearchQuery,
    WebSearchResult,
    WebSupplementOutcome,
)
from .service import WebSupplementService, WebSupplementSession

__all__ = [
    "SupplementEntry",
    "WebApiError",
    "WebFetchResult",
    "WebSearchQuery",
    "WebSearchResult",
    "WebSupplementOutcome",
    "WebSupplementService",
    "WebSupplementSession",
]
