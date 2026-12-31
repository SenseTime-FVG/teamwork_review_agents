"""确定性 CI 前置检查、输出边界与幂等执行。"""

from __future__ import annotations

import asyncio
import codecs
import html
import logging
import os
import re
import tarfile
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Literal, TypeVar
from urllib.parse import quote

import yaml

from .agent_resources import watch_agent_process
from .ci_performance import CIExecutionClock, CIMemorySampler, ScriptStages, command_capacity, command_notification
from .ci_snapshot import CISnapshot
from .workspace_snapshot import WorkspaceSnapshotError, WorkspaceSnapshotCancelled
from .config import AgentWorkspaceConfig, AppConfig, PreflightConfig, RepositoryConfig
from .config_manager import ConfigManager
from .disk_space import is_disk_full_error, preflight_disk_paths, probe_disk_space
from .environment import (
    SecretRedactor, StreamingRedactor, _resolve_variable,
    resolve_provider_token,
    resolve_repository_process_environment,
)
from .git_auth import GitCredentialContext
from .github_ci_logs import (
    ARTIFACT_LAYOUT, clean_github_log_history,
    ensure_github_log_report, github_log_details,
)
from .filesystem import temporary_directory
from .dependency_cache import RepositoryCacheUsage
from .locks import LockCancelledError, ResourceLease
from .managed_comments import MANAGED_COMMENT_BODY_BYTES, ManagedCommentService
from .models import ChangeEvent, CommitStatusTarget, PreflightResult, stable_hash
from .preflight_cache import (
    build_repository_cache_environment,
    repository_cache_root,
)
from .preflight_log_uploads import ensure_gitlab_log_upload
from .process_control import (
    ProcessIdentity, process_group_alive, process_group_options, process_identity_exited,
    terminate_process, terminate_process_identities,
)
from .providers import create_provider
from .providers.github import GitHubProvider
from .state import PreflightRerunConflict, StateStore
from .subprocess_utils import (
    ProcessLaunch,
    WINDOWS_REQUIRED_ENVIRONMENT_NAMES,
    resolve_ci_executable,
    resolve_executable,
    selected_environment,
)
from .workspace import (
    GitProgressEvent,
    WorkspaceSnapshotSuperseded, WorkspaceCancelled,
    temporary_change_request_worktree,
)


SAFE_HOST_ENVIRONMENT = {
    "PATH",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "TMP",
    "TEMP",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "UV_LINK_MODE",
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
} | WINDOWS_REQUIRED_ENVIRONMENT_NAMES
ANSI_ESCAPE_PATTERN = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
PREFLIGHT_COMMENT_OUTPUT_CHARS = 12_000
PREFLIGHT_COMMENT_BODY_BYTES = 54 * 1024
LOGGER = logging.getLogger(__name__)
# 仅限制进程退出后的满盘结算退避，不能用此期限中断进程树回收。
SETTLEMENT_RETRY_SECONDS = 30.0


@dataclass(frozen=True)
class StepExecutionOutcome:
    """一组 CI 步骤的确定性执行结果。"""

    status: Literal["success", "failure", "timed_out", "error", "cancelled"]
    failed_step: str | None = None
    exit_code: int | None = None
    output: str = ""
    error: str | None = None


@dataclass(frozen=True)
class PreflightStepUpdate:
    """一次 CI 步骤状态变化。"""

    step_index: int
    status: Literal[
        "running",
        "success",
        "failure",
        "timed_out",
        "error",
        "cancelled",
        "skipped",
    ]
    timeout_seconds: float | None = None
    exit_code: int | None = None
    error: str | None = None
    # 只在运行准入时传给状态库，名额申请和状态切换使用同一事务。
    concurrency_limit: int | None = None


# 申请运行名额时返回 False 表示仍需等待，原有无返回值的回调继续有效。
StepUpdateCallback = Callable[[PreflightStepUpdate], Awaitable[bool | None]]
OutputCallback = Callable[[str], Awaitable[None]]
CancelCheck = Callable[[], bool]
CommandWrapper = Callable[[list[str], Path], ProcessLaunch]


async def _emit_step_update(
    callback: StepUpdateCallback | None,
    update: PreflightStepUpdate,
) -> None:
    """存在记录器时串行持久化步骤变化。"""

    if callback is not None:
        await callback(update)


