"""GitHub 完整日志、平台链接、异步终态和断点恢复的隔离回归测试。"""

from __future__ import annotations

import asyncio
import hashlib
import html
import io
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from teamwork_review_agents.config import EnvironmentVariable, PreflightConfig
from teamwork_review_agents.ci_diagnosis import diagnose_ci_failure
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.github_artifact_scope import upgrade_artifact_scopes
from teamwork_review_agents.github_ci_logs import ARTIFACT_LAYOUT, _escaped_log_parts, _reports
from teamwork_review_agents.managed_comments import (
    GITHUB_COMMENT_BODY_BYTES, ManagedCommentService, comment_body_byte_limit,
)
from teamwork_review_agents.models import AgentResult, CommitStatusTarget, PreflightResult, stable_hash
from teamwork_review_agents.preflight import PreflightExecutor, StepExecutionOutcome
from teamwork_review_agents.preflight_log_worker import MAX_DELIVERY_ATTEMPTS, PreflightLogWorker
from teamwork_review_agents.providers.base import ProviderCommentTooLong, ProviderError
from teamwork_review_agents.providers.github import GitHubProvider
from teamwork_review_agents.state import StateStore


@pytest.fixture
def github_logs(configured_app_factory, snapshot_factory, monkeypatch):
    """使用内存平台替身，记录评论正文、原生链接和状态写回顺序。"""

    config = configured_app_factory()
    repository = config.repositories[0]
    repository.preflight.publish_failure_comment = True
    repository.environment["PRIVATE_VALUE"] = EnvironmentVariable(value="split-private-secret", secret=True)
    monkeypatch.setenv("GITHUB_TOKEN", "provider-secret")
    store = StateStore(config.database.path)
    store.initialize()
    web_url = "https://github.com/owner/demo/pull/7"
    snapshot = snapshot_factory(provider="github-main", web_url=web_url)
    event = detect_events(None, snapshot, emit_initial=True)[0]
    store.save_snapshot_and_events(snapshot, [event])
    store.begin_preflight_run(
        proposed_run_id="ci-github", idempotency_key="ci-github", event_id=event.id,
        repository_id=repository.id, number=7, head_sha=snapshot.head_sha,
        config_revision=config.revision, max_attempts=3,
    )
    result = PreflightResult(
        run_id="ci-github", repository_id=repository.id, number=7, head_sha=snapshot.head_sha,
        status="failure", failed_step="tests", exit_code=1, output="失败末尾输出",
    )
    store.finish_preflight_run(result)
    full_output = "完整中文😀 & < > </pre></details>\n" * 4000
    for chunk in ("日志开头 split-private-", "secret\n" + full_output, "日志结束 provider-secret"):
        store.append_preflight_log(result.run_id, stream="stdout", event_type="output", payload=chunk)
    comments: dict[str, str] = {}
    created: list[str] = []

    async def create(_repository, _number, body):
        """递增远端评论 ID，不因内容相同而自动去重。"""

        comment_id = str(len(created) + 1)
        created.append(comment_id)
        comments[comment_id] = body
        return comment_id

    async def update(_repository, comment_id, body, **_kwargs):
        """远端删除由缺失响应表示，其余更新保留原评论位置。"""

        if comment_id not in comments:
            return False
        comments[comment_id] = body
        return True

    async def delete(_repository, comment_id, **_kwargs):
        """删除远端受管日志评论，用于验证旧版目录收敛。"""

        comments.pop(comment_id, None)

    artifacts: dict[str, str] = {}
    artifact_urls: dict[str, str] = {}

    async def put(_repository, number, *, name, body, head_sha):
        """模拟按名称更新并返回 PR 内编号，记录完整 HTML 供校验。"""

        assert number == 7 and head_sha == result.head_sha
        artifacts[name] = body
        return artifact_urls.setdefault(name, f"{web_url}/artifacts/{len(artifact_urls) + 1}")

    async def delete_artifact(repository, number, *, url):
        """模拟按永久编号清理，已删除的编号不再分配给其他分卷。"""

        assert repository.id == "demo" and number == 7
        name = next(key for key, link in artifact_urls.items() if link == url)
        artifacts.pop(name, None)

    remote = AsyncMock()
    remote.config = config.providers[repository.provider]
    remote.put_ci_artifact.side_effect = put
    remote.delete_ci_artifact.side_effect = delete_artifact
    remote.__aenter__.return_value = remote
    remote.create_change_request_comment.side_effect = create
    remote.update_change_request_comment.side_effect = update
    remote.delete_change_request_comment.side_effect = delete
    remote.change_request_comment_url.side_effect = lambda _r, _n, cid: f"{web_url}#issuecomment-{cid}" if cid in comments else None
    remote.set_commit_status.return_value = CommitStatusTarget(
        project=repository.project, sha=result.head_sha, github_status_id=101,
    )
    remote.owns_commit_status.return_value = True
    for module in ("preflight", "managed_comments"):
        monkeypatch.setattr(f"teamwork_review_agents.{module}.create_provider", lambda *_a, **_kw: remote)
    return SimpleNamespace(
        config=config, repository=repository, store=store, result=result, remote=remote,
        web_url=web_url, comments=comments, created=created, full_output=full_output,
        artifacts=artifacts, put=put, event=event,
    )


@pytest.mark.parametrize("second_state", ["success", "failure"])
async def test_delayed_github_report_keeps_other_pr_status(github_logs, second_state):
    """两个 PR 共享同一 SHA。后写入的终态即使同为失败，也不能被旧报告替换。"""

    case = github_logs
    executor = PreflightExecutor(case.config, case.store)
    statuses = []

    async def publish(repository, sha, *, state, context, **kwargs):
        """模拟 GitHub 每次 POST 都追加一条状态，最新记录排在最前。"""

        status_id = len(statuses) + 1
        statuses.insert(0, {"context": context.upper(), "id": status_id, "state": state})
        return CommitStatusTarget(project=repository.project, sha=sha, github_status_id=status_id)

    async def read(path, *, params):
        """共享状态列表的第二页才有同名检查。"""

        assert path == f"repos/{case.repository.project}/commits/{case.result.head_sha}/statuses"
        return [{"context": "other"}] * 100 if params["page"] == 1 else statuses

    case.remote.set_commit_status.side_effect = publish
    case.remote.get_json.side_effect = read
    case.remote.owns_commit_status = GitHubProvider.owns_commit_status.__get__(case.remote)
    await executor._publish_terminal_result(case.repository, case.result)
    other = case.event.current_snapshot.model_copy(update={
        "number": 8, "web_url": "https://github.com/owner/demo/pull/8",
    })
    event = detect_events(None, other, emit_initial=True)[0]
    case.store.save_snapshot_and_events(other, [event])
    case.store.begin_preflight_run(
        proposed_run_id="pr8", idempotency_key="pr8", event_id=event.id, repository_id=case.repository.id,
        number=8, head_sha=other.head_sha, config_revision=case.config.revision, max_attempts=3,
    )
    result = case.result.model_copy(update={"run_id": "pr8", "number": 8, "status": second_state})
    case.store.finish_preflight_run(result)
    # 仅写入 PR 8 的共享门禁，独立推进 PR 7 的后台投递。
    await executor._set_remote_status(
        case.repository, other.head_sha, state=second_state, description="PR 8", run_id=result.run_id, number=8,
    )
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    assert [item["state"] for item in reversed(statuses)] == ["failure", second_state]
    assert case.remote.get_json.await_count == 2
    assert case.artifacts and "/artifacts/" in case.comments["1"]
    assert case.store.get_preflight_run(case.result.run_id)["log_delivery"]["status"] == "completed"


@pytest.mark.parametrize("status_id", [None, 101])
async def test_github_link_requires_owned_id_and_saves_replacement(github_logs, status_id):
    """无 ID 的旧状态只发报告，仍持有的状态补链后保存新 ID。"""

    case = github_logs
    original = case.remote.set_commit_status.return_value
    case.remote.set_commit_status.return_value = original.model_copy(update={"github_status_id": status_id})
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    case.remote.set_commit_status.return_value = original.model_copy(update={"github_status_id": 102})
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    run = case.store.get_preflight_run(case.result.run_id)
    assert run["log_delivery"]["status"] == "completed" and case.artifacts
    if status_id is None:
        case.remote.owns_commit_status.assert_not_awaited()
        case.remote.set_commit_status.assert_awaited_once()
    else:
        case.remote.owns_commit_status.assert_awaited_once_with(
            case.repository, case.result.head_sha, case.repository.preflight.status_context, 101, "failure",
        )
        assert run["remote_status_target"]["github_status_id"] == 102


async def test_github_status_lookup_failure_rechecks_before_retry(github_logs):
    """查询超时不能盲写。重试发现门禁已易主时只保留当前 PR 的报告。"""

    case = github_logs
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    case.remote.owns_commit_status.side_effect = [TimeoutError("查询超时"), False]
    worker = PreflightLogWorker(lambda: case.config, case.store)
    await worker.drain()
    case.remote.set_commit_status.assert_awaited_once()
    assert case.store.get_preflight_log_delivery(case.result.run_id)["status"] == "queued"
    case.store.update_preflight_log_delivery(case.result.run_id, 1, status="queued", attempts=1)
    await worker.drain()
    case.remote.set_commit_status.assert_awaited_once()
    case.remote.put_ci_artifact.assert_awaited_once()
    assert case.store.get_preflight_log_delivery(case.result.run_id)["status"] == "completed"


