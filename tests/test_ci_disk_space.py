"""自动 CI 磁盘不足的暂停、重启恢复与误识别边界。"""

from __future__ import annotations

import asyncio
import errno
import sqlite3
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from teamwork_review_agents import disk_space
from teamwork_review_agents.models import PreflightResult
from teamwork_review_agents.orchestrator import CycleSummary, Orchestrator
from teamwork_review_agents.preflight import StepExecutionOutcome, execute_preflight_steps, preflight_idempotency_key
from teamwork_review_agents.runtime import BackgroundRuntime

from test_preflight_orchestration import FakeAgentExecutor, enqueue_discovered, preflight_config


@pytest.fixture
def disk_ci(tmp_path, snapshot_factory, monkeypatch):
    """保留真实 SQLite 和编排，仅替换磁盘、Git、命令及平台网络。"""

    config = preflight_config(tmp_path)
    config.runtime.event_retry_count = 0
    runner = Orchestrator(config)
    event = enqueue_discovered(runner, snapshot_factory)
    agents = FakeAgentExecutor()
    runner.executor = agents
    control = SimpleNamespace(free=1024**3, error=True, checkouts=0, outcome=None, output="")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(disk_space.shutil, "disk_usage", lambda path: SimpleNamespace(free=control.free))

    @contextmanager
    def worktree(*args, **kwargs):
        """磁盘异常发生在 checkout，尚未进入测试。"""

        control.checkouts += 1
        if control.error:
            raise OSError(errno.ENOSPC, "No space left on device")
        yield tmp_path

    async def steps(*args, **kwargs):
        """可模拟错误位于输出前部，末尾已被截断的情况。"""

        if control.output:
            await kwargs["on_output"](control.output)
        return control.outcome or StepExecutionOutcome(status="success")

    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree", worktree)
    monkeypatch.setattr("teamwork_review_agents.preflight.execute_preflight_steps", steps)
    monkeypatch.setattr("teamwork_review_agents.preflight.PreflightExecutor._set_remote_status", AsyncMock(return_value=None))
    monkeypatch.setattr("teamwork_review_agents.preflight.PreflightExecutor._sync_failure_comment_safely", AsyncMock())
    monkeypatch.setattr("teamwork_review_agents.preflight.PreflightExecutor._queue_log_delivery", AsyncMock())
    return runner, event, agents, control


def expire_wait(runner, run_id):
    """推进持久化检查时间，不依赖真实一分钟等待。"""

    detail = runner.store.get_preflight_run(run_id)
    runner.store.update_disk_wait(run_id, {**detail["disk_wait"], "next_check_at": 0})
    runner._next_disk_check = 0


async def test_disk_wait_survives_restart_and_resumes_without_retry_budget(disk_ci):
    """即使普通重试次数为零，资源恢复也会重跑，并且等待期间不会重启命令。"""

    runner, event, agents, control = disk_ci
    await runner.process_events(CycleSummary())
    detail = runner.store.get_event_detail(event.id)
    run_id = detail["preflight_run_id"]
    assert detail["status"] == "waiting_for_space"
    assert detail["attempts"] == 0
    assert detail["disk_wait"]["volumes"][0]["free_bytes"] == 1024**3
    assert runner.store.get_preflight_run(run_id)["attempts"] == 0
    assert runner.store.get_preflight_diagnosis(run_id) is None
    assert not agents.calls
    await runner.process_events(CycleSummary())
    assert control.checkouts == 1

    restarted = Orchestrator(runner.config)
    restarted.executor = agents
    assert restarted.store.get_event_detail(event.id)["status"] == "waiting_for_space"
    expire_wait(restarted, run_id)
    await restarted.process_events(CycleSummary())
    assert control.checkouts == 1
    assert restarted.store.get_preflight_run(run_id)["disk_wait"]["next_check_at"] > time.time()

    control.free = 6 * 1024**3
    control.error = False
    expire_wait(restarted, run_id)
    await restarted.process_events(CycleSummary())
    assert control.checkouts == 2
    assert agents.calls == ["reviewer"]
    assert restarted.store.get_event_detail(event.id)["status"] == "completed"
    assert restarted.store.get_preflight_run(run_id)["status"] == "success"
    assert restarted.store.disk_wait_delay() is None


