"""跨轮队列、规则隔离与领取时序回归。"""

import asyncio
import sqlite3
import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from teamwork_review_agents.config import PreflightConfig, RuleConfig
from teamwork_review_agents.events import create_manual_replay_event
from teamwork_review_agents.models import AgentResult, ChangeEvent, ChangeRequestActivityBatch, PreflightResult
from teamwork_review_agents.orchestrator import (
    CycleSummary,
    Orchestrator,
    _post_ci_check,
    plan_rule_invocations,
)
from teamwork_review_agents.preflight import run_ci_pipeline
from teamwork_review_agents.providers import ProviderError
from teamwork_review_agents.state import StateStore


def event(snapshot_factory, index, *, batch=None, action="commits_changed", **changes):
    """同源批次可以有多条平台活动，用不同批次复现排队。"""

    # 默认模拟同仓库，缺失来源的场景显式传空原始数据。
    if not changes.get("source_project"):
        changes.setdefault("raw", {"pull_request": {"head": {"repo": {"id": 1}}, "base": {"repo": {"id": 1}}}})
    snapshot = snapshot_factory(provider="github-main", **changes)
    return ChangeEvent(
        id=f"event-{index}", type=f"change_request.{action}", batch_id=batch or f"scan-{index}",
        provider=snapshot.provider, repository_id=snapshot.repository_id, number=snapshot.number,
        old=snapshot, new=snapshot, occurred_at=datetime(2026, 12, 1, tzinfo=UTC) + timedelta(minutes=index),
    )


def review(**options):
    """使用真实规则匹配，执行入口由测试替换。"""

    return RuleConfig(**{
        "name": "review", "events": ["change_request.commits_changed", "change_request.target_commits_changed"],
        "agents": ["code-reviewer"], **options,
    })


@pytest.mark.parametrize("key", [
    "deduplicate_per_scan", "deduplicate_source_branch_per_scan", "deduplicate_target_branch_per_scan",
])
def test_scope_and_manual_boundaries(snapshot_factory, key):
    """不同维度独立生效，手动和扫描互不合并，单轮规则继续保留不同批次。"""

    old = event(snapshot_factory, 1)
    other = event(snapshot_factory, 2, number=7 if key == "deduplicate_per_scan" else 8)
    last = event(snapshot_factory, 3, repository_id="other")
    records = [old, other, last]
    assert len(plan_rule_invocations([review(**{key: True})], records)) == 3
    rule = review(**{key: "across_scans"})
    manual = [create_manual_replay_event(old, batch_id="manual:first"),
              create_manual_replay_event(other, batch_id="manual:first"),
              create_manual_replay_event(old, batch_id="manual:again")]
    winners = plan_rule_invocations([rule], records + manual)
    assert [item.events[0].id for item in winners] == [other.id, last.id, manual[1].id, manual[2].id]


@pytest.mark.parametrize("first,second,merge", [
    ({"source_project": "alice/demo"}, {"source_project": "bob/demo"}, False),
    ({"source_project": "alice/demo"}, {"source_project": "alice/demo"}, True),
    ({"source_project": "alice/demo"}, {"source_project": "alice/demo", "source_branch": "Feature/demo"}, False),
    ({"raw": {"pull_request": {"head": {"repo": {"id": 10}}}}},
     {"raw": {"pull_request": {"head": {"repo": {"id": 20}}}}}, False),
    ({"raw": {"pull_request": {"head": {"repo": {"full_name": "Alice/demo"}}}}},
     {"raw": {"pull_request": {"head": {"repo": {"full_name": "alice/demo"}}}}}, True),
    ({"raw": {"pull_request": {"head": {"repo": None}}}}, {}, False),
    ({"raw": {}}, {"raw": {}}, False),
    ({"raw": {"merge_request": {"source_project_id": 7, "target_project_id": 1}}},
     {"raw": {"merge_request": {"source_project_id": 8, "target_project_id": 1}}}, False),
    ({"raw": {"merge_request": {"source_project_id": 7}}, "source_project": "fork/demo"},
     {"raw": {"merge_request": {"source_project_id": 7}}, "source_project": "7"}, True),
])
def test_source_project_boundary_at_all_queue_checks(tmp_path, snapshot_factory, first, second, merge):
    """同名分支在初次排队、CI 后复查、Agent 准备前及手动批次都按源项目隔离。"""

    rule = review(deduplicate_source_branch_per_scan="across_scans")
    current = event(snapshot_factory, 1, number=7, **first)
    newer = event(snapshot_factory, 2, number=8, **second)
    check = _post_ci_check(rule, current)
    assert check is not None
    manual = [create_manual_replay_event(item, batch_id="manual:one") for item in (current, newer)]
    for batch in ([current, newer], [current, newer.model_copy(update={"batch_id": current.batch_id})], manual):
        assert [item.events[0].number for item in plan_rule_invocations([rule], batch)] == (
            [8] if merge else [7, 8]
        )

    # 两个独立状态库分别复现新事件在 CI 期间和 Agent 排队期间入队。
    store = StateStore(tmp_path / "ci.db")
    store.initialize()
    store.enqueue_events([current, newer])
    assert store.claim_event(current.id, 2)
    skipped = store.record_event_dispatches(
        [current.id], [(current.id, "key", rule.name, rule.agents[0])],
        post_ci_checks={(current.id, rule.name): check},
    )
    assert bool(skipped) == merge
    store = StateStore(tmp_path / "agent.db")
    store.initialize()
    queued_review(store, current)
    store.enqueue_events([newer])
    assert store.mark_agent_run_preparing(current.id, queue_check=check) is (None if merge else True)
    assert store.get_event_detail(current.id)["post_ci_skipped_rules"] == (["review"] if merge else [])


