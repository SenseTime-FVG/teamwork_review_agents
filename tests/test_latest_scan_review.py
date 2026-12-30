"""模拟多轮扫描和后台交接，使用隔离数据库、真实调度器与本地模型替身。"""

import asyncio
import json
import sys
from contextlib import nullcontext
from unittest.mock import AsyncMock

import pytest

from teamwork_review_agents.codex_model_client import CodexResponsesClient
from teamwork_review_agents.codex_runner import CodexRunner
from teamwork_review_agents.config import PreflightConfig
from teamwork_review_agents.config_manager import ConfigManager
from teamwork_review_agents.models import InvocationContext, PreflightResult
from teamwork_review_agents.model_tools import ModelToolExecutor
from teamwork_review_agents.orchestrator import CycleSummary, Orchestrator, _post_ci_check, plan_rule_invocations
from teamwork_review_agents.preflight import preflight_idempotency_key, run_ci_pipeline
from teamwork_review_agents.runtime import BackgroundRuntime
from teamwork_review_agents.scan_review import watch_review
from teamwork_review_agents.state import RunReservation
from test_cross_scan_deduplication import event, queued_review, review
from test_sub_agent_waiting import executor_harness as executor_harness


@pytest.mark.parametrize("stage", ["preparing", "model", "writing", "between_tools", "manual_cancel"])
async def test_live_review_yields_safely(executor_harness, snapshot_factory, monkeypatch, stage):
    """复现旧任务刚离开排队就出现新提交，正在写入时等待返回，不进入下一条命令。"""

    executor, store, _ = executor_harness
    config = executor.config
    config.runtime.agent_dynamic_concurrency = False
    config.rules = [review(deduplicate_per_scan="across_scans")]
    orch = Orchestrator(config, recover_interrupted=False)
    orch.executor = executor
    old = event(snapshot_factory, 0)
    new = event(snapshot_factory, 1, head_sha="b" * 40)
    store.enqueue_events([old])
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    run_ids = []
    original = executor.execute

    async def inherited(**kwargs):
        """使用测试目录启动真实执行器，不连接平台或创建真实仓库。"""

        async def remember(run):
            run_ids.append(run.run_id)

        return await original(
            **{**kwargs, "task": "测试", "inherit_workspace": True, "parent_workspace": config.repositories[0].workspace},
            run_started_callback=remember,
        )

    async def prepare(*args, **kwargs):
        """在工作区准备阶段等待协作停止。"""

        entered.set()
        while not kwargs["cancel_check"]():
            await asyncio.sleep(0.02)
        from teamwork_review_agents.workspace import WorkspaceCancelled
        raise WorkspaceCancelled("已停止准备")

    async def response(self, payload, **kwargs):
        """用同一轮两个工具调用验证串行写入边界。"""

        calls.append("模型")
        if stage in {"model", "manual_cancel"}:
            entered.set()
            await asyncio.Event().wait()
        return {"output": [
            {"type": "function_call", "call_id": str(i), "name": "execute_command",
             "arguments": json.dumps({"command": f"操作{i}"})} for i in range(2)
        ]}

    async def execute_tool(self, name, arguments, **kwargs):
        """模拟一条已经提交给外部系统的写操作。"""

        calls.append(arguments["command"])
        entered.set()
        if stage == "writing":
            await release.wait()
        elif stage == "between_tools":
            store.enqueue_events([new])
        calls.append("写入完成")
        return {"exit_code": 0, "stdout": "完成"}

    monkeypatch.setattr(executor, "execute", inherited)
    monkeypatch.setattr(CodexResponsesClient, "create_response", response)
    monkeypatch.setattr(ModelToolExecutor, "execute", execute_tool)
    if stage == "preparing":
        monkeypatch.setattr("teamwork_review_agents.executor.prepare_agent_workspace", prepare)
    summary = CycleSummary()
    async with asyncio.timeout(8):
        task = asyncio.create_task(orch._process_resource_events(summary, ("demo", 7)))
        await entered.wait()
        if stage == "manual_cancel":
            assert store.request_cancel_run(run_ids[0])
        if stage != "between_tools":
            store.enqueue_events([new])
        if stage == "writing":
            # 覆盖一次后台复查和一次看门狗轮询。
            await asyncio.sleep(1.1)
            assert not task.done()
            release.set()
        await task
    old_record = store.get_event_detail(old.id)
    run = store.get_run(run_ids[0])
    assert not summary.errors and run["status"] == "cancelled"
    assert not run["concurrency_acquired"] and not run["retryable"]
    assert store.get_event_detail(new.id)["status"] == "pending"
    if stage == "manual_cancel":
        assert run["error_code"] == "administrator_cancelled"
        assert old_record["status"] == "cancelled" and not old_record["post_ci_skipped_rules"]
    else:
        assert old_record["post_ci_skipped_rules"] == ["review"] and old_record["status"] == "completed"
        assert run["error_code"] == "cross_scan_deduplicated"
        assert old_record["agent_deduplicated_count"] == 1
        assert calls == ([] if stage == "preparing" else ["模型"] if stage == "model"
                         else ["模型", "操作0", "写入完成"])


