"""仓库迁移与其他仓库扫描、事件、工作区和租约并行的回归测试。"""

import asyncio
from concurrent.futures import Future
from contextlib import nullcontext

import pytest
from fastapi.testclient import TestClient

from teamwork_review_agents.config_manager import ConfigManager
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.models import stable_hash
from teamwork_review_agents.orchestrator import CycleSummary
from teamwork_review_agents.runtime import BackgroundRuntime
from teamwork_review_agents.webapp import create_app
from teamwork_review_agents.workspace import repository_git_lock_key, workspace_usage_lock_key
from test_environment_and_web import write_config
from test_repository_migration import save
from test_repository_save_performance import _add_run


def _event(snapshot_factory, repo, number):
    """生成两个仓库可以使用相同编号的独立事件。"""

    snapshot = snapshot_factory(provider="provider-main", repository_id=repo, number=number)
    return detect_events(None, snapshot, emit_initial=True)[0]


@pytest.mark.parametrize("busy", ["queued", "running", "legacy", "ci", "event", "git", "workspace", "comment"])
def test_only_busy_repository_is_blocked(tmp_path, snapshot_factory, busy):
    """同一类占用既要拦住本仓，也要允许另一仓修改 ID 及目录。"""

    manager = ConfigManager(write_config(tmp_path))
    store = manager.store
    if busy in {"queued", "running", "legacy"}:
        _add_run(store, "task", repository_id=None if busy == "legacy" else "second",
                 resource_key="provider-main:second:7", status="queued" if busy == "queued" else "running")
    elif busy == "ci":
        store.create_manual_preflight_run(run_id="ci", repository_id="second", config_revision="old")
    elif busy == "event":
        event = _event(snapshot_factory, "second", 7)
        store.enqueue_events([event])
        with store.connect() as db:
            db.execute("UPDATE event_inbox SET status='processing' WHERE event_id=?", (event.id,))
    elif busy == "git":
        assert store.acquire_locks([repository_git_lock_key(manager.config.repositories[1])], "git", 60)
    elif busy == "workspace":
        path = tmp_path / "worktrees" / stable_hash("second")[:16] / "review"
        assert store.acquire_locks([workspace_usage_lock_key(path)], "work", 60)
    else:
        assert store.acquire_locks(["managed-comment:digest"], "publish", 60, repository_id="second")
    with pytest.raises(ValueError, match="second"):
        manager.save_repository(
            expected_revision=manager.config.revision, original_id="second", repository_id="moved",
            repository={**manager.document()["repositories"][1], "id": "moved"},
        )
    assert not (tmp_path / "moved").exists()
    save(manager, id="moved")
    assert (tmp_path / "moved").is_dir()
    assert (tmp_path / "second").is_dir()


async def test_busy_scan_and_waiting_scan_use_repository_scope(tmp_path, monkeypatch):
    """慢仓扫描时允许迁移等待名额的仓库，旧扫描恢复后不得访问被换走的地址。"""

    runtime = BackgroundRuntime(ConfigManager(write_config(tmp_path)))
    scanner = runtime._orchestrator
    scanner.config.scanner.max_concurrent_repositories = 1
    entered, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def scan(provider, repo, *args):
        """仅占用并发名额，不访问真实平台。"""

        seen.append(repo.id)
        entered.set()
        await release.wait()

    monkeypatch.setattr("teamwork_review_agents.orchestrator.create_provider", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(scanner, "_scan_repository", scan)
    async with asyncio.timeout(8), asyncio.TaskGroup() as tasks:
        tasks.create_task(runtime._run_scan_cycle())
        await entered.wait()
        try:
            with pytest.raises(ValueError, match="扫描仓库 first"), runtime.repository_maintenance("first", "new"):
                pytest.fail("不能迁移正在扫描的仓库")
            manager = runtime.manager
            with runtime.repository_maintenance("second", "new"):
                await asyncio.to_thread(
                    manager.save_repository,
                    expected_revision=manager.config.revision, original_id="second", repository_id="new",
                    repository={**manager.document()["repositories"][1], "id": "new"},
                )
        finally:
            release.set()
    assert seen == ["first"]
    assert not runtime.activity.blocked
    assert "new" in runtime._orchestrator.config.repository_map()


async def test_retry_config_reload_after_migration(tmp_path, monkeypatch):
    """已切换目录却暂时无法创建新编排器时，重试成功才能向目标仓库分发事件。"""

    runtime = BackgroundRuntime(ConfigManager(write_config(tmp_path)))

    def unavailable():
        """模拟迁移后首次加载失败。"""

        raise OSError("暂时不可用")

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "_new_orchestrator", unavailable)
        with pytest.raises(OSError, match="暂时不可用"), runtime.repository_maintenance("first", "renamed"):
            await asyncio.to_thread(save, runtime.manager, id="renamed")
    assert runtime.activity.blocked == {"first", "renamed"}
    runtime._reload_config()
    assert not runtime.activity.blocked
    assert "renamed" in runtime._orchestrator.config.repository_map()
    assert runtime._dispatch_event.is_set()