@pytest.mark.parametrize("change", ["head", "closed", "disabled"])
async def test_disk_recovery_does_not_replay_obsolete_request(disk_ci, change):
    """等待期间更新、关闭或停用的请求不会恢复旧审核。"""

    runner, event, agents, control = disk_ci
    await runner.process_events(CycleSummary())
    run_id = runner.store.get_event_detail(event.id)["preflight_run_id"]
    if change == "disabled":
        runner.config.repositories[0].enabled = False
    else:
        snapshot = event.current_snapshot.model_copy(update={"head_sha": "c" * 40} if change == "head" else {"state": "closed"})
        runner.store.save_snapshot_and_events(snapshot, [])
    control.free = 6 * 1024**3
    expire_wait(runner, run_id)
    await runner.process_events(CycleSummary())
    assert runner.store.get_event_detail(event.id)["status"] == "unmatched"
    assert runner.store.get_preflight_run(run_id)["status"] == "superseded"
    assert control.checkouts == 1 and not agents.calls


@pytest.mark.parametrize("free,expected", [(1024**3, "waiting_for_space"), (6 * 1024**3, "completed")])
async def test_subprocess_disk_text_requires_real_low_space(disk_ci, free, expected):
    """预期异常文本不能让正常失败进入无限资源重试；真实低空间不依赖日志尾部。"""

    runner, event, agents, control = disk_ci
    control.error = False
    control.free = free
    control.output = "error: ENOSPC: no space left on device\n" + "tail\n" * 200
    control.outcome = StepExecutionOutcome(status="failure", failed_step="test", exit_code=1, output="tail only")
    await runner.process_events(CycleSummary())
    assert runner.store.get_event_detail(event.id)["status"] == expected
    assert not agents.calls


async def test_ordinary_assertion_failure_is_not_disk_wait(disk_ci):
    """主机空间低也不改变没有 ENOSPC 证据的测试失败。"""

    runner, event, agents, control = disk_ci
    control.error = False
    control.outcome = StepExecutionOutcome(status="failure", exit_code=1, output="AssertionError")
    await runner.process_events(CycleSummary())
    detail = runner.store.get_event_detail(event.id)
    assert detail["status"] == "completed" and detail["preflight_status"] == "failure"
    assert runner.store.disk_wait_delay() is None


async def test_duplicate_event_reuses_wait_without_consuming_attempts(disk_ci):
    """同一源提交又收到事件时共享等待，不再次执行或反复扣减 CI 计数。"""

    runner, event, agents, control = disk_ci
    await runner.process_events(CycleSummary())
    newer = event.model_copy(update={"id": "another-event", "batch_id": "another-batch"})
    runner.store.save_snapshot_and_events(event.current_snapshot, [newer])
    await runner.process_events(CycleSummary())
    for item in (event, newer):
        detail = runner.store.get_event_detail(item.id)
        assert detail["status"] == "waiting_for_space" and detail["attempts"] == 0
    assert control.checkouts == 1
    assert runner.store.list_preflight_runs()[0]["attempts"] == 0


@pytest.mark.parametrize("fault", ["heading", "sqlite", "stream", "callback"])
async def test_log_disk_full_releases_global_slot_after_storage_recovers(disk_ci, monkeypatch, tmp_path, fault):
    """取得唯一名额后日志写满，错误日志也不可写。恢复后另一仓库无需重启即可获准。"""

    runner, event, agents, control = disk_ci
    control.error = False
    runner.config.runtime.ci_step_concurrency_limit = 1
    ci = runner.config.repositories[0].preflight
    marker = tmp_path / "launched"
    ci.steps[0].command = [
        sys.executable, "-c", "from pathlib import Path; Path('launched').touch(); print('output')",
    ]
    monkeypatch.setattr("teamwork_review_agents.preflight.execute_preflight_steps", execute_preflight_steps)
    store = runner.store
    store.create_manual_preflight_run(run_id="next", repository_id="other", config_revision="other")
    store.initialize_preflight_steps("next", [ci.steps[0].model_dump()])
    original = store.append_preflight_log
    finish = store.finish_preflight_run
    blocked = []
    attempts = []

    def append(run_id, **kwargs):
        """记录标题已获准，模拟底层日志表在标题或后续输出时写满。"""

        if kwargs["event_type"] == "output" and (fault != "stream" or marker.exists()):
            blocked.append(run_id)
        if blocked:
            raise OSError(errno.ENOSPC, "No space left on device")
        return original(run_id, **kwargs)

    def settle(result, **kwargs):
        """第一次事务也失败时，确保占用不会在执行结束前被其他仓库抢走。"""

        attempts.append(result.status)
        if fault == "sqlite" and len(attempts) == 1:
            assert not store.update_preflight_step("next", 0, status="running", concurrency_limit=1)
            raise sqlite3.OperationalError("database or disk is full")
        return finish(result, **kwargs)

    monkeypatch.setattr(store, "append_preflight_log", append)
    monkeypatch.setattr(store, "finish_preflight_run", settle)
    if fault == "callback":
        # 即使整个日志回调失效，也不能让异常处理再次写日志时越过结算。
        original_callback = runner.preflight._append_log

        async def fail_callback(run_id, *args, **kwargs):
            """从第一条步骤标题起持续拒绝所有日志。"""

            if kwargs.get("event_type") == "output":
                blocked.append(run_id)
            if blocked:
                raise OSError(errno.ENOSPC, "No space left on device")
            await original_callback(run_id, *args, **kwargs)

        monkeypatch.setattr(runner.preflight, "_append_log", fail_callback)
    await asyncio.wait_for(runner.process_events(CycleSummary()), timeout=10)
    assert marker.exists() == (fault == "stream")
    assert attempts == ["waiting_for_space"] * (2 if fault == "sqlite" else 1)
    run = store.get_preflight_run(blocked[0])
    detail = store.get_event_detail(event.id)
    assert run["status"] == detail["status"] == "waiting_for_space"
    assert run["attempts"] == detail["attempts"] == 0
    assert run["steps"][0]["status"] in {"error", "success", "cancelled"}
    assert run["steps"][0]["finished_at"] and not agents.calls
    monkeypatch.setattr(store, "append_preflight_log", original)
    assert store.update_preflight_step("next", 0, status="running", concurrency_limit=1)


