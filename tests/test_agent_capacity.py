"""动态并发只控制新根任务，资源统计按运行和尝试隔离。"""

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from teamwork_review_agents import agent_capacity
from teamwork_review_agents.agent_capacity import AgentCapacity, GIB, HostLoad, load_target
from teamwork_review_agents.agent_resources import AgentResources, watch_agent_process
from teamwork_review_agents.config import RuntimeConfig
from teamwork_review_agents.config_manager import ConfigManager
from teamwork_review_agents.models import AgentResult
from teamwork_review_agents.runtime import BackgroundRuntime
from teamwork_review_agents.state import StateStore
from test_environment_and_web import write_config


@pytest.mark.parametrize("cpu,available,expected", [
    (39.9, 8, 8), (40, 9, 6), (60, 9, 4), (75, 9, 2), (90, 9, 1),
    (5, 7.99, 6), (5, 5, 6), (5, 3, 4), (5, 2, 2), (5, 1, 1), (5, .99, 0),
    (82, 4, 2), (41, 2, 2),
])
def test_host_levels(cpu, available, expected):
    """边界按整机 CPU 与 GiB 分别分档，再取更严格值。"""

    assert load_target(HostLoad(cpu, int(available * GIB)))[0] == expected


def test_delays_and_recovery():
    """短暂抖动不降档，连续繁忙十秒降档，空闲每三十秒加一。"""

    cfg = RuntimeConfig()
    state = AgentCapacity(lambda: cfg)
    idle = HostLoad(20, 10 * GIB)
    busy = HostLoad(80, 10 * GIB)
    for at, load, expected in [
        (0, idle, 8), (5, busy, 8), (10, idle, 8), (15, busy, 8), (24, busy, 8),
        (25, busy, 2), (30, idle, 2), (59, idle, 2), (60, idle, 3), (90, idle, 4),
        (91, HostLoad(45, 8 * GIB, True), 0), (92, idle, 0), (122, idle, 1),
    ]:
        state.update(load, at)
        assert state.limit == expected
    state.update(None, 127)
    assert state.limit == 1 and state.queue_reason() == "host_unavailable"
    cfg.agent_dynamic_concurrency = False
    cfg.max_concurrent_agents = 4
    cfg.agent_concurrency_limit = 5
    state.update(HostLoad(92, 0), 135)
    assert state.limit == 4 and state.queue_reason() == "fixed"


