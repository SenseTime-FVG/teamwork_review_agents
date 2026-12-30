"""运行按最后引用清理，独立任务按结束时间和数量清理。"""

import asyncio
import json
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from teamwork_review_agents.cli import main
from teamwork_review_agents.config import PreflightConfig, WebConfig
from teamwork_review_agents.events import create_manual_replay_event, detect_events, detect_target_branch_event
from teamwork_review_agents.models import CommitStatusTarget
from teamwork_review_agents.preflight import PreflightExecutor, preflight_idempotency_key
from teamwork_review_agents.state import StateStore
from teamwork_review_agents.webapp import create_app


@pytest.fixture
def store(tmp_path):
    """不依赖开发机的运行数据。"""

    store = StateStore(tmp_path / "test.db")
    store.initialize()
    return store


def prune(store, limit=5000):
    """用固定期限验证边界。"""

    return store.prune_run_history(
        ci_cutoff=100, agent_cutoff=100, ci_limit=limit, agent_limit=limit, max_attempts=3,
    )


def ci(db, name, *, event=None, end=200, status="success"):
    """无事件表示独立手动 CI。"""

    db.execute("""INSERT INTO preflight_runs
        (run_id,idempotency_key,event_id,repository_id,number,head_sha,config_revision,trigger_source,
         status,output,started_at,finished_at)
        VALUES (?,?,?,'demo',?,'head','config',?,?,'历史输出',1,?)""",
        (name, name, event, 1 if event else None, "event" if event else "manual", status, end))


def agent(db, name, *, root=None, event=None, end=200, status="completed"):
    """创建根或子任务，子任务可能没有独立事件。"""

    db.execute("""INSERT INTO agent_runs
        (run_id,root_run_id,parent_run_id,idempotency_key,event_id,agent_name,resource_key,trigger_source,
         status,prompt,events,started_at,finished_at)
        VALUES (?,?,?,?,?,'review','resource',?,?,'','[1]',1,?)""",
        (name, root or name, root, name, event, "event" if event else "schedule", status, end))


@pytest.fixture(params=["ci", "agent"])
async def log_stream(request, configured_app_factory):
    """直接逐帧读取路由响应，避免测试客户端缓冲整条流后才返回。"""

    app = create_app(configured_app_factory().config_path, start_scheduler=False)
    async with app.router.lifespan_context(app):
        store = app.state.config_manager.store
        is_ci = request.param == "ci"
        with store.connect() as db:
            (ci if is_ci else agent)(db, "expired", end=5)
        name = "stream_preflight_logs" if is_ci else "stream_run_logs"
        endpoint = next(route.endpoint for route in app.routes if route.name == name)
        append = store.append_preflight_log if is_ci else store.append_run_log
        yield store, endpoint, append


async def test_log_stream_ends_when_run_is_pruned(log_stream):
    """清理发生在首帧之后，已读取的尾帧仍送达，随后结束且无法重新连接。"""

    store, endpoint, append = log_stream
    for text in ("首行", "尾行"):
        append("expired", stream="stdout", event_type="output", payload=text)
    response = await endpoint("expired", after_id=0)
    frames = response.body_iterator
    assert "首行" in await anext(frames)
    assert sum(prune(store)) == 1
    assert "尾行" in await anext(frames)
    async with asyncio.timeout(2):
        assert await anext(frames) == 'event: end\ndata: {"reason":"removed"}\n\n'
        assert await anext(frames, None) is None
    with pytest.raises(HTTPException) as error:
        await endpoint("expired", after_id=0)
    assert error.value.status_code == 404


async def test_log_stream_drains_late_logs_without_loading_details(log_stream, monkeypatch):
    """终态第一次空读之后仍接收补写的日志，全程不加载详情或聚合阶段耗时。"""

    store, endpoint, append = log_stream

    def unexpected(*args, **kwargs):
        pytest.fail("日志订阅不应查询完整运行详情")

    monkeypatch.setattr(store, "get_run", unexpected)
    monkeypatch.setattr(store, "get_preflight_run", unexpected)
    monkeypatch.setattr("teamwork_review_agents.state.agent_performance", unexpected)
    cursor = append("expired", stream="stdout", event_type="output", payload="已读")
    method = "list_preflight_logs" if endpoint.__name__ == "stream_preflight_logs" else "list_run_logs"
    read = getattr(store, method)
    pending = True

    def read_then_append(*args, **kwargs):
        nonlocal pending
        logs = read(*args, **kwargs)
        if pending:
            assert not logs
            pending = False
            append("expired", stream="stdout", event_type="output", payload="补写")
        return logs

    monkeypatch.setattr(store, method, read_then_append)
    response = await endpoint("expired", after_id=cursor)
    async with asyncio.timeout(5):
        output, end = [frame async for frame in response.body_iterator]
    assert "补写" in output and "已读" not in output
    assert end == "event: end\ndata: {}\n\n"


