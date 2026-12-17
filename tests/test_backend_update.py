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


def _git(root: Path, *args: str) -> None:
    """测试仅操作临时仓库，提交身份和签名选项不写入用户配置。"""

    # 从 Git 钩子中运行测试时，也不能让临时提交写入调用者的仓库。
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    subprocess.run(
        [
            "git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
            "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled-hooks", *args,
        ],
        cwd=root, env=env, check=True, capture_output=True,
    )


def _commit(root: Path, *paths: str) -> None:
    """只提交测试指定的路径，避免混入临时数据库和配置。"""

    _git(root, "add", "-A", "--", *paths)
    _git(root, "commit", "-qm", "测试提交")


@pytest.fixture
def source(tmp_path, monkeypatch):
    """模拟服务包位于 Git 仓库子目录，其他目录的改动不影响判定。"""

    _git(tmp_path, "init", "-q")
    package = tmp_path / "src" / "service"
    package.mkdir(parents=True)
    path = package / "backend.py"
    path.write_text("x=1")
    _commit(package, ".")
    monkeypatch.setattr(update, "PACKAGE", package)
    return path


def test_version_tracks_committed_package_python_only(tmp_path, source):
    """只有提交后的服务包 Python 文件增删、改名和内容变化才改变版本。"""

    package = source.parent
    first = update.source_version(package)
    (package / "web").mkdir()
    (package / "web" / "a.py").touch()
    (tmp_path / "config.yaml").touch()
    (tmp_path / "test.py").touch()
    (tmp_path / "README.md").touch()
    assert update.source_is_clean(package)
    _commit(tmp_path, "src", "config.yaml", "test.py", "README.md")
    assert update.source_version(package) == first
    source.write_text("x=2")
    assert update.source_version(package) == first
    assert not update.source_is_clean(package)
    _git(package, "add", ".")
    assert update.source_version(package) == first
    assert not update.source_is_clean(package)
    _commit(package, ".")
    second = update.source_version(package)
    assert second != first and update.source_is_clean(package)
    other = package / "new.py"
    source.rename(other)
    _commit(package, ".")
    assert update.source_version(package) != second
    source.write_text("x=1")
    _commit(package, ".")
    assert update.source_version(package) != first
    other.unlink()
    _commit(package, ".")
    assert update.source_version(package) == first


@pytest.fixture
def runtime(tmp_path):
    """启动前的运行时足以测试调度，不接触服务使用的数据库。"""

    return BackgroundRuntime(ConfigManager(_write_config(tmp_path, 8899)))


def _watcher(runtime, baseline):
    """使用真实调度计数，隔离外部服务调用。"""

    return update.BackendUpdater(runtime, runtime.pending_operations, "localhost", 8899, baseline)


async def test_edit_and_stage_never_start_update(runtime, source, monkeypatch):
    """即便长时间停笔或完成暂存，提交前也不进入预检和等待。"""

    watcher = _watcher(runtime, update.source_version(source.parent))

    async def unexpected(*_):
        pytest.fail("没有新的后端提交，不应检查工作区中的代码")

    monkeypatch.setattr(update, "check_candidate", unexpected)
    source.write_text("unfinished(")
    for _ in range(3):
        assert not await watcher.tick()
    _git(source.parent, "add", ".")
    (source.parent / "new.py").touch()
    for _ in range(3):
        assert not await watcher.tick()
    assert runtime.backend_update["state"] == "idle"
    assert not runtime.draining and not runtime.restarting


