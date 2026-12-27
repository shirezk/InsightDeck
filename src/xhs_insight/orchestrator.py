"""任务编排器：采集降级链、缓存、分析、报告与健康视图。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from .adapters.bilibili import BilibiliAdapter
from .adapters.douyin import DouyinAdapter
from .adapters.fixture import DemoFixtureAdapter
from .adapters.mcp_client import MCPClient
from .adapters.openany import OpenAnyAdapter
from .adapters.weibo import WeiboAdapter
from .adapters.xpzouying import XpzouyingAdapter
from .adapters.zhihu import ZhihuAdapter
from .analysis_templates import get_registry
from .config import Settings, SourceConfig, resolve_author_salt
from .llm.client import LLMClient, LLMOutputError
from .llm.prompts import (
    REPORT_SCHEMA_SUMMARY,
    build_repair_messages,
    build_report_messages,
)
from .models import (
    CollectRequest,
    Comment,
    FallbackReason,
    Note,
    Outcome,
    PainPoint,
    QualityReport,
    ReportLLMInfo,
    ReportStats,
    ReportStatus,
    ReportWriterResult,
    TaskMode,
    TemplatePayload,
    platform_label,
)
from .observability.logging import EventLogger
from .observability.notify import WebhookNotifier
from .pipeline.analyze import AnalysisFailed, AnalysisPipeline, AnalysisOutcome
from .pipeline.anonymize import mask_pii, normalize_text, sha256_hex
from .pipeline.corpus import build_corpus
from .pipeline.planner import (
    build_execution_llm_config,
    build_plan_bundle,
    finalize_plan,
)
from .pipeline.demo_analyzer import DemoRuleWriter
from .pipeline.importer import ImportResult, ManualImporter
from .pipeline.normalize import Normalizer
from .pipeline.quality import evaluate_quality
from .pipeline.relevance import company_search_keywords, filter_relevant_corpus
from .pipeline.report import (
    build_document,
    build_platform_matrix,
    compose_limitations,
    render_markdown,
    save_report_files,
)
from .pipeline.templates import (
    TemplateRunContext,
    TemplateStrategyError,
    get_strategy,
)
from .resilience.breaker import CircuitBreaker
from .resilience.budget import Deadline
from .resilience.clock import Clock, SystemClock
from .resilience.errors import (
    AdapterError,
    ClassifiedError,
    ErrorType,
    LocalRateLimited,
    classify_exception,
)
from .resilience.rate_limit import RateLimiter
from .resilience.retry import RetrySettings, execute_with_retry
from .storage.repository import Repository, TERMINAL_STATUSES
from .storage.sqlite import Database
from .utils import date_bucket, dumps_json, loads_json, parse_iso, to_iso

ProgressCallback = Callable[[str, str, int], None]


def quality_payload(verdict: QualityReport) -> dict[str, Any]:
    return {
        **verdict.components.model_dump(),
        "noise_ratio": verdict.noise_ratio,
        "duplicate_ratio": verdict.duplicate_ratio,
        "effective_comments": verdict.effective_comments,
        "invalid_ratio": verdict.invalid_ratio,
        "reasons": verdict.reasons,
    }


class AnalysisReuseError(Exception):
    """复用已有语料创建分析子任务校验失败；Web 层按 code / status_code 返回错误。"""

    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        repo: Repository,
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.repo = repo
        self.clock = clock or SystemClock()
        self.salt = resolve_author_salt(settings)
        self.normalizer = Normalizer(self.salt, settings.quality_gate.noise_keywords)
        self.breaker = CircuitBreaker(db, settings.resilience.breaker, self.clock)
        self.rate_limiter = RateLimiter(
            db, settings.resilience.rate_limit.per_source, self.clock
        )
        self.analyzer = AnalysisPipeline(settings, repo, self.clock)
        # 模板注册表：仅内置定义，启动时由 Web 层同步到 report_templates
        self.templates = get_registry()
        # 模板分析 → 报告构建的进程内交接（持久化仍以 report_findings / corpus_tags 为准）
        self._template_results: dict[str, dict[str, Any]] = {}
        # 单任务临时 LLM 配置（由自动分析方案推导，不修改全局 settings.llm）
        self._task_llm_configs: dict[str, Any] = {}
        from .enrichment import WebSupplementService

        self.web_supplement = WebSupplementService(
            settings, repo, logger=None, clock=self.clock
        )
        self.importer = ManualImporter(settings, repo, self.normalizer, self.clock)
        self.logger = EventLogger(settings)
        self.web_supplement.logger = self.logger
        self.notifier = WebhookNotifier(settings, self.logger)
        self._health_probe_cache: dict[str, dict[str, Any]] = {}
        self.live: dict[str, dict[str, Any]] = {}
        self.breaker.ensure_sources(settings.health_source_ids())

    # ---------- progress ----------

    def _emit(
        self,
        task_id: str,
        progress: ProgressCallback | None,
        stage: str,
        message: str,
        percent: int,
    ) -> None:
        entry = self.live.setdefault(task_id, {"logs": []})
        logs = entry.get("logs") or []
        logs.append({"stage": stage, "message": message, "percent": percent})
        entry.update(
            {
                "stage": stage,
                "message": message,
                "percent": percent,
                "active": percent < 100,
                "updated_at": to_iso(self.clock.now()),
                "logs": logs[-8:],
            }
        )
        if progress is not None:
            progress(stage, message, percent)

    def live_state(self, task_id: str) -> dict[str, Any] | None:
        return self.live.get(task_id)

    # ---------- adapters ----------

    def _create_adapter(self, src: SourceConfig) -> Any:
        if src.type == "fixture":
            return DemoFixtureAdapter(src.id, self.normalizer, self.clock, platform=src.platform_name)
        if src.type == "mcp":
            client = MCPClient(src, base_dir=self.settings.base_dir)
            if "openany" in src.id:
                return OpenAnyAdapter(src, self.normalizer, client)
            platform = src.platform_name
            if platform == "bilibili":
                return BilibiliAdapter(src, self.normalizer, client)
            if platform == "weibo":
                return WeiboAdapter(src, self.normalizer, client)
            if platform == "zhihu":
                return ZhihuAdapter(src, self.normalizer, client)
            if platform == "douyin":
                return DouyinAdapter(src, self.normalizer, client)
            if platform == "xiaohongshu":
                return XpzouyingAdapter(src, self.normalizer, client)
            raise AdapterError(
                f"暂不支持平台 {platform} 的 MCP 适配器", ErrorType.SCHEMA_INVALID
            )
        raise AdapterError(f"暂不支持的源类型：{src.type}", ErrorType.SCHEMA_INVALID)

    # ---------- task creation ----------

    def _compute_cache_key(self, request: CollectRequest) -> str:
        components = [
            request.keyword.strip(),
            str(request.max_notes),
            str(request.max_comments_per_note),
            str(request.max_total_comments),
            dumps_json(request.quality_gate.model_dump(mode="json")),
            ",".join(sorted(request.platforms)),
            dumps_json(
                {key: quota.model_dump(mode="json") for key, quota in sorted(request.platform_quotas.items())}
            ),
            date_bucket(self.clock.now(), self.settings.app.timezone),
        ]
        return sha256_hex("|".join(components))

    def prepare_task(self, request: CollectRequest, *, mode: str = TaskMode.RUN.value) -> dict[str, Any]:
        if request.demo_mode:
            demo = self.settings.demo_source()
            if demo is None:
                raise AdapterError("配置中缺少演示数据源（type: fixture，id: demo_xhs）", ErrorType.SCHEMA_INVALID)
            request = request.model_copy(update={"source_policy": demo.id, "platforms": []})
        elif request.platforms and request.source_policy == "default":
            request = request.model_copy(update={"source_policy": "multi_platform"})
        # 模板与参数校验：旧请求缺省 pain_point，非法参数抛出 TemplateParamsError
        definition = self.templates.require(request.template_id, self.repo)
        template_params = self.templates.validate_params(
            definition.template_id, request.template_params, repo=self.repo
        )
        request = request.model_copy(
            update={
                "template_id": definition.template_id,
                "template_params": template_params,
            }
        )
        # 监控模板必须重新采集当前样本快照，不复用当天缓存
        if definition.template_id == "monitoring" and not request.refresh:
            request = request.model_copy(update={"refresh": True})
        cache_key = None
        if request.source_policy in ("default", "multi_platform") and not request.demo_mode:
            cache_key = self._compute_cache_key(request)
        params_json = dumps_json(request.model_dump(mode="json"))
        return self.repo.create_task(
            task_id=str(uuid.uuid4()),
            keyword=request.keyword,
            mode=mode,
            status="pending",
            params_json=params_json,
            cache_key=cache_key,
            source_policy=request.source_policy,
            template_id=definition.template_id,
            template_version=definition.version,
            template_params_json=dumps_json(template_params),
        )

    def _request_from_task(self, task: dict[str, Any]) -> CollectRequest:
        """从任务行还原 CollectRequest；缺失或非法字段回退到默认值。"""
        raw = loads_json(task.get("params_json"), {}) or {}
        data = raw if isinstance(raw, dict) else {}
        keyword = " ".join(str(data.get("keyword") or task.get("keyword") or "").split())
        payload: dict[str, Any] = {
            "keyword": keyword,
            "quality_gate": self.settings.quality_gate,
        }
        for key in (
            "max_notes",
            "max_comments_per_note",
            "max_total_comments",
            "quality_gate",
            "source_policy",
            "allow_manual_fallback",
            "refresh",
            "demo_mode",
            "platforms",
            "platform_quotas",
        ):
            if key in data:
                payload[key] = data[key]
        try:
            return CollectRequest.model_validate(payload)
        except ValidationError:
            return CollectRequest(keyword=keyword, quality_gate=self.settings.quality_gate)

    def create_reuse_analysis(
        self,
        task_id: str,
        template_id: str = "pain_point",
        template_params: Any = None,
        *,
        ensure_idle: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """基于来源任务语料创建分析子任务：校验来源/模板/参数，事务复制语料且不触发任何平台请求。"""
        source_task_id = task_id
        source = self.repo.get_task(source_task_id)
        if source is None:
            raise AnalysisReuseError("TASK_NOT_FOUND", "来源任务不存在", status_code=404)
        definition = self.templates.require(template_id, self.repo)
        params = self.templates.validate_params(
            definition.template_id, template_params, repo=self.repo
        )
        note_count, _comment_count = self.repo.count_task_data(source_task_id)
        if note_count <= 0:
            raise AnalysisReuseError("CORPUS_EMPTY", "来源任务没有可复用的笔记", status_code=409)
        if ensure_idle is not None:
            ensure_idle()
        base_request = self._request_from_task(source)
        request = base_request.model_copy(
            update={
                "template_id": definition.template_id,
                "template_params": params,
                "refresh": False,
            }
        )
        child_task_id = str(uuid.uuid4())
        try:
            child = self.repo.create_reuse_analysis_task(
                task_id=child_task_id,
                source_task_id=source_task_id,
                params_json=dumps_json(request.model_dump(mode="json")),
                keyword=str(source.get("keyword") or request.keyword),
                mode=TaskMode.RUN.value,
                status="pending",
                source_policy=request.source_policy,
                template_id=definition.template_id,
                template_version=definition.version,
                template_params_json=dumps_json(params),
            )
        except ValueError as exc:
            message = str(exc)
            if "不存在" in message:
                raise AnalysisReuseError("TASK_NOT_FOUND", message, status_code=404) from exc
            raise AnalysisReuseError("CORPUS_EMPTY", message, status_code=409) from exc
        self.logger.log(
            "analysis_reuse_created",
            task_id=child_task_id,
            parent_task_id=source_task_id,
            template_id=definition.template_id,
            copied_notes=int(child.get("copied_notes") or 0),
            copied_comments=int(child.get("copied_comments") or 0),
            copied_attempts=int(child.get("copied_attempts") or 0),
        )
        return child

    # ---------- data helpers ----------

    def _recompute_task_stats(
        self,
        task_id: str,
        request: CollectRequest,
        comments_enabled: bool,
    ) -> QualityReport:
        notes = self.repo.load_notes(task_id)
        comments = self.repo.load_comments(task_id)
        verdict = evaluate_quality(
            notes,
            comments,
            request.quality_gate,
            invalid_ratio=0.0,
            comments_enabled=comments_enabled,
            now=self.clock.now(),
        )
        self.repo.update_task(
            task_id,
            notes_count=len(notes),
            comments_count=len(comments),
            quality_score=verdict.score,
            quality_components_json=dumps_json(quality_payload(verdict)),
            stale=1 if verdict.stale else 0,
        )
        return verdict

    def _save_with_dedupe(
        self,
        task_id: str,
        notes_batch: list[Note],
        comments_batch: list[Comment],
    ) -> tuple[int, int]:
        existing_notes = self.repo.load_notes(task_id)
        existing_comments = self.repo.load_comments(task_id)
        existing_note_keys = {
            (note.platform or "xiaohongshu", note.note_id) for note in existing_notes
        }
        existing_comment_keys = {
            (comment.platform or "xiaohongshu", comment.comment_id) for comment in existing_comments
        }
        by_title: dict[tuple[str, str], list[Note]] = {}
        by_title_cross: dict[str, list[Note]] = {}
        for note in existing_notes:
            platform = note.platform or "xiaohongshu"
            title_key = normalize_text(note.title)
            by_title.setdefault((platform, title_key), []).append(note)
            by_title_cross.setdefault(title_key, []).append(note)

        to_insert_notes: list[Note] = []
        accepted_keys: set[tuple[str, str]] = set()
        batch_seen: set[tuple[str, str]] = set()
        cross_platform_skipped = 0
        for note in notes_batch:
            platform = note.platform or "xiaohongshu"
            note_key = (platform, note.note_id)
            if note_key in batch_seen:
                continue
            batch_seen.add(note_key)
            if note_key in existing_note_keys:
                accepted_keys.add(note_key)
                continue
            is_duplicate = False
            title_text = normalize_text(note.title)
            for other in by_title.get((platform, title_text), []):
                if not note.author_hash or not other.author_hash:
                    continue
                if note.author_hash != other.author_hash:
                    continue
                a = normalize_text(note.content)[:80]
                b = normalize_text(other.content)[:80]
                if a and b and SequenceMatcher(None, a, b).ratio() >= 0.9:
                    is_duplicate = True
                    break
            if not is_duplicate:
                a_cross = normalize_text(note.content)[:200]
                for other in by_title_cross.get(title_text, []):
                    if (other.platform or "xiaohongshu") == platform:
                        continue
                    b_cross = normalize_text(other.content)[:200]
                    if (
                        a_cross
                        and b_cross
                        and SequenceMatcher(None, a_cross, b_cross).ratio() >= 0.95
                    ):
                        is_duplicate = True
                        cross_platform_skipped += 1
                        break
            if is_duplicate:
                continue
            to_insert_notes.append(note)
            accepted_keys.add(note_key)
            by_title.setdefault((platform, title_text), []).append(note)
            by_title_cross.setdefault(title_text, []).append(note)

        to_insert_comments: list[Comment] = []
        comment_seen: set[tuple[str, str]] = set()
        for comment in comments_batch:
            platform = comment.platform or "xiaohongshu"
            comment_key = (platform, comment.comment_id)
            if comment_key in comment_seen or comment_key in existing_comment_keys:
                continue
            comment_seen.add(comment_key)
            if (platform, comment.note_id) not in accepted_keys:
                continue
            to_insert_comments.append(comment)
        if cross_platform_skipped:
            self.logger.log(
                "cross_platform_dedupe",
                task_id=task_id,
                skipped=cross_platform_skipped,
            )
        if not to_insert_notes and not to_insert_comments:
            return 0, 0
        return self.repo.save_notes_comments(task_id, to_insert_notes, to_insert_comments)

    @staticmethod
    def _attempt_summary(
        source_id: str,
        outcome: str,
        error_type: str | None,
        notes_valid: int,
        comments_valid: int,
        latency_ms: int | None,
        platform: str | None = None,
    ) -> dict[str, Any]:
        return {
            "source_id": source_id,
            "platform": platform or "",
            "outcome": outcome,
            "error_type": error_type,
            "notes_valid": notes_valid,
            "comments_valid": comments_valid,
            "latency_ms": latency_ms,
        }

    def _record_attempt(
        self,
        *,
        task_id: str,
        source_id: str,
        order: int,
        outcome: str,
        started_at: str,
        platform: str | None = None,
        error_type: str | None = None,
        error_detail: str | None = None,
        notes_raw: int = 0,
        comments_raw: int = 0,
        notes_valid: int = 0,
        comments_valid: int = 0,
        quality_score: float | None = None,
        breaker_state_before: str | None = None,
        breaker_state_after: str | None = None,
        latency_ms: int | None = None,
    ) -> dict[str, Any]:
        finished_at = to_iso(self.clock.now())
        self.repo.insert_attempt(
            task_id=task_id,
            source_id=source_id,
            platform=platform,
            attempt_order=order,
            started_at=started_at,
            finished_at=finished_at,
            outcome=outcome,
            error_type=error_type,
            error_detail=(error_detail or None) and error_detail[:300],
            notes_raw=notes_raw,
            comments_raw=comments_raw,
            notes_valid=notes_valid,
            comments_valid=comments_valid,
            quality_score=quality_score,
            breaker_state_before=breaker_state_before,
            breaker_state_after=breaker_state_after,
            latency_ms=latency_ms,
        )
        self.logger.log(
            "source_attempt",
            task_id=task_id,
            source_id=source_id,
            platform=platform or "",
            outcome=outcome,
            error_type=error_type,
            notes_valid=notes_valid,
            comments_valid=comments_valid,
            quality_score=quality_score,
            latency_ms=latency_ms,
        )
        return self._attempt_summary(
            source_id, outcome, error_type, notes_valid, comments_valid, latency_ms, platform=platform
        )

    # ---------- collection ----------

    async def _fetch_source(
        self,
        adapter: Any,
        src: SourceConfig,
        request: CollectRequest,
        task_deadline: Deadline,
        is_fixture: bool,
    ) -> tuple[list[Note], list[Comment], Any]:
        res_cfg = self.settings.resilience
        retry_settings = RetrySettings(**res_cfg.retry.model_dump())
        source_deadline = task_deadline.capped(res_cfg.source_deadline_s)
        search_timeout = float(src.timeout_s or res_cfg.call_timeout_s.search)
        comments_timeout = float(src.timeout_s or res_cfg.call_timeout_s.comments)

        async def call(factory: Callable[[], Any], timeout_s: float):
            async def operation():
                if source_deadline.expired():
                    raise ClassifiedError(ErrorType.TIMEOUT, "数据源时间预算已耗尽")
                if not is_fixture:
                    if not await self.rate_limiter.acquire(
                        src.id, self.clock, deadline=source_deadline
                    ):
                        raise LocalRateLimited()
                allowed = max(0.1, min(timeout_s, source_deadline.remaining()))
                return await asyncio.wait_for(factory(), timeout=allowed)

            return await execute_with_retry(
                operation,
                settings=retry_settings,
                clock=self.clock,
                deadline=source_deadline,
            )

        search_keywords = [request.keyword]
        if request.template_id == "company_reputation":
            params = request.template_params if isinstance(request.template_params, dict) else {}
            raw_aliases = params.get("company_aliases")
            aliases = raw_aliases if isinstance(raw_aliases, list) else ([raw_aliases] if raw_aliases else [])
            expanded = company_search_keywords(
                params.get("company_name") or request.keyword,
                aliases,
                job_role=params.get("job_role") or "",
                existing_keyword=request.keyword,
                limit=4,
            )
            if expanded:
                search_keywords = expanded
        notes: list[Note] = []
        if len(search_keywords) <= 1:
            notes = await call(
                lambda: adapter.search_notes(search_keywords[0], request.max_notes),
                search_timeout,
            )
        else:
            seen_note_keys: set[tuple[str, str]] = set()
            for keyword_index, keyword in enumerate(search_keywords):
                if len(notes) >= request.max_notes or source_deadline.expired():
                    break
                try:
                    batch = await call(
                        lambda kw=keyword: adapter.search_notes(kw, request.max_notes),
                        search_timeout,
                    )
                except LocalRateLimited:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if notes:
                        self.logger.log(
                            "company_keyword_search_partial",
                            source_id=src.id,
                            keyword=keyword,
                            error_type=type(exc).__name__,
                            kept_notes=len(notes),
                        )
                        break
                    raise
                for note in batch:
                    key = ((note.platform or "xiaohongshu").strip().lower(), note.note_id)
                    if key in seen_note_keys:
                        continue
                    seen_note_keys.add(key)
                    notes.append(note)
                    if len(notes) >= request.max_notes:
                        break
                if keyword_index == 0 and len(notes) >= request.max_notes:
                    break
        # 评论比字幕更影响样本质量：先抓评论，再补充字幕，避免本地限流时先把预算耗在字幕上
        comments: list[Comment] = []
        comments_enabled = request.max_comments_per_note > 0
        if comments_enabled and notes:
            remaining = request.max_total_comments
            max_random = res_cfg.rate_limit.per_source.max_random_delay_ms / 1000.0
            for index, note in enumerate(notes):
                if remaining <= 0:
                    break
                limit = min(request.max_comments_per_note, remaining)
                try:
                    batch = await call(
                        lambda note=note, limit=limit: adapter.get_comments(note.note_id, limit),
                        comments_timeout,
                    )
                except LocalRateLimited:
                    # 评论阶段触及本地限流时保留已拿到的笔记与评论，由平台质量门槛判断是否可用
                    break
                except Exception as exc:  # noqa: BLE001
                    # 单篇评论失败（如平台对评论接口限流/验证码）不能丢弃已采集的笔记，
                    # 停止后续评论抓取并由平台质量门槛决定是否降级。
                    self.logger.log(
                        "source_comments_interrupted",
                        source_id=src.id,
                        platform=src.platform_name,
                        note_id=note.note_id,
                        error_type=str(getattr(exc, "error_type", type(exc).__name__)),
                        detail=str(exc)[:160],
                    )
                    break
                comments.extend(batch)
                remaining -= len(batch)
                if (
                    not is_fixture
                    and index < len(notes) - 1
                    and remaining > 0
                    and max_random > 0
                ):
                    await self.clock.sleep(self.clock.random() * max_random)
        if (
            notes
            and getattr(src, "fetch_transcripts", False)
            and hasattr(adapter, "get_transcript")
        ):
            max_transcripts = max(0, min(int(getattr(src, "transcript_max_notes", 5) or 0), len(notes)))
            for note in notes[:max_transcripts]:
                try:
                    transcript = await call(
                        lambda item=note: adapter.get_transcript(item.note_id),
                        search_timeout,
                    )
                except LocalRateLimited:
                    break
                except Exception:  # noqa: BLE001 - 字幕失败不影响搜索与评论采集
                    transcript = None
                if transcript:
                    clean = mask_pii(str(transcript).strip())[:8000]
                    if clean:
                        note.transcript = clean
        return notes, comments, adapter.stats

    # ---------- multi-platform helpers ----------

    def _build_multi_groups(self, request: CollectRequest) -> list[tuple[str, list[SourceConfig]]]:
        enabled = self.settings.enabled_auto_sources()
        if request.platforms:
            platforms = list(request.platforms)
        else:
            platforms = []
            for source in enabled:
                if source.platform_name not in platforms:
                    platforms.append(source.platform_name)
        groups: list[tuple[str, list[SourceConfig]]] = []
        for platform in platforms:
            matching = [source for source in enabled if source.platform_name == platform]
            groups.append((platform, matching))
        return groups

    def _scoped_request(self, request: CollectRequest, platform: str | None) -> tuple[CollectRequest, Any]:
        if not platform:
            return request, request.quality_gate
        quota = request.platform_quotas.get(platform)
        updates: dict[str, Any] = {}
        if quota is not None:
            if quota.max_notes is not None:
                updates["max_notes"] = quota.max_notes
            if quota.max_comments_per_note is not None:
                updates["max_comments_per_note"] = quota.max_comments_per_note
            if quota.max_total_comments is not None:
                updates["max_total_comments"] = quota.max_total_comments
        gate_fields = (
            "min_notes",
            "min_total_comments",
            "min_comments_ratio",
            "min_quality_score",
            "max_duplicate_ratio",
            "max_noise_ratio",
            "noise_keywords",
        )
        gate_updates: dict[str, Any] = {}
        platform_override = self.settings.platform_quality_gates.get(platform)
        if platform_override is not None:
            for field in gate_fields:
                value = getattr(platform_override, field)
                if value is not None:
                    gate_updates[field] = list(value) if field == "noise_keywords" else value
        if quota is not None:
            for field in gate_fields:
                value = getattr(quota, field)
                if value is not None:
                    gate_updates[field] = list(value) if field == "noise_keywords" else value
        gate = request.quality_gate
        if gate_updates:
            gate = request.quality_gate.model_copy(update=gate_updates)
            updates["quality_gate"] = gate
        scoped = request.model_copy(update=updates) if updates else request
        return scoped, gate

    def _evaluate_platform(
        self,
        task_id: str,
        platform: str,
        gate: Any,
        comments_enabled: bool,
    ) -> tuple[list[Note], list[Comment], QualityReport]:
        notes = [
            note
            for note in self.repo.load_notes(task_id)
            if (note.platform or "xiaohongshu") == platform
        ]
        comments = [
            comment
            for comment in self.repo.load_comments(task_id)
            if (comment.platform or "xiaohongshu") == platform
        ]
        verdict = evaluate_quality(
            notes,
            comments,
            gate,
            invalid_ratio=0.0,
            comments_enabled=comments_enabled,
            now=self.clock.now(),
        )
        return notes, comments, verdict

    @staticmethod
    def _failed_platform_stat(platform: str, error: str) -> dict[str, Any]:
        return {
            "platform": platform,
            "label": platform_label(platform),
            "status": "failed",
            "notes": 0,
            "comments": 0,
            "effective_comments": 0,
            "quality_score": 0.0,
            "goal_met": False,
            "sources": [],
            "error": error[:200],
        }

    def _platform_stat(
        self,
        platform: str,
        notes: list[Note],
        comments: list[Comment],
        verdict: QualityReport,
        *,
        error: str | None = None,
        sources: list[str] | None = None,
    ) -> dict[str, Any]:
        if not notes and not comments:
            return {
                **self._failed_platform_stat(platform, error or "未获得有效样本"),
                "sources": list(sources or []),
            }
        status = "ok" if (verdict.usable and verdict.task_goal_met) else "degraded"
        if status == "degraded" and not error:
            error = "; ".join(verdict.reasons) or "样本未达到平台质量门槛"
        return {
            "platform": platform,
            "label": platform_label(platform),
            "status": status,
            "notes": len(notes),
            "comments": len(comments),
            "effective_comments": verdict.effective_comments,
            "quality_score": verdict.score,
            "goal_met": bool(verdict.task_goal_met),
            "sources": list(sources or []),
            "error": (str(error)[:200] if error else None),
        }

    def _platform_stats_from_records(
        self,
        notes: list[Note],
        comments: list[Comment],
        request: CollectRequest,
    ) -> list[dict[str, Any]]:
        platforms: list[str] = []
        for note in notes:
            platform = note.platform or "xiaohongshu"
            if platform not in platforms:
                platforms.append(platform)
        for comment in comments:
            platform = comment.platform or "xiaohongshu"
            if platform not in platforms:
                platforms.append(platform)
        stats: list[dict[str, Any]] = []
        for platform in platforms:
            p_notes = [n for n in notes if (n.platform or "xiaohongshu") == platform]
            p_comments = [c for c in comments if (c.platform or "xiaohongshu") == platform]
            scoped, gate = self._scoped_request(request, platform)
            verdict = evaluate_quality(
                p_notes,
                p_comments,
                gate,
                invalid_ratio=0.0,
                comments_enabled=scoped.max_comments_per_note > 0,
                now=self.clock.now(),
            )
            stats.append(self._platform_stat(platform, p_notes, p_comments, verdict))
        return stats

    def _platform_stats_for_task(self, task_id: str, request: CollectRequest) -> list[dict[str, Any]]:
        task = self.repo.get_task(task_id)
        if task is not None:
            stored = loads_json(task.get("platform_stats_json"), []) or []
            if stored:
                return stored
        return self._platform_stats_from_records(
            self.repo.load_notes(task_id), self.repo.load_comments(task_id), request
        )

    def refresh_platform_stats(self, task_id: str) -> list[dict[str, Any]]:
        """按当前入库样本重新计算平台统计（用于人工导入后刷新平台分解）。"""
        task = self.repo.get_task(task_id)
        if task is None:
            return []
        try:
            request = CollectRequest.model_validate(loads_json(task["params_json"], {}) or {})
        except Exception:  # noqa: BLE001
            request = CollectRequest(keyword=task["keyword"], quality_gate=self.settings.quality_gate)
        stats = self._platform_stats_from_records(
            self.repo.load_notes(task_id), self.repo.load_comments(task_id), request
        )
        self.repo.update_task(task_id, platform_stats_json=dumps_json(stats))
        return stats

    def supplement_targets(
        self, task_id: str, platforms: list[str] | None = None
    ) -> list[str]:
        """计算可自动补采的缺失/未达标平台。"""
        task = self.repo.get_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        if task["status"] in ("pending", "collecting", "analyzing"):
            raise ValueError("任务正在运行或排队中，稍后再补采")
        if task.get("corpus_task_id"):
            raise ValueError("复用分析任务不支持补采，请重新发起采集任务")
        try:
            request = CollectRequest.model_validate(loads_json(task["params_json"], {}) or {})
        except Exception as exc:  # noqa: BLE001
            raise ValueError("原任务参数无法复用，不能补采") from exc
        if request.demo_mode:
            raise ValueError("演示任务不支持补采")
        stats = loads_json(task.get("platform_stats_json"), []) or []
        stats_by_platform = {
            str(row.get("platform")): row
            for row in stats
            if isinstance(row, dict) and row.get("platform")
        }
        existing_platforms = {
            (note.platform or "xiaohongshu") for note in self.repo.load_notes(task_id)
        }
        candidates: list[str] = []
        for platform in request.platforms or list(stats_by_platform.keys()):
            pid = str(platform or "").strip().lower()
            if pid and pid not in candidates:
                candidates.append(pid)
        if not candidates:
            raise ValueError("该任务没有可补采的平台记录，请重新发起多平台研究")
        requested: list[str] = []
        for item in platforms or []:
            pid = str(item or "").strip().lower()
            if pid and pid not in requested:
                requested.append(pid)
        if requested:
            invalid = [pid for pid in requested if pid not in candidates]
            if invalid:
                labels = "、".join(platform_label(pid) for pid in invalid)
                raise ValueError(f"平台不在原任务平台列表中：{labels}")
            selected = requested
        else:
            selected = [
                pid
                for pid in candidates
                if pid not in existing_platforms
                or stats_by_platform.get(pid, {}).get("status") != "ok"
            ]
        available = [pid for pid in selected if self.settings.enabled_auto_sources(pid)]
        if requested and len(available) != len(selected):
            missing = [pid for pid in selected if pid not in available]
            labels = "、".join(platform_label(pid) for pid in missing)
            raise ValueError(f"平台当前没有可用的自动数据源：{labels}")
        if not available:
            if selected:
                raise ValueError(
                    "缺失平台当前没有可用的自动数据源，请先到健康页启用数据源，或使用手动导入补充数据"
                )
            raise ValueError("所有平台均已达标，无需补采")
        return available

    async def supplement_task(
        self, task_id: str, platforms: list[str] | None = None
    ) -> dict[str, Any]:
        """把缺失/未达标平台补采结果并入当前任务，随后可重新分析生成报告。"""
        targets = self.supplement_targets(task_id, platforms)
        task = self.repo.get_task(task_id)
        assert task is not None
        request = CollectRequest.model_validate(loads_json(task["params_json"], {}) or {})
        previous_status = task["status"]
        previous_error = task.get("error_summary")
        previous_finished = task.get("finished_at")
        self.repo.update_task(task_id, status="collecting", error_summary=None)
        self.logger.log("task_supplement_started", task_id=task_id, platforms=targets)
        temp_id: str | None = None
        try:
            supplement_request = request.model_copy(
                update={
                    "platforms": targets,
                    "source_policy": "multi_platform",
                    "refresh": True,
                }
            )
            temp_task = self.prepare_task(supplement_request, mode="collect")
            temp_id = temp_task["id"]
            await self._collect_task(temp_id, None)
            temp = self.repo.get_task(temp_id)
            assert temp is not None
            notes_added, comments_added = self.repo.copy_task_data(temp_id, task_id)
            self.repo.copy_task_attempts(temp_id, task_id)

            original_stats = loads_json(task.get("platform_stats_json"), []) or []
            temp_stats = loads_json(temp.get("platform_stats_json"), []) or []
            merged_meta: dict[str, dict[str, Any]] = {
                str(row.get("platform")): row
                for row in original_stats
                if isinstance(row, dict) and row.get("platform")
            }
            for row in temp_stats:
                if not isinstance(row, dict) or not row.get("platform"):
                    continue
                platform = str(row.get("platform"))
                if platform in targets:
                    merged_meta[platform] = row
            recomputed = self._platform_stats_from_records(
                self.repo.load_notes(task_id),
                self.repo.load_comments(task_id),
                request,
            )
            recomputed_map = {row["platform"]: row for row in recomputed}
            ordered_platforms: list[str] = []
            for row in list(original_stats) + list(temp_stats):
                if not isinstance(row, dict):
                    continue
                pid = str(row.get("platform") or "")
                if pid and pid not in ordered_platforms:
                    ordered_platforms.append(pid)
            for pid in recomputed_map:
                if pid not in ordered_platforms:
                    ordered_platforms.append(pid)
            merged_stats: list[dict[str, Any]] = []
            for pid in ordered_platforms:
                row = recomputed_map.get(pid)
                meta = merged_meta.get(pid) or {}
                if row is not None:
                    if meta.get("sources"):
                        row = {**row, "sources": list(meta.get("sources") or [])}
                    merged_stats.append(row)
                elif meta:
                    merged_stats.append(meta)

            original_tried = loads_json(task.get("sources_tried"), []) or []
            temp_tried = loads_json(temp.get("sources_tried"), []) or []
            source_used: list[str] = []
            for raw_used in (task.get("source_used"), temp.get("source_used")):
                for item in str(raw_used or "").split(","):
                    name = item.strip()
                    if name and name not in source_used:
                        source_used.append(name)
            notes_count, comments_count = self.repo.count_task_data(task_id)
            self._recompute_task_stats(
                task_id, request, request.max_comments_per_note > 0
            )
            all_stats_ok = bool(merged_stats) and all(
                row.get("status") == "ok" for row in merged_stats
            )
            status = (
                "needs_manual_input" if notes_count == 0 and comments_count == 0 else "collected"
            )
            self.repo.update_task(
                task_id,
                status=status,
                degraded=0 if all_stats_ok else 1,
                fallback_reason=(
                    FallbackReason.NONE.value
                    if all_stats_ok
                    else FallbackReason.QUALITY_INSUFFICIENT.value
                ),
                sources_tried=dumps_json(list(original_tried) + list(temp_tried)),
                source_used=",".join(source_used) or None,
                platform_stats_json=dumps_json(merged_stats),
                error_summary=None,
                finished_at=to_iso(self.clock.now()),
            )
            self.logger.log(
                "task_supplemented",
                task_id=task_id,
                platforms=",".join(targets),
                notes_added=notes_added,
                comments_added=comments_added,
            )
            return {
                "task_id": task_id,
                "platforms": targets,
                "notes_added": notes_added,
                "comments_added": comments_added,
                "status": status,
            }
        except Exception as exc:  # noqa: BLE001
            self.repo.update_task(
                task_id,
                status=previous_status,
                error_summary=previous_error,
                finished_at=previous_finished,
            )
            self.logger.log("task_supplement_failed", task_id=task_id, error=str(exc)[:200])
            raise
        finally:
            if temp_id is not None:
                try:
                    self.repo.delete_task(temp_id)
                except Exception:  # noqa: BLE001
                    pass

    async def _collect_multi_platform(
        self,
        task_id: str,
        request: CollectRequest,
        progress: ProgressCallback | None,
    ) -> None:
        groups = self._build_multi_groups(request)
        total_sources = sum(len(sources) for _platform, sources in groups)
        if total_sources == 0:
            platform_stats = [
                self._failed_platform_stat(platform, "未配置该平台的可用自动数据源")
                for platform, _sources in groups
            ]
            self.repo.update_task(
                task_id,
                status="needs_manual_input",
                degraded=1,
                fallback_reason=FallbackReason.ALL_SOURCES_FAILED.value,
                sources_tried="[]",
                source_used=None,
                platform_stats_json=dumps_json(platform_stats),
                error_summary="没有可用的自动数据源",
                finished_at=to_iso(self.clock.now()),
            )
            self._emit(task_id, progress, "manual", "没有可用的自动数据源，请使用手动导入", 100)
            return

        plan_count = max(1, len(groups))
        task_deadline = Deadline(self.clock, self.settings.resilience.task_deadline_s * plan_count)
        global_comments_enabled = request.max_comments_per_note > 0
        adapters: dict[str, Any] = {}
        summaries: list[dict[str, Any]] = []
        failure_notes: list[str] = []
        contributing_sources: list[str] = []
        platform_sources: dict[str, list[str]] = {}
        platform_stats_final: list[dict[str, Any]] = []
        deadline_hit = False
        order = self.repo.next_attempt_order(task_id)

        try:
            for group_index, (group_platform, group_sources) in enumerate(groups):
                if not group_sources:
                    platform_stats_final.append(
                        self._failed_platform_stat(group_platform, "未配置该平台的可用自动数据源")
                    )
                    failure_notes.append(f"{group_platform}: 未配置数据源")
                    continue
                scoped_request, platform_gate = self._scoped_request(request, group_platform)
                platform_comments_enabled = scoped_request.max_comments_per_note > 0
                failure_start = len(failure_notes)
                for src in group_sources:
                    if task_deadline.remaining() < 10.0:
                        now_s = to_iso(self.clock.now())
                        before = self.breaker.snapshot(src.id)["state"]
                        summaries.append(
                            self._record_attempt(
                                task_id=task_id,
                                source_id=src.id,
                                platform=src.platform_name,
                                order=order,
                                outcome=Outcome.SKIPPED_DEADLINE.value,
                                started_at=now_s,
                                error_type=ErrorType.TIMEOUT.value,
                                error_detail="任务采集总预算不足，停止尝试新源",
                                breaker_state_before=before,
                                breaker_state_after=before,
                                latency_ms=0,
                            )
                        )
                        order += 1
                        deadline_hit = True
                        failure_notes.append(f"{src.id}: 超出预算跳过")
                        break

                    before_snapshot = self.breaker.snapshot(src.id)
                    before_state = before_snapshot["state"]
                    decision = self.breaker.may_call(src.id)
                    if not decision.allowed:
                        now_s = to_iso(self.clock.now())
                        summaries.append(
                            self._record_attempt(
                                task_id=task_id,
                                source_id=src.id,
                                platform=src.platform_name,
                                order=order,
                                outcome=Outcome.SKIPPED_BREAKER_OPEN.value,
                                started_at=now_s,
                                error_type=before_snapshot.get("last_error_type"),
                                error_detail="熔断器处于 OPEN 状态，跳过该源",
                                breaker_state_before=before_state,
                                breaker_state_after=before_state,
                                latency_ms=0,
                            )
                        )
                        order += 1
                        failure_notes.append(f"{src.id}: 熔断跳过")
                        continue

                    is_fixture = src.type == "fixture"
                    self._emit(
                        task_id,
                        progress,
                        "collect",
                        f"正在采集 {src.id}（{platform_label(group_platform)}）",
                        20 + int(50 * group_index / plan_count),
                    )
                    started_dt = self.clock.now()
                    started_at = to_iso(started_dt)
                    try:
                        adapter = adapters.get(src.id)
                        if adapter is None:
                            adapter = self._create_adapter(src)
                            adapters[src.id] = adapter
                        notes_batch, comments_batch, fetch_stats = await self._fetch_source(
                            adapter, src, scoped_request, task_deadline, is_fixture
                        )
                    except LocalRateLimited:
                        latency_ms = int((self.clock.now() - started_dt).total_seconds() * 1000)
                        summaries.append(
                            self._record_attempt(
                                task_id=task_id,
                                source_id=src.id,
                                platform=src.platform_name,
                                order=order,
                                outcome=Outcome.SKIPPED_LOCAL_RATE_LIMIT.value,
                                started_at=started_at,
                                error_type=ErrorType.RATE_LIMITED.value,
                                error_detail="触及本地限流窗口，跳过该源",
                                breaker_state_before=before_state,
                                breaker_state_after=before_state,
                                latency_ms=latency_ms,
                            )
                        )
                        order += 1
                        failure_notes.append(f"{src.id}: 本地限流跳过")
                        continue
                    except Exception as exc:  # noqa: BLE001
                        classified = classify_exception(exc)
                        self.breaker.record_failure(src.id, classified.error_type, classified.detail)
                        after_state = self.breaker.snapshot(src.id)["state"]
                        latency_ms = int((self.clock.now() - started_dt).total_seconds() * 1000)
                        summaries.append(
                            self._record_attempt(
                                task_id=task_id,
                                source_id=src.id,
                                platform=src.platform_name,
                                order=order,
                                outcome=Outcome.FAILED.value,
                                started_at=started_at,
                                error_type=classified.error_type.value,
                                error_detail=classified.detail,
                                breaker_state_before=before_state,
                                breaker_state_after=after_state,
                                latency_ms=latency_ms,
                            )
                        )
                        order += 1
                        failure_notes.append(f"{src.id}: {classified.error_type.value}")
                        if classified.error_type == ErrorType.TIMEOUT and task_deadline.remaining() <= 1.0:
                            deadline_hit = True
                        continue

                    verdict = evaluate_quality(
                        notes_batch,
                        comments_batch,
                        platform_gate,
                        invalid_ratio=fetch_stats.invalid_ratio,
                        comments_enabled=platform_comments_enabled,
                        now=self.clock.now(),
                    )
                    self._save_with_dedupe(task_id, notes_batch, comments_batch)
                    if verdict.breaker_action == "failure":
                        self.breaker.record_failure(
                            src.id, verdict.error_type or ErrorType.SCHEMA_INVALID.value
                        )
                    elif verdict.breaker_action == "soft_failure":
                        self.breaker.record_soft_failure(
                            src.id, verdict.error_type or "LOW_QUALITY"
                        )
                    elif verdict.breaker_action == "success":
                        self.breaker.record_success(src.id)
                    after_state = self.breaker.snapshot(src.id)["state"]
                    latency_ms = int((self.clock.now() - started_dt).total_seconds() * 1000)
                    summaries.append(
                        self._record_attempt(
                            task_id=task_id,
                            source_id=src.id,
                            platform=src.platform_name,
                            order=order,
                            outcome=verdict.outcome.value,
                            started_at=started_at,
                            error_type=verdict.error_type,
                            error_detail="; ".join(verdict.reasons) or None,
                            notes_raw=fetch_stats.raw_notes,
                            comments_raw=fetch_stats.raw_comments,
                            notes_valid=len(notes_batch),
                            comments_valid=len(comments_batch),
                            quality_score=verdict.score,
                            breaker_state_before=before_state,
                            breaker_state_after=after_state,
                            latency_ms=latency_ms,
                        )
                    )
                    order += 1
                    if verdict.usable and (notes_batch or comments_batch):
                        if src.id not in contributing_sources:
                            contributing_sources.append(src.id)
                        if src.id not in platform_sources.setdefault(group_platform, []):
                            platform_sources[group_platform].append(src.id)
                    if verdict.outcome == Outcome.FAILED and not verdict.usable:
                        failure_notes.append(f"{src.id}: {verdict.error_type or 'FAILED'}")

                    self._recompute_task_stats(task_id, request, global_comments_enabled)
                    _p_notes, _p_comments, p_verdict = self._evaluate_platform(
                        task_id, group_platform, platform_gate, platform_comments_enabled
                    )
                    self._emit(
                        task_id,
                        progress,
                        "collect",
                        f"{src.id} 完成：笔记 {len(notes_batch)} / 评论 {len(comments_batch)}，平台质量分 {verdict.score}",
                        40 + int(35 * (group_index + 1) / plan_count),
                    )
                    if p_verdict.task_goal_met:
                        break

                p_notes, p_comments, p_verdict = self._evaluate_platform(
                    task_id, group_platform, platform_gate, platform_comments_enabled
                )
                if not p_notes and not p_comments:
                    error_text = "；".join(failure_notes[failure_start:]) or "未获得有效样本"
                elif not p_verdict.task_goal_met:
                    error_text = "；".join(p_verdict.reasons) or "样本未达到平台质量门槛"
                else:
                    error_text = None
                stat = self._platform_stat(
                    group_platform,
                    p_notes,
                    p_comments,
                    p_verdict,
                    error=error_text,
                    sources=platform_sources.get(group_platform, []),
                )
                platform_stats_final.append(stat)
                self._emit(
                    task_id,
                    progress,
                    "collect",
                    f"平台 {platform_label(group_platform)}：{stat['notes']} 篇笔记 / {stat['comments']} 条评论，状态 {stat['status']}",
                    40 + int(35 * (group_index + 1) / plan_count),
                )
        finally:
            for adapter in adapters.values():
                try:
                    await adapter.close()
                except Exception:  # noqa: BLE001
                    pass

        notes_count, comments_count = self.repo.count_task_data(task_id)
        if notes_count == 0 and comments_count == 0:
            self.repo.update_task(
                task_id,
                status="needs_manual_input",
                degraded=1,
                fallback_reason=FallbackReason.ALL_SOURCES_FAILED.value,
                sources_tried=dumps_json(summaries),
                source_used=None,
                platform_stats_json=dumps_json(platform_stats_final),
                error_summary=("；".join(failure_notes) or "未获得可用数据")[:400],
                finished_at=to_iso(self.clock.now()),
            )
            self.logger.log(
                "task_status",
                task_id=task_id,
                status="needs_manual_input",
                fallback_reason=FallbackReason.ALL_SOURCES_FAILED.value,
            )
            self._emit(task_id, progress, "manual", "自动采集不可用，已生成人工导入指引", 100)
            return

        aggregate_verdict = self._recompute_task_stats(task_id, request, global_comments_enabled)
        source_used = ",".join(contributing_sources)
        any_ok = any(stat["status"] == "ok" for stat in platform_stats_final)
        if deadline_hit:
            reason = FallbackReason.DEADLINE_REACHED.value
            degraded = 1
        elif any_ok:
            reason = FallbackReason.NONE.value
            degraded = 0
        else:
            reason = FallbackReason.QUALITY_INSUFFICIENT.value
            degraded = 1
        self.repo.update_task(
            task_id,
            status="collected",
            degraded=degraded,
            fallback_reason=reason,
            sources_tried=dumps_json(summaries),
            source_used=source_used or None,
            platform_stats_json=dumps_json(platform_stats_final),
            error_summary=None,
            finished_at=to_iso(self.clock.now()),
        )

        updated_task = self.repo.get_task(task_id)
        assert updated_task is not None
        if (
            not request.demo_mode
            and degraded == 0
            and aggregate_verdict.task_goal_met
            and aggregate_verdict.score >= request.quality_gate.min_quality_score
            and all(stat["status"] == "ok" for stat in platform_stats_final)
            and updated_task.get("cache_key")
        ):
            now_dt = self.clock.now()
            self.repo.upsert_cache(
                cache_key=updated_task["cache_key"],
                source_task_id=task_id,
                keyword=request.keyword,
                source_used=source_used,
                quality_score=aggregate_verdict.score,
                created_at=to_iso(now_dt),
                expires_at=to_iso(
                    now_dt + timedelta(hours=self.settings.storage.cache_ttl_hours)
                ),
            )
        self.logger.log(
            "task_status",
            task_id=task_id,
            status="collected",
            degraded=degraded,
            fallback_reason=reason,
            source_used=source_used,
            quality_score=aggregate_verdict.score,
            notes_count=notes_count,
            comments_count=comments_count,
            platforms=[stat["platform"] for stat in platform_stats_final],
        )
        self._emit(
            task_id,
            progress,
            "collect",
            f"多平台采集完成：{notes_count} 篇笔记 / {comments_count} 条评论，质量分 {aggregate_verdict.score}",
            72,
        )

    async def _collect_task(self, task_id: str, progress: ProgressCallback | None) -> None:
        task = self.repo.get_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        request = CollectRequest.model_validate(loads_json(task["params_json"], {}) or {})
        self._emit(task_id, progress, "init", "初始化采集任务，校验参数快照", 10)

        # 缓存命中
        if (
            request.source_policy in ("default", "multi_platform")
            and not request.demo_mode
            and not request.refresh
            and task.get("cache_key")
        ):
            cached = self.repo.get_cache(
                task["cache_key"], now_iso_value=to_iso(self.clock.now())
            )
            if cached is not None:
                source_task = self.repo.get_task(cached["source_task_id"])
                if source_task is not None:
                    self.repo.copy_task_data(source_task["id"], task_id)
                    self.repo.update_task(
                        task_id,
                        status="collected",
                        cache_hit=1,
                        cached_from_task_id=source_task["id"],
                        notes_count=source_task["notes_count"],
                        comments_count=source_task["comments_count"],
                        quality_score=source_task["quality_score"],
                        quality_components_json=source_task["quality_components_json"],
                        stale=source_task["stale"],
                        degraded=source_task["degraded"],
                        source_used=source_task["source_used"],
                        fallback_reason=source_task["fallback_reason"],
                        sources_tried=source_task["sources_tried"],
                        truncated=source_task["truncated"],
                        platform_stats_json=source_task["platform_stats_json"],
                        finished_at=to_iso(self.clock.now()),
                    )
                    self.logger.log(
                        "cache_lookup", task_id=task_id, cache_key=task["cache_key"], hit=True
                    )
                    self._emit(task_id, progress, "cache", "命中当天缓存，复用已采集样本", 60)
                    return
                self.repo.delete_cache(task["cache_key"])
        if task.get("cache_key"):
            self.logger.log(
                "cache_lookup", task_id=task_id, cache_key=task["cache_key"], hit=False
            )

        self.repo.update_task(task_id, status="collecting", fallback_reason="NONE")
        self.logger.log(
            "task_started",
            task_id=task_id,
            keyword=request.keyword,
            mode=task["mode"],
            demo=request.demo_mode,
            refresh=request.refresh,
            platforms=request.platforms,
        )

        if request.source_policy == "multi_platform" and not request.demo_mode:
            await self._collect_multi_platform(task_id, request, progress)
            return

        # 选择数据源
        source_cfgs: list[SourceConfig] = []
        if request.demo_mode:
            demo = self.settings.demo_source()
            if demo is not None:
                source_cfgs = [demo]
        elif request.source_policy == "default":
            enabled_sources = self.settings.enabled_auto_sources()
            if enabled_sources:
                # 默认单平台策略只在最高优先级平台内降级，避免未选择平台时混入其他平台样本
                primary_platform = enabled_sources[0].platform_name
                source_cfgs = [
                    source for source in enabled_sources if source.platform_name == primary_platform
                ]
        else:
            cfg = self.settings.source(request.source_policy)
            if cfg is not None and cfg.enabled and cfg.type != "manual":
                source_cfgs = [cfg]

        if not source_cfgs:
            reason = (
                FallbackReason.SINGLE_SOURCE_FAILED.value
                if request.source_policy != "default"
                else FallbackReason.ALL_SOURCES_FAILED.value
            )
            self.repo.update_task(
                task_id,
                status="needs_manual_input",
                degraded=1,
                fallback_reason=reason,
                sources_tried="[]",
                source_used=None,
                error_summary="没有可用的自动数据源",
                finished_at=to_iso(self.clock.now()),
            )
            self._emit(task_id, progress, "manual", "没有可用的自动数据源，请使用手动导入", 100)
            return

        first_priority_source = source_cfgs[0].id
        task_deadline = Deadline(self.clock, self.settings.resilience.task_deadline_s)
        comments_enabled = request.max_comments_per_note > 0
        adapters: dict[str, Any] = {}
        summaries: list[dict[str, Any]] = []
        failure_notes: list[str] = []
        contributing_sources: list[str] = []
        deadline_hit = False
        order = self.repo.next_attempt_order(task_id)

        try:
            for src in source_cfgs:
                if task_deadline.remaining() < 10.0:
                    now_s = to_iso(self.clock.now())
                    before = self.breaker.snapshot(src.id)["state"]
                    summaries.append(
                        self._record_attempt(
                            task_id=task_id,
                            source_id=src.id,
                            platform=src.platform_name,
                            order=order,
                            outcome=Outcome.SKIPPED_DEADLINE.value,
                            started_at=now_s,
                            error_type=ErrorType.TIMEOUT.value,
                            error_detail="任务采集总预算不足，停止尝试新源",
                            breaker_state_before=before,
                            breaker_state_after=before,
                            latency_ms=0,
                        )
                    )
                    order += 1
                    deadline_hit = True
                    break

                before_snapshot = self.breaker.snapshot(src.id)
                before_state = before_snapshot["state"]
                decision = self.breaker.may_call(src.id)
                if not decision.allowed:
                    now_s = to_iso(self.clock.now())
                    summaries.append(
                        self._record_attempt(
                            task_id=task_id,
                            source_id=src.id,
                            platform=src.platform_name,
                            order=order,
                            outcome=Outcome.SKIPPED_BREAKER_OPEN.value,
                            started_at=now_s,
                            error_type=before_snapshot.get("last_error_type"),
                            error_detail="熔断器处于 OPEN 状态，跳过该源",
                            breaker_state_before=before_state,
                            breaker_state_after=before_state,
                            latency_ms=0,
                        )
                    )
                    order += 1
                    failure_notes.append(f"{src.id}: 熔断跳过")
                    continue

                is_fixture = src.type == "fixture"
                self._emit(task_id, progress, "collect", f"正在采集 {src.id}", 25 + min(order, 4) * 8)
                started_dt = self.clock.now()
                started_at = to_iso(started_dt)

                try:
                    adapter = adapters.get(src.id)
                    if adapter is None:
                        adapter = self._create_adapter(src)
                        adapters[src.id] = adapter
                    notes_batch, comments_batch, fetch_stats = await self._fetch_source(
                        adapter, src, request, task_deadline, is_fixture
                    )
                except LocalRateLimited:
                    latency_ms = int((self.clock.now() - started_dt).total_seconds() * 1000)
                    summaries.append(
                        self._record_attempt(
                            task_id=task_id,
                            source_id=src.id,
                            platform=src.platform_name,
                            order=order,
                            outcome=Outcome.SKIPPED_LOCAL_RATE_LIMIT.value,
                            started_at=started_at,
                            error_type=ErrorType.RATE_LIMITED.value,
                            error_detail="触及本地限流窗口，跳过该源",
                            breaker_state_before=before_state,
                            breaker_state_after=before_state,
                            latency_ms=latency_ms,
                        )
                    )
                    order += 1
                    failure_notes.append(f"{src.id}: 本地限流跳过")
                    continue
                except Exception as exc:  # noqa: BLE001
                    classified = classify_exception(exc)
                    self.breaker.record_failure(src.id, classified.error_type, classified.detail)
                    after_state = self.breaker.snapshot(src.id)["state"]
                    latency_ms = int((self.clock.now() - started_dt).total_seconds() * 1000)
                    summaries.append(
                        self._record_attempt(
                            task_id=task_id,
                            source_id=src.id,
                            platform=src.platform_name,
                            order=order,
                            outcome=Outcome.FAILED.value,
                            started_at=started_at,
                            error_type=classified.error_type.value,
                            error_detail=classified.detail,
                            breaker_state_before=before_state,
                            breaker_state_after=after_state,
                            latency_ms=latency_ms,
                        )
                    )
                    order += 1
                    failure_notes.append(f"{src.id}: {classified.error_type.value}")
                    if classified.error_type == ErrorType.TIMEOUT and task_deadline.remaining() <= 1.0:
                        deadline_hit = True
                    continue

                verdict = evaluate_quality(
                    notes_batch,
                    comments_batch,
                    request.quality_gate,
                    invalid_ratio=fetch_stats.invalid_ratio,
                    comments_enabled=comments_enabled,
                    now=self.clock.now(),
                )
                self._save_with_dedupe(task_id, notes_batch, comments_batch)

                if verdict.breaker_action == "failure":
                    self.breaker.record_failure(
                        src.id, verdict.error_type or ErrorType.SCHEMA_INVALID.value
                    )
                elif verdict.breaker_action == "soft_failure":
                    self.breaker.record_soft_failure(
                        src.id, verdict.error_type or "LOW_QUALITY"
                    )
                elif verdict.breaker_action == "success":
                    self.breaker.record_success(src.id)
                after_state = self.breaker.snapshot(src.id)["state"]
                latency_ms = int((self.clock.now() - started_dt).total_seconds() * 1000)
                summaries.append(
                    self._record_attempt(
                        task_id=task_id,
                        source_id=src.id,
                        order=order,
                        outcome=verdict.outcome.value,
                        started_at=started_at,
                        error_type=verdict.error_type,
                        error_detail="; ".join(verdict.reasons) or None,
                        notes_raw=fetch_stats.raw_notes,
                        comments_raw=fetch_stats.raw_comments,
                        notes_valid=len(notes_batch),
                        comments_valid=len(comments_batch),
                        quality_score=verdict.score,
                        breaker_state_before=before_state,
                        breaker_state_after=after_state,
                        latency_ms=latency_ms,
                    )
                )
                order += 1
                if verdict.usable and (notes_batch or comments_batch):
                    if src.id not in contributing_sources:
                        contributing_sources.append(src.id)
                if verdict.outcome == Outcome.FAILED and not verdict.usable:
                    failure_notes.append(f"{src.id}: {verdict.error_type or 'FAILED'}")

                current_verdict = self._recompute_task_stats(
                    task_id, request, comments_enabled
                )
                self._emit(
                    task_id,
                    progress,
                    "collect",
                    f"{src.id} 完成：笔记 {len(notes_batch)} / 评论 {len(comments_batch)}，质量分 {verdict.score}",
                    55,
                )
                if current_verdict.task_goal_met:
                    break
        finally:
            for adapter in adapters.values():
                try:
                    await adapter.close()
                except Exception:  # noqa: BLE001
                    pass

        notes_count, comments_count = self.repo.count_task_data(task_id)
        if notes_count == 0 and comments_count == 0:
            reason = (
                FallbackReason.SINGLE_SOURCE_FAILED.value
                if request.source_policy != "default"
                else FallbackReason.ALL_SOURCES_FAILED.value
            )
            self.repo.update_task(
                task_id,
                status="needs_manual_input",
                degraded=1,
                fallback_reason=reason,
                sources_tried=dumps_json(summaries),
                source_used=None,
                error_summary=("；".join(failure_notes) or "未获得可用数据")[:400],
                finished_at=to_iso(self.clock.now()),
            )
            self.logger.log(
                "task_status",
                task_id=task_id,
                status="needs_manual_input",
                fallback_reason=reason,
            )
            self._emit(task_id, progress, "manual", "自动采集不可用，已生成人工导入指引", 100)
            return

        verdict = self._recompute_task_stats(task_id, request, comments_enabled)
        source_used = ",".join(contributing_sources)
        if deadline_hit:
            reason = FallbackReason.DEADLINE_REACHED.value
        elif (
            not contributing_sources
            or contributing_sources[0] != first_priority_source
            or len(contributing_sources) > 1
        ):
            reason = FallbackReason.PRIMARY_FAILED.value
        elif not verdict.task_goal_met:
            reason = FallbackReason.QUALITY_INSUFFICIENT.value
        else:
            reason = FallbackReason.NONE.value
        degraded = 1 if reason != FallbackReason.NONE.value else 0
        platform_stats = self._platform_stats_for_task(task_id, request)
        self.repo.update_task(
            task_id,
            status="collected",
            degraded=degraded,
            fallback_reason=reason,
            sources_tried=dumps_json(summaries),
            source_used=source_used or None,
            platform_stats_json=dumps_json(platform_stats),
            error_summary=None,
            finished_at=to_iso(self.clock.now()),
        )

        updated_task = self.repo.get_task(task_id)
        assert updated_task is not None
        if (
            request.source_policy == "default"
            and not request.demo_mode
            and degraded == 0
            and verdict.task_goal_met
            and verdict.score >= request.quality_gate.min_quality_score
            and updated_task.get("cache_key")
        ):
            now_dt = self.clock.now()
            self.repo.upsert_cache(
                cache_key=updated_task["cache_key"],
                source_task_id=task_id,
                keyword=request.keyword,
                source_used=source_used,
                quality_score=verdict.score,
                created_at=to_iso(now_dt),
                expires_at=to_iso(
                    now_dt + timedelta(hours=self.settings.storage.cache_ttl_hours)
                ),
            )
        self.logger.log(
            "task_status",
            task_id=task_id,
            status="collected",
            degraded=degraded,
            fallback_reason=reason,
            source_used=source_used,
            quality_score=verdict.score,
            notes_count=notes_count,
            comments_count=comments_count,
        )
        self._emit(
            task_id,
            progress,
            "collect",
            f"采集完成：{notes_count} 篇笔记 / {comments_count} 条评论，质量分 {verdict.score}",
            72,
        )

    # ---------- analysis ----------

    def active_llm_config(self, task_id: str | None = None) -> Any:
        if task_id and task_id in self._task_llm_configs:
            return self._task_llm_configs[task_id]
        return None

    def plan_options_for_task(
        self,
        task: dict[str, Any],
        notes: list[Note],
        comments: list[Comment],
        *,
        definition: Any = None,
    ) -> dict[str, Any]:
        definition = definition or self._resolve_template(task)
        request = CollectRequest.model_validate(loads_json(task["params_json"], {}) or {})
        return build_plan_bundle(
            notes,
            comments,
            task=task,
            settings=self.settings,
            template_id=definition.template_id,
            demo_mode=bool(request.demo_mode),
            now=self.clock.now(),
        )

    def ensure_task_plan(
        self,
        task: dict[str, Any],
        notes: list[Note],
        comments: list[Comment],
        *,
        definition: Any = None,
    ) -> dict[str, Any]:
        """读取已确认方案；缺失时按当前配置自动生成默认档位方案并落库。"""
        task_id = str(task["id"])
        raw = task.get("analysis_plan_json")
        if isinstance(raw, str) and raw.strip():
            try:
                stored = json.loads(raw)
            except Exception:  # noqa: BLE001
                stored = None
            if isinstance(stored, dict) and stored.get("kind") == "final" and isinstance(
                stored.get("execution"), dict
            ):
                return stored
        bundle = self.plan_options_for_task(task, notes, comments, definition=definition)
        mode = str(task.get("analysis_mode") or bundle.get("recommended_mode") or "balanced")
        option = finalize_plan(bundle, mode)
        if option is None:
            option = finalize_plan(bundle, bundle.get("recommended_mode") or "balanced")
        if option is None:
            return {}
        option["confirmed_at"] = to_iso(self.clock.now())
        self.repo.update_task(
            task_id,
            analysis_mode=option.get("mode") or mode,
            analysis_plan_json=dumps_json(option),
            analysis_plan_status="confirmed",
            analysis_estimated_cost=option.get("estimated_cost"),
        )
        return option

    def _activate_task_llm_config(self, task_id: str, plan: dict[str, Any]) -> None:
        if plan:
            self._task_llm_configs[task_id] = build_execution_llm_config(
                self.settings.llm, plan
            )

    def _clear_task_llm_config(self, task_id: str) -> None:
        self._task_llm_configs.pop(task_id, None)

    def _resolve_template(self, task: dict[str, Any]):
        """按任务 template_id 取模板定义；缺省或历史任务回退 pain_point。"""
        template_id = str(task.get("template_id") or "pain_point").strip() or "pain_point"
        definition = self.templates.get(template_id)
        if definition is None:
            definition = self.templates.require("pain_point")
        return definition

    def _template_params_for_task(self, task: dict[str, Any]) -> dict[str, Any]:
        params = loads_json(task.get("template_params_json"), {}) or {}
        if isinstance(params, dict):
            return params
        return {}

    async def analyze_task(
        self,
        task_id: str,
        *,
        force: bool = False,
        progress: ProgressCallback | None = None,
    ) -> str:
        task = self.repo.get_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        definition = self._resolve_template(task)
        request = CollectRequest.model_validate(loads_json(task["params_json"], {}) or {})
        allowed = ("collected", "analyzed", "partial_report", "report_ready") if force else ("collected",)
        if not force and task.get("corpus_task_id") and task["status"] == "pending":
            # 复用已有语料的分析子任务直接从 pending 进入 analyzing
            allowed = ("pending", "collected")
        if force and task["status"] == "failed":
            note_count, comment_count = self.repo.count_task_data(task_id)
            if note_count + comment_count > 0:
                allowed = (*allowed, "failed")
        if task["status"] not in allowed:
            raise ValueError(
                f"当前状态 {task['status']} 不允许分析，仅允许在 collected 状态执行"
                + ("（或 --force 重新分析）" if force else "")
            )
        if force:
            self.repo.replace_pain_points(task_id, [])
            self.repo.delete_llm_calls(task_id)
            self._template_results.pop(task_id, None)
            self.repo.replace_report_findings(
                task_id, definition.template_id, [], template_version=definition.version
            )
            self.repo.replace_corpus_tags(task_id, definition.template_id, [])
        self.repo.update_task(
            task_id,
            status="analyzing",
            error_summary=None,
            **(
                {
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "llm_degraded": 0,
                    "truncated": 0,
                    "analysis_notes_used": None,
                    "analysis_comments_used": None,
                    "analysis_chunks": None,
                    "analysis_chunk_limit": None,
                    "analysis_chunk_token_budget": None,
                }
                if force
                else {}
            ),
        )
        self._emit(task_id, progress, "analyze", "读取匿名语料并分块", 55)
        notes = self.repo.load_notes(task_id)
        comments = self.repo.load_comments(task_id)
        if task.get("corpus_task_id") and not notes:
            raise RuntimeError("复用分析任务的来源语料为空：未找到可分析的笔记")
        keyword_for_filter = str(task.get("keyword") or request.keyword or "")
        # 抖音搜索页滚动后会混入无关推荐视频；仅清洗抖音，避免影响其他平台的既有采集与测试语料
        notes, comments, dropped_notes, dropped_comments = filter_relevant_corpus(
            keyword_for_filter, notes, comments, platforms=("douyin",)
        )
        if dropped_notes or dropped_comments:
            self.logger.log(
                "analysis_relevance_filter",
                task_id=task_id,
                keyword=keyword_for_filter,
                kept_notes=len(notes),
                dropped_notes=dropped_notes,
                kept_comments=len(comments),
                dropped_comments=dropped_comments,
            )
        plan = self.ensure_task_plan(task, notes, comments, definition=definition)
        self._activate_task_llm_config(task_id, plan)
        llm_cfg = self.active_llm_config(task_id) or self.settings.llm
        context = TemplateRunContext(
            orchestrator=self,
            task=task,
            request=request,
            definition=definition,
            params=self._template_params_for_task(task),
            notes=notes,
            comments=comments,
            demo_mode=request.demo_mode,
            progress=progress,
        )
        try:
            strategy = get_strategy(definition.template_id, definition)
            outcome: AnalysisOutcome = await strategy.analyze(context)
        except AnalysisFailed as exc:
            self._emit(task_id, progress, "analyze", f"分析降级：{exc}", 88)
            await self._write_partial_report(
                task_id,
                failure_reason=str(exc),
                progress=progress,
                demo_mode=request.demo_mode,
                definition=definition,
            )
            return "partial_report"
        except TemplateStrategyError as exc:
            self._emit(task_id, progress, "analyze", f"分析降级：{exc}", 88)
            await self._write_partial_report(
                task_id,
                failure_reason=str(exc),
                progress=progress,
                demo_mode=request.demo_mode,
                definition=definition,
            )
            return "partial_report"
        except Exception as exc:  # noqa: BLE001
            self._emit(task_id, progress, "analyze", f"分析异常：{type(exc).__name__}", 88)
            await self._write_partial_report(
                task_id,
                failure_reason=f"内部异常（{type(exc).__name__}）",
                progress=progress,
                demo_mode=request.demo_mode,
                definition=definition,
            )
            return "partial_report"

        # 公司口碑模板：准备工商信息事实/候选搜索；其他模板继续第三方网页补充
        if definition.template_id == "company_reputation":
            try:
                self._emit(task_id, progress, "analyze", "准备公司工商信息核验候选", 90)
                await self.prepare_company_facts_for_task(task_id, dict(context.params or {}))
            except Exception:  # noqa: BLE001
                pass
        elif definition.template_id != "pain_point":
            try:
                self._emit(task_id, progress, "analyze", "补充第三方网页参考信息", 90)
                await self.web_supplement.enrich_outcome(context, outcome)
            except Exception:  # noqa: BLE001
                pass
        if definition.template_id == "pain_point" or outcome.pain_points:
            self.repo.replace_pain_points(task_id, outcome.pain_points)
        # 同模板重复分析时事务替换 findings / tags，空结果也覆盖旧数据
        self.repo.replace_report_findings(
            task_id,
            definition.template_id,
            outcome.findings or [],
            template_version=definition.version,
        )
        self.repo.replace_corpus_tags(task_id, definition.template_id, outcome.tags or [])
        usage = self.repo.llm_usage(task_id)
        corpus_meta = build_corpus(
            notes,
            comments,
            chunk_token_budget=llm_cfg.chunk_token_budget,
            max_chunks=llm_cfg.max_extract_chunks,
            max_note_chars=llm_cfg.max_note_chars,
            max_comments_per_note=llm_cfg.corpus_max_comments_per_note,
        )
        self.repo.update_task(
            task_id,
            status="analyzed",
            llm_degraded=1 if outcome.llm_degraded else 0,
            truncated=1 if outcome.truncated else 0,
            prompt_tokens=int(usage.get("prompt_tokens") or outcome.prompt_tokens),
            completion_tokens=int(usage.get("completion_tokens") or outcome.completion_tokens),
            analysis_notes_used=corpus_meta.notes_included,
            analysis_comments_used=corpus_meta.comments_included,
            analysis_chunks=len(corpus_meta.chunks),
            analysis_chunk_limit=int(llm_cfg.max_extract_chunks),
            analysis_chunk_token_budget=int(llm_cfg.chunk_token_budget),
            error_summary=None,
        )
        if definition.template_id == "pain_point":
            done_message = f"分析完成：识别 {len(outcome.pain_points)} 个痛点"
        else:
            count = len(outcome.findings) or len(outcome.pain_points)
            done_message = f"分析完成：{definition.result_label} {count}"
        self._emit(task_id, progress, "analyzed", done_message, 92)
        return "analyzed"

    async def _run_writer(
        self, task_id: str, request: CollectRequest, pain_points: list[PainPoint]
    ) -> tuple[ReportWriterResult | None, bool]:
        if request.demo_mode:
            return DemoRuleWriter(request.keyword).write(pain_points), False
        task = self.repo.get_task(task_id)
        assert task is not None
        definition = self._resolve_template(task)
        client = LLMClient(
            task_id=task_id,
            cfg=self.active_llm_config(task_id) or self.settings.llm,
            repo=self.repo,
            clock=self.clock,
            template_id=definition.template_id,
            prompt_version=definition.prompt_version,
        )
        try:
            stats = self._build_stats(task)
            stats_json = json.dumps(stats.model_dump(mode="json"), ensure_ascii=False)
            clusters_json = json.dumps(
                [
                    {
                        "rank": p.rank,
                        "title": p.title,
                        "description": p.description,
                        "persona": p.persona,
                        "scenario": p.scenario,
                        "complaint": p.complaint,
                        "current_alternative": p.current_alternative,
                        "intensity": p.intensity,
                        "solution_gap": p.solution_gap,
                        "frequency": p.frequency,
                        "opportunity_score": p.opportunity_score,
                    }
                    for p in pain_points
                ],
                ensure_ascii=False,
            )
            system, user = build_report_messages(request.keyword, stats_json, clusters_json)
            try:
                result = await client.complete_json(
                    stage="report",
                    system=system,
                    user=user,
                    schema_validator=ReportWriterResult.model_validate,
                )
            except Exception as exc:  # noqa: BLE001
                if not isinstance(exc, LLMOutputError):
                    raise
                if exc.truncated:
                    try:
                        result = await client.complete_json(
                            stage="report",
                            system=(
                                system
                                + "\n\n注意：上一次输出因超过长度上限被截断。本次必须精简："
                                "summary 不超过 120 字，pain_points 每项不超过 1 句，"
                                "opportunities 恰好 3 条且字段简短，确保 JSON 完整闭合。"
                            ),
                            user=user,
                            schema_validator=ReportWriterResult.model_validate,
                        )
                        return result, False
                    except LLMOutputError as retry_exc:
                        exc = retry_exc
                repair_system, repair_user = build_repair_messages(
                    exc.message, exc.raw_text, REPORT_SCHEMA_SUMMARY
                )
                result = await client.complete_json(
                    stage="repair",
                    system=repair_system,
                    user=repair_user,
                    schema_validator=ReportWriterResult.model_validate,
                )
            return result, False
        except Exception:  # noqa: BLE001
            return None, True
        finally:
            await client.aclose()

    async def prepare_company_facts_for_task(
        self, task_id: str, params: dict[str, Any] | None = None
    ) -> None:
        """公司口碑模板：确保存在工商事实行；web_search 模式下自动检索公开候选。"""
        task = self.repo.get_task(task_id)
        if task is None:
            return
        params = dict(params or self._template_params_for_task(task))
        mode = str(params.get("business_info_mode") or "web_search").strip() or "web_search"
        company_name = " ".join(
            str(params.get("company_name") or task.get("keyword") or "").split()
        )[:120]
        existing = self.repo.get_company_facts(task_id)
        if existing is None and company_name:
            self.repo.upsert_company_facts(
                task_id,
                {
                    "company_name": company_name,
                    "query_mode": mode,
                    "verification_status": "unverified",
                },
                sources=[],
            )
        if mode == "web_search":
            await self.search_company_facts(task_id)

    async def search_company_facts(self, task_id: str) -> dict[str, Any]:
        """调用网页搜索补充，获取公司工商信息候选并合并进任务事实行。"""
        from .pipeline.company_facts import merge_candidates_into_facts

        task = self.repo.get_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        params = self._template_params_for_task(task)
        company_name = " ".join(
            str(params.get("company_name") or task.get("keyword") or "").split()
        )[:80]
        if not company_name:
            return {
                "ok": False,
                "status": "invalid_company",
                "warnings": ["公司名称为空，无法检索工商信息"],
                "company_facts": self.repo.get_company_facts(task_id),
            }
        aliases = params.get("company_aliases")
        if not isinstance(aliases, list):
            aliases = [str(aliases)] if aliases else []
        existing = self.repo.get_company_facts(task_id)
        result = await self.web_supplement.search_company_facts(
            task_id=task_id,
            company_name=company_name,
            aliases=[str(item) for item in aliases if str(item).strip()],
        )
        candidates = result.get("candidates") if isinstance(result.get("candidates"), dict) else {}
        has_candidates = bool(
            candidates.get("sources") or candidates.get("facts") or candidates.get("risk_items")
        )
        if has_candidates:
            merged = merge_candidates_into_facts(
                existing,
                candidates,
                query_mode="web_search",
            )
            if company_name:
                merged["company_name"] = existing.get("company_name") if existing else company_name
            self.repo.upsert_company_facts(
                task_id,
                merged,
                sources=merged.get("sources") or [],
            )
        elif existing is None and company_name:
            self.repo.upsert_company_facts(
                task_id,
                {
                    "company_name": company_name,
                    "query_mode": "web_search",
                    "verification_status": "unverified",
                },
                sources=[],
            )
        current = self.repo.get_company_facts(task_id)
        from .pipeline.company_facts import build_company_facts_view

        return {
            "ok": bool(result.get("ok")),
            "status": str(result.get("status") or "empty"),
            "warnings": list(result.get("warnings") or []),
            "summary": result.get("summary") or {},
            "company_facts": build_company_facts_view(current),
            "raw_company_facts": current,
        }

    async def report_task(
        self, task_id: str, *, progress: ProgressCallback | None = None
    ) -> str:
        task = self.repo.get_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        if task["status"] not in ("analyzed", "report_ready", "partial_report", "analyzing"):
            raise ValueError(f"当前状态 {task['status']} 不允许生成报告")
        request = CollectRequest.model_validate(loads_json(task["params_json"], {}) or {})
        definition = self._resolve_template(task)
        if task_id not in self._task_llm_configs and task.get("analysis_plan_json"):
            try:
                stored_plan = json.loads(task["analysis_plan_json"])
            except Exception:  # noqa: BLE001
                stored_plan = {}
            if isinstance(stored_plan, dict) and stored_plan.get("kind") == "final":
                self._activate_task_llm_config(task_id, stored_plan)
        context = TemplateRunContext(
            orchestrator=self,
            task=task,
            request=request,
            definition=definition,
            params=self._template_params_for_task(task),
            demo_mode=request.demo_mode,
            progress=progress,
        )
        try:
            strategy = get_strategy(definition.template_id, definition)
            bundle = await strategy.build_report(context)
        except (AnalysisFailed, TemplateStrategyError) as exc:
            return await self._write_partial_report(
                task_id,
                failure_reason=str(exc),
                progress=progress,
                demo_mode=request.demo_mode,
                definition=definition,
            )
        doc = bundle.doc
        markdown = bundle.markdown
        json_text, md_path, json_path = save_report_files(self.settings, doc, markdown)
        generated_at = to_iso(self.clock.now())
        self.repo.save_report_bundle(
            report_id=doc.report_id,
            task_id=task_id,
            status=doc.status.value,
            markdown=markdown,
            json_text=json_text,
            file_path_md=str(md_path),
            file_path_json=str(json_path),
            created_at=generated_at,
            template_id=doc.template_id,
            template_version=doc.template_version,
            template_params_json=dumps_json(doc.template_params or context.params or {}),
            prompt_version=doc.prompt_version,
            findings=bundle.findings,
            tags=bundle.tags,
        )
        final_status = "partial_report" if doc.status == ReportStatus.PARTIAL else "report_ready"
        llm_info = doc.llm
        usage_after = self.repo.llm_usage(task_id)
        actual_cost = round(float(usage_after.get("cost_estimate") or 0.0), 4)
        self.repo.update_task(
            task_id,
            status=final_status,
            llm_degraded=1 if bundle.llm_degraded else 0,
            prompt_tokens=llm_info.prompt_tokens,
            completion_tokens=llm_info.completion_tokens,
            analysis_actual_cost=actual_cost,
            finished_at=generated_at,
        )
        self.logger.log(
            "report_generated",
            task_id=task_id,
            status=doc.status.value,
            demo_mode=request.demo_mode,
            **bundle.log_fields,
        )
        self._emit(
            task_id,
            progress,
            "done",
            bundle.done_message
            or ("报告已生成" if final_status == "report_ready" else "已生成统计型兜底报告"),
            100,
        )
        return final_status

    async def analyze_and_report(
        self,
        task_id: str,
        *,
        force: bool = False,
        progress: ProgressCallback | None = None,
    ) -> str:
        status = await self.analyze_task(task_id, force=force, progress=progress)
        if status == "analyzed":
            status = await self.report_task(task_id, progress=progress)
        return status

    async def execute_task(
        self, task_id: str, progress: ProgressCallback | None = None
    ) -> str:
        task = self.repo.get_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        self._emit(task_id, progress, "init", f"开始处理任务「{task['keyword']}」", 5)
        try:
            if task["status"] == "pending":
                if task.get("corpus_task_id"):
                    # 复用已有语料的分析任务：跳过平台采集、来源重试与缓存写入
                    self._emit(task_id, progress, "init", "复用来源任务语料，跳过平台采集", 30)
                    self.logger.log(
                        "task_reuse_started",
                        task_id=task_id,
                        corpus_task_id=task.get("corpus_task_id"),
                    )
                    await self.analyze_and_report(task_id, progress=progress)
                else:
                    await self._collect_task(task_id, progress)
                task = self.repo.get_task(task_id)
            if task is not None and task["mode"] == TaskMode.RUN.value and task["status"] == "collected":
                await self.analyze_and_report(task_id, progress=progress)
            final = self.repo.get_task(task_id)
            assert final is not None
            if final["status"] == "collected":
                self._emit(task_id, progress, "done", "采集完成", 100)
            elif final["status"] == "needs_manual_input":
                self._emit(task_id, progress, "manual", "自动采集不可用，请使用手动导入", 100)
            return final["status"]
        except Exception as exc:  # noqa: BLE001
            self.repo.update_task(
                task_id,
                status="failed",
                error_summary=f"{type(exc).__name__}: {exc}"[:400],
                finished_at=to_iso(self.clock.now()),
            )
            self._emit(task_id, progress, "failed", f"任务失败：{type(exc).__name__}", 100)
            raise

    # ---------- report helpers ----------

    def _generated_at(self) -> str:
        tz = ZoneInfo(self.settings.app.timezone)
        return self.clock.now().astimezone(tz).isoformat(timespec="seconds")

    @staticmethod
    def _build_stats(task: dict[str, Any]) -> ReportStats:
        components = loads_json(task.get("quality_components_json"), {}) or {}
        four = {
            key: float(components[key])
            for key in ("completeness", "comment_volume", "effective_text", "freshness")
            if key in components
        }
        return ReportStats(
            notes=int(task.get("notes_count") or 0),
            comments=int(task.get("comments_count") or 0),
            effective_comments=int(components.get("effective_comments") or 0),
            quality_score=float(task.get("quality_score") or 0.0),
            quality_components=four,
            duplicate_ratio=float(components.get("duplicate_ratio") or 0.0),
            noise_ratio=float(components.get("noise_ratio") or 0.0),
            stale=bool(task.get("stale")),
            truncated=bool(task.get("truncated")),
        )

    def _build_llm_info(
        self, task_id: str, *, demo_mode: bool, degraded: bool
    ) -> ReportLLMInfo:
        usage = self.repo.llm_usage(task_id)
        models = list(usage.get("models") or [])
        if demo_mode:
            models = ["local-demo-rules"]
        return ReportLLMInfo(
            models_used=models,
            calls=int(usage.get("calls") or 0),
            fallback_used=int(usage.get("fallback_calls") or 0) > 0,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            cache_hit_tokens=int(usage.get("cache_hit_tokens") or 0),
            cache_miss_tokens=int(usage.get("cache_miss_tokens") or 0),
            cost_estimate=round(float(usage.get("cost_estimate") or 0.0), 4),
            degraded=degraded,
        )

    async def _write_partial_report(
        self,
        task_id: str,
        *,
        failure_reason: str,
        progress: ProgressCallback | None = None,
        demo_mode: bool = False,
        definition: Any = None,
    ) -> str:
        task = self.repo.get_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        template_definition = definition or self._resolve_template(task)
        template_params = self._template_params_for_task(task)
        notes = self.repo.load_notes(task_id)
        comments = self.repo.load_comments(task_id)
        entries: list[dict[str, Any]] = []
        for note in notes:
            text = f"{note.title}：{note.content}".strip()
            if text:
                entries.append(
                    {
                        "type": "note",
                        "id": note.note_id,
                        "platform": note.platform,
                        "likes": note.liked,
                        "quote": text[:160],
                    }
                )
        for comment in comments:
            if comment.is_noise:
                continue
            entries.append(
                {
                    "type": "comment",
                    "id": comment.comment_id,
                    "platform": comment.platform,
                    "likes": comment.like_count,
                    "quote": comment.content[:160],
                }
            )
        entries.sort(key=lambda item: -int(item.get("likes") or 0))
        excerpts = [
            {
                "type": item["type"],
                "id": item["id"],
                "platform": item.get("platform") or "xiaohongshu",
                "likes": str(item["likes"]),
                "quote": item["quote"],
            }
            for item in entries[:10]
        ]
        stats = self._build_stats(task)
        try:
            request = CollectRequest.model_validate(loads_json(task["params_json"], {}) or {})
        except Exception:  # noqa: BLE001
            request = CollectRequest(keyword=task["keyword"], quality_gate=self.settings.quality_gate)
        platform_stats = self._platform_stats_for_task(task_id, request)
        platform_matrix, cross_summary = build_platform_matrix([], platform_stats)
        limitations = compose_limitations(
            task=task,
            stats=stats,
            demo_mode=demo_mode,
            llm_degraded=True,
            writer_failed=False,
            budget_truncated=bool(task.get("truncated")),
            failure_reason=failure_reason,
            platform_stats=platform_stats,
        )
        llm_info = self._build_llm_info(task_id, demo_mode=demo_mode, degraded=True)
        doc = build_document(
            task=task,
            status=ReportStatus.PARTIAL,
            pain_points=[],
            opportunities=[],
            summary="",
            stats=stats,
            attempts=self.repo.list_attempts(task_id),
            limitations=limitations,
            llm=llm_info,
            generated_at=self._generated_at(),
            excerpts=excerpts,
            platform_stats=platform_stats,
            platform_breakdown=[],
            platform_matrix=platform_matrix,
            cross_platform_summary=cross_summary,
            prompt_version=template_definition.prompt_version,
            template_id=template_definition.template_id,
            template_name=template_definition.name,
            template_version=template_definition.version,
            template_params=template_params,
            template_payload=TemplatePayload(limitations=[]),
        )
        markdown = render_markdown(doc)
        json_text, md_path, json_path = save_report_files(self.settings, doc, markdown)
        generated_at = to_iso(self.clock.now())
        self.repo.save_report_bundle(
            report_id=doc.report_id,
            task_id=task_id,
            status=doc.status.value,
            markdown=markdown,
            json_text=json_text,
            file_path_md=str(md_path),
            file_path_json=str(json_path),
            created_at=generated_at,
            template_id=template_definition.template_id,
            template_version=template_definition.version,
            template_params_json=dumps_json(template_params),
            prompt_version=template_definition.prompt_version,
            findings=None,
            tags=None,
        )
        self.repo.update_task(
            task_id,
            status="partial_report",
            llm_degraded=1,
            error_summary=failure_reason[:300],
            prompt_tokens=llm_info.prompt_tokens,
            completion_tokens=llm_info.completion_tokens,
            finished_at=generated_at,
        )
        self.logger.log(
            "report_generated",
            task_id=task_id,
            status="partial",
            pain_points=0,
            reason=failure_reason[:120],
        )
        self._emit(task_id, progress, "done", "已生成统计型兜底报告", 100)
        return "partial_report"

    # ---------- notifications ----------

    async def notify_task(self, task_id: str) -> dict[str, Any] | None:
        """任务进入终态时按配置发送 Webhook 提醒；未配置或状态不匹配时返回 None。"""
        if not self.notifier.configured:
            return None
        task = self.repo.get_task(task_id)
        if task is None or task.get("cancelled"):
            return None
        status = str(task.get("status") or "")
        cfg = self.settings.notifications
        if status in ("report_ready", "partial_report", "collected"):
            if not cfg.notify_on_success:
                return None
        elif status in ("failed", "needs_manual_input"):
            if not cfg.notify_on_failure:
                return None
        else:
            return None
        host = self.settings.app.host
        port = self.settings.app.port
        base_url = f"http://{host}:{port}"
        has_report = self.repo.get_report(task_id) is not None
        payload = {
            "event": "task_finished",
            "task_id": task_id,
            "keyword": task["keyword"],
            "status": status,
            "degraded": bool(task.get("degraded")),
            "notes_count": int(task.get("notes_count") or 0),
            "comments_count": int(task.get("comments_count") or 0),
            "error_summary": task.get("error_summary"),
            "task_url": f"{base_url}/tasks/{task_id}",
            "report_url": f"{base_url}/reports/{task_id}" if has_report else None,
            "timestamp": to_iso(self.clock.now()),
        }
        return await self.notifier.send(payload)

    async def test_notification(self) -> dict[str, Any]:
        payload = {
            "event": "test",
            "keyword": "洞察台 InsightDeck",
            "message": "这是一条来自洞察台 InsightDeck 的测试提醒",
            "timestamp": to_iso(self.clock.now()),
        }
        return await self.notifier.send(payload)

    # ---------- manual import ----------

    def import_data(self, **kwargs: Any) -> ImportResult:
        result = self.importer.import_data(**kwargs)
        if result.status == "collected":
            self.refresh_platform_stats(result.task_id)
        self.logger.log(
            "manual_import",
            task_id=result.task_id,
            format=result.format,
            platform=kwargs.get("platform") or "",
            rows_total=result.rows_total,
            notes_imported=result.notes_imported,
            comments_imported=result.comments_imported,
            rows_duplicate=result.rows_duplicate,
            rows_rejected=result.rows_rejected,
        )
        return result

    # ---------- health & purge ----------

    def clear_health_probe_cache(self, source_id: str | None = None) -> None:
        if source_id is None:
            self._health_probe_cache.clear()
        else:
            self._health_probe_cache.pop(source_id, None)

    async def login_statuses(self, *, force: bool = False) -> list[dict[str, Any]]:
        """探测各数据源登录/可用状态；结果按 60 秒缓存，并发探测避免浏览器源拖慢健康页。"""
        now = self.clock.now()
        sources = sorted(self.settings.sources, key=lambda s: s.priority)

        async def probe(src: SourceConfig) -> dict[str, Any]:
            base = {
                "source_id": src.id,
                "platform": src.platform_name,
                "enabled": src.enabled,
                "type": src.type,
            }
            if not src.enabled:
                return {
                    **base,
                    "status": "disabled",
                    "label": "未启用",
                    "detail": None,
                    "checked_at": None,
                }
            if src.type == "manual":
                return {
                    **base,
                    "status": "ok",
                    "label": "无需登录",
                    "detail": "人工导入兜底入口",
                    "checked_at": to_iso(now),
                }
            if src.type == "fixture":
                return {
                    **base,
                    "status": "ok",
                    "label": "演示数据源",
                    "detail": "本地合成样例，无需登录",
                    "checked_at": to_iso(now),
                }
            cached = self._health_probe_cache.get(src.id)
            if not force and cached is not None:
                cached_dt = parse_iso(cached.get("_checked_dt"))
                if cached_dt is not None and (now - cached_dt).total_seconds() < 60:
                    return {key: value for key, value in cached.items() if not key.startswith("_")}
            entry = {"status": "unavailable", "label": "不可用", "detail": None}
            adapter: Any = None
            try:
                adapter = self._create_adapter(src)
                # 小红书等本机 MCP 冷启动/加载浏览器时登录检查可能超过 20 秒，太短会误报超时
                timeout_s = float(min(30.0, max(2.0, src.timeout_s or 6.0)))
                if src.browser is not None:
                    # 浏览器 worker 需要启动系统浏览器并加载 Profile，给更宽的健康探测超时
                    timeout_s = min(25.0, max(12.0, float(src.timeout_s or 12.0)))
                health = await asyncio.wait_for(adapter.health_check(), timeout=timeout_s)
                status = str(health.status or "unavailable")
                labels = {
                    "ok": "登录正常",
                    "auth_required": "需要登录",
                    "unavailable": "不可用",
                }
                entry = {
                    "status": status,
                    "label": labels.get(status, status),
                    "detail": health.detail,
                }
            except asyncio.TimeoutError:
                entry = {
                    "status": "unavailable",
                    "label": "不可用",
                    "detail": "登录状态检查超时",
                }
            except Exception as exc:  # noqa: BLE001
                entry = {
                    "status": "unavailable",
                    "label": "不可用",
                    "detail": f"{type(exc).__name__}: {exc}"[:160],
                }
            finally:
                if adapter is not None:
                    try:
                        await adapter.close()
                    except Exception:  # noqa: BLE001
                        pass
            stored = {
                **base,
                **entry,
                "checked_at": to_iso(now),
                "_checked_dt": to_iso(now),
            }
            self._health_probe_cache[src.id] = stored
            return {key: value for key, value in stored.items() if not key.startswith("_")}

        return list(await asyncio.gather(*(probe(src) for src in sources)))

    def health_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for src in sorted(self.settings.sources, key=lambda s: s.priority):
            base: dict[str, Any] = {
                "source_id": src.id,
                "type": src.type,
                "enabled": src.enabled,
                "priority": src.priority,
                "state": "DISABLED",
                "consecutive_failures": 0,
                "consecutive_soft_failures": 0,
                "half_open_successes": 0,
                "opened_at": None,
                "next_probe_at": None,
                "last_error": None,
                "last_error_type": None,
                "last_success_at": None,
                "last_request_at": None,
                "manual_reset_required": 0,
                "usage": None,
            }
            if src.type == "manual":
                base["state"] = "AVAILABLE"
                rows.append(base)
                continue
            if not src.enabled:
                rows.append(base)
                continue
            snap = self.breaker.snapshot(src.id)
            base.update(
                {
                    "state": snap["state"],
                    "consecutive_failures": snap["consecutive_failures"],
                    "consecutive_soft_failures": snap.get("consecutive_soft_failures", 0),
                    "half_open_successes": snap.get("half_open_successes", 0),
                    "opened_at": snap.get("opened_at"),
                    "next_probe_at": snap.get("next_probe_at"),
                    "last_error": snap.get("last_error"),
                    "last_error_type": snap.get("last_error_type"),
                    "last_success_at": snap.get("last_success_at"),
                    "last_request_at": snap.get("last_request_at"),
                    "manual_reset_required": snap.get("manual_reset_required", 0),
                    "usage": self.rate_limiter.usage(src.id),
                }
            )
            rows.append(base)
        return rows

    def reset_source(self, source_id: str) -> dict[str, Any]:
        if self.settings.source(source_id) is None:
            raise ValueError(f"未配置的数据源：{source_id}")
        snap = self.breaker.reset(source_id)
        self.logger.log("breaker_reset", source_id=source_id)
        return snap

    def reset_rate_limit(self, source_id: str) -> dict[str, Any]:
        """手动清零本地限流窗口；source_id 传 all 时重置全部数据源。"""
        target: str | None = "all" if source_id == "all" else source_id
        if target is not None and target != "all" and self.settings.source(source_id) is None:
            raise ValueError(f"未配置的数据源：{source_id}")
        cleared = self.rate_limiter.reset(None if source_id == "all" else source_id)
        self.logger.log("rate_limit_reset", source_id=source_id, cleared=cleared)
        result: dict[str, Any] = {"source_id": source_id, "cleared": cleared}
        if source_id != "all":
            result["usage"] = self.rate_limiter.usage(source_id)
        return result

    def purge(self, days: int | None = None, dry_run: bool = False) -> dict[str, Any]:
        days = self.settings.security.anonymized_retention_days if days is None else days
        now = self.clock.now()
        if dry_run:
            cutoff = to_iso(now - timedelta(days=days))
            placeholders = ",".join("?" for _ in TERMINAL_STATUSES)
            with self.repo.db.connection() as conn:
                tasks = conn.execute(
                    f"SELECT COUNT(*) AS c FROM tasks WHERE status IN ({placeholders}) AND updated_at < ?",
                    (*TERMINAL_STATUSES, cutoff),
                ).fetchone()["c"]
                cache = conn.execute(
                    "SELECT COUNT(*) AS c FROM cache_entries WHERE expires_at < ?",
                    (to_iso(now),),
                ).fetchone()["c"]
            return {"dry_run": True, "tasks": int(tasks), "cache_entries": int(cache), "files_removed": 0}
        result = self.repo.purge_older_than(days, now)
        files_removed = 0
        for path_str in result["report_files"]:
            try:
                path = Path(path_str)
                if path.exists():
                    path.unlink()
                    files_removed += 1
            except OSError:
                continue
        logs_removed = 0
        logs_dir = self.settings.data_dir_path / "logs"
        log_cutoff = (now - timedelta(days=self.settings.security.log_retention_days)).date()
        if logs_dir.exists():
            for file in logs_dir.glob("xhs-insight-*.jsonl"):
                try:
                    stamp = file.stem.split("-")[-1]
                    file_date = datetime.strptime(stamp, "%Y%m%d").date()
                    if file_date < log_cutoff:
                        file.unlink()
                        logs_removed += 1
                except (ValueError, OSError):
                    continue
        self.logger.log(
            "purge_executed",
            tasks_deleted=result["tasks_deleted"],
            files_removed=files_removed,
            logs_removed=logs_removed,
        )
        return {
            "dry_run": False,
            "tasks_deleted": result["tasks_deleted"],
            "files_removed": files_removed,
            "logs_removed": logs_removed,
        }
