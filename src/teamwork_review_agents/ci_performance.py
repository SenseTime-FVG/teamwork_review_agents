"""本地 CI 共享电脑调度、命令内存峰值与脚本内部耗时统计。"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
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
        if psutil.virtual_memory().available < 3 * 1024**3:
            return 1, "可用内存低于 3 GiB"
        if psutil.cpu_percent(interval=0.1) >= 75:
            return 1, "CPU 使用率达到 75%"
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


def _process_tree_rss(roots: tuple[int, ...]) -> int:
    """只汇总本轮仍可读取的命令及后代，同一 PID 在一次采样中只计一次。"""

    processes: dict[int, psutil.Process] = {}
    for pid in roots:
        try:
            root = psutil.Process(pid)
            processes[pid] = root
            for child in root.children(recursive=True):
                processes[child.pid] = child
        except (psutil.Error, OSError):
            # 根进程可能已退出，继续读取其他并行分支。
            continue
    total = 0
    for process in processes.values():
        try:
            total += process.memory_info().rss
        except (psutil.Error, OSError):
            # 测试经常创建短命子进程，不能因此丢弃整次采样。
            continue
    return total


class CIMemorySampler:
    """同一 CI 的各分支共享采样时刻，跨阶段只保留一个驻留内存峰值。"""

    def __init__(self, performance: dict[str, Any], publish: Callable[[int], None] | None) -> None:
        self._performance = performance
        self._publish = publish
        self._published = 0
        self._next_publish = 0.0
        self._commands: set[asyncio.subprocess.Process] = set()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def watch(self, process: asyncio.subprocess.Process) -> None:
        """命令获准且成功创建后立即唤醒采样器，纯排队阶段不枚举进程。"""

        self._commands.add(process)
        self._wake.set()
        if self._task is None:
            self._task = asyncio.create_task(self._sample())

    async def _sample(self) -> None:
        """进程查询和限频写入均放到工作线程，不阻塞输出、超时和取消。"""

        while True:
            self._wake.clear()
            self._commands = {p for p in self._commands if p.returncode is None}
            if not self._commands:
                await self._wake.wait()
                continue
            try:
                total = await asyncio.to_thread(_process_tree_rss, tuple(p.pid for p in self._commands))
                peak = max(total, self._performance.get("peak_rss_bytes", 0))
                if peak:
                    self._performance["peak_rss_bytes"] = peak
                # 首次有值立即展示，以后最多每三秒发布一次增长，终态由运行记录完整落库。
                if self._publish and peak > self._published and time.monotonic() >= self._next_publish:
                    self._next_publish = time.monotonic() + 3
                    await asyncio.to_thread(self._publish, peak)
                    self._published = peak
            except Exception:
                # 观测故障不改变测试结果，也不把内部错误写入 CI 输出。
                logging.getLogger(__name__).warning("本地 CI 内存峰值采样或更新失败", exc_info=True)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=0.5)
            except TimeoutError:
                pass

    async def finish_phase(self) -> None:
        """准备或检查阶段退出时回收采样任务，避免快照处理期间继续跟踪旧命令。"""

        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._commands.clear()


# 不同 StateStore 实例可能指向同一数据库。事件只用于唤醒，准入顺序由数据库决定。
_wait_lock = threading.Lock()
_waiters: dict[Path, dict[asyncio.Event, asyncio.AbstractEventLoop]] = {}


@contextmanager
def command_notification(database: Path | None):
    """申请前登记，防止容量在事务返回和开始等待之间释放。"""

    event = asyncio.Event()
    if database is None:
        yield event
        return
    with _wait_lock:
        _waiters.setdefault(database, {})[event] = asyncio.get_running_loop()
    try:
        yield event
    finally:
        with _wait_lock:
            del _waiters[database][event]
            if not _waiters[database]:
                del _waiters[database]


def notify_commands(database: Path) -> None:
    """事务提交后从数据库线程通知等待者，已关闭的事件循环无须再唤醒。"""

    with _wait_lock:
        waiting = list(_waiters.get(database, {}).items())
    for event, loop in waiting:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            continue


class CIExecutionClock:
    """整次 CI 共享执行预算。只有本次运行纯等全局名额时才暂停计时。"""

    def __init__(
        self, timeout_seconds: float | None,
        publish_queue: Callable[[float, float | None], None] | None = None,
    ) -> None:
        self.database: Path | None = None
        self._publish_queue = publish_queue
        self._publish_lock = asyncio.Lock()
        self._published_wait: tuple[float, float | None] = (0.0, None)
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

    async def publish_wait(self) -> None:
        """按顺序同步已结算的等待和当前等待起点，重复申请名额不重复写库。"""

        if self._publish_queue is None:
            return
        async with self._publish_lock:
            # 并行分支可能在等待写入期间已切换状态，在锁内读取最新进度。
            state = (self._paused_seconds, self._paused_at)
            if state == self._published_wait:
                return
            # 执行预算使用单调时钟，浏览器需要可与运行起止时间比较的时间戳。
            started_at = None if self._paused_at is None else time.time() - (time.monotonic() - self._paused_at)
            try:
                await asyncio.to_thread(self._publish_queue, self._paused_seconds, started_at)
                self._published_wait = state
            except Exception:
                # 短暂写入失败不影响 CI 结果，下次更新或终态记录会补齐。
                logging.getLogger(__name__).warning("本地 CI 排队进度更新失败", exc_info=True)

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
