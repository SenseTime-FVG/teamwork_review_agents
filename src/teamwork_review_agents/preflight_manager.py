"""仓库默认分支手动 CI 的后台调度、取消与实时日志。"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from .config import AppConfig, RepositoryConfig
from .config_manager import ConfigManager
from .disk_space import is_disk_full_error
from .environment import resolve_provider_token, resolve_repository_process_environment
from .filesystem import temporary_directory
from .git_auth import GitCredentialContext
from .locks import LockCancelledError, ResourceLease
from .dependency_cache import RepositoryCacheUsage
from .models import PreflightResult
from .preflight import (
    PreflightStepUpdate,
    build_preflight_environment,
    run_ci_pipeline,
    settle_preflight_run,
)
from .preflight_cache import (
    build_repository_cache_environment,
    repository_cache_root,
)
from .workspace import (
    GitProgressEvent,
    WorkspaceCancelled,
    repository_git_lock_key,
    temporary_default_branch_worktree,
)


class ManualPreflightManager:
    """管理不绑定 MR / PR、不会触发 Agent 的仓库手动 CI。"""

    def has_active_operations(self, repository_id: str | None = None) -> bool:
        """迁移前确认手动 CI 及其清理流程已经结束。"""

        return any(
            not task.done() for run_id, task in self._tasks.items()
            if repository_id is None or self._repositories[run_id] == repository_id
        )

    def __init__(self, config_manager: ConfigManager) -> None:
        self.config_manager = config_manager
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # 手动 CI 落库后还需要释放工作区，直到任务退出才允许迁移。
        self._repositories: dict[str, str] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._lock = asyncio.Lock()

    async def _append_log(
        self,
        run_id: str,
        payload: str | dict[str, object],
        *,
        stream: str = "system",
        event_type: str = "message",
    ) -> None:
        """持久化手动 CI 日志，避免观察链路故障改变检查结果。"""

        try:
            await asyncio.to_thread(
                self.config_manager.store.append_preflight_log,
                run_id,
                stream=stream,
                event_type=event_type,
                payload=payload,
            )
        except Exception:
            pass

    async def start(self, repository_id: str) -> dict[str, object]:
        """创建手动 CI 记录并立即返回，实际运行由后台任务推进。"""

        config = self.config_manager.config
        repository = config.repository_map().get(repository_id)
        if repository is None:
            raise LookupError("仓库配置不存在")
        if not repository.enabled:
            raise ValueError("仓库未启用，不能执行手动 CI")
        if not repository.preflight.enabled or not repository.preflight.steps:
            raise ValueError("仓库未启用 Preflight 或没有配置 CI 步骤")
        async with self._lock:
            await asyncio.to_thread(self.config_manager.store.recover_deferred_preflights)
            active = await asyncio.to_thread(
                self.config_manager.store.list_preflight_runs,
                None,
                status="running",
                repository_id=repository_id,
            )
            if any(run.get("trigger_source") == "manual" for run in active):
                raise ValueError("该仓库已有手动 CI 正在运行")
            run_id = str(uuid.uuid4())
            started_at = await asyncio.to_thread(
                self.config_manager.store.create_manual_preflight_run,
                run_id=run_id,
                repository_id=repository_id,
                config_revision=config.revision,
            )
            cancel_event = asyncio.Event()
            self._cancel_events[run_id] = cancel_event
            task = asyncio.create_task(
                self._run(run_id, config, repository, cancel_event, started_at),
                name=f"manual-preflight-{repository_id}-{run_id}",
            )
            self._repositories[run_id] = repository_id
            self._tasks[run_id] = task
            task.add_done_callback(lambda _: self._forget(run_id))
        return {
            "accepted": True,
            "run_id": run_id,
            "repository_id": repository_id,
            "reason": "手动 CI 已启动，将执行远端默认分支最新提交",
        }

    def _forget(self, run_id: str) -> None:
        """运行结束后移除内存句柄，历史记录仍保留在数据库。"""

        self._repositories.pop(run_id, None)
        self._tasks.pop(run_id, None)
        self._cancel_events.pop(run_id, None)

    async def cancel(self, run_id: str) -> bool:
        """请求取消一条仍在运行的手动 CI。"""

        event = self._cancel_events.get(run_id)
        try:
            accepted = await asyncio.to_thread(self.config_manager.store.request_cancel_preflight, run_id)
        except Exception as exc:
            # 满盘无法写入取消标记时，仍可停止本实例持有的任务。
            if event is None or not is_disk_full_error(exc):
                raise
            event.set()
            return True
        if not accepted:
            return False
        if event is not None:
            event.set()
        await self._append_log(
            run_id,
            "管理员已请求取消手动 CI\n",
            event_type="cancel_requested",
        )
        return True

    async def _run(
        self,
        run_id: str,
        config: AppConfig,
        repository: RepositoryConfig,
        cancel_event: asyncio.Event,
        started_at: float,
    ) -> None:
        """取得仓库锁，准备默认分支 worktree，并不限时执行配置步骤。"""

        repository_id = repository.id
        provider = config.providers[repository.provider]
        store = self.config_manager.store
        result = PreflightResult(
            run_id=run_id,
            repository_id=repository_id,
            number=None,
            head_sha="",
            status="error",
            error="手动 CI 未正常开始",
        )
        started = time.monotonic()
        performance: dict[str, Any] = {"queue_only_seconds": 0.0}
        manager = None
        checkout: Path | None = None
        git_credentials = GitCredentialContext(
            resolve_provider_token(config, provider, repository),
            provider_kind=provider.kind,
        ).start()
        repository_process_environment = resolve_repository_process_environment(
            config,
            repository,
            run_id,
        )
        ci_git_environment = (
            {
                provider.token_env: git_credentials.token,
                **git_credentials.environment,
            }
            if provider.token_env in repository_process_environment.process_values
            else None
        )
        try:
            await asyncio.to_thread(
                store.initialize_preflight_steps,
                run_id,
                (
                    {
                        "name": step.name,
                        "command": list(step.command),
                        # 手动预热模式忽略步骤限时，因此详情中显示为不限时。
                        "timeout_seconds": None,
                    }
                    for step in [*repository.preflight.prepare_steps, *repository.preflight.steps]
                ),
            )
            await asyncio.to_thread(store.set_preflight_phase, run_id, "waiting_lock")
            await self._append_log(run_id, "正在等待仓库 Git 资源锁\n")
            lease = ResourceLease(
                store,
                [repository_git_lock_key(repository)],
                f"manual-preflight:{repository_id}:{run_id}",
                ttl_seconds=config.runtime.lock_ttl_seconds,
                timeout_seconds=config.runtime.lock_timeout_seconds,
                cancel_check=cancel_event.is_set,
            )
            async with lease, RepositoryCacheUsage(
                repository_cache_root(config, repository) if repository.preflight.cache_enabled else None,
                timeout_seconds=config.runtime.lock_timeout_seconds, cancel_check=cancel_event.is_set,
            ):
                await asyncio.to_thread(store.set_preflight_phase, run_id, "preparing")
                await self._append_log(run_id, "正在更新基础仓库并准备默认分支\n")

                def record_git_progress(event: GitProgressEvent) -> None:
                    """从工作线程记录脱敏 Git 阶段，禁止保存认证或命令输出。"""

                    with suppress(Exception):
                        store.append_preflight_log(
                            run_id,
                            stream="system",
                            event_type="git_progress",
                            payload=event.as_dict(),
                        )

                manager = temporary_default_branch_worktree(
                    provider,
                    repository,
                    timeout_seconds=config.runtime.git_timeout_seconds,
                    initialization_timeout_seconds=(
                        config.runtime.repository_initialization_timeout_seconds
                    ),
                    cancel_check=cancel_event.is_set,
                    progress_callback=record_git_progress,
                )
                checkout, branch, head_sha = await asyncio.to_thread(
                    manager.__enter__
                )
                await asyncio.to_thread(
                    store.set_preflight_phase,
                    run_id,
                    "preparing_cache",
                    branch=branch,
                    head_sha=head_sha,
                )
                await self._append_log(
                    run_id,
                    f"已检出默认分支 {branch}：{head_sha[:12]}\n",
                )
                cache_environment: dict[str, str] = {}
                cache_path: str | None = None
                if repository.preflight.cache_enabled:
                    cache_root = repository_cache_root(config, repository)
                    cache_environment = await asyncio.to_thread(
                        build_repository_cache_environment,
                        cache_root,
                    )
                    cache_path = str(cache_root.expanduser().resolve())
                    await self._append_log(
                        run_id,
                        f"正在使用仓库级依赖缓存：{cache_path}\n",
                    )
                await asyncio.to_thread(
                    store.set_preflight_phase,
                    run_id,
                    "running_steps",
                    cache_path=cache_path,
                )

                async def record_step(update: PreflightStepUpdate) -> bool | None:
                    """持久化每个配置步骤的实时状态。"""

                    return await asyncio.to_thread(
                        store.update_preflight_step,
                        run_id,
                        update.step_index,
                        status=update.status,
                        timeout_seconds=update.timeout_seconds,
                        exit_code=update.exit_code,
                        concurrency_limit=update.concurrency_limit,
                        performance=performance.copy() if update.status == "running" else None,
                        error=update.error,
                    )

                async def record_output(chunk: str) -> None:
                    """持久化当前步骤合并后的 stdout / stderr。"""

                    await self._append_log(
                        run_id,
                        chunk,
                        stream="stdout",
                        event_type="output",
                    )

                with temporary_directory(
                    prefix="teamwork-manual-preflight-home-"
                ) as home:
                    performance["setup_seconds"] = time.monotonic() - started
                    outcome = await run_ci_pipeline(
                        config, repository,
                        performance=performance,
                        # 手动预热每次创建独立的运行记录，执行次数固定从 1 开始。
                        publish_queue=lambda seconds, start: store.update_preflight_queue(run_id, 1, seconds, start),
                        publish_peak=lambda peak: store.update_preflight_peak(run_id, 1, peak),
                        secrets=(*repository_process_environment.secret_values, git_credentials.token),
                        cwd=checkout,
                        environment=build_preflight_environment(
                            home=home,
                            cache_environment=cache_environment,
                            git_environment=ci_git_environment,
                        ),
                        on_step_update=record_step,
                        on_output=record_output,
                        cancel_check=cancel_event.is_set,
                        unlimited=True,
                    )
                result = PreflightResult(
                    run_id=run_id,
                    repository_id=repository_id,
                    number=None,
                    head_sha=head_sha,
                    status=outcome.status,
                    failed_step=outcome.failed_step,
                    exit_code=outcome.exit_code,
                    output=outcome.output,
                    error=outcome.error,
                )
        except (WorkspaceCancelled, LockCancelledError):
            result = result.model_copy(
                update={"status": "cancelled", "error": "用户取消了手动 CI"}
            )
        except asyncio.CancelledError:
            cancel_event.set()
            result = result.model_copy(
                update={"status": "cancelled", "error": "服务停止，手动 CI 已取消"}
            )
        except Exception as exc:
            result = result.model_copy(update={"status": "error", "error": str(exc)})
        finally:
            cleanup = time.monotonic()
            if checkout is not None and manager is not None:
                with suppress(Exception):
                    await asyncio.to_thread(manager.__exit__, None, None, None)
            git_credentials.close()
            performance["cleanup_seconds"] = time.monotonic() - cleanup
            # 手动预热与自动 CI 共用全局名额，同样先结算、再尝试追加日志。
            result = await settle_preflight_run(
                store, result, performance, config=config, repository=repository,
                started_at=started_at, stop=cancel_event,
            )
            if result is not None:
                with suppress(Exception):
                    if result.status == "error" and result.error:
                        await self._append_log(
                            run_id, f"手动 CI 基础设施错误：{result.error}\n", stream="stderr", event_type="error",
                        )
                    await self._append_log(
                        run_id,
                        {
                            "status": result.status,
                            "failed_step": result.failed_step,
                            "exit_code": result.exit_code,
                            "error": result.error,
                        },
                        event_type="completed",
                    )

    async def close(self) -> None:
        """服务退出时取消并等待全部手动 CI 后台任务完成。"""

        tasks = list(self._tasks.items())
        # 先唤醒所有本地任务，避免某一次停止标记落库失败拖住其他任务。
        for event in self._cancel_events.values():
            event.set()
        for run_id, _ in tasks:
            try:
                await asyncio.to_thread(self.config_manager.store.request_cancel_preflight, run_id)
            except Exception as exc:
                if not is_disk_full_error(exc):
                    raise
        if tasks:
            await asyncio.gather(
                *(task for _, task in tasks),
                return_exceptions=True,
            )
