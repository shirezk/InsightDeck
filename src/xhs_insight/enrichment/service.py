"""第三方网页补充服务：会话预算、缓存、过滤、追踪与模板处理器调度。"""

from __future__ import annotations

import hashlib
import os
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from ..config import WebSupplementConfig, WebSupplementTemplateConfig
from ..pipeline.relevance import normalize_text
from ..resilience.clock import SystemClock
from ..utils import to_iso
from .cache import WebSupplementCacheRepo, url_hash
from .client import DeepSeekWebClient
from .filters import filter_web_results
from .models import (
    SupplementEntry,
    WebApiError,
    WebFetchResult,
    WebSearchQuery,
    WebSearchResult,
    WebSupplementOutcome,
)


def _compose_ori_question(ctx: Any) -> str:
    keyword = str(getattr(getattr(ctx, "request", None), "keyword", "") or "").strip()
    params = getattr(ctx, "params", None) or {}
    parts = [keyword]
    for key, value in params.items():
        if value in (None, "", [], {}):
            continue
        if isinstance(value, list):
            text = "、".join(str(item) for item in value if item not in (None, ""))
        else:
            text = str(value)
        if text:
            parts.append(f"{key}:{text}")
    return " ".join(parts)[:600]


def _search_ttl(kind: str, config: WebSupplementConfig, template_cfg: WebSupplementTemplateConfig) -> int:
    if template_cfg.cache_ttl_s:
        return int(template_cfg.cache_ttl_s)
    key = str(kind or "").lower()
    if key in ("price", "price_spec", "official_price", "spec"):
        return int(config.cache_ttl_price_s)
    if key in ("review", "reputation", "benchmark", "sentiment"):
        return int(config.cache_ttl_review_s)
    return int(config.cache_ttl_context_s)