@pytest.mark.parametrize("mode", ["comments", "artifacts", "new-head", "diagnosis"])
async def test_shared_status_reports_only_this_pr_after_last_error(github_logs, monkeypatch, mode):
    """PR 8 已成功，PR 7 同提交无法启动命令。报告按当前尝试发布，不改写 PR 8 的门禁。"""

    case = github_logs
    case.config.runtime.event_retry_count = 1
    case.repository.preflight = PreflightConfig(
        enabled=True, cache_enabled=False, publish_failure_comment=mode != "artifacts",
        failure_diagnosis_enabled=mode == "diagnosis", steps=[{"name": "检查", "command": ["test-ci"]}],
    )
    snap = case.event.current_snapshot
    other = snap.model_copy(update={"number": 8, "web_url": "https://github.com/owner/demo/pull/8"})
    event = detect_events(None, other, emit_initial=True)[0]
    case.store.save_snapshot_and_events(other, [event])
    executor = PreflightExecutor(case.config, case.store)

    async def run(*args, scope, **kwargs):
        """运行前已完成共享状态判定，模拟只有当前 PR 的进程启动失败。"""

        if scope[0] == 8:
            return StepExecutionOutcome(status="success")
        raise FileNotFoundError("命令无法启动 provider-secret")

    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree",
                        lambda *args, **kwargs: nullcontext(case.repository.workspace))
    monkeypatch.setattr("teamwork_review_agents.preflight.run_ci_pipeline", run)
    assert (await executor.ensure_passed(event)).status == "success"
    assert case.remote.set_commit_status.await_args.kwargs["state"] == "success"
    case.remote.set_commit_status.reset_mock()

    retry = await executor.ensure_passed(case.event)
    assert retry.status == "error" and not retry.github_report_only
    assert not case.store.get_preflight_log_delivery(retry.run_id) and not case.created
    result = await executor.ensure_passed(case.event)
    assert result.status == "error" and result.run_id == retry.run_id and result.github_report_only
    assert not result.status_published and result.remote_status_target is None
    assert case.store.get_preflight_log_delivery(result.run_id)["ci_attempt"] == 2
    assert case.created == ([] if mode == "artifacts" else ["1"])
    if mode == "new-head":
        case.store.save_snapshot_and_events(snap.model_copy(update={"head_sha": "c" * 40}), [])
    # 重建工作器，不能依赖创建 CI 的进程内标记。
    store = StateStore(case.config.database.path)
    store.initialize()
    worker = PreflightLogWorker(lambda: case.config, store)
    await worker.drain()
    if mode == "diagnosis":
        diagnosis = SimpleNamespace(execute=AsyncMock(return_value=AgentResult(
            run_id="diagnosis", root_run_id="diagnosis", agent_name="ci-failure-diagnoser",
            status="completed", final_message="诊断结果：缺少运行工具",
        )))
        assert await diagnose_ci_failure(case.config, store, diagnosis, case.event, result)
        assert "缺少运行工具" in case.comments["1"]
    current = store.get_preflight_run(result.run_id)
    assert current["status"] == "error" and not current["status_published"]
    case.remote.set_commit_status.assert_not_awaited()
    if mode == "new-head":
        assert current["log_delivery"]["status"] == "obsolete" and not case.artifacts
        return
    assert current["log_delivery"]["status"] == "completed"
    case.remote.put_ci_artifact.assert_awaited_once()
    assert "provider-secret" not in next(iter(case.artifacts.values()))
    if mode == "artifacts":
        assert not case.created
    else:
        assert case.created == ["1"] and case.remote.create_change_request_comment.await_args.args[1] == 7
        assert "命令无法启动" in case.comments["1"] and "provider-secret" not in case.comments["1"]
        assert case.web_url + "/artifacts/1" in case.comments["1"]


@pytest.mark.parametrize("status", ["failure", "timed_out"])
async def test_github_terminal_precedes_artifact_publication(github_logs, status):
    """报告上传再慢也先回写 CI 终态，完整 Unicode 日志及报告均留在 GitHub。"""

    case = github_logs
    case.result = case.result.model_copy(update={"status": status})
    case.store.finish_preflight_run(case.result)
    executor = PreflightExecutor(case.config, case.store)
    result = await executor._publish_terminal_result(case.repository, case.result)
    assert result.status == status and result.status_published
    assert case.remote.set_commit_status.call_args.kwargs["target_url"] == case.web_url
    assert not any("完整日志 · 第" in body for body in case.comments.values())
    assert case.store.get_preflight_log_delivery(result.run_id)["status"] == "queued"
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(repository, number, **kwargs):
        """网络屏障只拦住完整日志，验证终态不依赖日志上传速度。"""

        entered.set()
        await release.wait()
        return await case.put(repository, number, **kwargs)

    case.remote.put_ci_artifact.side_effect = hold
    task = asyncio.create_task(PreflightLogWorker(lambda: case.config, case.store).drain())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert case.remote.set_commit_status.await_count == 1
        assert not task.done()
    finally:
        release.set()
        await task

    run = case.store.get_preflight_run(result.run_id)
    assert run["status"] == status and run["log_delivery"]["status"] == "completed"
    assert run["log_upload"]["url"] == case.web_url + "/artifacts/1"
    assert case.remote.set_commit_status.call_args.kwargs["target_url"] == case.web_url + "#issuecomment-1"
    assert case.created == ["1"] and len(case.artifacts) == 1
    body = case.comments["1"]
    assert "**末尾输出**" in body and "失败末尾输出" in body
    assert "日志开头" not in body and case.full_output not in body
    assert case.web_url + "/artifacts/1" in body
    assert "<details>\n<summary>如何开启预览" in body
    assert all(label in body for label in ("Feature preview", "Pull Request Artifacts", "**On**", "Preview"))
    assert "无需开启预览" not in body and "#preflight=" not in body
    report = next(iter(case.artifacts.values()))
    assert case.full_output in html.unescape(report)
    assert "日志开头" in report and "日志结束" in report
    assert "split-private-secret" not in report and "provider-secret" not in report
    assert report.count("</pre>") == 1 and "</details>" not in report


@pytest.mark.parametrize("status", ["success", "cancelled"])
async def test_github_non_failure_is_silent_even_with_legacy_job(github_logs, status):
    """通过和取消不排队，升级前遗留的任务也不能再创建报告。"""

    case = github_logs
    target = CommitStatusTarget(project=case.repository.project, sha=case.result.head_sha)
    result = case.result.model_copy(update={"status": status, "remote_status_target": target})
    case.store.finish_preflight_run(result)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, result)
    assert case.store.get_preflight_log_delivery(result.run_id) is None
    case.store.enqueue_preflight_log_delivery(result.run_id)
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    assert case.store.get_preflight_log_delivery(result.run_id)["status"] == "obsolete"
    assert not case.created and not case.artifacts
    case.remote.set_commit_status.assert_awaited_once()


async def test_github_partial_failure_resumes_without_duplicate_parts(github_logs, monkeypatch):
    """上传中断后保留末尾输出，重启后只传未完成的卷，所有入口仍在原评论。"""

    case = github_logs
    monkeypatch.setattr("teamwork_review_agents.github_ci_logs.ARTIFACT_BYTES", 96 * 1024)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)

    async def fail_second(repository, number, **kwargs):
        """第二卷返回失败，验证已完成的首卷不会重新写入。"""

        if kwargs["name"].startswith("CI 第2卷 - "):
            raise ProviderError("临时发布失败 provider-secret")
        return await case.put(repository, number, **kwargs)

    case.remote.put_ci_artifact.side_effect = fail_second
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    job = case.store.get_preflight_log_delivery(case.result.run_id)
    assert job["status"] == "queued" and job["attempts"] == 1
    assert "provider-secret" not in job["error"] and "provider-secret" not in case.comments["1"]
    assert case.store.get_preflight_run(case.result.run_id)["status"] == "failure"
    assert "暂未上传成功" in case.comments["1"] and "失败末尾输出" in case.comments["1"]
    assert "/artifacts/" not in case.comments["1"]
    case.remote.put_ci_artifact.side_effect = case.put
    case.store.update_preflight_log_delivery(case.result.run_id, 1, status="queued", attempts=1)
    await PreflightLogWorker(lambda: case.config, StateStore(case.config.database.path)).drain()
    assert case.store.get_preflight_log_delivery(case.result.run_id)["status"] == "completed"
    assert len(case.artifacts) > 1 and case.created == ["1"]
    assert case.remote.put_ci_artifact.await_count == len(case.artifacts) + 1
    assert case.remote.put_ci_artifact.await_args_list[1].kwargs["name"] == list(case.artifacts)[1]
    assert "暂未上传成功" not in case.comments["1"]
    raw = []
    for n, report in enumerate(case.artifacts.values(), 1):
        assert len(report.encode()) <= 96 * 1024
        assert f"[第 {n} 卷]({case.web_url}/artifacts/{n})" in case.comments["1"]
        raw.append(html.unescape(report.split("<pre>")[1].split("</pre>")[0]))
    assert case.full_output in "".join(raw)


@pytest.mark.parametrize("terminal", ["obsolete", "failed"])
async def test_interrupted_upload_before_first_part_stops_protecting_logs(github_logs, monkeypatch, terminal):
    """首卷登记前停机，恢复后被替代或达到上限的投递都应释放过期日志。"""

    case = github_logs
    run_id = case.result.run_id
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    if terminal == "failed":
        case.store.update_preflight_log_delivery(run_id, 1, status="queued", attempts=MAX_DELIVERY_ATTEMPTS - 1)

    def interrupt_export(*args, **kwargs):
        """在上传状态已经提交、尚未登记任何分卷时模拟工作器取消。"""

        raise asyncio.CancelledError

    monkeypatch.setattr("teamwork_review_agents.github_ci_logs.export_ci_log", interrupt_export)
    with pytest.raises(asyncio.CancelledError):
        await PreflightLogWorker(lambda: case.config, case.store).drain()
    assert case.store.get_preflight_log_upload(run_id)["status"] == "uploading"
    assert case.store.get_preflight_log_delivery(run_id)["status"] == "running"
    cutoff = time.time() + 1
    assert case.store.prune_run_logs(cutoff) == 0

    restarted = StateStore(case.config.database.path)
    restarted.initialize()
    restarted.recover_interrupted_work()
    if terminal == "obsolete":
        restarted.begin_preflight_run(
            proposed_run_id="new", idempotency_key="new", event_id=case.event.id,
            repository_id=case.repository.id, number=7, head_sha=case.result.head_sha,
            config_revision=case.config.revision, max_attempts=3,
        )
    await PreflightLogWorker(lambda: case.config, restarted).drain()
    delivery = restarted.get_preflight_log_delivery(run_id)
    upload = restarted.get_preflight_log_upload(run_id)
    assert delivery["status"] == upload["status"] == terminal
    assert upload["attempts"] == 1 and upload["error"] == delivery["error"]
    assert restarted.prune_run_logs(cutoff) > 0
    case.remote.put_ci_artifact.assert_not_awaited()


