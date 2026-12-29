"""从复用事件强制重跑 CI，保留历史并验证后续复用。"""

import subprocess
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from fastapi.testclient import TestClient

from teamwork_review_agents import workspace
from teamwork_review_agents.events import create_manual_replay_event, detect_events
from teamwork_review_agents.models import AgentResult, PreflightResult
from teamwork_review_agents.orchestrator import CycleSummary, Orchestrator
from teamwork_review_agents.preflight import preflight_idempotency_key
from teamwork_review_agents.webapp import create_app


@pytest.fixture
def rerun_case(request, tmp_path, configured_app_factory, snapshot_factory, monkeypatch):
    """构造一次失败及一次复用，只有本地计数命令真实执行。"""

    provider = getattr(request, "param", "gitlab-main")
    snapshot = snapshot_factory(provider=provider)
    event = detect_events(None, snapshot, emit_initial=True)[0]
    path = configured_app_factory().config_path
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    counter = tmp_path / "counter"
    command = [sys.executable, "-c", f"open({str(counter)!r}, 'a').write('1')"]
    document["repositories"][0].update(provider=provider, preflight={
        "enabled": True, "failure_diagnosis_enabled": False, "publish_failure_comment": False,
        "steps": [{"name": "tests", "command": command}],
    })
    document["rules"] = [
        {"name": "review", "events": [event.type], "agents": ["code-reviewer"], "run_preflight": True},
        {"name": "other", "events": [event.type], "agents": ["security-reviewer"], "run_preflight": False},
    ]
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    app = create_app(path, start_scheduler=False)
    manager = app.state.config_manager
    config, store = manager.config, manager.store
    monkeypatch.setattr(app.state.runtime, "dispatch_events_now", Mock())
    monkeypatch.setenv(config.providers[provider].token_env, "test-token")

    @contextmanager
    def worktree(*args, **kwargs):
        """隔离仓库准备，避免访问远端。"""

        yield tmp_path

    remote = AsyncMock()
    remote.__aenter__.return_value = remote
    remote.get_json.return_value = (
        {"state": "open", "head": {"sha": snapshot.head_sha}} if provider == "github-main"
        else {"state": "opened", "sha": snapshot.head_sha}
    )
    remote.set_commit_status.return_value = None
    monkeypatch.setattr("teamwork_review_agents.preflight.create_provider", lambda *a, **kw: remote)
    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree", worktree)
    store.save_snapshot_and_events(snapshot, [event])
    store.begin_preflight_run(
        proposed_run_id="old", idempotency_key=preflight_idempotency_key(config, event),
        event_id=event.id, repository_id="demo", number=7, head_sha=snapshot.head_sha,
        config_revision=config.revision, max_attempts=3,
    )
    store.finish_preflight_run(PreflightResult(
        run_id="old", repository_id="demo", number=7, head_sha=snapshot.head_sha,
        status="failure", failed_step="tests", exit_code=1, output="旧日志",
    ))
    store.mark_preflight_status_published("old")
    store.finish_event(event.id)
    manual = create_manual_replay_event(event)
    store.enqueue_events([manual])
    store.link_events_to_preflight([manual.id], "old", reused=True)
    store.finish_event(manual.id)
    with TestClient(app) as client:
        yield SimpleNamespace(
            config=config, store=store, client=client, counter=counter, snapshot=snapshot,
            url=f"/api/events/{manual.id}/preflight/rerun", manual=manual, event=event, remote=remote,
        )