def test_target_branch_can_still_merge_different_forks(snapshot_factory):
    """启用多个维度时，同目标分支仍能独立合并来自不同 Fork 的请求。"""

    current = event(snapshot_factory, 1, number=7, source_project="alice/demo")
    newer = event(snapshot_factory, 2, number=8, source_project="bob/demo")
    rule = review(deduplicate_source_branch_per_scan="across_scans", deduplicate_target_branch_per_scan="across_scans")
    assert [item.events for item in plan_rule_invocations([rule], [current, newer])] == [(newer,)]
    assert _post_ci_check(rule, current)([newer], {}) == newer


def test_mixed_scopes_and_late_activity(snapshot_factory):
    """单轮分支键不能跨批次串联，旧提交时间的补采活动也不能选中旧源版本。"""

    rule = review(deduplicate_per_scan="across_scans", deduplicate_target_branch_per_scan=True)
    records = [event(snapshot_factory, 5), event(snapshot_factory, 1, number=8),
               event(snapshot_factory, 2, batch="current"), event(snapshot_factory, 3, batch="current")]
    assert [i.events[0].id for i in plan_rule_invocations([rule], records)] == ["event-1", "event-3"]


async def test_merge_waiters_while_ci_is_running(tmp_path, configured_app_factory, snapshot_factory, monkeypatch):
    """同源提交只执行一次真实命令，旧事件保留 CI 记录，仅最新事件启动审核。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans", run_preflight=True)]
    config.repositories[0].preflight = PreflightConfig(
        enabled=True, cache_enabled=False,
        steps=[{"name": "计数", "command": [sys.executable, "-c",
            "from pathlib import Path; Path('runs').open('a').write('1')"]}],
    )
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    started, release = asyncio.Event(), asyncio.Event()
    agents = []

    async def gate(*args, **kwargs):
        """在真实 CI 已经开始后等待后续轮次入队。"""

        started.set()
        await release.wait()
        return await run_ci_pipeline(*args, **kwargs)

    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree",
                        lambda *args, **kwargs: nullcontext(tmp_path))
    monkeypatch.setattr(runner.preflight, "_set_remote_status", AsyncMock(return_value=None))
    monkeypatch.setattr(runner.preflight, "_sync_failure_comment_safely", AsyncMock())
    monkeypatch.setattr("teamwork_review_agents.preflight.run_ci_pipeline", gate)

    async def execute(**kwargs):
        """记录真正通过门禁的事件。"""

        agents.append(kwargs["event"].id)
        return AgentResult(run_id=agents[-1], root_run_id=agents[-1], agent_name="code-reviewer", status="completed")

    monkeypatch.setattr(runner.executor, "execute", execute)
    store.enqueue_events([event(snapshot_factory, 0)])
    summary = CycleSummary()
    async with asyncio.timeout(6):
        task = asyncio.create_task(runner.process_events(summary))
        await started.wait()
        store.enqueue_events([event(snapshot_factory, 1, action="target_commits_changed")])
        store.enqueue_events([event(snapshot_factory, 2, action="target_commits_changed")])
        try:
            while store.get_event_detail("event-1")["status"] == "pending":
                await asyncio.sleep(0.03)
            assert store.get_event_detail("event-1")["unmatched_reason"] == "cross_scan_deduplicated"
            assert not agents and not task.done()
        finally:
            release.set()
            await task
    assert agents == ["event-2"] and (tmp_path / "runs").read_text() == "1"
    old = store.get_event_detail("event-0")
    latest = store.get_event_detail("event-2")
    assert old["status"] == "completed" and old["post_ci_skipped_rules"] == ["review"]
    assert not old["dispatches"] and old["preflight"]["status"] == "success"
    assert latest["preflight"]["reused"] and latest["preflight"]["run_id"] == old["preflight"]["run_id"]
    assert latest["post_ci_skipped_rules"] == [] and latest["trigger_count"] == 1
    assert summary.processed_events == 3


async def test_partial_suppression_survives_restart_and_replanning(configured_app_factory, snapshot_factory, monkeypatch):
    """跨轮规则只审最新版本，另一条逐事件规则仍处理全部事件。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans"), review(name="audit")]
    first = Orchestrator(config, recover_interrupted=False)
    first.store.enqueue_events([event(snapshot_factory, 1), event(snapshot_factory, 2)])
    await first._settle_scan_deduplicated_events(CycleSummary())
    runner = Orchestrator(config, recover_interrupted=False)
    calls = []

    async def execute(**kwargs):
        """记录恢复后的规则调用。"""

        calls.append((kwargs["rule_name"], kwargs["event"].id))

    monkeypatch.setattr(runner.executor, "execute", execute)
    await runner.process_events(CycleSummary())
    assert sorted(calls) == [("audit", "event-1"), ("audit", "event-2"), ("review", "event-2")]


