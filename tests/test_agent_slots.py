"""使用独立数据库与本地模型替身验证跨运行的调度、互斥和取消。"""

import asyncio
import time

import pytest

from teamwork_review_agents.agent_capacity import AgentCapacity, HostLoad
from teamwork_review_agents.agent_slots import AgentSlots, model_turn, scheduled_agent
from teamwork_review_agents.codex_model_client import CodexResponsesClient
from teamwork_review_agents.config import RuntimeConfig
from teamwork_review_agents.models import AgentResult
from teamwork_review_agents.run_control import active_run_control
from teamwork_review_agents.state import StateStore
from test_agent_capacity import admit, reserve
from test_sub_agent_waiting import executor_harness as executor_harness


@pytest.fixture
def scheduler(tmp_path):
    """只开放一个本地执行名额，各运行独立获取数据库连接。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    config = RuntimeConfig(agent_dynamic_concurrency=False, max_concurrent_agents=1, model_request_limit=2)
    return store, AgentCapacity(lambda: config)


def start(store, key, parent=None):
    """模拟执行器已完成工作区准备。"""

    run = reserve(store, key, parent)
    assert admit(store, key, 1, root=not parent)[0]
    assert store.mark_agent_run_running(key)
    return run


def finish(store, key, status="completed"):
    """复用正式结束路径，检查终态不会残留名额。"""

    store.finish_agent_run(AgentResult(run_id=key, root_run_id=key, agent_name="reviewer", status=status))


async def ignore(*args):
    """无须记录不参与断言的日志。"""


async def wait_for_count(store, field, count):
    """只等待具体状态，避免基于休眠时间猜测任务进度。"""

    async with asyncio.timeout(4):
        while store.scheduler_counts()[field] != count:
            await asyncio.sleep(0.01)


async def test_overlap_and_resume_priority(scheduler):
    """两条请求可并行等待，但响应必须依次恢复，新任务不能插队。"""

    store, capacity = scheduler
    replies = {key: asyncio.Event() for key in ("a", "b")}
    order = []
    stages = []
    first_resumed = asyncio.Event()

    async def record(kind, data):
        stages.append(data["stage"])

    async def review(run):
        async with scheduled_agent(store, capacity, run):
            async with model_turn("shared", None, record):
                await replies[run.run_id].wait()
            order.append(run.run_id)
            first_resumed.set()

    async with asyncio.TaskGroup() as group:
        group.create_task(review(start(store, "a")))
        await wait_for_count(store, "model_requests", 1)
        group.create_task(review(start(store, "b")))
        await wait_for_count(store, "model_requests", 2)
        reserve(store, "c")
        assert store.try_acquire_agent_run_capacity(
            "c", active_limit=2, global_limit=1, runtime_limit=1, agent_limit=None, acquire_global=True,
        ) == (False, "active_concurrency")
        assert store.try_acquire_agent_run_capacity(
            "c", active_limit=3, global_limit=1, runtime_limit=1, agent_limit=2, acquire_global=True,
        ) == (False, "agent_concurrency")
        assert admit(store, "c", 1)[0]
        replies["b"].set()
        await wait_for_count(store, "resuming", 1)
        replies["a"].set()
        await wait_for_count(store, "resuming", 2)
        assert not order and not store.scheduler_counts()["model_requests"]
        reserve(store, "d")
        finish(store, "c")
        assert admit(store, "d", 1) == (False, "resume_priority")
        await wait_for_count(store, "resuming", 1)
        # 工作线程提交名额事务时，事件循环可能还没执行恢复回调。先等真正返回，再核对顺序。
        await asyncio.wait_for(first_resumed.wait(), 4)
        assert order == ["b"] and store.scheduler_counts()["local_agents"] == 1
        finish(store, "b")
    assert order == ["b", "a"]
    assert stages == ["resume_queue"] * 2 + ["local_resumed"] * 2
    assert store.scheduler_counts()["local_agents"] == 1


async def test_provider_queue_cancel_and_failure(scheduler):
    """满载的供应商不堵住其他渠道。排队取消和请求异常均释放名额。"""

    store, capacity = scheduler
    waiting = asyncio.Event()

    async def second(run):
        async with scheduled_agent(store, capacity, run):
            async with model_turn("p", 1, ignore):
                waiting.set()

    async with scheduled_agent(store, capacity, start(store, "first")):
        with pytest.raises(TimeoutError):
            async with model_turn("p", 1, ignore):
                queued = asyncio.create_task(second(start(store, "second")))
                await wait_for_count(store, "model_waiting", 1)
                async with scheduled_agent(store, capacity, start(store, "third")):
                    async with model_turn("other", None, ignore):
                        assert store.scheduler_counts()["model_requests"] == 2
                        assert not store.scheduler_counts()["local_agents"]
                        assert store.request_cancel_run("second")
                        with pytest.raises(asyncio.CancelledError):
                            await asyncio.wait_for(queued, 2)
                        finish(store, "second", "cancelled")
                        assert not waiting.is_set()
                finish(store, "third")
                raise TimeoutError
        assert store.scheduler_counts()["local_agents"] == 1
        async with model_turn("p", 1, ignore):
            assert store.scheduler_counts()["model_requests"] == 1
    assert store.scheduler_counts()["model_requests"] == store.scheduler_counts()["model_waiting"] == 0


async def test_pressure_child_and_stale_attempt(scheduler):
    """子任务不与父任务争本地名额，压力暂停时在途任务可收尾，旧尝试不能恢复。"""

    store, capacity = scheduler
    parent = start(store, "a")
    async with scheduled_agent(store, capacity, parent):
        async with scheduled_agent(store, capacity, start(store, "child", "a")):
            async with model_turn("p", None, ignore):
                assert store.scheduler_counts()["local_agents"] == store.scheduler_counts()["model_requests"] == 1
        finish(store, "child")
        async with model_turn("p", None, ignore):
            capacity.runtime().agent_dynamic_concurrency = True
            capacity.update(HostLoad(40, 128, True), time.monotonic())
            reserve(store, "new")
            assert admit(store, "new", capacity.limit) == (False, "host_critical")
        assert store.scheduler_counts()["local_agents"] == 1 and capacity.limit == 0
    finish(store, "a", "failed")
    retry = start(store, "a")
    assert retry.attempts == 2
    async with scheduled_agent(store, capacity, retry):
        async with model_turn("p", None, ignore):
            with pytest.raises(asyncio.CancelledError):
                await AgentSlots(store, capacity, parent).acquire(
                    resume=True, provider_id="p", provider_limit=None, emit=ignore,
                )
            assert store.scheduler_counts()["model_requests"] == 1


async def test_executor_model_request_wait_and_restore(executor_harness, monkeypatch):
    """贯通真实执行器、模型循环和看门狗，排队不消耗请求及无进展时限。"""

    executor, store, execute = executor_harness
    settings = executor.config.runtime
    settings.agent_dynamic_concurrency = False
    settings.model_request_limit = 1
    settings.max_concurrent_agents = 1
    agent = executor.config.agents["code-reviewer"]
    executor.config.agents["code-reviewer"] = agent.model_copy(update={"idle_timeout_seconds": 0.35})
    statuses = []

    async def response(self, payload, **kwargs):
        statuses.append(store.scheduler_counts())
        return {"output": [{"type": "message", "content": [{"type": "output_text", "text": "完成"}]}]}

    monkeypatch.setattr(CodexResponsesClient, "create_response", response)
    async with scheduled_agent(store, executor.capacity, start(store, "busy")):
        async with model_turn("other", None, ignore):
            task = asyncio.create_task(execute())
            await wait_for_count(store, "model_waiting", 1)
            await asyncio.sleep(0.65)
            assert not statuses and not task.done()
        finish(store, "busy")
    result = await asyncio.wait_for(task, 5)
    assert result.status == "completed", result.error
    assert len(statuses) == 1 and statuses[0]["model_requests"] == 1 and statuses[0]["local_agents"] == 0
    assert store.get_run(result.run_id)["performance"]["seconds"]["model_queue"] >= 0.6
    assert not store.scheduler_counts()["agents"] and active_run_control.get() is None


async def test_cancel_while_restoring_keeps_write_lock_and_skips_tools(scheduler):
    """模型等待不放开 PR 写锁，恢复排队中取消也不会运行后续工具。"""

    store, capacity = scheduler
    current = reserve(store, "owner")
    reserve(store, "other")

    def claim(key):
        """模拟两条写入同一变更请求的运行。"""

        return store.try_acquire_agent_run_capacity(
            key, global_limit=1, runtime_limit=1, agent_limit=None, acquire_global=True,
            lock_groups=[("resource_lock", ["pr:1"], key, 120)],
        )

    assert claim("owner")[0] and store.mark_agent_run_running("owner")
    reply = asyncio.Event()

    async def review():
        async with scheduled_agent(store, capacity, current):
            async with model_turn("p", None, ignore):
                await reply.wait()
            pytest.fail("取消后不应执行工具")

    running = asyncio.create_task(review())
    await wait_for_count(store, "model_requests", 1)
    assert claim("other") == (False, "resource_lock")
    start(store, "independent")
    reply.set()
    await wait_for_count(store, "resuming", 1)
    assert store.request_cancel_run("owner")
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 2)
    store.release_locks(["pr:1"], "owner")
    finish(store, "owner", "cancelled")
    finish(store, "independent")
    assert not store.scheduler_counts()["resuming"]
    assert claim("other")[0]


async def test_live_limits_and_simultaneous_model_admission(scheduler):
    """多个执行器并发抢占时受同一上限约束，热调低额度后等待在途请求自然退出。"""

    store, capacity = scheduler
    runs = [reserve(store, f"job-{i}") for i in range(6)]
    for run in runs:
        assert admit(store, run.run_id, 6)[0]
        assert store.mark_agent_run_running(run.run_id)
    arrived = []
    replies = {run.run_id: asyncio.Event() for run in runs}

    async def review(run):
        async with scheduled_agent(store, capacity, run):
            async with model_turn("p", None, ignore):
                arrived.append(run.run_id)
                await replies[run.run_id].wait()
        finish(store, run.run_id)

    async with asyncio.TaskGroup() as group:
        for run in runs:
            group.create_task(review(run))
        await wait_for_count(store, "model_waiting", 4)
        async with asyncio.timeout(3):
            while len(arrived) < 2:
                await asyncio.sleep(0.01)
        assert len(arrived) == store.scheduler_counts()["model_requests"] == 2
        capacity.runtime().model_request_limit = 1
        replies[arrived[0]].set()
        await wait_for_count(store, "agents", 5)
        assert store.scheduler_counts()["model_waiting"] == 4
        capacity.runtime().model_request_limit = 3
        await wait_for_count(store, "model_requests", 3)
        for reply in replies.values():
            reply.set()
    assert len(set(arrived)) == 6 and store.scheduler_counts()["agents"] == 0
