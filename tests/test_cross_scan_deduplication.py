"""跨轮队列、规则隔离与领取时序回归。"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from teamwork_review_agents.config import RuleConfig
from teamwork_review_agents.events import create_manual_replay_event
from teamwork_review_agents.models import AgentResult, ChangeEvent, PreflightResult
from teamwork_review_agents.orchestrator import (
    CycleSummary,
    Orchestrator,
    plan_rule_invocations,
)


def event(snapshot_factory, index, *, batch=None, action="commits_changed", **changes):
    """同源批次可以有多条平台活动，用不同批次复现排队。"""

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


def test_mixed_scopes_and_late_activity(snapshot_factory):
    """单轮分支键不能跨批次串联，旧提交时间的补采活动也不能选中旧源版本。"""

    rule = review(deduplicate_per_scan="across_scans", deduplicate_target_branch_per_scan=True)
    records = [event(snapshot_factory, 5), event(snapshot_factory, 1, number=8),
               event(snapshot_factory, 2, batch="current"), event(snapshot_factory, 3, batch="current")]
    assert [i.events[0].id for i in plan_rule_invocations([rule], records)] == ["event-1", "event-3"]


async def test_merge_waiters_while_ci_is_running(configured_app_factory, snapshot_factory, monkeypatch):
    """新一轮只替代仍排队的中间批次，前一批在途 CI 和后续 Agent 正常完成。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans", run_preflight=True)]
    config.repositories[0].preflight.enabled = True
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    started, release = asyncio.Event(), asyncio.Event()
    checks, agents = [], []

    async def gate(current, *, event_ids):
        """第一批 CI 阻塞期间继续让调度器观察新增队列。"""

        checks.append(current.id)
        if len(checks) == 1:
            started.set()
            await release.wait()
        store.begin_preflight_run(
            proposed_run_id=current.id, idempotency_key=current.id, event_id=current.id,
            event_ids=event_ids, repository_id="demo", number=7,
            head_sha=current.new.head_sha, config_revision="test", max_attempts=1,
        )
        result = PreflightResult(run_id=current.id, repository_id="demo", number=7,
                                 head_sha=current.new.head_sha, status="success")
        store.finish_preflight_run(result)
        return result

    async def execute(**kwargs):
        """记录真正通过门禁的事件。"""

        agents.append(kwargs["event"].id)
        return AgentResult(run_id=agents[-1], root_run_id=agents[-1], agent_name="code-reviewer", status="completed")

    monkeypatch.setattr(runner.preflight, "ensure_passed", gate)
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
            assert checks == ["event-0"] and not agents
        finally:
            release.set()
            await task
    assert checks == agents == ["event-0", "event-2"]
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


async def test_recheck_at_claim_before_start(configured_app_factory, snapshot_factory, monkeypatch):
    """队列读取之后、领取之前到达的新事件也应替换旧事件。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans")]
    runner = Orchestrator(config, recover_interrupted=False)
    store = runner.store
    store.enqueue_events([event(snapshot_factory, 0)])
    tip = store.inbox_tip()
    store.enqueue_events([event(snapshot_factory, 1)])
    assert store.claim_event_batch(["event-0"], 1, expected_tip=tip) is None
    assert store.get_event_detail("event-0")["attempts"] == 0
    calls = []

    async def execute(**kwargs):
        """只允许最新一条获得执行机会。"""

        calls.append(kwargs["event"].id)

    monkeypatch.setattr(runner.executor, "execute", execute)
    await runner.process_events(CycleSummary())
    assert calls == ["event-1"]
