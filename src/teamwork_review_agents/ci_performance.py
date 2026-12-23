"""本地 CI 共享电脑调度与脚本内部耗时统计。"""

from __future__ import annotations

import re
import threading
import time
from typing import Any, Literal

import psutil


# 一条脚本可能拉起多个测试进程。只限制命令准入，不改脚本及其子进程设置。
_sample_lock = threading.Lock()
_sample_expiry = 0.0
_sample = (1, "资源采样不可用")


def _probe_capacity() -> tuple[int, str]:
    """观察整机负载，其他程序占用的资源也计入。仅在工作线程中采样。"""

    try:
        if (psutil.cpu_count() or 1) < 8:
            return 1, "逻辑 CPU 少于 8 核"
        if psutil.virtual_memory().available < 6 * 1024**3:
            return 1, "可用内存低于 6 GiB"
        if psutil.cpu_percent(interval=0.1) >= 60:
            return 1, "CPU 使用率达到 60%"
        return 2, "共享电脑模式"
    except (OSError, RuntimeError, psutil.Error):
        return 1, "资源采样不可用"


def command_capacity(shared: bool, ceiling: int | None) -> tuple[int | None, str]:
    """跨仓库短时复用采样，等待重试不会为每条分支反复测量 CPU。"""

    global _sample_expiry, _sample
    if not shared or ceiling == 1:
        return ceiling, "固定上限" if ceiling else ""
    with _sample_lock:
        if time.monotonic() >= _sample_expiry:
            _sample = _probe_capacity()
            _sample_expiry = time.monotonic() + 2
        limit, reason = _sample
    return min(ceiling, limit) if ceiling else limit, reason


class CIExecutionClock:
    """整次 CI 共享执行预算。只有本次运行纯等全局名额时才暂停计时。"""

    def __init__(self, timeout_seconds: float | None) -> None:
        self._started = time.monotonic()
        self._timeout = timeout_seconds
        self._running: set[int] = set()
        self._waiting: dict[int, float] = {}
        self._paused_at: float | None = None
        self._paused_seconds = 0.0
        self._command_wait = 0.0

    def is_waiting(self, index: int) -> bool:
        """同一等待期间反复申请名额只记录一次调度日志。"""

        return index in self._waiting

    def update(self, index: int, state: Literal["waiting", "running", "finished"]) -> None:
        """事件循环内按准入结果更新，重叠等待只暂停一次，有分支执行就恢复。"""

        now = time.monotonic()
        if state == "waiting":
            self._waiting.setdefault(index, now)
        else:
            if index in self._waiting:
                self._command_wait += now - self._waiting.pop(index)
            if state == "running":
                self._running.add(index)
            else:
                self._running.discard(index)

        if self._waiting and not self._running:
            if self._paused_at is None:
                self._paused_at = now
        elif self._paused_at is not None:
            self._paused_seconds += now - self._paused_at
            self._paused_at = None

    def finish_phase(self) -> None:
        """取消或异常可能没有步骤终态，结清等待后下一阶段可复用步骤编号。"""

        for index in self._running.union(self._waiting):
            self.update(index, "finished")

    def elapsed(self) -> float:
        """扣除纯排队的实际执行耗时，准备、快照和所有检查共享同一时间轴。"""

        end = self._paused_at if self._paused_at is not None else time.monotonic()
        return end - self._started - self._paused_seconds

    def remaining(self) -> float | None:
        """手动预热不设截止时间，但仍统计等待。"""

        return None if self._timeout is None else self._timeout - self.elapsed()

    def record_wait(self, performance: dict[str, Any]) -> None:
        """纯排队按实际时间统计，另保留各命令含重叠部分的累计等待。"""

        now = time.monotonic()
        pending = now - self._paused_at if self._paused_at is not None else 0.0
        performance["queue_only_seconds"] = self._paused_seconds + pending
        if self._waiting or self._command_wait:
            performance["queue_seconds"] = self._command_wait + sum(now - start for start in self._waiting.values())


# 只识别独占一行的显式标题。普通 pytest 进度行及长日志不产生记录。
_COLOR = re.compile(r"\x1b\[[0-9;]*m")
_HEADER = re.compile(
    r"(?:\[G\d+(?:\.\d+)+\]\s+.+|(={4,8})\s+[^=\s][^=]*\s+\1|::group::.+|\[TRA:stage\]\s+.+)"
)
_MAX_STAGES = 100
_MAX_LINE = 512


class ScriptStages:
    """每个命令独立消费脱敏后的输出，跨块拼行，按标题间隔近似计时。"""

    def __init__(self, step: str, results: list[dict[str, Any]]) -> None:
        self.step = step[:100]
        self.results = results
        self.pending = ""
        self.current: dict[str, Any] | None = None
        self.started = 0.0

    def _end(self, now: float) -> None:
        """最后一个阶段延续到进程退出或取消。"""

        if self.current is not None:
            self.current["seconds"] = max(0.0, now - self.started)
            self.current = None

    def feed(self, text: str) -> None:
        """超长行只保留一个超限前缀，避免把后续片段误当作新标题。"""

        if self.current is None and len(self.results) >= _MAX_STAGES:
            return
        lines = text.split("\n")
        lines[0] = self.pending + lines[0]
        self.pending = lines.pop()[:_MAX_LINE + 1]
        for line in lines:
            # 大型测试日志大多是进度和普通正文，避免逐行执行正则。
            if len(line) > _MAX_LINE or not line.lstrip().startswith(("[", "=", ":", "\x1b")):
                continue
            title = _COLOR.sub("", line).strip()
            if title == "::endgroup::":
                self._end(time.monotonic())
            elif _HEADER.fullmatch(title):
                now = time.monotonic()
                self._end(now)
                if len(self.results) >= _MAX_STAGES:
                    break
                title = title.strip("=").removeprefix("::group::").removeprefix("[TRA:stage]").strip()
                if title:
                    self.started = now
                    self.current = {"step": self.step, "name": title[:120]}
                    self.results.append(self.current)

    def finish(self) -> None:
        """处理没有换行符的最后一行。"""

        self.feed("\n")
        self._end(time.monotonic())
