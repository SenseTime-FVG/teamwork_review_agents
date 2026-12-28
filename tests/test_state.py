"""SQLite 幂等与资源租约测试。"""

import sqlite3

import pytest

from teamwork_review_agents.events import (
    create_manual_activity_event,
    create_manual_replay_event,
    detect_events,
    detect_target_branch_event,
)
from teamwork_review_agents.models import (
    AgentResult,
    ChangeRequestActivity,
    PreflightResult,
)
from teamwork_review_agents.state import (
    CANCEL_SOURCE_ADMINISTRATOR,
    CANCEL_SOURCE_SERVICE_SHUTDOWN,
    LEGACY_CANCELLED_RETRY_ERROR,
    StateStore,
)


def test_dashboard_stats_scope_includes_children_schedules_and_legacy_runs(
    tmp_path,
    snapshot_factory,
) -> None:
    """仓库统计覆盖子任务和定时任务，兼容事件及资源键归属但不串仓库。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    first = snapshot_factory(repository_id="repo_%", number=1)
    second = snapshot_factory(repository_id="repo_ab", number=2, state="closed")
    first_event = detect_events(None, first, emit_initial=True)[0]
    second_event = detect_events(None, second, emit_initial=True)[0]
    store.save_snapshot_and_events(first, [first_event])
    store.save_snapshot_and_events(second, [second_event])
    store.finish_event(second_event.id)

    records = [
        ("root", "repo_%", first_event.id, None, "running", "event"),
        ("child", "repo_%", first_event.id, "root", "completed", "event"),
        ("schedule", "repo_%", None, None, "queued", "schedule"),
        ("legacy-event", None, first_event.id, None, "failed", "event"),
        ("legacy-resource", None, None, None, "preparing", "event"),
        ("other", "repo_ab", second_event.id, None, "running", "event"),
        ("other-legacy", None, None, None, "queued", "event"),
        ("global-schedule", None, None, None, "queued", "schedule"),
    ]
    for run_id, repository_id, event_id, parent, status, source in records:
        resource = (
            "global-schedule" if run_id == "global-schedule"
            else "github:repo_ab:2" if run_id.startswith("other")
            else "github:repo_%:1"
        )
        assert store.begin_agent_run(
            proposed_run_id=run_id,
            root_run_id=parent,
            parent_run_id=parent,
            idempotency_key=run_id,
            event_id=event_id,
            rule_name="review",
            agent_name="reviewer",
            resource_key=resource,
            repository_id=repository_id,
            trigger_source=source,
            prompt="测试仓库统计",
            max_attempts=1,
        ) is not None
        with store.connect() as connection:
            connection.execute("UPDATE agent_runs SET status = ? WHERE run_id = ?", (status, run_id))

    assert store.dashboard_stats("repo_%") == {
        "runs": {"running": 1, "completed": 1, "queued": 1, "failed": 1, "preparing": 1},
        "events": {"pending": 1},
        "change_requests": {"total": 1, "opened": 1},
    }
    assert store.dashboard_stats("repo_ab") == {
        "runs": {"running": 1, "queued": 1},
        "events": {"completed": 1},
        "change_requests": {"total": 1, "closed": 1},
    }
    assert store.dashboard_stats("missing") == {
        "runs": {}, "events": {}, "change_requests": {"total": 0},
    }
    assert sum(store.dashboard_stats()["runs"].values()) == len(records)
    assert store.dashboard_stats()["change_requests"] == {"total": 2, "opened": 1, "closed": 1}
    assert store.dashboard_stats("") == store.dashboard_stats()


def test_terminal_target_event_is_lightweight_retained_and_pruned_without_losing_run(
    tmp_path,
    snapshot_factory,
) -> None:
    """目标事件终态先保留再按期限清理，关联运行始终保留完整摘要。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    old = snapshot_factory(
        target_head_sha="a" * 40,
        raw={"large-provider-value": "不应写入临时事件"},
    )
    current = snapshot_factory(
        target_head_sha="b" * 40,
        raw={"large-provider-value": "不应写入临时事件"},
    )
    event = detect_target_branch_event(
        old,
        current,
        batch_id="scan-one",
        occurred_at=current.updated_at,
    )[0]
    store.save_snapshot_and_events(current, [event])

    with store.connect() as connection:
        payload = connection.execute(
            "SELECT payload FROM event_inbox WHERE event_id = ?",
            (event.id,),
        ).fetchone()["payload"]
    assert "large-provider-value" not in payload

    reservation = store.begin_agent_run(
        proposed_run_id="target-run",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="target-run-key",
        event_id=event.id,
        rule_name="target-review",
        agent_name="reviewer",
        resource_key=event.resource_key,
        prompt="目标分支变化审核",
        max_attempts=2,
    )
    assert reservation is not None
    store.finish_agent_run(
        AgentResult(
            run_id="target-run",
            root_run_id="target-run",
            agent_name="reviewer",
            status="completed",
        )
    )
    store.finish_event(event.id)

    assert store.finalize_terminal_target_event_context(event.id) is True
    retained = store.list_events(None)
    assert len(retained) == 1
    assert retained[0]["event_id"] == event.id
    assert retained[0]["status"] == "completed"
    detail = store.get_run("target-run")
    assert detail is not None
    assert detail["repository_id"] == current.repository_id
    assert detail["change_request_number"] == current.number
    assert detail["change_request_title"] == current.title
    assert detail["change_request_url"] == current.web_url

    with store.connect() as connection:
        connection.execute(
            "UPDATE event_inbox SET updated_at = ? WHERE event_id = ?",
            (1.0, event.id),
        )
    assert store.prune_events(older_than=2, unmatched_older_than=2, max_events=10000, max_attempts=2) == 1
    assert store.list_events(None) == []

    detail_after_prune = store.get_run("target-run")
    assert detail_after_prune is not None
    assert detail_after_prune["repository_id"] == current.repository_id
    assert detail_after_prune["change_request_number"] == current.number


def test_target_event_retention_prune_only_removes_terminal_statuses(
    tmp_path,
    snapshot_factory,
) -> None:
    """过期清理覆盖全部终态，同时保护仍在处理链路中的目标事件。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    old = snapshot_factory(target_head_sha="a" * 40)
    current = snapshot_factory(target_head_sha="b" * 40)
    active_events = []
    terminal_events = []
    statuses = (
        "pending",
        "processing",
        "triggered",
        "completed",
        "unmatched",
        "failed",
        "cancelled",
    )
    for index, status in enumerate(statuses, start=1):
        event = detect_target_branch_event(
            old,
            current,
            batch_id=f"active-{index}",
            occurred_at=current.updated_at,
        )[0]
        store.save_snapshot_and_events(current, [event])
        with store.connect() as connection:
            connection.execute(
                """
                UPDATE event_inbox
                SET status = ?, attempts = ?, updated_at = ?
                WHERE event_id = ?
                """,
                (status, 2 if status == "failed" else 0, 1.0, event.id),
            )
        if status in {"pending", "processing", "triggered"}:
            active_events.append(event)
        else:
            terminal_events.append(event)

    retryable_failed_event = detect_target_branch_event(
        old,
        current,
        batch_id="retryable-failed",
        occurred_at=current.updated_at,
    )[0]
    store.save_snapshot_and_events(current, [retryable_failed_event])
    with store.connect() as connection:
        connection.execute(
            """
            UPDATE event_inbox
            SET status = 'failed', attempts = 1, updated_at = ?
            WHERE event_id = ?
            """,
            (1.0, retryable_failed_event.id),
        )
    active_events.append(retryable_failed_event)

    assert (
        store.prune_events(older_than=2, unmatched_older_than=2, max_events=10000, max_attempts=2)
        == len(terminal_events)
    )
    assert {record["event_id"] for record in store.list_events(None)} == {
        event.id for event in active_events
    }


def test_connection_context_closes_on_success_and_failure(tmp_path) -> None:
    """状态存储连接在正常返回和异常回滚后都必须立即关闭。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()

    with store.connect() as successful_connection:
        successful_connection.execute("SELECT 1").fetchone()
    with pytest.raises(sqlite3.ProgrammingError):
        successful_connection.execute("SELECT 1")

    with pytest.raises(RuntimeError):
        with store.connect() as failed_connection:
            failed_connection.execute("SELECT 1").fetchone()
            raise RuntimeError("模拟事务失败")
    with pytest.raises(sqlite3.ProgrammingError):
        failed_connection.execute("SELECT 1")


