"""只保存一次远端同步的安全进度，供配置写锁之外的管理接口读取。"""

from __future__ import annotations

import errno
import threading
import time
from typing import Any

from .workspace import GitProgressEvent


# 阶段由实际执行路径选择。没有本地检出或只切换协议时，不展示不存在的克隆任务。
_STEPS = {
    "check": "检查仓库与配置",
    "api": "校验目标项目权限",
    "remote": "检查远端与默认分支",
    "clone": "克隆新仓库",
    "fetch": "更新远端分支",
    "archive": "归档旧仓库与历史记录",
    "publish": "保存配置并重新加载",
}


class ProjectCheckError(ValueError):
    """项目校验中仅包含固定提示和状态码的错误。"""


class RepositorySync:
    """工作线程记录阶段与 Git 进展，事件循环只短暂持锁复制快照。"""

    def __init__(self, repository_id: str, operation_id: str) -> None:
        self.repository_id = repository_id
        self.operation_id = operation_id
        self._lock = threading.Lock()
        self._started = time.time()
        self._last = self._started
        self._finished: float | None = None
        self._steps = ["check"]
        self._stage = "check"
        self._git: dict[str, Any] | None = None
        self._error: str | None = None
        self._recovering = False

    def plan(self, *, online: bool, checked_out: bool, archive: bool) -> None:
        """只列出本次保存确实需要的步骤。"""

        steps = ["check"]
        if online:
            steps.extend(("api", "remote"))
            if checked_out:
                steps.append("clone" if archive else "fetch")
        if archive:
            steps.append("archive")
        with self._lock:
            self._steps = [*steps, "publish"]

    def enter(self, stage: str) -> None:
        """非 Git 阶段以实际切换时间为进展，不推算整体完成率。"""

        with self._lock:
            self._stage = stage
            self._last = time.time()
            self._git = None

    def git(self, event: GitProgressEvent) -> None:
        """只保留解析器生成的阶段和数值，命令参数、错误原文与凭据均不进入快照。"""

        with self._lock:
            if event.last_progress_at is not None:
                self._last = max(self._last, event.last_progress_at)
            if event.state == "timed_out":
                self._error = f"Git 连续 {event.timeout_seconds} 秒没有有效进展，请检查网络和 Git 认证"
            if event.progress:
                self._git = {key: event.progress.get(key) for key in (
                    "stage", "label", "percent", "current", "total", "received_bytes", "bytes_per_second",
                )}

    def recovering(self) -> None:
        """回滚时仍保留出现问题的阶段。"""

        with self._lock:
            self._recovering = True
            self._last = time.time()

    def fail(self, cause: BaseException, *, pending_recovery: bool = False) -> None:
        """只使用可信提示和固定原因，禁止把配置校验输入、远端输出或系统路径带到进度接口。"""

        if pending_recovery:
            message = "仓库迁移仍需恢复，请重启后台完成恢复或清理"
        elif isinstance(cause, ProjectCheckError):
            # 项目校验只生成固定文案和上游状态码。
            message = str(cause)
        elif isinstance(cause, PermissionError):
            message = "没有文件读写权限，请检查仓库和归档目录权限"
        elif isinstance(cause, OSError) and cause.errno == errno.ENOSPC:
            message = "本地磁盘空间不足，请释放空间后重试"
        elif self._stage in {"remote", "fetch", "clone"}:
            message = "请检查远端地址、默认分支、网络及 Git 读取权限"
        elif self._stage == "archive":
            message = "请检查旧仓库、归档目录和数据库的可用状态"
        elif self._stage == "publish":
            message = "请核对配置文件和后台已加载的版本"
        else:
            message = "请检查仓库配置和正在执行的任务"
        self.finish(message)

    def finish(self, error: str | None = None) -> None:
        """直到运行时重载完成才标记成功。"""

        with self._lock:
            self._finished = time.time()
            self._recovering = False
            self._error = (self._error or error) if error else None

    def snapshot(self) -> dict[str, Any]:
        """轮询和心跳不会推进最近进展时间。"""

        with self._lock:
            now = self._finished or time.time()
            return {
                "operation_id": self.operation_id,
                "repository_id": self.repository_id,
                "status": "running" if self._finished is None else "failed" if self._error else "completed",
                "steps": [{"key": key, "label": _STEPS[key]} for key in self._steps],
                "stage": self._stage,
                "elapsed_seconds": max(0, int(now - self._started)),
                "last_progress_at": self._last,
                "idle_seconds": max(0, int(now - self._last)),
                "progress": self._git,
                "recovering": self._recovering,
                "error": self._error if self._finished else None,
            }
