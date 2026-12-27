"""单任务后台执行器：全局并发为 1，支持 FIFO 排队与取消（对应 F-03 并发限制）。"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Coroutine


class TaskRunner:
    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator
        self._lock = asyncio.Lock()
        self.current_task_id: str | None = None
        self.last_error: str | None = None
        self._tasks: set[asyncio.Task] = set()
        self._scheduled: dict[str, asyncio.Task] = {}
        self._current: asyncio.Task | None = None
        self._pending_ids: list[str] = []

    @property
    def busy(self) -> bool:
        return (
            self._lock.locked()
            or self.current_task_id is not None
            or bool(self._pending_ids)
        )

    @property
    def queued_ids(self) -> list[str]:
        """排队中（尚未开始执行）的任务 ID，按 FIFO 顺序。"""
        return [task_id for task_id in self._pending_ids if task_id != self.current_task_id]

    def queue_position(self, task_id: str) -> int:
        """排队位置：运行中或不在队列返回 0，否则返回从 1 开始的位置。"""
        queued = self.queued_ids
        if task_id == self.current_task_id:
            return 0
        try:
            return queued.index(task_id) + 1
        except ValueError:
            return 0

    def schedule(
        self,
        task_id: str,
        coro_factory: Callable[[], Coroutine[Any, Any, Any]],
    ) -> bool:
        if task_id == self.current_task_id or task_id in self._scheduled:
            return False
        self._pending_ids.append(task_id)
        task = asyncio.create_task(self._run(task_id, coro_factory))
        self._tasks.add(task)
        self._scheduled[task_id] = task
        task.add_done_callback(lambda done, tid=task_id: self._forget(tid, done))
        return True

    def _forget(self, task_id: str, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if self._scheduled.get(task_id) is task:
            self._scheduled.pop(task_id, None)
        if task_id in self._pending_ids and task_id != self.current_task_id:
            self._pending_ids.remove(task_id)

    def cancel_current(self, task_id: str | None = None) -> bool:
        """取消当前运行中的任务；仅对当前任务生效。"""
        if (
            self._current is None
            or self._current.done()
            or self.current_task_id is None
        ):
            return False
        if task_id is not None and task_id != self.current_task_id:
            return False
        self._current.cancel()
        return True

    def cancel(self, task_id: str) -> str | None:
        """取消运行中或排队中的任务，返回 current / queued；不存在或已结束返回 None。"""
        if task_id == self.current_task_id and self._current and not self._current.done():
            self._current.cancel()
            return "current"
        task = self._scheduled.get(task_id)
        if task is not None and not task.done():
            task.cancel()
            return "queued"
        return None

    def _mark_cancelled(self, task_id: str, message: str, *, event: str = "task_cancelled") -> None:
        try:
            from ..utils import now_iso

            self.orchestrator.repo.update_task(
                task_id,
                status="failed",
                cancelled=1,
                error_summary=message,
                finished_at=now_iso(),
            )
            self.orchestrator.logger.log(event, task_id=task_id)
        except Exception:  # noqa: BLE001
            pass

    async def _run(
        self,
        task_id: str,
        coro_factory: Callable[[], Coroutine[Any, Any, Any]],
    ) -> None:
        try:
            await self._lock.acquire()
        except asyncio.CancelledError:
            if task_id in self._pending_ids:
                self._pending_ids.remove(task_id)
            self._mark_cancelled(
                task_id, "任务在排队时被取消", event="task_queue_cancelled"
            )
            try:
                await self.orchestrator.notify_task(task_id)
            except Exception:  # noqa: BLE001
                pass
            return
        if task_id in self._pending_ids:
            self._pending_ids.remove(task_id)
        self.current_task_id = task_id
        self._current = asyncio.current_task()
        self.last_error = None
        try:
            await coro_factory()
        except asyncio.CancelledError:
            self._mark_cancelled(task_id, "任务已手动取消")
            return
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            try:
                from ..utils import now_iso

                self.orchestrator.repo.update_task(
                    task_id,
                    status="failed",
                    error_summary=f"执行异常（{type(exc).__name__}）：{exc}"[:400],
                    finished_at=now_iso(),
                )
            except Exception:  # noqa: BLE001
                pass
        finally:
            self.current_task_id = None
            self._current = None
            self._lock.release()
            try:
                await self.orchestrator.notify_task(task_id)
            except Exception:  # noqa: BLE001
                pass