async def test_interrupted_upload_keeps_parts_and_rejects_expired_lease(github_logs, monkeypatch):
    """失去投递租约的旧工作器不能结算上传，新工作器接管后保留已登记的卷。"""

    case = github_logs
    store, run_id = case.store, case.result.run_id
    await PreflightExecutor(case.config, store)._publish_terminal_result(case.repository, case.result)
    store.save_preflight_log_upload(run_id, 1, status="uploading", attempts=1, layout_key=ARTIFACT_LAYOUT)
    url = await case.put(case.repository, 7, name="旧报告", body="旧日志", head_sha=case.result.head_sha)
    store.save_preflight_log_artifact(run_id, 1, 1, "digest", url)

    async def expire_lease(_executor, _run_id, _attempt):
        """模拟网络请求结束时投递租约已过期，但没有收到新版本的投递请求。"""

        with store.connect() as db:
            db.execute("UPDATE resource_locks SET expires_at=0 WHERE resource_key=?",
                       (store.preflight_log_delivery_key(run_id, 1),))
        return "obsolete"

    worker = PreflightLogWorker(lambda: case.config, store)
    with monkeypatch.context() as patch:
        patch.setattr(PreflightExecutor, "deliver_log_attachment", expire_lease)
        await worker.drain()
    assert store.get_preflight_log_delivery(run_id)["status"] == "running"
    assert store.get_preflight_log_upload(run_id)["status"] == "uploading"
    await _publish_next_ci(case, "next", "success")
    await worker.deliver(next(job for job in store.pending_preflight_log_deliveries() if job["run_id"] == run_id))
    assert store.get_preflight_log_upload(run_id)["status"] == "obsolete"
    assert store.preflight_log_artifacts(run_id, 1) == {1: ("digest", url)}
    assert store.needs_github_log_cleanup("demo", 7, ARTIFACT_LAYOUT)
    await worker.drain()
    assert not case.artifacts and not store.preflight_log_artifacts(run_id, 1)


async def test_github_old_report_stops_without_overwriting_new_run(github_logs):
    """发布途中出现同 SHA 新运行时终止旧目录，不能再次写回旧终态。"""

    case = github_logs
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(repository, number, **kwargs):
        """第一段发送中允许新运行抢先进入，随后检查旧任务停止。"""

        entered.set()
        await release.wait()
        return await case.put(repository, number, **kwargs)

    case.remote.put_ci_artifact.side_effect = hold
    task = asyncio.create_task(PreflightLogWorker(lambda: case.config, case.store).drain())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        case.store.begin_preflight_run(
            proposed_run_id="ci-new", idempotency_key="ci-new", event_id=case.event.id,
            repository_id=case.repository.id, number=7, head_sha=case.result.head_sha,
            config_revision=case.config.revision, max_attempts=3,
        )
    finally:
        release.set()
        await task
    assert case.store.get_preflight_log_delivery(case.result.run_id)["status"] == "obsolete"
    assert case.remote.set_commit_status.await_count == 1
    assert case.store.get_preflight_run("ci-new")["status"] == "running"


async def test_github_without_failure_comment_links_log_directory(github_logs):
    """关闭活动失败摘要不影响完整日志目录和平台状态入口。"""

    case = github_logs
    case.repository.preflight.publish_failure_comment = False
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    url = case.store.get_preflight_log_upload(case.result.run_id)["url"]
    assert case.remote.set_commit_status.call_args.kwargs["target_url"] == url
    assert url == case.web_url + "/artifacts/1" and not case.created
    case.remote.create_change_request_comment.assert_not_awaited()


def _use_short_log(case, text="完整日志首行😀\n失败末尾输出\n完整日志末行\n"):
    """替换完整日志，用于验证短日志和分卷边界。"""

    with case.store.connect() as connection:
        connection.execute("DELETE FROM preflight_logs WHERE run_id=?", (case.result.run_id,))
    case.store.append_preflight_log(
        case.result.run_id, stream="stdout", event_type="output",
        payload=text,
    )


async def test_github_legacy_three_comments_merge_before_cleanup(github_logs):
    """原主评论和状态入口均更新成功后才删同一 PR 的历次目录和日志，保留人工评论。"""

    case = github_logs
    _use_short_log(case)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    service = ManagedCommentService(case.config, case.store)
    for slot in ("ci-github:1:part:1", "ci-github:1:index", "other-run:1:index"):
        await service.publish(
            repository_id=case.repository.id, number=7, namespace="preflight-log", slot=slot,
            source_generation=1, source_head_sha=case.result.head_sha, body="旧版独立日志评论",
        )
    case.comments["user-comment"] = "人工评论"
    case.store.save_preflight_log_upload(
        case.result.run_id, 1, status="completed", attempts=1, url=case.web_url + "#issuecomment-3",
    )
    update = case.remote.update_change_request_comment.side_effect
    case.remote.update_change_request_comment.side_effect = ProviderError("模拟合并失败")
    worker = PreflightLogWorker(lambda: case.config, case.store)
    await worker.drain()
    assert all(cid in case.comments for cid in ("1", "2", "3", "4", "user-comment"))
    case.remote.delete_change_request_comment.assert_not_awaited()

    case.remote.update_change_request_comment.side_effect = update
    case.remote.set_commit_status.side_effect = ProviderError("模拟状态补链失败")
    case.store.update_preflight_log_delivery(case.result.run_id, 1, status="queued", attempts=1)
    await worker.drain()
    case.remote.delete_change_request_comment.assert_not_awaited()
    case.remote.set_commit_status.side_effect = None
    case.store.update_preflight_log_delivery(case.result.run_id, 1, status="queued", attempts=2)
    await worker.drain()
    assert set(case.comments) == {"1", "user-comment"}
    assert "完整日志首行😀" not in case.comments["1"] and "/artifacts/1" in case.comments["1"]
    assert case.store.get_preflight_log_upload(case.result.run_id)["url"] == case.web_url + "/artifacts/1"
    assert case.store.list_preflight_log_comments(case.result.run_id) == []
    assert len(case.created) == 4


async def test_github_full_log_and_diagnosis_share_existing_report(github_logs):
    """完整日志只进入报告，失败摘要与诊断共享评论。"""

    case = github_logs
    _use_short_log(case)
    text = "完整输出首行😀\n" + "x" * 41000 + "\n末尾错误"
    with case.store.connect() as connection:
        connection.execute("DELETE FROM preflight_logs WHERE run_id=?", (case.result.run_id,))
    case.store.append_preflight_log(case.result.run_id, stream="stdout", event_type="output", payload=text)
    case.result = case.result.model_copy(update={"output": text[-26000:]})
    case.store.finish_preflight_run(case.result)
    case.store.begin_preflight_diagnosis(case.result.run_id, "diagnosis")
    report = "已确认的诊断\n" * 300
    case.store.finish_preflight_diagnosis(case.result.run_id, status="completed", report=report)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    assert len(case.comments) == 1 and len(case.created) == 1
    body = next(iter(case.comments.values()))
    assert "完整输出首行😀" not in body and "末尾错误" in body
    assert "完整输出首行😀" in next(iter(case.artifacts.values()))
    assert report.strip() in body
    assert len(body.encode()) < 60 * 1024