async def test_failed_result_commit_parks_and_cannot_overwrite_next_attempt(disk_ci, monkeypatch):
    """命令成功后写入结果才遇到 SQLITE_FULL，旧结算不能覆盖复用同一尝试次数的新运行。"""

    runner, event, agents, control = disk_ci
    control.error = False
    store = runner.store
    finish = store.finish_preflight_run
    calls = []

    def fail_once(result, **kwargs):
        """保留首次补偿的参数，用于模拟恢复后的迟到写入。"""

        calls.append((result, kwargs))
        if len(calls) == 1:
            raise sqlite3.OperationalError("database or disk is full")
        return finish(result, **kwargs)

    monkeypatch.setattr(store, "finish_preflight_run", fail_once)
    await asyncio.wait_for(runner.process_events(CycleSummary()), timeout=10)
    assert [result.status for result, _ in calls] == ["success", "waiting_for_space"]
    assert control.checkouts == 1 and not agents.calls
    parked, kwargs = calls[-1]
    store.release_disk_wait(parked.run_id)
    reservation = store.begin_preflight_run(
        proposed_run_id="unused", idempotency_key=preflight_idempotency_key(runner.config, event),
        event_id=event.id, repository_id=event.repository_id, number=event.number,
        head_sha=event.current_snapshot.head_sha, config_revision=runner.config.revision, max_attempts=1,
    )
    assert reservation.run_id == parked.run_id and reservation.attempts == 1
    assert not finish(parked, **kwargs)
    assert store.get_preflight_run(parked.run_id)["status"] == "running"


def test_capacity_reclaims_only_steps_of_finished_parents(disk_ci):
    """长时间无日志的活动任务仍占用名额，父运行已结束的残留记录可回收。"""

    runner, *_ = disk_ci
    store = runner.store
    for name in ("active", "next"):
        store.create_manual_preflight_run(run_id=name, repository_id=name, config_revision="test")
        store.initialize_preflight_steps(name, [runner.config.repositories[0].preflight.steps[0].model_dump()])
    assert store.update_preflight_step("active", 0, status="running", concurrency_limit=1)
    with store.connect() as connection:
        connection.execute("UPDATE preflight_step_runs SET started_at = 1 WHERE run_id = 'active'")
    assert not store.update_preflight_step("next", 0, status="running", concurrency_limit=1)
    with store.connect() as connection:
        connection.execute("UPDATE preflight_runs SET status = 'error' WHERE run_id = 'active'")
    assert store.update_preflight_step("next", 0, status="running", concurrency_limit=1)
    assert store.get_preflight_run("active")["steps"][0]["status"] == "error"


async def test_wait_log_write_failure_does_not_erase_persisted_wait(disk_ci, monkeypatch):
    """资源状态落库之后，日志磁盘再次写满也不能触发普通重试覆盖状态。"""

    runner, event, agents, control = disk_ci
    original = runner.preflight._append_log

    async def append(*args, **kwargs):
        """只阻断挂起后的追加日志。"""
        if kwargs.get("event_type") == "disk_wait":
            raise OSError(errno.ENOSPC, "No space left on device")
        return await original(*args, **kwargs)

    monkeypatch.setattr(runner.preflight, "_append_log", append)
    await runner.process_events(CycleSummary())
    assert runner.store.get_event_detail(event.id)["status"] == "waiting_for_space"
    assert control.checkouts == 1