@pytest.mark.parametrize("rerun_case", ["github-main", "gitlab-main"], indirect=True)
async def test_force_preflight_once_and_reuse_new_result(rerun_case):
    """复用事件可重跑，原记录不变，事件重试和后续重放不再执行命令。"""

    case = rerun_case
    response = case.client.post(case.url, json={"run_id": "old"})
    assert response.status_code == 202, response.text
    new_id = response.json()["event_id"]
    assert case.client.post(case.url, json={"run_id": "old"}).status_code == 409
    # 从原事件发出相同请求也要去重。
    original = f"/api/events/{case.event.id}/preflight/rerun"
    assert case.client.post(original, json={"run_id": "old"}).status_code == 409
    runner = Orchestrator(case.config, recover_interrupted=False)
    runner._run_agent = AsyncMock(return_value=AgentResult(
        run_id="review", root_run_id="review", agent_name="code-reviewer", status="completed",
    ))
    await runner.process_events(CycleSummary())
    detail = case.store.get_event_detail(new_id)
    ci = detail["preflight"]
    assert ci and ci["status"] == "success" and not ci["reused"], detail
    assert ci["run_id"] != "old" and ci["reuse_reason"] == "forced"
    runner._run_agent.assert_awaited_once()
    assert runner._run_agent.call_args.args[0].rule.name == "review"
    assert case.store.get_preflight_run("old")["output"] == "旧日志"
    assert case.store.get_event_detail(case.manual.id)["preflight"]["run_id"] == "old"
    assert case.client.post(case.url, json={"run_id": "old"}).status_code == 409
    forced = case.store.load_event(new_id)
    ordinary = create_manual_replay_event(forced)
    assert ordinary.preflight_rerun_of is None
    case.store.enqueue_events([ordinary])
    for event in (forced, ordinary):
        result = await runner.preflight.ensure_passed(event)
        assert result.reused and result.run_id == ci["run_id"]
    assert case.counter.read_text() == "1"
    # 只有真正检出重跑时才查询平台，复用和普通重放不受影响。
    case.remote.get_json.assert_awaited_once_with(
        "repos/owner/demo/pulls/7" if case.snapshot.provider == "github-main"
        else "projects/owner%2Fdemo/merge_requests/7"
    )
    assert case.store.get_event_detail(new_id)["preflight"]["reuse_reason"] == "forced"
    assert "已变化" in case.store.get_event_detail(case.manual.id)["preflight"]["rerun_blocked_reason"]


def test_force_preflight_rejects_stale_and_unrelated_requests(rerun_case):
    """关闭或更新后不能用历史页面重跑，也不允许伪造关联。"""

    case = rerun_case
    assert case.client.post(case.url, json={"run_id": "other"}).status_code == 409
    for changes in ({"state": "closed"}, {"head_sha": "b" * 40}):
        case.store.save_snapshot_and_events(case.snapshot.model_copy(update=changes), [])
        assert "源提交" in case.store.get_event_detail(case.manual.id)["preflight"]["rerun_blocked_reason"]
        response = case.client.post(case.url, json={"run_id": "old"})
        assert response.status_code == 409 and "源提交" in response.text
    assert not case.store.pending_events()


@pytest.mark.parametrize("rerun_case", ["github-main", "gitlab-main"], indirect=True)
@pytest.mark.parametrize(("head", "expected"), [
    pytest.param("b" * 40, "superseded", id="advanced"),
    pytest.param(None, "error", id="fetch-failed"),
    pytest.param("invalid", "error", id="invalid-ref"),
])
async def test_force_preflight_checks_fetched_head_before_publishing(rerun_case, monkeypatch, head, expected):
    """扫描器仍记录旧 SHA，检出时发现新提交或无法确认引用都不能执行旧版。"""

    case = rerun_case
    response = case.client.post(case.url, json={"run_id": "old"})
    assert response.status_code == 202
    repository = case.config.repositories[0]
    provider = case.config.providers[repository.provider]
    # 是否在运行中监视新提交，不影响强制重跑在检出时的校验。
    repository.preflight.cancel_superseded = provider.kind == "github"
    source, _ = workspace.change_request_ref(provider, case.snapshot.number)
    commands = []

    def git(args, **kwargs):
        """本地对象始终可用，只有本次平台引用抓取和读取结果会变化。"""

        commands.append(args[2:])
        failed = head is None and args[2] == "fetch" and source in args[-1]
        output = head if args[2] == "rev-parse" else ""
        return subprocess.CompletedProcess(args, int(failed), stdout=output or "", stderr="")

    monkeypatch.setattr(workspace, "ensure_repository_workspace", lambda *a, **kw: repository.workspace)
    monkeypatch.setattr(workspace, "_run_git", git)
    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree",
                        workspace.temporary_change_request_worktree)
    runner = Orchestrator(case.config, recover_interrupted=False)
    runner._run_agent = AsyncMock()
    await runner.process_events(CycleSummary())
    detail = case.store.get_event_detail(response.json()["event_id"])
    ci = detail["preflight"]
    assert ci["status"] == expected
    assert ("已被后续提交取代" if expected == "superseded" else "无法确认") in ci["error"]
    assert any(cmd[0] == "fetch" and source in cmd[-1] for cmd in commands)
    assert not any(cmd[0] in {"cat-file", "update-ref", "worktree"} for cmd in commands)
    assert not case.counter.exists() and case.store.get_preflight_run("old")["output"] == "旧日志"
    assert not case.store.get_preflight_log_delivery(ci["run_id"])
    runner._run_agent.assert_not_awaited()
    case.remote.get_json.assert_not_awaited()
    case.remote.set_commit_status.assert_not_awaited()
    case.remote.create_change_request_comment.assert_not_awaited()