def test_pause_survives_sampling_failures_and_config_reload():
    """恢复观察期内的故障或动态配置修改不能提前放开暂停。"""

    cfg = RuntimeConfig()
    state = AgentCapacity(lambda: cfg)
    idle = HostLoad(5, 12 * GIB)
    state.update(None, 0)
    assert state.limit == 1
    state.update(HostLoad(5, GIB // 2), 5)
    state.update(idle, 10)
    state.update(None, 15)
    assert state.limit == 0 and state.queue_reason() == "host_unavailable"
    cfg.max_concurrent_agents = 3
    state.update(idle, 20)
    assert state.limit == 0 and state.queue_reason() == "host_recovering"
    state.update(idle, 50)
    assert state.limit == 1 and state.snapshot()["maximum"] == 3


def test_config_minimum_and_critical_override():
    """正常最小并发仍受严重内存保护和固定上限约束。"""

    cfg = RuntimeConfig(agent_min_concurrency=3, agent_concurrency_limit=4)
    state = AgentCapacity(lambda: cfg)
    state.update(HostLoad(95, 5 * GIB), 0)
    assert state.limit == 3
    state.update(HostLoad(0, 500), 5)
    assert state.limit == 0
    for invalid in ({"agent_min_concurrency": 3, "max_concurrent_agents": 2},
                    {"agent_sample_interval_seconds": 0}, {"agent_min_concurrency": 0}):
        with pytest.raises(ValidationError):
            RuntimeConfig(**invalid)


async def test_shared_monitor_and_scoped_status(tmp_path, monkeypatch):
    """多请求只采样一次，切换编排器和筛选仓库不改变全局容量。"""

    calls = []

    def sample():
        calls.append(1)
        return HostLoad(50, 9 * GIB)

    monkeypatch.setattr(agent_capacity, "sample_host", sample)
    runtime = BackgroundRuntime(ConfigManager(write_config(tmp_path)))
    old = runtime._orchestrator.executor
    await asyncio.gather(*(old.capacity.refresh() for _ in range(20)))
    assert len(calls) == 1 and old.capacity.limit == 6
    assert runtime._new_orchestrator().executor.capacity is old.capacity
    cfg = runtime.manager.config.runtime
    cfg.max_concurrent_agents = 3
    await old.capacity.refresh()
    assert old.capacity.limit == 3
    reserve(runtime.store, "other")
    assert admit(runtime.store, "other", 3)[0]
    snapshot = (await runtime.snapshot("first"))["agent_capacity"]
    assert snapshot["agents"] == 1 and snapshot["limit"] == 3 and len(calls) == 1


def reserve(store, key, parent=None):
    """创建独立任务，使用与线上相同的幂等入口。"""

    return store.begin_agent_run(
        proposed_run_id=key, root_run_id=parent, parent_run_id=parent, idempotency_key=key, event_id=None,
        rule_name="review", agent_name="reviewer", resource_key=key, repository_id="second", prompt="测试", max_attempts=2,
    )


def admit(store, key, limit, root=True):
    """共享同一个数据库事务中的全局限额、主机限额和写锁检查。"""

    return store.try_acquire_agent_run_capacity(
        key, global_limit=8, runtime_limit=8, agent_limit=None, acquire_global=root,
        host_limit=limit, host_reason="host_critical" if not limit else "host_memory",
    )


def test_concurrent_admission_and_no_preemption(tmp_path):
    """并发申请不会穿透上限，暂停后已有任务可以继续和调用子任务。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    keys = [str(i) for i in range(10)]
    for key in keys:
        reserve(store, key)
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda key: admit(store, key, 3), keys))
    assert results.count((True, None)) == 3 and results.count((False, "host_memory")) == 7
    running = keys[results.index((True, None))]
    queued = keys[results.index((False, "host_memory"))]
    assert admit(store, queued, 0) == (False, "host_critical")
    assert store.get_run(queued)["queue_reason"] == "host_critical"
    assert admit(store, running, 0)[0]
    reserve(store, "sub", running)
    assert admit(store, "sub", 0, root=False)[0]
    assert store.scheduler_counts() == {
        "agents": 3, "local_agents": 3, "model_requests": 0, "model_waiting": 0,
        "resuming": 0, "waiting": 7, "ci_commands": 0,
    }
    assert admit(store, queued, 4)[0]
    assert store.get_run(queued)["queue_reason"] is None


async def test_process_tree_sampler_and_retry(tmp_path):
    """采样独立 Python 子进程，确保终态可查询且重试不保留前次数据。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    reserve(store, "task")
    assert store.mark_agent_run_preparing("task")
    async with AgentResources(lambda data: store.update_agent_resources("task", 1, data)) as scope:
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(1.2)")
        await asyncio.to_thread(watch_agent_process, process)
        await process.wait()
    record = store.get_run("task")["resource_usage"]
    assert scope.task.done() and record["samples"] >= 1 and record["peak_rss_bytes"] > 0
    assert record["cpu_seconds"] >= 0 and record["cpu_percent"] >= 0
    store.finish_agent_run(AgentResult(run_id="task", root_run_id="task", agent_name="reviewer", status="failed"))
    assert store.get_run("task")["resource_usage"] == record
    assert reserve(store, "task").attempts == 2
    assert store.mark_agent_run_running("task")
    store.update_agent_resources("task", 1, record)
    assert store.get_run("task")["resource_usage"] is None


async def test_cpu_deltas_and_nested_attempts():
    """CPU 按进程身份累计，内存按同时刻取峰值，子任务单独统计。"""

    parent, child = [], []
    async with AgentResources(parent.append) as outer:
        outer.record({(1, 1): (30, .1), (2, 2): (20, .2)})
        async with AgentResources(child.append) as inner:
            inner.record({(9, 3): (80, .1)})
        outer.record({(1, 1): (40, .3), (2, 4): (5, .01)})
    assert parent[-1]["peak_rss_bytes"] == 50 and child[-1]["peak_rss_bytes"] == 80
    assert parent[-1]["cpu_seconds"] == .51