def build_preflight_environment(
    *,
    home: Path | None = None,
    cache_environment: dict[str, str] | None = None,
    windows: bool | None = None,
    git_environment: dict[str, str] | None = None,
) -> dict[str, str]:
    """只继承运行工具所需的宿主机变量，不隐式传递平台或模型凭据。"""

    environment = selected_environment(SAFE_HOST_ENVIRONMENT)
    environment.update(
        {
            "CI": "true",
            "TEAMWORK_PREFLIGHT": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    if home is not None:
        environment["HOME"] = str(home)
        active_windows = os.name == "nt" if windows is None else windows
        if active_windows:
            roaming = home / "AppData/Roaming"
            local = home / "AppData/Local"
            temporary = home / "tmp"
            for directory in (roaming, local, temporary):
                directory.mkdir(parents=True, exist_ok=True)
            environment["USERPROFILE"] = str(home)
            environment["APPDATA"] = str(roaming)
            environment["LOCALAPPDATA"] = str(local)
            environment["TEMP"] = str(temporary)
            environment["TMP"] = str(temporary)
    if cache_environment:
        environment.update(cache_environment)
    if git_environment:
        environment.update(git_environment)
    return environment


def _append_bounded_output(current: str, addition: bytes, limit: int) -> str:
    """按 UTF-8 字节上限保留最新输出，避免无界日志进入 SQLite。"""

    encoded = current.encode("utf-8") + addition
    if len(encoded) > limit:
        encoded = encoded[-limit:]
    return encoded.decode("utf-8", errors="ignore")


async def _terminate_process(process: asyncio.subprocess.Process) -> None:
    """直到主进程、独立进程组和已识别的后代退出，步骤仍占用原名额和工作区。"""

    descendants: set[ProcessIdentity] = set()
    retry_after = 0.5
    group_active = True
    while True:
        try:
            if group_active:
                await asyncio.to_thread(terminate_process, process.pid, force=True, tree=True, tracked=descendants)
            elif descendants:
                # 组已消失后只核对剩余后代的启动身份，不再向旧组号发送信号。
                await asyncio.to_thread(terminate_process_identities, tuple(descendants), force=True)
        except (ProcessLookupError, PermissionError):
            # 组信号失败时仍可通过持有的进程句柄尝试回收主进程。
            if process.returncode is None:
                with suppress(ProcessLookupError, PermissionError):
                    process.kill()

        deadline = time.monotonic() + retry_after
        while True:
            # asyncio 的 wait 还可能在等输出管道关闭，returncode 由子进程退出通知设置。
            if process.returncode is not None:
                group_active = group_active and await asyncio.to_thread(process_group_alive, process.pid)
                if not group_active:
                    descendants = {child for child in descendants if not process_identity_exited(child)}
                    if not descendants:
                        return
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.05)
        LOGGER.warning("CI 命令 PID %s 尚未确认退出，保留名额和工作区并重试回收", process.pid)
        retry_after = min(5, retry_after * 2)


_StepResult = TypeVar("_StepResult")


async def _finish_step_operation(operation: Coroutine[Any, Any, _StepResult]) -> tuple[_StepResult, bool]:
    """延后传播取消，直至取得新进程句柄或确认退出，防止中途失去回收责任。"""

    task = asyncio.create_task(operation)
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    return task.result(), interrupted


async def _stop_step(
    process: asyncio.subprocess.Process, waiter: asyncio.Task[int], reader: asyncio.Task[str],
) -> None:
    """只有已退出命令的管道收尾允许限时等待。"""

    await _terminate_process(process)
    _, pending = await asyncio.wait({waiter, reader}, timeout=1)
    if pending:
        transport = getattr(process.stdout, "_transport", None)
        if transport is not None:
            transport.close()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def _read_bounded_stream(
    stream: asyncio.StreamReader,
    limit: int,
    latest: bytearray,
    on_output: OutputCallback | None = None,
    *, batch: bool = False, redactor: SecretRedactor | None = None,
) -> str:
    """CI 每 64 KiB 或 200 毫秒写一批，按字节维护尾部，Agent 准备仍逐块回调。"""

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    secure = StreamingRedactor(redactor or SecretRedactor([]))
    pending = bytearray()
    deadline = None
    loop = asyncio.get_running_loop()

    async def flush(*, final: bool = False) -> None:
        """先解码、脱敏，再截取尾部，避免跨块字符或凭据被拆散。"""

        text = secure.feed(decoder.decode(pending, final=final), final=final)
        pending.clear()
        latest.extend(text.encode("utf-8"))
        if len(latest) > limit:
            del latest[:-limit]
        if text and on_output is not None:
            try:
                await on_output(text)
            except Exception:
                # 实时日志故障不改变测试结论。
                LOGGER.warning("CI 实时输出写入失败", exc_info=True)

    try:
        while True:
            try:
                if deadline is None:
                    chunk = await stream.read(65536)
                else:
                    async with asyncio.timeout_at(deadline):
                        chunk = await stream.read(65536)
            except TimeoutError:
                await flush()
                deadline = None
                continue
            if not chunk:
                break
            pending.extend(chunk)
            if deadline is None:
                deadline = loop.time() + 0.2
            if not batch or len(pending) >= 65536 or loop.time() >= deadline:
                await flush()
                deadline = None
    finally:
        await flush(final=True)
    return latest.decode("utf-8", errors="ignore")


# 每个并行步骤只暂存一段未换行的文本，超长行通过明确的续行标记分段显示。
_PARALLEL_LINE_CHARS = 64 * 1024


async def _execute_parallel_checks(
    config: PreflightConfig, *, cwd: Path, environment: dict[str, str],
    on_step_update: StepUpdateCallback | None, on_output: OutputCallback | None,
    cancel_check: CancelCheck | None, clock: CIExecutionClock, command_wrapper: CommandWrapper | None,
    operation_name: str, cancellation_message: str, redactor: SecretRedactor | None,
    script_stages: list[dict[str, Any]] | None, memory: CIMemorySampler | None,
) -> StepExecutionOutcome:
    """按前置关系补充可运行的检查，所有分支共享执行预算。"""

    graph = config.check_dependencies()
    indices = {step.name: index for index, step in enumerate(config.steps)}
    waiting = dict.fromkeys(graph)
    active: dict[str, asyncio.Task[StepExecutionOutcome]] = {}
    finished: asyncio.Queue[str] = asyncio.Queue()
    succeeded: set[str] = set()
    blocked: set[str] = set()
    first_failure: StepExecutionOutcome | None = None
    stopping = asyncio.Event()
    output_lock = asyncio.Lock()
    tail = bytearray()

    def cancelled() -> bool:
        """首个失败通知运行中的命令回收进程组，不能仅取消协程。"""

        return stopping.is_set() or bool(cancel_check and cancel_check())

    async def run_one(name: str) -> StepExecutionOutcome:
        """复用单步执行器的超时、脱敏、进程组和容量处理。"""

        nonlocal first_failure
        index = indices[name]
        step = config.steps[index]
        single = config.model_copy(update={"steps": [step], "parallel_enabled": False})
        label = redactor.text(name) if redactor else name
        heading = True
        pending = ""
        continued = False

        async def record(update: PreflightStepUpdate) -> bool | None:
            """恢复正式步骤的原始序号，并标明停止原因。"""

            if on_step_update is None:
                return None
            if update.status == "cancelled" and stopping.is_set() and first_failure:
                update = replace(update, error=f"快速失败，步骤 {first_failure.failed_step} 未通过")
            return await on_step_update(replace(update, step_index=index))

        async def publish(text: str, *, more: bool = False) -> None:
            """完整行成批写入，标注步骤来源。只有超长行才显式拆段。"""

            nonlocal continued
            tagged = f"[{label}] " + ("[续行] " if continued else "") + text
            if more:
                tagged += " [长行未完]\n"
            continued = more
            async with output_lock:
                tail.extend(tagged.encode())
                del tail[:-config.max_output_bytes]
                if on_output:
                    await on_output(tagged)

        async def log(text: str) -> None:
            """读取块可能在任意字符处结束，未完成的行只与本步骤下一块拼接。"""

            nonlocal heading, pending
            if heading:
                heading = False
                await publish("开始执行\n")
                return
            data, pending = pending + text, ""
            start = 0
            while start < len(data):
                limit = start + _PARALLEL_LINE_CHARS
                newline = data.rfind("\n", start, limit + 1)
                if newline >= 0:
                    await publish(data[start:newline + 1])
                    start = newline + 1
                elif len(data) > limit:
                    await publish(data[start:limit], more=True)
                    start = limit
                else:
                    pending = data[start:]
                    break

        try:
            outcome = await _execute_serial_steps(
                single, cwd=cwd, environment=environment, on_step_update=record, on_output=log,
                cancel_check=cancelled, clock=clock, command_wrapper=command_wrapper,
                operation_name=operation_name, cancellation_message=cancellation_message, redactor=redactor,
                script_stages=script_stages, memory=memory,
            )
            # 在通知调度器前就关闭启动入口，避免同时完成的成功分支抢先补位。
            if outcome.status != "success":
                if first_failure is None:
                    first_failure = outcome
                if config.fail_fast or outcome.status == "cancelled":
                    stopping.set()
            return outcome
        finally:
            # 正常结束、超时及取消都要交付没有换行符的末行，避免混入其他步骤的文本。
            if pending:
                await publish(pending + "\n")

    async def skip(name: str, reason: str) -> None:
        """下游被跳过后，其自身也无法再满足其他步骤的前置条件。"""

        waiting.pop(name)
        blocked.add(name)
        await _emit_step_update(on_step_update, PreflightStepUpdate(indices[name], "skipped", error=reason))

    try:
        while waiting or active:
            if cancelled():
                stopping.set()
            if stopping.is_set():
                reason = "快速失败，停止调度后续步骤" if first_failure else cancellation_message
                for name in list(waiting):
                    await skip(name, reason)
            else:
                # 已校验无环。只要最后一个前置成功，即可调度该分支，无需等待其他分支。
                for name in list(waiting):
                    if graph[name] & blocked:
                        await skip(name, "前置步骤未通过")
                    elif len(active) < config.max_parallel_steps and graph[name] <= succeeded:
                        waiting.pop(name)
                        task = asyncio.create_task(run_one(name))
                        active[name] = task
                        task.add_done_callback(lambda _, key=name: finished.put_nowait(key))
            if not active:
                # 逆序声明的依赖可在下一轮继续传播跳过状态。
                continue
            name = await finished.get()
            outcome = active.pop(name).result()
            if outcome.status == "success":
                succeeded.add(name)
            else:
                blocked.add(name)
    finally:
        # 外层任务退出或状态回写异常时，先等子进程结束，再允许清理工作区。
        stopping.set()
        if active:
            await asyncio.gather(*active.values(), return_exceptions=True)

    output = tail.decode("utf-8", errors="ignore")
    if cancel_check and cancel_check():
        return StepExecutionOutcome(status="cancelled", error=cancellation_message, output=output)
    if first_failure:
        # PR / MR 评论保留首个失败步骤的真实尾部，避免被其他分支的输出挤掉。
        return first_failure
    return StepExecutionOutcome(status="success", output=output)


async def execute_preflight_steps(
    config: PreflightConfig | AgentWorkspaceConfig,
    *,
    cwd: Path,
    environment: dict[str, str],
    on_step_update: StepUpdateCallback | None = None,
    on_output: OutputCallback | None = None,
    cancel_check: CancelCheck | None = None,
    unlimited: bool = False,
    command_wrapper: CommandWrapper | None = None,
    operation_name: str = "Preflight",
    cancellation_message: str = "用户取消了手动 CI",
    redactor: SecretRedactor | None = None,
    script_stages: list[dict[str, Any]] | None = None,
    memory: CIMemorySampler | None = None,
    clock: CIExecutionClock | None = None,
) -> StepExecutionOutcome:
    """按配置选择正式检查调度方式。准备阶段、Agent 和旧配置保留原执行顺序。"""

    clock = clock or CIExecutionClock(None if unlimited else config.timeout_seconds)

    async def record(update: PreflightStepUpdate) -> bool | None:
        """使用还原后的分支编号计时，申请被拒时不能把该步骤算作执行中。"""

        accepted = await on_step_update(update) if on_step_update else None
        if update.status == "running":
            clock.update(update.step_index, "waiting" if accepted is False else "running")
        else:
            clock.update(update.step_index, "finished")
        await clock.publish_wait()
        return accepted

    parallel = isinstance(config, PreflightConfig) and config.parallel_enabled
    execute = _execute_parallel_checks if parallel else _execute_serial_steps
    try:
        return await execute(
            config, cwd=cwd, environment=environment,
            on_step_update=record if isinstance(config, PreflightConfig) else on_step_update, on_output=on_output,
            cancel_check=cancel_check, clock=clock, command_wrapper=command_wrapper,
            operation_name=operation_name, cancellation_message=cancellation_message, redactor=redactor,
            script_stages=script_stages, memory=memory,
        )
    finally:
        clock.finish_phase()
        await clock.publish_wait()


async def _execute_serial_steps(
    config: PreflightConfig | AgentWorkspaceConfig, *, cwd: Path, environment: dict[str, str],
    on_step_update: StepUpdateCallback | None, on_output: OutputCallback | None,
    cancel_check: CancelCheck | None, clock: CIExecutionClock, command_wrapper: CommandWrapper | None,
    operation_name: str, cancellation_message: str, redactor: SecretRedactor | None,
    script_stages: list[dict[str, Any]] | None, memory: CIMemorySampler | None,
) -> StepExecutionOutcome:
    """串行执行命令。并行分支也用此入口，但不重置共享的执行预算。"""

    loop = asyncio.get_running_loop()
    output = ""
    steps = (
        config.prepare_steps
        if isinstance(config, AgentWorkspaceConfig)
        else config.steps
    )
    resolved_cwd = cwd.resolve()
    for step_index, step in enumerate(steps):
        heading = f"\n[{step.name}]\n"
        if redactor:
            heading = redactor.text(heading)
        # 等待时仍响应取消，其他并行分支也可能耗尽本次 CI 的执行预算。
        while True:
            if cancel_check is not None and cancel_check():
                # 排队分支退出时立即放行后继，不必等待同一运行的其他分支结束。
                if isinstance(config, PreflightConfig):
                    await _emit_step_update(
                        on_step_update, PreflightStepUpdate(step_index, "cancelled", error=cancellation_message),
                    )
                return StepExecutionOutcome(
                    status="cancelled",
                    failed_step=step.name,
                    output=output,
                    error=cancellation_message,
                )
            remaining = clock.remaining()
            if remaining is not None and remaining <= 0:
                error = f"{operation_name} 总运行时间超时"
                await _emit_step_update(
                    on_step_update,
                    PreflightStepUpdate(
                        step_index=step_index,
                        status="timed_out",
                        timeout_seconds=0,
                        error=error,
                    ),
                )
                return StepExecutionOutcome(
                    status="timed_out",
                    failed_step=step.name,
                    output=output,
                    error=error,
                )
            step_timeout = (
                None
                if remaining is None
                else min(float(step.timeout_seconds or remaining), float(remaining))
            )
            update = PreflightStepUpdate(step_index, "running", timeout_seconds=step_timeout)
            if isinstance(config, AgentWorkspaceConfig):
                # Agent 准备日志先发送标题再发步骤开始事件，不参与 CI 名额调度。
                if on_output is not None:
                    await on_output(heading)
                await _emit_step_update(on_step_update, update)
                break
            with command_notification(clock.database) as wake:
                if on_step_update is None or await on_step_update(update) is not False:
                    break
                # 跨进程释放和容量上调依靠定期复查。取消与并行超时仍按原频率检查。
                for _ in range(5 if clock.database else 1):
                    try:
                        await asyncio.wait_for(wake.wait(), 0.2)
                        break
                    except TimeoutError:
                        remaining = clock.remaining()
                        if (cancel_check and cancel_check()) or (remaining is not None and remaining <= 0):
                            break
        if cancel_check and cancel_check():
            await _emit_step_update(
                on_step_update, PreflightStepUpdate(step_index, "cancelled", error=cancellation_message),
            )
            return StepExecutionOutcome("cancelled", failed_step=step.name, output=output, error=cancellation_message)
        output = _append_bounded_output(
            output, heading.encode("utf-8"), config.max_output_bytes
        )
        if on_output is not None and isinstance(config, PreflightConfig):
            await on_output(heading)
        try:
            configured_cwd = getattr(step, "cwd", ".")
            step_cwd = (resolved_cwd / configured_cwd).resolve()
            try:
                step_cwd.relative_to(resolved_cwd)
            except ValueError as exc:
                raise ValueError(
                    f"步骤 {step.name} 的工作目录逃逸了 Agent 工作区"
                ) from exc
            if not step_cwd.is_dir():
                raise ValueError(
                    f"步骤 {step.name} 的工作目录不存在：{configured_cwd}"
                )
            program = step.command[0]
            if isinstance(config, PreflightConfig):
                program = resolve_ci_executable(program, step_cwd, environment)
            else:
                program = resolve_executable(program, environment)
            command = [program, *step.command[1:]]
            launch = (
                command_wrapper(command, step_cwd)
                if command_wrapper is not None else ProcessLaunch(command, dict(environment))
            )
            process, launch_cancelled = await _finish_step_operation(asyncio.create_subprocess_exec(
                *launch.command,
                cwd=step_cwd,
                env=launch.environment,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **process_group_options(),
            ))
        except (OSError, ValueError) as exc:
            await _emit_step_update(
                on_step_update,
                PreflightStepUpdate(
                    step_index=step_index,
                    status="error",
                    timeout_seconds=step_timeout,
                    error=str(exc),
                ),
            )
            return StepExecutionOutcome(
                status="error",
                failed_step=step.name,
                output=output,
                error=str(exc),
            )

        # 工作区准备也共用此入口，独立 Agent 与 CI 只登记各自的命令。
        watch_agent_process(process)
        if memory is not None:
            memory.watch(process)
        assert process.stdout is not None
        latest_step_output = bytearray()
        # 各并行命令先独立识别脱敏标题，避免混入并行输出的步骤前缀。
        tracker = None
        if script_stages is not None:
            tracker = ScriptStages(redactor.text(step.name) if redactor else step.name, script_stages)

        async def observe(text: str) -> None:
            """原始输出仍按原有批次写入日志，耗时统计不改写任何文本。"""

            if tracker:
                tracker.feed(text)
            if on_output:
                await on_output(text)

        output_reader = asyncio.create_task(
            _read_bounded_stream(
                process.stdout,
                config.max_output_bytes,
                latest_step_output,
                observe if tracker else on_output,
                batch=isinstance(config, PreflightConfig), redactor=redactor,
            )
        )
        process_waiter = asyncio.create_task(process.wait())
        timed_out = False
        cancelled = False
        step_deadline = (
            None if step_timeout is None else loop.time() + step_timeout
        )
        # 命令已获准，在它结束前共享时钟不会暂停。扣掉准入和进程启动的耗时。
        remaining = clock.remaining()
        if remaining is not None and step_deadline is not None:
            step_deadline = min(loop.time() + remaining, step_deadline)
        try:
            if launch_cancelled:
                raise asyncio.CancelledError
            while not (process_waiter.done() and output_reader.done()):
                if cancel_check is not None and cancel_check():
                    cancelled = True
                    break
                if step_deadline is not None and loop.time() >= step_deadline:
                    timed_out = True
                    break
                wait_seconds = 0.25
                if step_deadline is not None:
                    wait_seconds = min(
                        wait_seconds,
                        max(0.01, step_deadline - loop.time()),
                    )
                # 只等待尚未完成的任务，避免 stdout 已关闭但进程仍收尾时空转。
                pending_tasks = {
                    task
                    for task in (process_waiter, output_reader)
                    if not task.done()
                }
                await asyncio.wait(
                    pending_tasks,
                    timeout=wait_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
        except BaseException:
            # 外层协程取消或检查回调异常时，同样不能留下仍在写入工作区的命令。
            await _finish_step_operation(_stop_step(process, process_waiter, output_reader))
            await _emit_step_update(
                on_step_update, PreflightStepUpdate(step_index, "cancelled", error="执行任务已中断"),
            )
            raise
        if timed_out or cancelled:
            _, interrupted = await _finish_step_operation(_stop_step(process, process_waiter, output_reader))
            step_output = (
                latest_step_output.decode("utf-8", errors="ignore")
                if output_reader.cancelled() else output_reader.result()
            )
            if tracker:
                tracker.finish()
            output = _append_bounded_output(
                output,
                step_output.encode("utf-8"),
                config.max_output_bytes,
            )
            if cancelled:
                error = cancellation_message
                terminal_status = "cancelled"
            else:
                error = f"步骤 {step.name} 超过 {step_timeout:.0f} 秒"
                terminal_status = "timed_out"
            await _emit_step_update(
                on_step_update,
                PreflightStepUpdate(
                    step_index=step_index,
                    status=terminal_status,
                    timeout_seconds=step_timeout,
                    error=error,
                ),
            )
            if interrupted:
                raise asyncio.CancelledError
            return StepExecutionOutcome(
                status=terminal_status,
                failed_step=step.name,
                output=output,
                error=error,
            )

        step_output = output_reader.result()
        if tracker:
            tracker.finish()
        output = _append_bounded_output(
            output,
            step_output.encode("utf-8"),
            config.max_output_bytes,
        )
        if process.returncode != 0:
            await _emit_step_update(
                on_step_update,
                PreflightStepUpdate(
                    step_index=step_index,
                    status="failure",
                    timeout_seconds=step_timeout,
                    exit_code=process.returncode,
                ),
            )
            return StepExecutionOutcome(
                status="failure",
                failed_step=step.name,
                exit_code=process.returncode,
                output=output,
            )
        await _emit_step_update(
            on_step_update,
            PreflightStepUpdate(
                step_index=step_index,
                status="success",
                timeout_seconds=step_timeout,
                exit_code=process.returncode,
            ),
        )

    return StepExecutionOutcome(status="success", output=output)


def ci_variables(ci: PreflightConfig) -> dict[str, str]:
    """仅解析 CI 明确声明的进程变量，不继承 Agent 和 Prompt 变量。"""

    return {name: _resolve_variable(variable) for name, variable in ci.environment.items()
            if variable.expose_to_process}


async def run_ci_pipeline(
    config: AppConfig, repository: RepositoryConfig, *, cwd: Path, environment: dict[str, str],
    on_step_update: StepUpdateCallback, on_output: OutputCallback, performance: dict[str, Any],
    secrets: tuple[str, ...], cancel_check: CancelCheck | None = None, unlimited: bool = False,
    scope: tuple[int, str | None] | None = None, target_branch: str | None = None,
    publish_peak: Callable[[int], None] | None = None,
    publish_queue: Callable[[float, float | None], None] | None = None,
) -> StepExecutionOutcome:
    """共享自动门禁和手动预热逻辑。准备成功或快照命中后仍完整执行检查。"""

    ci = repository.preflight
    variables = ci_variables(ci)
    # 平台隔离目录和缓存位置不能被用户变量覆盖。
    reserved = {key.upper() for key in environment if key not in SAFE_HOST_ENVIRONMENT}
    if any(name.upper() in reserved for name in variables):
        raise ValueError("CI 变量与平台管理的环境变量冲突")
    environment.update(variables)
    redactor = SecretRedactor([*secrets, *(v for k, v in variables.items() if ci.environment[k].secret)])
    clock = CIExecutionClock(None if unlimited else ci.timeout_seconds, publish_queue)
    if config.runtime.ci_shared_host or config.runtime.ci_step_concurrency_limit is not None:
        clock.database = config.database.path.resolve()
    memory = CIMemorySampler(performance, publish_peak)
    message = "用户取消了手动 CI" if unlimited else "已有新提交，旧版 CI 已停止"
    if target_branch and scope is None:
        message = "已取消可信分支自动预热"
    performance["snapshot"] = "disabled"
    snapshot = None
    hit = False
    output = ""

    def interrupted() -> bool:
        """归档工作线程同步检查取消和总超时，不在逐文件循环中查询数据库。"""

        remaining = clock.remaining()
        return bool(cancel_check and cancel_check()) or (remaining is not None and remaining <= 0)

    stages: list[dict[str, Any]] = []

    async def execute(preparing: bool) -> StepExecutionOutcome:
        """两个阶段共用总超时和连续的步骤编号。"""

        offset = 0 if preparing else len(ci.prepare_steps)

        async def record(update: PreflightStepUpdate) -> bool | None:
            """以全局编号回写步骤，保护可能含敏感值的启动错误。"""

            index = offset + update.step_index
            limit = None
            if update.status == "running":
                limit, reason = await asyncio.to_thread(
                    command_capacity, config.runtime.ci_shared_host, config.runtime.ci_step_concurrency_limit,
                )
                # 采样期间也可能到达总超时或收到取消请求，让执行器先结算状态。
                if interrupted():
                    return False
                if limit is not None:
                    performance.update(command_limit=limit, limit_reason=reason)
                # 获准时随运行状态持久化截至当前的排队统计。
                clock.record_wait(performance)
            accepted = await on_step_update(replace(
                update, step_index=index, concurrency_limit=limit,
                error=redactor.text(update.error) if update.error else None,
            ))
            if update.status == "running" and accepted is False and not clock.is_waiting(update.step_index):
                await on_output(f"\n[CI 调度] 步骤 {index + 1} 等待全局名额（{reason}，上限 {limit}）。\n")
            return accepted

        phase = ci.model_copy(update={
            "steps": ci.prepare_steps if preparing else ci.steps,
            # 依赖准备始终在同一个工作区内串行完成。
            "parallel_enabled": ci.parallel_enabled and not preparing,
        })
        start = clock.elapsed()
        try:
            outcome = await execute_preflight_steps(
                phase, cwd=cwd, environment=environment, on_step_update=record, on_output=on_output,
                cancel_check=cancel_check, clock=clock, cancellation_message=message, redactor=redactor,
                script_stages=stages, memory=memory,
            )
            return replace(outcome, error=redactor.text(outcome.error) if outcome.error else None)
        finally:
            await memory.finish_phase()
            clock.record_wait(performance)
            if stages:
                # 取消期间未结束的标题没有可靠耗时，不能作为已完成的阶段发送给前端。
                performance["script_stages"] = [stage for stage in stages if "seconds" in stage]
            performance["prepare_seconds" if preparing else "check_seconds"] = clock.elapsed() - start

    # 仅伴随成功的独立预热结算持久化，避免将准备成功或写盘失败当成切换依据。
    artifacts: dict[str, dict[str, str]] = {}

    async def restore(*, runtime: bool) -> tuple[CISnapshot | None, bool]:
        """依赖和工具在各自阶段恢复，归档损坏时保留计划供成功后重建。"""

        key = "runtime_cache" if runtime else "snapshot"
        label = "运行环境缓存" if runtime else "依赖快照"
        start = time.monotonic()
        plan = None
        try:
            plan = await asyncio.to_thread(
                CISnapshot.plan, config, repository, cwd, environment, variables, scope, interrupted,
                runtime=runtime, target_branch=target_branch,
            )
            restored = await asyncio.to_thread(plan.restore, environment, interrupted)
            if restored and plan.artifact:
                artifacts[plan.kind] = plan.artifact
            performance[key] = "hit" if restored else "miss"
            performance[f"{key}_reason"] = plan.reason
            return plan, restored
        except WorkspaceSnapshotCancelled:
            performance[key] = "interrupted"
            return None, False
        except (OSError, ValueError, RuntimeError, tarfile.TarError) as exc:
            performance[key] = "fallback"
            reason = str(exc) if isinstance(exc, WorkspaceSnapshotError) else "快照不可用"
            performance[f"{key}_reason"] = redactor.text(reason)[:200]
            await on_output(f"\n[{label}] {redactor.text(reason)}，继续正常执行。\n")
            return plan, False
        finally:
            performance["runtime_restore_seconds" if runtime else "restore_seconds"] = time.monotonic() - start

    async def save(plan: CISnapshot, *, runtime: bool) -> None:
        """缓存失败不能改变已经完成的检查结论。"""

        key = "runtime_cache" if runtime else "snapshot"
        label = "运行环境缓存" if runtime else "依赖快照"
        start = time.monotonic()
        try:
            await asyncio.to_thread(plan.save, environment, interrupted)
            if plan.artifact:
                artifacts[plan.kind] = plan.artifact
            await on_output(f"\n[{label}] 已保存。\n")
        except WorkspaceSnapshotCancelled:
            performance[key] = "interrupted"
        except (OSError, ValueError, RuntimeError, tarfile.TarError):
            performance[key] = "save_failed"
            await on_output(f"\n[{label}] 保存失败，本次结果不受影响。\n")
        finally:
            performance["runtime_save_seconds" if runtime else "save_seconds"] = time.monotonic() - start

    if ci.snapshot_enabled:
        snapshot, hit = await restore(runtime=False)
    if hit:
        await on_output("\n[依赖快照] 已命中，跳过准备步骤，继续执行全部检查。\n")
        for index in range(len(ci.prepare_steps)):
            await on_step_update(PreflightStepUpdate(index, "skipped", error="命中 CI 依赖快照"))
    elif ci.prepare_steps:
        prepared = await execute(True)
        if prepared.status != "success":
            return prepared
        output = prepared.output
        if snapshot is not None and not interrupted():
            await save(snapshot, runtime=False)

    # 工具缓存命中不跳过任何正式检查。只有成功完成整条流水线才允许首次写入。
    runtime_plan = None
    if ci.cache_enabled and ci.runtime_cache_paths and not interrupted():
        runtime_plan, restored = await restore(runtime=True)
        if restored:
            await on_output("\n[运行环境缓存] 已命中，继续执行全部检查。\n")
            runtime_plan = None
    checked = await execute(False)
    if checked.status == "success":
        # 只保留脱敏的正式检查名称，不将命令、环境或可跳过的准备步骤提供给审核。
        performance["checked_steps"] = [redactor.text(step.name)[:100] for step in ci.steps[:16]]
    if runtime_plan and checked.status == "success" and not interrupted():
        await save(runtime_plan, runtime=True)
        if cancel_check and cancel_check():
            checked = replace(checked, status="cancelled", error=message)
    if target_branch and scope is None and checked.status == "success" and not interrupted():
        performance["warmup_artifacts"] = artifacts
    return replace(checked, output=_append_bounded_output(output, checked.output.encode(), ci.max_output_bytes))


async def settle_preflight_run(
    store: StateStore, result: PreflightResult, performance: dict[str, Any], *,
    config: AppConfig, repository: RepositoryConfig, started_at: float, stop: asyncio.Event,
    release_key: bool = False,
) -> PreflightResult | None:
    """退出确认后限时重试状态事务。返回空值表示待补交，调用方不能发布终态。"""

    deadline = time.monotonic() + SETTLEMENT_RETRY_SECONDS
    delay = 0.25
    while True:
        try:
            saved = await asyncio.to_thread(
                store.finish_preflight_run, result, performance=performance, expected_started_at=started_at,
                **({"release_key": True} if release_key else {}),
            )
            if saved is False:
                # 其他恢复流程已接管该记录，不再写日志或发布此尝试的远端结果。
                raise RuntimeError("CI 运行已结束或已由新的尝试接管")
            return result
        except Exception as exc:
            if not is_disk_full_error(exc):
                raise
            if performance:
                LOGGER.warning("CI %s 结算时磁盘写满，将重试精简的状态事务", result.run_id)
            # 大段输出可能正是写满数据库的原因。只保留恢复所需信息，手动预热不自动重跑。
            performance = {}
            if result.status not in {"waiting_for_space", "superseded", "cancelled"}:
                wait = None
                if result.number is not None:
                    wait = await asyncio.to_thread(probe_disk_space, preflight_disk_paths(config, repository))
                result = result.model_copy(update={
                    "status": "waiting_for_space" if wait else "error",
                    "disk_wait": wait.model_dump() if wait else None,
                    "error": "磁盘空间不足，无法保存完整的 CI 结果", "github_report_only": False,
                })
            result = result.model_copy(update={"output": ""})
        # 即使停止已请求也先尝试一次正常结算。满盘后停止信号可立即唤醒退避。
        remaining = deadline - time.monotonic()
        if remaining <= 0 or stop.is_set() or result.status in {"cancelled", "superseded"}:
            break
        try:
            await asyncio.wait_for(stop.wait(), min(delay, remaining))
        except TimeoutError:
            if time.monotonic() >= deadline or stop.is_set():
                break
        except asyncio.CancelledError:
            store.defer_preflight(result, started_at)
            raise
        else:
            break
        delay = min(delay * 2, 5.0)
    if result.number is None and stop.is_set():
        result = result.model_copy(update={"status": "cancelled", "error": "手动 CI 已停止，磁盘写满未能保存结果"})
    store.defer_preflight(result, started_at)
    LOGGER.warning("CI %s 已退出，磁盘仍满，结算留待存储恢复后补交", result.run_id)
    return None


def _preflight_execution_fingerprint(config: AppConfig, repository_id: str) -> str:
    """仅计算影响检出、测试执行及结果回写位置的配置指纹。"""

    repository = config.repository_map()[repository_id]
    provider = config.providers[repository.provider]
    token = repository.environment.get(provider.token_env)
    if token is None:
        token = config.environment.global_variables.get(provider.token_env)
    # 比较凭据配置，不读取宿主机凭据，也不把凭据原文写入状态库。
    token_source = (
        (token.value, token.from_system, token.expose_to_process)
        if token is not None else (None, provider.token_env, False)
    )
    # 新选项全部为默认时维持历史指纹，避免升级触发不必要的重新执行。
    extra = repository.preflight.model_dump(exclude_defaults=True, include={
        "prepare_steps", "snapshot_enabled", "snapshot_paths", "snapshot_inputs", "environment",
    })
    if repository.preflight.cache_enabled and repository.preflight.runtime_cache_paths:
        extra["runtime_cache"] = [repository.preflight.runtime_cache_paths, repository.preflight.runtime_cache_inputs]
    if repository.preflight.parallel_enabled:
        extra["parallel"] = {
            "max_parallel_steps": repository.preflight.max_parallel_steps,
            "fail_fast": repository.preflight.fail_fast,
            "dependencies": [step.depends_on for step in repository.preflight.steps],
        }
    if repository.preflight.environment:
        extra["process_digest"] = stable_hash(ci_variables(repository.preflight))
    return stable_hash(
        repository.provider, provider.kind, provider.base_url, provider.token_env, token_source,
        repository.project, repository.clone_url, repository.workspace,
        config.runtime.git_timeout_seconds, config.runtime.repository_initialization_timeout_seconds,
        (
            repository_cache_root(config, repository), config.runtime.lock_timeout_seconds,
        ) if repository.preflight.cache_enabled else None,
        repository.preflight.model_dump(include={
            "enabled", "steps", "timeout_seconds", "max_output_bytes", "status_context",
        }, exclude={"steps": {"__all__": {"depends_on"}}}),
        *([extra] if extra else []),
    )


def preflight_idempotency_key(
    config: AppConfig, event: ChangeEvent, *, include_generation: bool | None = None,
) -> str:
    """按批次最终 Head 与有效 CI 配置返回幂等键。"""

    return _preflight_head_key(
        config, event.repository_id, event.number, event.current_snapshot.head_sha,
        event.source_generation, include_generation=include_generation,
    )


def _preflight_head_key(
    config: AppConfig, repository_id: str, number: int, sha: str, generation: int,
    *, include_generation: bool | None = None,
) -> str:
    """本地复用与共享状态校验采用同一执行指纹，仍按各自 PR 和代次建键。"""

    if include_generation is None:
        include_generation = config.repository_map()[repository_id].preflight.cancel_superseded
    return stable_hash(
        "preflight-execution-v1",
        repository_id, number, sha, _preflight_execution_fingerprint(config, repository_id),
        # 强推回同一 SHA 时不能复用曾被新提交取消的那次运行。
        *([generation] if include_generation else []),
    )


def _load_reusable_preflight(
    config: AppConfig, store: StateStore, event: ChangeEvent, key: str,
) -> PreflightResult | None:
    """首次命中等效的旧记录时迁移其幂等键，保留运行和事件关联。"""

    cached = store.load_preflight_result(key) or store.restore_preflight_result(key, event)
    if cached is not None:
        return cached
    head = event.current_snapshot.head_sha
    latest = store.latest_event_preflight_key(event.repository_id, event.number, head)
    if latest is None:
        return None
    old_key, revision = latest
    if config.repository_map()[event.repository_id].preflight.cancel_superseded:
        # 默认开关升级前的键不含代次，只有记录本身能证明同一代的终态才可迁移。
        old = store.load_preflight_result(old_key)
        if (old is None or old.source_generation != event.source_generation
                or old.status not in {"success", "failure", "timed_out"}):
            return None
        if old_key == preflight_idempotency_key(config, event, include_generation=False):
            store.migrate_preflight_key(old_key, key)
            return store.load_preflight_result(key)
    if old_key != stable_hash("preflight", event.repository_id, event.number, head, revision):
        return None
    if revision != config.revision:
        version = store.get_config_version(revision)
        if version is None:
            return None
        try:
            previous = ConfigManager.recover_historical_config(config.config_path, version["content"], revision)
            if previous is None or preflight_idempotency_key(previous, event) != key:
                return None
        except (yaml.YAMLError, ValueError, KeyError, OSError):
            # 历史配置缺失或无法验证时，重新执行比猜测结果安全。
            return None
    store.migrate_preflight_key(old_key, key)
    return store.load_preflight_result(key)


def _status_description(result: PreflightResult) -> str:
    """返回适合远端 Commit Status 的简短说明。"""

    if result.status == "success":
        return "本地 CI 全部通过"
    if result.status == "failure":
        suffix = "" if result.exit_code is None else f"，退出码 {result.exit_code}"
        return f"步骤 {result.failed_step or 'unknown'} 失败{suffix}"
    if result.status == "timed_out":
        return f"步骤 {result.failed_step or 'unknown'} 超时"
    if result.status == "superseded":
        return "事件 Head 已更新，本地 CI 已跳过"
    if result.status == "error":
        return "本地 CI 基础设施异常"
    if result.status == "cancelled":
        return "本地 CI 已取消"
    raise ValueError("基础设施异常没有可发布的 Commit Status")


def _bounded_comment_text(value: str, *, limit: int, byte_limit: int | None = None) -> str:
    """保留日志尾部，并按 HTML 转义后的字节数预留其他评论内容的空间。"""

    normalized = ANSI_ESCAPE_PATTERN.sub("", value).strip()
    if byte_limit is not None:
        lower, upper = 0, min(limit, len(normalized))
        while lower < upper:
            middle = (lower + upper + 1) // 2
            candidate = _bounded_comment_text(normalized, limit=middle)
            if len(html.escape(candidate).encode("utf-8")) <= byte_limit:
                lower = middle
            else:
                upper = middle - 1
        limit = lower
    if len(normalized) <= limit:
        return normalized
    return f"…（仅显示末尾 {limit} 个字符）\n{normalized[-limit:] if limit else ''}"


def _close_report_code_fence(value: str) -> str:
    """补齐被截断或模型遗漏的 Markdown 代码围栏，避免吞掉折叠区结束标签。"""

    opened = ""
    for line in value.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if match is None:
            continue
        fence, suffix = match.groups()
        if not opened:
            if fence[0] != "`" or "`" not in suffix:
                opened = fence
        elif fence[0] == opened[0] and len(fence) >= len(opened) and not suffix.strip():
            opened = ""
    return value + (f"\n{opened}" if opened else "")


def _bounded_diagnosis_markdown(value: str, *, byte_limit: int) -> tuple[str, bool]:
    """返回阅读版及是否完整，隔离报告自身的折叠标签。"""

    normalized = re.sub(
        r"</?(?:details|summary)\b[^>]*>",
        lambda match: html.escape(match.group()),
        value.strip(),
        flags=re.IGNORECASE,
    )
    complete = _close_report_code_fence(normalized)
    if len(complete.encode("utf-8")) <= byte_limit:
        return complete, True
    notice = "\n\n> 诊断报告超过评论长度限制，后续内容已截断。"
    # 预留提示和围栏空间，不能在完整评论拼接后直接截断 HTML。
    remaining = max(0, byte_limit - len(notice.encode("utf-8")))
    while remaining > 0:
        excerpt = normalized.encode("utf-8")[:remaining].decode("utf-8", errors="ignore").rstrip()
        excerpt = _close_report_code_fence(excerpt)
        overflow = len(excerpt.encode("utf-8")) - remaining
        if len((excerpt + notice).encode("utf-8")) <= byte_limit:
            return excerpt + notice, False
        remaining = max(0, remaining - max(1, overflow))
    return notice.encode("utf-8")[:max(0, byte_limit)].decode("utf-8", errors="ignore"), False


def _diagnosis_copy_fold(markdown: str) -> str:
    """将脱敏原文放在单个代码块中，供 GitHub 和 GitLab 的原生复制按钮使用。"""

    # 外层围栏长于报告中任何连续的反引号，内部代码块和折叠标签都会按原文显示。
    longest = max((len(match[0]) for match in re.finditer(r"`{3,}", markdown)), default=2)
    fence = "`" * (longest + 1)
    return (
        "\n<details>\n<summary>📋 复制诊断报告（Markdown）</summary>\n\n"
        f"{fence}markdown\n{markdown}\n{fence}\n\n</details>"
    )


def build_failure_comment_body(
    repository,
    result: PreflightResult,
    *,
    redactor: SecretRedactor,
    diagnosis_report: str = "",
    diagnosis_status: str | None = None,
    diagnosis_error: str | None = None,
    log_url: str | None = None,
    log_details: str = "",
    github: bool = False,
) -> str:
    """保留失败摘要和日志，按诊断的实际状态显示进度、报告或异常原因。"""

    status_label = {
        "failure": "未通过",
        "timed_out": "超时",
        "error": "基础设施异常",
    }.get(result.status, result.status)
    marker = stable_hash(
        "preflight-failure-comment",
        repository.id,
        result.number,
    )[:16]
    failed_step = _bounded_comment_text(redactor.text(result.failed_step or "unknown"), limit=200)
    error = _bounded_comment_text(
        redactor.text(result.error or ""),
        limit=2_000,
        byte_limit=8 * 1024,
    )
    raw_output = redactor.text(result.output)
    if github:
        # 先整体脱敏再取最后十二行。单行特别长时还要限制转义后的字节数。
        raw_output = "\n".join(raw_output.rstrip().rsplit("\n", 12)[-12:])
    output = _bounded_comment_text(
        raw_output,
        limit=PREFLIGHT_COMMENT_OUTPUT_CHARS,
        byte_limit=4 * 1024 if github else 36 * 1024,
    )
    sections = [
        f"<!-- teamwork-preflight-failure:{marker} -->",
        "## Teamwork 本地 CI 未通过",
        "",
        f"- 状态：**{html.escape(status_label)}**",
        f"- Head SHA：`{html.escape(result.head_sha)}`",
        f"- 失败步骤：`{html.escape(failed_step)}`",
        "- 退出码："
        + ("—" if result.exit_code is None else f"`{result.exit_code}`"),
    ]
    if error:
        sections.extend([
            "",
            "<details open>",
            "<summary>错误信息</summary>",
            "",
            f"<pre>{html.escape(error)}</pre>",
            "</details>",
        ])
    if github and output:
        sections.extend(["", "**末尾输出**", "", f"<pre>{html.escape(output)}</pre>"])
    elif output:
        sections.extend([
            "",
            "<details>",
            "<summary>末尾输出</summary>",
            "",
            f"<pre>{html.escape(output)}</pre>",
            "</details>",
        ])
    footer = [
        "",
        "> 后续真实 CI 再次失败时会删除本评论并在时间线底部发布最新结果；本地 CI 通过后会自动删除活动失败评论。",
    ]
    if log_details:
        # GitHub 只保留报告链接和使用说明，不将完整日志写入评论。
        sections.extend(["", log_details])
    elif log_url:
        sections.extend(["", f"[查看完整 CI 运行日志]({log_url})"])
    markdown = redactor.text(diagnosis_report).strip()
    if markdown:
        opening = "\n<details>\n<summary>✅ CI 失败诊断报告</summary>\n\n"
        closing = "\n\n</details>"
        fixed = "\n".join([*sections, opening + closing, *footer])
        # 诊断只使用剩余空间，不能挤掉末尾输出、分卷链接或预览说明。
        body_budget = MANAGED_COMMENT_BODY_BYTES if github else PREFLIGHT_COMMENT_BODY_BYTES
        report_budget = body_budget - len(fixed.encode("utf-8"))
        report, complete = _bounded_diagnosis_markdown(markdown, byte_limit=report_budget)
        sections.append(opening + report + closing)
        if complete:
            # 先保证阅读版和原日志不受影响，计入分隔换行后仍能放下全文才附加复制区。
            copy_fold = _diagnosis_copy_fold(markdown)
            if len(f"{report}\n{copy_fold}".encode("utf-8")) <= report_budget:
                sections.append(copy_fold)
    elif repository.preflight.failure_diagnosis_enabled and diagnosis_status == "running":
        # 仅收到 Agent 启动回调后才进入 running，配置开关和排队记录都不能触发占位。
        sections.extend(["", "⏳ **CI 失败诊断中**，完成后将自动更新本评论。"])
    elif repository.preflight.failure_diagnosis_enabled and diagnosis_status in {"failed", "timed_out", "cancelled"}:
        label = {"failed": "异常", "timed_out": "超时", "cancelled": "已取消"}[diagnosis_status]
        sections.extend(["", f"❌ **CI 失败诊断{label}**"])
        if diagnosis_error:
            # 诊断错误来自模型或工具，按纯文本展示，限制转义后的实际长度。
            reason = _bounded_comment_text(redactor.text(diagnosis_error), limit=400, byte_limit=1024)
            sections.extend(["", f"<pre>{html.escape(reason)}</pre>"])
    return "\n".join([*sections, *footer])


class PreflightExecutor:
    """准备隔离 worktree、执行 CI，并持久化可复用结果。"""

    def __init__(self, config: AppConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        self.shutdown = asyncio.Event()
        self.repositories = config.repository_map()

    async def _append_log(
        self,
        run_id: str,
        payload: str | dict[str, object],
        *,
        stream: str = "system",
        event_type: str = "message",
    ) -> None:
        """追加 CI 实时日志，日志故障不应覆盖实际检查结果。"""

        try:
            await asyncio.to_thread(
                self.store.append_preflight_log,
                run_id,
                stream=stream,
                event_type=event_type,
                payload=payload,
            )
        except Exception as exc:
            # 步骤输出写满是明确的主机故障。其余日志异常不改变命令结论。
            if event_type == "output" and is_disk_full_error(exc):
                raise

    async def _set_remote_status(
        self,
        repository,
        sha: str,
        *,
        state: str,
        description: str,
        run_id: str | None = None,
        ref: str | None = None,
        source_project: str | None = None,
        number: int | None = None,
        target: CommitStatusTarget | None = None,
        attachment_attempt: int | None = None,
        superseded: bool = False,
    ) -> CommitStatusTarget | None:
        """状态回写不执行上传，补链接与正常回写共用锁并核对运行版本。"""

        provider_config = self.config.providers[repository.provider]
        context = repository.preflight.status_context
        lock_key = f"preflight-status:{repository.id}:{number}:{context}"
        github_key = None
        if provider_config.kind == "github":
            # GitHub 按项目、提交和不区分大小写的上下文共享状态，PR 编号不参与定位。
            github_key = stable_hash(
                provider_config.base_url.rstrip("/").casefold(), repository.project.casefold(),
                sha.lower(), context.casefold(),
            )
            lock_key = f"preflight-status:github:{github_key}"
        async with ResourceLease(
            self.store, [lock_key],
            f"preflight-status:{uuid.uuid4()}", repository_id=repository.id, ttl_seconds=self.config.runtime.lock_ttl_seconds,
            timeout_seconds=self.config.runtime.lock_timeout_seconds,
        ) as lease:
            if github_key and number is not None and state in {"pending", "running"}:
                evidence = await asyncio.to_thread(
                    self.store.other_pr_github_terminal, github_key, number, sha, repository.id, self.config.revision,
                )
                if evidence:
                    other_number, generation, previous_key = evidence
                    # 同名检查可能更换过命令。只有当前配置仍能复用那次结论时才省略等待状态。
                    if previous_key == _preflight_head_key(self.config, repository.id, other_number, sha, generation):
                        return None
            if attachment_attempt is not None:
                current = await asyncio.to_thread(self.store.get_preflight_run, run_id)
                latest = await asyncio.to_thread(self.store.latest_preflight_run_id, repository.id, number)
                generation = await asyncio.to_thread(self.store.source_generation, repository.id, number)
                if (current is None or latest != run_id or current["attempts"] != attachment_attempt
                    or current["status"] in {"running", "waiting_for_space"} or not current["status_published"]
                    or (generation is not None and generation != current["source_generation"])):
                    return None
            upload = await asyncio.to_thread(self.store.get_preflight_log_upload, run_id) if run_id else None
            target_url = upload["url"] if upload and upload["status"] == "completed" and state not in {"pending", "running"} else ""
            if provider_config.kind == "github" and not target_url and run_id:
                # 日志尚未发布时使用 PR 原生地址，不能暴露管理员后台入口。
                run = await asyncio.to_thread(self.store.get_preflight_run, run_id)
                target_url = (run.get("change_request_url") or "") if run else ""
            async with create_provider(
                repository.provider, provider_config, self.config.scanner,
                token=resolve_provider_token(self.config, provider_config, repository),
            ) as remote:
                if github_key and superseded:
                    # 仅允许结束本次运行实际发布的等待状态，避免为已有使用者发起远端查询。
                    if not isinstance(remote, GitHubProvider) or not target or not target.github_status_id:
                        return None
                    if await asyncio.to_thread(self.store.github_head_in_use, repository.id, sha):
                        return None
                    # 限制分页与网络重试的总等待时间，不能长期占用共享状态租约。
                    async with asyncio.timeout(provider_config.request_timeout_seconds):
                        if not await remote.can_cancel_pending_status(repository, sha, context, target.github_status_id):
                            return None
                    # 远端查询期间扫描器可能已发现新的 PR，或原 PR 已强推回来。
                    if await asyncio.to_thread(self.store.github_head_in_use, repository.id, sha) or lease.lost:
                        return None
                github_link = github_key is not None and attachment_attempt is not None
                if github_link and (not target or not target.github_status_id):
                    # 旧记录缺少可核验的状态 ID，保留已发布的 PR 报告并继续本 PR 的清理。
                    return target
                if github_link and state in {"failure", "error"} and repository.preflight.publish_failure_comment:
                    records = await asyncio.to_thread(
                        self.store.list_managed_comments, repository_id=repository.id, number=number,
                        namespace="preflight", slot=repository.preflight.status_context,
                    )
                    if records and records[-1]["source_head_sha"] == sha:
                        report_url = await remote.change_request_comment_url(
                            repository, number, str(records[-1]["remote_comment_id"]),
                        )
                        target_url = report_url or target_url
                if github_link:
                    # GitHub 补链会新增状态。在同一把共享锁内，最后核对该位置仍属于本次终态。
                    async with asyncio.timeout(provider_config.request_timeout_seconds):
                        owned = await remote.owns_commit_status(
                            repository, sha, context, target.github_status_id, state,
                        )
                    if lease.lost:
                        raise RuntimeError("核对 GitHub 补链权限期间共享状态租约失效")
                    if owned is not True:
                        # 门禁已易主。原目标仍代表本次已发布的终态，报告和评论照常生效。
                        return target
                published = await remote.set_commit_status(
                    repository, sha, state=state, context=context,
                    description=description, target_url=target_url, ref=ref,
                    source_project=source_project, number=number, target=target,
                )
                if github_link and run_id and published is not None:
                    # 诊断完成后可能再次补链，届时只允许更新刚刚写入的新 ID。
                    await asyncio.to_thread(self.store.set_preflight_status_target, run_id, published)
                elif github_key and run_id and state in {"success", "failure"}:
                    await asyncio.to_thread(self.store.remember_github_terminal, run_id, github_key)
                return published

    async def _queue_log_delivery(self, repository, result: PreflightResult) -> None:
        """只做本地入队，附件传输由独立后台任务处理。"""

        kind = self.config.providers[repository.provider].kind
        try:
            if kind == "github" and result.status not in {"failure", "timed_out", "error"}:
                # 前台删评失败时，即使没有附件也要让后台继续清理当前检查的评论。
                if result.status != "success" or result.number is None or not await asyncio.to_thread(
                    self.store.needs_github_log_cleanup, repository.id, result.number, ARTIFACT_LAYOUT,
                    status_context=repository.preflight.status_context,
                ):
                    return
            await asyncio.to_thread(
                self.store.enqueue_preflight_log_delivery, result.run_id,
                cleanup_only=kind == "github" and result.status == "success",
            )
        except Exception as exc:
            await self._append_log(result.run_id, f"CI 附件任务入队失败：{type(exc).__name__}",
                                   stream="stderr", event_type="log_upload_error")

    async def deliver_log_attachment(self, run_id: str, ci_attempt: int) -> str:
        """后台上传完成后只补充原终态的链接，旧执行不覆盖新状态或评论。"""

        run = await asyncio.to_thread(self.store.get_preflight_run, run_id)
        if run is None or run["attempts"] != ci_attempt or run["status"] in {"running", "waiting_for_space"}:
            return "obsolete"
        repository = self.repositories.get(run["repository_id"])
        if repository is None:
            return "obsolete"
        latest = await asyncio.to_thread(self.store.latest_preflight_run_id, repository.id, run["number"])
        if latest != run_id:
            return "obsolete"
        provider_config = self.config.providers[repository.provider]
        github = provider_config.kind == "github"
        report_only = run["github_report_only"]
        if report_only and (not github or run["status"] != "error"):
            return "obsolete"
        if github and (
            run["trigger_source"] != "event" or run["number"] is None or not (run["status_published"] or report_only)
            or run["status"] not in {"success", "failure", "timed_out", "error"}
            or (run["status"] == "error" and run["attempts"] <= self.config.runtime.event_retry_count)
        ):
            # 取消、手动运行和仍在重试的异常不触发发布或清理。
            return "obsolete"
        if github and run["status"] == "success" and not await asyncio.to_thread(
            self.store.needs_github_log_cleanup, repository.id, run["number"], ARTIFACT_LAYOUT,
            status_context=repository.preflight.status_context,
        ):
            return "obsolete"
        result = PreflightResult.model_validate(run)
        async with create_provider(
            repository.provider, provider_config, self.config.scanner,
            token=resolve_provider_token(self.config, provider_config, repository),
        ) as remote:
            if github:
                if result.status == "success":
                    # 前台清理评论若曾失败，在此重试，评论清理完成后才能撤下日志。
                    await self._sync_failure_comment(repository, result)
                    return await clean_github_log_history(self.store, repository, run, remote)
                delivery = run["log_delivery"] or {}
                if delivery.get("cleanup_only"):
                    return await clean_github_log_history(self.store, repository, run, remote)
                try:
                    url = await ensure_github_log_report(self.config, self.store, repository, run, remote)
                except Exception:
                    # 上传故障只更新原评论的提示，保留异常给后台队列重试。
                    await self._sync_failure_comment(
                        repository, result, replace_existing=False, update_existing=True, ci_attempt=ci_attempt,
                    )
                    raise
                if not url:
                    return "obsolete"
                await self._sync_failure_comment(
                    repository, result, replace_existing=False, update_existing=True, ci_attempt=ci_attempt,
                )
                # 报告和评论只属于本 PR，补链接也不能改写另一 PR 的共享门禁。
                if (not report_only and result.remote_status_target is not None
                        and not await self._link_log_status(repository, result, ci_attempt)):
                    return "obsolete"
                if delivery:
                    await asyncio.to_thread(
                        self.store.mark_preflight_cleanup_only, run_id, ci_attempt, delivery["revision"],
                    )
                return await clean_github_log_history(self.store, repository, run, remote)
            url = await ensure_gitlab_log_upload(self.config, self.store, repository, run_id, remote)
        if result.status in {"failure", "timed_out", "error"}:
            diagnosis = await asyncio.to_thread(self.store.get_preflight_diagnosis, run_id)
            # GitLab 附件与诊断分别完成。即使附件不可用，也不能让终态停留在“诊断中”。
            terminal = diagnosis and diagnosis["status"] in {"completed", "failed", "timed_out", "cancelled"}
            if (url and result.status != "error") or terminal:
                await self._sync_failure_comment(
                    repository, result, replace_existing=False, update_existing=True, ci_attempt=ci_attempt,
                )
        if not url:
            return "failed"
        return "completed" if await self._link_log_status(repository, result, ci_attempt) else "obsolete"

    async def _link_log_status(self, repository, result: PreflightResult, ci_attempt: int) -> bool:
        """只给仍然有效的 CI 终态补链，便于确认新入口生效后再清理旧卷。"""

        if result.remote_status_target is None:
            raise RuntimeError("缺少本次 CI 的固定状态位置，不能猜测流水线补发附件链接")
        target = await self._set_remote_status(
            repository, result.head_sha, state={"timed_out": "failure"}.get(result.status, result.status),
            description=_status_description(result), run_id=result.run_id, number=result.number,
            target=result.remote_status_target, attachment_attempt=ci_attempt,
        )
        return target is not None

    async def _sync_failure_comment(
        self,
        repository,
        result: PreflightResult,
        *,
        replace_existing: bool = True,
        update_existing: bool = False,
        ci_attempt: int | None = None,
    ) -> None:
        """维护当前 PR 的单条活动 CI 失败评论。"""

        github_success = result.status == "success" and self.config.providers[repository.provider].kind == "github"
        if result.number is None or (not repository.preflight.publish_failure_comment and not github_success):
            return
        service = ManagedCommentService(self.config, self.store)
        slot = repository.preflight.status_context
        if result.status == "success":
            current_generation = await asyncio.to_thread(
                self.store.source_generation,
                repository.id,
                result.number,
            )
            if (
                current_generation is not None
                and result.source_generation < current_generation
            ):
                return
            deleted = await service.delete_all(
                repository_id=repository.id,
                number=result.number,
                namespace="preflight",
                slot=slot,
                preflight_run_id=result.run_id if github_success else None,
            )
            if deleted:
                await self._append_log(
                    result.run_id,
                    f"本地 CI 已通过，已删除 {deleted} 条活动失败评论",
                    event_type="comment_deleted",
                )
            return
        if result.status not in {"failure", "timed_out"} and not (update_existing and result.status == "error"):
            return

        provider_config = self.config.providers[repository.provider]
        token = resolve_provider_token(self.config, provider_config, repository)
        upload = await asyncio.to_thread(self.store.get_preflight_log_upload, result.run_id)
        github = provider_config.kind == "github"
        secrets = resolve_repository_process_environment(self.config, repository, result.run_id).secret_values if github else ()
        body = build_failure_comment_body(
            repository,
            result,
            redactor=SecretRedactor((*secrets, token)),
            github=github,
            log_details=github_log_details(upload) if github else "",
            log_url=upload["url"] if not github and upload and upload["status"] == "completed" else None,
        )
        synced = await service.publish_latest(
            repository_id=repository.id,
            number=result.number,
            namespace="preflight",
            slot=slot,
            source_generation=result.source_generation,
            source_head_sha=result.head_sha,
            body=body,
            replace_existing=replace_existing,
            update_existing=update_existing,
            preflight_run_id=result.run_id if update_existing else None,
            preflight_attempt=ci_attempt,
            refresh_preflight_body=update_existing,
        )
        if synced["action"] in {"preserved", "obsolete"}:
            return
        if update_existing:
            # 日志队列也会合并诊断，补发成功后清掉先前的评论同步错误。
            await asyncio.to_thread(self.store.set_preflight_diagnosis_comment_error, result.run_id, None)
        action = {
            "created": "创建",
            "replaced": "刷新",
            "updated": "更新",
        }[str(synced["action"])]
        await self._append_log(
            result.run_id,
            f"已{action}本地 CI 活动失败评论",
            event_type="comment_synced",
        )

    async def _sync_failure_comment_safely(
        self,
        repository,
        result: PreflightResult,
        *,
        replace_existing: bool = True,
        ci_attempt: int | None = None,
    ) -> None:
        """隔离评论写回错误，确保平台权限问题不篡改 CI 真实终态。"""

        try:
            await self._sync_failure_comment(
                repository,
                result,
                replace_existing=replace_existing,
                update_existing=result.github_report_only,
                ci_attempt=ci_attempt,
            )
        except Exception as exc:
            provider_config = self.config.providers[repository.provider]
            token = resolve_provider_token(self.config, provider_config, repository)
            error = SecretRedactor((token,)).text(str(exc))
            await self._append_log(
                result.run_id,
                f"本地 CI 评论写回失败：{error}",
                stream="stderr",
                event_type="comment_error",
            )

    async def _publish_terminal_result(
        self,
        repository,
        result: PreflightResult,
        *,
        replace_existing_comment: bool = True,
        ref: str | None = None,
        source_project: str | None = None,
    ) -> PreflightResult:
        """只发布代码门禁终态；写回失败时保留本地真实结论。"""

        if result.status == "superseded" or (
            result.status in {"error", "cancelled"} and result.remote_status_target is None
        ):
            return result

        remote_state = {
            "success": "success",
            "failure": "failure",
            "timed_out": "failure",
            "error": "error",
            "cancelled": "cancelled",
        }[result.status]
        status_error: Exception | None = None
        try:
            target = await self._set_remote_status(
                repository,
                result.head_sha,
                state=remote_state,
                description=_status_description(result),
                run_id=result.run_id,
                ref=ref,
                source_project=source_project,
                number=result.number,
                target=result.remote_status_target,
            )
            if target is not None:
                result = result.model_copy(update={"remote_status_target": target})
                await asyncio.to_thread(self.store.set_preflight_status_target, result.run_id, target)
        except Exception as exc:
            status_error = exc
        else:
            await asyncio.to_thread(
                self.store.mark_preflight_status_published,
                result.run_id,
            )
        # 归档结果只补发平台状态，避免用已清空的输出重建评论或附件。
        if not result.history_expired:
            await self._sync_failure_comment_safely(
                repository,
                result,
                replace_existing=replace_existing_comment,
            )
        if status_error is not None:
            return result.model_copy(update={
                "status": "error", "error": f"本地 CI 已完成，但提交状态回写失败：{status_error}",
            })
        if not result.history_expired:
            await self._queue_log_delivery(repository, result)
        return result.model_copy(update={"status_published": True})

    async def _verify_rerun_target(self, repository: RepositoryConfig, event: ChangeEvent, token: str) -> None:
        """关闭后 Git 引用仍可能存在，强制重跑在发布等待状态前单独复核平台详情。"""

        provider = self.config.providers[repository.provider]
        github = provider.kind == "github"
        project = quote(repository.project, safe="/" if github else "")
        path = (f"repos/{project}/pulls/{event.number}" if github
                else f"projects/{project}/merge_requests/{event.number}")
        async with create_provider(repository.provider, provider, self.config.scanner, token=token) as remote:
            detail = await remote.get_json(path)
        if not isinstance(detail, dict):
            raise ValueError("无法确认 MR / PR 的实时状态")
        state = detail.get("state")
        if state in ("closed", "merged") or (github and detail.get("merged") is True):
            raise PreflightRerunConflict("MR / PR 已关闭或合并，跳过本次强制重跑")
        if state != ("open" if github else "opened"):
            raise ValueError("无法确认 MR / PR 的实时开放状态")
        source = detail.get("head") if github else detail
        head = source.get("sha") if isinstance(source, dict) else None
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", head):
            raise ValueError("无法确认 MR / PR 的实时源提交")
        expected = event.current_snapshot.head_sha
        if head.lower() != expected.lower():
            raise WorkspaceSnapshotSuperseded(expected, head)

    async def ensure_passed(
        self, event: ChangeEvent, *, event_ids: tuple[str, ...] | None = None,
        replacement_check: Callable[[], ChangeEvent | None] | None = None,
    ) -> PreflightResult:
        """立即关联受门禁约束的事件，再复用结果或执行当前 Head 的 CI。"""

        linked_event_ids = event_ids if event_ids is not None else (event.id,)
        repository = self.repositories[event.repository_id]
        provider_config = self.config.providers[repository.provider]
        snapshot = event.current_snapshot
        key = preflight_idempotency_key(self.config, event)
        # 普通手动回放可以检查历史快照。强制重跑只针对当前源版本。
        rerun_of = event.preflight_rerun_of if event.origin == "manual" else None
        watch_head = repository.preflight.cancel_superseded and (event.origin == "scanner" or bool(rerun_of))
        # 仅自动扫描可以替代运行中的检查。手动回放和强制重跑沿用原来的源版本保护。
        if event.origin != "scanner":
            replacement_check = None
        watch_ci = watch_head or replacement_check is not None
        superseded = asyncio.Event()
        newer_head: str | None = None
        replacement: ChangeEvent | None = None

        async def check_head() -> None:
            """使用扫描器已入库的代次，不向平台轮询。"""

            nonlocal newer_head, replacement
            if superseded.is_set():
                return
            if watch_head:
                newer_head = await asyncio.to_thread(
                    self.store.newer_source_head, repository.id, event.number, event.source_generation,
                )
            if not newer_head and replacement_check:
                replacement = await asyncio.to_thread(replacement_check)
            if newer_head or replacement:
                superseded.set()

        async def monitor_head() -> None:
            """缓存锁、Git、归档和子进程只检查内存标记，避免高频访问 SQLite。"""

            while not superseded.is_set():
                await asyncio.sleep(1)
                await check_head()

        async def reuse_archive(result: PreflightResult) -> PreflightResult:
            """复用已过期的本地结论，待发布的终态仍须写回原目标。"""

            reused = result.model_copy(update={"reused": True, "source_generation": event.source_generation})
            if superseded.is_set():
                return reused.model_copy(update={"status": "superseded"})
            # 耗尽凭据只用于维持本地重试上限，不能将基础设施异常补发为测试失败。
            if result.status == "error" or result.status_published:
                return reused
            # 关闭自动取消时幂等键不区分代次，强推回原 SHA 也不能补写旧流水线。
            generation = await asyncio.to_thread(self.store.source_generation, repository.id, event.number)
            if result.source_generation != event.source_generation or generation not in (None, event.source_generation):
                return reused.model_copy(update={"status": "superseded"})
            if provider_config.kind == "gitlab" and result.remote_status_target is None:
                # 旧版凭据无法还原原流水线。GitHub 的回写位置由仓库、SHA 和状态名称唯一确定。
                return reused.model_copy(update={
                    "status": "error", "error": "旧版 CI 归档缺少原 GitLab 状态回写目标，无法安全补发终态",
                })
            return await self._publish_terminal_result(
                repository, reused, ref=snapshot.source_branch, source_project=snapshot.source_project,
            )

        await asyncio.to_thread(self.store.recover_deferred_preflights)
        await check_head()
        force = rerun_of and await asyncio.to_thread(self.store.preflight_rerun_pending, event)
        cached = None if force else await asyncio.to_thread(
            _load_reusable_preflight, self.config, self.store, event, key,
        )
        if cached is not None and cached.status != "error":
            # 状态回写和评论同步也可能耗时，复用关系必须先对当前事件可见。
            await asyncio.to_thread(
                self.store.link_events_to_preflight, linked_event_ids, cached.run_id, reused=True,
            )
            if cached.history_expired:
                return await reuse_archive(cached)
            cached = cached.model_copy(
                update={"source_generation": event.source_generation}
            )
            if superseded.is_set():
                return cached.model_copy(update={"status": "superseded", "reused": True})
            if cached.status == "waiting_for_space":
                if cached.disk_wait:
                    await asyncio.to_thread(
                        self.store.park_preflight_for_disk, cached.run_id, cached.disk_wait,
                    )
                return cached.model_copy(update={"reused": True})
            if cached.status == "superseded":
                return cached.model_copy(update={"reused": True})
            if cached.status_published:
                await self._sync_failure_comment_safely(
                    repository,
                    cached,
                    replace_existing=False,
                )
                await self._queue_log_delivery(repository, cached)
                return cached.model_copy(update={"reused": True})
            published = await self._publish_terminal_result(
                repository,
                cached,
                replace_existing_comment=False,
                ref=snapshot.source_branch,
                source_project=snapshot.source_project,
            )
            return published.model_copy(update={"reused": True})

        proposed_run_id = str(uuid.uuid4())
        reservation = await asyncio.to_thread(
            self.store.begin_preflight_run,
            proposed_run_id=proposed_run_id,
            idempotency_key=key,
            event_id=event.id,
            repository_id=repository.id,
            number=event.number,
            head_sha=snapshot.head_sha,
            source_generation=event.source_generation,
            config_revision=self.config.revision,
            max_attempts=self.config.runtime.event_retry_count + 1,
            restart_exhausted_error=event.origin == "manual",
            rerun_of=rerun_of if force else None,
            event_ids=linked_event_ids,
        )
        if reservation is None:
            current = await asyncio.to_thread(self.store.load_preflight_result, key)
            if current is not None:
                await asyncio.to_thread(
                    self.store.link_events_to_preflight, linked_event_ids, current.run_id, reused=True,
                )
                if current.history_expired:
                    return await reuse_archive(current)
                return current.model_copy(
                    update={
                        "reused": True,
                        "source_generation": event.source_generation,
                    }
                )
            return PreflightResult(
                run_id=proposed_run_id,
                repository_id=repository.id,
                number=event.number,
                head_sha=snapshot.head_sha,
                source_generation=event.source_generation,
                status="error",
                error="无法创建或读取 Preflight 运行记录",
            )

        result: PreflightResult
        remote_status_target: CommitStatusTarget | None = None
        remote_status_started = False
        disk_full_output = False
        disk_write_error: str | None = None
        output_tail = ""
        started = time.monotonic()
        performance: dict[str, Any] = {"queue_only_seconds": 0.0}
        monitor = asyncio.create_task(monitor_head()) if watch_ci else None
        try:
            if replacement:
                raise WorkspaceCancelled("已有无法复用本次 CI 的更新事件")
            if newer_head:
                raise WorkspaceSnapshotSuperseded(snapshot.head_sha, newer_head)
            await asyncio.to_thread(
                self.store.set_preflight_phase,
                reservation.run_id,
                "preparing",
                branch=snapshot.source_branch,
            )
            await self._append_log(
                reservation.run_id,
                "正在准备 MR / PR 临时工作区\n",
            )
            await asyncio.to_thread(
                self.store.initialize_preflight_steps,
                reservation.run_id,
                (
                    {
                        "name": step.name,
                        "command": list(step.command),
                        "timeout_seconds": step.timeout_seconds,
                    }
                    for step in [*repository.preflight.prepare_steps, *repository.preflight.steps]
                ),
            )

            async def record_step(update: PreflightStepUpdate) -> bool | None:
                """把执行器产生的步骤变化写入共享状态库。"""

                return await asyncio.to_thread(
                    self.store.update_preflight_step,
                    reservation.run_id,
                    update.step_index,
                    status=update.status,
                    timeout_seconds=update.timeout_seconds,
                    exit_code=update.exit_code,
                    concurrency_limit=update.concurrency_limit,
                    performance=performance.copy() if update.status == "running" else None,
                    error=update.error,
                )

            async def record_output(chunk: str) -> None:
                """持续保存合并后的 stdout / stderr 输出。"""

                nonlocal disk_full_output, output_tail, disk_write_error
                # 跨输出块识别空间错误，不依赖可能已截断的末尾日志。
                output_tail = (output_tail + chunk)[-131072:]
                disk_full_output = disk_full_output or is_disk_full_error(output_tail)
                if disk_write_error:
                    return
                try:
                    await self._append_log(
                        reservation.run_id, chunk, stream="stdout", event_type="output",
                    )
                except Exception as exc:
                    # 标题失败时直接阻止启动。子进程输出读取器会隔离回调异常，由取消检查负责收尾。
                    if is_disk_full_error(exc):
                        disk_write_error = f"CI 日志写入失败：{exc}"
                    raise

            def record_git_progress(git_event: GitProgressEvent) -> None:
                """从 Git 工作线程写入脱敏阶段，不保存认证和命令输出。"""

                try:
                    self.store.append_preflight_log(
                        reservation.run_id,
                        stream="system",
                        event_type="git_progress",
                        payload=git_event.as_dict(),
                    )
                except Exception:
                    pass

            manager = temporary_change_request_worktree(
                provider_config,
                repository,
                snapshot,
                timeout_seconds=self.config.runtime.git_timeout_seconds,
                initialization_timeout_seconds=(
                    self.config.runtime.repository_initialization_timeout_seconds
                ),
                progress_callback=record_git_progress,
                # 扫描可能落后于推送。强制重跑的首次检出及基础设施重试都要核对实时引用。
                require_current_head=bool(rerun_of),
                **({"cancel_check": superseded.is_set} if watch_ci else {}),
            )
            git_credentials = GitCredentialContext(
                resolve_provider_token(self.config, provider_config, repository),
                provider_kind=provider_config.kind,
            ).start()
            repository_process_environment = resolve_repository_process_environment(
                self.config,
                repository,
                reservation.run_id,
            )
            ci_git_environment = (
                {
                    provider_config.token_env: git_credentials.token,
                    **git_credentials.environment,
                }
                if provider_config.token_env
                in repository_process_environment.process_values
                else None
            )
            checkout: Path | None = None
            cache_usage = RepositoryCacheUsage(
                repository_cache_root(self.config, repository) if repository.preflight.cache_enabled else None,
                timeout_seconds=self.config.runtime.lock_timeout_seconds,
                cancel_check=superseded.is_set if watch_ci else None,
            )
            try:
                await cache_usage.__aenter__()
                checkout = await asyncio.to_thread(manager.__enter__)
                if rerun_of and not superseded.is_set():
                    await self._verify_rerun_target(repository, event, git_credentials.token)
                # 检出可能在监视器两次检查之间完成，发布等待状态前再核对一次。
                await check_head()
                if replacement:
                    raise WorkspaceCancelled("已有无法复用本次 CI 的更新事件")
                if newer_head:
                    raise WorkspaceSnapshotSuperseded(snapshot.head_sha, newer_head)
                remote_status_target = await self._set_remote_status(
                    repository,
                    snapshot.head_sha,
                    state="pending",
                    description="本地 CI 等待执行",
                    run_id=reservation.run_id,
                    ref=snapshot.source_branch,
                    source_project=snapshot.source_project,
                    number=event.number,
                )
                remote_status_started = True
                if remote_status_target is not None:
                    await asyncio.to_thread(
                        self.store.set_preflight_status_target, reservation.run_id, remote_status_target,
                    )
                    await self._append_log(
                        reservation.run_id, remote_status_target.model_dump(), event_type="remote_status_target",
                    )
                cache_environment: dict[str, str] = {}
                cache_path: str | None = None
                if repository.preflight.cache_enabled:
                    cache_root = repository_cache_root(self.config, repository)
                    cache_environment = await asyncio.to_thread(
                        build_repository_cache_environment,
                        cache_root,
                    )
                    cache_path = str(cache_root.expanduser().resolve())
                    await self._append_log(
                        reservation.run_id,
                        f"已启用仓库级依赖缓存：{cache_path}\n",
                    )
                await asyncio.to_thread(
                    self.store.set_preflight_phase,
                    reservation.run_id,
                    "running_steps",
                    cache_path=cache_path,
                )
                with temporary_directory(
                    prefix="teamwork-preflight-home-"
                ) as home:
                    running_target = await self._set_remote_status(
                        repository, snapshot.head_sha, state="running", description="本地 CI 正在运行",
                        run_id=reservation.run_id,
                        ref=snapshot.source_branch, source_project=snapshot.source_project,
                        number=event.number, target=remote_status_target,
                    )
                    if provider_config.kind == "github":
                        # running 在 GitHub 会创建另一条 pending，收尾时必须匹配最新一次 POST。
                        remote_status_target = running_target
                    performance["setup_seconds"] = time.monotonic() - started
                    outcome = await run_ci_pipeline(
                        self.config, repository,
                        performance=performance,
                        publish_queue=lambda seconds, start: self.store.update_preflight_queue(
                            reservation.run_id, reservation.attempts, seconds, start,
                        ),
                        publish_peak=lambda peak: self.store.update_preflight_peak(
                            reservation.run_id, reservation.attempts, peak,
                        ),
                        secrets=(*repository_process_environment.secret_values, git_credentials.token),
                        scope=(event.number, snapshot.source_project), target_branch=snapshot.target_branch,
                        cancel_check=lambda: bool(disk_write_error) or superseded.is_set(),
                        cwd=checkout,
                        environment=build_preflight_environment(
                            home=home,
                            cache_environment=cache_environment,
                            git_environment=ci_git_environment,
                        ),
                        on_step_update=record_step,
                        on_output=record_output,
                    )
            finally:
                cleanup = time.monotonic()
                try:
                    if checkout is not None:
                        await asyncio.to_thread(manager.__exit__, None, None, None)
                finally:
                    await cache_usage.__aexit__()
                    git_credentials.close()
                    performance["cleanup_seconds"] = time.monotonic() - cleanup
            result = PreflightResult(
                run_id=reservation.run_id,
                repository_id=repository.id,
                number=event.number,
                head_sha=snapshot.head_sha,
                source_generation=event.source_generation,
                status=outcome.status,
                failed_step=outcome.failed_step,
                exit_code=outcome.exit_code,
                output=outcome.output,
                error=outcome.error,
            )
        except (LockCancelledError, WorkspaceCancelled):
            result = PreflightResult(
                run_id=reservation.run_id, repository_id=repository.id, number=event.number,
                head_sha=snapshot.head_sha, source_generation=event.source_generation,
                status="cancelled", error="用户取消了等待依赖缓存的 Preflight",
            )
        except (WorkspaceSnapshotSuperseded, PreflightRerunConflict) as exc:
            result = PreflightResult(
                run_id=reservation.run_id,
                repository_id=repository.id,
                number=event.number,
                head_sha=snapshot.head_sha,
                source_generation=event.source_generation,
                status="superseded",
                error=str(exc),
            )
        except Exception as exc:
            if is_disk_full_error(exc):
                disk_write_error = disk_write_error or str(exc)
            result = PreflightResult(
                run_id=reservation.run_id,
                repository_id=repository.id,
                number=event.number,
                head_sha=snapshot.head_sha,
                source_generation=event.source_generation,
                status="error",
                error=str(exc),
            )

        finally:
            if monitor is not None:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)

        # 最后一次代次查询也可能遇到存储故障，仍须结算已占用的名额。
        try:
            await check_head()
        except Exception as exc:
            if is_disk_full_error(exc):
                disk_write_error = disk_write_error or str(exc)
            result = result.model_copy(update={"status": "error", "error": str(exc)})
        if disk_write_error and result.status != "superseded":
            result = result.model_copy(update={"status": "error", "error": disk_write_error})
        if superseded.is_set() and result.status != "superseded":
            result = result.model_copy(update={
                "status": "superseded",
                "error": ("跨轮去重，更新事件无法复用本次 CI，已停止旧检查" if replacement
                          else "已有新提交，旧版 CI 已停止"),
            })
        result = result.model_copy(update={"remote_status_target": remote_status_target})
        explicit_disk_error = bool(disk_write_error) or is_disk_full_error(result.error or "")
        if result.status in {"error", "failure"} and (
            explicit_disk_error or disk_full_output or is_disk_full_error(result.output)
        ):
            wait = await asyncio.to_thread(probe_disk_space, preflight_disk_paths(self.config, repository))
            # 命令输出可能包含测试预期文本，必须与真实低空间交叉确认。
            if explicit_disk_error or any(
                volume.free_bytes is not None and volume.free_bytes < wait.required_bytes
                for volume in wait.volumes
            ):
                result = result.model_copy(update={
                    "status": "waiting_for_space", "disk_wait": wait.model_dump(),
                })
        # 已经走过状态发布阶段但被共享终态保护，区别于检出失败或实际写回失败。
        # 仅当最终重试也失败才允许单独发布报告，不能伪造 status_published。
        if (provider_config.kind == "github" and result.status == "error"
                and remote_status_started and remote_status_target is None
                and reservation.attempts > self.config.runtime.event_retry_count):
            result = result.model_copy(update={"github_report_only": True})
        # 记录具体替代事件，列表可以区分源提交过期和跨轮去重。
        if replacement:
            performance["replacement_event_id"] = replacement.id
        settled = await settle_preflight_run(
            self.store, result, performance, config=self.config, repository=repository,
            started_at=reservation.started_at, stop=self.shutdown, release_key=replacement is not None,
        )
        if settled is None:
            # 保持事件归属，补交事务会原子转入磁盘等待。旧源事件仍按已替代结束。
            if result.status in {"superseded", "cancelled"}:
                return result
            return result.model_copy(update={"status": "waiting_for_space", "output": ""})
        result = settled
        # 先结算再追加说明。日志持续不可用时，也不能覆盖已落库的结果或阻断等待流程。
        with suppress(Exception):
            if result.status == "superseded":
                await self._append_log(result.run_id, result.error or "", event_type="superseded")
            elif result.status in {"error", "waiting_for_space"} and result.error:
                await self._append_log(
                    result.run_id, f"Preflight 基础设施错误：{result.error}\n", stream="stderr", event_type="error",
                )
        with suppress(Exception):
            await self._append_log(
                reservation.run_id,
                {
                    "status": result.status,
                    "failed_step": result.failed_step,
                    "exit_code": result.exit_code,
                    "error": result.error,
                },
                event_type="disk_wait" if result.status == "waiting_for_space" else "completed",
            )
        if result.status == "waiting_for_space":
            # 已发布的运行状态改为等待；通知失败不能使资源等待消耗普通重试。
            if remote_status_started:
                try:
                    await self._set_remote_status(
                        repository, snapshot.head_sha, state="pending",
                        description="本地 CI 等待磁盘空间恢复", run_id=reservation.run_id,
                        ref=snapshot.source_branch, source_project=snapshot.source_project,
                        number=event.number, target=remote_status_target,
                    )
                except Exception:
                    LOGGER.exception("CI %s 磁盘等待状态回写失败，保留本地等待", reservation.run_id)
            return result
        if result.status == "superseded":
            # GitLab 收尾原流水线，GitHub 还须在共享租约内确认旧状态无人使用。
            github = provider_config.kind == "github"
            if github and (not remote_status_target or not remote_status_target.github_status_id):
                return result
            if remote_status_started and (replacement or (newer_head and newer_head != snapshot.head_sha)):
                try:
                    await self._set_remote_status(
                        repository, snapshot.head_sha, state="cancelled",
                        description=("跨轮去重，旧版 CI 已停止" if replacement else
                                     "源分支已有新提交，旧版 CI 已取消" if github else "已有新提交，旧版 CI 已停止"),
                        run_id=reservation.run_id, ref=snapshot.source_branch, source_project=snapshot.source_project,
                        number=event.number, target=remote_status_target, superseded=True,
                    )
                except Exception:
                    LOGGER.exception("旧版 CI %s 取消状态回写失败", reservation.run_id)
            return result
        if result.github_report_only:
            await self._sync_failure_comment_safely(
                repository, result, replace_existing=False, ci_attempt=reservation.attempts,
            )
            await self._queue_log_delivery(repository, result)
            return result
        return await self._publish_terminal_result(
            repository,
            result,
            ref=snapshot.source_branch,
            source_project=snapshot.source_project,
        )