@pytest.mark.parametrize("partial", [False, True], ids=["whole-event", "one-rule"])
@pytest.mark.parametrize("arrive", ["append", "complete", "release"])
async def test_replan_before_deduplication_write(
    configured_app_factory, snapshot_factory, monkeypatch, partial, arrive,
):
    """A 和 B 同源，A 和 C 同目标。读取后到达的 C 必须在 A 被跳过前参加分组。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_source_branch_per_scan="across_scans",
                           deduplicate_target_branch_per_scan="across_scans")]
    if partial:
        config.rules.append(review(name="audit"))
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    a = event(snapshot_factory, 1)
    b = event(snapshot_factory, 2, number=8, target_branch="release")
    c = event(snapshot_factory, 3, number=9, source_branch="other")
    store.enqueue_events([a, b])
    scanner = StateStore(config.database.path)
    if arrive != "append":
        scanner.save_snapshot_and_events(c.new, [c], scanning=True)
    key = (c.repository_id, c.batch_id)
    if arrive == "release":
        # 数据库已确认成功，扫描协程尚未从工作线程返回，内存屏障要稍后才撤销。
        scanner.finish_scan_batch(*key, watermark={})
        runner._scan_barriers[key] = asyncio.Event()
    loop = asyncio.get_running_loop()

    read = store.pending_scan_candidates
    plans = []
    calls = []

    def read_then_finish(*args, **kwargs):
        """用另一个连接在候选快照与去重写入之间提交扫描，无需依赖线程调度或延时。"""

        events, suppressed = read(*args, **kwargs)
        plans.append(([item.id for item in events], suppressed))
        if len(plans) == 1:
            if arrive == "append":
                scanner.save_snapshot_and_events(c.new, [c], scanning=True)
            if arrive == "release":
                loop.call_soon_threadsafe(lambda: runner._scan_barriers.pop(key).set())
            else:
                scanner.finish_scan_batch(*key, watermark={})
        return events, suppressed

    async def execute(**kwargs):
        """仅记录实际启动的规则，不执行外部命令。"""

        calls.append((kwargs["rule_name"], kwargs["event"].id))

    monkeypatch.setattr(store, "pending_scan_candidates", read_then_finish)
    monkeypatch.setattr(runner.executor, "execute", execute)
    summary = CycleSummary()
    async with asyncio.timeout(5):
        await runner.process_events(summary)
    assert [item for rule, item in calls if rule == "review"] == [c.id]
    assert sorted(item for rule, item in calls if rule == "audit") == ([a.id, b.id, c.id] if partial else [])
    if arrive != "release":
        assert plans[:2] == [([a.id, b.id], {}), ([a.id, b.id, c.id], {})]
    assert summary.processed_events == 3 and not summary.errors


def test_claim_rechecks_completed_scan_without_new_tail(configured_app_factory, snapshot_factory):
    """扫描完成时没有新行入队，旧规划也不能再领取原事件。"""

    store = Orchestrator(configured_app_factory(), recover_interrupted=False).store
    old, newest = event(snapshot_factory, 1), event(snapshot_factory, 2)
    store.enqueue_events([old])
    store.save_snapshot_and_events(newest.new, [newest], scanning=True)
    tip = store.inbox_tip()
    store.finish_scan_batch(newest.repository_id, newest.batch_id, watermark={})
    assert store.claim_event_batch([old.id], 1, expected_tip=tip) is None
    assert store.get_event_detail(old.id)["attempts"] == 0


@pytest.mark.parametrize("change", ["claimed", "suppressed"])
async def test_deduplication_rechecks_winner_eligibility(configured_app_factory, snapshot_factory, monkeypatch, change):
    """没有新增事件，原胜者已被其他调度领取或跳过本规则时也不能结算旧候选。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans")]
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    old, winner = event(snapshot_factory, 1), event(snapshot_factory, 2)
    store.enqueue_events([old, winner])
    read = store.pending_scan_candidates

    def read_then_change(tip):
        """用独立事务修改胜者资格，保持队尾和扫描批次状态不变。"""

        snapshot = read(tip)
        if change == "claimed":
            assert store.claim_event(winner.id, 1)
        else:
            store.suppress_event_rules([(winner.id, "review")])
        return snapshot

    monkeypatch.setattr(store, "pending_scan_candidates", read_then_change)
    summary = CycleSummary()
    assert not await runner._settle_scan_deduplicated_events(summary)
    assert summary.processed_events == 0
    assert store.get_event_detail(old.id)["status"] == "pending"