@pytest.mark.parametrize("kind", ["github", "gitlab"])
@pytest.mark.parametrize("latest", [True, False])
async def test_managed_comment_provider_budget_counts_final_utf8_body(github_logs, kind, latest):
    """两种发布入口都按最终字节校验，边界中文可发布，多一个字节立即拒绝。"""

    case = github_logs
    case.config.providers[case.repository.provider].kind = kind
    budget = comment_body_byte_limit(kind)
    body = "界" * (budget // 3)
    assert len(body.encode()) == budget
    service = ManagedCommentService(case.config, case.store)
    publish = service.publish_latest if latest else service.publish
    arguments = {
        "repository_id": case.repository.id, "number": 7, "namespace": "boundary",
        "slot": "report", "source_generation": 1, "source_head_sha": case.result.head_sha,
        **({"replace_existing": False} if latest else {}),
    }
    await publish(body=body, **arguments)
    assert list(case.comments.values()) == [body]
    with pytest.raises(ValueError, match=f"不能超过 {budget // 1024} KiB"):
        await publish(body=body + "x", **arguments)
    assert len(case.created) == 1


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("status,payload,reflow", [
    (422, {"message": "Validation Failed", "errors": [
        {"resource": "IssueComment", "field": "data", "message": "Body is too long (maximum is 65536 characters)"},
    ]}, True),
    (422, {"message": "body is too long"}, True),
    (413, {"message": "Request Entity Too Large"}, True),
    (422, {"message": "Validation Failed", "errors": [{"field": "body", "message": "body is invalid"}]}, False),
    (422, {"errors": [{"field": "title", "message": "body is too long"}]}, False),
    (422, ["无效错误格式"], False),
    (403, {"message": "Body is too long"}, False),
    (429, {"message": "rate limited"}, False),
])
async def test_github_only_comment_body_size_errors_allow_reflow(github_logs, method, status, payload, reflow):
    """真实适配器区分长度拒绝与鉴权、限流、普通校验错误，不靠泛化异常文本猜测。"""

    case = github_logs
    provider = GitHubProvider("github-main", case.config.providers["github-main"], case.config.scanner, token="test")
    await provider.client.aclose()

    def handler(request):
        """在本地模拟 HTTP 响应，不向真实 PR 发送探测评论。"""

        assert request.method == method
        return httpx.Response(status, json=payload)

    provider.client = httpx.AsyncClient(base_url="https://api.github.com/", transport=httpx.MockTransport(handler))
    async with provider:
        with pytest.raises(ProviderError) as error:
            if method == "POST":
                await provider.create_change_request_comment(case.repository, 7, "评论正文")
            else:
                await provider.update_change_request_comment(case.repository, "123", "评论正文")
        assert isinstance(error.value, ProviderCommentTooLong) == reflow


def test_github_legacy_upload_table_adds_inline_material_without_losing_url(github_logs):
    """老数据库升级时保留已有远端地址和发布状态，为按需合并提供空材料。"""

    case = github_logs
    with case.store.connect() as connection:
        connection.execute("ALTER TABLE preflight_log_uploads DROP COLUMN inline_body")
        connection.execute("ALTER TABLE preflight_log_uploads DROP COLUMN layout_key")
        connection.execute("ALTER TABLE preflight_log_uploads DROP COLUMN comment_body_bytes")
        connection.execute("ALTER TABLE preflight_log_uploads DROP COLUMN artifact_count")
        connection.execute("ALTER TABLE preflight_log_deliveries DROP COLUMN revision")
        connection.execute("ALTER TABLE preflight_log_deliveries DROP COLUMN cleanup_only")
        connection.execute("ALTER TABLE preflight_runs DROP COLUMN github_report_only")
        connection.execute(
            "INSERT INTO preflight_log_uploads (run_id, ci_attempt, status, attempts, url, updated_at) VALUES (?, 1, 'completed', 1, ?, 0)",
            (case.result.run_id, case.web_url + "#issuecomment-3"),
        )
    case.store.initialize()
    record = case.store.get_preflight_log_upload(case.result.run_id)
    assert record["status"] == "completed" and record["url"] == case.web_url + "#issuecomment-3"
    assert record["inline_body"] == ""
    assert record["layout_key"] == ""
    assert record["comment_body_bytes"] == 0
    assert record["artifact_count"] is None
    # 升级不能把普通未发布的历史运行解释为共享门禁下已获准的异常报告。
    assert not case.store.get_preflight_run(case.result.run_id)["github_report_only"]
    case.store.enqueue_preflight_log_delivery(case.result.run_id)
    assert not case.store.get_preflight_log_delivery(case.result.run_id)
    case.store.mark_preflight_status_published(case.result.run_id)
    case.store.enqueue_preflight_log_delivery(case.result.run_id)
    assert case.store.get_preflight_log_delivery(case.result.run_id)["revision"] == 0
    assert not case.store.get_preflight_log_delivery(case.result.run_id)["cleanup_only"]


async def test_github_late_diagnosis_keeps_artifact(github_logs):
    """晚到诊断直接补入原评论，无需重新上传或重排日志。"""

    case = github_logs
    _use_short_log(case)
    with case.store.connect() as connection:
        connection.execute("DELETE FROM preflight_logs WHERE run_id=?", (case.result.run_id,))
    case.store.append_preflight_log(
        case.result.run_id, stream="stdout", event_type="output",
        payload="日志首行\n" + "x" * (GITHUB_COMMENT_BODY_BYTES - 10 * 1024) + "\n日志末行",
    )
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    worker = PreflightLogWorker(lambda: case.config, case.store)
    await worker.drain()
    assert len(case.comments) == 1
    first_revision = case.store.get_preflight_log_delivery(case.result.run_id)["revision"]
    executor = SimpleNamespace(execute=AsyncMock(return_value=AgentResult(
        run_id="diagnostic-run", root_run_id="diagnostic-run", agent_name="ci-failure-diagnoser",
        status="completed", final_message="诊断证据：业务断言失败",
    )))
    assert await diagnose_ci_failure(case.config, case.store, executor, case.event, case.result)
    job = case.store.get_preflight_log_delivery(case.result.run_id)
    assert job["status"] == "completed" and job["revision"] == first_revision
    await worker.drain()
    assert len(case.comments) == 1 and "1" in case.comments
    assert "/artifacts/1" in case.comments["1"] and "日志首行" not in case.comments["1"]
    case.remote.put_ci_artifact.assert_awaited_once()
    assert "诊断证据：业务断言失败" in case.comments["1"]
    assert case.store.list_preflight_log_comments(case.result.run_id, 1) == []


async def test_github_refresh_during_delivery_survives_old_completion(github_logs, monkeypatch):
    """诊断在旧任务执行中完成时，旧任务的完成回写不得吞掉新的合并请求。"""

    case = github_logs
    _use_short_log(case)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(_executor, _run_id, _attempt):
        """固定旧任务已取得版本号，但尚未写入完成状态的竞态窗口。"""

        case.store.save_preflight_log_upload(_run_id, _attempt, status="uploading", attempts=1)
        entered.set()
        await release.wait()
        return "completed"

    monkeypatch.setattr(PreflightExecutor, "deliver_log_attachment", hold)
    task = asyncio.create_task(PreflightLogWorker(lambda: case.config, case.store).drain())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        case.store.enqueue_preflight_log_delivery(case.result.run_id, refresh=True)
        requested = case.store.get_preflight_log_delivery(case.result.run_id)
    finally:
        release.set()
        await task
    job = case.store.get_preflight_log_delivery(case.result.run_id)
    assert job["status"] == "queued" and job["revision"] == requested["revision"]
    assert job["attempts"] == 0
    assert case.store.get_preflight_log_upload(case.result.run_id)["status"] == "uploading"


@pytest.mark.parametrize("outcome", ["failed", "skipped", "cancelled"])
async def test_github_diagnosis_without_report_keeps_artifact(github_logs, outcome):
    """诊断失败、取消或缺失 Agent 时，仍保留完整日志的原生入口。"""

    case = github_logs
    _use_short_log(case)
    with case.store.connect() as connection:
        connection.execute("DELETE FROM preflight_logs WHERE run_id=?", (case.result.run_id,))
    case.store.append_preflight_log(
        case.result.run_id, stream="stdout", event_type="output",
        payload="x" * (GITHUB_COMMENT_BODY_BYTES - 10 * 1024),
    )
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    worker = PreflightLogWorker(lambda: case.config, case.store)
    await worker.drain()
    assert len(case.comments) == 1
    if outcome == "skipped":
        case.config.agents.pop(case.repository.preflight.failure_diagnosis_agent)
    error = asyncio.CancelledError() if outcome == "cancelled" else RuntimeError("模拟诊断失败")
    executor = SimpleNamespace(execute=AsyncMock(side_effect=error))
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await diagnose_ci_failure(case.config, case.store, executor, case.event, case.result)
    else:
        await diagnose_ci_failure(case.config, case.store, executor, case.event, case.result)
    assert case.store.get_preflight_diagnosis(case.result.run_id)["status"] == outcome
    assert case.store.get_preflight_log_delivery(case.result.run_id)["status"] == "completed"
    await worker.drain()
    assert len(case.comments) == 1 and "1" in case.comments
    assert "/artifacts/1" in case.comments["1"]
    case.remote.put_ci_artifact.assert_awaited_once()


async def test_github_completed_log_retries_only_link_delivery(github_logs):
    """日志已发布但状态补链失败时复用目录，跨工作器重试不重新传输日志。"""

    case = github_logs
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    case.remote.set_commit_status.side_effect = ProviderError("临时状态写回失败")
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    assert case.store.get_preflight_log_upload(case.result.run_id)["status"] == "completed"
    count = len(case.created)
    case.remote.set_commit_status.side_effect = None
    case.store.update_preflight_log_delivery(case.result.run_id, 1, status="queued", attempts=1)
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    assert case.store.get_preflight_log_delivery(case.result.run_id)["status"] == "completed"
    assert len(case.created) == count
    case.remote.put_ci_artifact.assert_awaited_once()


async def test_github_deleted_failure_report_is_recreated_before_linking(github_logs):
    """原失败摘要被人工删除后重建，最终状态必须定位新评论。"""

    case = github_logs
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    del case.comments["1"]
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    url = case.remote.set_commit_status.call_args.kwargs["target_url"]
    assert url != case.web_url + "#issuecomment-1"
    assert "失败末尾输出" in case.comments[url.rsplit("-", 1)[-1]]


@pytest.mark.parametrize("diagnosis_first", [True, False])
async def test_github_diagnosis_and_log_keep_each_others_content(github_logs, diagnosis_first):
    """诊断和日志以任意顺序完成时，报告均保留原始失败证据及两个入口。"""

    case = github_logs
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)

    async def finish_diagnosis():
        """复用诊断完成后的真实持久化与锁内正文合并路径。"""

        case.store.begin_preflight_diagnosis(case.result.run_id, "diagnosis")
        case.store.finish_preflight_diagnosis(case.result.run_id, status="completed", report="诊断结论：业务断言失败")
        await ManagedCommentService(case.config, case.store).publish_latest(
            repository_id=case.repository.id, number=7, namespace="preflight",
            slot=case.repository.preflight.status_context, source_generation=1,
            source_head_sha=case.result.head_sha, body="占位正文",
            replace_existing=False, update_existing=True, preflight_run_id=case.result.run_id,
            refresh_preflight_body=True,
        )

    if diagnosis_first:
        await finish_diagnosis()
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    if not diagnosis_first:
        await finish_diagnosis()
    url = case.remote.set_commit_status.call_args.kwargs["target_url"]
    report = case.comments[url.rsplit("-", 1)[-1]]
    assert "诊断结论：业务断言失败" in report
    assert "<summary>✅ CI 失败诊断报告</summary>" in report
    assert report.count("<summary>📋 复制诊断报告（Markdown）</summary>") == 1
    assert "失败末尾输出" in report
    assert "/artifacts/1" in report and case.created == ["1"]


