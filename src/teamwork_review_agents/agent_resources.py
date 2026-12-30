"""只统计当前 Agent 直接启动的本地命令及其后代，不分摊服务进程或远程模型负载。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

import psutil


_active: ContextVar[AgentResources | None] = ContextVar("agent_resources", default=None)


def watch_agent_process(process: Any) -> None:
    """异步命令和 to_thread 中的 Git 共用入口，非 Agent 流程不登记。"""

    scope = _active.get()
    if scope is not None and isinstance(getattr(process, "pid", None), int):
        scope.loop.call_soon_threadsafe(scope.add, process)


def process_sample(roots: tuple[Any, ...]) -> dict[tuple[int, float], tuple[int, float]]:
    """按进程身份去重，读取各进程自身的 CPU 秒数，不重复计入已退出的子进程。"""

    processes = {}
    for root in roots:
        if root.returncode is not None:
            continue
        try:
            parent = psutil.Process(root.pid)
            processes[parent.pid] = parent
            for child in parent.children(recursive=True):
                processes[child.pid] = child
        except (psutil.Error, OSError):
            continue
    sample = {}
    for process in processes.values():
        try:
            with process.oneshot():
                cpu = process.cpu_times()
                sample[process.pid, process.create_time()] = (process.memory_info().rss, cpu.user + cpu.system)
        except (psutil.Error, OSError):
            continue
    return sample


class AgentResources:
    """运行内聚合，周期性保存快照。进程结束后只保留累计值，不保留命令或路径。"""

    def __init__(self, publish: Callable[[dict], None]) -> None:
        self.publish = publish
        self.loop = asyncio.get_running_loop()
        self.roots: dict[int, Any] = {}
        self.wake = asyncio.Event()
        self.closed = False
        self.peak = 0
        self.cpu_seconds = 0.0
        self.samples = 0
        self.previous: dict[tuple[int, float], float] = {}

    def add(self, process: Any) -> None:
        """只在事件循环上修改集合，首条命令启动后立即采样。"""

        if not self.closed:
            self.roots[process.pid] = process
            self.wake.set()

    def record(self, values: dict[tuple[int, float], tuple[int, float]]) -> None:
        """峰值取同一采样时刻的进程树总和。短命进程可能未被采到。"""

        if not values:
            return
        self.samples += 1
        self.peak = max(self.peak, sum(rss for rss, _ in values.values()))
        for identity, (_, seconds) in values.items():
            self.cpu_seconds += max(0.0, seconds - self.previous.get(identity, 0.0))
            self.previous[identity] = seconds

    def snapshot(self) -> dict:
        """平均 CPU 以单核为 100%，分母包括等待模型返回的执行时间。"""

        elapsed = max(time.monotonic() - self.start, 0.001)
        return {
            "peak_rss_bytes": self.peak, "samples": self.samples,
            "cpu_seconds": round(self.cpu_seconds, 3),
            "cpu_percent": round(self.cpu_seconds * 100 / elapsed, 1),
        }

    async def _sample(self) -> None:
        """进程检查和数据库写入均在工作线程进行，观测失败不改变运行结果。"""

        next_write = 0.0
        while not self.closed:
            self.wake.clear()
            self.roots = {pid: root for pid, root in self.roots.items() if root.returncode is None}
            if not self.roots:
                await self.wake.wait()
                continue
            try:
                self.record(await asyncio.to_thread(process_sample, tuple(self.roots.values())))
                if self.samples and time.monotonic() >= next_write and not self.closed:
                    next_write = time.monotonic() + 5
                    await asyncio.to_thread(self.publish, self.snapshot())
            except Exception:
                logging.getLogger(__name__).warning("Agent 进程采样失败", exc_info=True)
            if not self.closed:
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=0.5)
                except TimeoutError:
                    pass

    async def __aenter__(self) -> AgentResources:
        self.start = time.monotonic()
        self.token = _active.set(self)
        self.task = asyncio.create_task(self._sample())
        return self

    async def __aexit__(self, *exc: object) -> None:
        """等待采样写入结束再结算，避免最后一批数据被较早的结果覆盖。"""

        _active.reset(self.token)
        self.closed = True
        self.wake.set()
        await asyncio.gather(self.task, return_exceptions=True)
        if self.samples:
            try:
                await asyncio.to_thread(self.publish, self.snapshot())
            except Exception:
                logging.getLogger(__name__).warning("Agent 资源统计保存失败", exc_info=True)