@pytest.mark.parametrize("case", ["reusable_failure", "head", "config", "reuse_then_head", "other_rule"])
async def test_active_ci_turnover(tmp_path, configured_app_factory, snapshot_factory, monkeypatch, case):
    """相同源版本保留一份 CI。变更源版本或命令时协作退出，其他独立规则仍可保留检查。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans", run_preflight=True)]
    if case == "other_rule":
        config.rules.append(review(name="audit", run_preflight=True))
    config.repositories[0].preflight = PreflightConfig(
        enabled=True, cache_enabled=False, cancel_superseded=False, publish_failure_comment=False,
        steps=[{"name": "测试", "command": [sys.executable, "-c",
               "raise SystemExit(1)" if case == "reusable_failure" else "print('ok')"]}],
    )
    orch = Orchestrator(config, recover_interrupted=False)
    store = orch.store
    first = event(snapshot_factory, 0)
    updated = event(snapshot_factory, 1, action="target_commits_changed")
    head = event(snapshot_factory, 2, head_sha="b" * 40)
    calls = []
    agents = []

    async def pipeline(*args, **kwargs):
        """保留真实门禁流程，使用内存取消信号验证不会提前终止可复用检查。"""

        calls.append("运行")
        if len(calls) == 1:
            if case == "config":
                config.repositories[0].preflight.steps[0].command[-1] = "print('updated')"
            store.enqueue_events([head if case in {"head", "other_rule"} else updated])
            if case == "reuse_then_head":
                await asyncio.sleep(1.2)
                assert not kwargs["cancel_check"]()
                store.enqueue_events([head])
            if case in {"head", "config", "reuse_then_head"}:
                async with asyncio.timeout(4):
                    while not kwargs["cancel_check"]():
                        await asyncio.sleep(0.02)
            else:
                await asyncio.sleep(1.15)
                assert not kwargs["cancel_check"]()
        return await run_ci_pipeline(*args, **kwargs)

    async def execute(**kwargs):
        agents.append((kwargs["event"].id, kwargs["rule_name"]))

    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree",
                        lambda *a, **kw: nullcontext(tmp_path))
    monkeypatch.setattr(orch.preflight, "_set_remote_status", AsyncMock(return_value=None))
    monkeypatch.setattr(orch.preflight, "_sync_failure_comment_safely", AsyncMock())
    monkeypatch.setattr("teamwork_review_agents.preflight.run_ci_pipeline", pipeline)
    monkeypatch.setattr(orch.executor, "execute", execute)
    store.enqueue_events([first])
    first_key = preflight_idempotency_key(config, first)
    summary = CycleSummary()
    async with asyncio.timeout(10):
        await orch.process_events(summary)
    assert not summary.errors
    previous = store.get_event_detail(first.id)["preflight"]
    latest = store.get_event_detail(updated.id if case in {"config", "reusable_failure"} else head.id)["preflight"]
    if case == "reusable_failure":
        # 门禁失败时只做一次独立诊断，不得触发任一版审核。
        assert len(calls) == 1 and agents == [(first.id, "CI 失败诊断")] and latest["status"] == "failure"
        assert latest["reused"] and latest["run_id"] == previous["run_id"]
    elif case == "other_rule":
        assert previous["status"] == "success" and (first.id, "audit") in agents
        assert (first.id, "review") not in agents
    else:
        assert previous["status"] == "superseded" and latest["status"] == "success"
        assert store.get_event_detail(first.id)["preflight_replacement_event_id"] == (updated.id if case == "config" else head.id)
        assert not store.load_preflight_result(first_key)
        assert len(calls) == 2 and agents == [(updated.id if case == "config" else head.id, "review")]


async def test_recovery_scans_before_admission(configured_app_factory, snapshot_factory, monkeypatch):
    """交接唤醒和首轮扫描同时到来时，积压事件等本仓库扫描确认后再领取。"""

    config = configured_app_factory()
    runtime = BackgroundRuntime(ConfigManager(config.config_path))
    orch = runtime._orchestrator
    orch.config.rules = [review(deduplicate_per_scan="across_scans")]
    old = event(snapshot_factory, 0)
    new = event(snapshot_factory, 1)
    orch.store.enqueue_events([old])
    runtime.restore_update_state()
    calls = []

    async def scan(provider, repo, batch, summary):
        """仓库扫描返回前主动触发一次分发，验证首轮不会抢跑。"""

        await orch.process_events(CycleSummary())
        assert not calls
        orch.store.enqueue_events([new])
        summary.new_events += 1
        return new.occurred_at

    async def run(invocation, **kwargs):
        calls.append(invocation.events[0].id)

    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    monkeypatch.setattr("teamwork_review_agents.orchestrator.create_provider", lambda *a, **kw: nullcontext(None))
    monkeypatch.setattr(orch, "_scan_repository", scan)
    monkeypatch.setattr(orch, "_run_agent", run)
    runtime._startup_scans.add("demo")
    await runtime._run_scan_cycle()
    assert not runtime.last_error and not runtime._startup_scans
    await orch.process_events(CycleSummary())
    assert calls == [new.id]


async def test_deferred_review_is_settled_before_rechecking_ci(configured_app_factory, snapshot_factory, monkeypatch):
    """复现 #608 交接，首轮扫描已发现新提交时不再领取已过期的审核或重跑旧 CI。"""

    config = configured_app_factory()
    config.rules = [review(deduplicate_per_scan="across_scans", run_preflight=True)]
    config.repositories[0].preflight.enabled = True
    orch = Orchestrator(config, recover_interrupted=False)
    store = orch.store
    old = event(snapshot_factory, 1)
    new = event(snapshot_factory, 2, head_sha="c" * 40)
    key = plan_rule_invocations(config.rules, [old])[0].idempotency_key
    queued_review(store, old, run_id=key)
    store.begin_preflight_run(
        proposed_run_id="original", idempotency_key=preflight_idempotency_key(config, old),
        event_id=old.id, repository_id="demo", number=7, head_sha=old.new.head_sha,
        config_revision="test", max_attempts=1,
    )
    store.finish_preflight_run(PreflightResult(
        run_id="original", repository_id="demo", number=7, head_sha=old.new.head_sha, status="success",
    ))
    assert store.defer_queued_run(key)
    assert store.release_event_after_service_shutdown(old.id, updating=True)
    store.enqueue_events([new])
    async def gate(item, *, event_ids, replacement_check):
        """只有更新版本应进入门禁，实际使用本地替身。"""

        assert item.id == new.id
        store.begin_preflight_run(
            proposed_run_id="new", idempotency_key=preflight_idempotency_key(config, new),
            event_id=item.id, repository_id="demo", number=7, head_sha=item.new.head_sha,
            config_revision="test", max_attempts=1,
        )
        result = PreflightResult(
            run_id="new", repository_id="demo", number=7, head_sha=item.new.head_sha, status="success",
        )
        store.finish_preflight_run(result)
        return result

    monkeypatch.setattr(orch.preflight, "ensure_passed", AsyncMock(side_effect=gate))
    monkeypatch.setattr(orch, "_run_agent", AsyncMock(return_value=None))
    summary = CycleSummary()
    await orch.process_events(summary)
    assert not summary.errors
    assert store.get_run(key)["error_code"] == "cross_scan_deduplicated"
    previous = store.get_event_detail(old.id)
    assert previous["post_ci_skipped_rules"] == ["review"] and previous["status"] == "completed"
    assert previous["preflight"]["run_id"] == "original" and not previous["trigger_count"]
    orch.preflight.ensure_passed.assert_awaited_once()
    orch._run_agent.assert_awaited_once()
    assert orch._run_agent.await_args.args[0].events[0].id == new.id


