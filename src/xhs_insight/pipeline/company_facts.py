"""公司口碑分析：公开工商信息的候选提取、状态规范化与报告视图。"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

FACT_STATUS_LABELS = {
    "unverified": "未查询/待核验",
    "candidate": "网页搜索候选（待核验）",
    "user_verified": "人工核验",
    "official_verified": "官方来源已核验",
    "conflict": "多来源冲突，请核对官方公示",
}

VERIFICATION_STATUSES = tuple(FACT_STATUS_LABELS)
BUSINESS_INFO_MODES = ("web_search", "manual", "off")

COMPANY_FACT_FIELDS: tuple[tuple[str, str], ...] = (
    ("unified_social_credit_code", "统一社会信用代码"),
    ("legal_representative", "法定代表人"),
    ("registered_capital", "注册资本（认缴）"),
    ("paid_in_capital", "实缴资本"),
    ("establishment_date", "成立日期"),
    ("business_status", "登记状态"),
    ("company_type", "企业类型"),
    ("registration_authority", "登记机关"),
    ("registered_address", "注册地址"),
    ("business_scope", "经营范围"),
    ("social_insurance_count", "参保人数（公开口径）"),
)

_FACT_FIELD_KEYS = {key for key, _label in COMPANY_FACT_FIELDS}
_SHAREHOLDER_KEYS = {"name", "ratio", "subscribed_capital", "paid_in_capital", "source_url"}
_PERSONNEL_KEYS = {"name", "position"}
_RISK_KEYS = {"type", "title", "date", "status", "source_url"}

_CREDIT_CODE_RE = re.compile(r"\b([0-9A-HJ-NPQRTUWXY]{2}\d{6}[0-9A-HJ-NPQRTUWXY]{10})\b")
_LEGAL_REP_RE = re.compile(r"法定代表人(?:为|：|:)?\s*([\u4e00-\u9fa5·]{2,8})")
_CAPITAL_RE = re.compile(
    r"注册资本(?:为|：|:)?\s*([0-9０-９,，.．]+\s*(?:万元人民币|万元|万人民币|万|亿元|亿|元人民币|元))"
)
_ESTABLISH_RE = re.compile(
    r"(?:成立日期|成立时间|成立于)(?:为|：|:)?\s*(\d{4}\s*[-年/.]\s*\d{1,2}\s*[-月/.]\s*\d{1,2}\s*日?)"
)
_STATUS_RE = re.compile(
    r"(?:登记状态|经营状态|企业状态)(?:为|：|:)?\s*(存续|在业|开业|注销|吊销|迁出|停业|清算)(?:（[^）]*）)?"
)
_RISK_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("行政处罚", "行政处罚"),
    ("经营异常", "经营异常"),
    ("失信被执行", "失信被执行人"),
    ("被执行人", "被执行人"),
    ("劳动仲裁", "劳动争议/仲裁"),
    ("劳动争议", "劳动争议/仲裁"),
    ("股权冻结", "股权冻结"),
    ("股权出质", "股权出质"),
    ("欠薪", "欠薪相关线索"),
    ("裁员", "裁员相关线索"),
)


def clean_text(value: Any, *, max_len: int = 120) -> str:
    text = " ".join(str(value or "").strip().split())
    return text[:max_len]


def clean_url(value: Any) -> str:
    url = str(value or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return url[:2000]


def normalize_shareholders(raw: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return items
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = clean_text(entry.get("name"), max_len=80)
        if not name:
            continue
        row = {
            "name": name,
            "ratio": clean_text(entry.get("ratio"), max_len=20),
            "subscribed_capital": clean_text(entry.get("subscribed_capital"), max_len=40),
            "paid_in_capital": clean_text(entry.get("paid_in_capital"), max_len=40),
            "source_url": clean_url(entry.get("source_url")),
        }
        if row not in items:
            items.append(row)
        if len(items) >= 30:
            break
    return items


def normalize_key_personnel(raw: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return items
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = clean_text(entry.get("name"), max_len=40)
        if not name:
            continue
        row = {"name": name, "position": clean_text(entry.get("position"), max_len=40)}
        if row not in items:
            items.append(row)
        if len(items) >= 30:
            break
    return items


def normalize_risk_items(raw: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return items
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        title = clean_text(entry.get("title"), max_len=160)
        if not title:
            continue
        row = {
            "type": clean_text(entry.get("type"), max_len=30) or "待核实信号",
            "title": title,
            "date": clean_text(entry.get("date"), max_len=30),
            "status": clean_text(entry.get("status"), max_len=20) or "待核验",
            "source_url": clean_url(entry.get("source_url")),
        }
        if row not in items:
            items.append(row)
        if len(items) >= 30:
            break
    return items


def normalize_sources(raw: Any, *, accessed_at: str = "") -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return items
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        url = clean_url(entry.get("url"))
        status = str(entry.get("verification_status") or "candidate")
        if status not in VERIFICATION_STATUSES:
            status = "candidate"
        # 冲突记录可能来自“已核验值 vs 网页候选”的对比，允许无 URL 但需保留说明
        if not url and status != "conflict":
            continue
        row = {
            "field_name": clean_text(entry.get("field_name"), max_len=40) or "company_facts",
            "url": url,
            "title": clean_text(entry.get("title"), max_len=160),
            "publisher": clean_text(entry.get("publisher"), max_len=80),
            "published_at": clean_text(entry.get("published_at"), max_len=40),
            "accessed_at": clean_text(entry.get("accessed_at") or accessed_at, max_len=40),
            "verification_status": status,
            "note": clean_text(entry.get("note"), max_len=240),
        }
        if row not in items:
            items.append(row)
        if len(items) >= 60:
            break
    return items


def normalize_fact_status(value: Any, default: str = "unverified") -> str:
    status = str(value or default).strip()
    return status if status in VERIFICATION_STATUSES else default


def extract_candidates_from_web_results(
    results: list[dict[str, Any]], *, accessed_at: str
) -> dict[str, Any]:
    """从网页搜索结果中确定性抽取工商信息候选；不调用模型记忆，不编造缺失字段。"""
    facts: dict[str, str] = {}
    sources: list[dict[str, str]] = []
    risk_items: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for raw in results or []:
        if not isinstance(raw, dict):
            continue
        url = clean_url(raw.get("url"))
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        title = clean_text(raw.get("title"), max_len=160)
        publisher = clean_text(raw.get("site_name") or urlparse(url).hostname or "", max_len=80)
        published_at = clean_text(raw.get("date"), max_len=40)
        text = " ".join(
            str(raw.get(key) or "")
            for key in ("title", "snippet", "summary", "content")
        )
        text = " ".join(text.split())
        if not text:
            continue
        found_fields: list[str] = []
        if "registered_capital" not in facts:
            match = _CAPITAL_RE.search(text)
            if match:
                facts["registered_capital"] = clean_text(match.group(1), max_len=60)
                found_fields.append("registered_capital")
        if "unified_social_credit_code" not in facts:
            match = _CREDIT_CODE_RE.search(text)
            if match:
                facts["unified_social_credit_code"] = match.group(1)
                found_fields.append("unified_social_credit_code")
        if "legal_representative" not in facts:
            match = _LEGAL_REP_RE.search(text)
            if match and match.group(1) not in ("信息", "姓名", "变更"):
                facts["legal_representative"] = clean_text(match.group(1), max_len=20)
                found_fields.append("legal_representative")
        if "establishment_date" not in facts:
            match = _ESTABLISH_RE.search(text)
            if match:
                facts["establishment_date"] = clean_text(match.group(1), max_len=30)
                found_fields.append("establishment_date")
        if "business_status" not in facts:
            match = _STATUS_RE.search(text)
            if match:
                facts["business_status"] = match.group(1)
                found_fields.append("business_status")
        risk_type = next((label for keyword, label in _RISK_KEYWORDS if keyword in text), "")
        if risk_type:
            risk_items.append(
                {
                    "type": risk_type,
                    "title": clean_text(raw.get("snippet") or raw.get("summary") or title, max_len=140),
                    "date": published_at,
                    "status": "网页搜索候选，待核验",
                    "source_url": url,
                }
            )
        sources.append(
            {
                "field_name": ",".join(found_fields) or "company_facts",
                "url": url,
                "title": title,
                "publisher": publisher,
                "published_at": published_at,
                "accessed_at": accessed_at,
                "verification_status": "candidate",
                "note": clean_text(raw.get("snippet") or raw.get("summary") or "", max_len=240),
            }
        )
    return {
        "facts": facts,
        "risk_items": normalize_risk_items(risk_items)[:15],
        "sources": normalize_sources(sources, accessed_at=accessed_at),
    }


def merge_candidates_into_facts(
    existing: dict[str, Any] | None,
    candidates: dict[str, Any],
    *,
    query_mode: str = "web_search",
) -> dict[str, Any]:
    """把网页候选合并进当前事实；已有已核验字段不被静默覆盖，冲突时标记 conflict。"""
    base = dict(existing or {})
    facts = {key: clean_text(base.get(key), max_len=200) for key in _FACT_FIELD_KEYS}
    old_status = normalize_fact_status(base.get("verification_status"), "unverified")
    candidate_facts = candidates.get("facts") if isinstance(candidates.get("facts"), dict) else {}
    conflict = False
    for key, value in candidate_facts.items():
        if key not in _FACT_FIELD_KEYS:
            continue
        value_text = clean_text(value, max_len=200)
        if not value_text:
            continue
        current = facts.get(key) or ""
        if not current:
            facts[key] = value_text
        elif current != value_text:
            if old_status in ("user_verified", "official_verified"):
                conflict = True
                sources = list(base.get("sources") or [])
                candidate_sources = [
                    item for item in (candidates.get("sources") or []) if isinstance(item, dict)
                ]
                matching_source = next(
                    (
                        item
                        for item in candidate_sources
                        if key in str(item.get("field_name") or "") and clean_url(item.get("url"))
                    ),
                    None,
                ) or next((item for item in candidate_sources if clean_url(item.get("url"))), None)
                sources.append(
                    {
                        "field_name": key,
                        "url": clean_url(matching_source.get("url")) if matching_source else "",
                        "title": "网页候选值与已核验值不一致",
                        "publisher": clean_text(
                            matching_source.get("publisher") if matching_source else "", max_len=80
                        ),
                        "published_at": clean_text(
                            matching_source.get("published_at") if matching_source else "", max_len=40
                        ),
                        "accessed_at": clean_text(
                            matching_source.get("accessed_at") if matching_source else "", max_len=40
                        ),
                        "verification_status": "conflict",
                        "note": f"已填：{current}；网页候选：{value_text}",
                    }
                )
                base["sources"] = sources
    merged_sources = list(base.get("sources") or []) + list(candidates.get("sources") or [])
    merged_risks = list(base.get("risk_items") or []) + list(candidates.get("risk_items") or [])
    status = "conflict" if conflict else old_status
    if old_status == "unverified" and any(facts.get(key) for key in _FACT_FIELD_KEYS):
        status = "candidate"
    return {
        **base,
        **facts,
        "verification_status": status,
        "query_mode": query_mode or base.get("query_mode") or "web_search",
        "shareholders": base.get("shareholders") or [],
        "key_personnel": base.get("key_personnel") or [],
        "risk_items": normalize_risk_items(merged_risks)[:30],
        "sources": normalize_sources(merged_sources),
    }


def build_company_facts_view(row: dict[str, Any] | None) -> dict[str, Any]:
    """把数据库行转换为报告模板可直接渲染的视图（字段列表/来源/状态标签）。"""
    if not row:
        return {
            "available": False,
            "company_name": "",
            "verification_status": "unverified",
            "verification_status_label": FACT_STATUS_LABELS["unverified"],
            "query_mode": "off",
            "verified_at": "",
            "updated_at": "",
            "fields": [
                {"key": key, "label": label, "value": "", "status": "unverified", "missing": True}
                for key, label in COMPANY_FACT_FIELDS
            ],
            "shareholders": [],
            "key_personnel": [],
            "risk_items": [],
            "sources": [],
            "has_verified_business_info": False,
        }
    raw = dict(row)
    for key in ("shareholders", "key_personnel", "risk_items", "sources"):
        if isinstance(raw.get(key), list):
            continue
        raw[key] = []
    status = normalize_fact_status(raw.get("verification_status"), "unverified")
    sources = normalize_sources(raw.get("sources"), accessed_at=str(raw.get("updated_at") or ""))
    fields = []
    for key, label in COMPANY_FACT_FIELDS:
        value = clean_text(raw.get(key), max_len=300)
        field_sources = [
            source
            for source in sources
            if key in [part.strip() for part in str(source.get("field_name") or "").split(",")]
        ]
        field_status = status if value else "unverified"
        for candidate in ("official_verified", "user_verified", "conflict", "candidate"):
            if any(source.get("verification_status") == candidate for source in field_sources):
                field_status = candidate
                break
        field_source = next((source for source in field_sources if source.get("url")), None)
        fields.append(
            {
                "key": key,
                "label": label,
                "value": value,
                "status": field_status,
                "status_label": FACT_STATUS_LABELS.get(field_status, field_status),
                "source_url": str(field_source.get("url") or "") if field_source else "",
                "source_title": str(field_source.get("title") or "") if field_source else "",
                "missing": not bool(value),
            }
        )
    return {
        "available": True,
        "company_name": clean_text(raw.get("company_name"), max_len=120),
        "verification_status": status,
        "verification_status_label": FACT_STATUS_LABELS.get(status, status),
        "query_mode": clean_text(raw.get("query_mode"), max_len=20) or "off",
        "verified_at": clean_text(raw.get("verified_at"), max_len=40),
        "created_at": clean_text(raw.get("created_at"), max_len=40),
        "updated_at": clean_text(raw.get("updated_at"), max_len=40),
        "fields": fields,
        "shareholders": normalize_shareholders(raw.get("shareholders")),
        "key_personnel": normalize_key_personnel(raw.get("key_personnel")),
        "risk_items": normalize_risk_items(raw.get("risk_items")),
        "sources": sources,
        "has_verified_business_info": status in ("user_verified", "official_verified"),
    }


__all__ = [
    "BUSINESS_INFO_MODES",
    "COMPANY_FACT_FIELDS",
    "FACT_STATUS_LABELS",
    "VERIFICATION_STATUSES",
    "build_company_facts_view",
    "clean_text",
    "clean_url",
    "extract_candidates_from_web_results",
    "merge_candidates_into_facts",
    "normalize_fact_status",
    "normalize_key_personnel",
    "normalize_risk_items",
    "normalize_shareholders",
    "normalize_sources",
]
