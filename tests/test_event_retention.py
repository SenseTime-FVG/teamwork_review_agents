"""事件按期限和全局数量回收，保护重试、运行审计与重放入口。"""

import sqlite3

import pytest
from pydantic import ValidationError

from teamwork_review_agents import event_retention
from teamwork_review_agents.config import RuleConfig, WebConfig
from teamwork_review_agents.events import create_manual_replay_event, detect_events, detect_target_branch_event
from teamwork_review_agents.managed_comments import ManagedCommentService
from teamwork_review_agents.orchestrator import plan_rule_invocations
from teamwork_review_agents.state import StateStore


DAY = 86400
NOW = 100 * DAY


def prune(store, limit=10_000):
    """固定时间，验证满天数的临界点。"""

    return store.prune_events(
        older_than=NOW - 60 * DAY, unmatched_older_than=NOW - 30 * DAY,
        max_events=limit, max_attempts=3,
    )


@pytest.fixture
def store(tmp_path):
    """各用例只清理独立的临时数据。"""

    result = StateStore(tmp_path / "state.db")
    result.initialize()
    return result


def seed(store, factory, index, age, status="completed", *, repo="demo"):
    """在同一保留期窗口写入不同仓库与状态的事件。"""

    snapshot = factory(repository_id=repo, number=index, raw={"large": "平台原始数据"})
    event = detect_events(None, snapshot, emit_initial=True)[0]
    store.save_snapshot_and_events(snapshot, [event])
    store.finish_event(event.id, status=status)
    with store.connect() as db:
        db.execute("UPDATE event_inbox SET updated_at=? WHERE event_id=?", (NOW - age * DAY, event.id))
    return event


def test_retention_defaults_and_validation():
    """默认期限独立于日志，不能用零或负值误清全库。"""

    web = WebConfig(log_retention_days=7)
    assert (web.event_retention_days, web.unmatched_event_retention_days, web.event_retention_limit) == (60, 30, 10000)
    for name in ("event_retention_days", "unmatched_event_retention_days", "event_retention_limit"):
        for invalid in (0, -1, True):
            with pytest.raises(ValidationError):
                WebConfig(**{name: invalid})


def test_expiry_precedes_global_overflow_and_only_deletes_excess(store, snapshot_factory):
    """较新的未触发先到期，仍在有效期内的旧普通事件不应被多删。"""

    for number, age, status in [
        (1, 60, "completed"), (2, 59, "completed"), (3, 30, "unmatched"),
        (4, 29, "unmatched"), (5, 33, "cancelled"),
    ]:
        seed(store, snapshot_factory, number, age, status, repo="other" if number == 5 else "demo")
    assert prune(store, 3) == 2
    assert {e["number"] for e in store.list_events()} == {2, 4, 5}
    assert prune(store, 2) == 1
    assert {e["number"] for e in store.list_events()} == {4, 5}
    assert prune(store, 2) == 0


def test_ten_thousand_limit_at_equal_timestamp(store):
    """只超过条数时也要清理，更新时间和创建时间相同则按稳定 ID 决定边界。"""

    with store.connect() as db:
        db.executemany(
            """INSERT INTO event_inbox(event_id,event_type,repository_id,number,payload,status,created_at,updated_at)
               VALUES (?, 'change_request.updated', 'demo', 7, '{}', 'completed', ?, ?)""",
            ((f"event-{i:05d}", NOW, NOW) for i in range(10001)),
        )
    assert prune(store) == 1
    assert store.count_events() == 10000
    assert store.count_events(event_id="event-00000") == 0
    assert store.count_events(event_id="event-00001") == 1
    assert prune(store) == 0


def test_retention_protects_active_and_retryable_across_batches(store, snapshot_factory, monkeypatch):
    """保护记录也计入上限，跨批时不能强删它们来凑数。"""

    monkeypatch.setattr(event_retention, "_BATCH_SIZE", 2)
    for i, status in enumerate(("pending", "processing", "triggered", "waiting_for_space", "failed",
                                "failed", "failed", "completed", "unmatched", "cancelled"), 1):
        seed(store, snapshot_factory, i, 80, status)
    with store.connect() as db:
        db.execute("UPDATE event_inbox SET attempts=3 WHERE number=6")
        db.execute("UPDATE event_inbox SET retryable=0 WHERE number=7")
    assert prune(store, 1) == 5
    assert {e["number"] for e in store.list_events()} == {1, 2, 3, 4, 5}
    assert prune(store, 1) == 0