async def test_cli_finishes_active_tools_before_yielding(
    tmp_path, configured_app_factory, snapshot_factory, monkeypatch,
):
    """CLI 只在所有工具结束后退出，使用独立子进程模拟并行命令和模型等待。"""

    config = configured_app_factory()
    config.runtime.managed_sandbox.enabled = False
    repo = config.repositories[0]
    repo.workspace = tmp_path
    agent = config.agents["code-reviewer"]
    agent.skip_git_repo_check = True
    old, new = event(snapshot_factory, 0), event(snapshot_factory, 1)
    store = Orchestrator(config, recover_interrupted=False).store
    queued_review(store, old)
    tool = tmp_path / "fake-cli"
    tool.write_text(f"""#!{sys.executable}
# 通过 JSONL 和标记文件确认工具收尾，避免靠时间差判断是否被误杀。
import json
import sys
import time
from pathlib import Path
sys.stdin.read()
print(json.dumps({{"type": "turn.started"}}), flush=True)
for kind, key in [("started", "one"), ("started", "two"), ("completed", "one")]:
    print(json.dumps({{"type": "item." + kind, "item": {{"id": key, "type": "command_execution"}}}}), flush=True)
time.sleep(1.6)
Path("done").touch()
print(json.dumps({{"type": "item.completed", "item": {{"id": "two", "type": "command_execution"}}}}), flush=True)
time.sleep(30)
""", encoding="utf-8")
    tool.chmod(0o755)
    config.runtime.codex_binary = str(tool)
    context = InvocationContext(
        config_path=str(config.config_path), current_agent="code-reviewer", run_id=old.id, root_run_id=old.id,
        event=old,
    )

    async def insert_new(stream, kind, data):
        """在第二个工具已经启动后再触发替代。"""

        if kind == "item.started" and data["item"]["id"] == "two":
            store.enqueue_events([new])

    rule = review(deduplicate_per_scan="across_scans")
    run = RunReservation(old.id, old.id, None, 1)
    async with watch_review(store, run, old.id, rule.name, _post_ci_check(rule, old)):
        result = await CodexRunner(config).run(
            run_id=old.id, root_run_id=old.id, parent_run_id=None, agent_name="code-reviewer",
            agent=agent, repository=repo, context=context, prompt="测试", log_callback=insert_new,
        )
    assert (tmp_path / "done").exists()
    assert result.status == "cancelled" and result.error_code == "cross_scan_deduplicated"


