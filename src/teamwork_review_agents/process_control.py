"""跨平台子进程组创建、身份读取与进程树终止。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import psutil


_WINDOWS_CREATE_NEW_PROCESS_GROUP = getattr(
    subprocess,
    "CREATE_NEW_PROCESS_GROUP",
    0x00000200,
)
_WINDOWS_DETACHED_PROCESS = getattr(
    subprocess,
    "DETACHED_PROCESS",
    0x00000008,
)
# 标准库仅在 Windows 暴露此常量；兼容值供跨平台导入和参数测试使用。
_WINDOWS_CREATE_NO_WINDOW = getattr(
    subprocess,
    "CREATE_NO_WINDOW",
    0x08000000,
)


@dataclass(frozen=True)
class ProcessIdentity:
    """用于关闭期间防止 PID 重用误杀的进程身份快照。"""

    pid: int
    started_at: str


def hidden_process_options() -> dict[str, Any]:
    """隐藏 Windows 非交互命令的控制台，不改变其他平台的会话行为。"""

    if os.name == "nt":
        return {"creationflags": _WINDOWS_CREATE_NO_WINDOW}
    return {}


def process_group_options(*, detached: bool = False) -> dict[str, Any]:
    """创建独立进程组；Windows 普通后台命令不创建控制台窗口。"""

    if os.name == "nt":
        creationflags = _WINDOWS_CREATE_NEW_PROCESS_GROUP
        if detached:
            # 服务保持脱离控制台；该标志会让 CREATE_NO_WINDOW 失效，不混用。
            creationflags |= _WINDOWS_DETACHED_PROCESS
        else:
            creationflags |= hidden_process_options()["creationflags"]
        return {"creationflags": creationflags}
    return {"start_new_session": True}


def process_started_at(pid: int) -> str | None:
    """返回可持久化比较的进程启动时间。"""

    try:
        return f"{psutil.Process(pid).create_time():.6f}"
    except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
        return None


def process_state(pid: int) -> str | None:
    """返回跨平台进程状态，僵尸或死亡进程统一标记为 Z。"""

    try:
        status = psutil.Process(pid).status()
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return None
    except psutil.AccessDenied:
        return "unknown"
    if status in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
        return "Z"
    return status


def pid_exists(pid: int) -> bool:
    """检查 PID 是否对应仍可识别的非僵尸进程。"""

    return pid > 0 and process_state(pid) not in {None, "Z"}


def iter_process_commands() -> list[tuple[int, list[str], str]]:
    """枚举可读取命令行、启动时间且仍存活的系统进程。"""

    processes: list[tuple[int, list[str], str]] = []
    for process in psutil.process_iter(["pid", "cmdline", "create_time", "status"]):
        try:
            info = process.info
            status = str(info.get("status") or "")
            if status in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                continue
            arguments = [str(item) for item in (info.get("cmdline") or [])]
            created = info.get("create_time")
            if not arguments or created is None:
                continue
            processes.append((int(info["pid"]), arguments, f"{float(created):.6f}"))
        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
            continue
    return processes


def descendant_process_identities(pid: int) -> tuple[ProcessIdentity, ...]:
    """记录指定进程当前全部后代的 PID 与启动时间。"""

    try:
        if os.name == "nt":
            # 快照按父到子保存，回收时再反转。不能把误连的旧分支写入关闭快照。
            targets = _windows_process_targets(pid, tree=True)
            descendants = [process for process in reversed(targets) if process.pid != pid]
        else:
            descendants = psutil.Process(pid).children(recursive=True)
    except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
        return ()
    identities: list[ProcessIdentity] = []
    for process in descendants:
        try:
            identities.append(
                ProcessIdentity(
                    pid=process.pid,
                    started_at=f"{process.create_time():.6f}",
                )
            )
        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
            continue
    return tuple(identities)


def process_identity_exists(identity: ProcessIdentity) -> bool:
    """确认进程仍存活且启动时间与快照一致。"""

    return process_started_at(identity.pid) == identity.started_at and pid_exists(
        identity.pid
    )


def process_identity_exited(identity: ProcessIdentity) -> bool:
    """只有原进程消失、已退出或 PID 已重用才能确认退出，权限不足时继续等待。"""

    try:
        process = psutil.Process(identity.pid)
        return (f"{process.create_time():.6f}" != identity.started_at
                or process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD})
    except (psutil.NoSuchProcess, ProcessLookupError):
        return True
    except (psutil.AccessDenied, PermissionError):
        return False


def terminate_process_identities(
    identities: tuple[ProcessIdentity, ...],
    *,
    force: bool = False,
) -> None:
    """按身份快照终止后代，忽略已经退出或已被 PID 重用的目标。"""

    protected = _windows_protected_pids() if os.name == "nt" and identities else set()
    denied: list[int] = []
    for identity in reversed(identities):
        if identity.pid in protected or (os.name != "nt" and not process_identity_exists(identity)):
            continue
        try:
            process = psutil.Process(identity.pid)
            if os.name == "nt":
                # 在同一个进程对象上核对身份并发信号，避免用已复用的 PID 重建目标。
                if f"{process.create_time():.6f}" != identity.started_at:
                    continue
                if process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                    continue
            if force:
                process.kill()
            else:
                process.terminate()
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except psutil.AccessDenied:
            denied.append(identity.pid)
    if denied:
        joined = ", ".join(str(item) for item in denied)
        raise PermissionError(f"无权结束进程 PID {joined}")


def _windows_protected_pids() -> set[int]:
    """保护调用方及祖先，遇到已复用的父 PID 或重复节点时停止向上追溯。"""

    current = os.getpid()
    protected = {current}
    with suppress(psutil.Error, OSError):
        child = psutil.Process(current)
        while (parent_pid := child.ppid()) and parent_pid not in protected:
            try:
                parent = psutil.Process(parent_pid)
                # 失效的父 PID 可能正好被新建的 CLI 复用，不能把它误认为祖先。
                if parent.create_time() > child.create_time():
                    break
            except (psutil.AccessDenied, PermissionError):
                # 已知父 PID 但无法验证时保守保护，不能再沿未知身份向上追溯。
                protected.add(parent_pid)
                break
            protected.add(parent_pid)
            child = parent
    return protected


def _windows_process_targets(pid: int, *, tree: bool) -> list[psutil.Process]:
    """返回 Windows 目标进程，并找回直接父进程已退出的后代。"""

    protected = _windows_protected_pids()
    if pid in protected:
        return []
    try:
        root = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        root = None
    if not tree:
        return [root] if root is not None else []

    # 已退出的根进程没有时间可查，仅第一层按原父 PID 找回。读取受限时不放宽筛选。
    root_started = None
    if root is not None:
        try:
            root_started = root.create_time()
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            root = None
        except (psutil.AccessDenied, PermissionError):
            return [root]

    children_by_parent: dict[int, list[psutil.Process]] = {}
    for process in psutil.process_iter(["pid", "ppid"]):
        try:
            parent_pid = int(process.info["ppid"])
        except (KeyError, TypeError, ValueError, psutil.Error):
            continue
        children_by_parent.setdefault(parent_pid, []).append(process)

    descendants: list[psutil.Process] = []
    pending = [(pid, root_started)]
    seen = protected | {pid}
    while pending:
        parent_pid, parent_started = pending.pop()
        for child in children_by_parent.get(parent_pid, []):
            if child.pid in seen:
                continue
            # Windows 保留的是创建时的父 PID。逐层比较，不能仅用根进程的时间作下界。
            try:
                started = child.create_time()
                if parent_started is not None and started < parent_started:
                    continue
                if not child.is_running():
                    continue
            except (psutil.Error, OSError):
                continue
            seen.add(child.pid)
            descendants.append(child)
            pending.append((child.pid, started))

    # 枚举期间原 PID 可能重新出现，不能将两代进程树混在一起回收。
    try:
        current = psutil.Process(pid)
        if root_started is None or current.create_time() != root_started:
            return []
    except psutil.NoSuchProcess:
        root = None
    except (psutil.AccessDenied, PermissionError):
        return [root] if root is not None else []

    targets = list(reversed(descendants))
    if root is not None:
        targets.append(root)
    return targets


def terminate_process(
    pid: int,
    *,
    force: bool = False,
    tree: bool = True,
    tracked: set[ProcessIdentity] | None = None,
) -> None:
    """发送终止信号，需要确认退出的调用方可同时收集已发现的后代身份。"""

    if pid <= 0:
        return
    if os.name != "nt":
        descendants = ()
        if tree:
            # 枚举只是为了补收自行脱离进程组的后代。系统可能拒绝枚举却允许给本组发信号。
            with suppress(OSError, psutil.Error):
                descendants = descendant_process_identities(pid)
            if tracked is not None:
                # 先记录再发信号，部分进程拒绝终止时仍能复核已脱离进程组的后代。
                tracked.update(descendants)
        target_signal = signal.SIGKILL if force else signal.SIGTERM
        try:
            if tree:
                os.killpg(pid, target_signal)
            else:
                os.kill(pid, target_signal)
        finally:
            if descendants:
                terminate_process_identities(descendants, force=force)
        return

    targets = _windows_process_targets(pid, tree=tree)
    denied: list[int] = []
    for process in targets:
        try:
            if tracked is not None and process.pid != pid:
                with suppress(OSError, psutil.Error):
                    tracked.add(ProcessIdentity(process.pid, f"{process.create_time():.6f}"))
            if force:
                process.kill()
            else:
                process.terminate()
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except psutil.AccessDenied:
            denied.append(process.pid)
    if denied:
        joined = ", ".join(str(item) for item in denied)
        raise PermissionError(f"无权结束进程 PID {joined}")


def process_group_alive(group: int) -> bool:
    """仅探测已创建的 POSIX 进程组。无权发送信号不能当作退出。"""

    if os.name == "nt" or group <= 0:
        return False
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if sys.platform.startswith("linux"):
        # 容器的 PID 1 可能不回收孤儿进程。只有确认组内全是僵尸才忽略仍存在的组。
        found = False
        try:
            for pid in psutil.pids():
                try:
                    if os.getpgid(pid) != group:
                        continue
                except ProcessLookupError:
                    continue
                if pid_exists(pid):
                    return True
                found = True
        except (OSError, psutil.Error):
            return True
        if found:
            return False
    return True


def reap_child(pid: int) -> None:
    """仅在 POSIX 当前进程是父进程时回收已经退出的子进程。"""

    if os.name == "nt" or not hasattr(os, "waitpid"):
        return
    with suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)
