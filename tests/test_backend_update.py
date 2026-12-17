"""在隔离配置和端口下验证后端自动更新，禁止触发真实 Agent 与仓库请求。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request

import pytest
from fastapi.testclient import TestClient

from teamwork_review_agents import backend_update as update
from teamwork_review_agents.config import RuleConfig, ScheduledRuleConfig
from teamwork_review_agents.config_manager import ConfigManager
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.executor import RunDeferredForUpdate
from teamwork_review_agents.runtime import BackgroundRuntime
from teamwork_review_agents.webapp import create_app
from test_process_manager import _unused_port, _write_config


def test_version_tracks_python_only(tmp_path):
    """同秒等长写入、改名、新增和删除均可靠识别。"""

    source = tmp_path / "runner.py"
    source.write_text("x=1")
    first = update.source_version(tmp_path)
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "a.py").touch()
    (tmp_path / "config.yaml").touch()
    source.touch()
    assert update.source_version(tmp_path) == first
    source.write_text("x=2")
    second = update.source_version(tmp_path)
    assert first != second
    other = tmp_path / "new.py"
    source.rename(other)
    assert update.source_version(tmp_path) != second
    source.write_text("x=1")
    assert update.source_version(tmp_path) != first
    other.unlink()
    assert update.source_version(tmp_path) == first


@pytest.fixture
def runtime(tmp_path):
    """启动前的运行时足以测试调度，不接触服务使用的数据库。"""

    return BackgroundRuntime(ConfigManager(_write_config(tmp_path, 8899)))


async def test_coalesce_wait_revalidate_and_handoff(runtime, monkeypatch, tmp_path):
    """等待长任务期间多次变更只交接最终通过检查的版本。"""

    source = tmp_path / "backend.py"
    source.write_text("x=1")
    monkeypatch.setattr(update, "PACKAGE", tmp_path)
    watcher = update.BackendUpdater(runtime, runtime.pending_operations, "localhost", 8899, "old")
    checked = []

    async def check(*_):
        checked.append(source.read_text())

    monkeypatch.setattr(update, "check_candidate", check)
    assert not await watcher.tick()
    assert not await watcher.tick()
    assert not checked and not runtime.draining
    runtime.running_cycle = True
    watcher.changed_at -= 10
    assert not await watcher.tick()
    assert runtime.backend_update == {"state": "waiting", "pending": 1}
    assert runtime.draining and not runtime.paused
    source.write_text("x=2")
    assert not await watcher.tick()
    source.write_text("x=3")
    assert not await watcher.tick()
    runtime.running_cycle = False
    runtime.pause()
    watcher.changed_at -= 10
    assert not await watcher.tick()
    assert runtime.restarting
    assert checked == ["x=1", "x=3"]
    assert await watcher.tick()
    assert checked == ["x=1", "x=3", "x=3"]
    other = BackgroundRuntime(runtime.manager)
    other.restore_update_state()
    assert other.paused and other._dispatch_event.is_set() and not other.draining


@pytest.mark.parametrize("reason", ["disabled", "reverted", "failed", "changed_in_check"])
async def test_resume_on_invalid_or_cancelled_update(runtime, monkeypatch, tmp_path, reason):
    """阻塞期间撤回、校验失败及关闭开关均保持旧进程可用。"""

    source = tmp_path / "backend.py"
    source.write_text("x=1")
    monkeypatch.setattr(update, "PACKAGE", tmp_path)
    monkeypatch.setattr(update, "STABLE_SECONDS", 0)
    watcher = update.BackendUpdater(runtime, lambda _: 1, "localhost", 8899, update.source_version(tmp_path))

    async def check(*_):
        if source.read_text() == "x=3":
            if reason == "changed_in_check":
                source.write_text("x=1")
                return None
            return "模拟检查失败"

    monkeypatch.setattr(update, "check_candidate", check)
    source.write_text("x=2")
    assert not await watcher.tick()
    assert not await watcher.tick()
    assert runtime.draining
    if reason == "disabled":
        runtime.manager.config.web.backend_auto_update = False
    else:
        source.write_text("x=1" if reason == "reverted" else "x=3")
    for _ in range(3):
        assert not await watcher.tick()
    assert not runtime.draining and not runtime.restarting
    assert runtime._dispatch_event.is_set()
    assert runtime.backend_update["state"] == {"disabled": "disabled", "failed": "failed"}.get(reason, "idle")


async def test_active_or_queued_event_survives_update(configured_app_factory, snapshot_factory, monkeypatch):
    """真实领取与排队，交接后保留事件、运行 ID 和重试预算。"""

    config = configured_app_factory()
    runtime = BackgroundRuntime(ConfigManager(config.config_path))
    orch = runtime._orchestrator
    orch.config.runtime.codex.execution_mode = "cli"
    orch.config.runtime.event_retry_count = 0
    orch.config.rules = [RuleConfig(name="close-review", events=["change_request.closed"], agents=["code-reviewer"])]
    old = snapshot_factory(provider="github-main")
    new = snapshot_factory(provider="github-main", state="closed", updated_at="2026-08-17T08:05:00Z")
    runtime.store.save_snapshot_and_events(new, detect_events(old, new))
    entered = asyncio.Event()

    def capacity(*_, **__):
        # 第一次等待并发时模拟代码通过校验。
        return False, "global_concurrency"

    monkeypatch.setattr(orch.executor.store, "try_acquire_agent_run_capacity", capacity)
    original_wait = orch.executor._wait_for_run_capacity

    async def wait(*args, **kwargs):
        entered.set()
        return await original_wait(*args, **kwargs)

    monkeypatch.setattr(orch.executor, "_wait_for_run_capacity", wait)
    task = asyncio.create_task(runtime._run_dispatch_cycle())
    await asyncio.wait_for(entered.wait(), 3)
    assert runtime.store.update_active_count() == 1
    runtime.set_draining(True)
    await asyncio.wait_for(task, 3)
    assert not runtime.last_dispatch_error
    record = runtime.store.list_runs()[0]
    assert record["status"] == "queued"
    assert runtime.store.update_active_count() == 0
    event = next(e for e in runtime.store.list_events() if e["event_type"] == "change_request.closed")
    assert (event["status"], event["attempts"]) == ("pending", 0)
    runtime.update_handoff = True
    await runtime.stop()
    runtime.store.recover_interrupted_work()
    original = runtime.store.get_run(record["run_id"])
    assert original["queue_reason"] == "backend_update"
    reserved = runtime.store.begin_agent_run(
        proposed_run_id="unused", root_run_id=None, parent_run_id=None,
        idempotency_key=original["idempotency_key"], event_id=original["event_id"],
        rule_name="close-review", agent_name="code-reviewer", resource_key=original["resource_key"],
        prompt="", max_attempts=1,
    )
    assert reserved.run_id == record["run_id"] and reserved.attempts == 1
    assert runtime.store.update_active_count() == 1
    assert runtime.store.mark_agent_run_preparing(record["run_id"])
    assert not runtime.store.defer_queued_run(record["run_id"])


async def test_child_allowed_and_scheduled_root_resumed(configured_app_factory, monkeypatch):
    """已开始的任务可以派生子任务，定时根任务恢复原上下文。"""

    config = configured_app_factory()
    runtime = BackgroundRuntime(ConfigManager(config.config_path))
    orch = runtime._orchestrator
    orch.config.runtime.codex.execution_mode = "cli"
    rule = ScheduledRuleConfig(name="cycle", agents=["code-reviewer"], repositories=["demo"])
    orch.config.scheduled_rules = [rule]
    runtime.set_draining(True)
    summary = await orch.run_scheduled_rule(rule, scheduled_at=100, schedule_signature="test")
    assert not summary.errors
    row, = runtime.store.deferred_schedules()
    assert runtime.store.update_active_count() == 0
    acquired = []
    monkeypatch.setattr(orch.executor, "_cancel_requested", lambda _: False)

    def capacity(*args, **kwargs):
        acquired.append(kwargs["acquire_global"])
        return True, None

    monkeypatch.setattr(orch.executor.store, "try_acquire_agent_run_capacity", capacity)
    assert await orch.executor._wait_for_run_capacity("child", agent_name="code-reviewer", depth=1)
    assert acquired == [False]
    with pytest.raises(RunDeferredForUpdate):
        await orch.executor._wait_for_run_capacity("root", agent_name="code-reviewer", depth=0, defer_on_update=True)
    calls = []

    async def resume(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(runtime, "_new_orchestrator", lambda: orch)
    monkeypatch.setattr(orch.executor, "execute", resume)
    runtime.set_draining(False)
    await runtime._resume_schedule(row)
    assert calls[0]["idempotency_key"] == row["idempotency_key"]
    assert calls[0]["schedule"].scheduled_at.timestamp() == 100


async def test_last_check_failure_reopens_dispatch(runtime, tmp_path, monkeypatch):
    """空闲后依赖失效时解除写保护和暂停状态，保留旧进程。"""

    monkeypatch.setattr(update, "PACKAGE", tmp_path)
    monkeypatch.setattr(update, "STABLE_SECONDS", 0)
    checks = iter([None, "运行文件缺失"])

    async def check(*_):
        return next(checks)

    monkeypatch.setattr(update, "check_candidate", check)
    watcher = update.BackendUpdater(runtime, runtime.pending_operations, "localhost", 8888, "old")
    assert not await watcher.tick()
    assert not await watcher.tick()
    assert runtime.restarting
    assert not await watcher.tick()
    assert not runtime.draining and not runtime.restarting
    assert runtime.backend_update["state"] == "failed"
    assert not await watcher.tick()


def test_admin_cancelled_queue_stays_terminal(runtime):
    """管理员取消移交中的任务后，启动恢复和同幂等键重试都不能将其复活。"""

    kwargs = dict(
        proposed_run_id="queued", root_run_id=None, parent_run_id=None,
        idempotency_key="key", event_id=None, rule_name="test", agent_name="review",
        resource_key="demo", prompt="", max_attempts=1,
    )
    runtime.store.begin_agent_run(**kwargs)
    assert runtime.store.defer_queued_run("queued")
    assert runtime.store.request_cancel_run("queued") == ["queued"]
    runtime.store.recover_interrupted_work()
    assert runtime.store.begin_agent_run(**kwargs) is None
    assert runtime.store.get_run("queued")["status"] == "cancelled"


def test_update_blocks_new_jobs_but_keeps_status_and_config(tmp_path):
    """等待阶段仍可关闭开关，最终切换窗口拒绝写请求。"""

    app = create_app(_write_config(tmp_path, 8888), start_scheduler=False)
    with TestClient(app) as client:
        runtime = app.state.runtime
        runtime.set_draining(True)
        assert client.post("/api/repositories/demo/preflight/start").status_code == 409
        assert client.post("/api/control/pause").status_code == 200
        runtime.restarting = True
        assert client.post("/api/control/resume").status_code == 503
        assert client.get("/api/status").status_code == 200
        assert client.get("/api/config").status_code == 200
        assert app.state.pending_operations() == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX 原位替换保持 PID，Windows 的进程身份另行验证")
def test_real_service_survives_bad_update_then_execs(tmp_path):
    """真实启动隔离服务，错误版本不影响可用性，修复后检查新解释器和原暂停状态。"""

    port = _unused_port()
    config = _write_config(tmp_path, port)
    package = tmp_path / "teamwork_review_agents"
    shutil.copytree(update.PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__", "web", ".DS_Store"))
    # 仅缩短临时包内的观测间隔。服务与预检进程均导入这个副本。
    watcher = package / "backend_update.py"
    watcher.write_text(
        watcher.read_text(encoding="utf-8").replace("POLL_SECONDS = 5", "POLL_SECONDS = 0.15")
        .replace("STABLE_SECONDS = 10", "STABLE_SECONDS = 0.3"), encoding="utf-8",
    )
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(path="status", method="GET"):
        url = f"http://127.0.0.1:{port}/api/{path}"
        with http.open(urllib.request.Request(url, method=method), timeout=1) as response:
            return json.load(response)

    def until(predicate):
        """允许交接时的短暂连接失败，进程异常退出立即报错。"""

        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            assert process.poll() is None, log.read_text(encoding="utf-8")[-1500:]
            try:
                if predicate():
                    return
            except (OSError, ValueError):
                pass
            time.sleep(0.08)
        pytest.fail(log.read_text(encoding="utf-8")[-1500:])

    log = tmp_path / "service.log"
    with log.open("wb") as stream:
        process = subprocess.Popen(
            [sys.executable, "-m", "teamwork_review_agents", "run", "-c", str(config)],
            cwd=tmp_path, stdout=stream, stderr=stream,
            env={**os.environ, "PYTHONPATH": str(tmp_path)},
        )
    try:
        until(lambda: request("health")["pid"] == process.pid)
        request("control/pause", "POST")
        original_version = request("health")["version"]
        source = package / "webapp.py"
        initial = source.read_text(encoding="utf-8")
        source.write_text(initial + "\ndef broken(\n", encoding="utf-8")
        until(lambda: request()["backend_update"]["state"] == "failed")
        assert request()["paused"]
        assert request("health")["version"] == original_version
        source.write_text(initial.replace(f'version="{original_version}"', 'version="updated"'), encoding="utf-8")
        until(lambda: request("health")["version"] == "updated")
        assert request("health")["pid"] == process.pid
        assert request()["paused"] and request()["backend_update"]["state"] == "idle"
    finally:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
