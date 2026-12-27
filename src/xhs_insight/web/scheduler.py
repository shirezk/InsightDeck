"""关键词订阅调度器：按 next_run_at 触发研究任务，全局复用单任务执行器。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from ..models import CollectRequest, PlatformQuota
from ..utils import loads_json, to_iso


class WatchScheduler:
    def __init__(
        self,
        orchestrator: Any,
        runner: Any,
        repo: Any,
        settings: Any,
        clock: Any,
        *,
        interval_s: float = 20.0,
    ) -> None:
        self.orchestrator = orchestrator
        self.runner = runner
        self.repo = repo
        self.settings = settings
        self.clock = clock
        self.interval_s = interval_s
        self._task: asyncio.Task | None = None
        self._stopping = asyncio.Event()

    def _build_request(self, rule: dict[str, Any]) -> tuple[CollectRequest, str]:
        params = loads_json(rule.get("params_json"), {}) or {}
        raw_quotas = params.get("platform_quotas") or {}
        quotas: dict[str, PlatformQuota] = {}
        if isinstance(raw_quotas, dict):
            for key, value in raw_quotas.items():
                if isinstance(value, dict):
                    try:
                        quotas[str(key)] = PlatformQuota.model_validate(value)
                    except Exception:  # noqa: BLE001
                        continue
        template_id = str(rule.get("template_id") or "pain_point").strip() or "pain_point"
        raw_template_params = loads_json(rule.get("template_params_json"), {}) or {}
        template_params = raw_template_params if isinstance(raw_template_params, dict) else {}
        # 监控模板必须采集当前期新样本，禁止命中当天缓存
        refresh = bool(params.get("refresh", False)) or template_id == "monitoring"
        request = CollectRequest(
            keyword=rule["keyword"],
            max_notes=int(params.get("max_notes", 30)),
            max_comments_per_note=int(params.get("max_comments_per_note", 30)),
            max_total_comments=int(params.get("max_total_comments", 500)),
            quality_gate=self.settings.quality_gate,
            source_policy=params.get("source_policy", "default"),
            refresh=refresh,
            demo_mode=bool(params.get("demo_mode", False)),
            platforms=list(params.get("platforms") or []),
            platform_quotas=quotas,
            template_id=template_id,
            template_params=template_params,
        )
        mode = params.get("mode", "run")
        if mode not in ("run", "collect"):
            mode = "run"
        return request, mode

    async def run_rule(self, rule_id: str) -> str:
        rule = self.repo.get_watch_rule(rule_id)
        if rule is None:
            raise ValueError("订阅规则不存在")
        request, mode = self._build_request(rule)
        if request.demo_mode and self.settings.demo_source() is None:
            raise ValueError("配置中缺少演示数据源")
        task = self.orchestrator.prepare_task(request, mode=mode)
        now = self.clock.now()
        run_at = to_iso(now)
        self.repo.insert_watch_rule_run(
            rule_id=rule_id,
            task_id=task["id"],
            run_at=run_at,
            status="created",
        )

        async def _execute_and_track(tid: str = task["id"]) -> Any:
            self.repo.update_watch_rule_run_status(
                task_id=tid, rule_id=rule_id, status="running"
            )
            try:
                result = await self.orchestrator.execute_task(tid)
            except asyncio.CancelledError:
                self.repo.update_watch_rule_run_status(
                    task_id=tid, rule_id=rule_id, status="failed"
                )
                raise
            except Exception:
                self.repo.update_watch_rule_run_status(
                    task_id=tid, rule_id=rule_id, status="failed"
                )
                raise
            final_status = str(result or "")
            if not final_status:
                row = self.repo.get_task(tid)
                final_status = str((row or {}).get("status") or "")
            run_status = {
                "report_ready": "succeeded",
                "partial_report": "degraded",
                "failed": "failed",
                "needs_manual_input": "degraded",
                "collected": "succeeded",
                "analyzed": "succeeded",
            }.get(final_status, "degraded")
            self.repo.update_watch_rule_run_status(
                task_id=tid, rule_id=rule_id, status=run_status
            )
            return result

        scheduled = self.runner.schedule(
            task["id"], lambda tid=task["id"]: _execute_and_track(tid)
        )
        if not scheduled:
            self.repo.update_watch_rule_run_status(
                task_id=task["id"], rule_id=rule_id, status="failed"
            )
            raise RuntimeError("任务已在运行或排队中")
        self.repo.mark_watch_rule_run(
            rule_id,
            task_id=task["id"],
            last_run_at=run_at,
            next_run_at=to_iso(now + timedelta(minutes=int(rule["interval_minutes"]))),
        )
        return task["id"]

    async def tick(self) -> list[str]:
        now = self.clock.now()
        due = self.repo.list_due_watch_rules(to_iso(now))
        created: list[str] = []
        for rule in due:
            if self.runner.busy:
                break
            try:
                task_id = await self.run_rule(rule["id"])
                created.append(task_id)
            except RuntimeError:
                break
            except Exception as exc:  # noqa: BLE001
                # 规则本身非法时顺延，避免每 20 秒重复报错
                try:
                    self.repo.update_watch_rule(
                        rule["id"],
                        last_run_at=to_iso(now),
                        next_run_at=to_iso(now + timedelta(minutes=int(rule["interval_minutes"]))),
                    )
                except Exception:  # noqa: BLE001
                    pass
                self.orchestrator.logger.log(
                    "watch_rule_error", rule_id=rule["id"], error=str(exc)[:200]
                )
        return created

    async def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                try:
                    self.orchestrator.logger.log("watch_loop_error", error=str(exc)[:200])
                except Exception:  # noqa: BLE001
                    pass
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                continue

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopping.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