@pytest.mark.parametrize("case", ["finished", "same_batch", "incomplete", "manual", "suppressed"])
def test_active_branch_reviews_follow_completed_scan_winners(configured_app_factory, snapshot_factory, case):
    """跨 PR 的较新审核可能已经被领取。失败批次、手动回放和已去重的候选均不参与。"""

    from teamwork_review_agents.events import create_manual_replay_event

    rule = review(deduplicate_target_branch_per_scan="across_scans")
    store = Orchestrator(configured_app_factory(), recover_interrupted=False).store
    old = event(snapshot_factory, 1)
    queued_review(store, old)
    new = event(snapshot_factory, 2, number=8, batch=old.batch_id if case == "same_batch" else None)
    if case == "manual":
        new = create_manual_replay_event(new, batch_id="manual:test")
    store.enqueue_events([new])
    if case == "incomplete":
        with store.connect() as db:
            db.execute("UPDATE event_inbox SET scan_status='failed' WHERE event_id=?", (new.id,))
    if case == "suppressed":
        store.suppress_event_rules([(new.id, rule.name)])
    assert store.claim_event(new.id, 2)
    store.finish_event(new.id)
    key = (old.id, rule.name)
    winners = store.scan_replacements({key: _post_ci_check(rule, old)})
    assert (winners[key].id if winners else None) == (new.id if case == "finished" else None)
