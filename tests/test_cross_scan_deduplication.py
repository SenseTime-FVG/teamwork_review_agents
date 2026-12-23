"""跨轮队列、规则隔离与领取时序回归。"""

import asyncio
import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from teamwork_review_agents.config import PreflightConfig, RuleConfig
from teamwork_review_agents.events import create_manual_replay_event
from teamwork_review_agents.models import AgentResult, ChangeEvent, PreflightResult
from teamwork_review_agents.orchestrator import (
    CycleSummary,
    Orchestrator,
    _post_ci_check,
    plan_rule_invocations,
)
from teamwork_review_agents.preflight import run_ci_pipeline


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

    async def gate(current, *, event_ids):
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