def test_agent_queue_timing_across_handoff_retry_and_cancel(tmp_path, monkeypatch) -> None:
    """热更新延续同一段排队，准备后不再累加；重试和排队取消各自计时。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    now = 100
    monkeypatch.setattr("teamwork_review_agents.state.time.time", lambda: now)

    def reserve():
        """用同一个幂等键移交和重试。"""

        return store.begin_agent_run(
            proposed_run_id="run", root_run_id=None, parent_run_id=None, idempotency_key="key",
            event_id=None, rule_name=None, agent_name="reviewer", resource_key="demo",
            prompt="", max_attempts=2,
        )

    assert reserve().attempts == 1
    assert store.list_runs()[0]["queue_started_at"] == 100
    assert store.defer_queued_run("run")
    now = 109
    assert reserve().attempts == 1
    assert store.mark_agent_run_preparing("run")
    now = 122
    assert store.mark_agent_run_running("run")
    store.finish_agent_run(AgentResult(run_id="run", root_run_id="run", agent_name="reviewer", status="failed"))
    run = store.list_runs()[0]
    assert (run["started_at"], run["queue_only_seconds"], run["queue_started_at"]) == (100, 9, None)

    now = 130
    assert reserve().attempts == 2
    now = 134
    assert store.request_cancel_run("run") == ["run"]
    run = store.list_runs()[0]
    assert (run["started_at"], run["queue_only_seconds"], run["queue_started_at"], run["finished_at"]) == (130, 0, 130, 134)


def test_agent_run_capacity_combines_global_and_per_agent_limits(tmp_path) -> None:
    """根任务使用全局额度，同名根任务与 sub-agent 共用 Agent 额度。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()

    def reserve(run_id: str, agent_name: str, parent_run_id: str | None = None) -> None:
        reservation = store.begin_agent_run(
            proposed_run_id=run_id,
            root_run_id="root-one" if parent_run_id else None,
            parent_run_id=parent_run_id,
            idempotency_key=f"key-{run_id}",
            event_id=None,
            rule_name=None,
            agent_name=agent_name,
            resource_key=f"resource-{run_id}",
            prompt="",
            max_attempts=1,
        )
        assert reservation is not None

    reserve("root-one", "reviewer")
    reserve("root-two", "writer")
    reserve("root-three", "publisher")
    reserve("child-one", "security", parent_run_id="root-one")
    reserve("child-two", "security", parent_run_id="root-one")

    assert store.try_acquire_agent_run_capacity(
        "root-one",
        global_limit=1,
        runtime_limit=5,
        agent_limit=None,
        acquire_global=True,
    ) == (True, None)
    assert store.try_acquire_agent_run_capacity(
        "root-two",
        global_limit=1,
        runtime_limit=5,
        agent_limit=None,
        acquire_global=True,
    ) == (False, "global_concurrency")
    assert store.try_acquire_agent_run_capacity(
        "root-three",
        global_limit=5,
        runtime_limit=1,
        agent_limit=None,
        acquire_global=True,
    ) == (False, "runtime_concurrency")

    assert store.try_acquire_agent_run_capacity(
        "child-one",
        global_limit=1,
        runtime_limit=1,
        agent_limit=1,
        acquire_global=False,
    ) == (True, None)
    assert store.try_acquire_agent_run_capacity(
        "child-two",
        global_limit=1,
        runtime_limit=1,
        agent_limit=1,
        acquire_global=False,
    ) == (False, "agent_concurrency")

    queued = {item["run_id"]: item for item in store.list_runs()}
    assert queued["root-two"]["queue_reason"] == "global_concurrency"
    assert queued["root-three"]["queue_reason"] == "runtime_concurrency"
    assert queued["child-two"]["queue_reason"] == "agent_concurrency"

    store.finish_agent_run(
        AgentResult(
            run_id="root-one",
            root_run_id="root-one",
            agent_name="reviewer",
            status="completed",
        )
    )
    assert store.try_acquire_agent_run_capacity(
        "root-two",
        global_limit=1,
        runtime_limit=5,
        agent_limit=None,
        acquire_global=True,
    ) == (True, None)


def test_snapshot_and_events_are_idempotent(tmp_path, snapshot_factory) -> None:
    store = StateStore(tmp_path / "state.db")
    store.initialize()
    old = snapshot_factory()
    new = snapshot_factory(head_sha="b" * 40)
    store.save_snapshot_and_events(old, [])
    events = detect_events(old, new)
    assert store.save_snapshot_and_events(new, events) == 2
    assert store.save_snapshot_and_events(new, events) == 0
    assert len(store.pending_events()) == 2
    assert store.load_snapshot(new.key) == new


def test_lists_snapshot_stats_and_enqueues_discovered_event(
    tmp_path,
    snapshot_factory,
) -> None:
    """快照应独立展示，管理员补发事件不能改写快照且必须幂等。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    snapshot = snapshot_factory(repository_id="demo", number=9)
    store.save_snapshot_and_events(snapshot, [])

    items = store.list_snapshots()
    assert len(items) == 1
    assert items[0]["number"] == 9
    assert items[0]["discovered_event_emitted"] is False
    assert store.dashboard_stats()["change_requests"] == {"total": 1, "opened": 1}

    event = detect_events(None, snapshot, emit_initial=True)[0]
    assert store.enqueue_events([event]) == 1
    assert store.enqueue_events([event]) == 0
    assert store.has_event_type("demo", 9, "change_request.discovered")
    assert store.load_snapshot(snapshot.key) == snapshot
    assert store.list_snapshots()[0]["discovered_event_emitted"] is True


def test_latest_activity_reference_and_manual_events_are_independent(
    tmp_path,
    snapshot_factory,
) -> None:
    """最新活动只作参考，同一活动可多次生成不同的手动事件。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    snapshot = snapshot_factory(repository_id="demo", number=9, state="merged")
    activity = ChangeRequestActivity(
        id="timeline-merged",
        type="merged",
        occurred_at="2026-08-17T08:00:00Z",
    )
    store.save_snapshot_and_events(
        snapshot,
        [],
        activity_cursor={
            "page": 3,
            "item_id": activity.id,
            "latest_activity_checked": True,
            "latest_activity": activity.model_dump(mode="json"),
        },
    )

    assert store.pending_events() == []
    latest = store.list_snapshots()[0]["latest_event"]
    assert latest["event_type"] == "change_request.merged"
    assert latest["provider_event_id"] == activity.id

    first = create_manual_activity_event(snapshot, activity)
    second = create_manual_activity_event(snapshot, activity)
    assert first.id != second.id
    assert first.batch_id != second.batch_id
    assert store.enqueue_events([first, second]) == 2
    assert len(store.pending_events()) == 2
    records = store.list_events()
    assert {item["origin"] for item in records} == {"manual"}
    assert {item["source_activity_id"] for item in records} == {activity.id}
    assert {item["source_activity_type"] for item in records} == {"merged"}


def test_manual_event_replay_preserves_source_context(
    tmp_path,
    snapshot_factory,
) -> None:
    """历史事件重放应复制原始上下文，并使用独立事件 ID 记录来源。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    snapshot = snapshot_factory(repository_id="demo", number=10)
    source = detect_events(None, snapshot, emit_initial=True)[0]
    assert store.enqueue_events([source]) == 1

    stored_source = store.load_event(source.id)
    assert stored_source is not None
    newer_snapshot = snapshot_factory(
        repository_id="demo",
        number=10,
        head_sha="newer-head",
        updated_at="2026-08-18T11:00:00Z",
    )
    store.save_snapshot_and_events(newer_snapshot, [])
    assert store.source_generation("demo", 10) == stored_source.source_generation + 1
    replay = create_manual_replay_event(stored_source)
    assert replay.id != stored_source.id
    assert replay.batch_id != stored_source.batch_id
    assert replay.type == stored_source.type
    assert replay.old == stored_source.old
    assert replay.new == stored_source.new
    assert replay.current_snapshot == stored_source.current_snapshot
    assert replay.source_generation == stored_source.source_generation
    assert replay.source_event_id == stored_source.id
    assert replay.source_event_occurred_at == stored_source.occurred_at
    assert replay.origin == "manual"

    assert store.enqueue_events([replay]) == 1
    stored_replay = store.load_event(replay.id)
    assert stored_replay is not None
    assert stored_replay.source_event_id == stored_source.id
    assert stored_replay.source_generation == stored_source.source_generation
    records = store.list_events(None, repository_id="demo", number=10)
    replay_record = next(item for item in records if item["event_id"] == replay.id)
    assert replay_record["source_event_id"] == stored_source.id
    assert replay_record["source_event_occurred_at"] == stored_replay.model_dump(
        mode="json"
    )["source_event_occurred_at"]


def test_overview_lists_filter_sort_and_apply_optional_limits(
    tmp_path,
    snapshot_factory,
) -> None:
    """概览查询应先过滤，再按业务时间倒序并支持全部记录。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    newest = snapshot_factory(
        repository_id="first",
        number=1,
        state="opened",
        updated_at="2026-08-18T10:00:00Z",
    )
    older = snapshot_factory(
        repository_id="second",
        number=2,
        state="closed",
        updated_at="2026-08-18T09:00:00Z",
    )
    newest_event = detect_events(None, newest, emit_initial=True)[0]
    older_event = detect_events(None, older, emit_initial=True)[0]

    # 故意让业务时间较旧的记录后入库，验证排序不依赖扫描或入库时间。
    store.save_snapshot_and_events(newest, [newest_event])
    store.save_snapshot_and_events(older, [older_event])
    assert store.claim_event(older_event.id, 2)
    store.record_event_dispatches([older_event.id], [])

    assert [item["snapshot_key"] for item in store.list_snapshots(None)] == [
        newest.key,
        older.key,
    ]
    assert [item["snapshot_key"] for item in store.list_snapshots(1)] == [
        newest.key,
    ]
    assert [
        item["snapshot_key"] for item in store.list_snapshots(1, offset=1)
    ] == [older.key]
    assert store.count_snapshots() == 2
    assert store.count_snapshots(repository_id="second", status="closed") == 1
    assert store.count_snapshots(status=["opened", "closed"]) == 2
    assert [
        item["snapshot_key"]
        for item in store.list_snapshots(None, repository_id="second")
    ] == [older.key]
    assert [
        item["snapshot_key"]
        for item in store.list_snapshots(None, status="opened")
    ] == [newest.key]
    assert [
        item["snapshot_key"]
        for item in store.list_snapshots(None, status=["opened", "closed"])
    ] == [newest.key, older.key]
    assert [
        item["snapshot_key"]
        for item in store.list_snapshots(None, number=2)
    ] == [older.key]

    assert [item["event_id"] for item in store.list_events(None)] == [
        newest_event.id,
        older_event.id,
    ]
    assert store.list_events(1)[0]["event_id"] == newest_event.id
    assert store.list_events(1, offset=1)[0]["event_id"] == older_event.id
    assert store.count_events() == 2
    assert store.count_events(repository_id="second", status="unmatched") == 1
    assert store.count_events(status=["pending", "unmatched"]) == 2
    assert store.list_events(None, repository_id="second")[0]["event_id"] == older_event.id
    assert store.list_events(None, number=2)[0]["event_id"] == older_event.id
    assert store.list_events(None, status="unmatched")[0]["event_id"] == older_event.id
    assert store.list_events(None, status="pending")[0]["event_id"] == newest_event.id
    assert [
        item["event_id"]
        for item in store.list_events(None, status=["pending", "unmatched"])
    ] == [newest_event.id, older_event.id]
    assert store.list_events(None)[0]["occurred_at"].startswith("2026-08-18T10:00:00")

    detail = store.get_change_request_detail("second", 2)
    assert detail is not None
    assert detail["snapshot_key"] == older.key
    assert [item["event_id"] for item in detail["events"]] == [older_event.id]
    assert store.get_change_request_detail("second", 999) is None