@pytest.mark.parametrize("url,valid", [
    ("https://github.com/owner/demo/pull/7#issuecomment-123", True),
    ("https://github.com/owner/demo/issues/7#issuecomment-123", True),
    ("http://10.151.92.100:8080/#preflight=run", False),
    ("https://evil.example/owner/demo/pull/7#issuecomment-123", False),
    ("https://github.com/owner/demo/pull/8#issuecomment-123", False),
    ("https://github.com/owner/demo/pull/7?token=private#issuecomment-123", False),
])
async def test_github_uses_only_native_comment_permalink(github_logs, url, valid):
    """真实 Provider 请求精确评论 API，拒绝后台、异站、错误 PR 和凭据参数。"""

    case = github_logs
    provider = GitHubProvider("github-main", case.config.providers["github-main"], case.config.scanner, token="test")
    await provider.client.aclose()

    def handler(request):
        """只返回内存响应，不产生平台读取或写入。"""

        assert request.url.path == "/repos/owner/demo/issues/comments/123"
        return httpx.Response(200, json={"html_url": url})

    provider.client = httpx.AsyncClient(base_url="https://api.github.com/", transport=httpx.MockTransport(handler))
    async with provider:
        if valid:
            assert await provider.change_request_comment_url(case.repository, 7, "123") == url
        else:
            with pytest.raises(ProviderError, match="平台永久链接"):
                await provider.change_request_comment_url(case.repository, 7, "123")


@pytest.mark.parametrize("status", [200, 201])
async def test_github_put_ci_artifact_by_name(github_logs, status):
    """首传与同名重试均使用 PR 的 Artifact API，网页地址只能来自可信编号。"""

    case = github_logs
    provider = GitHubProvider("github-main", case.config.providers["github-main"], case.config.scanner, token="test")
    await provider.close()

    def handler(request):
        """验证请求版本只针对 Artifact 接口，响应中的任意链接都不能写入评论。"""

        assert request.method == "PUT"
        assert request.url.path == "/repos/owner/demo/pulls/7/artifacts/CI 第1卷 - abc123"
        assert request.url.raw_path.endswith(b"/CI%20%E7%AC%AC1%E5%8D%B7%20-%20abc123")
        assert request.headers["X-GitHub-Api-Version"] == "2026-03-10"
        assert json.loads(request.content) == {
            "type": "embedded_html", "body": "<pre>测试</pre>", "commit_oid": case.result.head_sha,
        }
        return httpx.Response(status, json={"number": 8, "id": 42, "html_url": "https://other.invalid/"})

    provider.client = httpx.AsyncClient(base_url=provider.config.base_url, transport=httpx.MockTransport(handler))
    async with provider:
        link = await provider.put_ci_artifact(
            case.repository, 7, name="CI 第1卷 - abc123", body="<pre>测试</pre>", head_sha=case.result.head_sha,
        )
        assert link == case.web_url + "/artifacts/8"
        assert "X-GitHub-Api-Version" not in provider.client.headers


@pytest.mark.parametrize("status,number", [(403, None), (422, None), (201, "42"), (201, False), (201, 0)])
async def test_github_invalid_artifact_response_never_leaks_body(github_logs, status, number):
    """平台拒绝、错误编号和响应正文都不能变成可点击链接或明文错误。"""

    case = github_logs
    provider = GitHubProvider("github-main", case.config.providers["github-main"], case.config.scanner, token="test")
    await provider.close()
    provider.client = httpx.AsyncClient(
        base_url=provider.config.base_url, transport=httpx.MockTransport(
            lambda request: httpx.Response(status, json={"number": number, "message": "sensitive-output"}),
        ),
    )
    async with provider:
        with pytest.raises(ProviderError) as error:
            await provider.put_ci_artifact(
                case.repository, 7, name="Teamwork-CI-001", body="sensitive-output", head_sha=case.result.head_sha,
            )
    assert "sensitive-output" not in str(error.value)


@pytest.mark.parametrize("text,limit,expected", [
    ("", 8, []),
    ("a\nbcde\nfg", 7, ["a\nbcde\n", "fg"]),
    ("a\n\n1234\nz", 6, ["a\n\n", "1234\nz"]),
    ("甲\n乙乙\n丙", 8, ["甲\n乙", "乙\n丙"]),
    ("abc\r\ndef\r\nx", 8, ["abc\r\n", "def\r\nx"]),
    ("1234\r\nxyz", 5, ["1234", "\r\nxyz"]),
    ("a\n&\n😀\n", 6, ["a\n", "&\n", "😀\n"]),
    ("\nabcd&😀", 5, ["\nabcd", "&", "😀"]),
])
def test_github_split_prefers_whole_lines(text, limit, expected):
    """优先满足卷数和容量，在可行时保留行尾，不能拆开字符、转义实体或 CRLF。"""

    parts = list(_escaped_log_parts(io.BytesIO(text.encode()), byte_limit=limit))
    assert all(0 < len(part.encode()) <= limit for part in parts)
    assert parts == [html.escape(line, quote=False) for line in expected]
    assert "".join(html.unescape(part) for part in parts) == text


async def test_github_real_size_limit_and_escaped_html(github_logs):
    """超过实测单卷上限的原始日志，转义后每卷仍在预算内，拼回原文无缺失。"""

    case = github_logs
    text = "中文😀&</pre><script>example</script>\n" * 430_000
    assert len(text.encode()) > 16 * 1024 * 1024
    _use_short_log(case, text)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    sizes = [len(report.encode()) for report in case.artifacts.values()]
    assert len(sizes) == 4 and max(sizes) - min(sizes) <= 256 and case.created == ["1"]
    assert "/artifacts/2" in case.comments["1"] and "example" not in case.comments["1"]
    chunks = []
    for report in case.artifacts.values():
        assert len(report.encode()) <= 7 * 1024 * 1024
        assert "<script>" not in report and report.count("</pre>") == 1
        chunks.append(html.unescape(report.split("<pre>")[1].split("</pre>")[0]))
    assert all(chunk.endswith("\n") for chunk in chunks[:-1])
    assert text in "".join(chunks)


async def test_github_large_directory_stays_in_one_comment(github_logs, monkeypatch):
    """连卷号目录都太长时引用 PR 的 Artifacts 列表，不能回退到评论续页。"""

    case = github_logs
    monkeypatch.setattr("teamwork_review_agents.github_ci_logs.ARTIFACT_BYTES", 96 * 1024)
    monkeypatch.setattr("teamwork_review_agents.github_ci_logs.DIRECTORY_BYTES", 120)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    assert case.created == ["1"] and len(case.artifacts) > 1
    assert f"({case.web_url}/artifacts)" in case.comments["1"]
    run_tag = next(iter(case.artifacts)).split(" - ")[1]
    assert f"搜索运行标识 `{run_tag}`" in case.comments["1"]
    assert list(case.artifacts) == [
        f"CI 第{n}卷 - {run_tag}" for n in range(1, len(case.artifacts) + 1)
    ]


async def test_github_short_log_tail_and_success_cleanup(github_logs):
    """短日志也使用 Artifact，末尾只显示十二行。下一次通过清理失败评论和 CI 卷，保留人工评论。"""

    case = github_logs
    text = "\n".join(f"日志 {n:02}" for n in range(20)) + " split-private-secret\n"
    _use_short_log(case, text)
    case.result = case.result.model_copy(update={"output": text})
    case.store.finish_preflight_run(case.result)
    executor = PreflightExecutor(case.config, case.store)
    await executor._publish_terminal_result(case.repository, case.result)
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    assert "日志 07" not in case.comments["1"] and "日志 08" in case.comments["1"]
    assert "日志 19" in case.comments["1"] and "split-private-secret" not in case.comments["1"]
    assert "日志 00" in next(iter(case.artifacts.values()))
    case.comments["other"] = "人工评论"
    case.store.begin_preflight_run(
        proposed_run_id="ci-passed", idempotency_key="ci-passed", event_id=case.event.id,
        repository_id=case.repository.id, number=7, head_sha=case.result.head_sha,
        config_revision=case.config.revision, max_attempts=3,
    )
    passed = case.result.model_copy(update={"run_id": "ci-passed", "status": "success"})
    case.store.finish_preflight_run(passed)
    await executor._publish_terminal_result(case.repository, passed)
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    assert case.comments == {"other": "人工评论"} and case.created == ["1"]
    case.remote.put_ci_artifact.assert_awaited_once()

    assert not case.artifacts
    assert case.store.preflight_log_artifacts(case.result.run_id, 1) == {}
    old = case.store.get_preflight_log_upload(case.result.run_id)
    assert not old["url"] and not old["inline_body"]
    case.remote.delete_ci_artifact.assert_awaited_once_with(case.repository, 7, url=case.web_url + "/artifacts/1")
    assert case.remote.set_commit_status.await_count == 3