def test_run_retention_config():
    """旧配置获得独立默认值，拒绝把零和布尔值当作可用上限。"""

    for kind in ("ci", "agent"):
        for metric, default in [("days", 60), ("limit", 5000)]:
            field = f"standalone_{kind}_retention_{metric}"
            assert getattr(WebConfig(), field) == default
            for value in (False, -1, 0, 1.5):
                with pytest.raises(ValidationError):
                    WebConfig(**{field: value})


def test_retention_preview_uses_only_copy(configured_app_factory, snapshot_factory, monkeypatch, capsys):
    """旧库迁移、事件级联和独立日志过期只在副本生效，活动记录和原库保留。"""

    config = configured_app_factory()
    store = StateStore(config.database.path)
    store.initialize()
    snap = snapshot_factory(number=1, head_sha="head")
    event = detect_events(None, snap, emit_initial=True)[0]
    store.save_snapshot_and_events(snap, [event])
    with store.connect() as db:
        db.execute("UPDATE event_inbox SET status='completed', updated_at=1")
        ci(db, "linked", event=event.id, end=time.time())
        agent(db, "parent", event=event.id, end=time.time())
        agent(db, "child", root="parent", end=time.time())
        ci(db, "active", status="running", end=None)
        agent(db, "recent", end=time.time() - 40 * 86400)
        db.execute("ALTER TABLE preflight_receipts DROP COLUMN remote_status_target")
    store.append_run_log("child", stream="test", event_type="output", payload="消息")
    store.append_preflight_log("linked", stream="test", event_type="output", payload="日志")
    original = store.path.read_bytes()
    monkeypatch.setattr(sys, "argv", ["tra", "retention-preview", "-c", str(config.config_path)])
    main()
    output = json.loads(capsys.readouterr().out)
    assert output["preview"] is True
    counts = output["counts"]
    assert counts["events"] == {"before": 1, "would_remove": 1, "remaining": 0}
    assert counts["ci_runs"] == {"before": 2, "would_remove": 1, "remaining": 1}
    assert counts["agent_runs"] == {"before": 3, "would_remove": 2, "remaining": 1}
    assert counts["agent_logs"]["would_remove"] == counts["ci_logs"]["would_remove"] == 1
    assert counts["ci_outputs"]["would_remove"] == 1
    assert counts["agent_messages"]["would_remove"] == 3
    assert store.path.read_bytes() == original
    with store.connect() as db:
        assert "remote_status_target" not in {row[1] for row in db.execute("PRAGMA table_info(preflight_receipts)")}
        assert db.execute("SELECT COUNT(*) FROM event_inbox").fetchone()[0] == 1


def test_retention_preview_missing_database(configured_app_factory, monkeypatch, capsys):
    """配置指向不存在的文件时必须报错，不能创建空库并给出零清理量。"""

    config = configured_app_factory()
    monkeypatch.setattr(sys, "argv", ["tra", "retention-preview", "-c", str(config.config_path)])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1 and "预览失败" in capsys.readouterr().err
    assert not config.database.path.exists()