@pytest.mark.parametrize("rerun_case", ["github-main", "gitlab-main"], indirect=True)
@pytest.mark.parametrize("scenario", ["closed", "merged", "advanced", "invalid", "unavailable"])
async def test_force_preflight_verifies_live_request_before_publishing(rerun_case, scenario):
    """扫描快照和刚检出的引用均未变化时，平台仍可能已关闭请求或更新源提交。"""

    case = rerun_case
    github = case.snapshot.provider == "github-main"
    case.config.repositories[0].preflight.cancel_superseded = github
    response = case.client.post(case.url, json={"run_id": "old"})
    assert response.status_code == 202
    event_id = response.json()["event_id"]
    detail = case.remote.get_json.return_value
    if scenario == "unavailable":
        # 第一次查询超时，调度器自动重试时请求已关闭。
        case.remote.get_json.side_effect = [TimeoutError("平台查询超时"), {**detail, "state": "closed"}]
    elif scenario in {"advanced", "invalid"}:
        source = detail["head"] if github else detail
        source["sha"] = "b" * 40 if scenario == "advanced" else "invalid"
    elif scenario == "merged" and github:
        detail.update(state="closed", merged=True)
    else:
        detail["state"] = scenario
    runner = Orchestrator(case.config, recover_interrupted=False)
    runner._run_agent = AsyncMock()
    await runner.process_events(CycleSummary())
    ci = case.store.get_event_detail(event_id)["preflight"]
    assert ci["status"] == ("error" if scenario == "invalid" else "superseded")
    if scenario in {"closed", "merged", "unavailable"}:
        assert "已关闭或合并" in ci["error"]
    attempts = {"invalid": case.config.runtime.event_retry_count + 1, "unavailable": 2}.get(scenario, 1)
    assert case.remote.get_json.await_count == attempts
    runner._run_agent.assert_not_awaited()
    case.remote.set_commit_status.assert_not_awaited()
    case.remote.create_change_request_comment.assert_not_awaited()
    assert not case.counter.exists() and not case.store.get_preflight_log_delivery(ci["run_id"])

    if scenario == "closed":
        # 同一提交重新打开后，失效的重跑记录不能占住普通 CI 的复用键。
        detail["state"] = "open" if github else "opened"
        reopened = case.event.model_copy(update={"id": "reopened", "type": "change_request.reopened"})
        case.store.enqueue_events([reopened])
        result = await runner.preflight.ensure_passed(reopened)
        assert result.status == "success" and not result.reused and case.counter.read_text() == "1"
        assert case.store.get_event_detail(event_id)["preflight"]["status"] == "superseded"
        case.remote.get_json.assert_awaited_once()


async def test_force_preflight_rechecks_queued_target(rerun_case):
    """请求入队后 MR 关闭时，不能替换旧结果、执行命令或启动审核。"""

    case = rerun_case
    response = case.client.post(case.url, json={"run_id": "old"})
    assert response.status_code == 202
    case.store.save_snapshot_and_events(case.snapshot.model_copy(update={"state": "closed"}), [])
    runner = Orchestrator(case.config, recover_interrupted=False)
    runner._run_agent = AsyncMock()
    await runner.process_events(CycleSummary())
    detail = case.store.get_event_detail(response.json()["event_id"])
    assert detail["status"] == "failed" and not detail["retryable"]
    assert detail["preflight"] is None and not case.counter.exists()
    runner._run_agent.assert_not_awaited()
    key = preflight_idempotency_key(case.config, case.event)
    assert case.store.load_preflight_result(key).run_id == "old"