@pytest.mark.parametrize("mib, expected", [(6, 1), (8, 2), (15, 3), (18, 3), (30, 5)])
def test_github_volumes_average_after_counting(mib, expected):
    """先求最少卷数再均分。使用真实 HTML 模板，15 MiB 应为三个约 5 MiB 的卷。"""

    data = (b"A" * 127 + b"\n") * (mib * 8192)
    reports = _reports(io.BytesIO(data), {"number": 7, "head_sha": "a" * 40})
    sizes = []
    recovered = 0
    for body, _ in reports:
        sizes.append(len(body.encode()))
        text = body.split("<pre>")[1].split("</pre>")[0]
        assert text.endswith("\n")
        assert text.encode() == data[recovered:recovered + len(text)]
        recovered += len(text)
    assert recovered == len(data)
    assert len(sizes) == expected and max(sizes) <= 7 * 1024 * 1024
    assert max(sizes) - min(sizes) <= 128


def test_github_balanced_byte_edges():
    """含转义的单行也要均分，恰好满卷不多分，接近上限时不能多留一卷尾巴。"""

    for length, count in [(100, 1), (101, 2), (200, 2), (201, 3), (300, 3)]:
        text = "&" * (length // 5) + "x" * (length % 5)
        parts = list(_escaped_log_parts(io.BytesIO(text.encode()), byte_limit=100))
        assert len(parts) == count and max(map(len, parts)) <= 100
        assert max(map(len, parts)) - min(map(len, parts)) <= 5
        assert "".join(html.unescape(part) for part in parts) == text
    data = b"x" * 98 + b"\n" + b"y" * 101
    assert list(_escaped_log_parts(io.BytesIO(data), byte_limit=100)) == [data[:100].decode(), "y" * 100]


@pytest.mark.parametrize("status", [204, 404, 403])
async def test_github_delete_artifact_is_scoped_to_pr(github_logs, status):
    """只接受已登记的当前项目、PR 和数字编号，404 可幂等重试，权限失败上抛。"""

    case = github_logs
    provider = GitHubProvider("github-main", case.config.providers["github-main"], case.config.scanner, token="test")
    await provider.close()
    requests = []

    def handler(request):
        """拒绝传入其他人的名称、其他项目或其他 PR 的地址。"""

        requests.append(request)
        assert request.method == "DELETE" and request.url.path == "/repos/owner/demo/pulls/7/artifacts/32"
        assert request.headers["X-GitHub-Api-Version"] == "2026-03-10"
        return httpx.Response(status)

    provider.client = httpx.AsyncClient(base_url=provider.config.base_url, transport=httpx.MockTransport(handler))
    url = case.web_url + "/artifacts/32"
    async with provider:
        for bad in (url.replace("owner", "other"), url.replace("/7/", "/8/"), url + "?q=1",
                    url.replace("/pull/", "/PULL/"), url.replace("/demo/", "/other/"),
                    url.replace("github.com", "example.org"), url.replace("32", "test")):
            with pytest.raises(ProviderError):
                await provider.delete_ci_artifact(case.repository, 7, url=bad)
        assert not requests
        # 已登记的链接沿用旧拼写，删除请求按当前仓库路径发送。
        url = url.replace("owner/demo", "Owner/DEMO")
        if status == 403:
            with pytest.raises(ProviderError, match="403"):
                await provider.delete_ci_artifact(case.repository, 7, url=url)
        else:
            await provider.delete_ci_artifact(case.repository, 7, url=url)
    assert len(requests) == 1


async def _publish_next_ci(case, run_id, status, *, new_head=False):
    """在同一 PR 上模拟新一轮 CI，先回写终态，暂不执行后台队列。"""

    head = case.result.head_sha
    event_id = case.event.id
    if new_head:
        head = "b" * 40
        snapshot = case.event.new.model_copy(update={"head_sha": head})
        events = detect_events(case.event.new, snapshot)
        case.store.save_snapshot_and_events(snapshot, events)
        event_id = events[0].id
    case.store.begin_preflight_run(
        proposed_run_id=run_id, idempotency_key=run_id, event_id=event_id,
        repository_id=case.repository.id, number=7, head_sha=head,
        source_generation=case.store.load_event(event_id).source_generation,
        config_revision=case.config.revision, max_attempts=3,
    )
    result = case.result.model_copy(update={"run_id": run_id, "status": status, "head_sha": head})
    case.store.finish_preflight_run(result)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, result)


@pytest.mark.parametrize("delete_fails", [False, True])
async def test_success_cleans_failure_comment_without_artifacts(github_logs, delete_fails):
    """无附件时只重试当前检查未删掉的评论，其他 PR、检查名和人工评论都不触发清理。"""

    case = github_logs
    slot = case.repository.preflight.status_context
    for cid, number, context in (("11", 7, slot), ("12", 7, "other-check"), ("13", 8, slot)):
        case.store.save_managed_comment(
            repository_id="demo", number=number, namespace="preflight", slot=context, source_generation=1,
            remote_comment_id=cid, source_head_sha=case.result.head_sha, content_hash="old",
        )
        case.comments[cid] = "旧失败"
    case.comments["user"] = "人工评论"
    delete = case.remote.delete_change_request_comment.side_effect
    if delete_fails:
        case.remote.delete_change_request_comment.side_effect = ProviderError("模拟首次删除失败")
    await _publish_next_ci(case, "passed", "success")
    delivery = case.store.get_preflight_log_delivery("passed")
    if delete_fails:
        assert "11" in case.comments and delivery["cleanup_only"]
        case.remote.delete_change_request_comment.side_effect = delete
        await PreflightLogWorker(lambda: case.config, case.store).drain()
        assert case.store.get_preflight_log_delivery("passed")["status"] == "completed"
    else:
        assert delivery is None
    assert set(case.comments) == {"12", "13", "user"}
    assert not case.store.needs_github_log_cleanup("demo", 7, ARTIFACT_LAYOUT, status_context=slot)
    assert not case.created and not case.artifacts
    case.remote.put_ci_artifact.assert_not_awaited()
    case.remote.set_commit_status.assert_awaited_once()


async def test_success_cleans_only_registered_legacy_logs_and_resumes(github_logs):
    """旧运行已清理且没有分卷时，成功仍能回收本 PR 的旧日志，删除中断后只重试余项。"""

    case = github_logs
    case.repository.preflight.publish_failure_comment = False
    for cid, repo, number, namespace, slot, generation in (
        ("11", "demo", 7, "preflight-log", "expired:1:index", 1),
        ("12", "demo", 7, "preflight-log", "expired:2:part:3", 1),
        ("13", "demo", 8, "preflight-log", "other-pr:1:index", 1),
        ("14", "other", 7, "preflight-log", "other-repo:1:index", 1),
        ("15", "demo", 7, "agent", "expired:1:index", 1),
        ("16", "demo", 7, "preflight-log", "expired:1:unknown", 1),
        ("17", "demo", 7, "preflight-log", "future:1:index", 2),
    ):
        case.store.save_managed_comment(
            repository_id=repo, number=number, namespace=namespace, slot=slot, source_generation=generation,
            remote_comment_id=cid, source_head_sha="b" * 40, content_hash="old",
        )
        case.comments[cid] = slot
    case.comments["user"] = "人工评论"
    await _publish_next_ci(case, "passed", "success")
    assert case.store.get_preflight_log_delivery("passed")["cleanup_only"]
    delete = case.remote.delete_change_request_comment.side_effect

    async def interrupt(repository, comment_id, **kwargs):
        """第一个删除成功，第二个留给后台重试。"""

        if comment_id == "12":
            raise ProviderError("模拟网络中断")
        await delete(repository, comment_id, **kwargs)

    worker = PreflightLogWorker(lambda: case.config, case.store)
    case.remote.delete_change_request_comment.side_effect = interrupt
    await worker.drain()
    assert case.store.get_preflight_log_delivery("passed")["status"] == "queued"
    assert [row["remote_comment_id"] for row in case.store.list_preflight_log_comments("passed")] == ["12"]
    case.remote.delete_change_request_comment.side_effect = delete
    case.store.update_preflight_log_delivery("passed", 1, status="queued", attempts=1)
    await worker.drain()
    assert case.store.get_preflight_log_delivery("passed")["status"] == "completed"
    assert [call.args[1] for call in case.remote.delete_change_request_comment.await_args_list] == ["11", "12", "12"]
    assert set(case.comments) == {"13", "14", "15", "16", "17", "user"}
    assert not case.created and not case.artifacts
    case.remote.set_commit_status.assert_awaited_once()


@pytest.mark.parametrize("comments", [True, False])
async def test_github_cleanup_only_after_new_links(github_logs, monkeypatch, comments):
    """失败再次发生时保留旧卷，直到评论和终态链接确认成功，禁止清理其他来源的文件。"""

    case = github_logs
    case.repository.preflight.publish_failure_comment = comments
    monkeypatch.setattr("teamwork_review_agents.github_ci_logs.ARTIFACT_BYTES", 96 * 1024)
    worker = PreflightLogWorker(lambda: case.config, case.store)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    await worker.drain()
    old = set(case.artifacts)
    assert len(old) > 1
    # 人工上传的同名格式报告不在数据库内，不能按前缀删除。
    other = "CI 第1卷 - 0123456789ab"
    case.artifacts[other] = "人工报告"
    await _publish_next_ci(case, "rerun", "failure")
    case.remote.put_ci_artifact.side_effect = ProviderError("模拟上传失败")
    await worker.drain()
    assert set(case.artifacts) == old | {other}
    case.remote.put_ci_artifact.side_effect = case.put
    case.remote.set_commit_status.side_effect = ProviderError("状态补链失败")
    case.store.update_preflight_log_delivery("rerun", 1, status="queued", attempts=1)
    await worker.drain()
    assert old < set(case.artifacts)
    case.remote.delete_ci_artifact.assert_not_awaited()
    case.remote.set_commit_status.side_effect = None
    case.store.update_preflight_log_delivery("rerun", 1, status="queued", attempts=2)
    await worker.drain()
    assert len(case.artifacts) == 2 and other in case.artifacts and not old.intersection(case.artifacts)
    assert case.store.get_preflight_log_delivery("rerun")["status"] == "completed"
    assert case.store.get_preflight_log_upload("rerun")["status"] == "completed"
    assert case.remote.delete_ci_artifact.await_count == len(old)
    assert len(case.comments) == int(comments)


