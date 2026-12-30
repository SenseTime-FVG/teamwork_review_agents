"""后台扫描循环、热加载和服务状态管理。"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from typing import Any

from .agent_capacity import AgentCapacity
from .config import ScheduledRuleConfig
from .executor import AgentExecutor, RunDeferredForUpdate
from .models import ScheduledRunContext
from .curl_runtime import CurlRuntimeManager
from .history_retention import prune_history
from .repository_activity import RepositoryActivity
from .repository_migration import has_pending_repository_migration
from .config_manager import ConfigManager
from .orchestrator import CycleSummary, Orchestrator
from .preflight_log_worker import PreflightLogWorker
from .scheduler import next_scheduled_at, schedule_signature, schedule_summary
from .workspace_cleanup import WorkspaceCleanupManager


LOGGER = logging.getLogger(__name__)
WORKER_LABELS = {"scanner": "仓库扫描", "dispatcher": "Agent 调度", "scheduler": "定时调度", "ci_logs": "CI 日志附件"}
RETRY_INITIAL_SECONDS = 5.0
RETRY_MAX_SECONDS = 60.0


class BackgroundRuntime:
    """在 FastAPI 生命周期内持续运行扫描和 Agent 调度。"""

    def __init__(self, manager: ConfigManager) -> None:
        self.manager = manager
        self.curl_runtime = CurlRuntimeManager(lambda: manager.config)
        self.store = manager.store
        self.store.recover_interrupted_work()
        self.workspace_cleanup = WorkspaceCleanupManager(lambda: manager.config, self.store)
        self.preflight_logs = PreflightLogWorker(lambda: manager.config, self.store)
        self.draining = False
        self.update_handoff = False
        self.restarting = False
        self.backend_update: dict[str, Any] = {"state": "idle"}
        self._resume_deferred = True
        self.workspace_cleanup.maintenance_check = lambda: self.repository_migrating or self.draining
        self._stop_event = asyncio.Event()
        self._scan_wake_event = asyncio.Event()
        self._dispatch_event = asyncio.Event()
        # 长任务跨越多轮扫描时，扫描与调度共用一个清理入口。
        self._event_cleanup_lock = asyncio.Lock()
        # 日志分块数量远多于运行行数。仅在首次检查、调整期限或距上次满一小时后遍历。
        self._last_log_cleanup: tuple[int, float] | None = None
        # 不同配置快照共享仓库扫描进度，唤醒时仍只有一个调度循环。
        self._scan_barriers: dict[tuple[str, str], asyncio.Event] = {}
        # 所有热加载实例共享首次扫描进度，防止更新恢复时旧审核抢在新快照之前启动。
        self._startup_scans: set[str] = set()
        self._schedule_wake_event = asyncio.Event()
        self._scan_task: asyncio.Task[None] | None = None
        self._dispatch_task: asyncio.Task[None] | None = None
        self._schedule_task: asyncio.Task[None] | None = None
        self._log_upload_task: asyncio.Task[None] | None = None
        self._worker_failures: dict[str, dict[str, Any]] = {}
        self.status_error: str | None = None
        self._status_read_error: str | None = None
        self._scheduled_occurrence_tasks: set[asyncio.Task[None]] = set()
        self._schedule_deadlines: dict[str, tuple[str, float]] = {}
        self.activity = RepositoryActivity()
        self.capacity = AgentCapacity(lambda: self.manager.config.runtime)
        self._capacity_task: asyncio.Task[None] | None = None
        self._orchestrator = self._new_orchestrator()
        # 扫描和分发可以同时使用同一实例，扫描结束不能移除仍在执行的旧配置实例。
        self._scanning_orchestrator: Orchestrator | None = None
        self._active_orchestrators: set[Orchestrator] = set()
        self._revision = manager.config.revision
        self.repository_migrating = False
        self.paused = False
        self.running_cycle = False
        self.dispatching_events = False
        self.last_started_at: float | None = None
        self.last_finished_at: float | None = None
        self.last_summary: dict[str, Any] | None = None
        self.last_error: str | None = None
        self.last_dispatch_started_at: float | None = None
        self.last_dispatch_finished_at: float | None = None
        self.last_dispatch_summary: dict[str, Any] | None = None
        self.last_dispatch_error: str | None = None
        self.last_schedule_started_at: float | None = None
        self.last_schedule_finished_at: float | None = None
        self.last_schedule_summary: dict[str, Any] | None = None
        self.last_schedule_error: str | None = None

    def _new_orchestrator(self) -> Orchestrator:
        """不同配置快照、定时周期共用服务的分发开关。"""

        return Orchestrator(
            self.manager.config, recover_interrupted=False, update_pending=lambda: self.draining,
            scan_barriers=self._scan_barriers, notify_events=self.dispatch_events_now,
            startup_scans=self._startup_scans,
            activity=self.activity, current_orchestrator=lambda: self._orchestrator, capacity=self.capacity,
        )

    def set_draining(self, value: bool) -> None:
        """暂停领取与用户的暂停扫描相互独立，撤销更新后唤醒待办。"""

        if self.draining == value:
            return
        self.draining = value
        if not value:
            self.restarting = False
            self._resume_deferred = True
            self._dispatch_event.set()
            self.notify_config_changed()

    def pending_operations(self, active_runs: int = 0) -> int:
        """活动批次还需写入终态，不能仅凭模型退出就重启。"""

        # 调度批次和内部 Agent 可能重叠，扫描、仓库维护等独立操作另计。
        batches = int(self.dispatching_events) + sum(
            not task.done() for task in self._scheduled_occurrence_tasks
        )
        return max(active_runs, batches) + sum((
            self.running_cycle, self.repository_migrating, self.workspace_cleanup.running,
            self.preflight_logs.running, self.curl_runtime.snapshot()["status"] == "preparing",
        ))

    def save_update_state(self) -> None:
        """保留用户的暂停选择和定时周期到期点，避免长任务等待期间漏掉周期。"""

        self.store.set_service_state("backend_update", {
            "paused": self.paused, "deadlines": self._schedule_deadlines,
        })

    def restore_update_state(self) -> None:
        """仅自动交接读取上一个实例的计划，手动启动仍使用原有语义。"""

        state = self.store.get_service_state("backend_update") or {}
        self.paused = bool(state.get("paused"))
        self._schedule_deadlines = {
            name: (signature, deadline)
            for name, (signature, deadline) in state.get("deadlines", {}).items()
        }
        self._dispatch_event.set()

    async def start(self) -> None:
        """启动扫描、Agent 调度与独立维护循环。"""

        if self._scan_task is None and not self.paused:
            self._startup_scans.update(repo.id for repo in self.manager.config.repositories if repo.enabled)
        self.curl_runtime.start()
        self.workspace_cleanup.start()
        if self._capacity_task is None or self._capacity_task.done():
            self._capacity_task = asyncio.create_task(
                self.capacity.monitor(self._stop_event), name="teamwork-host-sampler",
            )
        if self._scan_task is None or self._scan_task.done():
            self._scan_task = asyncio.create_task(
                self._supervise_loop("scanner", self._scan_loop),
                name="teamwork-background-scanner",
            )
        if self._dispatch_task is None or self._dispatch_task.done():
            self._dispatch_task = asyncio.create_task(
                self._supervise_loop("dispatcher", self._dispatch_loop),
                name="teamwork-background-dispatcher",
            )
        if self._schedule_task is None or self._schedule_task.done():
            self._schedule_task = asyncio.create_task(
                self._supervise_loop("scheduler", self._schedule_loop),
                name="teamwork-background-scheduler",
            )
        if self._log_upload_task is None or self._log_upload_task.done():
            self._log_upload_task = asyncio.create_task(
                self._supervise_loop("ci_logs", self._log_upload_loop),
                name="teamwork-ci-log-uploads",
            )

    async def stop(self) -> None:
        """停止新工作、取消活动 Agent，并等待全部子进程安全收尾。"""

        self._stop_event.set()
        await self.workspace_cleanup.close()
        await self.curl_runtime.close()
        self._scan_wake_event.set()
        self._dispatch_event.set()
        self._schedule_wake_event.set()
        orchestrators = {
            self._orchestrator,
            *self._active_orchestrators,
        }
        if self._scanning_orchestrator is not None:
            orchestrators.add(self._scanning_orchestrator)
        # 自动交接已经等到在途工作完成，不能把保留的排队运行标记为取消。
        if orchestrators and not self.update_handoff:
            await asyncio.gather(
                *(orchestrator.request_shutdown() for orchestrator in orchestrators)
            )
        tasks = tuple(
            task
            for task in (self._scan_task, self._dispatch_task, self._schedule_task, self._log_upload_task, self._capacity_task)
            if task is not None
        )
        tasks = (*tasks, *tuple(self._scheduled_occurrence_tasks))
        if tasks:
            # 已异常退出的任务不能阻断其余任务与子进程的关闭。
            await asyncio.gather(*tasks, return_exceptions=True)
        self._scan_task = None
        self._dispatch_task = None
        self._schedule_task = None
        self._log_upload_task = None
        self._capacity_task = None
        self._scheduled_occurrence_tasks.clear()
        # 原地 exec 不会执行临时目录析构，必须等所有工作线程结束后显式回收。
        for orchestrator in orchestrators:
            executor = getattr(orchestrator, "executor", None)
            if isinstance(executor, AgentExecutor):
                await asyncio.to_thread(executor.clear_git_caches)

    def _failure_message(self, exc: BaseException) -> str:
        """保留异常类型及 SQLite 诊断，剩余空间仅代表记录异常时的状态。"""

        message = f"{type(exc).__name__}: {exc}"
        code = getattr(exc, "sqlite_errorcode", None)
        if code is not None:
            directory = self.store.path.parent
            details = [
                f"SQLite {getattr(exc, 'sqlite_errorname', 'UNKNOWN')}（{code}）",
                f"数据库目录：{directory}",
                f"目录存在：{directory.is_dir()}",
            ]
            try:
                details.append(f"记录时剩余空间：{shutil.disk_usage(directory).free / 1024**3:.2f} GiB")
            except OSError:
                details.append("记录时无法读取剩余空间")
            message += "；" + "；".join(details)
        return message

    def _record_worker_failure(self, worker: str, exc: BaseException, retry_at: float | None) -> None:
        """先在内存记录故障，数据库不可用时页面和日志仍能看到错误。"""

        previous = self._worker_failures.get(worker, {})
        message = self._failure_message(exc)
        self._worker_failures[worker] = {
            "error": message,
            "failed_at": time.time(),
            "retry_at": retry_at,
            "consecutive_failures": previous.get("consecutive_failures", 0) + 1,
        }
        if worker == "scanner":
            self.running_cycle = False
            self.last_error = message
        elif worker == "dispatcher":
            self.dispatching_events = False
            self.last_dispatch_error = message
        elif worker == "scheduler":
            self.last_schedule_error = message
        LOGGER.error("%s后台任务异常：%s", WORKER_LABELS[worker], message, exc_info=exc)

    async def _supervise_loop(self, worker: str, run: Callable[[], Awaitable[None]]) -> None:
        """监督长期循环，以有上限的退避恢复异常退出，停止请求不触发重启。"""

        while not self._stop_event.is_set():
            if worker in self._worker_failures:
                self._worker_failures[worker]["retry_at"] = None
            try:
                await run()
                if self._stop_event.is_set():
                    return
                raise RuntimeError("后台循环意外退出")
            except asyncio.CancelledError as exc:
                if not self._stop_event.is_set():
                    self._record_worker_failure(worker, exc, None)
                raise
            except Exception as exc:
                failures = self._worker_failures.get(worker, {}).get("consecutive_failures", 0)
                delay = min(RETRY_MAX_SECONDS, RETRY_INITIAL_SECONDS * 2 ** min(failures, 8))
                self._record_worker_failure(worker, exc, time.time() + delay)
                if worker == "dispatcher":
                    # 已领取事件仍由持久化幂等与重试次数约束，恢复时重新检查队列。
                    self._dispatch_event.set()
                self._persist_status_safely()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except TimeoutError:
                    pass

    def _background_task_status(self) -> dict[str, dict[str, Any]]:
        """将实际任务存活状态与最近故障一起交给 Dashboard。"""

        result = {}
        for worker, task in (
            ("scanner", self._scan_task),
            ("dispatcher", self._dispatch_task),
            ("scheduler", self._schedule_task),
            ("ci_logs", self._log_upload_task),
        ):
            failure = dict(self._worker_failures.get(worker, {}))
            state = "not_started" if task is None else "running"
            if task is not None and task.done():
                state = "stopped"
                if not failure.get("error"):
                    exc = None if task.cancelled() else task.exception()
                    failure["error"] = str(exc) if exc else "后台任务已停止"
            elif failure:
                state = "retrying" if failure.get("retry_at") is not None else "recovering"
            result[worker] = {"state": state, **failure}
        return result

    def _clear_worker_failure(self, worker: str) -> None:
        """只有实际工作恢复成功才清除故障，保留独立定时周期的执行错误。"""

        failure = self._worker_failures.pop(worker, None)
        if worker == "scheduler" and failure and self.last_schedule_error == failure["error"]:
            self.last_schedule_error = None

    def notify_config_changed(self) -> None:
        """唤醒后台，让下一周期应用最新配置。"""

        self._scan_wake_event.set()
        self._schedule_wake_event.set()
        self.workspace_cleanup.notify_config_changed()

    def scan_now(self) -> None:
        """请求尽快执行一次扫描，不与正在运行的周期重叠。"""

        self._scan_wake_event.set()

    @contextmanager
    def repository_maintenance(self, repository_id: str, new_id: str):
        """只封闭迁移涉及的仓库，配置发布和全局存储清理仍然互斥。"""

        if self.repository_migrating:
            raise ValueError("另一项仓库迁移尚未完成，请稍后重试")
        if self.activity.blocked:
            raise ValueError("后台正在重新加载迁移后的仓库配置，请稍后重试")
        if self.workspace_cleanup.running:
            raise ValueError("后台正在进行全局工作区清理或存储统计，请在完成后重试")
        targets = tuple(dict.fromkeys((repository_id, new_id)))
        for target in targets:
            # 有扫描记录时按仓库判断，调度尚未确定扫描范围时保守保护。
            if any(repo == target for repo, _ in self._scan_barriers) or (
                self.running_cycle and self._scanning_orchestrator is None and not self._scan_barriers
            ):
                raise ValueError(f"后台正在扫描仓库 {target}，请在本轮扫描完成后重试")
            if self.preflight_logs.busy(target):
                raise ValueError(f"仓库 {target} 正在发布 CI 日志，请在完成后重试")
            reason = self.activity.conflict(target)
            if reason:
                raise ValueError(f"仓库 {target} 正在{reason}，请在完成后重试")
        self.repository_migrating = True
        self.activity.blocked.update(targets)
        revision = self.manager.config.revision
        try:
            yield
        finally:
            if has_pending_repository_migration(self.manager.path):
                self.last_error = "仓库迁移尚未恢复，已暂停相关仓库，请重启服务完成恢复"
            else:
                # 先发布新编排器，再允许领取新事件。切换前排队的扫描会自行跳过旧快照。
                self.repository_migrating = False
                if self.manager.config.revision != revision:
                    self.activity.generation += 1
                    for target in targets:
                        self.activity.changed[target] = self.activity.generation
                self._reload_config()

    def dispatch_events_now(self) -> None:
        """请求尽快只处理待处理事件，不额外访问 Provider。"""

        self._dispatch_event.set()

    def pause(self) -> None:
        """暂停新扫描，不中断正在运行的 Agent。"""

        self.paused = True
        if self._startup_scans:
            self._startup_scans.clear()
            self._dispatch_event.set()
        self._schedule_deadlines.clear()
        self._schedule_wake_event.set()
        self._persist_status()

    def resume(self) -> None:
        """恢复扫描并立即唤醒后台。"""

        self.paused = False
        self._scan_wake_event.set()
        self._schedule_wake_event.set()
        self._persist_status()

    def _reload_config(self) -> None:
        """应用手工编辑或 UI 保存后的新配置。"""

        # 迁移线程持有配置写锁，事件循环继续使用已发布的配置，避免阻塞其他仓库。
        if self.repository_migrating:
            return
        self.manager.reload_if_changed()
        config = self.manager.config
        if config.revision != self._revision:
            self.curl_runtime.start()
            self._orchestrator = self._new_orchestrator()
            self._revision = config.revision
            self.workspace_cleanup.notify_config_changed()
        if self.activity.blocked:
            # 如首次加载暂时失败，后台下次成功加载后再开放仓库，避免用旧地址领任务。
            self.activity.blocked.clear()
            self.notify_config_changed()
            self._dispatch_event.set()

    def _persist_status(self) -> None:
        """保存可在重启后查看的最近服务状态。"""

        self.store.set_service_state(
            "runtime",
            {
                "paused": self.paused,
                "running_cycle": self.running_cycle,
                "dispatching_events": self.dispatching_events,
                "config_revision": self._revision,
                "config_error": self.manager.last_error,
                "last_started_at": self.last_started_at,
                "last_finished_at": self.last_finished_at,
                "last_summary": self.last_summary,
                "last_error": self.last_error,
                "last_dispatch_started_at": self.last_dispatch_started_at,
                "last_dispatch_finished_at": self.last_dispatch_finished_at,
                "last_dispatch_summary": self.last_dispatch_summary,
                "last_dispatch_error": self.last_dispatch_error,
                "last_schedule_started_at": self.last_schedule_started_at,
                "last_schedule_finished_at": self.last_schedule_finished_at,
                "last_schedule_summary": self.last_schedule_summary,
                "last_schedule_error": self.last_schedule_error,
                "status_error": self.status_error,
                "background_tasks": self._background_task_status(),
            },
        )

    def _persist_status_safely(self) -> None:
        """收尾和监督路径不能因保存状态失败再次退出或覆盖原始异常。"""

        try:
            self._persist_status()
        except Exception as exc:
            message = self._failure_message(exc)
            if message != self.status_error:
                LOGGER.error("后台状态保存失败：%s", message, exc_info=exc)
            self.status_error = message
        else:
            self.status_error = None

    async def snapshot(self, repository_id: str | None = None) -> dict[str, Any]:
        """组合全局服务状态与可选仓库范围的统计，筛选不改变调度范围。"""

        stats = {"runs": {}, "events": {}, "change_requests": {}}
        capacity = None
        repository_scan = None
        read_error = None
        try:
            stats = await asyncio.to_thread(self.store.dashboard_stats, repository_id)
            # 上限和占用均按全局口径返回，不把当前仓库的运行数误当作整机使用量。
            # 只读最近一次主机采样，状态刷新不触发采样或改变准入策略。
            if self.capacity.sampled is not None:
                counts = await asyncio.to_thread(self.store.scheduler_counts)
                capacity = {**self.capacity.snapshot(), **counts}
            if repository_id:
                repository_scan = await asyncio.to_thread(
                    self.store.get_service_state,
                    Orchestrator._scan_state_key(repository_id),
                )
        except Exception as exc:
            # 健康信息来自内存；数据库损坏时也应返回告警，而非只返回 HTTP 500。
            read_error = self._failure_message(exc)
            if read_error != self._status_read_error:
                LOGGER.error("概览统计读取失败：%s", read_error, exc_info=exc)
        self._status_read_error = read_error
        background_tasks = self._background_task_status()
        return {
            "repository_id": repository_id or None,
            "repository_last_scan_completed_at": (repository_scan or {}).get("completed_at"),
            "paused": self.paused,
            "running_cycle": self.running_cycle and background_tasks["scanner"]["state"] != "stopped",
            "dispatching_events": self.dispatching_events and background_tasks["dispatcher"]["state"] != "stopped",
            "config_revision": self._revision,
            "config_error": self.manager.last_error,
            "last_started_at": self.last_started_at,
            "last_finished_at": self.last_finished_at,
            "last_summary": self.last_summary,
            "last_error": self.last_error,
            "last_dispatch_started_at": self.last_dispatch_started_at,
            "last_dispatch_finished_at": self.last_dispatch_finished_at,
            "last_dispatch_summary": self.last_dispatch_summary,
            "last_dispatch_error": self.last_dispatch_error,
            "last_schedule_started_at": self.last_schedule_started_at,
            "last_schedule_finished_at": self.last_schedule_finished_at,
            "last_schedule_summary": self.last_schedule_summary,
            "last_schedule_error": self.last_schedule_error,
            "status_error": self.status_error or read_error,
            "backend_update": self.backend_update,
            "stats_available": read_error is None,
            "agent_capacity": capacity,
            "background_tasks": background_tasks,
            "scheduled_rules": [
                {
                    "name": rule.name,
                    "enabled": rule.enabled,
                    "summary": schedule_summary(rule),
                    "timezone": rule.schedule.timezone,
                    "next_scheduled_at": (
                        self._schedule_deadlines.get(rule.name, ("", None))[1]
                        if rule.enabled
                        else None
                    ),
                }
                for rule in self.manager.config.scheduled_rules
            ],
            "stats": stats,
        }

    async def _run_scan_cycle(self) -> None:
        """执行一次扫描并持久化事件，不等待 Agent 执行。"""

        if self.draining:
            return
        self.running_cycle = True
        self.last_started_at = time.time()
        try:
            self._persist_status()
            # 调度会持续接收新任务，不能一直等到队列清空才回收历史事件。
            if self.dispatching_events and not self._event_cleanup_lock.locked():
                try:
                    await self._prune_events()
                except Exception as exc:
                    LOGGER.warning("事件清理暂未完成，本轮继续扫描：%s", self._failure_message(exc))
            summary = CycleSummary()
            orchestrator = self._orchestrator
            self._scanning_orchestrator = orchestrator
            try:
                await orchestrator.scan(summary)
            finally:
                self._scanning_orchestrator = None
            self.last_summary = summary.to_dict()
            # 仓库失败随本轮摘要展示。只有后台自身的故障才让扫描循环保持异常状态。
            warnings = set(summary.repository_failures.values())
            self.last_error = "; ".join(error for error in summary.errors if error not in warnings) or None
            if not self.last_error:
                self._clear_worker_failure("scanner")
        except Exception as exc:
            self.last_error = self._failure_message(exc)
            self.last_summary = None
            raise
        finally:
            # 仓库被移除、扫描初始化异常等情况也要放开入口，不能把队列永久挂起。
            self._startup_scans.clear()
            self.running_cycle = False
            self.last_finished_at = time.time()
            self._persist_status_safely()
            # 即使单个仓库失败，其他仓库本轮已产生的事件仍需及时调度。
            self._dispatch_event.set()

    async def _run_dispatch_cycle(self) -> None:
        """独立领取并执行持久化事件，不占用扫描循环。"""

        await self.curl_runtime.wait()
        if self._stop_event.is_set():
            return
        if self.draining:
            return
        self.dispatching_events = True
        self.last_dispatch_started_at = time.time()
        try:
            self._persist_status()
            summary = CycleSummary()
            orchestrator = self._orchestrator
            self._active_orchestrators.add(orchestrator)
            try:
                await orchestrator.process_events(summary)
            finally:
                self._active_orchestrators.discard(orchestrator)
            # 清理也是本轮调度的一部分，防止自动更新在清理中途启动。
            await self._prune_events()
            self.last_dispatch_summary = summary.to_dict()
            self.last_dispatch_error = "; ".join(summary.errors) if summary.errors else None
        except Exception as exc:
            self.last_dispatch_error = self._failure_message(exc)
            self.last_dispatch_summary = None
            raise
        finally:
            self.dispatching_events = False
            self.last_dispatch_finished_at = time.time()
            self._persist_status_safely()
        if not self.last_dispatch_error:
            self._clear_worker_failure("dispatcher")

    async def _prune_events(self) -> None:
        """串行读取最新配置并清理事件，日志期限仍由调度单独处理。"""

        async with self._event_cleanup_lock:
            config = self.manager.config
            days = config.web.log_retention_days
            last = self._last_log_cleanup
            include_logs = last is None or last[0] != days or time.monotonic() - last[1] >= 3600
            removed, ci, agents = await asyncio.to_thread(
                prune_history, self.store, config, time.time(), include_logs=include_logs,
            )
            if ci or agents:
                LOGGER.info("本轮已清理 %d 条 CI 和 %d 条 Agent 运行记录", ci, agents)
            if include_logs:
                self._last_log_cleanup = (days, time.monotonic())
        if removed:
            LOGGER.info("本轮已清理 %d 条到期或超出总数上限的终态事件", removed)

    async def _log_upload_loop(self) -> None:
        """附件在独立循环发布，故障由同一监督机制显示到 Dashboard。"""

        await self.preflight_logs.run(
            self._stop_event, lambda: self.draining,
            lambda: self._clear_worker_failure("ci_logs"), blocked=self.activity.blocked,
        )

    async def _scan_loop(self) -> None:
        """按固定间隔扫描 Provider，不等待事件执行循环。"""

        next_scan_at = 0.0
        while not self._stop_event.is_set():
            self._reload_config()
            if self._stop_event.is_set():
                break
            if self.paused or self.draining:
                self._persist_status()
                try:
                    await asyncio.wait_for(
                        self._scan_wake_event.wait(),
                        timeout=self.manager.config.web.config_poll_seconds,
                    )
                except TimeoutError:
                    pass
                self._scan_wake_event.clear()
                continue
            now = time.monotonic()
            if now < next_scan_at:
                timeout = min(
                    self.manager.config.web.config_poll_seconds,
                    max(0.0, next_scan_at - now),
                )
                try:
                    await asyncio.wait_for(
                        self._scan_wake_event.wait(),
                        timeout=timeout,
                    )
                except TimeoutError:
                    pass
                if self._scan_wake_event.is_set():
                    # 配置保存和手动扫描都要求尽快执行下一周期。
                    next_scan_at = 0.0
                self._scan_wake_event.clear()
                continue
            await self._run_scan_cycle()
            next_scan_at = time.monotonic() + self.manager.config.scanner.interval_seconds

    async def _dispatch_loop(self) -> None:
        """收到持久化事件通知后串行执行调度批次。"""

        while not self._stop_event.is_set():
            # 没有新平台事件时也按持久化时间唤醒磁盘等待，重启后无需重新触发。
            disk_delay = await asyncio.to_thread(self.store.disk_wait_delay)
            try:
                await asyncio.wait_for(self._dispatch_event.wait(), timeout=disk_delay)
            except TimeoutError:
                pass
            self._dispatch_event.clear()
            if self._stop_event.is_set():
                break
            await self._run_dispatch_cycle()

    async def _run_scheduled_occurrence(
        self,
        orchestrator: Orchestrator,
        rule: ScheduledRuleConfig,
        scheduled_at: float,
        signature: str,
    ) -> None:
        """执行一个已到期周期，不阻塞后续周期的创建。"""

        await self.curl_runtime.wait()
        if self._stop_event.is_set():
            await orchestrator.request_shutdown()
            return
        self.last_schedule_started_at = time.time()
        self._active_orchestrators.add(orchestrator)
        try:
            self._persist_status()
            summary = await orchestrator.run_scheduled_rule(
                rule,
                scheduled_at=scheduled_at,
                schedule_signature=signature,
            )
            self.last_schedule_summary = summary.to_dict()
            self.last_schedule_error = "; ".join(summary.errors) if summary.errors else None
        except Exception as exc:
            self.last_schedule_error = self._failure_message(exc)
            self.last_schedule_summary = None
            LOGGER.error("定时周期执行失败：%s", self.last_schedule_error, exc_info=exc)
        finally:
            self._active_orchestrators.discard(orchestrator)
            self.last_schedule_finished_at = time.time()
            self._persist_status_safely()

    def _track_scheduled_occurrence(self, task: asyncio.Task[None]) -> None:
        """保存并自动清理仍在执行的定时周期任务引用。"""

        self._scheduled_occurrence_tasks.add(task)
        task.add_done_callback(self._scheduled_occurrence_tasks.discard)

    async def _resume_schedule(self, row: dict[str, str]) -> None:
        """只接续本次更新移交的定时根运行，不重复触发已完成的同周期任务。"""

        orchestrator = self._new_orchestrator()
        self._active_orchestrators.add(orchestrator)
        try:
            context = ScheduledRunContext.model_validate_json(row["trigger_context"])
            rule = next((item for item in orchestrator.config.scheduled_rules if item.name == context.rule_name), None)
            repository = orchestrator.config.repository_map().get(context.repository_id)
            if (
                not rule or not rule.enabled or row["agent_name"] not in rule.agents
                or not repository or not repository.enabled
                or (rule.repositories and context.repository_id not in rule.repositories)
            ):
                await asyncio.to_thread(self.store.request_cancel_run, row["run_id"])
                return
            await self.curl_runtime.wait()
            if self._stop_event.is_set():
                return
            await orchestrator.executor.execute(
                agent_name=row["agent_name"], schedule=context, rule_name=rule.name,
                inherit_workspace=rule.inherit_workspace, idempotency_key=row["idempotency_key"],
            )
        except RunDeferredForUpdate:
            # 刚恢复时又有下一次更新，由下一版继续接手。
            pass
        except Exception as exc:
            self.last_schedule_error = self._failure_message(exc)
        finally:
            self._active_orchestrators.discard(orchestrator)

    async def _schedule_loop(self) -> None:
        """计算固定间隔与 Cron 到期点，并为每个周期独立创建任务。"""

        while not self._stop_event.is_set():
            self._reload_config()
            if self._stop_event.is_set():
                break
            if self._resume_deferred and not self.draining and not self.repository_migrating:
                # 已领取的定时运行与手动事件一样，即使暂停扫描仍需接续。
                for row in self.store.deferred_schedules():
                    task = asyncio.create_task(self._resume_schedule(row))
                    self._track_scheduled_occurrence(task)
                    self.activity.track_schedule(task, [row["repository_id"]])
                self._resume_deferred = False
            if self.paused or self.draining:
                if self.paused:
                    self._schedule_deadlines.clear()
                try:
                    await asyncio.wait_for(
                        self._schedule_wake_event.wait(),
                        timeout=self.manager.config.web.config_poll_seconds,
                    )
                except TimeoutError:
                    pass
                self._schedule_wake_event.clear()
                continue

            rules = {
                rule.name: rule
                for rule in self.manager.config.scheduled_rules
                if rule.enabled
            }
            now = time.time()
            for name in tuple(self._schedule_deadlines):
                if name not in rules:
                    self._schedule_deadlines.pop(name, None)
            for name, rule in rules.items():
                signature = schedule_signature(rule)
                current = self._schedule_deadlines.get(name)
                if current is None or current[0] != signature:
                    self._schedule_deadlines[name] = (
                        signature,
                        next_scheduled_at(rule, now),
                    )

            deadlines = []
            for name, rule in rules.items():
                # 受影响周期保留原截止时间，其他仓库的独立定时规则照常创建。
                scope = rule.repositories or [repo.id for repo in self.manager.config.repositories if repo.enabled]
                if self.activity.blocked.intersection(scope):
                    continue
                signature, deadline = self._schedule_deadlines[name]
                while deadline <= now and not self._stop_event.is_set():
                    # 每个周期持有独立编排器与配置快照，避免上一周期或热加载
                    # 改变下一周期的执行上下文；并发额度和写锁仍由 SQLite 统一约束。
                    orchestrator = self._new_orchestrator()
                    task = asyncio.create_task(
                        self._run_scheduled_occurrence(
                            orchestrator,
                            rule,
                            deadline,
                            signature,
                        ),
                        name=f"scheduled-occurrence-{name}",
                    )
                    self.activity.track_schedule(task, scope)
                    self._track_scheduled_occurrence(task)
                    deadline = next_scheduled_at(rule, deadline)
                    self._schedule_deadlines[name] = (signature, deadline)

                deadlines.append(deadline)
            self._clear_worker_failure("scheduler")
            timeout = self.manager.config.web.config_poll_seconds
            if deadlines:
                timeout = min(timeout, max(0.05, min(deadlines) - time.time()))
            try:
                await asyncio.wait_for(
                    self._schedule_wake_event.wait(),
                    timeout=timeout,
                )
            except TimeoutError:
                pass
            self._schedule_wake_event.clear()