@pytest.mark.parametrize("change", ["staged", "modified", "deleted", "untracked", "ignored"])
async def test_pending_commit_requires_clean_sources(runtime, source, monkeypatch, change):
    """已有提交也不能带入下一次的未完成改动，清理后无须再提交。"""

    package = source.parent
    watcher = _watcher(runtime, update.source_version(package))
    source.write_text("x=2")
    _commit(package, ".")
    if change in {"untracked", "ignored"}:
        extra = package / "nested" / "tmp.py"
        extra.parent.mkdir()
        extra.touch()
        if change == "ignored":
            (package / ".gitignore").write_text("nested/\n")
    elif change == "deleted":
        source.unlink()
    else:
        source.write_text("x=3")
        if change == "staged":
            _git(package, "add", ".")
    checked = []

    async def check(*_):
        checked.append(source.read_text())

    monkeypatch.setattr(update, "check_candidate", check)
    assert not await watcher.tick()
    assert runtime.backend_update["state"] == "dirty"
    assert not checked and not runtime.draining
    if change in {"untracked", "ignored"}:
        extra.unlink()
    else:
        _git(package, "restore", "--staged", "--worktree", ".")
    assert not await watcher.tick()
    assert runtime.restarting and checked == ["x=2"]


async def test_pull_followed_by_docs_commit_still_updates(runtime, source, tmp_path, monkeypatch):
    """从本地测试仓库拉取后端更新，后续文档提交及前端编辑都不会掩盖新版。"""

    watcher = _watcher(runtime, update.source_version(source.parent))
    upstream = tmp_path / "upstream"
    _git(tmp_path, "clone", "-q", "--no-local", ".", "upstream")
    (upstream / source.relative_to(tmp_path)).write_text("x=2")
    _commit(upstream, "src")
    (upstream / "README.md").touch()
    _commit(upstream, "README.md")
    _git(tmp_path, "pull", "-q", "--ff-only", str(upstream), "HEAD")
    (source.parent / "web").mkdir()
    (source.parent / "web" / "asset.js").touch()
    (tmp_path / "test.py").touch()
    checked = []

    async def check(*_):
        checked.append(source.read_text())

    monkeypatch.setattr(update, "check_candidate", check)
    assert not await watcher.tick()
    assert runtime.restarting
    assert await watcher.tick()
    assert checked == ["x=2", "x=2"]


async def test_edit_before_handoff_reopens_dispatch(runtime, source, monkeypatch):
    """最终复检已通过，但查询在途任务时发生编辑，也必须放弃切换。"""

    watcher = _watcher(runtime, update.source_version(source.parent))
    source.write_text("x=2")
    _commit(source.parent, ".")

    async def check(*_):
        return None

    def edit_during_query():
        source.write_text("x=3")
        return 0

    monkeypatch.setattr(update, "check_candidate", check)
    assert not await watcher.tick()
    assert runtime.restarting
    monkeypatch.setattr(runtime.store, "update_active_count", edit_during_query)
    assert not await watcher.tick()
    assert runtime.backend_update["state"] == "dirty"
    assert not runtime.draining and not runtime.restarting


def test_untracked_install_inside_git_directory_is_unavailable(tmp_path, source):
    """虚拟环境位于 Git 仓库内时，不能把外层仓库的提交当成服务版本。"""

    installed = tmp_path / ".venv" / "site-packages" / "service"
    installed.mkdir(parents=True)
    (installed / source.name).write_text(source.read_text())
    with pytest.raises(update.GitUnavailable):
        update.source_version(installed)


async def test_git_unavailable_does_not_fall_back_to_files(runtime, source, tmp_path, monkeypatch):
    """无法读取提交时恢复调度，首次获取版本仅用于建立基线。"""

    watcher = _watcher(runtime, "")
    (tmp_path / ".git").rename(tmp_path / ".saved-git")
    assert not await watcher.tick()
    assert runtime.backend_update["state"] == "unavailable"
    (tmp_path / ".saved-git").rename(tmp_path / ".git")
    assert not await watcher.tick()
    assert watcher.baseline == update.source_version(source.parent)
    assert runtime.backend_update["state"] == "idle"

    async def check(*_):
        return None

    monkeypatch.setattr(update, "check_candidate", check)
    source.write_text("x=2")
    _commit(source.parent, ".")
    assert not await watcher.tick()
    assert runtime.restarting
    monkeypatch.setenv("PATH", "")
    assert not await watcher.tick()
    assert runtime.backend_update["state"] == "unavailable"
    assert not runtime.draining and not runtime.restarting