async def test_deduplication_write_rolls_back_all_rules(configured_app_factory, snapshot_factory):
    """同轮包含部分跳过和整条去重，后者写入失败不能留下前者的抑制记录。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans"),
                    review(name="audit", events=["change_request.commits_changed"])]
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    store.enqueue_events([event(snapshot_factory, 1), event(snapshot_factory, 2, action="target_commits_changed"),
                          event(snapshot_factory, 3)])
    with store.connect() as db:
        db.execute("""CREATE TRIGGER fail_settlement BEFORE UPDATE OF status ON event_inbox
                      WHEN NEW.status = 'unmatched' BEGIN SELECT RAISE(ABORT, '模拟写入失败'); END""")
    summary = CycleSummary()
    with pytest.raises(sqlite3.IntegrityError, match="模拟写入失败"):
        await runner._settle_scan_deduplicated_events(summary)
    remaining, suppressed = store.pending_scan_candidates()
    assert len(remaining) == 3 and not suppressed and summary.processed_events == 0


async def test_recheck_at_claim_before_start(configured_app_factory, snapshot_factory, monkeypatch):
    """队列读取之后、领取之前到达的新事件也应替换旧事件。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans")]
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    store.enqueue_events([event(snapshot_factory, 0)])
    tip = store.inbox_tip()
    store.enqueue_events([event(snapshot_factory, 1)])
    # 扫描边界取样后才写入的事件不能在本轮参与选胜，领取也必须退回重新规划。
    await runner._settle_scan_deduplicated_events(CycleSummary(), expected_tip=tip)
    assert store.get_event_detail("event-0")["status"] == "pending"
    assert store.claim_event_batch(["event-0"], 1, expected_tip=tip) is None
    assert store.get_event_detail("event-0")["attempts"] == 0
    calls = []

    async def execute(**kwargs):
        """只允许最新一条获得执行机会。"""

        calls.append(kwargs["event"].id)

    monkeypatch.setattr(runner.executor, "execute", execute)
    await runner.process_events(CycleSummary())
    assert calls == ["event-1"]


@pytest.mark.parametrize(("case", "skip"), [
    ("target", True), ("source", True), ("different-target", False), ("different-repo", False),
    ("manual", False), ("same-batch", False), ("condition", False), ("older", False),
    ("suppressed", False), ("already-dispatched", False),
])
def test_post_ci_recheck_scope(configured_app_factory, snapshot_factory, case, skip):
    """分支跨轮可覆盖同仓库其他 PR，单轮维度、手动重放及失效候选不能替代审核。"""

    store = Orchestrator(configured_app_factory(), recover_interrupted=False).store
    rule = review(
        deduplicate_per_scan=True, conditions={"draft": False},
        deduplicate_source_branch_per_scan="across_scans" if case == "source" else False,
        deduplicate_target_branch_per_scan=False if case == "source" else "across_scans",
    )
    current = event(snapshot_factory, 2)
    # 原始活动时间比当前事件更早，只有后续扫描实际入队才应替代当前审核。
    candidate = event(
        snapshot_factory, 1, number=7 if case == "different-target" else 8,
        target_branch="other" if case in {"source", "different-target"} else "main",
        repository_id="other" if case == "different-repo" else "demo",
        draft=case == "condition", batch=current.batch_id if case == "same-batch" else None,
    )
    if case == "manual":
        candidate = create_manual_replay_event(candidate, batch_id="manual:replay")
    store.enqueue_events([candidate, current] if case == "older" else [current, candidate])
    assert store.claim_event(current.id, 2)
    if case == "suppressed":
        store.suppress_event_rules([(candidate.id, rule.name)])
    item = (current.id, "key", rule.name, rule.agents[0])
    if case == "already-dispatched":
        store.record_event_dispatches([current.id], [item])
    check = _post_ci_check(rule, current)
    assert check is not None
    skipped = store.record_event_dispatches(
        [current.id], [item], post_ci_checks={(current.id, rule.name): check},
    )
    assert bool(skipped) == skip
    assert store.get_event_detail(current.id)["trigger_count"] == int(not skip)
    assert store.get_event_detail(candidate.id)["status"] == "pending"