def test_overview_lists_support_configurable_sorting(
    tmp_path,
    snapshot_factory,
) -> None:
    """概览排序应覆盖完整结果集，并把缺失时间稳定放在末尾。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    first = snapshot_factory(
        repository_id="first",
        number=20,
        updated_at="2026-08-18T10:00:00Z",
    )
    second = snapshot_factory(
        repository_id="first",
        number=10,
        updated_at="2026-08-18T09:00:00Z",
    )
    third = snapshot_factory(
        repository_id="second",
        number=30,
        updated_at="2026-08-18T08:00:00Z",
    )
    first_event = detect_events(None, first, emit_initial=True)[0]
    second_event = detect_events(None, second, emit_initial=True)[0]
    third_event = detect_events(None, third, emit_initial=True)[0]
    store.save_snapshot_and_events(
        first,
        [first_event],
        activity_cursor={
            "latest_activity_checked": True,
            "latest_activity": {
                "id": "first-activity",
                "type": "committed",
                "occurred_at": "2026-08-18T08:30:00Z",
            },
        },
    )
    store.save_snapshot_and_events(
        second,
        [second_event],
        activity_cursor={
            "latest_activity_checked": True,
            "latest_activity": {
                "id": "second-activity",
                "type": "committed",
                "occurred_at": "2026-08-18T10:30:00Z",
            },
        },
    )
    store.save_snapshot_and_events(third, [third_event])
    with store.connect() as connection:
        connection.executemany(
            "UPDATE snapshots SET updated_at = ? WHERE snapshot_key = ?",
            [(100.0, first.key), (300.0, second.key), (200.0, third.key)],
        )

    def snapshot_keys(**kwargs) -> list[str]:
        """按指定顺序返回快照键。"""

        return [
            item["snapshot_key"] for item in store.list_snapshots(None, **kwargs)
        ]

    assert snapshot_keys() == [first.key, second.key, third.key]
    assert snapshot_keys(sort_by="number", sort_direction="asc") == [
        second.key,
        first.key,
        third.key,
    ]
    assert snapshot_keys(sort_by="number", sort_direction="desc") == [
        third.key,
        first.key,
        second.key,
    ]
    assert snapshot_keys(sort_by="scanned_at", sort_direction="asc") == [
        first.key,
        third.key,
        second.key,
    ]
    assert snapshot_keys(sort_by="latest_event_at", sort_direction="desc") == [
        second.key,
        first.key,
        third.key,
    ]
    assert snapshot_keys(sort_by="latest_event_at", sort_direction="asc") == [
        first.key,
        second.key,
        third.key,
    ]
    assert store.list_snapshots(
        1,
        offset=1,
        sort_by="number",
        sort_direction="desc",
    )[0]["snapshot_key"] == first.key

    def event_ids(**kwargs) -> list[str]:
        """按指定顺序返回事件 ID。"""

        return [item["event_id"] for item in store.list_events(None, **kwargs)]

    assert event_ids(sort_by="number", sort_direction="asc") == [
        second_event.id,
        first_event.id,
        third_event.id,
    ]
    assert event_ids(sort_by="number", sort_direction="desc") == [
        third_event.id,
        first_event.id,
        second_event.id,
    ]
    assert event_ids(sort_by="occurred_at", sort_direction="asc") == [
        third_event.id,
        second_event.id,
        first_event.id,
    ]
    assert store.list_events(
        1,
        offset=1,
        sort_by="number",
        sort_direction="desc",
    )[0]["event_id"] == first_event.id

    with pytest.raises(ValueError, match="MR/PR 排序字段"):
        store.list_snapshots(sort_by="unknown")
    with pytest.raises(ValueError, match="事件排序字段"):
        store.list_events(sort_by="unknown")
    with pytest.raises(ValueError, match="排序方向"):
        store.list_events(sort_direction="sideways")


def test_event_page_upgrade_and_stable_order(tmp_path) -> None:
    """旧事件补索引后仍按绝对时间、仓库和编号稳定翻页，空时间始终排最后。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    with store.connect() as connection:
        # 模拟索引上线前同一时刻写入的事件，最后一条缺少历史时间。
        connection.execute("DROP INDEX idx_event_inbox_timeline")
        connection.execute("DROP INDEX idx_event_inbox_status_repository")
        connection.executemany(
            """INSERT INTO event_inbox
               (event_id, event_type, repository_id, number, payload, created_at, updated_at)
               VALUES (?, 'change_request.updated', ?, ?, json_object('occurred_at', ?), ?, 1)""",
            [
                ("a", "demo", 2, "2026-08-01T08:00:00Z", 1),
                ("b", "demo", 2, "2026-08-01T16:00:00+08:00", 1),
                ("c", "demo", 2, "2026-08-01T08:00:00Z", 2),
                ("d", "demo", 3, "2026-08-01T08:00:00Z", 1),
                ("e", "other", 4, "2026-08-01T08:00:00Z", 1),
                ("f", "demo", 1, "2026-08-01T09:00:00Z", 1),
                ("g", "demo", 5, None, 1),
            ],
        )
    store.initialize()
    store.initialize()
    for direction, expected in [("desc", "fdcbaeg"), ("asc", "dcbaefg")]:
        ids = [
            row["event_id"]
            for offset in range(0, 8, 2)
            for row in store.list_events(2, offset=offset, sort_direction=direction)
        ]
        assert ids == list(expected)
    assert store.count_events(repository_id="demo", status=["pending", "failed"]) == 6
    assert store.count_events(number=2, status=["pending", "failed"]) == 3
    assert [row["event_id"] for row in store.list_events(2, number=2, status="pending")] == ["c", "b"]
    assert store.list_events(1, offset=6, repository_id="demo") == []


def test_event_page_filters_before_aggregating_dispatch_and_ci(tmp_path, snapshot_factory) -> None:
    """跨页只汇总本页的调度记录、最新 CI，过滤和排序先于分页。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    for number in (1, 2, 3, 4):
        snapshot = snapshot_factory(number=number)
        event = detect_events(None, snapshot, emit_initial=True)[0]
        store.save_snapshot_and_events(snapshot, [event])
        # 3 号不匹配，其他事件都有不同数量的待执行任务。
        store.record_event_dispatches(
            [event.id],
            [] if number == 3 else [
                (event.id, f"key-{number}-{i}", "review", "reviewer") for i in range(number)
            ],
        )
        for attempt in (1, 2):
            run_id = f"ci-{number}-{attempt}"
            store.begin_preflight_run(
                proposed_run_id=run_id, idempotency_key=run_id, event_id=event.id,
                repository_id=snapshot.repository_id, number=number, head_sha=snapshot.head_sha,
                config_revision="test", max_attempts=1,
            )
    filters = {"repository_id": snapshot.repository_id, "status": ["pending", "triggered"]}
    assert store.count_events(**filters) == 3
    page = store.list_events(1, offset=1, sort_by="number", **filters)
    assert len(page) == 1
    assert page[0]["number"] == 2
    assert page[0]["trigger_count"] == page[0]["agent_queued_count"] == 2
    assert page[0]["preflight_run_id"] == "ci-2-2"
    assert page == store.list_events(None, event_id=page[0]["event_id"])


def test_event_claim_respects_attempt_limit(tmp_path, snapshot_factory) -> None:
    store = StateStore(tmp_path / "state.db")
    store.initialize()
    event = detect_events(None, snapshot_factory(), emit_initial=True)[0]
    store.save_snapshot_and_events(event.new, [event])
    assert store.claim_event(event.id, 2)
    store.finish_event(event.id, error="第一次失败")
    assert store.claim_event(event.id, 2)
    store.finish_event(event.id, error="第二次失败")
    assert not store.claim_event(event.id, 2)


def test_settle_pending_events_as_unmatched_does_not_override_claimed_event(
    tmp_path,
    snapshot_factory,
) -> None:
    """提前收敛只能完成仍待处理的事件，不能覆盖已经领取的事件。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    opened = snapshot_factory()
    closed = snapshot_factory(
        state="closed",
        updated_at="2026-08-17T08:05:00Z",
    )
    events = detect_events(opened, closed)
    by_type = {event.type: event for event in events}
    store.save_snapshot_and_events(closed, events)
    store.set_event_queue_reason(
        (event.id for event in events),
        "change_request_order",
    )
    assert store.claim_event(by_type["change_request.closed"].id, 1)

    settled = store.settle_pending_events_as_unmatched(
        event.id for event in events
    )

    assert settled == (by_type["change_request.updated"].id,)
    records = {item["event_type"]: item for item in store.list_events(None)}
    assert records["change_request.closed"]["status"] == "processing"
    assert records["change_request.updated"]["status"] == "unmatched"
    assert records["change_request.updated"]["queue_reason"] is None