class WebSupplementSession:
    """单次模板分析内的外部补充会话，处理预算、缓存、追踪和失败降级。"""

    def __init__(
        self,
        *,
        task_id: str,
        template_id: str,
        ori_question: str,
        config: WebSupplementConfig,
        template_cfg: WebSupplementTemplateConfig,
        cache: WebSupplementCacheRepo,
        client: Any,
        clock: Any,
        logger: Any = None,
    ) -> None:
        self.task_id = task_id
        self.template_id = template_id
        self.ori_question = ori_question
        self.config = config
        self.template_cfg = template_cfg
        self.cache = cache
        self.client = client
        self.clock = clock
        self.logger = logger
        self.started = time.monotonic()
        self.deadline = self.started + float(config.task_budget_s)
        self.provider = str(config.provider or "deepseek")
        self.query_count = 0
        self.fetch_count = 0
        self.cache_hit_count = 0
        self.fetch_cache_hit_count = 0
        self.error_count = 0
        self.kept_count = 0
        self.total_result_count = 0
        self.auth_failed = False
        self.billing_insufficient = False
        self.budget_exhausted = False
        self.daily_budget_exhausted = False
        self.warnings: list[str] = []

    @property
    def unit_cost_cny(self) -> float:
        return max(0.0, float(self.config.price_per_thousand_cny)) / 1000.0

    def _deadline_exceeded(self) -> bool:
        return time.monotonic() > self.deadline

    def _daily_budget_remaining(self) -> bool:
        budget = float(self.config.daily_budget_cny or 0)
        if budget <= 0:
            return True
        spent = self.cache.daily_spend_cny()
        return spent + self.unit_cost_cny <= budget + 1e-9

    def _skip_reason(self, *, is_fetch: bool = False) -> str:
        if self.auth_failed:
            return "auth_failed"
        if self.billing_insufficient:
            return "billing_insufficient"
        if is_fetch and self.fetch_count >= int(self.config.max_fetch_per_task):
            return "fetch_budget_exhausted"
        if not is_fetch and self.query_count >= int(self.config.max_queries_per_task):
            return "query_budget_exhausted"
        if self._deadline_exceeded():
            return "task_timeout"
        if not self._daily_budget_remaining():
            self.daily_budget_exhausted = True
            return "daily_budget_exhausted"
        return ""

    def _record(
        self,
        *,
        entity_key: str,
        request_kind: str,
        query_kind: str,
        query_text: str,
        status: str,
        error_code: str = "",
        result_count: int = 0,
        kept_count: int = 0,
        latency_ms: int = 0,
        cache_hit: bool = False,
        cost_cny: float = 0.0,
    ) -> None:
        try:
            self.cache.record_trace(
                task_id=self.task_id,
                template_id=self.template_id,
                entity_key=entity_key,
                request_kind=request_kind,
                query_kind=query_kind,
                query_text=query_text,
                provider=self.provider,
                status=status,
                error_code=error_code,
                result_count=result_count,
                kept_count=kept_count,
                latency_ms=latency_ms,
                cache_hit=cache_hit,
                cost_cny=cost_cny,
            )
        except Exception:  # noqa: BLE001
            pass

    async def search(self, query: WebSearchQuery) -> list[WebSearchResult]:
        entity_key = query.require_entity or query.kind
        cleaned = " ".join(str(query.query or "").split())
        if not cleaned:
            return []
        count = int(query.count or self.config.default_count)
        count = max(1, min(50, count))
        need_content = (
            bool(query.need_content)
            if query.need_content is not None
            else bool(self.template_cfg.need_content or self.config.default_need_content)
        )
        ori_question = query.ori_question or self.ori_question
        cache_key = "|".join(
            [
                self.provider,
                normalize_text(cleaned),
                str(count),
                "1" if need_content else "0",
                hashlib.sha1(normalize_text(ori_question).encode("utf-8")).hexdigest()[:16],
            ]
        )
        min_rerank = (
            float(query.min_rerank_score)
            if query.min_rerank_score is not None
            else float(self.config.min_rerank_score)
        )
        min_authority = (
            int(query.min_authority)
            if query.min_authority is not None
            else int(self.config.min_authority)
        )
        max_age = query.max_age_days if query.max_age_days is not None else self.template_cfg.max_age_days
        now = self.clock.now()

        # 命中缓存时不消耗单任务查询预算，即使额度或认证状态异常也能复用已有结果
        cached = self.cache.get_search_cache(cache_key)
        if cached is not None:
            results = [
                item
                for item in (WebSearchResult.from_api(raw) for raw in cached)
                if item is not None
            ]
            filtered = filter_web_results(
                results,
                entity=query.require_entity,
                aliases=query.aliases,
                min_rerank_score=min_rerank,
                min_authority=min_authority,
                max_age_days=max_age,
                require_date=query.require_date,
                max_per_domain=query.max_per_domain,
                exclude_keywords=query.exclude_keywords,
                now=now,
            )
            self.cache_hit_count += 1
            self.kept_count += len(filtered)
            self.total_result_count += len(results)
            self._record(
                entity_key=entity_key,
                request_kind="search",
                query_kind=query.kind,
                query_text=cleaned,
                status="cached",
                result_count=len(results),
                kept_count=len(filtered),
                cache_hit=True,
            )
            return filtered

        skip_reason = self._skip_reason(is_fetch=False)
        if skip_reason:
            if skip_reason in ("query_budget_exhausted", "task_timeout", "daily_budget_exhausted"):
                self.budget_exhausted = True
            self._record(
                entity_key=entity_key,
                request_kind="search",
                query_kind=query.kind,
                query_text=cleaned,
                status="skipped",
                error_code=skip_reason,
            )
            return []

        started = time.monotonic()
        try:
            results = await self.client.search(
                cleaned,
                count=count,
                need_content=need_content,
                ori_question=ori_question,
                localization=query.localization,
            )
        except WebApiError as exc:
            self.error_count += 1
            if exc.code == "auth_failed":
                self.auth_failed = True
            elif exc.code == "billing_insufficient":
                self.billing_insufficient = True
            self._record(
                entity_key=entity_key,
                request_kind="search",
                query_kind=query.kind,
                query_text=cleaned,
                status="error",
                error_code=exc.code,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            return []
        except Exception as exc:  # noqa: BLE001
            self.error_count += 1
            self._record(
                entity_key=entity_key,
                request_kind="search",
                query_kind=query.kind,
                query_text=cleaned,
                status="error",
                error_code=type(exc).__name__,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            return []
        self.query_count += 1
        latency_ms = int((time.monotonic() - started) * 1000)
        payload = [item.model_dump(mode="json") for item in results]
        try:
            self.cache.set_search_cache(
                provider=self.provider,
                cache_key=cache_key,
                query=cleaned,
                query_kind=query.kind,
                count=count,
                need_content=need_content,
                payload=payload,
                ttl_s=int(query.cache_ttl_s or _search_ttl(query.kind, self.config, self.template_cfg)),
            )
        except Exception:  # noqa: BLE001
            pass
        filtered = filter_web_results(
            results,
            entity=query.require_entity,
            aliases=query.aliases,
            min_rerank_score=min_rerank,
            min_authority=min_authority,
            max_age_days=max_age,
            require_date=query.require_date,
            max_per_domain=query.max_per_domain,
            exclude_keywords=query.exclude_keywords,
            now=now,
        )
        self.kept_count += len(filtered)
        self.total_result_count += len(results)
        self._record(
            entity_key=entity_key,
            request_kind="search",
            query_kind=query.kind,
            query_text=cleaned,
            status="ok",
            result_count=len(results),
            kept_count=len(filtered),
            latency_ms=latency_ms,
            cost_cny=self.unit_cost_cny,
        )
        return filtered

    async def fetch(
        self,
        *,
        entity_key: str,
        kind: str,
        url: str,
    ) -> WebFetchResult | None:
        raw = str(url or "").strip()
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        if parts.username or parts.password:
            return None
        max_chars = max(500, int(self.config.max_fetch_chars))
        cached = self.cache.get_fetch_cache(raw)
        if cached is not None:
            self.fetch_cache_hit_count += 1
            self._record(
                entity_key=entity_key,
                request_kind="fetch",
                query_kind=kind,
                query_text=raw,
                status="cached",
                result_count=1,
                kept_count=1,
                cache_hit=True,
            )
            return WebFetchResult(url=raw, title=cached["title"], content=cached["content"][:max_chars])
        skip_reason = self._skip_reason(is_fetch=True)
        if skip_reason:
            if skip_reason in ("fetch_budget_exhausted", "task_timeout", "daily_budget_exhausted"):
                self.budget_exhausted = True
            self._record(
                entity_key=entity_key,
                request_kind="fetch",
                query_kind=kind,
                query_text=raw,
                status="skipped",
                error_code=skip_reason,
            )
            return None
        started = time.monotonic()
        try:
            page = await self.client.fetch(raw)
        except WebApiError as exc:
            self.error_count += 1
            if exc.code == "auth_failed":
                self.auth_failed = True
            elif exc.code == "billing_insufficient":
                self.billing_insufficient = True
            self._record(
                entity_key=entity_key,
                request_kind="fetch",
                query_kind=kind,
                query_text=raw,
                status="error",
                error_code=exc.code,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            return None
        except Exception as exc:  # noqa: BLE001
            self.error_count += 1
            self._record(
                entity_key=entity_key,
                request_kind="fetch",
                query_kind=kind,
                query_text=raw,
                status="error",
                error_code=type(exc).__name__,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            return None
        self.fetch_count += 1
        latency_ms = int((time.monotonic() - started) * 1000)
        content = str(page.content or "")
        stored = content[:max_chars]
        try:
            self.cache.set_fetch_cache(
                provider=self.provider,
                url=raw,
                title=page.title,
                content=stored,
                ttl_s=int(self.config.fetch_cache_ttl_s),
            )
        except Exception:  # noqa: BLE001
            pass
        self._record(
            entity_key=entity_key,
            request_kind="fetch",
            query_kind=kind,
            query_text=raw,
            status="ok",
            result_count=1,
            kept_count=1 if stored else 0,
            latency_ms=latency_ms,
            cost_cny=self.unit_cost_cny,
        )
        if not stored:
            return None
        return WebFetchResult(url=raw, title=page.title, content=stored)

    def summary(self) -> dict[str, Any]:
        duration_ms = int((time.monotonic() - self.started) * 1000)
        if self.auth_failed or self.billing_insufficient:
            status = "failed"
        elif self.error_count or self.budget_exhausted or (self.query_count + self.fetch_count) == 0:
            status = "partial" if self.error_count or self.budget_exhausted else "ok"
        else:
            status = "ok"
        warnings = list(self.warnings)
        if self.auth_failed:
            warnings.append("第三方网页补充认证失败，请检查 DEEPSEEK_API_KEY")
        if self.billing_insufficient:
            warnings.append("第三方网页补充余额不足，已跳过外部检索")
        if self.daily_budget_exhausted:
            warnings.append("第三方网页补充达到当日预算上限，已跳过后续外部检索")
        return {
            "provider": self.provider,
            "enabled": True,
            "status": status,
            "fetched_at": to_iso(self.clock.now()),
            "query_count": self.query_count,
            "fetch_count": self.fetch_count,
            "cache_hit_count": self.cache_hit_count,
            "fetch_cache_hit_count": self.fetch_cache_hit_count,
            "error_count": self.error_count,
            "result_count": self.total_result_count,
            "kept_count": self.kept_count,
            "duration_ms": duration_ms,
            "estimated_cost_cny": round(
                (self.query_count + self.fetch_count) * self.unit_cost_cny, 6
            ),
            "warnings": warnings,
        }


class WebSupplementService:
    """模板分析后的第三方网页补充调度器。"""

    def __init__(
        self,
        settings: Any,
        repo: Any,
        *,
        logger: Any = None,
        clock: Any = None,
        client_factory: Callable[[WebSupplementConfig], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.logger = logger
        self.clock = clock or SystemClock()
        self.cache = WebSupplementCacheRepo(repo.db, self.clock)
        self.client_factory = client_factory

    @property
    def config(self) -> WebSupplementConfig:
        return self.settings.web_supplement

    def _is_enabled(self, template_id: str) -> bool:
        if not self.config.enabled:
            return False
        return bool(self.config.template_config(template_id).enabled)

    def _api_key(self) -> str:
        return os.environ.get(self.config.api_key_env or "DEEPSEEK_API_KEY", "").strip()

    def _make_client(self) -> Any:
        if self.client_factory is not None:
            return self.client_factory(self.config)
        return DeepSeekWebClient(
            api_key=self._api_key(),
            base_url=self.config.base_url,
            timeout_s=self.config.timeout_s,
            retry_max=self.config.retry_max,
        )

    def _log(self, event: str, **fields: Any) -> None:
        if self.logger is None:
            return
        try:
            self.logger.log(event, **fields)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _attach_entries(result: Any, entries: list[SupplementEntry]) -> None:
        if result is None or not entries:
            return
        sections = list(getattr(result, "sections", []) or [])
        for entry in entries:
            keys = {
                normalize_text(entry.entity_key),
                normalize_text(entry.entity_label),
            }
            keys.discard("")
            if not keys:
                continue
            for section in sections:
                for item in getattr(section, "items", []) or []:
                    candidates = {normalize_text(getattr(item, "title", ""))}
                    payload = getattr(item, "payload", {}) or {}
                    for field in ("item_name", "target", "brand", "question", "need", "label", "angle", "topic"):
                        value = payload.get(field)
                        if isinstance(value, str):
                            candidates.add(normalize_text(value))
                    for field in ("objects", "brands", "aliases"):
                        values = payload.get(field)
                        if isinstance(values, list):
                            for value in values:
                                if isinstance(value, str):
                                    candidates.add(normalize_text(value))
                    candidates.discard("")
                    matched = any(
                        key == candidate or (len(key) >= 3 and key in candidate)
                        for key in keys
                        for candidate in candidates
                    )
                    if matched and not payload.get("third_party"):
                        payload["third_party"] = dict(entry.third_party)
                        entry.attached = True
                        break
                if entry.attached:
                    break

    async def search_company_facts(
        self, *, task_id: str, company_name: str, aliases: list[str] | None = None
    ) -> dict[str, Any]:
        """使用公开网页搜索获取公司工商信息候选（只做候选，不替代官方核验）。"""
        from ..pipeline.company_facts import extract_candidates_from_web_results
        from ..utils import to_iso

        company = " ".join(str(company_name or "").split())[:80]
        if not company:
            return {
                "ok": False,
                "status": "invalid_company",
                "warnings": ["公司名称为空，无法检索工商信息"],
                "summary": {},
                "candidates": {"facts": {}, "risk_items": [], "sources": []},
            }
        empty_candidates = {"facts": {}, "risk_items": [], "sources": []}
        if not self.config.enabled:
            return {
                "ok": False,
                "status": "disabled",
                "warnings": ["未启用网页搜索补充，请在数据页开启后再查询工商信息"],
                "summary": {},
                "candidates": empty_candidates,
            }
        if self.client_factory is None and not self._api_key():
            return {
                "ok": False,
                "status": "missing_api_key",
                "warnings": ["未配置 DeepSeek API Key，无法通过网页搜索查询工商信息候选"],
                "summary": {},
                "candidates": empty_candidates,
            }
        template_id = "company_reputation"
        template_cfg = self.config.template_config(template_id)
        client = self._make_client()
        session = WebSupplementSession(
            task_id=str(task_id or ""),
            template_id=template_id,
            ori_question=f"了解「{company}」的公开工商登记信息（注册资本、股东、成立日期、经营风险等）",
            config=self.config,
            template_cfg=template_cfg,
            cache=self.cache,
            client=client,
            clock=self.clock,
            logger=self.logger,
        )
        alias_part = " ".join(str(item) for item in (aliases or []) if str(item).strip())[:80]
        queries = [
            f"{company} 国家企业信用信息公示系统 注册资本 统一社会信用代码 法定代表人",
            f"{company} 股东 主要人员 实缴资本 成立日期",
            f"{company} 行政处罚 经营异常 被执行人 劳动争议 {alias_part}".strip(),
        ]
        collected: list[dict[str, Any]] = []
        try:
            for query_text in queries:
                results = await session.search(
                    WebSearchQuery(
                        kind="context",
                        query=query_text,
                        count=max(3, min(5, int(self.config.default_count or 5))),
                        need_content=False,
                        min_rerank_score=0.0,
                        min_authority=0,
                        max_per_domain=2,
                        require_entity=None,
                    )
                )
                collected.extend(item.model_dump(mode="json") for item in results)
        except Exception as exc:  # noqa: BLE001
            session.warnings.append(f"公司工商信息网页搜索异常：{type(exc).__name__}")
        finally:
            close = getattr(client, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass
        accessed_at = to_iso(self.clock.now())
        # 保留每个 URL 首次出现顺序，避免同一来源重复占位
        deduped: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for item in collected:
            url = str(item.get("url") or "")
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            deduped.append(item)
        candidates = extract_candidates_from_web_results(deduped[:12], accessed_at=accessed_at)
        summary = session.summary()
        warnings = list(dict.fromkeys(list(session.warnings or [])))
        if not deduped and not warnings:
            warnings.append("未检索到相关公开工商信息候选，请手动核验或填写")
        self._log(
            "company_facts_search",
            task_id=task_id,
            status=summary.get("status") or ("ok" if deduped else "empty"),
            query_count=summary.get("query_count"),
            result_count=len(deduped),
            candidate_fields=sorted(candidates.get("facts", {}).keys()),
            error_count=summary.get("error_count"),
        )
        return {
            "ok": bool(deduped),
            "status": summary.get("status") or ("ok" if deduped else "empty"),
            "warnings": warnings,
            "summary": summary,
            "candidates": candidates,
        }

    async def enrich_outcome(self, ctx: Any, outcome: Any) -> None:
        template_id = str(getattr(getattr(ctx, "definition", None), "template_id", "") or "")
        if not template_id or template_id == "pain_point" or outcome is None:
            return
        if not self._is_enabled(template_id):
            return
        result = getattr(outcome, "template_result", None)
        if result is None:
            return
        if self.client_factory is None and not self._api_key():
            result.metrics["web_supplement"] = {
                "provider": self.config.provider,
                "enabled": False,
                "status": "missing_api_key",
                "warnings": ["未配置 DeepSeek API Key，已跳过第三方网页补充"],
            }
            return
        template_cfg = self.config.template_config(template_id)
        client = self._make_client()
        session = WebSupplementSession(
            task_id=str(getattr(ctx, "task_id", "")),
            template_id=template_id,
            ori_question=_compose_ori_question(ctx),
            config=self.config,
            template_cfg=template_cfg,
            cache=self.cache,
            client=client,
            clock=self.clock,
            logger=self.logger,
        )
        from . import handlers

        handler = handlers.get_handler(template_id)
        outcome_payload = WebSupplementOutcome()
        try:
            if handler is not None:
                outcome_payload = await handler(ctx, result, session, template_cfg)
                self._attach_entries(result, outcome_payload.entries)
        except Exception as exc:  # noqa: BLE001
            session.warnings.append(f"第三方网页补充处理异常：{type(exc).__name__}")
            self._log(
                "web_supplement",
                task_id=session.task_id,
                template_id=template_id,
                status="failed",
                error=type(exc).__name__,
            )
        finally:
            close = getattr(client, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass
        summary = session.summary()
        summary["entities"] = [entry.model_dump(mode="json") for entry in outcome_payload.entries]
        warnings = list(dict.fromkeys([*summary.get("warnings", []), *outcome_payload.warnings]))
        summary["warnings"] = warnings
        result.metrics["web_supplement"] = summary
        if outcome_payload.entries:
            limitation = "第三方网页信息来自公开网页检索，仅供补充参考，价格、政策与评价以官方或实际页面为准。"
            if limitation not in result.limitations:
                result.limitations.append(limitation)
        # analyze 缓存中的结果同步更新，保证 report 阶段读取到 third_party 与 metrics
        try:
            from ..pipeline.templates.common import findings_from_template_result, remember_template_state

            outcome.findings = findings_from_template_result(result)
            remember_template_state(
                ctx,
                result=result,
                findings=outcome.findings,
                tags=list(getattr(outcome, "tags", None) or []),
            )
        except Exception:  # noqa: BLE001
            pass
        self._log(
            "web_supplement",
            task_id=session.task_id,
            template_id=template_id,
            status=summary.get("status"),
            query_count=summary.get("query_count"),
            fetch_count=summary.get("fetch_count"),
            cache_hit_count=summary.get("cache_hit_count"),
            entity_count=len(outcome_payload.entries),
            error_count=summary.get("error_count"),
        )

    async def enrich_pain_point(
        self,
        ctx: Any,
        doc: Any,
        pain_points: list[Any],
        opportunities: list[dict[str, Any]],
    ) -> None:
        template_id = "pain_point"
        if not self._is_enabled(template_id):
            return
        if self.client_factory is None and not self._api_key():
            doc.web_supplement = {
                "provider": self.config.provider,
                "enabled": False,
                "status": "missing_api_key",
                "warnings": ["未配置 DeepSeek API Key，已跳过第三方网页补充"],
            }
            return
        template_cfg = self.config.template_config(template_id)
        client = self._make_client()
        session = WebSupplementSession(
            task_id=str(getattr(ctx, "task_id", "")),
            template_id=template_id,
            ori_question=_compose_ori_question(ctx),
            config=self.config,
            template_cfg=template_cfg,
            cache=self.cache,
            client=client,
            clock=self.clock,
            logger=self.logger,
        )
        from . import handlers

        outcome_payload = WebSupplementOutcome()
        try:
            handler = handlers.get_handler(template_id)
            if handler is not None:
                outcome_payload = await handler(ctx, doc, pain_points, opportunities, session, template_cfg)
        except Exception as exc:  # noqa: BLE001
            session.warnings.append(f"第三方网页补充处理异常：{type(exc).__name__}")
        finally:
            close = getattr(client, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass
        summary = session.summary()
        summary["entities"] = [entry.model_dump(mode="json") for entry in outcome_payload.entries]
        summary["warnings"] = list(
            dict.fromkeys([*summary.get("warnings", []), *outcome_payload.warnings])
        )
        doc.web_supplement = summary
        if outcome_payload.entries:
            limitation = "第三方网页信息来自公开网页检索，仅供补充参考，价格、政策与评价以官方或实际页面为准。"
            if limitation not in doc.limitations:
                doc.limitations.append(limitation)
        self._log(
            "web_supplement",
            task_id=session.task_id,
            template_id=template_id,
            status=summary.get("status"),
            query_count=summary.get("query_count"),
            fetch_count=summary.get("fetch_count"),
            cache_hit_count=summary.get("cache_hit_count"),
            entity_count=len(outcome_payload.entries),
            error_count=summary.get("error_count"),
        )


__all__ = ["WebSupplementService", "WebSupplementSession"]