@pytest.mark.parametrize("stage", ["queue", "ci", "agent"])
@pytest.mark.parametrize("failure", ["query", "drift", "none"])
async def test_partial_scan_cannot_replace_review(configured_app_factory, snapshot_factory, monkeypatch, stage, failure):
    """先落库与 A 同源的 B，查询 C 时中断。下轮 C 只与 B 同目标，不能让 A 漏审。"""

    config = configured_app_factory()
    rule = review(deduplicate_source_branch_per_scan="across_scans", deduplicate_target_branch_per_scan="across_scans")
    config.rules = [rule]
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    current = event(snapshot_factory, 1)
    bridge = event(snapshot_factory, 2, number=8, target_branch="release").new
    last = event(snapshot_factory, 3, number=9, source_branch="other", target_branch="release").new
    for snapshot in (bridge, last):
        store.save_snapshot_and_events(snapshot.model_copy(update={"head_sha": "b" * 40}), [],
                                       activity_cursor={"latest_activity_checked": True})
    if stage == "agent":
        queued_review(store, current)
    else:
        store.enqueue_events([current])
        if stage == "ci":
            assert store.claim_event(current.id, 2)

    async def activities(repo, number, **kwargs):
        """当前轮次仅第二条查询失败，下一次扫描恢复。"""

        if number == last.number and not recovered:
            if failure == "query":
                raise ProviderError("模拟活动读取中断")
            return ChangeRequestActivityBatch(observed_head_sha="c" * 40)

    recovered = False
    provider = AsyncMock()
    provider.name = bridge.provider
    provider.get_branch_head.return_value = None
    provider.list_change_requests.return_value = [bridge] if failure == "none" else [bridge, last]
    provider.list_change_request_activities.side_effect = activities
    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    monkeypatch.setattr("teamwork_review_agents.orchestrator.create_provider", lambda *a, **kw: nullcontext(provider))
    summary = CycleSummary()
    await runner.scan(summary)
    success = failure == "none"
    assert bool(summary.errors) is not success and summary.new_events > 0
    assert not runner._scan_barriers
    check = _post_ci_check(rule, current, runner._scan_barriers)
    if stage == "queue":
        await runner._settle_scan_deduplicated_events(CycleSummary())
    elif stage == "ci":
        store.record_event_dispatches(
            [current.id], [(current.id, "key", rule.name, rule.agents[0])],
            post_ci_checks={(current.id, rule.name): check},
        )
    else:
        assert store.mark_agent_run_preparing(current.id, queue_check=check) is (None if success else True)

    def replaced():
        """分别检查排队结算和两个准入事务的持久化结果。"""

        detail = store.get_event_detail(current.id)
        if stage == "queue":
            return detail["unmatched_reason"] == "cross_scan_deduplicated"
        return detail["post_ci_skipped_rules"] == ["review"]

    assert replaced() is success
    if not success:
        recovered = True
        summary = CycleSummary()
        await runner.scan(summary)
        assert not summary.errors and summary.new_events > 0
        await runner._settle_scan_deduplicated_events(CycleSummary())
        assert not replaced()
        # 残批仍可逐请求执行，恢复后的完整批次可以参加后续去重。
        assert {e.number for e in store.pending_events()} >= {8, 9}
        eligible, _ = store.pending_scan_candidates()
        assert {e.number for e in eligible} == ({7, 9} if stage == "queue" else {9})


def test_abandoned_scan_stays_isolated_after_restart(tmp_path, snapshot_factory):
    """服务在首条落库后退出，重启不应把未完成批次当成正常候选。"""

    store = StateStore(tmp_path / "restart.db")
    store.initialize()
    item = event(snapshot_factory, 1)
    store.save_snapshot_and_events(item.new, [item], scanning=True)
    assert not store.pending_scan_candidates()[0]
    restarted = StateStore(store.path)
    restarted.initialize()
    restarted.recover_interrupted_work()
    assert not restarted.pending_scan_candidates()[0]
    assert [e.id for e in restarted.pending_events()] == [item.id]