def test_settle_events_as_unmatched_records_dedup_reason_for_retryable_event(
    tmp_path,
    snapshot_factory,
) -> None:
    """扫描去重收敛可重试失败事件时，应保留未触发原因且不建立调度。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    old = snapshot_factory()
    current = snapshot_factory(
        state="closed",
        updated_at="2026-08-17T08:05:00Z",
    )
    event = next(
        item
        for item in detect_events(old, current, batch_id="scan-dedup")
        if item.type == "change_request.updated"
    )
    store.save_snapshot_and_events(current, [event])
    assert store.claim_event(event.id, max_attempts=2)
    store.finish_event(event.id, error="临时失败")

    settled = store.settle_events_as_unmatched(
        [event.id],
        max_attempts=2,
        reason="scan_deduplicated",
    )

    assert settled == (event.id,)
    record = store.list_events(None, event_id=event.id)[0]
    assert record["status"] == "unmatched"
    assert record["unmatched_reason"] == "scan_deduplicated"
    assert record["trigger_count"] == 0


def test_service_shutdown_release_does_not_consume_event_attempt(
    tmp_path,
    snapshot_factory,
) -> None:
    """服务停止退回事件时应抵消领取次数，并允许按原次数再次领取。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    event = detect_events(None, snapshot_factory(), emit_initial=True)[0]
    store.save_snapshot_and_events(event.new, [event])
    assert store.claim_event(event.id, 1)
    store.record_event_dispatches(
        [event.id],
        [(event.id, "shutdown-event", "review", "reviewer")],
    )

    assert store.release_event_after_service_shutdown(event.id)
    record = store.list_events(None)[0]
    assert record["status"] == "pending"
    assert record["attempts"] == 0
    assert store.claim_event(event.id, 1)


def test_explicit_cancelled_event_status_is_terminal(
    tmp_path,
    snapshot_factory,
) -> None:
    """带错误说明的管理员取消事件也必须保留 cancelled 终态。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    event = detect_events(None, snapshot_factory(), emit_initial=True)[0]
    store.save_snapshot_and_events(event.new, [event])
    assert store.claim_event(event.id, 2)

    store.finish_event(event.id, status="cancelled", error="管理员取消")

    record = store.list_events(None)[0]
    assert record["status"] == "cancelled"
    assert record["error"] == "管理员取消"
    assert store.pending_events() == []


def test_resource_lock_is_reentrant_and_exclusive(tmp_path) -> None:
    store = StateStore(tmp_path / "state.db")
    store.initialize()
    keys = ["workspace:/tmp/demo", "change_request:demo:7"]
    assert store.acquire_locks(keys, "root-a", 60)
    assert store.acquire_locks(keys, "root-a", 60)
    assert not store.acquire_locks(keys, "root-b", 60)
    store.release_locks(keys, "root-a")
    assert not store.acquire_locks(keys, "root-b", 60)
    store.release_locks(keys, "root-a")
    assert store.acquire_locks(keys, "root-b", 60)


def test_recovery_requeues_processing_event(tmp_path, snapshot_factory) -> None:
    store = StateStore(tmp_path / "state.db")
    store.initialize()
    event = detect_events(None, snapshot_factory(), emit_initial=True)[0]
    store.save_snapshot_and_events(event.new, [event])
    assert store.claim_event(event.id, 2)
    store.recover_interrupted_work()
    assert [item.id for item in store.pending_events()] == [event.id]


def test_recovery_requeues_triggered_event_and_fails_queued_agent(
    tmp_path,
    snapshot_factory,
) -> None:
    """异常退出后，已触发事件和排队 Agent 应恢复为可重试状态。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    event = detect_events(None, snapshot_factory(), emit_initial=True)[0]
    store.save_snapshot_and_events(event.new, [event])
    assert store.claim_event(event.id, 2)
    store.record_event_dispatches(
        [event.id],
        [(event.id, "recovery-key", "review", "reviewer")],
    )
    reservation = store.begin_agent_run(
        proposed_run_id="queued-before-recovery",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="recovery-key",
        event_id=event.id,
        rule_name="review",
        agent_name="reviewer",
        resource_key=event.resource_key,
        prompt="",
        max_attempts=2,
    )
    assert reservation is not None

    store.recover_interrupted_work()

    assert [item.id for item in store.pending_events()] == [event.id]
    assert store.agent_run_status("recovery-key") == "failed"


def test_event_dispatch_and_agent_progress_are_tracked_separately(
    tmp_path,
    snapshot_factory,
) -> None:
    """未匹配事件应立即标记未触发，匹配事件独立聚合 Agent 进度。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    old = snapshot_factory()
    new = snapshot_factory(state="closed", updated_at="2026-08-17T08:05:00Z")
    events = detect_events(old, new)
    closed = next(item for item in events if item.type == "change_request.closed")
    updated = next(item for item in events if item.type == "change_request.updated")
    store.save_snapshot_and_events(new, events)
    assert store.claim_event(closed.id, 2)
    assert store.claim_event(updated.id, 2)

    store.record_event_dispatches(
        [closed.id, updated.id],
        [(closed.id, "dispatch-key", "close-review", "reviewer")],
    )
    records = {item["event_type"]: item for item in store.list_events()}
    assert records["change_request.updated"]["status"] == "unmatched"
    assert records["change_request.updated"]["trigger_count"] == 0
    assert records["change_request.closed"]["status"] == "triggered"
    assert records["change_request.closed"]["trigger_count"] == 1
    assert records["change_request.closed"]["agent_queued_count"] == 1

    reservation = store.begin_agent_run(
        proposed_run_id="run-close-review",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="dispatch-key",
        event_id=closed.id,
        rule_name="close-review",
        agent_name="reviewer",
        resource_key=closed.resource_key,
        prompt="",
        max_attempts=1,
    )
    assert reservation is not None
    assert store.agent_run_status("dispatch-key") == "queued"
    assert store.mark_agent_run_preparing(reservation.run_id)
    records = {item["event_type"]: item for item in store.list_events()}
    assert records["change_request.closed"]["agent_preparing_count"] == 1
    store.mark_agent_run_running(reservation.run_id)
    records = {item["event_type"]: item for item in store.list_events()}
    assert records["change_request.closed"]["agent_running_count"] == 1

    child = store.begin_agent_run(
        proposed_run_id="run-security-review",
        root_run_id=reservation.root_run_id,
        parent_run_id=reservation.run_id,
        idempotency_key="security-dispatch-key",
        event_id=closed.id,
        rule_name="close-review",
        agent_name="security-reviewer",
        resource_key=closed.resource_key,
        prompt="",
        max_attempts=1,
    )
    assert child is not None
    store.mark_agent_run_running(child.run_id)

    grandchild = store.begin_agent_run(
        proposed_run_id="run-license-review",
        root_run_id=reservation.root_run_id,
        parent_run_id=child.run_id,
        idempotency_key="license-dispatch-key",
        event_id=closed.id,
        rule_name="close-review",
        agent_name="license-reviewer",
        resource_key=closed.resource_key,
        prompt="",
        max_attempts=1,
    )
    assert grandchild is not None
    store.mark_agent_run_running(grandchild.run_id)
    records = {item["event_type"]: item for item in store.list_events()}
    assert records["change_request.closed"]["trigger_count"] == 1
    assert records["change_request.closed"]["sub_agent_count"] == 2
    assert records["change_request.closed"]["agent_running_count"] == 3

    store.finish_agent_run(
        AgentResult(
            run_id=grandchild.run_id,
            root_run_id=grandchild.root_run_id,
            agent_name="license-reviewer",
            status="completed",
        )
    )

    store.finish_agent_run(
        AgentResult(
            run_id=child.run_id,
            root_run_id=child.root_run_id,
            agent_name="security-reviewer",
            status="completed",
        )
    )

    store.finish_agent_run(
        AgentResult(
            run_id=reservation.run_id,
            root_run_id=reservation.root_run_id,
            agent_name="reviewer",
            status="completed",
        )
    )
    store.finish_event(closed.id)
    records = {item["event_type"]: item for item in store.list_events()}
    assert records["change_request.closed"]["status"] == "completed"
    assert records["change_request.closed"]["agent_completed_count"] == 3
    summary = store.list_runs()[0]
    detail = store.get_run(reservation.run_id)
    assert summary["repository_id"] == new.repository_id
    assert summary["change_request_number"] == new.number
    assert summary["change_request_title"] == new.title
    assert summary["change_request_url"] == new.web_url
    filtered_runs = store.list_runs(
        statuses=("completed",),
        repository_id=new.repository_id,
        number=new.number,
    )
    assert {item["run_id"] for item in filtered_runs} == {
        reservation.run_id,
        child.run_id,
        grandchild.run_id,
    }
    assert store.list_runs(statuses=()) == []
    assert len(store.list_runs(limit=None)) == 3
    assert detail is not None
    assert detail["change_request_title"] == new.title
    event_detail = store.get_event_detail(closed.id)
    assert event_detail is not None
    assert len(event_detail["dispatches"]) == 1
    # 根任务、直接运行的子任务及列表使用相同的准入时间。
    waits = {row["run_id"]: row["queue_only_seconds"] for row in filtered_runs}
    for row in event_detail["dispatches"] + event_detail["agent_runs"]:
        assert row["queue_started_at"] is None
        assert row["queue_only_seconds"] == waits[row["run_id"]] >= 0
    assert {
        run["run_id"]: run["parent_run_id"]
        for run in event_detail["agent_runs"]
    } == {
        reservation.run_id: None,
        child.run_id: reservation.run_id,
        grandchild.run_id: child.run_id,
    }


def test_agent_run_exposes_workspace_cleanup_status(tmp_path) -> None:
    """运行列表与详情都应返回实际工作区和清理原因。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    reservation = store.begin_agent_run(
        proposed_run_id="run-workspace",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="workspace-key",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:7",
        prompt="",
        max_attempts=1,
    )
    assert reservation is not None
    store.update_agent_run_workspace(
        reservation.run_id,
        path="/tmp/worktrees/run-workspace",
        status="retained",
        reason="工作区存在未提交文件",
    )

    summary = store.list_runs()[0]
    detail = store.get_run(reservation.run_id)
    assert summary["workspace_status"] == "retained"
    assert summary["workspace_path"] == "/tmp/worktrees/run-workspace"
    assert detail is not None
    assert detail["workspace_reason"] == "工作区存在未提交文件"


