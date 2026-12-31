"""管理独立的默认分支手动 CI、可信分支自动预热及其取消与日志。"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .ci_snapshot import CISnapshot, WarmupCacheHint
from .ci_warmup_cleanup import retire_old_warmups
from .config import AppConfig, RepositoryConfig, warmup_version
from .config_manager import ConfigManager
from .disk_space import is_disk_full_error
from .environment import resolve_provider_token, resolve_repository_process_environment
from .filesystem import temporary_directory
from .git_auth import GitCredentialContext
from .locks import LockCancelledError, LockTimeoutError, ResourceLease
from .dependency_cache import RepositoryCacheUsage
from .models import PreflightResult
from .preflight import (
    PreflightStepUpdate,
    build_preflight_environment,
    ci_variables,
    run_ci_pipeline,
    settle_preflight_run,
)
from .preflight_cache import (
    build_repository_cache_environment,
    repository_cache_root,
)
from .providers import create_provider
from .workspace import (
    GitProgressEvent,
    WorkspaceCancelled,
    prepare_trusted_branch_workspace,
    repository_git_lock_key,
    temporary_branch_worktree,
    temporary_default_branch_worktree,
)


LOGGER = logging.getLogger(__name__)
# 每个分支执行结束后独立冷却，避免故障分支持续触发仓库检查。
WARMUP_INTERVAL = 15 * 60


async def _has_open_target(config: AppConfig, repo: RepositoryConfig, branch: str, token: str) -> bool:
    """只查询一个目标的首条开放请求，不读取差异、源分支或 CI 详情。"""

    provider = config.providers[repo.provider]
    github = provider.kind == "github"
    project = quote(repo.project, safe="/" if github else "")
    path = f"repos/{project}/pulls" if github else f"projects/{project}/merge_requests"
    params = {"state": "open", "base": branch} if github else {
        "state": "opened", "scope": "all", "target_branch": branch,
    }
    async with create_provider(repo.provider, provider, config.scanner, token=token) as remote:
        payload = await remote.get_json(path, params={**params, "per_page": 1})
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
        return False
    item = payload[0]
    if item.get("state") != params["state"]:
        return False
    if github:
        base = item.get("base")
        return isinstance(base, dict) and base.get("ref") == branch
    return item.get("target_branch") == branch


class ManualPreflightManager:
    """管理不绑定 MR / PR、不会触发 Agent 的手动 CI 和可信分支预热。"""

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
        self._next_probe: dict[tuple[str, str], float] = {}
        self._probes: dict[tuple[str, str], tuple[str, str, list[WarmupCacheHint]]] = {}
        self._worker: asyncio.Task[None] | None = None
        self._idle: Callable[[], bool] = lambda: True

    def start_warmups(self, idle: Callable[[], bool]) -> None:
        """仅后台调度实例轮询。预热探测和执行均纳入迁移与停机保护。"""

        self._idle = idle
        self._worker = asyncio.create_task(self._warmup_loop(), name="ci-trusted-warmup")

    async def _warmup_loop(self) -> None:
        """错开启动扫描，每次最多探测一个分支。"""

        while True:
            await asyncio.sleep(30)
            try:
                await self.warm_if_idle()
            except Exception as exc:
                LOGGER.warning("检查 CI 预热计划失败：%s", type(exc).__name__)

    def _warmup_targets(self, repositories: list[RepositoryConfig]) -> list[tuple[RepositoryConfig, str]]:
        """精确项不要求开放请求。模式仅展开为本库已扫描到的实际目标，不枚举 Git 分支。"""

        targets = []
        for repo in repositories:
            ci = repo.preflight
            opened = []
            if any("*" in pattern for pattern in ci.trusted_warmup_branches):
                opened = self.config_manager.store.open_target_branches(repo.id, repo.provider)
            targets.extend((repo, name) for name in ci.warmup_targets(opened))
        return targets

    async def warm_if_idle(self) -> None:
        """只在空闲时展开规则，探测及冷却始终按仓库与实际分支隔离。"""

        if self.has_active_operations() or not self._idle():
            return
        config = self.config_manager.config
        repositories = [
            repo for repo in config.repositories
            if repo.enabled and repo.preflight.enabled and repo.preflight.cache_enabled
            and (repo.preflight.runtime_cache_paths or repo.preflight.snapshot_enabled)
            and repo.preflight.trusted_warmup_branches
        ]
        if repositories and not await asyncio.to_thread(self.config_manager.store.ci_idle):
            return
        targets = await asyncio.to_thread(self._warmup_targets, repositories) if repositories else []
        async with self._lock:
            if (self.has_active_operations() or not self._idle()
                    or self.config_manager.config.revision != config.revision):
                return
            # 最后一个请求关闭后移除探测提示，已发布的归档仍按正常容量规则回收。
            active = {(repo.id, name) for repo, name in targets}
            for cache in (self._next_probe, self._probes):
                for key in cache.keys() - active:
                    del cache[key]
            now = time.monotonic()
            candidates = [(repo, name) for repo, name in targets if self._next_probe.get((repo.id, name), 0) <= now]
            if not candidates:
                return
            # 配置有多条分支时先探测最久没检查的一条，失败也要让其他分支前进。
            repo, branch = min(candidates, key=lambda item: self._next_probe.get((item[0].id, item[1]), 0))
            self._launch(str(uuid.uuid4()), config, repo, None, branch)

    def _launch(
        self, run_id: str, config: AppConfig, repository: RepositoryConfig,
        started_at: float | None, branch: str | None = None,
    ) -> None:
        """在让出事件循环前登记操作，保证维护窗口能看见尚未落库的探测。"""

        cancel_event = asyncio.Event()
        self._cancel_events[run_id] = cancel_event
        task = asyncio.create_task(
            self._run(run_id, config, repository, cancel_event, started_at, branch),
            name=f"standalone-preflight-{repository.id}-{run_id}",
        )
        self._repositories[run_id] = repository.id
        self._tasks[run_id] = task
        task.add_done_callback(lambda _: self._forget(run_id))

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
            self._launch(run_id, config, repository, started_at)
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
        """请求取消一条仍在运行的独立 CI。"""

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
            "管理员已请求取消独立 CI\n",
            event_type="cancel_requested",
        )
        return True

    async def _retire_versions(
        self, config: AppConfig, repository: RepositoryConfig, branch: str, stop: asyncio.Event,
    ) -> None:
        """只在预热释放共享锁并完成结算后尝试清理。忙碌时交给下一次空闲探测。"""

        def cancelled() -> bool:
            """取消或中途改变配置时不再按旧规则删除。"""

            return stop.is_set() or self.config_manager.config.revision != config.revision

        try:
            async with RepositoryCacheUsage(
                repository_cache_root(config, repository), exclusive=True, timeout_seconds=0, cancel_check=cancelled,
            ):
                # 任务被取消时也要等文件操作退出，避免独占锁早于清理线程释放。
                task = asyncio.create_task(asyncio.to_thread(
                    retire_old_warmups, config, repository, branch, self.config_manager.store, cancelled,
                ))
                try:
                    removed = await asyncio.shield(task)
                except asyncio.CancelledError:
                    stop.set()
                    # 反复请求停止也须持锁到文件线程退出。
                    while not task.done():
                        try:
                            await asyncio.shield(task)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    if not task.cancelled():
                        task.exception()
                    raise
                if removed:
                    LOGGER.info("仓库 %s 预热 %s 成功，已清理 %d 份旧版本公共缓存", repository.id, branch, removed)
        except LockTimeoutError:
            self._next_probe[repository.id, branch] = time.monotonic() + 30
        except Exception as exc:
            # 清理失败不能改写已落库的成功状态，后续缓存命中时仍可补做。
            LOGGER.warning("仓库 %s 暂未清理旧版本预热缓存：%s", repository.id, type(exc).__name__)

    async def _run(
        self,
        run_id: str,
        config: AppConfig,
        repository: RepositoryConfig,
        cancel_event: asyncio.Event,
        started_at: float | None,
        warmup_branch: str | None = None,
    ) -> None:
        """手动运行使用默认分支，空闲预热在确认缺失后才创建运行记录。"""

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
        git_credentials = None
        ci = repository.preflight
        versioned = bool(
            warmup_branch and ci.warmup_latest_version_only and warmup_version(warmup_branch)
            and any("*" in rule and ci.matches_warmup_branch(rule, warmup_branch)
                    for rule in ci.trusted_warmup_branches)
        )
        verified_hit = False

        async def initialize_steps() -> None:
            """两种独立 CI 同步记录命令，自动预热遵守仓库超时。"""

            await asyncio.to_thread(
                store.initialize_preflight_steps,
                run_id,
                (
                    {
                        "name": step.name,
                        "command": list(step.command),
                        # 手动预热模式忽略步骤限时，因此详情中显示为不限时。
                        "timeout_seconds": step.timeout_seconds if warmup_branch else None,
                    }
                    for step in [*repository.preflight.prepare_steps, *repository.preflight.steps]
                ),
            )

        try:
            git_credentials = GitCredentialContext(
                resolve_provider_token(config, provider, repository),
                provider_kind=provider.kind,
            ).start()
            # 精确授权始终优先，即使它同时被一个通配符匹配也无需平台请求。
            needs_open_target = bool(warmup_branch and warmup_branch not in repository.preflight.trusted_warmup_branches)
            if needs_open_target and not await _has_open_target(config, repository, warmup_branch, git_credentials.token):
                return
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

            if started_at is not None:
                await initialize_steps()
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
                if started_at is not None:
                    await asyncio.to_thread(store.set_preflight_phase, run_id, "preparing")
                    await self._append_log(run_id, "正在更新基础仓库并准备默认分支\n")

                def record_git_progress(event: GitProgressEvent) -> None:
                    """从工作线程记录脱敏 Git 阶段，禁止保存认证或命令输出。"""

                    if started_at is None:
                        return
                    with suppress(Exception):
                        store.append_preflight_log(
                            run_id,
                            stream="system",
                            event_type="git_progress",
                            payload=event.as_dict(),
                        )

                options = dict(timeout_seconds=config.runtime.git_timeout_seconds,
                               cancel_check=cancel_event.is_set, progress_callback=record_git_progress)
                initialization_timeout = config.runtime.repository_initialization_timeout_seconds
                if warmup_branch:
                    workspace, branch, head_sha = await asyncio.to_thread(
                        prepare_trusted_branch_workspace, provider, repository, warmup_branch,
                        initialization_timeout_seconds=initialization_timeout, **options,
                    )
                    variables = ci_variables(repository.preflight)
                    probe_environment = build_preflight_environment()
                    probe_environment.update(variables)
                    # 开关首次启用时，缺少成功凭据的旧缓存需要一次完整验证。
                    artifacts = await asyncio.to_thread(store.warmup_artifacts, repository_id, branch) if versioned else None
                    hint = self._probes.get((repository_id, branch))
                    if hint and hint[:2] == (config.revision, head_sha) and await asyncio.to_thread(
                        lambda: all(item.current(repository, probe_environment, variables, artifacts) for item in hint[2])
                    ):
                        verified_hit = True
                        return
                    manager = temporary_branch_worktree(workspace, branch, head_sha, **options)
                else:
                    manager = temporary_default_branch_worktree(
                        provider, repository, initialization_timeout_seconds=initialization_timeout, **options,
                    )
                checkout, branch, head_sha = await asyncio.to_thread(manager.__enter__)
                if warmup_branch:
                    # 工作树已固定到可信提交，后续探测与命令不长时间占用仓库 Git 锁。
                    await lease.release()
                    hints = []
                    for runtime, enabled in ((False, ci.snapshot_enabled), (True, bool(ci.runtime_cache_paths))):
                        if enabled:
                            plan = await asyncio.to_thread(
                                CISnapshot.plan, config, repository, checkout, probe_environment, variables,
                                None, cancel_event.is_set, runtime=runtime, target_branch=branch, probe=True,
                            )
                            hints.append(plan.warmup_hint())
                    self._probes[repository_id, branch] = (config.revision, head_sha, hints)
                    verified_hit = await asyncio.to_thread(lambda: all(item.available(artifacts) for item in hints))
                    if verified_hit or cancel_event.is_set() or not self._idle():
                        return
                    # 等待 Git 锁、检出及计算指纹期间，最后一个 PR/MR 可能已经关闭或改投。
                    if needs_open_target and not await _has_open_target(config, repository, branch, git_credentials.token):
                        return
                    if cancel_event.is_set() or not self._idle() or self.config_manager.config.revision != config.revision:
                        return
                    started_at = await asyncio.to_thread(
                        store.create_manual_preflight_run, run_id=run_id, repository_id=repository_id,
                        config_revision=config.revision, warmup_branch=branch,
                        require_open_provider=repository.provider if needs_open_target else None,
                        warmup_policy=ci,
                    )
                    if started_at is None:
                        return
                    await initialize_steps()
                await asyncio.to_thread(
                    store.set_preflight_phase,
                    run_id,
                    "preparing_cache",
                    branch=branch,
                    head_sha=head_sha,
                )
                await self._append_log(
                    run_id,
                    f"已检出{'可信预热' if warmup_branch else '默认'}分支 {branch}：{head_sha[:12]}\n",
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
                        unlimited=not warmup_branch,
                        target_branch=warmup_branch,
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
            if started_at is None:
                LOGGER.warning("仓库 %s 可信分支预热探测失败：%s", repository_id, type(exc).__name__)
            result = result.model_copy(update={"status": "error", "error": str(exc)})
        finally:
            if warmup_branch:
                # 失败或超长运行也从结束时起算冷却，避免连续占用空闲名额。
                self._next_probe[repository_id, warmup_branch] = time.monotonic() + WARMUP_INTERVAL
            cleanup = time.monotonic()
            if checkout is not None and manager is not None:
                with suppress(Exception):
                    await asyncio.to_thread(manager.__exit__, None, None, None)
            if git_credentials is not None:
                git_credentials.close()
            performance["cleanup_seconds"] = time.monotonic() - cleanup
            if started_at is not None:
                # 手动预热与自动 CI 共用全局名额，同样先结算、再尝试追加日志。
                result = await settle_preflight_run(
                    store, result, performance, config=config, repository=repository,
                    started_at=started_at, stop=cancel_event,
                )
                if result is not None:
                    with suppress(Exception):
                        if result.status == "error" and result.error:
                            await self._append_log(
                                run_id, f"独立 CI 基础设施错误：{result.error}\n", stream="stderr", event_type="error",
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
            warmed = (started_at is not None and result is not None and result.status == "success"
                      and performance.get("warmup_artifacts"))
            if versioned and warmup_branch and (verified_hit or warmed):
                await self._retire_versions(config, repository, warmup_branch, cancel_event)

    async def close(self) -> None:
        """服务退出时取消并等待全部手动 CI 后台任务完成。"""

        if self._worker:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None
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