def test_receipts_keep_discovery_and_latest_manual_source(store, snapshot_factory):
    """清理后不误补发，当前版本仍能手动触发，新版本不误用旧候选。"""

    event = seed(store, snapshot_factory, 7, 70)
    assert prune(store) == 1
    store.initialize()
    assert store.load_event(event.id) is None
    assert store.get_event_detail(event.id) is None
    assert store.enqueue_events([event]) == 0
    assert store.has_event_type("demo", 7, "change_request.discovered")
    snapshot = store.list_snapshots()[0]
    assert snapshot["discovered_event_emitted"]
    assert snapshot["manual_event"]["source_event_id"] == event.id
    source = store.load_latest_detected_event(event.new)
    assert source.id == event.id and source.new.raw == {}
    assert store.enqueue_events([create_manual_replay_event(source)]) == 1
    next_snapshot = snapshot_factory(number=7, head_sha="b" * 40)
    store.save_snapshot_and_events(next_snapshot, [])
    assert store.load_latest_detected_event(next_snapshot) is None
    newest = detect_events(event.new, next_snapshot)[0]
    store.save_snapshot_and_events(next_snapshot, [newest])
    store.finish_event(newest.id)
    with store.connect() as db:
        db.execute("UPDATE event_inbox SET updated_at=1 WHERE event_id=?", (newest.id,))
    assert prune(store) == 1
    assert store.load_latest_detected_event(next_snapshot).id == newest.id
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM event_receipts WHERE payload IS NOT NULL").fetchone()[0] == 1


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize(("sources", "count"), [((1, 1), 1), ((2, 2), 1), ((2, 3), 2), ((None, None), 2)])
@pytest.mark.parametrize("target_change", [False, True])
def test_replay_preserves_source_project_after_retention(
    store, snapshot_factory, provider, sources, count, target_change,
):
    """来源只存在于平台响应时，精简前后同批手动重放也应按原项目边界去重。"""

    snapshots = []
    for number, source in enumerate(sources, 7):
        if provider == "github":
            raw = {"pull_request": {"head": {"repo": {"id": source} if source else None}, "base": {"repo": {"id": 1}}}}
        else:
            raw = {"merge_request": {"source_project_id": source, "target_project_id": 1}}
        snapshot = snapshot_factory(
            provider=f"{provider}-main", number=number, source_project="", raw=raw, target_head_sha="b" * 40,
        )
        snapshots.append(snapshot)
        if target_change:
            # 目标分支变更在入队时就已去掉原始响应，后续归档要沿用首次精简的身份。
            old = snapshot.model_copy(update={"target_head_sha": "a" * 40})
            item = detect_target_branch_event(old, snapshot, batch_id="scan", occurred_at=snapshot.updated_at)[0]
        else:
            item = detect_events(None, snapshot, emit_initial=True)[0]
            # 同时覆盖旧事件仅有 new 和活动流另存 current 的情况。
            if number == 8:
                item = item.model_copy(update={"current": snapshot, "new": snapshot.model_copy(update={"raw": {}})})
        store.save_snapshot_and_events(snapshot, [item])
        store.finish_event(item.id)
    rule = RuleConfig(name="review", events=[item.type], agents=["code-reviewer"],
                      deduplicate_source_branch_per_scan="across_scans")

    def replay_count():
        """使用实际重放入口，不能依赖保留在扫描基线中的原始响应。"""

        events = [create_manual_replay_event(store.load_latest_detected_event(s), batch_id="manual:test")
                  for s in snapshots]
        return len(plan_rule_invocations([rule], events))

    assert replay_count() == count
    with store.connect() as db:
        db.execute("UPDATE event_inbox SET updated_at=1")
    assert prune(store) == 2
    for snapshot in snapshots:
        saved = store.load_latest_detected_event(snapshot)
        assert not saved.current_snapshot.raw and not saved.new.raw and not (saved.old and saved.old.raw)
    assert replay_count() == count


