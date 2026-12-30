"""根 Agent 共用的主机采样与准入上限，运行中的任务不参与抢占。"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import math
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

import psutil

from .ci_performance import command_capacity
from .config import RuntimeConfig

GIB = 1024 ** 3


@dataclass(frozen=True)
class HostLoad:
    """CPU 使用率按整机归一化，可用内存包含可回收缓存。"""

    cpu: float
    available: int
    critical: bool = False


def _critical_pressure() -> bool:
    """macOS 的严重压力可能早于可用内存触底，读不到内核指标时仍使用内存阈值。"""

    if sys.platform != "darwin":
        return False
    try:
        level = ctypes.c_int()
        size = ctypes.c_size_t(ctypes.sizeof(level))
        result = ctypes.CDLL(None).sysctlbyname(
            b"kern.memorystatus_vm_pressure_level", ctypes.byref(level), ctypes.byref(size), None, 0,
        )
        return result == 0 and level.value == 4
    except (OSError, AttributeError):
        return False


def sample_host() -> HostLoad | None:
    """工作线程短时采样，避免不同线程第一次非阻塞 CPU 查询返回零。"""

    try:
        cpu = psutil.cpu_percent(interval=0.1)
        available = psutil.virtual_memory().available
        if math.isfinite(cpu) and 0 <= cpu <= 100 and available >= 0:
            return HostLoad(cpu, available, _critical_pressure())
    except Exception:
        # 指标读取异常不能导致所有等待者退出，按不可用策略收紧额度。
        logging.getLogger(__name__).warning("主机负载采样失败", exc_info=True)
    return None


def load_target(load: HostLoad | None) -> tuple[int, str]:
    """两项指标分别分档，记录实际限制名额的原因。"""

    if load is None:
        return 1, "host_unavailable"
    if load.critical or load.available < GIB:
        return 0, "host_critical"
    tiers = (8, 6, 4, 2, 1)
    cpu = tiers[sum(load.cpu >= edge for edge in (40, 60, 75, 90))]
    memory = tiers[sum(load.available < edge * GIB for edge in (8, 5, 3, 2))]
    if min(cpu, memory) == 8:
        return 8, "host_idle"
    if cpu == memory:
        return cpu, "host_both"
    return (cpu, "host_cpu") if cpu < memory else (memory, "host_memory")


def _policy(cfg: RuntimeConfig) -> tuple[bool, int, int]:
    """固定模式沿用旧配置，动态模式还受最高负载档位约束。"""

    maximum = min(cfg.max_concurrent_agents, cfg.agent_concurrency_limit)
    if cfg.agent_dynamic_concurrency:
        maximum = min(maximum, 8)
    return cfg.agent_dynamic_concurrency, cfg.agent_min_concurrency, maximum


class AgentCapacity:
    """同一服务的旧编排器、新编排器和诊断任务共用策略及稳定期。"""

    def __init__(self, runtime: Callable[[], RuntimeConfig]) -> None:
        self.runtime = runtime
        self.lock = asyncio.Lock()
        self.sampled: float | None = None
        self.load: HostLoad | None = None
        self.limit = 0
        self.reason = "host_unavailable"
        self.target, self.target_reason = self.limit, self.reason
        self.direction = 0
        self.since = 0.0
        self.ci: tuple[int | None, str] = (None, "")
        self.signature: tuple[bool, int, int] | None = None

    def update(self, load: HostLoad | None, now: float) -> None:
        """同方向波动不重置计时。降档取持续超限期间最宽松的一档，防止瞬时峰值误降。"""

        signature = _policy(self.runtime())
        dynamic, minimum, maximum = signature
        target, reason = load_target(load)
        if not dynamic:
            target, reason = maximum, "fixed"
        elif load is None and self.sampled is not None and self.limit == 0:
            # 严重内存压力后必须实际观测到恢复，不能因采样失败开放一个名额。
            target = 0
        elif target and load is not None:
            target = min(maximum, max(minimum, target))
        reset = self.signature != signature and not (dynamic and self.sampled is not None and self.limit == 0)
        self.signature = signature
        self.load, self.sampled = load, now
        self.target, self.target_reason = target, reason
        if reset or not target or load is None or target == self.limit:
            self.limit, self.reason, self.direction = target, reason, 0
            return
        direction = 1 if target > self.limit else -1
        if direction != self.direction:
            self.direction, self.since = direction, now
            self.pending, self.pending_reason = target, reason
        if direction < 0:
            if target >= self.pending:
                self.pending, self.pending_reason = target, reason
            if now - self.since >= 10:
                self.limit, self.reason, self.direction = self.pending, self.pending_reason, 0
        elif now - self.since >= 30:
            self.limit = min(target, max(self.limit + 1, minimum))
            self.reason, self.since = reason, now
            self.direction = int(self.limit < target)

    async def refresh(self) -> None:
        """后台循环和准入均可补采样，多个等待者共享同一次结果。"""

        async with self.lock:
            cfg = self.runtime()
            now = time.monotonic()
            if self.sampled is None or now - self.sampled >= cfg.agent_sample_interval_seconds:
                self.update(await asyncio.to_thread(sample_host), time.monotonic())
            elif self.signature != _policy(cfg):
                self.update(self.load, self.sampled)

    async def monitor(self, stop: asyncio.Event) -> None:
        """即使没有排队请求和打开的网页，也持续维护稳定期。"""

        while not stop.is_set():
            await self.refresh()
            cfg = self.runtime()
            try:
                self.ci = await asyncio.to_thread(command_capacity, cfg.ci_shared_host, cfg.ci_step_concurrency_limit)
            except Exception:
                # CI 状态只用于展示，不能让独立的 CI 采样故障停止根任务调节。
                logging.getLogger(__name__).warning("读取 CI 并发额度失败", exc_info=True)
                self.ci = (None, "采样不可用")
            # 若排队请求已抢先刷新，仍以最近一次实际采样为准安排下一轮。
            due = (self.sampled or time.monotonic()) + cfg.agent_sample_interval_seconds
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(0.05, due - time.monotonic()))
            except TimeoutError:
                pass

    def queue_reason(self) -> str:
        """负载恢复观察期仍沿用保守额度，区分硬上限与临时降档。"""

        return "host_recovering" if self.direction > 0 else self.reason

    def snapshot(self) -> dict:
        """只返回用于展示的数值与原因，不暴露主机进程信息。"""

        cfg = self.runtime()
        dynamic, _, maximum = self.signature or _policy(cfg)
        return {
            "active_limit": cfg.agent_active_limit, "model_limit": cfg.model_request_limit,
            "dynamic": dynamic, "limit": self.limit, "maximum": maximum,
            "ci_limit": self.ci[0], "ci_reason": self.ci[1],
            "reason": self.queue_reason(), "target": self.target, "target_reason": self.target_reason,
            "cpu_percent": self.load.cpu if self.load else None,
            "available_bytes": self.load.available if self.load else None,
        }