def test_cancel_request_persists_and_cascades_to_descendants(tmp_path) -> None:
    """取消根运行时，排队后代应立即取消，执行中运行应收到持久化请求。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    root = store.begin_agent_run(
        proposed_run_id="run-root",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="cancel-root",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:7",
        prompt="",
        max_attempts=1,
    )
    child = store.begin_agent_run(
        proposed_run_id="run-child",
        root_run_id="run-root",
        parent_run_id="run-root",
        idempotency_key="cancel-child",
        event_id=None,
        rule_name=None,
        agent_name="helper",
        resource_key="github:demo:7",
        prompt="",
        max_attempts=1,
    )
    assert root is not None
    assert child is not None
    assert store.mark_agent_run_running(root.run_id)

    cancelled = store.request_cancel_run(root.run_id)

    assert set(cancelled or []) == {root.run_id, child.run_id}
    assert store.agent_run_cancel_requested(root.run_id)
    assert store.agent_run_cancel_requested(child.run_id)
    assert store.get_run(root.run_id)["status"] == "running"
    child_detail = store.get_run(child.run_id)
    assert child_detail["status"] == "cancelled"
    assert child_detail["finished_at"] is not None
    assert not store.mark_agent_run_running(child.run_id)


def test_cancel_request_marks_preparing_run_for_cooperative_stop(tmp_path) -> None:
    """准备工作区的运行应保留状态，并向 Git 工作线程发出取消请求。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    reservation = store.begin_agent_run(
        proposed_run_id="run-preparing",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="cancel-preparing",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:7",
        prompt="",
        max_attempts=1,
    )
    assert reservation is not None
    assert store.mark_agent_run_preparing(reservation.run_id)

    assert store.request_cancel_run(reservation.run_id) == [reservation.run_id]
    detail = store.get_run(reservation.run_id)
    assert detail is not None
    assert detail["status"] == "preparing"
    assert detail["cancel_requested"] == 1
    assert not store.mark_agent_run_running(reservation.run_id)


def test_service_shutdown_requests_cancel_for_every_active_run(tmp_path) -> None:
    """服务停止应覆盖全部活动根任务和 sub-agent，终态运行保持不变。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    queued = store.begin_agent_run(
        proposed_run_id="run-queued",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="shutdown-queued",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:8",
        prompt="",
        max_attempts=1,
    )
    running = store.begin_agent_run(
        proposed_run_id="run-running",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="shutdown-running",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:9",
        prompt="",
        max_attempts=1,
    )
    child = store.begin_agent_run(
        proposed_run_id="run-child",
        root_run_id="run-running",
        parent_run_id="run-running",
        idempotency_key="shutdown-child",
        event_id=None,
        rule_name=None,
        agent_name="helper",
        resource_key="github:demo:9",
        prompt="",
        max_attempts=1,
    )
    assert queued is not None
    assert running is not None
    assert child is not None
    assert store.mark_agent_run_running(running.run_id)
    assert store.mark_agent_run_preparing(child.run_id)

    cancelled = store.request_cancel_active_runs()

    assert set(cancelled) == {queued.run_id, running.run_id, child.run_id}
    assert store.get_run(queued.run_id)["status"] == "cancelled"
    assert store.get_run(running.run_id)["status"] == "running"
    assert store.get_run(child.run_id)["status"] == "preparing"
    assert all(store.agent_run_cancel_requested(run_id) for run_id in cancelled)
    assert all(
        store.agent_run_cancel_source(run_id)
        == CANCEL_SOURCE_SERVICE_SHUTDOWN
        for run_id in cancelled
    )
    assert store.request_cancel_active_runs() == []


def test_service_shutdown_cancelled_run_reuses_attempt_and_run_id(tmp_path) -> None:
    """服务中断的幂等运行应原位恢复，且不增加业务失败尝试次数。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    first = store.begin_agent_run(
        proposed_run_id="service-run",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="service-retry",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:10",
        prompt="首次执行",
        max_attempts=1,
    )
    assert first is not None
    assert store.request_cancel_run(
        first.run_id,
        source=CANCEL_SOURCE_SERVICE_SHUTDOWN,
    ) == [first.run_id]
    assert store.agent_run_cancel_source(first.run_id) == CANCEL_SOURCE_SERVICE_SHUTDOWN

    resumed = store.begin_agent_run(
        proposed_run_id="unused-new-id",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="service-retry",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:10",
        prompt="恢复执行",
        max_attempts=1,
    )

    assert resumed is not None
    assert resumed.run_id == first.run_id
    assert resumed.attempts == 1
    detail = store.get_run(first.run_id)
    assert detail is not None
    assert detail["status"] == "queued"
    assert detail["cancel_requested"] == 0
    assert detail["cancel_source"] is None


def test_agent_run_model_snapshot_is_persisted_and_updated_on_retry(tmp_path) -> None:
    """运行详情应固化模型快照，业务失败重试时更新为本次设置。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    first = store.begin_agent_run(
        proposed_run_id="model-run",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="model-retry",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:12",
        prompt="首次执行",
        max_attempts=2,
        model_snapshot={
            "execution_mode": "cli",
            "model": "gpt-first",
            "model_source": "runtime",
        },
    )
    assert first is not None
    first_detail = store.get_run(first.run_id)
    assert first_detail is not None
    assert first_detail["model_snapshot"]["model"] == "gpt-first"

    store.finish_agent_run(
        AgentResult(
            run_id=first.run_id,
            root_run_id=first.root_run_id,
            agent_name="reviewer",
            status="failed",
            error="首次失败",
        )
    )
    retried = store.begin_agent_run(
        proposed_run_id="unused-model-run",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="model-retry",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:12",
        prompt="重试执行",
        max_attempts=2,
        model_snapshot={
            "execution_mode": "model",
            "model": "gpt-second",
            "model_source": "agent",
        },
    )

    assert retried is not None
    assert retried.run_id == first.run_id
    retried_detail = store.get_run(first.run_id)
    assert retried_detail is not None
    assert retried_detail["model_snapshot"] == {
        "execution_mode": "model",
        "model": "gpt-second",
        "model_source": "agent",
    }


def test_initialize_adds_model_snapshot_to_existing_agent_runs(tmp_path) -> None:
    """旧数据库缺少模型快照列时，初始化应执行兼容补列。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    with store.connect() as connection:
        connection.execute("ALTER TABLE agent_runs DROP COLUMN model_snapshot")

    store.initialize()

    with store.connect() as connection:
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(agent_runs)").fetchall()
        }
    assert "model_snapshot" in columns


