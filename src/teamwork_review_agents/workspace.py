"""本地 Git 工作目录的自动克隆、校验与变更请求引用准备。"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Literal
from urllib.parse import urlparse

from .agent_resources import watch_agent_process
from .config import ProviderConfig, RepositoryConfig
from .filesystem import remove_tree, temporary_directory
from .git_acceleration import GitAcceleration
from .git_auth import current_git_environment, safe_git_error_detail
from .git_progress import GitOutputReader, GitProgressTracker, with_git_progress
from .models import ChangeRequestSnapshot
from .process_control import process_group_options, terminate_process


class WorkspaceError(RuntimeError):
    """表示本地 Git 工作目录无法安全准备。"""


class WorkspaceCancelled(WorkspaceError):
    """表示管理员在 Git 工作区准备期间取消了运行。"""


class WorkspaceSnapshotSuperseded(WorkspaceError):
    """表示事件快照已被远端更新取代，本次检出不能继续使用旧提交。"""

    def __init__(self, expected_head: str, current_head: str) -> None:
        self.expected_head = expected_head
        self.current_head = current_head
        super().__init__(
            "事件 Head 已被后续提交取代，跳过旧快照："
            f"期望 {expected_head}，当前 {current_head}"
        )


GitCancelCheck = Callable[[], bool]
RunWorkspaceKind = Literal["worktree", "clone"]


@dataclass(frozen=True)
class GitProgressEvent:
    """一条不包含原始输出或认证信息的 Git 命令状态及量化进度。"""

    command_id: str
    operation: str
    command: str
    state: str
    elapsed_seconds: int
    timeout_seconds: int
    started_at: float
    finished_at: float | None = None
    exit_code: int | None = None
    error: str | None = None
    timeout_kind: str = "idle"
    idle_seconds: int = 0
    last_progress_at: float | None = None
    progress: dict[str, object] | None = None

    def as_dict(self) -> dict[str, object]:
        """返回可直接写入日志或管理 API 的安全结构。"""

        return {
            "command_id": self.command_id,
            "operation": self.operation,
            "command": self.command,
            "state": self.state,
            "elapsed_seconds": self.elapsed_seconds,
            "timeout_seconds": self.timeout_seconds,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "error": self.error,
            "timeout_kind": self.timeout_kind,
            "idle_seconds": self.idle_seconds,
            "last_progress_at": self.last_progress_at,
            "progress": self.progress,
        }


GitProgressCallback = Callable[[GitProgressEvent], None]
WorkspacePublishCallback = Callable[[dict[str, object]], None]


@dataclass(frozen=True)
class WorkspaceCleanupResult:
    """一次临时 Git 工作区清理判断的结果。"""

    status: str
    reason: str


def repository_clone_url(
    provider: ProviderConfig,
    repository: RepositoryConfig,
) -> str:
    """返回显式克隆地址，缺失时根据平台 API 主机生成 SSH 地址。"""

    if repository.clone_url:
        parsed = urlparse(repository.clone_url)
        if parsed.scheme in {"http", "https"} and (
            parsed.username or parsed.password
        ):
            raise WorkspaceError("HTTPS 克隆地址不能内嵌用户名或 Token，请改用 SSH")
        return repository.clone_url
    host = urlparse(provider.base_url).hostname
    if not host:
        raise WorkspaceError("无法从平台 API 地址推导 Git 克隆主机")
    # 公共 GitHub 的 Git 主机与 API 主机不同，项目简写同样要指向实际仓库。
    if provider.kind == "github" and host == "api.github.com":
        host = "github.com"
    return f"git@{host}:{repository.project}.git"


def repository_git_lock_key(repository: RepositoryConfig) -> str:
    """返回基础仓库 fetch 与运行工作区管理共用的资源锁键。"""

    return f"git_repository:{repository.workspace.resolve()}"


def workspace_publish_lock_key(target_workspace: Path) -> str:
    """返回最终运行工作区发布阶段使用的目标路径锁键。"""

    return f"workspace_publish:{target_workspace.resolve()}"


def workspace_usage_lock_key(workspace: Path) -> str:
    """运行与定时清理共享此锁；父子 Agent 由根运行身份重入。"""

    return f"workspace_usage:{os.path.normcase(str(workspace.resolve()))}"


def change_request_ref(provider: ProviderConfig, number: int) -> tuple[str, str]:
    """返回平台变更请求源引用与本地稳定引用。"""

    if provider.kind == "github":
        source = f"refs/pull/{number}/head"
    else:
        source = f"refs/merge-requests/{number}/head"
    destination = f"refs/teamwork/change-requests/{number}/head"
    return source, destination


def _safe_git_command(arguments: list[str]) -> str:
    """生成适合管理界面展示的 Git 命令，并移除 URL 认证和查询参数。"""

    safe_arguments: list[str] = []
    for argument in arguments:
        parsed = urlparse(argument)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            host = parsed.netloc.rsplit("@", 1)[-1]
            argument = parsed._replace(
                netloc=host,
                query="",
                fragment="",
            ).geturl()
        safe_arguments.append(argument)
    return shlex.join(["git", *safe_arguments])


def _run_git(
    arguments: list[str],
    *,
    timeout_seconds: int = 600,
    check: bool = True,
    operation: str = "Git 操作",
    cancel_check: GitCancelCheck | None = None,
    progress_callback: GitProgressCallback | None = None,
) -> subprocess.CompletedProcess[str]:
    """在独立进程组运行 Git，无有效进展才超时，持续进展不设总时限。"""

    git_binary = shutil.which("git")
    if not git_binary:
        raise WorkspaceError("系统中没有找到 git 命令")
    command_id = str(uuid.uuid4())
    started_at = time.time()
    monotonic_started_at = time.monotonic()
    tracker = GitProgressTracker(monotonic_started_at)
    arguments = with_git_progress(arguments)
    safe_command = _safe_git_command(arguments)

    def report(
        state: str,
        *,
        exit_code: int | None = None,
        error: str | None = None,
    ) -> None:
        """回调只携带脱敏元数据和解析后的数字，不因心跳刷新进展时间。"""

        if progress_callback is None:
            return
        last_progress, last_progress_at, progress = tracker.snapshot()
        with suppress(Exception):
            progress_callback(
                GitProgressEvent(
                    command_id=command_id,
                    operation=operation,
                    command=safe_command,
                    state=state,
                    elapsed_seconds=int(
                        time.monotonic() - monotonic_started_at
                    ),
                    timeout_seconds=timeout_seconds,
                    started_at=started_at,
                    finished_at=time.time()
                    if state in {"completed", "failed", "timed_out", "cancelled"}
                    else None,
                    exit_code=exit_code,
                    error=error,
                    idle_seconds=max(0, int(time.monotonic() - last_progress)),
                    last_progress_at=last_progress_at,
                    progress=progress,
                )
            )

    def terminate(process: subprocess.Popen[bytes]) -> None:
        """终止 Git 进程组或进程树，避免 ssh 与 index-pack 成为遗留进程。"""

        with suppress(ProcessLookupError, PermissionError):
            terminate_process(process.pid, force=False, tree=True)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError, PermissionError):
                terminate_process(process.pid, force=True, tree=True)
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=2)

    child_environment = os.environ.copy()
    active_git_environment = current_git_environment()
    if active_git_environment:
        child_environment.update(active_git_environment)
    # Git 的进度语法固定为英文，中文仅由安全阶段映射在界面中展示。
    child_environment["LC_ALL"] = "C"
    child_environment["LANGUAGE"] = "C"

    def safe_error(stderr: str) -> str | None:
        """返回脱敏且有界的 Git 错误摘要。"""

        token = (active_git_environment or {}).get("TEAMWORK_GIT_TOKEN", "")
        return safe_git_error_detail(stderr or "", secrets=(token,)) or None

    try:
        process = subprocess.Popen(
            [git_binary, *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_environment,
            **process_group_options(),
        )
    except OSError as exc:
        report("failed", error="无法启动 Git 命令")
        raise WorkspaceError("无法启动 Git 命令") from exc
    watch_agent_process(process)
    assert process.stdout is not None and process.stderr is not None
    pipe_finished = threading.Event()
    stdout_reader = GitOutputReader(process.stdout, finished=pipe_finished)
    stderr_reader = GitOutputReader(process.stderr, finished=pipe_finished, tracker=tracker)
    readers = (stdout_reader, stderr_reader)
    for reader in readers:
        reader.start()
    report("started")
    last_report = time.monotonic()
    stop_state: str | None = None
    try:
        # 即使根进程退出，也必须等待管道排空，避免遗留子进程占住管道。
        while process.poll() is None or any(reader.is_alive() for reader in readers):
            if cancel_check is not None and cancel_check():
                stop_state = "cancelled"
                break
            now = time.monotonic()
            last_progress, _, _ = tracker.snapshot()
            if now - last_progress >= timeout_seconds:
                stop_state = "timed_out"
                break
            if now - last_report >= 1:
                last_report = now
                report("progress")
            pipe_finished.wait(min(0.1, max(0.001, timeout_seconds - (now - last_progress))))
            pipe_finished.clear()
    finally:
        if process.poll() is None or any(reader.is_alive() for reader in readers):
            terminate(process)
        for reader in readers:
            reader.join(timeout=2)
        if any(reader.is_alive() for reader in readers):
            # 根进程可能已退出，但忽略温和终止的后代仍持有管道；必须强制回收。
            with suppress(ProcessLookupError, PermissionError):
                terminate_process(process.pid, force=True, tree=True)
            for reader in readers:
                reader.join(timeout=2)
    stdout, stderr = stdout_reader.text(), stderr_reader.text()
    if stop_state == "cancelled":
        report("cancelled", error="Git 操作已由管理员取消")
        raise WorkspaceCancelled("运行已在 Git 工作区准备期间取消")
    if stop_state == "timed_out":
        detail = safe_error(stderr)
        message = f"Git 操作连续无有效进展超过 {timeout_seconds} 秒，请检查网络和 SSH/HTTPS 认证"
        if detail:
            message += f"：{detail}"
        report("timed_out", error=message)
        raise WorkspaceError(message)
    if any(reader.error for reader in readers):
        report("failed", error="读取 Git 命令输出失败")
        raise WorkspaceError("读取 Git 命令输出失败")
    result = subprocess.CompletedProcess(
        [git_binary, *arguments],
        process.returncode,
        stdout,
        stderr,
    )
    if result.returncode == 0:
        report("completed", exit_code=result.returncode)
    else:
        report(
            "failed",
            exit_code=result.returncode,
            error=safe_error(result.stderr) or "Git 命令返回非零退出码",
        )
    if check and result.returncode != 0:
        detail = safe_error(result.stderr)
        raise WorkspaceError(
            "Git 操作失败，请检查仓库地址、网络和 SSH/HTTPS 权限"
            + (f"：{detail}" if detail else "")
        )
    return result


def ensure_repository_workspace(
    provider: ProviderConfig,
    repository: RepositoryConfig,
    *,
    timeout_seconds: int = 600,
    initialization_timeout_seconds: int = 1800,
    cancel_check: GitCancelCheck | None = None,
    progress_callback: GitProgressCallback | None = None,
) -> Path:
    """目录不存在时原子克隆，存在时只校验而不覆盖用户文件。"""

    workspace = repository.workspace.resolve()
    if not workspace.exists():
        workspace.parent.mkdir(parents=True, exist_ok=True)
        clone_url = repository_clone_url(provider, repository)
        with temporary_directory(
            directory=workspace.parent,
            prefix=f".{workspace.name}.clone-",
        ) as temporary_root:
            checkout = temporary_root / "repository"
            _run_git(
                ["clone", "--origin", "origin", "--", clone_url, str(checkout)],
                timeout_seconds=initialization_timeout_seconds,
                operation="克隆基础仓库",
                cancel_check=cancel_check,
                progress_callback=progress_callback,
            )
            if workspace.exists():
                # 另一进程可能已经完成克隆，保留先完成的工作目录。
                pass
            else:
                checkout.replace(workspace)
    if not workspace.is_dir():
        raise WorkspaceError(f"本地工作目录不是文件夹：{workspace}")
    result = _run_git(
        ["-C", str(workspace), "rev-parse", "--is-inside-work-tree"],
        check=False,
        timeout_seconds=timeout_seconds,
        operation="校验基础仓库",
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    )
    if result.returncode != 0 or result.stdout.strip() != "true":
        raise WorkspaceError(f"本地工作目录不是 Git 仓库：{workspace}")
    return workspace


def inspect_repository_workspace(
    workspace: Path,
    *,
    timeout_seconds: int = 10,
) -> tuple[bool, str | None]:
    """只读检查路径是否为完整可用的 Git 工作目录。"""

    target = workspace.expanduser().resolve()
    if not target.exists():
        return False, None
    if not target.is_dir():
        return False, "基础仓库路径不是目录"
    result = _run_git(
        ["-C", str(target), "rev-parse", "--is-inside-work-tree"],
        check=False,
        timeout_seconds=timeout_seconds,
        operation="检查基础仓库",
    )
    if result.returncode != 0 or result.stdout.strip() != "true":
        return False, "基础仓库目录不是有效的 Git 仓库"
    return True, None


def initialize_repository_workspace(
    provider: ProviderConfig,
    repository: RepositoryConfig,
    *,
    timeout_seconds: int = 600,
    initialization_timeout_seconds: int = 1800,
    cancel_check: GitCancelCheck | None = None,
    progress_callback: GitProgressCallback | None = None,
) -> tuple[Path, str]:
    """初始化缺失的基础仓库，或增量更新已经存在的仓库。"""

    existed = repository.workspace.expanduser().resolve().exists()
    workspace = ensure_repository_workspace(
        provider,
        repository,
        timeout_seconds=timeout_seconds,
        initialization_timeout_seconds=initialization_timeout_seconds,
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    )
    if existed:
        _run_git(
            ["-C", str(workspace), "fetch", "--prune", "origin"],
            timeout_seconds=timeout_seconds,
            operation="更新基础仓库",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
    return workspace, "update" if existed else "initialize"


def _git_common_directory(workspace: Path, *, timeout_seconds: int = 600) -> Path:
    """返回工作树所属仓库的公共 Git 目录。"""

    result = _run_git(
        ["-C", str(workspace), "rev-parse", "--git-common-dir"],
        check=False,
        timeout_seconds=timeout_seconds,
    )
    if result.returncode != 0:
        raise WorkspaceError(f"本地工作目录不是 Git 工作树：{workspace}")
    common_directory = Path(result.stdout.strip())
    if not common_directory.is_absolute():
        common_directory = workspace / common_directory
    return common_directory.resolve()


def validate_linked_workspace(
    source_workspace: Path,
    workspace: Path,
    *,
    timeout_seconds: int = 600,
) -> Path:
    """校验候选工作树与主工作目录属于同一个 Git 仓库。"""

    source = source_workspace.resolve()
    candidate = workspace.resolve()
    if not candidate.is_dir():
        raise WorkspaceError(f"继承的工作目录不存在：{candidate}")
    if _git_common_directory(
        source,
        timeout_seconds=timeout_seconds,
    ) != _git_common_directory(candidate, timeout_seconds=timeout_seconds):
        raise WorkspaceError("继承的工作目录与配置仓库不属于同一个 Git 仓库")
    return candidate


def _git_remote_url(workspace: Path, *, timeout_seconds: int = 600) -> str:
    """读取工作区 origin 地址，不把地址写入运行日志。"""

    result = _run_git(
        ["-C", str(workspace.resolve()), "remote", "get-url", "origin"],
        check=False,
        timeout_seconds=timeout_seconds,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise WorkspaceError("Git 工作区缺少 origin 远端")
    return result.stdout.strip()


def validate_isolated_clone(
    source_workspace: Path,
    workspace: Path,
    *,
    timeout_seconds: int = 600,
) -> Path:
    """校验候选目录是属于配置仓库的独立本地 clone。"""

    source = source_workspace.resolve()
    candidate = workspace.resolve()
    if not candidate.is_dir():
        raise WorkspaceError(f"继承的工作目录不存在：{candidate}")
    if (
        candidate == source
        or candidate in source.parents
        or source in candidate.parents
    ):
        raise WorkspaceError("独立运行工作区不能与基础仓库互相包含")
    git_directory = candidate / ".git"
    if not git_directory.is_dir():
        raise WorkspaceError("候选工作目录不是拥有独立 Git 元数据的 clone")
    if _git_common_directory(
        candidate,
        timeout_seconds=timeout_seconds,
    ) != git_directory.resolve():
        raise WorkspaceError("候选 clone 的 Git 元数据不在运行目录内")
    alternates = git_directory / "objects/info/alternates"
    if alternates.is_file() and alternates.read_text(
        encoding="utf-8",
        errors="replace",
    ).strip():
        raise WorkspaceError("候选 clone 仍依赖基础仓库对象库，不是自包含运行仓库")
    if _git_remote_url(
        source,
        timeout_seconds=timeout_seconds,
    ) != _git_remote_url(candidate, timeout_seconds=timeout_seconds):
        raise WorkspaceError("候选 clone 的 origin 与配置仓库不一致")
    return candidate


def run_workspace_kind(workspace: Path) -> RunWorkspaceKind:
    """根据 `.git` 形态辨认独立 clone 或 linked worktree。"""

    git_path = workspace.resolve() / ".git"
    if git_path.is_dir():
        return "clone"
    if git_path.is_file():
        return "worktree"
    raise WorkspaceError("临时目录不是可识别的 Git 工作区")


def validate_run_workspace(
    source_workspace: Path,
    workspace: Path,
    *,
    timeout_seconds: int = 600,
) -> Path:
    """校验可继承的运行工作区属于配置基础仓库。"""

    if run_workspace_kind(workspace) == "clone":
        return validate_isolated_clone(
            source_workspace,
            workspace,
            timeout_seconds=timeout_seconds,
        )
    return validate_linked_workspace(
        source_workspace,
        workspace,
        timeout_seconds=timeout_seconds,
    )


def ensure_isolated_worktree(
    source_workspace: Path,
    target_workspace: Path,
    revision: str,
    *,
    timeout_seconds: int = 600,
    cancel_check: GitCancelCheck | None = None,
    progress_callback: GitProgressCallback | None = None,
) -> Path:
    """为一次 Agent 运行创建或复用独立 detached Git worktree。"""

    source = source_workspace.resolve()
    target = target_workspace.resolve()
    if target.exists():
        return validate_linked_workspace(
            source,
            target,
            timeout_seconds=timeout_seconds,
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    result = _run_git(
        [
            "-C",
            str(source),
            "worktree",
            "add",
            "--detach",
            str(target),
            revision,
        ],
        check=False,
        timeout_seconds=timeout_seconds,
        operation="创建隔离工作区",
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    )
    if result.returncode != 0:
        # 相同幂等任务并发准备时，另一进程可能已经先创建成功。
        if target.exists():
            return validate_linked_workspace(
                source,
                target,
                timeout_seconds=timeout_seconds,
            )
        raise WorkspaceError("无法创建 Agent 独立 Git worktree")
    return validate_linked_workspace(
        source,
        target,
        timeout_seconds=timeout_seconds,
    )


def publish_isolated_clone(
    source_workspace: Path,
    staged_workspace: Path,
    target_workspace: Path,
    *,
    timeout_seconds: int = 600,
    publish_callback: WorkspacePublishCallback | None = None,
) -> Path:
    """安全发布临时 clone，并处理目标竞争与 Windows 短暂占用。"""

    source = source_workspace.resolve()
    staged = staged_workspace.resolve()
    target = target_workspace.resolve()
    retry_delays = (0.1, 0.3, 1.0, 2.0, 5.0)
    deadline = time.monotonic() + max(0, timeout_seconds)
    last_error: OSError | None = None

    def report(
        event: str,
        *,
        retry_index: int = 0,
        winerror: int | None = None,
        target_exists_before: bool | None = None,
        target_exists_after: bool | None = None,
    ) -> None:
        """向上层报告发布阶段的可审计诊断信息。"""

        if publish_callback is None:
            return
        payload: dict[str, object] = {
            "event": event,
            "source": str(source),
            "staged": str(staged),
            "target": str(target),
            "retry_index": retry_index,
        }
        if winerror is not None:
            payload["winerror"] = winerror
        if target_exists_before is not None:
            payload["target_exists_before"] = target_exists_before
        if target_exists_after is not None:
            payload["target_exists_after"] = target_exists_after
        publish_callback(payload)

    report("started", target_exists_before=target.exists())
    for retry_index in range(len(retry_delays) + 1):
        target_exists_before = target.exists()
        if target_exists_before:
            try:
                result = validate_isolated_clone(
                    source,
                    target,
                    timeout_seconds=timeout_seconds,
                )
            except WorkspaceError:
                report(
                    "failed",
                    retry_index=retry_index,
                    target_exists_before=True,
                    target_exists_after=True,
                )
                raise
            report(
                "reused",
                retry_index=retry_index,
                target_exists_before=True,
                target_exists_after=True,
            )
            return result

        try:
            # 使用 rename 而不是 replace，避免并发时静默覆盖已有工作区。
            staged.rename(target)
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            target_exists_after = target.exists()
            if target_exists_after:
                try:
                    result = validate_isolated_clone(
                        source,
                        target,
                        timeout_seconds=timeout_seconds,
                    )
                except WorkspaceError as validation_error:
                    report(
                        "failed",
                        retry_index=retry_index,
                        winerror=winerror,
                        target_exists_before=False,
                        target_exists_after=True,
                    )
                    raise WorkspaceError(
                        f"目标运行工作区已被其他流程创建但校验失败：{target}"
                    ) from validation_error
                report(
                    "reused",
                    retry_index=retry_index,
                    winerror=winerror,
                    target_exists_before=False,
                    target_exists_after=True,
                )
                return result
            if winerror not in {5, 32}:
                report(
                    "failed",
                    retry_index=retry_index,
                    winerror=winerror,
                    target_exists_before=False,
                    target_exists_after=False,
                )
                raise
            last_error = exc
            if retry_index >= len(retry_delays):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            delay = min(retry_delays[retry_index], remaining)
            report(
                "retry",
                retry_index=retry_index + 1,
                winerror=winerror,
                target_exists_before=False,
                target_exists_after=False,
            )
            time.sleep(delay)
            continue

        try:
            result = validate_isolated_clone(
                source,
                target,
                timeout_seconds=timeout_seconds,
            )
        except WorkspaceError:
            report(
                "failed",
                retry_index=retry_index,
                target_exists_before=False,
                target_exists_after=True,
            )
            raise
        report(
            "completed",
            retry_index=retry_index,
            target_exists_before=False,
            target_exists_after=True,
        )
        return result

    report(
        "failed",
        retry_index=len(retry_delays),
        winerror=getattr(last_error, "winerror", None),
        target_exists_before=False,
        target_exists_after=target.exists(),
    )
    raise WorkspaceError(
        "多次重试后仍无法发布运行工作区："
        f"{target}（临时目录：{staged}）"
    ) from last_error


def ensure_isolated_clone(
    source_workspace: Path,
    target_workspace: Path,
    revision: str,
    *,
    change_ref: str,
    timeout_seconds: int = 600,
    cancel_check: GitCancelCheck | None = None,
    progress_callback: GitProgressCallback | None = None,
    publish_callback: WorkspacePublishCallback | None = None,
    acceleration: GitAcceleration | None = None,
    on_independent: Callable[[], None] | None = None,
) -> Path:
    """从基础仓库快速创建拥有独立 `.git` 的运行 clone。"""

    source = source_workspace.resolve()
    target = target_workspace.resolve()
    if target.exists():
        return validate_isolated_clone(
            source,
            target,
            timeout_seconds=timeout_seconds,
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    origin_url = _git_remote_url(source, timeout_seconds=timeout_seconds)
    revision_head = worktree_ref_head(
        source,
        revision,
        timeout_seconds=timeout_seconds,
    )
    with temporary_directory(
        directory=target.parent,
        prefix=f".{target.name}.clone-",
    ) as temporary_root:
        staged = temporary_root / "checkout"
        clone_result = _run_git(
            [
                "clone",
                "--no-checkout",
                "--shared",
                "--",
                str(source),
                str(staged),
            ],
            check=False,
            timeout_seconds=timeout_seconds,
            operation="创建可写运行仓库",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        if clone_result.returncode != 0:
            raise WorkspaceError("无法从基础仓库创建可写运行 clone")
        _run_git(
            [
                "-C",
                str(staged),
                "fetch",
                "--prune",
                "origin",
                "+refs/remotes/origin/*:refs/remotes/origin/*",
            ],
            timeout_seconds=timeout_seconds,
            operation="复制基础仓库远端引用",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        objects = staged / ".git/objects"
        alternates = objects / "info/alternates"

        def local(args: list[str], operation: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
            """所有本地打包和补齐对象操作仍受原有超时、取消和进度保护。"""

            return _run_git(["-C", str(staged), *args], operation=operation, check=check,
                            timeout_seconds=timeout_seconds, cancel_check=cancel_check, progress_callback=progress_callback)

        def detach() -> None:
            """独立后绝不能继续通过 alternates 读取基础仓库。"""

            try:
                alternates.unlink(missing_ok=True)
            except OSError as exc:
                raise WorkspaceError("无法解除运行 clone 的基础对象库依赖") from exc

        independent = False
        if (acceleration and change_ref.startswith("refs/teamwork/change-requests/")
                and revision == change_ref and acceleration.supported(staged)):
            # 在写入本次 PR 引用之前打包，避免不同 PR 之间暴露仅在其他分支可达的对象。
            key = local(["for-each-ref", "--format=%(refname) %(objectname)"], "核对基础引用").stdout
            if not acceleration.restore(key, objects):
                local(["repack", "-a", "-d"], "打包基础仓库对象")
                acceleration.remember(key, objects)
            original = alternates.read_bytes()
            detach()
            # origin 此时仍是本地基础仓库。只补齐固定 PR 所需增量，不访问托管平台。
            fetched = local(["fetch", "--no-tags", "--no-auto-gc", "origin", f"+{change_ref}:{change_ref}"],
                            "补齐变更请求增量对象", check=False)
            independent = fetched.returncode == 0 and local(
                ["rev-parse", "--verify", change_ref], "复核增量提交", check=False,
            ).stdout.strip() == revision_head
            if not independent:
                alternates.write_bytes(original)
        if not independent:
            local(["update-ref", change_ref, revision_head], "写入变更请求引用")
            local(["repack", "-a", "-d"], "解除基础仓库对象依赖")
            detach()
        _run_git(
            ["-C", str(staged), "remote", "set-url", "origin", origin_url],
            timeout_seconds=timeout_seconds,
            cancel_check=cancel_check,
        )
        if on_independent:
            # 检出、发布与后续依赖准备只写私有目录，无需继续排斥其他 PR。
            on_independent()
        _run_git(
            ["-C", str(staged), "checkout", "--detach", revision_head],
            timeout_seconds=timeout_seconds,
            operation="检出变更请求提交",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        return publish_isolated_clone(
            source,
            staged,
            target,
            timeout_seconds=timeout_seconds,
            publish_callback=publish_callback,
        )


def retained_marker_path(workspace: Path) -> Path:
    """返回保留工作区对应的外部标记文件路径。"""

    target = workspace.resolve()
    return target.parent / f".{target.name}.retained.json"


def worktree_starting_head(workspace: Path) -> str | None:
    """读取临时 Git 工作区首次创建时记录的基线提交。"""

    marker = retained_marker_path(workspace)
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    value = payload.get("starting_head")
    return str(value) if value else None


def worktree_head(workspace: Path, *, timeout_seconds: int = 600) -> str:
    """返回临时 Git 工作区当前 HEAD 提交。"""

    result = _run_git(
        ["-C", str(workspace.resolve()), "rev-parse", "HEAD"],
        check=False,
        timeout_seconds=timeout_seconds,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise WorkspaceError("无法读取临时 worktree 的 HEAD")
    return result.stdout.strip()


def worktree_ref_head(
    workspace: Path,
    ref: str,
    *,
    timeout_seconds: int = 600,
) -> str:
    """返回 Git 工作区可见的指定引用对应提交。"""

    result = _run_git(
        [
            "-C",
            str(workspace.resolve()),
            "rev-parse",
            "--verify",
            f"{ref}^{{commit}}",
        ],
        check=False,
        timeout_seconds=timeout_seconds,
        operation="解析目标分支提交",
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise WorkspaceError(f"无法读取目标分支引用 {ref} 对应的提交")
    return result.stdout.strip()


def clear_retained_marker(workspace: Path) -> None:
    """清除已经重新投入使用或完成清理的保留标记。"""

    retained_marker_path(workspace).unlink(missing_ok=True)


def mark_active_worktree(
    workspace: Path,
    *,
    starting_head: str,
    retention_days: int,
    timeout_seconds: int,
) -> None:
    """为运行中的 Git 工作区写入崩溃后仍可生效的清理标记。"""

    marker = retained_marker_path(workspace)
    marker.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    marker.write_text(
        json.dumps(
            {
                "workspace": str(workspace.resolve()),
                "workspace_kind": run_workspace_kind(workspace),
                "starting_head": starting_head,
                "reason": "Agent 运行中；若服务异常退出则按保留期限清理",
                "retained_at": now,
                "cleanup_at": now + timeout_seconds + retention_days * 86400,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def _retain_worktree(
    workspace: Path,
    reason: str,
    retention_days: int,
) -> WorkspaceCleanupResult:
    """写入保留标记，确保异常 Git 工作区可在期限内恢复。"""

    marker = retained_marker_path(workspace)
    marker.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    starting_head = worktree_starting_head(workspace)
    try:
        workspace_kind: str = run_workspace_kind(workspace)
    except WorkspaceError:
        # Agent 破坏 Git 元数据时仍保留外部标记，但绝不自动删除未知目录。
        workspace_kind = "unknown"
    marker.write_text(
        json.dumps(
            {
                "workspace": str(workspace.resolve()),
                "workspace_kind": workspace_kind,
                "starting_head": starting_head,
                "reason": reason,
                "retained_at": now,
                "cleanup_at": now + retention_days * 86400,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return WorkspaceCleanupResult(status="retained", reason=reason)


def _remove_worktree(
    source_workspace: Path,
    workspace: Path,
    *,
    timeout_seconds: int = 600,
) -> None:
    """通过 Git 删除临时 worktree，并同步清除其保留标记。"""

    source = source_workspace.resolve()
    target = validate_linked_workspace(
        source,
        workspace,
        timeout_seconds=timeout_seconds,
    )
    result = _run_git(
        ["-C", str(source), "worktree", "remove", "--force", str(target)],
        check=False,
        timeout_seconds=timeout_seconds,
    )
    if result.returncode != 0:
        raise WorkspaceError("Git 无法删除临时 worktree")
    clear_retained_marker(target)
    _run_git(
        ["-C", str(source), "worktree", "prune"],
        check=False,
        timeout_seconds=timeout_seconds,
    )


def _remove_run_workspace(
    source_workspace: Path,
    workspace: Path,
    *,
    timeout_seconds: int = 600,
    clone_only: bool = False,
) -> None:
    """按工作区类型删除已验证的 linked worktree 或独立 clone。"""

    kind = run_workspace_kind(workspace)
    if kind == "worktree":
        # 只持有目录租约时，即使 .git 被替换也不能操作基础仓库的登记。
        if clone_only:
            raise WorkspaceError("工作区类型已变化，等待持有仓库锁后清理")
        _remove_worktree(
            source_workspace,
            workspace,
            timeout_seconds=timeout_seconds,
        )
        return
    target = validate_isolated_clone(
        source_workspace,
        workspace,
        timeout_seconds=timeout_seconds,
    )
    remove_tree(target)
    clear_retained_marker(target)


def remove_expired_run_workspace(
    source_workspace: Path | None, workspace: Path, *, clone_only: bool = False,
) -> None:
    """删除已由管理层核验归属的过期目录，旧 clone 的 alternates 不阻止回收。"""

    target = workspace.resolve()
    if (workspace / ".git").is_symlink():
        raise WorkspaceError("工作区 Git 元数据是符号链接，拒绝清理")
    if source_workspace is not None:
        source = source_workspace.resolve()
        if target == source or source in target.parents or target in source.parents:
            raise WorkspaceError("运行工作区与基础仓库重叠，拒绝清理")
    if run_workspace_kind(target) == "worktree":
        # 未申请仓库锁的检查不能在遍历期间被改成共享工作树操作。
        if clone_only:
            raise WorkspaceError("工作区类型已变化，等待持有仓库锁后清理")
        if source_workspace is None:
            raise WorkspaceError("无法确认 linked worktree 的基础仓库，保留目录")
        _remove_worktree(source_workspace, target, timeout_seconds=30)
        return
    # 只删除自身 Git 元数据，不访问或改动 alternates 指向的基础对象库。
    git_directory = target / ".git"
    if _git_common_directory(target, timeout_seconds=30) != git_directory.resolve():
        raise WorkspaceError("候选 clone 的 Git 元数据不在运行目录内")
    remove_tree(target)
    clear_retained_marker(target)


def cleanup_run_worktree(
    source_workspace: Path,
    workspace: Path,
    *,
    run_status: str,
    starting_head: str,
    retention_days: int,
    git_timeout_seconds: int = 600,
    clone_only: bool = False,
) -> WorkspaceCleanupResult:
    """终态统一删除临时目录；活动任务与使用租约由调用方核验。"""

    target = workspace.resolve()
    try:
        validate_run_workspace(
            source_workspace,
            target,
            timeout_seconds=git_timeout_seconds,
        )
    except WorkspaceError as exc:
        return _retain_worktree(
            target,
            f"工作区归属校验失败，为避免误删而保留：{exc}",
            retention_days,
        )
    if run_status not in {"completed", "failed", "timed_out", "cancelled"}:
        return _retain_worktree(
            target,
            f"Agent 尚未结束（{run_status}），暂不清理工作区",
            retention_days,
        )

    # 基线参数保留调用兼容；未提交文件及未推送提交不再阻止终态清理。
    try:
        _remove_run_workspace(
            source_workspace,
            target,
            timeout_seconds=git_timeout_seconds,
            clone_only=clone_only,
        )
    except Exception as exc:
        return _retain_worktree(
            target,
            f"自动清理失败：{exc}",
            retention_days,
        )
    reason = f"Agent 已结束（{run_status}），临时工作区已删除；运行记录与日志保留"
    return WorkspaceCleanupResult(status="removed", reason=reason)


def cleanup_expired_worktrees(
    source_workspace: Path,
    worktrees_root: Path,
    *,
    now: float | None = None,
    git_timeout_seconds: int = 600,
) -> list[Path]:
    """强制清理由保留期限控制且已经过期的临时 Git 工作区。"""

    current_time = time.time() if now is None else now
    removed: list[Path] = []
    if not worktrees_root.is_dir():
        return removed
    for marker in worktrees_root.glob(".*.retained.json"):
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
            target = Path(str(payload["workspace"])).resolve()
            cleanup_at = float(payload["cleanup_at"])
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            # 无法验证的标记不自动删除，避免错误路径导致数据丢失。
            continue
        if cleanup_at > current_time:
            continue
        if target.parent != worktrees_root.resolve():
            # 标记只能管理同目录下的运行工作区，避免越界删除。
            continue
        if not target.exists():
            marker.unlink(missing_ok=True)
            continue
        try:
            _remove_run_workspace(
                source_workspace,
                target,
                timeout_seconds=git_timeout_seconds,
            )
        except Exception:
            continue
        removed.append(target)
    return removed


def prepare_change_request_workspace(
    provider: ProviderConfig,
    repository: RepositoryConfig,
    snapshot: ChangeRequestSnapshot,
    *,
    timeout_seconds: int = 600,
    initialization_timeout_seconds: int = 1800,
    cancel_check: GitCancelCheck | None = None,
    progress_callback: GitProgressCallback | None = None,
    acceleration: GitAcceleration | None = None,
    queued_at: float | None = None,
    require_current_head: bool = False,
) -> str:
    """更新远端引用并准备 MR/PR head，但不切换用户当前分支。"""

    workspace = ensure_repository_workspace(
        provider,
        repository,
        timeout_seconds=timeout_seconds,
        initialization_timeout_seconds=initialization_timeout_seconds,
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    )
    source_ref, destination_ref = change_request_ref(provider, snapshot.number)
    remote = f"+{source_ref}:{destination_ref}"
    target = f"refs/remotes/origin/{snapshot.target_branch}"

    def git(args: list[str], label: str, *, check: bool = False) -> subprocess.CompletedProcess[str]:
        """普通配置一次抓取分支和变更引用，定制 refspec 或平台拒绝时回退原有流程。"""

        return _run_git(["-C", str(workspace), *args], check=check, operation=label,
                        timeout_seconds=timeout_seconds, cancel_check=cancel_check, progress_callback=progress_callback)

    def target_version() -> str:
        """只复用同时在等待的任务已经刷新的同一目标，不按固定时间窗口跳过新事件。"""

        return git(["rev-parse", "--verify", "--end-of-options", target], "核对目标分支版本").stdout.strip()

    heads = "+refs/heads/*:refs/remotes/origin/*"
    standard = git(["config", "--get-all", "remote.origin.fetch"], "核对远端获取规则").stdout.strip() == heads
    reuse = False
    # 即使长时间排队，也不沿用超过一分钟的远端分支视图。
    if (standard and acceleration and queued_at is not None
            and acceleration.refreshed_at >= max(queued_at, time.monotonic() - 60)
            and acceleration.refreshed_target and acceleration.refreshed_target[0] == target):
        version = target_version()
        reuse = bool(version and acceleration.refreshed_target[1] == version
                     and (not snapshot.target_head_sha or snapshot.target_head_sha == version))
    started = time.monotonic()
    fetch_result = None
    if standard and not reuse:
        fetch_result = git(["fetch", "--prune", "origin", heads, remote], "更新远端与变更请求引用")
    if fetch_result is None or fetch_result.returncode:
        if not reuse:
            git(["fetch", "--prune", "origin"], "更新远端引用", check=True)
        fetch_result = git(["fetch", "origin", remote], "获取变更请求引用")
    if standard and acceleration and not reuse:
        acceleration.refreshed_at = started
        acceleration.refreshed_target = (target, target_version())
    current_head = ""
    if fetch_result.returncode == 0:
        current_ref = _run_git(
            ["-C", str(workspace), "rev-parse", destination_ref],
            check=False,
            timeout_seconds=timeout_seconds,
            operation="读取变更请求当前提交",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        if current_ref.returncode == 0:
            current_head = current_ref.stdout.strip()

    if require_current_head:
        # 强制重跑只接受本次抓取确认的完整提交号，不能用缓存的旧对象替代远端引用。
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", current_head):
            raise WorkspaceError("强制重跑前无法确认 MR/PR 当前 Head，请检查远端引用和访问权限")
        if current_head != snapshot.head_sha:
            raise WorkspaceSnapshotSuperseded(snapshot.head_sha, current_head)

    existing_commit = _run_git(
        ["-C", str(workspace), "cat-file", "-e", f"{snapshot.head_sha}^{{commit}}"],
        check=False,
        timeout_seconds=timeout_seconds,
        operation="校验事件快照提交",
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    )
    if existing_commit.returncode != 0:
        _run_git(
            ["-C", str(workspace), "fetch", "origin", snapshot.head_sha],
            check=False,
            timeout_seconds=timeout_seconds,
            operation="获取事件快照提交",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        existing_commit = _run_git(
            ["-C", str(workspace), "cat-file", "-e", f"{snapshot.head_sha}^{{commit}}"],
            check=False,
            timeout_seconds=timeout_seconds,
            operation="复核事件快照提交",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
    if existing_commit.returncode != 0:
        if current_head and current_head != snapshot.head_sha:
            raise WorkspaceSnapshotSuperseded(snapshot.head_sha, current_head)
        raise WorkspaceError(
            "无法获取 MR/PR 事件快照提交，请检查远端权限、平台引用格式或提交是否仍可访问"
        )

    _run_git(
        [
            "-C",
            str(workspace),
            "update-ref",
            destination_ref,
            snapshot.head_sha,
        ],
        timeout_seconds=timeout_seconds,
        operation="固定变更请求事件提交",
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    )
    return destination_ref


@contextmanager
def temporary_change_request_worktree(
    provider: ProviderConfig,
    repository: RepositoryConfig,
    snapshot: ChangeRequestSnapshot,
    *,
    timeout_seconds: int = 600,
    initialization_timeout_seconds: int = 1800,
    cancel_check: GitCancelCheck | None = None,
    progress_callback: GitProgressCallback | None = None,
    require_current_head: bool = False,
) -> Iterator[Path]:
    """在临时 worktree 中检出准确的 MR/PR Head，并在退出时清理。"""

    prepare_change_request_workspace(
        provider,
        repository,
        snapshot,
        timeout_seconds=timeout_seconds,
        initialization_timeout_seconds=initialization_timeout_seconds,
        cancel_check=cancel_check,
        progress_callback=progress_callback,
        require_current_head=require_current_head,
    )
    workspace = repository.workspace.resolve()
    with temporary_directory(
        directory=workspace.parent,
        prefix=f".{workspace.name}.preflight-",
    ) as temporary_root:
        checkout = temporary_root / "checkout"
        _run_git(
            [
                "-C",
                str(workspace),
                "worktree",
                "add",
                "--detach",
                str(checkout),
                snapshot.head_sha,
            ],
            timeout_seconds=timeout_seconds,
            operation="创建 Preflight 工作区",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        try:
            actual_head = _run_git(
                ["-C", str(checkout), "rev-parse", "HEAD"],
                timeout_seconds=timeout_seconds,
                operation="校验 Preflight 提交",
                cancel_check=cancel_check,
                progress_callback=progress_callback,
            ).stdout.strip()
            if actual_head != snapshot.head_sha:
                raise WorkspaceError(
                    f"临时工作目录 Head 不匹配：期望 {snapshot.head_sha}，实际 {actual_head}"
                )
            _run_git(
                [
                    "-C",
                    str(checkout),
                    "submodule",
                    "update",
                    "--init",
                    "--recursive",
                ],
                timeout_seconds=timeout_seconds,
                operation="初始化 Preflight 子模块",
                cancel_check=cancel_check,
                progress_callback=progress_callback,
            )
            yield checkout
        finally:
            _run_git(
                [
                    "-C",
                    str(workspace),
                    "worktree",
                    "remove",
                    "--force",
                    str(checkout),
                ],
                check=False,
                timeout_seconds=timeout_seconds,
                operation="清理 Preflight 工作区",
            )
            _run_git(
                ["-C", str(workspace), "worktree", "prune"],
                check=False,
            )


def prepare_default_branch_workspace(
    provider: ProviderConfig,
    repository: RepositoryConfig,
    *,
    timeout_seconds: int = 600,
    initialization_timeout_seconds: int = 1800,
    cancel_check: GitCancelCheck | None = None,
    progress_callback: GitProgressCallback | None = None,
) -> tuple[Path, str, str]:
    """更新基础仓库，并解析远端默认分支及其最新提交。"""

    workspace, _ = initialize_repository_workspace(
        provider,
        repository,
        timeout_seconds=timeout_seconds,
        initialization_timeout_seconds=initialization_timeout_seconds,
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    )
    symbolic = _run_git(
        [
            "-C",
            str(workspace),
            "symbolic-ref",
            "--quiet",
            "--short",
            "refs/remotes/origin/HEAD",
        ],
        check=False,
        timeout_seconds=timeout_seconds,
        operation="识别远端默认分支",
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    )
    if symbolic.returncode != 0 or not symbolic.stdout.strip():
        _run_git(
            ["-C", str(workspace), "remote", "set-head", "origin", "--auto"],
            check=False,
            timeout_seconds=timeout_seconds,
            operation="同步远端默认分支",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        symbolic = _run_git(
            [
                "-C",
                str(workspace),
                "symbolic-ref",
                "--quiet",
                "--short",
                "refs/remotes/origin/HEAD",
            ],
            check=False,
            timeout_seconds=timeout_seconds,
            operation="读取远端默认分支",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
    remote_ref = symbolic.stdout.strip()
    if not remote_ref:
        for candidate in ("origin/main", "origin/master", "HEAD"):
            exists = _run_git(
                ["-C", str(workspace), "rev-parse", "--verify", candidate],
                check=False,
                timeout_seconds=timeout_seconds,
                operation="查找默认分支提交",
                cancel_check=cancel_check,
                progress_callback=progress_callback,
            )
            if exists.returncode == 0 and exists.stdout.strip():
                remote_ref = candidate
                break
    if not remote_ref:
        raise WorkspaceError("无法识别仓库远端默认分支")
    head_sha = _run_git(
        ["-C", str(workspace), "rev-parse", remote_ref],
        timeout_seconds=timeout_seconds,
        operation="读取默认分支提交",
        cancel_check=cancel_check,
        progress_callback=progress_callback,
    ).stdout.strip()
    branch = (
        remote_ref.removeprefix("origin/")
        if remote_ref.startswith("origin/")
        else remote_ref
    )
    return workspace, branch, head_sha


def prepare_trusted_branch_workspace(
    provider: ProviderConfig, repository: RepositoryConfig, trusted_branch: str, *,
    timeout_seconds: int = 600, initialization_timeout_seconds: int = 1800,
    cancel_check: GitCancelCheck | None = None, progress_callback: GitProgressCallback | None = None,
) -> tuple[Path, str, str]:
    """先更新精确远端引用；提交及缓存都未变化时不必创建工作树。"""

    options = dict(timeout_seconds=timeout_seconds, cancel_check=cancel_check, progress_callback=progress_callback)
    if trusted_branch not in repository.preflight.trusted_warmup_branches:
        raise WorkspaceError("未授权的 CI 预热分支")
    workspace = ensure_repository_workspace(
        provider, repository, initialization_timeout_seconds=initialization_timeout_seconds, **options,
    )
    # 强制从 origin 抓取完整 heads 引用。远端删除或拒绝访问时不可回落到本地副本。
    branch = trusted_branch
    if _git_remote_url(workspace, timeout_seconds=timeout_seconds) != repository_clone_url(provider, repository):
        raise WorkspaceError("基础仓库远端地址与可信预热仓库不一致")
    # 使用本次独占引用，避免其他 fetch 重写 FETCH_HEAD 或同名标签造成误选。
    ref = f"refs/tra/warmup/{uuid.uuid4().hex}"
    try:
        _run_git(["-C", str(workspace), "fetch", "--no-tags", "--no-write-fetch-head",
                  "origin", f"+refs/heads/{branch}:{ref}"], operation="获取可信预热分支", **options)
        head_sha = _run_git(["-C", str(workspace), "show-ref", "--hash", "--verify", ref],
                            operation="核对可信预热提交", **options).stdout.strip()
    finally:
        _run_git(["-C", str(workspace), "update-ref", "-d", ref], check=False,
                 timeout_seconds=timeout_seconds, operation="清理可信预热临时引用")
    return workspace, branch, head_sha


@contextmanager
def temporary_default_branch_worktree(
    provider: ProviderConfig,
    repository: RepositoryConfig,
    *,
    timeout_seconds: int = 600,
    initialization_timeout_seconds: int = 1800,
    cancel_check: GitCancelCheck | None = None,
    progress_callback: GitProgressCallback | None = None,
) -> Iterator[tuple[Path, str, str]]:
    """手动执行仍使用远端默认分支。"""

    workspace, branch, head_sha = prepare_default_branch_workspace(
        provider, repository, timeout_seconds=timeout_seconds,
        initialization_timeout_seconds=initialization_timeout_seconds,
        cancel_check=cancel_check, progress_callback=progress_callback,
    )
    with temporary_branch_worktree(
        workspace, branch, head_sha, timeout_seconds=timeout_seconds,
        cancel_check=cancel_check, progress_callback=progress_callback,
    ) as prepared:
        yield prepared


@contextmanager
def temporary_branch_worktree(
    workspace: Path, branch: str, head_sha: str, *, timeout_seconds: int,
    cancel_check: GitCancelCheck | None, progress_callback: GitProgressCallback | None,
) -> Iterator[tuple[Path, str, str]]:
    """基于已解析的远端提交准备隔离工作树并执行原有回收流程。"""

    with temporary_directory(
        directory=workspace.parent,
        prefix=f".{workspace.name}.manual-preflight-",
    ) as temporary_root:
        checkout = temporary_root / "checkout"
        _run_git(
            [
                "-C",
                str(workspace),
                "worktree",
                "add",
                "--detach",
                str(checkout),
                head_sha,
            ],
            timeout_seconds=timeout_seconds,
            operation="创建手动 CI 工作区",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        try:
            _run_git(
                [
                    "-C",
                    str(checkout),
                    "submodule",
                    "update",
                    "--init",
                    "--recursive",
                ],
                timeout_seconds=timeout_seconds,
                operation="初始化子模块",
                cancel_check=cancel_check,
                progress_callback=progress_callback,
            )
            yield checkout, branch, head_sha
        finally:
            _run_git(
                [
                    "-C",
                    str(workspace),
                    "worktree",
                    "remove",
                    "--force",
                    str(checkout),
                ],
                check=False,
                timeout_seconds=timeout_seconds,
                operation="清理手动 CI 工作区",
            )
            _run_git(
                ["-C", str(workspace), "worktree", "prune"],
                check=False,
            )