def test_pruning_preserves_legacy_agent_and_failed_ci(store, snapshot_factory):
    """活动的运行及复用关系受保护，终态后保留运行归属和失败诊断上下文。"""

    original = seed(store, snapshot_factory, 10, 70)
    linked = seed(store, snapshot_factory, 11, 70)
    store.begin_preflight_run(
        proposed_run_id="ci", idempotency_key="ci-key", event_id=original.id,
        event_ids=[original.id, linked.id], repository_id="demo", number=10,
        head_sha=original.new.head_sha, config_revision="test", max_attempts=3,
    )
    assert prune(store) == 0
    with store.connect() as db:
        db.execute("UPDATE preflight_runs SET status='failure', finished_at=1")
        db.execute("""INSERT INTO agent_runs
                   (run_id,root_run_id,idempotency_key,event_id,agent_name,resource_key,status,prompt,started_at)
                   VALUES('agent','agent','agent-key',?,'reviewer','legacy','running','',1)""", (linked.id,))
    # 让原事件不再是当前版本的候选，单独验证诊断上下文保留。
    store.save_snapshot_and_events(snapshot_factory(number=10, head_sha="b" * 40), [])
    assert prune(store) == 1
    assert store.load_event(original.id) is None
    assert store.load_event_context(original.id).new.raw == {}
    assert store.get_preflight_run("ci")["event_type"] == original.type
    with store.connect() as db:
        db.execute("UPDATE agent_runs SET status='completed', finished_at=1")
    assert prune(store) == 1
    run = store.get_run("agent")
    assert run["repository_id"] == "demo" and run["change_request_number"] == 11
    assert run["change_request_title"] == linked.new.title
    assert run["change_request_url"] == linked.new.web_url


def test_recheck_and_rollback(store, snapshot_factory, monkeypatch):
    """批间发生的状态变更优先，删除失败时凭据和正文必须一起回滚。"""

    first = seed(store, snapshot_factory, 1, 70)
    second = seed(store, snapshot_factory, 2, 65)
    monkeypatch.setattr(event_retention, "_BATCH_SIZE", 1)
    original = event_retention._retire

    def change_next(db, row, replay):
        original(db, row, replay)
        db.execute("UPDATE event_inbox SET status='pending' WHERE event_id=?", (second.id,))

    monkeypatch.setattr(event_retention, "_retire", change_next)
    assert prune(store) == 1
    assert store.load_event(first.id) is None
    assert store.load_event(second.id) is not None
    with store.connect() as db:
        db.execute("UPDATE event_inbox SET status='completed'")
        db.execute("""CREATE TRIGGER stop_delete BEFORE DELETE ON event_inbox
                   BEGIN SELECT RAISE(ABORT,'模拟清理中断'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="模拟清理中断"):
        prune(store)
    assert store.load_event(second.id) is not None
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM event_receipts").fetchone()[0] == 1


def test_running_child_protects_legacy_root_event(store, snapshot_factory):
    """老版本子任务没有事件 ID 时，仍要沿根任务保护事件。"""

    event = seed(store, snapshot_factory, 12, 90)
    with store.connect() as db:
        db.executemany(
            """INSERT INTO agent_runs
               (run_id,root_run_id,parent_run_id,idempotency_key,event_id,agent_name,resource_key,status,prompt,started_at)
               VALUES (?,'root',?,?,?,'reviewer','legacy',?,'',1)""",
            [("root", None, "root-key", event.id, "completed"), ("child", "root", "child-key", None, "running")],
        )
    assert prune(store) == 0
    with store.connect() as db:
        db.execute("UPDATE agent_runs SET status='completed' WHERE run_id='child'")
    assert prune(store) == 1


def test_expired_approval_replay_preserves_source_chain(store, snapshot_factory, configured_app_factory):
    """过期的中间节点仍可定位最初审批，不能被普通重放接口再次取出。"""

    before = snapshot_factory(number=13, raw={"large": "平台原始数据"})
    approved = before.model_copy(update={"approvals": 1})
    first = next(e for e in detect_events(before, approved) if e.type == "change_request.approvals_changed")
    store.save_snapshot_and_events(approved, [first])
    store.finish_event(first.id)
    replay = create_manual_replay_event(first)
    store.enqueue_events([replay])
    store.finish_event(replay.id)
    with store.connect() as db:
        db.execute("UPDATE event_inbox SET updated_at=1")
    assert prune(store) == 2
    assert store.load_event(replay.id) is None
    context = store.load_event_context(replay.id)
    assert context.source_event_id == first.id
    assert not context.new.raw
    # 再次重放仍使用最初审批的评论槽位。
    service = ManagedCommentService(configured_app_factory(), store)
    assert service._approval_comment_event_id(create_manual_replay_event(replay)) == first.id