def test_manual_cancelled_run_is_not_automatically_reused(tmp_path) -> None:
    """管理员取消保持终态，不能由幂等重试自动恢复。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    first = store.begin_agent_run(
        proposed_run_id="manual-run",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="manual-cancel",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:11",
        prompt="",
        max_attempts=3,
    )
    assert first is not None
    assert store.request_cancel_run(first.run_id) == [first.run_id]
    assert store.agent_run_cancel_source(first.run_id) == CANCEL_SOURCE_ADMINISTRATOR

    assert store.begin_agent_run(
        proposed_run_id="manual-retry",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="manual-cancel",
        event_id=None,
        rule_name="review",
        agent_name="reviewer",
        resource_key="github:demo:11",
        prompt="",
        max_attempts=3,
    ) is None


def test_initialize_recovers_narrow_legacy_restart_failure(
    tmp_path,
    snapshot_factory,
) -> None:
    """新增取消来源字段时只恢复旧版重启形成的特征化失败记录。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    event = detect_events(None, snapshot_factory(), emit_initial=True)[0]
    store.save_snapshot_and_events(event.new, [event])
    assert store.claim_event(event.id, 3)
    store.record_event_dispatches(
        [event.id],
        [(event.id, "legacy-cancel", "review", "reviewer")],
    )
    run = store.begin_agent_run(
        proposed_run_id="legacy-run",
        root_run_id=None,
        parent_run_id=None,
        idempotency_key="legacy-cancel",
        event_id=event.id,
        rule_name="review",
        agent_name="reviewer",
        resource_key=event.resource_key,
        prompt="",
        max_attempts=3,
    )
    assert run is not None
    store.request_cancel_run(run.run_id)
    with store.connect() as connection:
        connection.execute(
            """
            UPDATE event_inbox
            SET status = 'failed', attempts = 3, error = ?
            WHERE event_id = ?
            """,
            (LEGACY_CANCELLED_RETRY_ERROR, event.id),
        )
        connection.execute("ALTER TABLE agent_runs DROP COLUMN cancel_source")

    store.initialize()

    record = store.list_events(None)[0]
    assert record["status"] == "pending"
    assert record["attempts"] == 0
    assert store.agent_run_cancel_source(run.run_id) == CANCEL_SOURCE_SERVICE_SHUTDOWN


def test_activity_cursor_is_saved_with_snapshot_and_events(
    tmp_path,
    snapshot_factory,
) -> None:
    """活动游标应与快照和事件一起保存，并可覆盖到下一位置。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    snapshot = snapshot_factory(provider="github-main", repository_id="demo")
    event = detect_events(None, snapshot, emit_initial=True)[0]

    store.save_snapshot_and_events(
        snapshot,
        [event],
        activity_cursor={"page": 2, "item_id": "timeline-20"},
    )
    assert store.load_activity_cursor("github-main", "demo", 7) == {
        "page": 2,
        "item_id": "timeline-20",
    }

    store.save_snapshot_and_events(
        snapshot,
        [event],
        activity_cursor={"page": 3, "item_id": "timeline-21"},
    )
    assert store.load_activity_cursor("github-main", "demo", 7) == {
        "page": 3,
        "item_id": "timeline-21",
    }
    assert len(store.pending_events()) == 1


def test_preflight_excerpt_upgrades_old_chunks_without_rewriting_them(tmp_path):
    """历史库只增补空计数列，旧块按需计算，新增块直接提供字符及换行计数。"""

    store = StateStore(tmp_path / "logs.db")
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            """CREATE TABLE preflight_logs (
                   id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, created_at REAL,
                   stream TEXT, event_type TEXT, payload TEXT
               )"""
        )
    store.initialize()
    store.create_manual_preflight_run(run_id="ci", repository_id="demo", config_revision="v1")
    with store.connect() as connection:
        connection.execute(
            """INSERT INTO preflight_logs (run_id, created_at, stream, event_type, payload)
               VALUES ('ci', 0, 'stdout', 'output', ?)""", ("开头\n中间\n",),
        )
    tail = "结尾😀\n最后一行"
    store.append_preflight_log("ci", stream="stdout", event_type="output", payload=tail)
    store.initialize()
    with store.connect() as connection:
        counts = connection.execute(
            "SELECT output_chars, output_newlines FROM preflight_logs WHERE run_id='ci' ORDER BY id"
        )
        assert [tuple(row) for row in counts] == [(None, None), (len(tail), 1)]
    with store.preflight_excerpt_windows("ci", head_chars=3, tail_chars=len(tail)) as (first, last):
        assert "".join(first.chunks) == "开头\n"
        assert last.first_line == 3 and last.skipped_chars == 3
        assert "".join(last.chunks) == tail


def test_preflight_runs_are_idempotent_per_head_and_config_revision(tmp_path) -> None:
    """同一 SHA 和配置版本只能产生一次终态 CI，配置变化应创建新运行。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    reservation = store.begin_preflight_run(
        proposed_run_id="preflight-1",
        idempotency_key="demo:7:sha-a:revision-a",
        event_id="event-1",
        repository_id="demo",
        number=7,
        head_sha="a" * 40,
        config_revision="revision-a",
        max_attempts=2,
    )
    assert reservation is not None
    assert reservation.attempts == 1
    assert store.begin_preflight_run(
        proposed_run_id="duplicate",
        idempotency_key="demo:7:sha-a:revision-a",
        event_id="event-1",
        repository_id="demo",
        number=7,
        head_sha="a" * 40,
        config_revision="revision-a",
        max_attempts=2,
    ) is None

    store.finish_preflight_run(
        PreflightResult(
            run_id=reservation.run_id,
            repository_id="demo",
            number=7,
            head_sha="a" * 40,
            status="success",
            output="4 tests passed",
        )
    )
    saved = store.load_preflight_result("demo:7:sha-a:revision-a")
    assert saved is not None
    assert saved.status == "success"
    assert saved.output == "4 tests passed"
    assert saved.status_published is False
    store.mark_preflight_status_published(saved.run_id)
    published = store.load_preflight_result("demo:7:sha-a:revision-a")
    assert published is not None
    assert published.status_published is True
    assert store.begin_preflight_run(
        proposed_run_id="after-success",
        idempotency_key="demo:7:sha-a:revision-a",
        event_id="event-1",
        repository_id="demo",
        number=7,
        head_sha="a" * 40,
        config_revision="revision-a",
        max_attempts=2,
    ) is None

    changed = store.begin_preflight_run(
        proposed_run_id="preflight-2",
        idempotency_key="demo:7:sha-a:revision-b",
        event_id="event-1",
        repository_id="demo",
        number=7,
        head_sha="a" * 40,
        config_revision="revision-b",
        max_attempts=2,
    )
    assert changed is not None
    assert changed.run_id == "preflight-2"


def test_manual_event_restarts_exhausted_preflight_with_new_run(
    tmp_path,
    snapshot_factory,
) -> None:
    """手动事件应换代已耗尽的异常运行，并保留旧记录与关联。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    snapshot = snapshot_factory(repository_id="demo", number=7)
    source = detect_events(None, snapshot, emit_initial=True)[0]
    replay = create_manual_replay_event(source)
    assert store.enqueue_events([source, replay]) == 2
    idempotency_key = "demo:7:sha-a:revision-a"

    first = store.begin_preflight_run(
        proposed_run_id="preflight-exhausted",
        idempotency_key=idempotency_key,
        event_id=source.id,
        repository_id="demo",
        number=7,
        head_sha=snapshot.head_sha,
        config_revision="revision-a",
        max_attempts=1,
    )
    assert first is not None
    store.finish_preflight_run(
        PreflightResult(
            run_id=first.run_id,
            repository_id="demo",
            number=7,
            head_sha=snapshot.head_sha,
            status="error",
            error="Git 操作失败",
        )
    )

    restarted = store.begin_preflight_run(
        proposed_run_id="preflight-manual-retry",
        idempotency_key=idempotency_key,
        event_id=replay.id,
        repository_id="demo",
        number=7,
        head_sha=snapshot.head_sha,
        config_revision="revision-a",
        max_attempts=1,
        restart_exhausted_error=True,
    )

    assert restarted is not None
    assert restarted.run_id == "preflight-manual-retry"
    assert restarted.attempts == 1
    old_detail = store.get_preflight_run(first.run_id)
    assert old_detail is not None
    assert old_detail["status"] == "error"
    new_detail = store.get_preflight_run(restarted.run_id)
    assert new_detail is not None
    assert new_detail["status"] == "running"
    with store.connect() as connection:
        keys = {
            str(row["run_id"]): str(row["idempotency_key"])
            for row in connection.execute(
                """
                SELECT run_id, idempotency_key
                FROM preflight_runs
                WHERE run_id IN (?, ?)
                """,
                (first.run_id, restarted.run_id),
            ).fetchall()
        }
    assert keys[first.run_id].startswith(f"{idempotency_key}:exhausted:")
    assert keys[restarted.run_id] == idempotency_key
    source_detail = store.get_event_detail(source.id)
    assert source_detail is not None
    assert source_detail["preflight"]["run_id"] == first.run_id
    replay_detail = store.get_event_detail(replay.id)
    assert replay_detail is not None
    assert replay_detail["preflight"]["run_id"] == restarted.run_id
    assert replay_detail["preflight"]["reused"] == 0
    assert store.begin_preflight_run(
        proposed_run_id="preflight-concurrent-duplicate",
        idempotency_key=idempotency_key,
        event_id=replay.id,
        repository_id="demo",
        number=7,
        head_sha=snapshot.head_sha,
        config_revision="revision-a",
        max_attempts=1,
        restart_exhausted_error=True,
    ) is None

    store.finish_preflight_run(
        PreflightResult(
            run_id=restarted.run_id,
            repository_id="demo",
            number=7,
            head_sha=snapshot.head_sha,
            status="success",
        )
    )
    current = store.load_preflight_result(idempotency_key)
    assert current is not None
    assert current.run_id == restarted.run_id
    assert current.status == "success"
    assert len(store.list_preflight_runs(number=7)) == 2
    assert store.begin_preflight_run(
        proposed_run_id="preflight-after-success",
        idempotency_key=idempotency_key,
        event_id=replay.id,
        repository_id="demo",
        number=7,
        head_sha=snapshot.head_sha,
        config_revision="revision-a",
        max_attempts=1,
        restart_exhausted_error=True,
    ) is None


def test_preflight_failure_comment_mapping_has_one_record_per_change_request(
    tmp_path,
) -> None:
    """同一 MR/PR 只能保存一条失败评论映射，并可在成功后删除。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    store.save_preflight_failure_comment(
        repository_id="demo",
        number=7,
        status_context="teamwork/local-ci",
        remote_comment_id="101",
        head_sha="a" * 40,
        content_hash="first",
    )
    first = store.get_preflight_failure_comment("demo", 7)
    assert first is not None
    assert first["remote_comment_id"] == "101"

    store.save_preflight_failure_comment(
        repository_id="demo",
        number=7,
        status_context="teamwork/local-ci",
        remote_comment_id="101",
        head_sha="b" * 40,
        content_hash="second",
    )
    updated = store.get_preflight_failure_comment("demo", 7)
    assert updated is not None
    assert updated["head_sha"] == "b" * 40
    assert updated["content_hash"] == "second"

    store.delete_preflight_failure_comment("demo", 7)
    assert store.get_preflight_failure_comment("demo", 7) is None