@pytest.mark.parametrize("stage", ["ci", "agent"])
@pytest.mark.parametrize("batch", ["writing", "complete", "connected", "winner"])
async def test_recheck_only_considers_winners_of_complete_scans(
    configured_app_factory, snapshot_factory, monkeypatch, stage, batch,
):
    """B 与 A 同源。若 C 直接或间接淘汰 B，B 就不能替代 A。"""

    config = configured_app_factory()
    rule = review(
        run_preflight=stage == "ci", deduplicate_source_branch_per_scan="across_scans",
        deduplicate_target_branch_per_scan="across_scans",
    )
    config.rules = [rule]
    config.repositories[0].preflight.enabled = True
    barriers = {}
    runner = Orchestrator(config, recover_interrupted=False, scan_barriers=barriers)
    store = runner.store
    current = event(snapshot_factory, 1)
    bridge = event(snapshot_factory, 2, number=8, target_branch="release")
    last = event(snapshot_factory, 3, number=9, batch=bridge.batch_id, source_branch="other",
                 target_branch="dev" if batch == "connected" else "release")
    key = (bridge.repository_id, bridge.batch_id)
    if batch == "connected":
        # 较早的待处理事件把 B 和 C 连为一组，验证复查先按完整队列选胜再比较入队顺序。
        store.enqueue_events([event(snapshot_factory, 0, number=10, source_branch="other", target_branch="release")])
    store.enqueue_events([current])
    started = []

    def scan():
        """在复查前插入新批次，模拟调度器还未来得及结算的窗口。"""

        barriers[key] = asyncio.Event()
        store.enqueue_events([bridge])
        if batch in {"complete", "connected"}:
            store.enqueue_events([last])
        if batch != "writing":
            barriers.pop(key).set()

    async def gate(item, *, event_ids, replacement_check=None):
        """写入真实的成功记录，让编排器走 CI 后的登记事务。"""

        store.begin_preflight_run(
            proposed_run_id="ci", idempotency_key="ci", event_id=item.id, event_ids=event_ids,
            repository_id="demo", number=7, head_sha=item.new.head_sha, config_revision="test", max_attempts=1,
        )
        result = PreflightResult(run_id="ci", repository_id="demo", number=7, head_sha=item.new.head_sha, status="success")
        store.finish_preflight_run(result)
        scan()
        return result

    async def execute(**kwargs):
        """模拟 Agent 已排队以后才有新扫描，准入时须读取最新的批次状态。"""

        if stage == "agent":
            store.begin_agent_run(
                proposed_run_id="agent", root_run_id=None, parent_run_id=None,
                idempotency_key=kwargs["idempotency_key"], event_id=current.id, rule_name=rule.name,
                agent_name=rule.agents[0], resource_key=current.resource_key, prompt="", max_attempts=2,
            )
            scan()
            if store.mark_agent_run_preparing("agent", queue_check=kwargs["queue_check"]) is None:
                return
        started.append(kwargs["event"].id)

    monkeypatch.setattr(runner.preflight, "ensure_passed", gate)
    monkeypatch.setattr(runner.executor, "execute", execute)
    await runner._process_resource_events(CycleSummary(), ("demo", 7))
    if batch == "writing":
        store.enqueue_events([last])
        barriers.pop(key).set()
    await runner._settle_scan_deduplicated_events(CycleSummary())
    assert store.get_event_detail(bridge.id)["status"] == ("pending" if batch == "winner" else "unmatched")
    assert started == ([] if batch == "winner" else [current.id])
    assert store.get_event_detail(current.id)["post_ci_skipped_rules"] == (["review"] if batch == "winner" else [])


@pytest.mark.parametrize("status", ["success", "failure", "timed_out"])
async def test_ci_recheck_per_rule_and_failure(configured_app_factory, snapshot_factory, monkeypatch, status):
    """同事件的多条规则独立结算，失败与超时保留原诊断链路。"""

    config = configured_app_factory()
    config.rules = [
        review(deduplicate_per_scan="across_scans", run_preflight=True),
        review(name="audit", deduplicate_per_scan=True, run_preflight=True),
        review(name="direct", deduplicate_per_scan="across_scans"),
    ]
    config.repositories[0].preflight.enabled = True
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    store.enqueue_events([event(snapshot_factory, 0)])
    calls = []

    async def gate(current, *, event_ids, replacement_check=None):
        """在门禁返回前插入新扫描，验证不依赖调度轮询频率。"""

        store.begin_preflight_run(
            proposed_run_id="ci", idempotency_key="ci", event_id=current.id, event_ids=event_ids,
            repository_id="demo", number=7, head_sha=current.new.head_sha, config_revision="test", max_attempts=1,
        )
        result = PreflightResult(run_id="ci", repository_id="demo", number=7,
                                 head_sha=current.new.head_sha, status=status)
        store.finish_preflight_run(result)
        store.enqueue_events([event(snapshot_factory, 1)])
        return result

    async def execute(**kwargs):
        """记录通过的独立规则和不依赖门禁的直接调用。"""

        calls.append(kwargs["rule_name"])

    diagnosis = AsyncMock()
    monkeypatch.setattr(runner.preflight, "ensure_passed", gate)
    monkeypatch.setattr(runner.executor, "execute", execute)
    monkeypatch.setattr(runner, "_diagnose_preflight", diagnosis)
    await runner._process_resource_events(CycleSummary(), ("demo", 7))
    detail = store.get_event_detail("event-0")
    assert detail["status"] == "completed" and detail["preflight"]["status"] == status
    assert sorted(calls) == (["audit", "direct"] if status == "success" else ["direct"])
    assert detail["post_ci_skipped_rules"] == (["review"] if status == "success" else [])
    assert detail["trigger_count"] == len(calls)
    if status != "success":
        diagnosis.assert_awaited_once()
        assert diagnosis.await_args.args[1].status == status