async def test_disk_wait_filters_and_details_are_exposed_by_api(disk_ci, tmp_path):
    """状态筛选允许等待值，事件和 CI 详情返回可直接渲染的空间信息。"""

    from fastapi.testclient import TestClient
    from teamwork_review_agents.webapp import create_app
    from test_environment_and_web import write_config

    runner, event, agents, control = disk_ci
    await runner.process_events(CycleSummary())
    app = create_app(write_config(tmp_path), start_scheduler=False)
    with TestClient(app) as client:
        events = client.get("/api/events?status=waiting_for_space").json()
        assert events[0]["event_id"] == event.id
        assert events[0]["disk_wait"]["required_bytes"] == disk_space.DISK_RECOVERY_BYTES
        runs = client.get("/api/preflight-runs?status_group=waiting").json()
        assert len(runs) == 1 and runs[0]["status"] == "waiting_for_space"
        detail = client.get(f"/api/preflight-runs/{runs[0]['run_id']}").json()
        assert detail["disk_wait"]["volumes"][0]["free_bytes"] == control.free


async def test_legacy_exhausted_disk_error_is_recovered(disk_ci):
    """升级后能接管仍打开且源提交一致的旧资源错误，无需管理员逐条触发。"""

    runner, event, agents, control = disk_ci
    runner.store.claim_event(event.id, 1)
    reservation = runner.store.begin_preflight_run(
        proposed_run_id="legacy", idempotency_key=preflight_idempotency_key(runner.config, event),
        event_id=event.id, repository_id=event.repository_id, number=event.number,
        head_sha=event.current_snapshot.head_sha, config_revision=runner.config.revision, max_attempts=1,
    )
    result = PreflightResult(run_id=reservation.run_id, repository_id=event.repository_id,
                            number=event.number, head_sha=event.current_snapshot.head_sha,
                            status="error", error="fatal: No space left on device")
    runner.store.finish_preflight_run(result)
    runner.store.finish_event(event.id, error=result.error)
    await runner.process_events(CycleSummary())
    assert control.checkouts == 0
    assert runner.store.get_event_detail(event.id)["status"] == "waiting_for_space"
    assert runner.store.get_event_detail(event.id)["attempts"] == 0


def test_disk_probe_failure_never_means_recovery(tmp_path, monkeypatch):
    """目录尚未创建时检查父目录；查询失败保留错误并继续等待。"""

    def fail(path):
        """模拟磁盘不可读。"""
        raise PermissionError("无法读取磁盘")

    monkeypatch.setattr(disk_space.shutil, "disk_usage", fail)
    wait = disk_space.probe_disk_space([tmp_path / "missing" / "checkout"])
    assert not wait.recovered
    assert wait.volumes[0].path == str(tmp_path)
    assert wait.volumes[0].free_bytes is None
    assert wait.volumes[0].error


async def test_dispatch_loop_checks_disk_without_new_events():
    """没有扫描通知时，后台仍能在持久化截止时间唤醒。"""

    runtime = BackgroundRuntime.__new__(BackgroundRuntime)
    runtime._stop_event = asyncio.Event()
    runtime._dispatch_event = asyncio.Event()
    runtime.store = SimpleNamespace(disk_wait_delay=lambda: 0.01)

    async def dispatch():
        """一次资源检查完成后结束测试后台。"""
        runtime._stop_event.set()

    runtime._run_dispatch_cycle = AsyncMock(side_effect=dispatch)
    await asyncio.wait_for(runtime._dispatch_loop(), timeout=1)
    runtime._run_dispatch_cycle.assert_awaited_once()


@pytest.mark.parametrize("shutdown", [False, True])
async def test_persistent_full_defers_settlement_until_recovery(disk_ci, monkeypatch, shutdown):
    """持续满盘时期限和停止信号均能退出，后续补交只恢复原事件，不重跑命令。"""

    runner, event, agents, control = disk_ci
    store = runner.store
    original = store.finish_preflight_run
    attempts = []
    if not shutdown:
        monkeypatch.setattr("teamwork_review_agents.preflight.SETTLEMENT_RETRY_SECONDS", 0.05)

    def full(result, **kwargs):
        """模拟空间持续不足，精简后的状态事务也写不进去。"""

        attempts.append(result.run_id)
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store, "finish_preflight_run", full)
    task = asyncio.create_task(runner.process_events(CycleSummary()))
    async with asyncio.timeout(5):
        while not attempts:
            await asyncio.sleep(0.01)
        if shutdown:
            monkeypatch.setattr(agents, "begin_shutdown", lambda: None, raising=False)
            await runner.request_shutdown()
        await task
    assert len(attempts) == 1
    run_id = attempts[0]
    assert store.get_preflight_run(run_id)["status"] == "running"
    assert not agents.calls and control.checkouts == 1
    monkeypatch.setattr(store, "finish_preflight_run", original)
    runner._next_disk_check = 0
    await runner._check_disk_waits()
    assert store.get_preflight_run(run_id)["status"] == "waiting_for_space"
    assert store.get_event_detail(event.id)["status"] == "waiting_for_space"
    assert store.get_event_detail(event.id)["attempts"] == 0
    assert not agents.calls and control.checkouts == 1