def test_manual_preflight_supports_nullable_pr_live_logs_and_cancel(tmp_path) -> None:
    """手动 CI 不绑定事件或编号，并能持久化阶段、日志与取消终态。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    store.create_manual_preflight_run(
        run_id="manual-preflight",
        repository_id="demo",
        config_revision="revision-manual",
    )
    store.initialize_preflight_steps(
        "manual-preflight",
        [{"name": "install", "command": ["uv", "sync"]}],
    )
    store.set_preflight_phase(
        "manual-preflight",
        "running_steps",
        branch="main",
        head_sha="b" * 40,
        cache_path=str(tmp_path / "cache"),
    )
    first_log = store.append_preflight_log(
        "manual-preflight",
        stream="stdout",
        event_type="output",
        payload="downloading dependencies\n",
    )
    second_log = store.append_preflight_log(
        "manual-preflight",
        stream="system",
        event_type="message",
        payload={"phase": "install"},
    )

    assert store.request_cancel_preflight("manual-preflight") is True
    assert store.preflight_cancel_requested("manual-preflight") is True
    store.update_preflight_step(
        "manual-preflight",
        0,
        status="running",
    )
    store.finish_preflight_run(
        PreflightResult(
            run_id="manual-preflight",
            repository_id="demo",
            number=None,
            head_sha="b" * 40,
            status="cancelled",
            error="用户取消了手动 CI",
        )
    )

    detail = store.get_preflight_run("manual-preflight")
    assert detail is not None
    assert detail["event_id"] is None
    assert detail["number"] is None
    assert detail["trigger_source"] == "manual"
    assert detail["branch"] == "main"
    assert detail["phase"] == "finished"
    assert detail["status"] == "cancelled"
    assert detail["steps"][0]["status"] == "cancelled"
    assert detail["linked_events"] == []
    assert [item["id"] for item in store.list_preflight_logs(
        "manual-preflight",
        after_id=first_log,
    )] == [second_log]
    assert store.request_cancel_preflight("manual-preflight") is False


def test_event_list_exposes_linked_preflight_summary(
    tmp_path,
    snapshot_factory,
) -> None:
    """事件列表只暴露关联 CI 摘要，不携带完整命令输出。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    snapshot = snapshot_factory(provider="github-main", repository_id="demo")
    event = detect_events(None, snapshot, emit_initial=True)[0]
    store.save_snapshot_and_events(snapshot, [event])
    assert store.claim_event(event.id, max_attempts=2) is True
    reservation = store.begin_preflight_run(
        proposed_run_id="preflight-event-summary",
        idempotency_key="demo:7:event-summary",
        event_id=event.id,
        repository_id="demo",
        number=event.number,
        head_sha=event.new.head_sha,
        config_revision="revision-a",
        max_attempts=2,
    )
    assert reservation is not None

    running = store.list_events()[0]
    assert running["status"] == "processing"
    assert running["preflight_status"] == "running"
    assert running["preflight_run_id"] == reservation.run_id
    assert running["preflight_reused"] == 0
    assert running["preflight_failed_step"] is None
    # 老数据和首次有效采样之前均没有峰值。仅接受本轮递增的读数。
    assert store.list_preflight_runs()[0]["peak_rss_bytes"] is None
    store.update_preflight_peak(reservation.run_id, reservation.attempts, 2048)
    store.update_preflight_peak(reservation.run_id, reservation.attempts, 1024)
    store.update_preflight_peak(reservation.run_id, reservation.attempts + 1, 8192)
    assert store.get_preflight_run(reservation.run_id)["performance"]["peak_rss_bytes"] == 2048

    store.initialize_preflight_steps(
        reservation.run_id,
        [
            {"name": "format", "command": ["python", "-m", "ruff"], "timeout_seconds": 30},
            {"name": "tests", "command": ["python", "-m", "pytest"], "timeout_seconds": None},
            {"name": "package", "command": ["python", "-m", "build"], "timeout_seconds": 60},
        ],
    )
    store.update_preflight_step(
        reservation.run_id,
        0,
        status="running",
        timeout_seconds=30,
        performance={"peak_rss_bytes": 512, "command_limit": 2, "queue_only_seconds": 99},
    )
    assert store.get_preflight_run(reservation.run_id)["performance"] == {
        "peak_rss_bytes": 2048, "command_limit": 2, "queue_only_seconds": 0,
    }
    # 排队中只写已结算的部分，页面根据当前起点续算。
    store.update_preflight_queue(reservation.run_id, reservation.attempts, 2.5, 105)
    waiting = store.get_event_detail(event.id)["preflight"]
    assert (waiting["queue_only_seconds"], waiting["queue_started_at"]) == (2.5, 105)
    store.update_preflight_queue(reservation.run_id, reservation.attempts, 6, None)
    assert store.list_preflight_runs()[0]["queue_only_seconds"] == 6
    store.update_preflight_step(
        reservation.run_id,
        0,
        status="success",
        timeout_seconds=30,
        exit_code=0,
    )
    store.update_preflight_step(
        reservation.run_id,
        1,
        status="running",
        timeout_seconds=45,
    )
    store.update_preflight_step(
        reservation.run_id,
        1,
        status="failure",
        timeout_seconds=45,
        exit_code=1,
    )
    store.finish_preflight_run(
        PreflightResult(
            run_id=reservation.run_id,
            repository_id="demo",
            number=event.number,
            head_sha=event.new.head_sha,
            status="failure",
            failed_step="tests",
            exit_code=1,
            output="不应进入事件列表的完整输出",
        ),
        performance={"peak_rss_bytes": 4096, "command_limit": 2, "queue_only_seconds": 6},
    )
    # 已经结束的命令不可被迟到的采样改写。
    store.update_preflight_queue(reservation.run_id, reservation.attempts, 45, 150)
    store.update_preflight_peak(reservation.run_id, reservation.attempts, 8192)
    failed = store.list_events()[0]
    assert failed["preflight_status"] == "failure"
    assert failed["preflight_exit_code"] == 1
    assert failed["preflight_failed_step"] == "tests"
    assert failed["preflight_error"] is None
    assert failed["preflight_status_published"] == 0
    assert "output" not in failed

    detail = store.get_event_detail(event.id)
    assert detail is not None
    assert detail["change_request_url"] == event.new.web_url
    assert detail["dispatches"] == []
    assert "output" not in detail["preflight"]
    assert detail["preflight"]["reused"] == 0
    assert detail["preflight"]["peak_rss_bytes"] == 4096
    assert detail["preflights"][0]["run_id"] == reservation.run_id
    # 事件卡片需要诊断状态、原因和计时信息，不加载完整报告。
    assert detail["preflight"]["diagnosis_status"] is None
    assert detail["preflight"]["diagnosis_error"] is None
    assert store.begin_preflight_diagnosis(reservation.run_id, "diagnoser")
    queued = store.get_event_detail(event.id)["preflights"][0]
    assert queued["diagnosis_status"] == "queued"
    assert queued["diagnosis_created_at"] >= queued["finished_at"]
    assert queued["diagnosis_finished_at"] is None
    store.finish_preflight_diagnosis(reservation.run_id, status="completed", report="不返回诊断正文")
    diagnosed = store.get_event_detail(event.id)["preflight"]
    assert diagnosed["diagnosis_status"] == "completed"
    assert diagnosed["diagnosis_error"] is None
    assert diagnosed["diagnosis_finished_at"] >= queued["diagnosis_created_at"]
    assert "不返回诊断正文" not in str(diagnosed)

    with store.connect() as connection:
        connection.execute(
            """
            UPDATE event_inbox
            SET payload = json_remove(
                payload,
                '$.current.web_url',
                '$.new.web_url',
                '$.old.web_url'
            )
            WHERE event_id = ?
            """,
            (event.id,),
        )
    fallback_detail = store.get_event_detail(event.id)
    assert fallback_detail is not None
    assert fallback_detail["change_request_url"] == snapshot.web_url

    summaries = store.list_preflight_runs()
    assert summaries[0]["run_id"] == reservation.run_id
    assert summaries[0]["event_type"] == event.type
    assert summaries[0]["linked_event_count"] == 1
    assert summaries[0]["reused_event_count"] == 0
    assert summaries[0]["peak_rss_bytes"] == 4096
    assert "performance" not in summaries[0]
    assert "output" not in summaries[0]

    preflight_detail = store.get_preflight_run(reservation.run_id)
    assert preflight_detail is not None
    assert preflight_detail["event_type"] == event.type
    assert preflight_detail["output"] == "不应进入事件列表的完整输出"
    assert preflight_detail["performance"]["peak_rss_bytes"] == 4096
    assert preflight_detail["linked_events"][0]["event_id"] == event.id
    assert [step["status"] for step in preflight_detail["steps"]] == [
        "success",
        "failure",
        "skipped",
    ]
    assert preflight_detail["steps"][0]["command"] == ["python", "-m", "ruff"]
    assert preflight_detail["steps"][1]["timeout_seconds"] == 45
    assert preflight_detail["steps"][1]["exit_code"] == 1
    assert preflight_detail["steps"][2]["error"] == "前序步骤结束后未执行"

    reused_event = create_manual_activity_event(
        snapshot,
        ChangeRequestActivity(
            id="manual-reuse",
            type="committed",
            occurred_at="2026-08-18T10:00:00Z",
        ),
    )
    store.save_snapshot_and_events(snapshot, [reused_event])
    store.link_events_to_preflight(
        [reused_event.id],
        reservation.run_id,
        reused=True,
    )
    reused_detail = store.get_event_detail(reused_event.id)
    assert reused_detail is not None
    assert reused_detail["preflight"]["peak_rss_bytes"] == 4096
    assert reused_detail["preflight"]["queue_only_seconds"] == 6
    assert reused_detail["preflight"]["queue_started_at"] is None
    assert reused_detail["preflight"]["run_id"] == reservation.run_id
    assert reused_detail["preflight"]["reused"] == 1
    assert reused_detail["preflight"]["diagnosis_status"] == "completed"
    assert store.list_preflight_runs(number=event.number)[0][
        "linked_event_count"
    ] == 2
    assert store.list_preflight_runs(number=event.number)[0][
        "reused_event_count"
    ] == 1
    assert store.list_preflight_runs(statuses=("failure",))[0][
        "run_id"
    ] == reservation.run_id
    assert store.list_preflight_runs(statuses=()) == []
    assert len(store.list_preflight_runs(limit=None)) == 1
    assert store.list_preflight_runs(number=999) == []
    assert store.get_preflight_run("missing-preflight") is None