async def test_post_ci_recheck_preserves_retry_before_first_dispatch(configured_app_factory, snapshot_factory, monkeypatch):
    """首次在调度登记前失败，重试通过 CI 时即使来了新扫描也要执行原规则。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans", run_preflight=True)]
    config.repositories[0].preflight.enabled = True
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    current = event(snapshot_factory, 1)
    newer = event(snapshot_factory, 2, action="target_commits_changed")
    store.enqueue_events([current])
    calls = []

    async def gate(item, *, event_ids, replacement_check=None):
        """第二次检查期间同一 PR 的目标分支更新。"""

        calls.append(item.id)
        if len(calls) == 1:
            raise OSError("模拟基础设施暂时不可用")
        store.enqueue_events([newer])
        return PreflightResult(run_id="retry", repository_id="demo", number=7,
                               head_sha=item.current_snapshot.head_sha, status="success", status_published=True)

    execute = AsyncMock(return_value=None)
    monkeypatch.setattr(runner.preflight, "ensure_passed", gate)
    monkeypatch.setattr(runner.executor, "execute", execute)
    await runner._process_resource_events(CycleSummary(), ("demo", 7))
    first = store.get_event_detail(current.id)
    assert first["status"] == "failed" and not first["dispatches"]
    await runner._process_resource_events(CycleSummary(), ("demo", 7))
    retried = store.get_event_detail(current.id)
    assert calls == [current.id, current.id]
    assert retried["status"] == "completed" and retried["attempts"] == 2
    assert retried["post_ci_skipped_rules"] == [] and retried["trigger_count"] == 1
    assert store.get_event_detail(newer.id)["status"] == "pending"
    execute.assert_awaited_once()


def queued_review(store, item, *, name="code-reviewer", run_id=None):
    """复现编排器已登记、执行器尚未创建工作区的状态。"""

    key = run_id or item.id
    store.enqueue_events([item])
    assert store.claim_event(item.id, 2)
    store.record_event_dispatches([item.id], [(item.id, key, "review", name)])
    assert store.begin_agent_run(
        proposed_run_id=key, root_run_id=None, parent_run_id=None, idempotency_key=key,
        event_id=item.id, rule_name="review", agent_name=name, resource_key=item.resource_key,
        repository_id=item.repository_id, prompt="", max_attempts=2,
    )


def test_queue_prioritizes_source_and_records_transitions(configured_app_factory, snapshot_factory, monkeypatch):
    """只记录原因切换，同一原因连续等待不增加日志，准备后不再累计排队。"""

    store = Orchestrator(configured_app_factory(), recover_interrupted=False).store
    now = 100
    monkeypatch.setattr("teamwork_review_agents.state.time.time", lambda: now)
    target = event(snapshot_factory, 1, action="target_commits_changed")
    source = event(snapshot_factory, 2, number=8)
    queued_review(store, target)
    queued_review(store, source)
    limits = dict(global_limit=1, runtime_limit=2, agent_limit=None, acquire_global=True)
    for _ in range(3):
        assert store.try_acquire_agent_run_capacity(target.id, **limits) == (False, "source_priority")
    assert store.try_acquire_agent_run_capacity(source.id, **limits) == (True, None)
    now = 102
    assert store.try_acquire_agent_run_capacity(target.id, **limits) == (False, "global_concurrency")
    now = 110
    assert store.get_run(target.id)["performance"]["queue_breakdown"] == {
        "source_priority": 2, "global_concurrency": 8,
    }
    store.finish_agent_run(AgentResult(run_id=source.id, root_run_id=source.id, agent_name="code-reviewer", status="completed"))
    assert store.try_acquire_agent_run_capacity(target.id, **limits) == (True, None)
    assert store.mark_agent_run_preparing(target.id)
    now = 118
    detail = store.get_run(target.id)
    assert detail["performance"]["queue_breakdown"] == {"source_priority": 2, "global_concurrency": 8}
    assert detail["queue_only_seconds"] == 10
    assert len(store.list_run_logs(target.id)) == 3


def test_queue_aging_does_not_block_available_work(configured_app_factory, snapshot_factory, monkeypatch):
    """等待已久的目标更新优先获得机会；若它被资源锁挡住，同仓库源更新仍可执行。"""

    store = Orchestrator(configured_app_factory(), recover_interrupted=False).store
    now = 100
    monkeypatch.setattr("teamwork_review_agents.state.time.time", lambda: now)
    target = event(snapshot_factory, 1, action="target_commits_changed")
    source = event(snapshot_factory, 2, number=8)
    queued_review(store, target)
    now = 225
    queued_review(store, source)
    limits = dict(global_limit=1, runtime_limit=2, agent_limit=None, acquire_global=True)
    assert store.try_acquire_agent_run_capacity(source.id, **limits) == (False, "aged_priority")
    assert store.acquire_locks(["blocked"], "held", 60)
    locks = [("resource_lock", ["blocked"], target.id, 60)]
    assert store.try_acquire_agent_run_capacity(target.id, **limits, lock_groups=locks) == (False, "resource_lock")
    assert store.try_acquire_agent_run_capacity(source.id, **limits) == (True, None)


@pytest.mark.parametrize("case", ["manual", "different-rule", "different-repo", "cancelled", "preparing"])
def test_queue_priority_boundaries(configured_app_factory, snapshot_factory, case):
    """人工重放、非竞争仓库和其他审核队列不会导致无关等待。"""

    store = Orchestrator(configured_app_factory(), recover_interrupted=False).store
    target = event(snapshot_factory, 1, action="target_commits_changed")
    source = event(snapshot_factory, 2, number=8, repository_id="other" if case == "different-repo" else "demo")
    if case == "manual":
        source = create_manual_replay_event(source, batch_id="manual:replay")
    queued_review(store, target)
    queued_review(store, source, name="security-reviewer" if case == "different-rule" else "code-reviewer")
    if case == "cancelled":
        store.request_cancel_run(source.id)
    if case == "preparing":
        store.mark_agent_run_preparing(source.id)
    assert store.try_acquire_agent_run_capacity(
        target.id, global_limit=4, runtime_limit=4, agent_limit=None, acquire_global=True,
    ) == (True, None)


@pytest.mark.parametrize("case", ["newer", "same-batch", "manual", "other-pr", "already-started", "cancelled", "group"])
def test_recheck_at_workspace_admission(configured_app_factory, snapshot_factory, case):
    """排队后按原规则再核对，同规则任务分别让位，管理员取消和已开始的运行由各自路径结算。"""

    store = Orchestrator(configured_app_factory(), recover_interrupted=False).store
    current = event(snapshot_factory, 1)
    queued_review(store, current)
    check = _post_ci_check(review(deduplicate_per_scan="across_scans"), current)
    if case == "group":
        store.record_event_dispatches([current.id], [(current.id, "other", "review", "security-reviewer")])
    if case == "already-started":
        assert store.mark_agent_run_preparing(current.id, queue_check=check)
    if case == "cancelled":
        store.request_cancel_run(current.id)
    newer = event(snapshot_factory, 2, number=8 if case == "other-pr" else 7,
                  batch=current.batch_id if case == "same-batch" else None)
    if case == "manual":
        newer = create_manual_replay_event(newer, batch_id="manual:second")
    store.enqueue_events([newer])
    result = store.mark_agent_run_preparing(current.id, queue_check=check)
    row = store.get_event_detail(current.id)
    if case in {"newer", "group"}:
        assert result is None and row["post_ci_skipped_rules"] == ["review"]
        assert row["trigger_count"] == int(case == "group") and store.get_run(current.id)["error_code"] == "cross_scan_deduplicated"
    else:
        assert result is (case not in {"cancelled", "already-started"})
        assert row["post_ci_skipped_rules"] == []
    assert store.get_event_detail(newer.id)["status"] == "pending"


async def test_busy_queue_supersedes_without_waiting_for_slot(configured_app_factory, snapshot_factory, monkeypatch):
    """全局满载期间，新事件可替代同 PR 未启动任务，旧事件不能被当成审核失败重试。"""

    config = configured_app_factory()
    config.runtime.max_concurrent_agents = 1
    # 仅通过执行器的配置检查，不真正启动 CLI。
    config.runtime.codex.execution_mode = "cli"
    config.rules = [review(deduplicate_per_scan="across_scans")]
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    other = event(snapshot_factory, 0, number=8)
    queued_review(store, other)
    assert store.try_acquire_agent_run_capacity(
        other.id, global_limit=1, runtime_limit=2, agent_limit=None, acquire_global=True,
    )[0]
    current = event(snapshot_factory, 1)
    newer = event(snapshot_factory, 2)
    store.enqueue_events([current])
    started = asyncio.Event()
    original = runner.executor._wait_for_run_capacity

    async def wait(*args, **kwargs):
        """模拟刚登记排队就收到另一轮扫描。"""

        store.enqueue_events([newer])
        started.set()
        return await original(*args, **kwargs)

    monkeypatch.setattr(runner.executor, "_wait_for_run_capacity", wait)
    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    invocation = plan_rule_invocations(config.rules, [current])[0]
    assert store.claim_event(current.id, 2)
    store.record_event_dispatches([current.id], [(current.id, invocation.idempotency_key, "review", "code-reviewer")])
    async with asyncio.timeout(3):
        assert await runner._run_agent(invocation) is None
    assert started.is_set()
    assert not store.get_event_detail(current.id)["dispatches"]
    assert store.get_run(other.id)["concurrency_acquired"] == 1