async def test_dispatch_continues_through_migration(tmp_path, snapshot_factory, monkeypatch):
    """另一个仓库有长审核时允许保存，迁移期间可继续领其他工作，之后只用新配置。"""

    runtime = BackgroundRuntime(ConfigManager(write_config(tmp_path)))
    old = runtime._orchestrator
    started, continued, refreshed, release = (asyncio.Event() for _ in range(4))
    events = [_event(snapshot_factory, repo, number) for repo, number in
              (("second", 595), ("first", 10), ("second", 596), ("renamed", 11))]
    seen = []

    async def process(worker, summary, resource, *args):
        """在领取与收尾之间挂起，覆盖数据库里还没有运行记录的时间。"""

        seen.append((worker, resource))
        for event in worker.store.pending_events_for_resource(*resource, max_attempts=3):
            worker.store.finish_event(event.id)
        if resource[1] == 595:
            started.set()
            await release.wait()
        elif resource[1] == 596:
            continued.set()
        else:
            refreshed.set()

    monkeypatch.setattr(type(old), "_process_resource_events", process)
    runtime.store.enqueue_events(events[:1])
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        tasks.create_task(runtime._run_dispatch_cycle())
        await started.wait()
        try:
            with pytest.raises(ValueError, match="second.*595"), runtime.repository_maintenance("second", "second"):
                pytest.fail("不能迁移正在审核的仓库")
            with runtime.repository_maintenance("first", "renamed"):
                runtime.store.enqueue_events(events[1:3])
                assert runtime.store.pending_event_resources(3, limit=1, excluded_repositories=("first",)) == [("second", 596)]
                await continued.wait()
                assert not refreshed.is_set()
                await asyncio.to_thread(save, runtime.manager, id="renamed")
            runtime.store.enqueue_events(events[3:])
            await refreshed.wait()
            assert all(worker is not old for worker, resource in seen if resource[0] == "renamed")
            assert all(resource[0] != "first" for _, resource in seen)
        finally:
            release.set()
    assert not runtime.activity.active
    assert not runtime.last_dispatch_error


def test_other_repository_api_and_background_operations(tmp_path):
    """目标仓库的手动任务、定时任务和日志投递受保护，其他仓库可以保存。"""

    app = create_app(write_config(tmp_path), start_scheduler=False)
    runtime = app.state.runtime
    with TestClient(app) as client:
        config = client.get("/api/config").json()
        body = {"revision": config["revision"], "repository_id": "renamed",
                "repository": {**config["document"]["repositories"][0], "id": "renamed"}}
        manual = app.state.manual_preflight_manager
        future = Future()
        try:
            manual._tasks["ci"] = future
            manual._repositories["ci"] = "first"
            assert "手动 CI" in client.put("/api/config/repositories/first", json=body).text
            manual._repositories["ci"] = "second"
            runtime.preflight_logs.tasks[("upload", 1)] = future
            runtime.preflight_logs.repositories[("upload", 1)] = "first"
            assert "发布 CI 日志" in client.put("/api/config/repositories/first", json=body).text
            runtime.preflight_logs.repositories[("upload", 1)] = "second"
            runtime.activity.track_schedule(future, ["first"])
            assert "定时任务" in client.put("/api/config/repositories/first", json=body).text
            runtime.activity.scheduled[future] = {"second"}
            response = client.put("/api/config/repositories/first", json=body)
            assert response.status_code == 200, response.text
        finally:
            future.set_result(None)
            manual._forget("ci")
            runtime.preflight_logs.tasks.clear()
            runtime.preflight_logs.repositories.clear()


@pytest.mark.parametrize("fail", [False, True])
def test_cross_disk_copy_keeps_other_repository_writable(tmp_path, monkeypatch, fail):
    """强制走跨盘路径，复制期间另一连接应能写入并保留结果，失败时只撤销本次修改。"""

    import sqlite3
    from contextlib import closing

    from teamwork_review_agents import repository_migration as migration

    manager = ConfigManager(write_config(tmp_path))
    original = migration.shutil.copytree
    monkeypatch.setattr(migration, "_needs_copy", lambda *_: True)
    writes = []

    def copy(origin, staging, **kwargs):
        """模拟另一个任务写入扫描水位，锁竞争会立即抛错。"""

        with closing(sqlite3.connect(manager.store.path, timeout=0)) as db, db:
            db.execute("INSERT INTO service_state VALUES ('repository_scan:second','{}',1)")
            writes.append(True)
        if fail:
            raise OSError("模拟跨盘复制失败")
        return original(origin, staging, **kwargs)

    monkeypatch.setattr(migration.shutil, "copytree", copy)
    if fail:
        with pytest.raises(OSError, match="模拟跨盘复制失败"):
            save(manager, id="moved")
    else:
        save(manager, id="moved")
    assert writes == [True]
    assert manager.store.get_service_state("repository_scan:second")["updated_at"] == 1
    assert (tmp_path / "first").exists() == fail
    assert (tmp_path / "moved").exists() != fail
    assert not migration.has_pending_repository_migration(manager.path)
    assert not list(tmp_path.rglob("*.migration-*"))