def test_last_reference_and_cached_conclusion(store, snapshot_factory):
    """先删最初来源，其他事件仍能读 CI、诊断、Agent 和完整任务树。"""

    snap = snapshot_factory(number=1, head_sha="head")
    first = detect_events(None, snap, emit_initial=True)[0]
    second = first.model_copy(update={"id": "second"})
    store.save_snapshot_and_events(snap, [first, second])
    with store.connect() as db:
        ci(db, "ci", event=first.id, end=10, status="failure")
        agent(db, "root", event=first.id, end=10)
        agent(db, "child", root="root", end=10)
        agent(db, "diag", event=first.id, end=10)
        db.execute("INSERT INTO event_agent_dispatches VALUES ('second','root','rule','review',1)")
        db.execute("INSERT INTO event_preflight_links(event_id,run_id,reused,linked_at) VALUES ('second','ci',1,1)")
        db.execute("""INSERT INTO preflight_diagnoses(preflight_run_id,agent_name,status,agent_run_id,created_at)
                     VALUES ('ci','diagnoser','completed','diag',1)""")
        db.execute("""INSERT INTO preflight_step_runs(run_id,step_index,name,command,status)
                      VALUES ('ci',1,'test','check','failure')""")
        db.execute("UPDATE event_inbox SET status='completed', updated_at=CASE WHEN event_id='second' THEN 20 ELSE 1 END")
    store.append_run_log("child", stream="test", event_type="output", payload="消息")
    store.append_preflight_log("ci", stream="test", event_type="output", payload="日志")
    assert store.prune_events(older_than=10, unmatched_older_than=10, max_events=1, max_attempts=3) == 1
    assert prune(store) == (0, 0)
    assert store.get_preflight_run("ci") and store.get_run("child")
    assert store.prune_events(older_than=21, unmatched_older_than=21, max_events=1, max_attempts=3) == 1
    assert prune(store) == (1, 3)
    assert prune(store) == (0, 0)
    assert store.get_preflight_run("ci") is None and store.get_run("root") is None
    assert store.load_event_context(first.id) is None
    assert store.expired_preflight_checkout("demo", "head", 20)
    with store.connect() as db:
        for table in ("agent_runs", "preflight_step_runs", "preflight_logs", "run_logs", "preflight_diagnoses"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    # 清理不放开旧事件的幂等键。后续真实事件复用结论，不恢复正文。
    assert store.enqueue_events([first]) == 0
    third = first.model_copy(update={"id": "third"})
    assert store.restore_preflight_result("ci", third) is None
    store.enqueue_events([third])
    assert store.restore_preflight_result("different-key", third) is None
    cached = store.restore_preflight_result("ci", third)
    assert cached.status == "failure" and cached.history_expired and not cached.output
    assert prune(store) == (0, 0)


@pytest.mark.parametrize("status", ["success", "failure", "timed_out"])
async def test_archived_status_retry_keeps_target_until_published(
    store, configured_app_factory, snapshot_factory, status,
):
    """连续清理和补发失败都不丢失固定目标，发布成功后仅保留门禁结论。"""

    config = configured_app_factory()
    snap = snapshot_factory(provider="github-main", number=1, head_sha="head")
    event = detect_events(None, snap, emit_initial=True)[0]
    key = preflight_idempotency_key(config, event)
    target = CommitStatusTarget(project="owner/demo", sha=snap.head_sha, ref=snap.source_branch)
    with store.connect() as db:
        ci(db, key, event="expired", status=status)
    store.set_preflight_status_target(key, target)
    executor = PreflightExecutor(config, store)
    executor._set_remote_status = AsyncMock(side_effect=[OSError("模拟断网"), target])
    executor._sync_failure_comment_safely = AsyncMock()
    executor._queue_log_delivery = AsyncMock()
    for index in range(3):
        assert prune(store) == (1, 0)
        followup = event.model_copy(update={"id": f"next-{index}"})
        store.save_snapshot_and_events(snap, [followup])
        result = await executor.ensure_passed(followup)
        assert result.history_expired and result.reused and result.run_id == key
        assert result.status == ("error" if index == 0 else status)
        assert result.status_published == (index > 0)
        assert result.remote_status_target == (target if index < 2 else None)
        with store.connect() as db:
            db.execute("UPDATE event_inbox SET status='completed', updated_at=1")
        assert store.prune_events(older_than=10, unmatched_older_than=10, max_events=10, max_attempts=3) == 1
    assert executor._set_remote_status.await_count == 2
    for request in executor._set_remote_status.await_args_list:
        assert request.kwargs["target"] == target
        assert request.kwargs["state"] == ("success" if status == "success" else "failure")
    executor._sync_failure_comment_safely.assert_not_awaited()
    executor._queue_log_delivery.assert_not_awaited()


async def test_old_gitlab_receipt_never_guesses_pipeline(store, configured_app_factory, snapshot_factory):
    """升级前未保存流水线位置的待补发记录不能返回成功，也不能重新选择流水线。"""

    config = configured_app_factory()
    config.repositories[0].provider = "gitlab-main"
    snap = snapshot_factory(number=1, head_sha="head")
    event = detect_events(None, snap, emit_initial=True)[0]
    key = preflight_idempotency_key(config, event)
    with store.connect() as db:
        ci(db, key, event="expired")
    assert prune(store) == (1, 0)
    with store.connect() as db:
        db.execute("ALTER TABLE preflight_receipts DROP COLUMN remote_status_target")
        db.execute("ALTER TABLE preflight_receipts DROP COLUMN attempts")
    store.initialize()
    store.save_snapshot_and_events(snap, [event])
    executor = PreflightExecutor(config, store)
    executor._set_remote_status = AsyncMock()
    result = await executor.ensure_passed(event)
    assert result.reused and result.status == "error" and "缺少原 GitLab" in result.error
    assert store.get_preflight_run(key)["attempts"] == 1
    executor._set_remote_status.assert_not_awaited()


@pytest.mark.parametrize("rearchive", [False, True])
async def test_exhausted_ci_survives_cleanup_until_manual_restart(
    store, configured_app_factory, snapshot_factory, tmp_path, monkeypatch, rearchive,
):
    """同源目标更新不能重置额度，手动重开在恢复前后均只关联新运行。"""

    config = configured_app_factory()
    config.runtime.event_retry_count = 2
    config.repositories[0].preflight = PreflightConfig(
        enabled=True, steps=[{"name": "单测", "command": [sys.executable, "-c", "print('ok')"]}],
    )
    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    initial = snapshot_factory(provider="github-main", target_head_sha="b" * 40)
    changed = initial.model_copy(update={"target_head_sha": "c" * 40})
    first = detect_events(None, initial, emit_initial=True)[0]
    followup, = detect_target_branch_event(initial, changed, batch_id="next", occurred_at=datetime.now(UTC))
    key = preflight_idempotency_key(config, first)
    assert preflight_idempotency_key(config, followup) == key
    store.save_snapshot_and_events(initial, [first])
    executor = PreflightExecutor(config, store)
    executor._set_remote_status = AsyncMock(return_value=None)
    executor._sync_failure_comment_safely = AsyncMock()
    executor._queue_log_delivery = AsyncMock()
    checkouts = 0

    @contextmanager
    def checkout(*_args, **_kwargs):
        """前三次检出失败，之后允许手动检查执行真实命令。"""

        nonlocal checkouts
        checkouts += 1
        if checkouts <= 3:
            raise OSError("临时检出异常")
        yield tmp_path

    def expire():
        """过期最后一个实际关联事件后回收详情。"""

        with store.connect() as db:
            db.execute("UPDATE event_inbox SET status='completed', updated_at=1")
        assert store.prune_events(older_than=10, unmatched_older_than=10, max_events=10, max_attempts=3) == 1
        assert prune(store) == (1, 0)
        assert store.get_preflight_run(failed.run_id) is None
        assert not store.list_preflight_logs(failed.run_id)

    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree", checkout)
    for _ in range(3):
        failed = await executor.ensure_passed(first)
        assert failed.status == "error" and not failed.reused
    assert (await executor.ensure_passed(first)).reused
    expire()
    store.initialize()
    store.save_snapshot_and_events(changed, [followup])
    cached = await executor.ensure_passed(followup)
    assert checkouts == 3
    assert cached.run_id == failed.run_id and cached.status == "error" and cached.history_expired and cached.reused
    assert not cached.output and "临时检出异常" not in str(cached.error)
    assert store.get_preflight_run(cached.run_id)["attempts"] == 3
    executor._set_remote_status.assert_not_awaited()
    executor._sync_failure_comment_safely.assert_not_awaited()
    executor._queue_log_delivery.assert_not_awaited()
    if rearchive:
        expire()
    manual = create_manual_replay_event(followup)
    store.enqueue_events([manual])
    recovered = await executor.ensure_passed(manual)
    assert recovered.run_id != failed.run_id and recovered.status == "success" and not recovered.reused
    assert store.get_preflight_run(recovered.run_id)["attempts"] == 1
    assert (await executor.ensure_passed(manual)).reused and checkouts == 4
    with store.connect() as db:
        assert [row[0] for row in db.execute(
            "SELECT run_id FROM event_preflight_links WHERE event_id=?", (manual.id,),
        )] == [recovered.run_id]
        assert not db.execute("SELECT 1 FROM preflight_receipts WHERE idempotency_key=?", (key,)).fetchone()


def test_claim_rechecks_archived_error_in_transaction(store, snapshot_factory):
    """模拟缓存读取与正式领取之间发生清理，且手动重开失败时必须回滚凭据。"""

    snap = snapshot_factory(provider="github-main", number=1, head_sha="head")
    event = detect_events(None, snap, emit_initial=True)[0]
    store.save_snapshot_and_events(snap, [event])
    with store.connect() as db:
        ci(db, "exhausted", event="gone", status="error")
        db.execute("UPDATE preflight_runs SET attempts=3,status_published=1,github_terminal_key='context'")
    assert prune(store) == (1, 0)
    assert store.other_pr_github_terminal("context", 2, "head", "demo", "config") is None
    args = dict(proposed_run_id="new", idempotency_key="exhausted", event_id=event.id, repository_id="demo",
                number=1, head_sha="head", config_revision="config", max_attempts=3)
    with store.connect() as db:
        db.execute("""CREATE TRIGGER reject_new BEFORE INSERT ON preflight_runs WHEN NEW.run_id='new'
                      BEGIN SELECT RAISE(ABORT,'模拟写入异常'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store.begin_preflight_run(**args, restart_exhausted_error=True)
    with store.connect() as db:
        db.execute("DROP TRIGGER reject_new")
    assert store.begin_preflight_run(**args) is None
    assert store.get_preflight_run("exhausted")["attempts"] == 3


def test_independent_limits_and_expiry(store):
    """各类独立上限分别计数，优先按期限回收，Agent 按最后结束时间整树删除。"""

    with store.connect() as db:
        for n in [100, 101, 102, 103]:
            ci(db, f"ci-{n}", end=n)
            agent(db, f"a-{n}", end=n)
        agent(db, "sub", root="a-100", end=104)
    assert prune(store, 4) == (1, 1)
    assert store.get_run("a-101") is None and store.get_run("a-100")
    assert prune(store, 2) == (1, 2)
    assert prune(store, 1) == (1, 2)
    assert store.get_run("sub") is None and store.get_preflight_run("ci-103")


def test_defer_active_work_and_preserve_tree(store):
    """运行、重试、投递、工作区及子任务均能阻止整组被清理。"""

    with store.connect() as db:
        agent(db, "parent", event="gone")
        agent(db, "child", root="parent", status="running", end=None)
        agent(db, "failed", event="gone", status="failed")
        agent(db, "retained", event="gone")
        db.execute("UPDATE agent_runs SET workspace_status='retained' WHERE run_id='retained'")
        ci(db, "busy", event="gone", status="running", end=None)
        ci(db, "upload", event="gone")
        ci(db, "retry", event="gone", status="error")
        ci(db, "diagnose", event="gone")
        db.execute("INSERT INTO preflight_log_deliveries(run_id,ci_attempt) VALUES ('upload',1)")
        db.execute("""INSERT INTO preflight_diagnoses(preflight_run_id,agent_name,status,created_at)
                      VALUES ('diagnose','diagnoser','running',1)""")
    assert prune(store) == (0, 0)
    with store.connect() as db:
        db.execute("UPDATE agent_runs SET workspace_status='removed',status='completed',finished_at=200")
        db.execute("UPDATE preflight_runs SET status='success',finished_at=200")
        db.execute("UPDATE preflight_log_deliveries SET status='completed'")
        db.execute("UPDATE preflight_diagnoses SET status='completed'")
    assert prune(store) == (4, 4)


def test_log_expiry_drains_backlog_and_protects_delivery(store):
    """一次检查能处理超过旧上限的副本，诊断与上传尚需的日志不能提前清理。"""

    with store.connect() as db:
        for n in range(125):
            agent(db, f"agent-{n}", end=1)
            ci(db, f"ci-{n}", end=1)
        db.execute("INSERT INTO preflight_log_deliveries(run_id,ci_attempt) VALUES ('ci-0',1)")
        db.executemany("""INSERT INTO preflight_logs(run_id,created_at,stream,event_type,payload)
                        VALUES (?,1,'stdout','output','日志')""", [("ci-0",), ("ci-1",)] * 2100)
        agent(db, "running", status="running", end=None)
    assert store.prune_run_logs(2) == 2100
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM agent_runs WHERE events IS NOT NULL").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM preflight_runs WHERE output!=''").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM preflight_logs WHERE run_id='ci-0'").fetchone()[0] == 2100
    assert store.prune_run_logs(2) == 0


def test_rollback_keeps_run_and_does_not_write_receipt(store):
    """清理中断不能留下孤立凭据。"""

    with store.connect() as db:
        ci(db, "ci", event="gone")
        db.execute("""CREATE TRIGGER stop BEFORE DELETE ON preflight_runs
                    BEGIN SELECT RAISE(ABORT,'模拟写入异常'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        prune(store)
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM preflight_receipts").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM preflight_runs").fetchone()[0] == 1
