"""在受管模型请求边界切换本地执行与远端请求名额，保留运行及其租约。"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .run_control import active_run_control

if TYPE_CHECKING:
    from .agent_capacity import AgentCapacity
    from .state import RunReservation, StateStore


Diagnostic = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class AgentSlots:
    """不同编排器共享数据库中的额度，迟到的响应不能操作下一次尝试。"""

    store: StateStore
    capacity: AgentCapacity
    run: RunReservation

    def _advance(self, *, resume: bool, first: bool, provider_id: str, provider_limit: int | None,
                 model_limit: int, local_limit: int) -> bool | None:
        """释放旧名额和申请新名额在同一事务完成。返回空值表示该尝试已失效。"""

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                """SELECT execution_phase, parent_run_id FROM agent_runs
                   WHERE run_id = ? AND attempts = ? AND status = 'running'
                     AND concurrency_acquired = 1 AND cancel_requested = 0""",
                (self.run.run_id, self.run.attempts),
            ).fetchone()
            pending = "resuming" if resume else "model_queue"
            expected = ("model" if resume else "local") if first else pending
            if current is None or current["execution_phase"] != expected:
                return None

            # 只读取已获准的少量运行。时间相同时以插入顺序决胜，不靠轮询速度抢名额。
            if first:
                db.execute(
                    """UPDATE agent_runs SET execution_phase = ?, phase_since = ?,
                              model_provider_id = ?, model_provider_limit = ? WHERE run_id = ?""",
                    (pending, time.time(), None if resume else provider_id,
                     None if resume else provider_limit, self.run.run_id),
                )
            if resume:
                # 子调用的本地工作始终沿用父任务的名额，不能再占一份或等待自己交还。
                if current["parent_run_id"] is None:
                    roots = db.execute(
                        """SELECT run_id, execution_phase FROM agent_runs
                           WHERE concurrency_acquired = 1 AND parent_run_id IS NULL
                             AND execution_phase IN ('local','resuming') ORDER BY phase_since, rowid"""
                    ).fetchall()
                    free = max(1, local_limit) - sum(row["execution_phase"] == "local" for row in roots)
                    waiting = [row["run_id"] for row in roots if row["execution_phase"] == "resuming"]
                    if free <= 0 or self.run.run_id not in waiting[:free]:
                        return False
            elif not self._model_ready(db, model_limit):
                return False

            db.execute(
                "UPDATE agent_runs SET execution_phase = ?, phase_since = NULL WHERE run_id = ?",
                ("local" if resume else "model", self.run.run_id),
            )
            return True

    def _model_ready(self, db, limit: int) -> bool:
        """为更早的可执行请求留位，某个供应商满载时不阻塞其他供应商。"""

        rows = db.execute(
            """SELECT run_id, execution_phase, model_provider_id, model_provider_limit
               FROM agent_runs WHERE concurrency_acquired = 1 AND execution_phase IN ('model','model_queue')
               ORDER BY phase_since, rowid"""
        ).fetchall()
        used = Counter(row["model_provider_id"] for row in rows if row["execution_phase"] == "model")
        remaining = limit - sum(used.values())
        for row in rows:
            if remaining <= 0:
                break
            if row["execution_phase"] != "model_queue":
                continue
            provider, maximum = row["model_provider_id"], row["model_provider_limit"]
            if maximum is not None and used[provider] >= maximum:
                continue
            if row["run_id"] == self.run.run_id:
                return True
            remaining -= 1
            used[provider] += 1
        return False

    async def acquire(self, *, resume: bool, provider_id: str, provider_limit: int | None, emit: Diagnostic) -> None:
        """等待名额不计入请求和空闲超时，仍响应管理员取消、父任务中断与总时限。"""

        control = active_run_control.get()
        if control:
            control.waiting_capacity = True
        first = True
        try:
            while True:
                if control:
                    control.raise_if_stopped()
                if resume and self.capacity.runtime().agent_dynamic_concurrency:
                    await self.capacity.refresh()
                cfg = self.capacity.runtime()
                local = min(cfg.max_concurrent_agents, cfg.agent_concurrency_limit)
                if cfg.agent_dynamic_concurrency:
                    local = min(local, self.capacity.limit)
                # 取消不会中断 SQLite 工作线程，必须先等事务落定再由执行器统一释放。
                task = asyncio.create_task(asyncio.to_thread(
                    self._advance, resume=resume, first=first, provider_id=provider_id,
                    provider_limit=provider_limit, model_limit=cfg.model_request_limit, local_limit=local,
                ))
                try:
                    granted = await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
                if granted is None:
                    raise asyncio.CancelledError
                if granted:
                    if resume and not first:
                        await emit("model.request_stage", {"stage": "local_resumed"})
                    if control:
                        control.raise_if_stopped()
                    return
                if first:
                    await emit("model.request_stage", {"stage": "resume_queue" if resume else "model_queue"})
                    first = False
                await asyncio.sleep(0.15)
        finally:
            if control:
                control.waiting_capacity = False
                control.progress()


_current: ContextVar[AgentSlots | None] = ContextVar("agent_slots", default=None)


@asynccontextmanager
async def scheduled_agent(store: StateStore, capacity: AgentCapacity, run: RunReservation) -> AsyncIterator[None]:
    """每个运行独立绑定名额，嵌套调用返回后恢复父任务的上下文。"""

    token = _current.set(AgentSlots(store, capacity, run))
    try:
        yield
    finally:
        _current.reset(token)


@asynccontextmanager
async def model_turn(provider_id: str, provider_limit: int | None, emit: Diagnostic) -> AsyncIterator[None]:
    """每次实际请求单独让出名额。失败也需恢复后才能重试，取消则直接交给终态清理。"""

    slots = _current.get()
    if slots is None:
        # 独立客户端没有调度记录，仍由请求层限制供应商并发。
        yield
        return
    await slots.acquire(resume=False, provider_id=provider_id, provider_limit=provider_limit, emit=emit)
    try:
        yield
    except asyncio.CancelledError:
        raise
    except Exception:
        await slots.acquire(resume=True, provider_id=provider_id, provider_limit=provider_limit, emit=emit)
        raise
    else:
        await slots.acquire(resume=True, provider_id=provider_id, provider_limit=provider_limit, emit=emit)
