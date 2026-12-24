"""多仓扫描、事件提前分发和本地 CI 详情回归。"""

import asyncio
import json
from contextlib import nullcontext
from datetime import timedelta

import pytest

from teamwork_review_agents.ci_analysis import analyze_test_timings, config_change_reason
from teamwork_review_agents.config import RuleConfig
from teamwork_review_agents.config_manager import ConfigManager
from teamwork_review_agents.models import AgentResult, ChangeEvent, PreflightResult
from teamwork_review_agents.orchestrator import CycleSummary, Orchestrator
from teamwork_review_agents.runtime import BackgroundRuntime


def _event(snapshot_factory, name, repo="demo", batch="scan", number=7):
    """编号越大的事件越新，模拟同一目标分支上不同的 PR。"""

    snap = snapshot_factory(repository_id=repo, provider="github-main", number=number)
    return ChangeEvent(
        id=name, batch_id=batch, type="change_request.commits_changed", old=snap, new=snap,
        provider=snap.provider, repository_id=repo, number=number,
        occurred_at=snap.updated_at + timedelta(seconds=number),
    )


async def test_scan_dispatches_ready_repo_and_keeps_same_scan_together(
    configured_app_factory, snapshot_factory, monkeypatch,
):
    """慢仓只写入部分事件时，快仓已执行，慢仓最终只运行最新 PR。"""

    config = configured_app_factory()
    runtime = BackgroundRuntime(ConfigManager(config.config_path))
    scanner = runtime._orchestrator
    config = scanner.config
    assert config.scanner.max_concurrent_repositories == 2
    config.repositories.extend(config.repositories[0].model_copy(update={"id": name}) for name in ("fast", "broken"))
    config.rules = [RuleConfig(name="review", agents=["code-reviewer"], events=["change_request.commits_changed"],
                               deduplicate_target_branch_per_scan=True)]
    # 使用另一配置实例分发，复现扫描期间热加载配置。
    dispatcher = runtime._new_orchestrator()
    ready, release, ran = asyncio.Event(), asyncio.Event(), asyncio.Event()
    active = peak = 0
    executed = []
    batches = set()

    async def scan(provider, repo, batch, summary):
        """慢仓第二次入库前让出执行权，另一个仓库报错也不影响扫描。"""

        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        batches.add(batch)
        try:
            if repo.id == "broken":
                raise RuntimeError("模拟单仓故障")
            if repo.id == "fast":
                await ready.wait()
            summary.new_events += scanner.store.enqueue_events([_event(snapshot_factory, repo.id, repo.id, batch)])
            summary.snapshots += 1
            if repo.id == "demo":
                ready.set()
                await release.wait()
                summary.new_events += scanner.store.enqueue_events([_event(snapshot_factory, "latest", "demo", batch, 8)])
                summary.snapshots += 1
        finally:
            active -= 1

    async def execute(invocation, **kwargs):
        """不创建真实工作区或模型请求。"""

        name = invocation.events[0].id
        executed.append(name)
        ran.set()
        return AgentResult(run_id=name, root_run_id=name, agent_name="code-reviewer", status="completed")

    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    monkeypatch.setattr("teamwork_review_agents.orchestrator.create_provider", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(scanner, "_scan_repository", scan)
    monkeypatch.setattr(dispatcher, "_run_agent", execute)
    summary, dispatch = CycleSummary(), CycleSummary()
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        scanning = tasks.create_task(scanner.scan(summary))
        await runtime._dispatch_event.wait()
        # 即使只取队首一条，较早写入但尚未扫完的慢仓也不占用领取名额。
        assert scanner.store.pending_event_resources(3, limit=1, scanning=tuple(runtime._scan_barriers)) == [("fast", 7)]
        runtime._dispatch_event.clear()
        tasks.create_task(dispatcher.process_events(dispatch))
        await ran.wait()
        assert executed == ["fast"] and not scanning.done()
        release.set()
    # 若快仓提前处理完退出，慢仓完成时的通知保证还有一次领取机会。
    assert runtime._dispatch_event.is_set()
    await dispatcher.process_events(dispatch)
    assert executed == ["fast", "latest"] and not dispatch.errors
    assert not runtime._scan_barriers and len(batches) == 1 and peak == 2
    assert (summary.repositories, summary.snapshots, summary.new_events) == (3, 3, 3)
    assert len(summary.errors) == 1 and "broken" in summary.errors[0]
    assert scanner.store.get_event_detail("demo")["unmatched_reason"] == "scan_deduplicated"


async def test_cancel_serial_scan_releases_waiters(configured_app_factory, monkeypatch):
    """并发上限为一时取消慢仓，尚在等待配额的仓库不能提前进入。"""

    config = configured_app_factory()
    config.scanner.max_concurrent_repositories = 1
    config.repositories.append(config.repositories[0].model_copy(update={"id": "other"}))
    runner = Orchestrator(config, recover_interrupted=False)
    started = asyncio.Event()

    async def wait(*args):
        """阻塞首个仓库，测试被取消时的清理。"""

        started.set()
        await asyncio.Event().wait()

    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    monkeypatch.setattr("teamwork_review_agents.orchestrator.create_provider", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(runner, "_scan_repository", wait)
    job = asyncio.create_task(runner.scan(CycleSummary()))
    await asyncio.wait_for(started.wait(), 2)
    barrier, = runner._scan_barriers.values()
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert barrier.is_set() and not runner._scan_barriers


def test_runner_reported_timings_only():
    """跨块颜色、并行分片和慢用例只返回文件、计时与次数，不带测试参数。"""

    logs = (
        "[甲] --shard=1/2: running 77/154 test files\nci/start.test.ts:\n"
        "[乙] --shard=2/2: running 77/154 test files\nother.test.ts:\n"
        "(fail) secret [50ms]\nRan 22 tests across 77 files. [220ms]\n"
        "[甲] (pass) secret [1250ms]\n(pass) secret [0.25s]\nRan 90 tests across 77 files. [10.21s]\n"
        "Ran 7 tests across 3 files. [8.12s]\n"
        "\x1b[31m1.30s call tests/test_main.py::test_any[secret]\x1b[0m\n"
        "1.50s setup tests/test_main.py::test_any\n2.50s call ../bad.py::secret\n"
        + "x" * 5000 + "4.99s call tests/bad.py::secret\n"
        "9.80s call /local/private.py::secret"
    )
    result = analyze_test_timings((logs[i:i + 7] for i in range(0, len(logs), 7)), {"甲", "乙"})
    assert [(s["index"], s["seconds"], s["step"]) for s in result["shards"]] == [(2, 0.22, "乙"), (1, 10.21, "甲")]
    assert [(f["path"], f["samples"], f["seconds"]) for f in result["slow_files"]] == [
        ("tests/test_main.py", 2, 2.8), ("ci/start.test.ts", 2, 1.5), ("other.test.ts", 1, 0.05),
    ]
    assert "secret" not in json.dumps(result)
    assert [f["shard"] for f in result["slow_files"]] == ["", "1/2", "2/2"]
    assert not analyze_test_timings(["无报告\nRan 5 tests across 3 files. [6s]"], set())
    many = analyze_test_timings((f"{n}.10s call tests/t{n}.py::test\n" for n in range(30)), set())
    assert len(many["slow_files"]) == 10 and many["slow_files"][0]["path"] == "tests/t29.py"


def test_detail_analyzes_history_only_on_demand(configured_app_factory, snapshot_factory, monkeypatch):
    """旧记录无需回填，复用事件不继承原始新执行原因，实时读取不重复扫描日志。"""

    store = Orchestrator(configured_app_factory(), recover_interrupted=False).store
    store.enqueue_events([_event(snapshot_factory, name) for name in ("first", "second", "later", "new")])
    for revision, env in (("old", {}), ("current", {"WORKERS": "private"})):
        store.save_config_version(revision, json.dumps({
            "repositories": [{"id": "demo", "preflight": {"environment": env}}],
        }), "test")

    def begin(name, head="a", revision="current"):
        """模拟创建一次有效配置下的新门禁。"""

        store.begin_preflight_run(proposed_run_id=name, idempotency_key=name, event_id=name,
                                  repository_id="demo", number=7, head_sha=head,
                                  config_revision=revision, max_attempts=2)

    begin("first", revision="old")
    assert store.get_event_detail("first")["preflight"]["reuse_reason"] == "no_history"
    store.finish_preflight_run(PreflightResult(run_id="first", repository_id="demo", head_sha="a", status="success"))
    begin("second")
    assert store.get_event_detail("second")["preflight"]["reuse_reason"] == "environment_changed"
    store.append_preflight_log("second", stream="stdout", event_type="output", payload="1.20s call tests/a.py::x")
    assert "test_timings" not in store.get_preflight_run("second", include_history=True)
    store.finish_preflight_run(PreflightResult(run_id="second", repository_id="demo", head_sha="a", status="success"))
    store.link_events_to_preflight(["later"], "second", reused=True)
    assert store.get_event_detail("later")["preflight"]["reuse_reason"] == "reused"
    assert "test_timings" not in store.get_preflight_run("second")
    detail = store.get_preflight_run("second", include_history=True)
    assert detail["reuse_reason"] == "environment_changed" and "private" not in json.dumps(detail)
    assert detail["test_timings"]["slow_files"][0]["seconds"] == 1.2
    monkeypatch.setattr(store, "iter_preflight_output", lambda _: pytest.fail("不应重复读取日志"))
    assert store.get_preflight_run("second", include_history=True)["test_timings"] == detail["test_timings"]
    begin("new", head="b")
    assert store.get_event_detail("new")["preflight"]["reuse_reason"] == "source_changed"
    store.create_manual_preflight_run(run_id="manual", repository_id="demo", config_revision="current")
    assert store.get_preflight_run("manual", include_history=True)["reuse_reason"] == "manual"
    assert config_change_reason("demo", ["bad: [", "unknown"]) == "no_match"
    assert config_change_reason("demo", []) == "no_match"


def test_config_reason_normalizes_defaults_and_ignores_unrelated_changes():
    """补齐默认值和调整诊断开关不应被解释成检查配置变化。"""

    def version(**settings):
        """只保留比较需要的仓库片段。"""

        return json.dumps({"repositories": [{"id": "demo", "preflight": settings}]})

    initial = version(environment={"X": "1"})
    same = version(environment={"X": {"value": "1"}}, timeout_seconds=1800, failure_diagnosis_enabled=False)
    assert config_change_reason("demo", [initial, same]) == "no_match"
    assert config_change_reason("demo", [version(), version(timeout_seconds=90)]) == "settings_changed"
    changed = version(steps=[{"name": "检查", "command": ["test"]}])
    assert config_change_reason("demo", [version(), changed]) == "steps_changed"
    assert config_change_reason("other", [version(), changed]) == "no_match"