async def test_coalesce_wait_revalidate_and_handoff(runtime, monkeypatch, source):
    """等待中继续编辑会解除暂停，只交接最终通过检查的版本。"""

    watcher = _watcher(runtime, update.source_version(source.parent))
    checked = []

    async def check(*_):
        checked.append(source.read_text())

    monkeypatch.setattr(update, "check_candidate", check)
    runtime.running_cycle = True
    source.write_text("x=2")
    _commit(source.parent, ".")
    assert not await watcher.tick()
    assert runtime.backend_update == {"state": "waiting", "pending": 1}
    assert runtime.draining and not runtime.paused
    source.write_text("x=3")
    assert not await watcher.tick()
    assert not runtime.draining and runtime.backend_update["state"] == "dirty"
    _commit(source.parent, ".")
    runtime.running_cycle = False
    runtime.pause()
    assert not await watcher.tick()
    assert runtime.restarting
    assert checked == ["x=2", "x=3"]
    assert await watcher.tick()
    assert checked == ["x=2", "x=3", "x=3"]
    other = BackgroundRuntime(runtime.manager)
    other.restore_update_state()
    assert other.paused and other._dispatch_event.is_set() and not other.draining


@pytest.mark.parametrize("reason", ["disabled", "reverted", "failed", "changed_in_check"])
async def test_resume_on_invalid_or_cancelled_update(runtime, monkeypatch, source, reason):
    """阻塞期间撤回、校验失败及关闭开关均保持旧进程可用。"""

    runtime.running_cycle = True
    watcher = _watcher(runtime, update.source_version(source.parent))

    async def check(*_):
        if source.read_text() == "x=3":
            if reason == "changed_in_check":
                source.write_text("x=1")
                return None
            return "模拟检查失败"

    monkeypatch.setattr(update, "check_candidate", check)
    source.write_text("x=2")
    _commit(source.parent, ".")
    assert not await watcher.tick()
    assert runtime.draining
    if reason == "disabled":
        runtime.manager.config.web.backend_auto_update = False
    else:
        source.write_text("x=1" if reason == "reverted" else "x=3")
        _commit(source.parent, ".")
    for _ in range(3):
        assert not await watcher.tick()
    assert not runtime.draining and not runtime.restarting
    assert runtime._dispatch_event.is_set()
    assert runtime.backend_update["state"] == {
        "disabled": "disabled", "failed": "failed", "changed_in_check": "dirty", "reverted": "idle",
    }[reason]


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


async def test_last_check_failure_reopens_dispatch(runtime, source, monkeypatch):
    """空闲后依赖失效时解除写保护和暂停状态，保留旧进程。"""

    checks = iter([None, "运行文件缺失"])

    async def check(*_):
        return next(checks)

    monkeypatch.setattr(update, "check_candidate", check)
    watcher = _watcher(runtime, update.source_version(source.parent))
    source.write_text("x=2")
    _commit(source.parent, ".")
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
        watcher.read_text(encoding="utf-8").replace("POLL_SECONDS = 5", "POLL_SECONDS = 0.15"),
        encoding="utf-8",
    )
    _git(tmp_path, "init", "-q")
    _commit(package, ".")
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
        # 未提交的语法错误经过多轮轮询仍不进入预检。
        time.sleep(0.8)
        assert request()["backend_update"]["state"] == "idle"
        _commit(package, ".")
        until(lambda: request()["backend_update"]["state"] == "failed")
        assert request()["paused"]
        assert request("health")["version"] == original_version
        source.write_text(initial.replace(f'version="{original_version}"', 'version="updated"'), encoding="utf-8")
        _commit(package, ".")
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