@pytest.mark.parametrize("stop", ["cancel", "close"])
async def test_manual_full_settlement_releases_only_confirmed_steps(disk_ci, monkeypatch, tmp_path, stop):
    """停止手动预热时保留活跃步骤，允许同库的其他仓库取得已退出命令的名额。"""

    from teamwork_review_agents.preflight_manager import ManualPreflightManager
    from teamwork_review_agents.state import StateStore

    runner, event, *_ = disk_ci
    store = runner.store
    manager = ManualPreflightManager(SimpleNamespace(config=runner.config, store=store))
    peer = StateStore(store.path)
    step = runner.config.repositories[0].preflight.steps[0].model_dump()
    for name in ("active", "next", "extra"):
        store.create_manual_preflight_run(run_id=name, repository_id=name, config_revision="test")
        store.initialize_preflight_steps(name, [step])
    assert store.update_preflight_step("active", 0, status="running", concurrency_limit=2)

    @contextmanager
    def checkout(*args, **kwargs):
        """不访问远程仓库。"""

        yield tmp_path, "main", "c" * 40

    async def pipeline(*args, **kwargs):
        """模拟命令已经结束，但步骤终态因满盘未写入。"""

        run_id = next(iter(manager._tasks))
        store.initialize_preflight_steps(run_id, [step])
        assert store.update_preflight_step(run_id, 0, status="running", concurrency_limit=2)
        return StepExecutionOutcome(status="success")

    attempts = []

    def full(*args, **kwargs):
        """停止标记和终态都无法写入。"""

        attempts.append(1)
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr("teamwork_review_agents.preflight_manager.temporary_default_branch_worktree", checkout)
    monkeypatch.setattr("teamwork_review_agents.preflight_manager.run_ci_pipeline", pipeline)
    monkeypatch.setattr(store, "finish_preflight_run", full)
    monkeypatch.setattr(store, "request_cancel_preflight", full)
    run_id = (await manager.start(event.repository_id))["run_id"]
    task = manager._tasks[run_id]
    async with asyncio.timeout(5):
        while not attempts:
            await asyncio.sleep(0.01)
        assert not peer.update_preflight_step("next", 0, status="running", concurrency_limit=2)
        if stop == "cancel":
            assert await manager.cancel(run_id)
        else:
            await manager.close()
        await task
    assert peer.update_preflight_step("next", 0, status="running", concurrency_limit=2)
    assert not peer.update_preflight_step("extra", 0, status="running", concurrency_limit=2)
    assert peer.get_preflight_run("active")["steps"][0]["status"] == "running"
    peer.recover_deferred_preflights()
    assert peer.get_preflight_run(run_id)["status"] == "cancelled"
    assert peer.get_preflight_run(run_id)["steps"][0]["status"] != "running"


def test_deferred_attempt_cannot_reclaim_new_attempt_slot(disk_ci):
    """同一运行 ID 和次数重新开始后，旧退出标记不能释放新命令名额或改写其状态。"""

    runner, *_ = disk_ci
    store = runner.store
    for name in ("reused", "peer"):
        start = store.create_manual_preflight_run(run_id=name, repository_id=name, config_revision="test")
        store.initialize_preflight_steps(name, [runner.config.repositories[0].preflight.steps[0].model_dump()])
        if name == "reused":
            store.defer_preflight(PreflightResult(
                run_id=name, repository_id=name, head_sha="", status="error",
            ), start)
            with store.connect() as connection:
                connection.execute("UPDATE preflight_runs SET started_at = ? WHERE run_id = ?", (start + 1, name))
    assert store.update_preflight_step("reused", 0, status="running", concurrency_limit=1)
    assert not store.update_preflight_step("peer", 0, status="running", concurrency_limit=1)
    store.recover_deferred_preflights()
    assert store.get_preflight_run("reused")["status"] == "running"
    assert not store.update_preflight_step("peer", 0, status="running", concurrency_limit=1)