@pytest.mark.parametrize("failure", ["link", "cleanup"])
async def test_shrinking_retry_keeps_published_volumes(github_logs, monkeypatch, failure):
    """同一尝试因新脱敏配置从三卷变一卷，发布前保留尾卷，清理重试保留当前入口。"""

    case = github_logs
    run_id = case.result.run_id
    secret = "sensitive-" + "x" * 90
    _use_short_log(case, (secret + "\n") * 2500)
    monkeypatch.setattr("teamwork_review_agents.github_ci_logs.ARTIFACT_BYTES", 96 * 1024)
    worker = PreflightLogWorker(lambda: case.config, case.store)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    save = case.store.save_preflight_log_upload

    def interrupt(*args, **fields):
        """各卷均已登记，但保存整个目录时中断。"""

        if fields["status"] == "completed":
            raise OSError("模拟目录保存失败")
        save(*args, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(case.store, "save_preflight_log_upload", interrupt)
        await worker.drain()
    assert len(case.artifacts) == 3
    first = next(iter(case.artifacts))
    case.repository.environment["NEW_SECRET"] = EnvironmentVariable(value=secret, secret=True)
    if failure == "link":
        case.remote.set_commit_status.side_effect = ProviderError("补链失败")
    else:
        remove = case.remote.delete_ci_artifact.side_effect

        async def fail_second(*args, **kwargs):
            """保留最后一卷供重启后续清。"""

            if len(case.artifacts) == 2:
                raise ProviderError("清理中断")
            await remove(*args, **kwargs)

        case.remote.delete_ci_artifact.side_effect = fail_second
    case.store.update_preflight_log_delivery(run_id, 1, status="queued", attempts=1)
    await worker.drain()
    current = case.store.get_preflight_log_upload(run_id)
    assert current["status"] == "completed" and current["artifact_count"] == 1
    assert current["url"] in case.comments["1"] and secret not in case.artifacts[first]
    if failure == "link":
        case.remote.delete_ci_artifact.assert_not_awaited()
        assert len(case.artifacts) == 3
        case.remote.set_commit_status.side_effect = None
    else:
        assert len(case.artifacts) == 2
        case.remote.delete_ci_artifact.side_effect = remove
    case.store.update_preflight_log_delivery(run_id, 1, status="queued", attempts=2)
    await PreflightLogWorker(lambda: case.config, StateStore(case.store.path)).drain()
    assert case.store.get_preflight_log_delivery(run_id)["status"] == "completed"
    assert list(case.artifacts) == [first]
    assert list(case.store.preflight_log_artifacts(run_id, 1)) == [1]
    assert case.store.get_preflight_log_upload(run_id) == current
    assert case.remote.put_ci_artifact.await_count == 4


async def test_github_cleanup_retry_preserves_live_report(github_logs, monkeypatch):
    """部分删除失败后从下一卷续清，不能重新上传、发布评论、回写 CI 状态。"""

    case = github_logs
    monkeypatch.setattr("teamwork_review_agents.github_ci_logs.ARTIFACT_BYTES", 96 * 1024)
    worker = PreflightLogWorker(lambda: case.config, case.store)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    await worker.drain()
    old = len(case.artifacts)
    await _publish_next_ci(case, "new", "timed_out")
    remove = case.remote.delete_ci_artifact.side_effect

    async def fail_second(repository, number, *, url):
        """模拟远端清理中途失败。"""

        if case.remote.delete_ci_artifact.await_count == 2:
            raise ProviderError("清理失败 provider-secret")
        await remove(repository, number, url=url)

    case.remote.delete_ci_artifact.side_effect = fail_second
    await worker.drain()
    job = case.store.get_preflight_log_delivery("new")
    assert job["status"] == "queued" and job["cleanup_only"] and "provider-secret" not in job["error"]
    assert len(case.artifacts) == old
    assert case.store.get_preflight_run("new")["status"] == "timed_out"
    writes = case.remote.set_commit_status.await_count
    comments = case.remote.update_change_request_comment.await_count
    case.store.update_preflight_log_delivery("new", 1, status="queued", attempts=1)
    await PreflightLogWorker(lambda: case.config, StateStore(case.config.database.path)).drain()
    assert case.store.get_preflight_log_delivery("new")["status"] == "completed"
    assert len(case.artifacts) == 1
    assert case.remote.put_ci_artifact.await_count == old + 1
    assert case.remote.set_commit_status.await_count == writes
    assert case.remote.update_change_request_comment.await_count == comments
    assert case.remote.delete_ci_artifact.await_count == old + 1


@pytest.mark.parametrize("failure", ["response", "database"])
@pytest.mark.parametrize("next_status", ["success", "failure"])
async def test_superseded_unconfirmed_artifact_cleanup(github_logs, monkeypatch, failure, next_status):
    """平台收卷后响应中断或登记失败，新的运行仍能接管本 PR 的遗留卷。"""

    case = github_logs
    executor = PreflightExecutor(case.config, case.store)
    await executor._publish_terminal_result(case.repository, case.result)
    worker = PreflightLogWorker(lambda: case.config, case.store)

    async def lose_response(*args, **kwargs):
        """模拟平台已接收请求，客户端未取得编号。"""

        await case.put(*args, **kwargs)
        raise TimeoutError("响应中断")

    def fail_save(*args, **kwargs):
        """模拟已取得编号但落库失败。"""

        raise OSError("登记失败")

    with monkeypatch.context() as patch:
        if failure == "response":
            patch.setattr(case.remote.put_ci_artifact, "side_effect", lose_response)
        else:
            patch.setattr(case.store, "save_preflight_log_artifact", fail_save)
        await worker.drain()
    name, body = next(iter(case.artifacts.items()))
    assert not case.store.preflight_log_artifacts(case.result.run_id, 1)
    assert case.store.needs_github_log_cleanup("demo", 7, ARTIFACT_LAYOUT)

    async def verify(repo, number, **fields):
        """只认可本卷与原提交对应的完整内容。"""

        assert repo.id == "demo" and number == 7
        assert fields == dict(name=name, head_sha=case.result.head_sha,
                              digest=stable_hash(name, hashlib.sha256(body.encode()).hexdigest()))
        return True

    async def delete(repo, number, *, name):
        """只删除指定名称的卷，保留手工上传。"""

        assert repo.id == "demo" and number == 7
        case.artifacts.pop(name)

    case.artifacts["CI 第1卷 - 123456789abc"] = "手动报告"
    case.remote.verify_ci_artifact.side_effect = verify
    case.remote.delete_own_ci_artifact.side_effect = delete
    await _publish_next_ci(case, "next", next_status, new_head=next_status == "success")
    assert await executor.deliver_log_attachment(case.result.run_id, 1) == "obsolete"
    await PreflightLogWorker(lambda: case.config, StateStore(case.store.path)).drain()
    assert case.store.get_preflight_log_delivery("next")["status"] == "completed"
    assert name not in case.artifacts and len(case.artifacts) == (1 if next_status == "success" else 2)
    case.remote.delete_own_ci_artifact.assert_awaited_once_with(case.repository, 7, name=name)
    assert not case.store.obsolete_preflight_artifacts(case.store.get_preflight_run("next"), ARTIFACT_LAYOUT)


@pytest.mark.parametrize("mode", ["migration", "retry", "cleanup", "other-instance", "other-pr", "other-project"])
async def test_legacy_artifact_after_project_case_change(github_logs, mode):
    """兼容换址前的旧指纹；跨实例、跨项目及跨 PR 均不得查删。"""

    case = github_logs
    worker = PreflightLogWorker(lambda: case.config, case.store)
    executor = PreflightExecutor(case.config, case.store)
    original = "Owner/DeMo"
    case.repository.project = original
    await executor._publish_terminal_result(case.repository, case.result)
    case.remote.put_ci_artifact.side_effect = TimeoutError("分卷响应丢失")
    await worker.drain()
    run_id = case.result.run_id
    name = case.remote.put_ci_artifact.await_args.kwargs["name"]
    head = case.result.head_sha
    base = case.remote.config.base_url
    canonical = stable_hash(base.rstrip("/"), original.lower(), 7, name, head)
    old_base = "https://other.example/api/v3" if mode == "other-instance" else base
    old_project = "Other/DeMo" if mode == "other-project" else original
    legacy = stable_hash(old_base, old_project, 8 if mode == "other-pr" else 7, name, head)
    with case.store.connect() as db:
        assert db.execute("SELECT upload_scope FROM preflight_log_artifacts").fetchone()[0] == canonical
        revision = db.execute("SELECT config_revision FROM preflight_runs WHERE run_id=?", (run_id,)).fetchone()[0]
        db.execute("UPDATE preflight_log_artifacts SET upload_scope=? WHERE run_id=?", (legacy, run_id))
        if mode == "migration":
            # 切换前有确切的旧项目名，即使没有历史配置也能升级。
            upgrade_artifact_scopes(db, case.repository.id, base, original)
            assert db.execute("SELECT upload_scope FROM preflight_log_artifacts").fetchone()[0] == canonical
    if mode != "migration":
        case.store.save_config_version(revision, json.dumps({
            "providers": {"github-main": {"kind": "github", "base_url": old_base}},
            "repositories": [{"id": case.repository.id, "provider": "github-main",
                              "project": f"git@github.com:{old_project}.git", "workspace": "demo"}],
        }), "test")
    case.repository.project = "OWNER/Demo"
    if mode == "retry":
        case.remote.put_ci_artifact.side_effect = case.put
        case.store.update_preflight_log_delivery(run_id, 1, status="queued", attempts=1)
        await worker.drain()
        assert case.store.get_preflight_log_upload(run_id)["status"] == "completed"
        with case.store.connect() as db:
            assert db.execute("SELECT upload_scope FROM preflight_log_artifacts").fetchone()[0] == canonical
        return
    await _publish_next_ci(case, "passed", "success")
    case.remote.verify_ci_artifact.return_value = True
    if mode.startswith("other-"):
        with pytest.raises(ProviderError, match="目标不匹配"):
            await executor.deliver_log_attachment("passed", 1)
        case.remote.verify_ci_artifact.assert_not_awaited()
        case.remote.delete_own_ci_artifact.assert_not_awaited()
        return
    assert await executor.deliver_log_attachment("passed", 1) == "completed"
    case.remote.delete_own_ci_artifact.assert_awaited_once_with(case.repository, 7, name=name)


async def test_unconfirmed_artifact_preserves_original_upload_scope(github_logs):
    """项目迁移后不能用旧意图查删新项目的卷，恢复原项目后仍能继续补偿。"""

    case = github_logs
    worker = PreflightLogWorker(lambda: case.config, case.store)
    executor = PreflightExecutor(case.config, case.store)
    await executor._publish_terminal_result(case.repository, case.result)
    case.remote.put_ci_artifact.side_effect = TimeoutError("无法确认是否收到分卷")
    await worker.drain()
    await _publish_next_ci(case, "passed", "success")
    original = case.repository.project
    case.repository.project = "another/project"
    with pytest.raises(ProviderError, match="目标不匹配"):
        await executor.deliver_log_attachment("passed", 1)
    case.remote.verify_ci_artifact.assert_not_awaited()
    assert case.store.needs_github_log_cleanup("demo", 7, ARTIFACT_LAYOUT)
    case.repository.project = original
    case.remote.verify_ci_artifact.return_value = False
    assert await executor.deliver_log_attachment("passed", 1) == "completed"
    case.remote.delete_own_ci_artifact.assert_not_awaited()
    assert not case.store.needs_github_log_cleanup("demo", 7, ARTIFACT_LAYOUT)


@pytest.mark.parametrize("mode", ["ok", "missing", "different-sha", "different-body", "duplicate", "unavailable"])
async def test_verify_unconfirmed_github_artifact(github_logs, mode):
    """按全部提交分页核对唯一卷名和摘要，不能按名称前缀清理或遗漏旧提交。"""

    case = github_logs
    provider = GitHubProvider("github-main", case.config.providers["github-main"], case.config.scanner, token="test")
    await provider.close()
    name = "CI 第1卷 - 0123456789ab"
    body = "<pre>已脱敏</pre>"
    digest = stable_hash(name, hashlib.sha256(body.encode()).hexdigest())
    item = dict(name=name, number=9, type="embedded_html", commit_oid=case.result.head_sha, body=body)
    methods = []

    def handler(request):
        """模拟 PR 当前版本已变化，目标分卷在列表第二页。"""

        methods.append(request.method)
        assert request.headers["X-GitHub-Api-Version"] == "2026-03-10"
        path = "/repos/owner/demo/pulls/7/artifacts"
        if request.method == "DELETE":
            assert request.url.path == f"{path}/{name}"
            return httpx.Response(204)
        assert request.url.path == path and request.url.params["commit_oid"] == "all"
        if request.url.params["page"] == "1":
            return httpx.Response(200, json=[dict(item, number=10, name=name + "x")], headers={"Link": '<next>; rel="next"'})
        if mode == "unavailable":
            return httpx.Response(403)
        if mode == "different-sha":
            item["commit_oid"] = "b" * 40
        if mode == "different-body":
            item["body"] = "手动修改"
        matches = [item, dict(item, number=11)] if mode == "duplicate" else [item]
        return httpx.Response(200, json=[] if mode == "missing" else matches)

    provider.client = httpx.AsyncClient(base_url=provider.config.base_url, transport=httpx.MockTransport(handler))
    async with provider:
        check = provider.verify_ci_artifact(case.repository, 7, name=name, head_sha=case.result.head_sha, digest=digest)
        if mode == "ok":
            assert await check
            await provider.delete_own_ci_artifact(case.repository, 7, name=name)
        elif mode == "missing":
            assert not await check
        else:
            with pytest.raises(ProviderError):
                await check
    assert methods == (["GET", "GET", "DELETE"] if mode == "ok" else ["GET", "GET"])


async def test_github_success_waits_for_inflight_first_part(github_logs):
    """第一卷发送尚未返回时 CI 已通过，后台等待登记后清理，不产生遗留报告。"""

    case = github_logs
    case.repository.preflight.publish_failure_comment = False
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(repository, number, **kwargs):
        """模拟旧任务已经发出请求，尚未获知远端编号。"""

        entered.set()
        await release.wait()
        return await case.put(repository, number, **kwargs)

    case.remote.put_ci_artifact.side_effect = hold
    worker = PreflightLogWorker(lambda: case.config, case.store)
    old = asyncio.create_task(worker.drain())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await _publish_next_ci(case, "passed", "success")
        job = case.store.get_preflight_log_delivery("passed")
        assert job["cleanup_only"] and job["status"] == "queued"
        cleanup = asyncio.create_task(worker.deliver(job))
        await asyncio.sleep(0.05)
        assert not cleanup.done()
    finally:
        release.set()
        await old
    await asyncio.wait_for(cleanup, 5)
    assert case.store.get_preflight_log_delivery("passed")["status"] == "completed"
    assert not case.artifacts and not case.comments
    case.remote.delete_ci_artifact.assert_awaited_once()
    assert [c.kwargs["state"] for c in case.remote.set_commit_status.await_args_list] == ["failure", "success"]


async def test_github_stale_success_cannot_remove_new_report(github_logs):
    """成功清理尚未消费就发生下一轮失败，不能清空旧报告或新失败评论。"""

    case = github_logs
    worker = PreflightLogWorker(lambda: case.config, case.store)
    await PreflightExecutor(case.config, case.store)._publish_terminal_result(case.repository, case.result)
    await worker.drain()
    old = set(case.artifacts)
    await _publish_next_ci(case, "passed", "success")
    await _publish_next_ci(case, "latest", "failure")
    await worker.deliver(case.store.get_preflight_log_delivery("passed"))
    assert case.store.get_preflight_log_delivery("passed")["status"] == "obsolete"
    assert old == set(case.artifacts) and len(case.comments) == 1
    case.remote.delete_ci_artifact.assert_not_awaited()
    case.remote.update_change_request_comment.side_effect = ProviderError("无法更新评论")
    await worker.drain()
    assert old < set(case.artifacts)
    case.remote.delete_ci_artifact.assert_not_awaited()
    assert case.store.get_preflight_log_delivery("latest")["status"] == "queued"


async def test_github_cleanup_scope_includes_partial_attempts(github_logs):
    """覆盖历史尝试和半途失败的已上传卷，跳过其他仓库、PR、手动任务和旧版分段评论。"""

    case = github_logs
    for rid, repo, number, trigger, layout in [
        ("other-repo", "elsewhere", 7, "event", ARTIFACT_LAYOUT),
        ("other-pr", "demo", 8, "event", ARTIFACT_LAYOUT),
        ("manual", "demo", 7, "manual", ARTIFACT_LAYOUT),
        ("legacy", "demo", 7, "event", "legacy"),
        ("previous", "demo", 7, "event", ARTIFACT_LAYOUT),
    ]:
        with case.store.connect() as connection:
            connection.execute(
                """INSERT INTO preflight_runs
                (run_id,idempotency_key,repository_id,number,head_sha,config_revision,trigger_source,
                 status,attempts,started_at) VALUES (?,?,?,?,?,?,?,'error',2,0)""",
                (rid, rid, repo, number, "a" * 40, "demo", trigger),
            )
        case.store.save_preflight_log_upload(rid, 1, status="failed", attempts=1, layout_key=layout)
        case.store.save_preflight_log_artifact(rid, 1, 1, "hash", f"{case.web_url}/artifacts/123")
    case.remote.delete_ci_artifact.side_effect = None
    await _publish_next_ci(case, "passed", "success")
    await PreflightLogWorker(lambda: case.config, case.store).drain()
    case.remote.delete_ci_artifact.assert_awaited_once_with(case.repository, 7, url=case.web_url + "/artifacts/123")
    assert not case.store.preflight_log_artifacts("previous", 1)
    for rid in ("other-repo", "other-pr", "manual", "legacy"):
        assert len(case.store.preflight_log_artifacts(rid, 1)) == 1


async def test_github_restart_replaces_progress_without_new_artifact(github_logs):
    """已完成附件发布的任务恢复时，更新评论而非仅清理历史卷。"""

    case = github_logs
    executor = PreflightExecutor(case.config, case.store)
    await executor._publish_terminal_result(case.repository, case.result)
    run_id = case.result.run_id
    case.store.begin_preflight_diagnosis(run_id, "diagnoser")
    case.store.link_preflight_diagnosis_run(run_id, "interrupted-agent")
    assert case.store.mark_preflight_diagnosis_running(run_id, "interrupted-agent")
    worker = PreflightLogWorker(lambda: case.config, case.store)
    await worker.drain()
    assert "CI 失败诊断中" in case.comments["1"] and "/artifacts/1" in case.comments["1"]
    assert case.store.get_preflight_log_delivery(run_id)["cleanup_only"]
    case.store.recover_interrupted_work()
    await worker.drain()
    assert "CI 失败诊断异常" in case.comments["1"] and "CI 失败诊断中" not in case.comments["1"]
    assert "/artifacts/1" in case.comments["1"] and case.created == ["1"]
    case.remote.put_ci_artifact.assert_awaited_once()