def test_recovery_marks_running_preflight_as_retryable_error(tmp_path) -> None:
    """服务异常退出后的 CI 应转成 error，并允许按次数限制复用运行记录。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    reservation = store.begin_preflight_run(
        proposed_run_id="preflight-1",
        idempotency_key="demo:7:sha-a:revision-a",
        event_id="event-1",
        repository_id="demo",
        number=7,
        head_sha="a" * 40,
        config_revision="revision-a",
        max_attempts=2,
    )
    assert reservation is not None
    store.initialize_preflight_steps(
        reservation.run_id,
        [
            {"name": "active", "command": ["python", "active.py"]},
            {"name": "waiting", "command": ["python", "waiting.py"]},
        ],
    )
    store.update_preflight_step(
        reservation.run_id,
        0,
        status="running",
        timeout_seconds=120,
    )
    store.update_preflight_peak(reservation.run_id, reservation.attempts, 8192)

    store.recover_interrupted_work()

    recovered = store.load_preflight_result("demo:7:sha-a:revision-a")
    assert recovered is not None
    assert recovered.status == "error"
    detail = store.get_preflight_run(reservation.run_id)
    assert detail is not None
    assert [step["status"] for step in detail["steps"]] == ["error", "skipped"]
    assert detail["steps"][0]["error"] == "服务异常退出，CI 步骤未正常结束"
    assert detail["steps"][1]["error"] == "服务异常退出，步骤未执行"
    retried = store.begin_preflight_run(
        proposed_run_id="unused-new-id",
        idempotency_key="demo:7:sha-a:revision-a",
        event_id="event-1",
        repository_id="demo",
        number=7,
        head_sha="a" * 40,
        config_revision="revision-a",
        max_attempts=2,
    )
    assert retried is not None
    assert retried.run_id == "preflight-1"
    assert retried.attempts == 2
    # 复用运行 ID 时清空上一轮峰值，旧采样迟到时也不得污染新一轮。
    store.update_preflight_queue(reservation.run_id, reservation.attempts, 300, 105)
    assert store.list_preflight_runs()[0]["queue_only_seconds"] == 0
    store.update_preflight_peak(reservation.run_id, reservation.attempts, 16384)
    assert store.list_preflight_runs()[0]["peak_rss_bytes"] is None
    store.update_preflight_peak(retried.run_id, retried.attempts, 1024)
    assert store.list_preflight_runs()[0]["peak_rss_bytes"] == 1024


def test_initialize_backfills_legacy_event_preflight_links(
    tmp_path,
    snapshot_factory,
) -> None:
    """升级旧数据库时应恢复原事件与 CI 运行的详情关联。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    snapshot = snapshot_factory(provider="github-main", repository_id="demo")
    event = detect_events(None, snapshot, emit_initial=True)[0]
    store.save_snapshot_and_events(snapshot, [event])
    reservation = store.begin_preflight_run(
        proposed_run_id="legacy-preflight",
        idempotency_key="demo:7:legacy-preflight",
        event_id=event.id,
        repository_id="demo",
        number=event.number,
        head_sha=event.new.head_sha,
        config_revision="revision-a",
        max_attempts=2,
    )
    assert reservation is not None
    with store.connect() as connection:
        connection.execute("DROP TABLE event_preflight_links")

    store.initialize()

    detail = store.get_event_detail(event.id)
    assert detail is not None
    assert detail["preflight"]["run_id"] == reservation.run_id
    assert detail["preflight"]["reused"] == 0


def test_run_detail_keeps_attempt_timing_and_context_separate(tmp_path):
    """输入比例按单轮窗口计算，排除前次尝试、压缩用量和结束后清理，等待时长只计算一次。"""

    import json

    store = StateStore(tmp_path / "performance.db")
    store.initialize()
    store.begin_agent_run(
        proposed_run_id="timed", root_run_id=None, parent_run_id=None, idempotency_key="timed",
        event_id=None, rule_name="review", agent_name="reviewer", resource_key="demo",
        repository_id="demo", prompt="验证运行阶段", max_attempts=2,
    )
    assert store.get_run("timed")["performance"] is None
    events = [
        (90, "model.request_completed", {"input_tokens": 100, "context_window_tokens": 100}),
        (102, "run.runtime_ready", {}),
        (105, "workspace.snapshot.lookup", {}),
        (107, "workspace.prepared", {"snapshot_status": "restored"}),
        (108, "run.started", {}),
        (108, "model.request_stage", {"stage": "provider_queue"}),
        (110, "model.request_stage", {"stage": "client_preparation"}),
        (116, "model.request_completed", {"input_tokens": 50, "context_window_tokens": 100}),
        (116, "item.started", {}),
        (117, "item.started", {}),
        (118, "item.completed", {}),
        (120, "item.completed", {}),
        (120, "model.request_stage", {"stage": "client_preparation", "phase": "compaction"}),
        (124, "model.request_completed", {"input_tokens": 95, "context_window_tokens": 100, "phase": "compaction"}),
        (124, "model.request_stage", {"stage": "client_preparation"}),
        (129, "item.completed", {}),
        (130, "model.request_completed", {"input_tokens": 70, "context_window_tokens": 200}),
        (135, "item.started", {}),
    ]
    with store.connect() as connection:
        connection.execute("UPDATE agent_runs SET started_at=100, finished_at=131 WHERE run_id='timed'")
        connection.executemany(
            "INSERT INTO run_logs (run_id, created_at, stream, event_type, payload) VALUES ('timed', ?, 'system', ?, ?)",
            [(at, kind, json.dumps(data)) for at, kind, data in events],
        )
    report = store.get_run("timed")["performance"]
    assert report["seconds"] == {
        "startup": 2, "workspace": 3, "dependencies": 2, "provider_queue": 2,
        "inference": 12, "compaction": 4, "tools": 4, "other": 2,
    }
    assert report["requests"] == {"inference": 2, "compaction": 1}
    assert report["tool_calls"] == 2 and report["snapshot_status"] == "restored"
    assert report["latest_context"] == {"input_tokens": 70, "window_tokens": 200}
    assert report["peak_utilization"] == 0.5
