"""验证 CI 提速路径不跳过检查、不跨请求复用未受信的准备产物。"""

import asyncio
import os
import sys
from contextlib import contextmanager
from unittest.mock import AsyncMock

import pytest

from teamwork_review_agents.ci_snapshot import CISnapshot
from teamwork_review_agents.config import PreflightConfig, parse_config_data
from teamwork_review_agents.environment import SecretRedactor, resolve_repository_process_environment
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.preflight import (
    PreflightExecutor, StepExecutionOutcome, _read_bounded_stream, build_preflight_environment,
    preflight_idempotency_key, run_ci_pipeline,
)
from teamwork_review_agents.preflight_cache import repository_cache_root
from teamwork_review_agents.providers.github import GitHubProvider
from teamwork_review_agents.state import StateStore


def configuration(tmp_path, **options):
    """测试使用临时配置和完全本地的命令。"""

    return parse_config_data({
        "database": {"path": str(tmp_path / "state.db")},
        "providers": {"github-main": {
            "kind": "github", "base_url": "https://api.github.com", "token_env": "GITHUB_TOKEN",
        }},
        "repositories": [{
            "id": "demo", "provider": "github-main", "project": "owner/demo", "workspace": str(tmp_path / "base"),
            "environment": {"GITHUB_TOKEN": {"value": "test-credential"}},
            "preflight": {
                "enabled": True,
                "steps": [{"name": "检查", "command": [sys.executable, "-c", "print('checked')"]}],
                **options,
            },
        }],
    }, tmp_path / "config.yaml")


@pytest.mark.parametrize("path", [".", "", "../outside", ".git/data", "C:/venv", "/root", "a/../b"])
def test_invalid_snapshot_paths(path):
    """快照配置必须是工作区内独立路径。"""

    with pytest.raises(ValueError):
        PreflightConfig(snapshot_paths=[path])


async def test_ci_snapshot_scope_fallback_and_secret(tmp_path, monkeypatch):
    """模拟独立检出、手动预热、跨 PR 隔离、清单变化、归档损坏及数量回收。"""

    monkeypatch.setenv("HOST_TEST_KEY", "secret-ci-value")
    config = configuration(
        tmp_path, snapshot_enabled=True, snapshot_paths=["deps"], snapshot_inputs=["setup.txt"],
        environment={"BUILD_KEY": {"secret": True, "from_system": "HOST_TEST_KEY"}, "WORKERS": 2},
        prepare_steps=[{"name": "安装", "command": [sys.executable, "-c",
            "from pathlib import Path; p=Path('deps'); p.mkdir(); (p/'ok').write_text('ready'); print('installed')"]}],
        steps=[{"name": "检查", "command": [sys.executable, "-c",
            "from pathlib import Path; import os; assert Path('deps/ok').read_text()=='ready'; "
            "assert os.environ['WORKERS']=='2'; print(os.environ['BUILD_KEY']); print('checked')"]}],
    )
    repo = config.repositories[0]
    assert "BUILD_KEY" not in resolve_repository_process_environment(config, repo, "demo").process_values
    assert not repo.preflight.environment["BUILD_KEY"].expose_to_prompt
    root = repository_cache_root(config, repo) / "ci-snapshots"

    async def run(index, scope, *, lock="1", script="v1", expected="miss"):
        """每次用空目录，验证恢复结果与准备阶段编号。"""

        cwd = tmp_path / str(index)
        cwd.mkdir()
        (cwd / "requirements.txt").write_text(lock)
        (cwd / "setup.txt").write_text(script)
        performance = {}
        updates = AsyncMock()
        logs = AsyncMock()
        result = await run_ci_pipeline(
            config, repo, cwd=cwd, environment=build_preflight_environment(),
            on_step_update=updates, on_output=logs, performance=performance, secrets=(), scope=scope,
        )
        assert result.status == "success" and "checked" in result.output
        assert "secret-ci-value" not in result.output + str(logs.await_args_list)
        assert "********" in result.output
        assert performance["snapshot"] == expected and performance["check_seconds"] >= 0
        assert ("installed" in result.output) == (expected != "hit")
        assert updates.await_args_list[0].args[0].step_index == 0
        assert updates.await_args_list[-1].args[0].step_index == 1
        assert (updates.await_args_list[0].args[0].status == "skipped") == (expected == "hit")

    await run(1, (1, "fork"))
    await run(2, (1, "fork"), expected="hit")
    await run(3, (2, "fork"))
    await run(4, None)
    await run(5, (3, "fork"), expected="hit")
    await run(6, None, lock="2")
    await run(7, None, lock="2", script="v2")
    # 新容量能让多份隔离结果与预热版本共存。
    assert len(list(root.iterdir())) == 5
    for archive in root.glob("*/artifacts.tar"):
        archive.write_bytes(b"broken")
    await run(8, None, lock="2", script="v2", expected="fallback")
    await run(9, None, lock="2", script="v2", expected="hit")
    monkeypatch.setenv("HOST_TEST_KEY", "other-secret")
    await run(10, None, lock="2", script="v2")


@pytest.mark.skipif(os.name != "posix", reason="仅 POSIX 文件系统支持独立执行位")
@pytest.mark.parametrize("direct", [True, False])
async def test_snapshot_checks_script_permissions_in_checkout(tmp_path, direct):
    """同一脚本只改执行位，直接调用必须重新验证，解释器读取仍可命中。"""

    command = ["./scripts/prepare"] if direct else ["/bin/sh", "./scripts/prepare"]
    config = configuration(
        tmp_path, snapshot_enabled=True, snapshot_paths=["deps"],
        prepare_steps=[{"name": "准备", "command": command}],
    )

    async def run(name, mode):
        """每次使用干净检出，复用同一份预热缓存。"""

        cwd = tmp_path / name
        (cwd / "scripts").mkdir(parents=True)
        (cwd / "requirements.txt").write_text("demo")
        script = cwd / "scripts/prepare"
        script.write_text("#!/bin/sh\nmkdir deps\necho ready > deps/ok\n")
        script.chmod(mode)
        stats = {}
        result = await run_ci_pipeline(
            config, config.repositories[0], cwd=cwd, environment=build_preflight_environment(),
            on_step_update=AsyncMock(), on_output=AsyncMock(), performance=stats, secrets=(),
        )
        return result.status, stats["snapshot"], (cwd / "deps/ok").exists()

    assert await run("warm", 0o755) == ("success", "miss", True)
    assert await run("same", 0o755) == ("success", "hit", True)
    if direct:
        assert await run("no-exec", 0o644) == ("error", "fallback", False)
        assert await run("owner-only", 0o700) == ("success", "miss", True)
    else:
        assert await run("readable", 0o644) == ("success", "hit", True)


@pytest.mark.parametrize("by_bytes", [True, False])
async def test_ci_cache_retains_warm_version_under_pressure(tmp_path, monkeypatch, by_bytes):
    """用小归档模拟条数及空间压力，默认分支预热优先，私有缓存只能在本请求恢复。"""

    from teamwork_review_agents import workspace_snapshot

    config = configuration(tmp_path, runtime_cache_paths=["tool"], steps=[{
        "name": "检查", "command": [sys.executable, "-c", "import os; os.makedirs('tool', exist_ok=True)"],
    }])
    repo = config.repositories[0]
    root = repository_cache_root(config, repo) / "ci-snapshots"

    async def run(name, lock, number):
        """模拟一次独立 CI 检出。"""

        cwd = tmp_path / name
        cwd.mkdir()
        (cwd / "requirements.txt").write_text(lock)
        stats = {}
        result = await run_ci_pipeline(
            config, repo, cwd=cwd, environment=build_preflight_environment(), on_step_update=AsyncMock(),
            on_output=AsyncMock(), performance=stats, secrets=(), scope=(number, "fork") if number else None,
        )
        assert result.status == "success"
        return stats["runtime_cache_reason"]

    assert "没有" in await run("main", "stable", None)
    if by_bytes:
        size = next(root.glob("*/artifacts.tar")).stat().st_size
        monkeypatch.setattr(workspace_snapshot, "MAX_SNAPSHOT_BYTES_PER_REPOSITORY", 4 * size)
    else:
        monkeypatch.setattr(workspace_snapshot, "MAX_CI_SNAPSHOTS_PER_REPOSITORY", 4)
    assert "输入不同" in await run("first", "other", 1)
    for number in range(2, 6):
        assert "隔离" in await run(f"pr{number}", "other", number)
    assert len(list(root.iterdir())) == 4
    assert "默认分支" in await run("from-main", "stable", 7)
    assert "本请求" in await run("hot", "other", 5)
    assert "隔离" in await run("evicted", "other", 1)


async def test_output_batches_keep_utf8_secrets_and_last_bytes():
    """凭据、多字节字符跨边界时，实时日志和有界尾部保持一致。"""

    reader = asyncio.StreamReader()
    logs = AsyncMock()
    data = ("a" * 65532 + "secret-marker" + "中文" * 30000 + "结束").encode()
    for index in range(0, len(data), 32):
        reader.feed_data(data[index:index + 32])
    reader.feed_eof()
    result = await _read_bounded_stream(reader, 1024, bytearray(), logs, batch=True,
                                        redactor=SecretRedactor(["secret-marker"]))
    full = "".join(call.args[0] for call in logs.await_args_list)
    assert full == data.decode().replace("secret-marker", "********")
    assert logs.await_count < 8
    assert full.endswith(result) and result.endswith("结束") and len(result.encode()) <= 1024


@pytest.mark.parametrize("setting,source_changed", [(None, True), (True, True), (False, True), (None, False)])
async def test_only_source_head_stops_automatic_ci(tmp_path, monkeypatch, snapshot_factory, setting, source_changed):
    """通过真实状态库推进代次。取消不能发布失败报告，也不能复用旧代次。"""

    # 默认开启。目标分支更新必须等真实命令完成，并复用同一代的检查结果。
    enabled = source_changed and setting is not False
    options = {} if setting is None else {"cancel_superseded": setting}
    config = configuration(tmp_path, **options, steps=[{
        "name": "检查", "command": [sys.executable, "-c",
            "import pathlib,time; pathlib.Path('started').touch(); time.sleep(10 if " + str(enabled) + " else 0.4)"],
    }])
    store = StateStore(config.database.path)
    store.initialize()
    executor = PreflightExecutor(config, store)
    snapshot = snapshot_factory(repository_id="demo", provider="github-main", head_sha="a" * 40)
    event = detect_events(None, snapshot, emit_initial=True)[0]
    store.save_snapshot_and_events(snapshot, [event])
    statuses = AsyncMock(return_value=None)
    comments = AsyncMock()
    monkeypatch.setattr(executor, "_set_remote_status", statuses)
    monkeypatch.setattr(executor, "_sync_failure_comment_safely", comments)

    @contextmanager
    def checkout(*args, **kwargs):
        """替代远程检出，实际执行本地命令。"""

        yield tmp_path

    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree", checkout)
    task = asyncio.create_task(executor.ensure_passed(event))
    async with asyncio.timeout(5):
        while not (tmp_path / "started").exists() and not task.done():
            await asyncio.sleep(0.02)
    assert (tmp_path / "started").exists()
    changed = snapshot.model_copy(update={("head_sha" if source_changed else "target_head_sha"): "b" * 40})
    store.save_snapshot_and_events(changed, [])
    result = await asyncio.wait_for(task, 5)
    assert result.status == ("superseded" if enabled else "success")
    detail = store.get_preflight_run(result.run_id)
    assert detail["performance"]["check_seconds"] > 0
    # 旧提交被替换时也保留已经采集的峰值，复用记录沿用首次执行数据。
    assert detail["performance"]["peak_rss_bytes"] > 0
    assert store.get_event_detail(event.id)["preflight"]["peak_rss_bytes"] == detail["performance"]["peak_rss_bytes"]
    assert detail["steps"][0]["status"] == ("cancelled" if enabled else "success")
    # 没有平台返回的状态 ID，不能把未知归属的同 SHA 状态写成错误。
    assert [call.kwargs["state"] for call in statuses.await_args_list] == (
        ["pending", "running"] if enabled else ["pending", "running", "success"]
    )
    if not source_changed:
        later = event.model_copy(update={"new": changed, "current": changed, "batch_id": "next"})
        reused = await executor.ensure_passed(later)
        assert reused.reused and reused.run_id == result.run_id
    if enabled:
        comments.assert_not_awaited()
        replay = event.model_copy(update={"source_generation": 3})
        assert preflight_idempotency_key(config, replay) != preflight_idempotency_key(config, event)


@pytest.mark.parametrize("order", [
    "during", "before", "archived", "legacy", "different-context", "changed-head",
    "changed-steps", "archived-changed-steps", "unrelated-config",
])
async def test_github_shared_commit_keeps_other_pr_result(tmp_path, monkeypatch, snapshot_factory, order):
    """共享提交只保护执行配置仍有效的结论，检查步骤变更后不能沿用旧绿灯。"""

    config = configuration(tmp_path, cache_enabled=False)
    store = StateStore(config.database.path)
    store.initialize()
    executor = PreflightExecutor(config, store)
    first = snapshot_factory(provider="github-main", number=7, source_branch="a", target_branch="main")
    second = first.model_copy(update={"number": 8, "source_branch": "b", "target_branch": "release"})
    a, b = [detect_events(None, snap, emit_initial=True)[0] for snap in (first, second)]
    store.save_snapshot_and_events(first, [a])
    store.save_snapshot_and_events(second, [b])
    changed_steps = order.endswith("changed-steps")
    posts = AsyncMock(side_effect=[{"id": index} for index in range(1, 8)])
    monkeypatch.setattr(GitHubProvider, "post_json", posts)
    reads = AsyncMock(return_value=[{"head": {"sha": second.head_sha}}])
    monkeypatch.setattr(GitHubProvider, "get_json", reads)
    monkeypatch.setattr(executor, "_sync_failure_comment_safely", AsyncMock())
    monkeypatch.setattr(executor, "_queue_log_delivery", AsyncMock())
    commands = []

    @contextmanager
    def checkout(*args, **kwargs):
        """两次检出及平台调用均不访问真实仓库。"""

        yield tmp_path

    async def run(*args, scope, **kwargs):
        """在 A 的命令阶段插入 B 的成功和 A 的源提交变化。"""

        commands.append(scope[0])
        if scope[0] == b.number:
            return StepExecutionOutcome(status="success")
        if changed_steps:
            # 在命令结束前采样，避免只验证最终失败而漏掉中途的绿色窗口。
            assert posts.await_args.args[1]["state"] == "pending"
            return StepExecutionOutcome(status="failure", failed_step="新检查", exit_code=1)
        if order == "during":
            assert (await executor.ensure_passed(b)).status_published
        store.save_snapshot_and_events(first.model_copy(update={"head_sha": "b" * 40}), [])
        return StepExecutionOutcome(status="cancelled")

    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree", checkout)
    monkeypatch.setattr("teamwork_review_agents.preflight.run_ci_pipeline", run)
    if order != "during":
        assert (await executor.ensure_passed(b)).status_published
    if order == "legacy":
        # 旧库没有远端状态位置摘要，但同一配置的成功结果仍然有效。
        with store.connect() as db:
            db.execute("UPDATE preflight_runs SET github_terminal_key=NULL WHERE number=8")
    if order.startswith("archived"):
        # 即使 B 的运行随事件清理，精简凭据也应保护已发布的状态。
        store.finish_event(b.id)
        assert store.prune_events(older_than=10**10, unmatched_older_than=10**10, max_events=10, max_attempts=3) == 1
        assert store.prune_run_history(
            ci_cutoff=10, agent_cutoff=10, ci_limit=10, agent_limit=10, max_attempts=3,
        ) == (1, 0)
        b = b.model_copy(update={"id": "next-b", "batch_id": "next"})
        store.enqueue_events([b])
    if order == "different-context":
        config.repositories[0].preflight.status_context = "other-ci"
    if order == "changed-head":
        store.save_snapshot_and_events(second.model_copy(update={"head_sha": "c" * 40}), [])
        reads.return_value = []
    if changed_steps or order == "unrelated-config":
        # 只更改报告设置时，配置版本改变但本地检查的执行指纹不变。
        options = {"steps": [{"name": "新检查", "command": [sys.executable, "-c", "raise SystemExit(1)"]}]} \
            if changed_steps else {"publish_failure_comment": False}
        config = configuration(tmp_path, cache_enabled=False, **options)
        assert config.revision != executor.config.revision
        executor = PreflightExecutor(config, store)
        monkeypatch.setattr(executor, "_sync_failure_comment_safely", AsyncMock())
        monkeypatch.setattr(executor, "_queue_log_delivery", AsyncMock())

    result = await executor.ensure_passed(a)
    assert sorted(commands) == [7, 8]
    writes = [call.args[1] for call in posts.await_args_list]
    assert {call.args[0] for call in posts.await_args_list} == {f"repos/owner/demo/statuses/{first.head_sha}"}
    if changed_steps:
        assert result.status == "failure" and result.status_published
        assert {body["context"] for body in writes} == {config.repositories[0].preflight.status_context}
        assert [body["state"] for body in writes] == ["pending", "pending", "success", "pending", "pending", "failure"]
        return
    assert result.status == "superseded" and not result.status_published
    if order != "changed-head":
        reads.assert_not_awaited()
    if order in ("different-context", "changed-head"):
        assert [body["state"] for body in writes] == ["pending", "pending", "success", "pending", "pending"]
        assert writes[-1]["context"] == config.repositories[0].preflight.status_context
    else:
        assert writes[-1]["state"] == "success"
        reused = await executor.ensure_passed(b)
        assert reused.status == "success" and reused.reused and reused.status_published
        assert posts.await_count == len(writes) and len(commands) == 2


@pytest.mark.parametrize("case", [
    "exclusive", "shared-page-two", "new-pending", "success", "unknown", "read-error", "force-push",
])
async def test_github_cancel_only_own_unused_pending(tmp_path, monkeypatch, snapshot_factory, case):
    """旧 SHA 无使用者且最近的同名等待记录属于本次运行时，才发布一次取消。"""

    config = configuration(tmp_path, cache_enabled=False)
    store = StateStore(config.database.path)
    store.initialize()
    snap = snapshot_factory(provider="github-main")
    event = detect_events(None, snap, emit_initial=True)[0]
    store.save_snapshot_and_events(snap, [event])
    updated = snap.model_copy(update={"head_sha": "b" * 40})
    context = config.repositories[0].preflight.status_context.upper()
    posts = AsyncMock(side_effect=[{"id": 11}, {"id": 12}, {"id": 13}])
    reads = []

    @contextmanager
    def checkout(*args, **kwargs):
        """只替换远端检出，代次推进和结果持久化使用真实数据库。"""

        yield tmp_path

    async def run(*args, **kwargs):
        """模拟 CI 执行期间扫描器发现同一 PR 的新提交。"""

        store.save_snapshot_and_events(updated, [])
        return StepExecutionOutcome(status="cancelled")

    async def read(self, path, *, params):
        """远端列表可与本地快照不同，分页中包含其他检查和未知 PR。"""

        reads.append((path, params["page"]))
        if path.endswith("/pulls"):
            assert params["state"] == "open"
            if case == "read-error":
                raise TimeoutError("查询超时")
            if case == "unknown":
                return [{"head": None}]
            if case == "shared-page-two":
                if params["page"] == 1:
                    return [{"head": {"sha": updated.head_sha}}] * 100
                return [{"head": {"sha": snap.head_sha}}]
            return [{"head": {"sha": updated.head_sha}}]
        assert path.endswith(f"/commits/{snap.head_sha}/statuses")
        if params["page"] == 1:
            return [{"context": "other"}] * 100
        if case == "force-push":
            store.save_snapshot_and_events(snap, [])
        latest = {"context": context, "id": 12, "state": "pending"}
        if case in {"new-pending", "success"}:
            return [{**latest, "id": 42, "state": "success" if case == "success" else "pending"}, latest]
        return [latest]

    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree", checkout)
    monkeypatch.setattr("teamwork_review_agents.preflight.run_ci_pipeline", run)
    monkeypatch.setattr(GitHubProvider, "get_json", read)
    monkeypatch.setattr(GitHubProvider, "post_json", posts)
    result = await PreflightExecutor(config, store).ensure_passed(event)
    assert result.status == "superseded" and result.remote_status_target.github_status_id == 12
    writes = [call.args[1] for call in posts.await_args_list]
    assert [body["state"] for body in writes] == ["pending", "pending"] + (["error"] if case == "exclusive" else [])
    assert reads[0] == ("repos/owner/demo/pulls", 1)
    if case == "exclusive":
        assert posts.await_args.args[0] == f"repos/owner/demo/statuses/{snap.head_sha}"
        assert "已取消" in writes[-1]["description"]
    if case == "shared-page-two":
        assert reads[-1] == ("repos/owner/demo/pulls", 2)


@pytest.mark.parametrize("before_checkout", [True, False])
async def test_superseded_before_remote_status_logs_both_heads(tmp_path, monkeypatch, snapshot_factory, before_checkout):
    """准备前和检出期间发现换代均留下真实 SHA，不能误报基础设施异常。"""

    config = configuration(tmp_path, cache_enabled=False)
    store = StateStore(config.database.path)
    store.initialize()
    executor = PreflightExecutor(config, store)
    snapshot = snapshot_factory(provider="github-main")
    event = detect_events(None, snapshot, emit_initial=True)[0]
    store.save_snapshot_and_events(snapshot, [event])
    updated = snapshot.model_copy(update={"head_sha": "f" * 40})
    if before_checkout:
        store.save_snapshot_and_events(updated, [])

    @contextmanager
    def checkout(*args, **kwargs):
        """模拟在检出期间扫描到新版本。"""

        assert not before_checkout
        store.save_snapshot_and_events(updated, [])
        yield tmp_path

    publish = AsyncMock()
    monkeypatch.setattr(executor, "_set_remote_status", publish)
    monkeypatch.setattr("teamwork_review_agents.preflight.temporary_change_request_worktree", checkout)
    result = await executor.ensure_passed(event)
    assert result.status == "superseded"
    logs = store.list_preflight_logs(result.run_id)
    assert not any(log["event_type"] == "error" for log in logs)
    assert any(log["event_type"] == "superseded" and snapshot.head_sha in log["payload"]
               and updated.head_sha in log["payload"] for log in logs)
    publish.assert_not_awaited()


@pytest.mark.skipif(sys.platform == "win32", reason="使用 POSIX 虚拟环境入口")
async def test_ci_uses_checked_out_interpreter_on_miss_and_hit(tmp_path, monkeypatch):
    """启动目录有同名文件时，仍使用当前工作区的虚拟环境及解释器链接。"""

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").touch()
    config = configuration(
        tmp_path, snapshot_enabled=True, snapshot_paths=[".venv"],
        prepare_steps=[{"name": "准备", "command": [sys.executable, "-m", "venv", "--without-pip", ".venv"]}],
        steps=[{"name": "检查", "command": [".venv/bin/python", "-c", "import sys;print(sys.prefix)"]}],
    )
    for index, status in enumerate(("miss", "hit")):
        cwd = tmp_path / str(index)
        cwd.mkdir()
        (cwd / "requirements.txt").touch()
        performance = {}
        outcome = await run_ci_pipeline(
            config, config.repositories[0], cwd=cwd, environment=build_preflight_environment(),
            on_step_update=AsyncMock(), on_output=AsyncMock(), performance=performance, secrets=(),
        )
        assert outcome.status == "success" and str(cwd.resolve() / ".venv") in outcome.output
        assert performance["snapshot"] == status


async def test_preparation_failure_never_populates_snapshot_or_runs_checks(tmp_path):
    """准备失败的产物不得用于下一次检查。"""

    config = configuration(
        tmp_path, snapshot_enabled=True, snapshot_paths=["deps"],
        prepare_steps=[{"name": "准备", "command": [sys.executable, "-c",
            "from pathlib import Path; Path('deps').mkdir(); raise SystemExit(3)"]}],
    )
    (tmp_path / "requirements.txt").touch()
    outcome = await run_ci_pipeline(
        config, config.repositories[0], cwd=tmp_path, environment=build_preflight_environment(),
        on_step_update=AsyncMock(), on_output=AsyncMock(), performance={}, secrets=(),
    )
    assert outcome.status == "failure" and outcome.failed_step == "准备"
    assert "checked" not in outcome.output
    assert not (repository_cache_root(config, config.repositories[0]) / "ci-snapshots").exists()


async def test_output_low_volume_progress_before_eof():
    """少量输出即使带有跨块脱敏，也能在命令结束前展示完整进度行。"""

    reader = asyncio.StreamReader()
    ready = asyncio.Event()
    output = []

    async def save(text):
        """模拟追加一次实时输出。"""

        output.append(text)
        ready.set()

    task = asyncio.create_task(_read_bounded_stream(
        reader, 100, bytearray(), save, batch=True, redactor=SecretRedactor(["fake-long-credential"]),
    ))
    reader.feed_data(b"ok\nfake-long")
    try:
        await asyncio.wait_for(ready.wait(), timeout=2)
        assert output == ["ok\n"]
    finally:
        reader.feed_data(b"-credential\n")
        reader.feed_eof()
        assert await task == "ok\n********\n"


@pytest.mark.parametrize("name", ["HOME", "GITHUB_TOKEN", "git_askpass", "teamwork_preflight"])
def test_ci_managed_variables_stay_protected(name):
    """独立变量不能覆盖临时目录或绕开已有平台凭据策略。"""

    with pytest.raises(ValueError, match="保留变量"):
        PreflightConfig(environment={name: "test"})


@pytest.mark.parametrize("paths", [["."], ["../node"], [".git/data"], ["tools", "tools/node"]])
def test_runtime_paths_are_isolated(paths):
    """环境目录不能越界，也不能与依赖快照双重归档。"""

    with pytest.raises(ValueError):
        PreflightConfig(runtime_cache_paths=paths)
    with pytest.raises(ValueError):
        PreflightConfig(snapshot_enabled=True, snapshot_paths=["tools"], runtime_cache_paths=["tools/node"],
                        prepare_steps=[{"name": "准备", "command": ["install"]}])


async def test_runtime_cache_keeps_checks_and_isolation(tmp_path):
    """模拟单脚本的工具安装，锁文件、额外版本、脚本、默认分支预热及请求范围均参与验证。"""

    config = configuration(
        tmp_path, runtime_cache_paths=["tools/node"], runtime_cache_inputs=["version.txt"],
        steps=[{"name": "检查", "command": [sys.executable, "ci.py"]}],
    )
    repo = config.repositories[0]
    script = """
# 每次都检查工具版本，仅缺失时生成工具文件。
from pathlib import Path
root = Path("tools/node")
installed = root / "installed"
print("warm" if installed.exists() else "cold")
root.mkdir(parents=True, exist_ok=True)
if not installed.exists():
    installed.write_text(Path("version.txt").read_text())
assert installed.read_text() == Path("version.txt").read_text()
print("checked")
if Path('fail').exists():
    raise SystemExit(1)
"""

    async def run(folder, scope, expected, *, version="1", lock="base", extra="", fail=False, collision=False):
        """每次使用空检出，确保命中来自缓存。"""

        cwd = tmp_path / folder
        cwd.mkdir()
        (cwd / "ci.py").write_text(script + extra, encoding="utf-8")
        (cwd / "version.txt").write_text(version)
        (cwd / "requirements.txt").write_text(lock)
        if fail:
            (cwd / "fail").touch()
        if collision:
            (cwd / "tools/node").mkdir(parents=True)
            (cwd / "tools/node/source").write_text("keep")
        stats = {}
        result = await run_ci_pipeline(
            config, repo, cwd=cwd, environment=build_preflight_environment(), on_step_update=AsyncMock(),
            on_output=AsyncMock(), performance=stats, secrets=(), scope=scope,
        )
        assert result.status == ("failure" if fail else "success")
        assert "checked" in result.output and ("warm" if expected == "hit" else "cold") in result.output
        assert stats["runtime_cache"] == expected and stats["runtime_restore_seconds"] >= 0
        if fail or expected == "hit" or collision:
            assert "runtime_save_seconds" not in stats
        if collision:
            assert (cwd / "tools/node/source").read_text() == "keep"

    await run("failed", (1, "fork"), "miss", fail=True)
    await run("first", (1, "fork"), "miss")
    await run("retry", (1, "fork"), "hit")
    await run("other", (2, "fork"), "miss")
    await run("manual", None, "miss")
    await run("another", (3, "fork"), "hit")
    await run("source", (3, "fork"), "fallback", collision=True)
    await run("version", (3, "fork"), "miss", version="2")
    await run("lock", (3, "fork"), "miss", version="2", lock="new")
    await run("script", (3, "fork"), "miss", version="2", lock="new", extra="# 版本变更")


@pytest.mark.parametrize("warm_scope", [None, (7, "fork")], ids=["shared", "request"])
async def test_runtime_cache_follows_check_order(tmp_path, warm_scope):
    """同一请求反转依赖后，应由新的首个步骤安装工具，不能恢复原顺序的产物。"""

    script = """
from pathlib import Path
import sys

# 模拟两个检查共用工具目录，只有首个检查需要安装。
owner = Path("tools/owner")
owner.parent.mkdir(exist_ok=True)
if not owner.exists():
    owner.write_text(sys.argv[1])
"""

    async def run(folder, first, second, scope=(7, "fork")):
        """保持命令、声明顺序和输入不变，每次在新检出中验证实际产物。"""

        config = configuration(
            tmp_path, parallel_enabled=True, runtime_cache_paths=["tools"],
            steps=[
                {"name": "A", "command": [sys.executable, "-c", script, "A"], "depends_on": first},
                {"name": "B", "command": [sys.executable, "-c", script, "B"], "depends_on": second},
            ],
        )
        cwd = tmp_path / folder
        cwd.mkdir()
        (cwd / "requirements.txt").touch()
        stats = {}
        result = await run_ci_pipeline(
            config, config.repositories[0], cwd=cwd, environment=build_preflight_environment(),
            on_step_update=AsyncMock(), on_output=AsyncMock(), performance=stats, secrets=(), scope=scope,
        )
        assert result.status == "success"
        return stats["runtime_cache"], (cwd / "tools/owner").read_text()

    assert await run("warm", [], ["A"], warm_scope) == ("miss", "A")
    assert await run("implicit", None, None) == ("hit", "A")
    assert await run("reverse", ["B"], []) == ("miss", "B")
    assert await run("repeat", ["B"], []) == ("hit", "B")


def test_runtime_cache_keys_use_effective_schedule(tmp_path):
    """调度配置仅影响运行环境，等价依赖和串行时未生效的并行设置不应导致失效。"""

    (tmp_path / "requirements.txt").touch()
    environment = build_preflight_environment()

    def keys(*, parallel=True, limit=2, dependencies=None):
        """同时比较公共预热键和请求隔离键。"""

        command = [sys.executable, "-V"]
        config = configuration(
            tmp_path, parallel_enabled=parallel, max_parallel_steps=limit,
            snapshot_enabled=True, snapshot_paths=["deps"], runtime_cache_paths=["tools"],
            prepare_steps=[{"name": "准备", "command": command}],
            steps=[
                {"name": "A", "command": command},
                {"name": "B", "command": command},
                {"name": "C", "command": command, "depends_on": dependencies},
            ],
        )
        args = (config, config.repositories[0], tmp_path, environment, {}, (7, "fork"), lambda: False)
        return CISnapshot.plan(*args).keys, CISnapshot.plan(*args, runtime=True).keys

    snapshot, runtime = keys()
    assert keys(dependencies=["B", "A"]) == (snapshot, runtime)
    serial = keys(parallel=False)
    assert keys(parallel=False, limit=1, dependencies=[]) == serial
    for prepare_keys, runtime_keys in (serial, keys(limit=1), keys(dependencies=[])):
        assert prepare_keys == snapshot
        assert all(old != new for old, new in zip(runtime, runtime_keys, strict=True))


async def test_runtime_cache_coexists_with_dependency_snapshot(tmp_path):
    """准备可跳过，脚本内的自检无论是否命中都要执行。"""

    config = configuration(
        tmp_path, snapshot_enabled=True, snapshot_paths=["deps"], runtime_cache_paths=["tools"],
        prepare_steps=[{"name": "准备", "command": [sys.executable, "-c", "from pathlib import Path; Path('deps').mkdir()"]}],
        steps=[{"name": "检查", "command": [sys.executable, "-c",
            "from pathlib import Path; assert Path('deps').exists(); Path('tools').mkdir(exist_ok=True); print('self-test')"]}],
    )
    for index, status in enumerate(("miss", "hit")):
        cwd = tmp_path / str(index)
        cwd.mkdir()
        (cwd / "requirements.txt").touch()
        stats = {}
        result = await run_ci_pipeline(
            config, config.repositories[0], cwd=cwd, environment=build_preflight_environment(),
            on_step_update=AsyncMock(), on_output=AsyncMock(), performance=stats, secrets=(),
        )
        assert result.status == "success" and "self-test" in result.output
        assert stats["snapshot"] == stats["runtime_cache"] == status


def test_shared_host_capacity(monkeypatch):
    """机器空闲时也不超过两个命令，固定上限更小就服从上限，负载不可用时保守运行。"""

    from types import SimpleNamespace
    from teamwork_review_agents import ci_performance as timing

    def sample(cores=12, available=12, cpu=20):
        """控制宿主采样，不使用测试机的真实负载。"""

        monkeypatch.setattr(timing, "_sample_expiry", 0)
        monkeypatch.setattr(timing, "_sample", (1, "测试"))
        monkeypatch.setattr(timing.psutil, "cpu_count", lambda: cores)
        monkeypatch.setattr(timing.psutil, "virtual_memory", lambda: SimpleNamespace(available=available * 1024**3))
        monkeypatch.setattr(timing.psutil, "cpu_percent", lambda interval: cpu)
        return timing.command_capacity(True, 8)[0]

    assert sample() == 2
    assert timing.command_capacity(True, 1)[0] == 1
    assert timing.command_capacity(False, 5)[0] == 5
    assert timing.command_capacity(False, None)[0] is None
    assert sample(cores=8, available=3, cpu=74.9) == 2
    assert sample(available=5, cpu=60) == 2
    assert sample(cores=7) == sample(available=2.99) == 1
    assert timing.command_capacity(True, None) == (1, "可用内存低于 3 GiB")
    assert sample(cpu=75) == 1
    assert timing.command_capacity(True, None) == (1, "CPU 使用率达到 75%")

    def unavailable():
        raise OSError("无权限")

    monkeypatch.setattr(timing.psutil, "cpu_count", unavailable)
    monkeypatch.setattr(timing, "_sample_expiry", 0)
    assert timing.command_capacity(True, None) == (1, "资源采样不可用")


def test_ci_rss_counts_only_readable_unique_descendants(monkeypatch):
    """重叠分支去重，短命、无权限进程不影响其他进程的读数。"""

    from types import SimpleNamespace
    from teamwork_review_agents import ci_performance as timing

    class Process:
        def __init__(self, pid):
            if pid == 5:
                raise timing.psutil.NoSuchProcess(pid)
            self.pid = pid

        def children(self, *, recursive):
            assert recursive
            return [Process(3), Process(4)]

        def memory_info(self):
            if self.pid == 4:
                raise timing.psutil.AccessDenied(self.pid)
            return SimpleNamespace(rss=self.pid * 1024)

    monkeypatch.setattr(timing.psutil, "Process", Process)
    assert timing._process_tree_rss((1, 2, 5)) == (1 + 2 + 3) * 1024
    assert timing._process_tree_rss((5,)) == 0


@pytest.mark.parametrize("prepare_peak", [100, 400])
async def test_ci_peak_spans_phases_and_parallel_branches(tmp_path, monkeypatch, prepare_peak):
    """并行时只加同一时点的读数，准备阶段的高峰也可成为本次最终峰值。"""

    from teamwork_review_agents import ci_performance as timing

    config = configuration(
        tmp_path, parallel_enabled=True,
        prepare_steps=[{"name": "准备", "command": [sys.executable, "-c", "import time; time.sleep(0.2)"]}],
        steps=[{"name": name, "depends_on": [], "command": [
            sys.executable, "-c", "import time; time.sleep(0.35)"]} for name in ("甲", "乙")],
    )
    config.runtime.ci_shared_host = False
    prepared = False
    samples = []

    async def record(update):
        """以准备完成事件划分采样阶段。"""

        nonlocal prepared
        if update.step_index == 0 and update.status == "success":
            prepared = True

    def sample(roots):
        samples.append((prepared, len(roots)))
        return 150 * len(roots) if prepared else prepare_peak

    monkeypatch.setattr(timing, "_process_tree_rss", sample)
    stats = {}
    published = []
    result = await run_ci_pipeline(
        config, config.repositories[0], cwd=tmp_path, environment=build_preflight_environment(),
        on_step_update=record, on_output=AsyncMock(), performance=stats, secrets=(), publish_peak=published.append,
    )
    assert result.status == "success"
    assert (False, 1) in samples and (True, 2) in samples
    assert stats["peak_rss_bytes"] == max(prepare_peak, 300)
    assert published[0] == prepare_peak


async def test_ci_peak_includes_real_child_and_survives_failure(tmp_path, monkeypatch):
    """用真实父子进程验证采样范围，命令失败后仍保留最大一次合计。"""

    from teamwork_review_agents import ci_performance as timing

    # 操作系统可以随时压缩闲置页，记录每轮实际读取的 PID 和 RSS，避免假设固定内存量。
    readings = []
    read_memory = timing.psutil.Process.memory_info
    sample = timing._process_tree_rss

    def observe(process):
        info = read_memory(process)
        readings[-1][process.pid] = info.rss
        return info

    def collect(roots):
        readings.append({})
        return sample(roots)

    monkeypatch.setattr(timing.psutil.Process, "memory_info", observe)
    monkeypatch.setattr(timing, "_process_tree_rss", collect)
    child = "import os,time; print(os.getpid(), flush=True); time.sleep(1.3)"
    config = configuration(tmp_path, steps=[{"name": "测试", "command": [
        sys.executable, "-c", "import os,subprocess,sys; print(os.getpid(), flush=True); "
        f"subprocess.check_call([sys.executable, '-c', {child!r}]); sys.exit(1)",
    ]}])
    stats = {}
    result = await run_ci_pipeline(
        config, config.repositories[0], cwd=tmp_path, environment=build_preflight_environment(),
        on_step_update=AsyncMock(), on_output=AsyncMock(), performance=stats, secrets=(),
    )
    assert result.status == "failure" and result.exit_code == 1
    pids = {int(line) for line in result.output.splitlines() if line.isdecimal()}
    assert len(pids) == 2 and any(set(row) == pids for row in readings)
    assert stats["peak_rss_bytes"] == max(sum(row.values()) for row in readings) > 0


async def test_unavailable_rss_never_fails_ci_or_invents_zero(tmp_path, monkeypatch):
    """采样异常和无有效样本均不能伪造数值或影响成功命令。"""

    from teamwork_review_agents import ci_performance as timing

    def unavailable(roots):
        raise OSError("无法查询进程")

    config = configuration(tmp_path, steps=[{"name": "测试", "command": [
        sys.executable, "-c", "import time; time.sleep(0.15)"]}])
    for sample in (unavailable, lambda roots: 0):
        monkeypatch.setattr(timing, "_process_tree_rss", sample)
        stats = {}
        result = await run_ci_pipeline(
            config, config.repositories[0], cwd=tmp_path, environment=build_preflight_environment(),
            on_step_update=AsyncMock(), on_output=AsyncMock(), performance=stats, secrets=(),
        )
        assert result.status == "success" and "peak_rss_bytes" not in stats


async def test_manual_peak_visible_before_cancellation(tmp_path):
    """超长手动命令只在首次实时峰值落库后取消，运行中和取消后均能读取数值。"""

    config = configuration(tmp_path, steps=[{"name": "等待取消", "command": [
        sys.executable, "-c", "import time; time.sleep(15)"]}])
    store = StateStore(config.database.path)
    store.initialize()
    store.create_manual_preflight_run(run_id="manual", repository_id="demo", config_revision="1")
    stats = {}
    cancel = asyncio.Event()
    task = asyncio.create_task(run_ci_pipeline(
        config, config.repositories[0], cwd=tmp_path, environment=build_preflight_environment(),
        on_step_update=AsyncMock(), on_output=AsyncMock(), performance=stats, secrets=(), unlimited=True,
        publish_peak=lambda peak: store.update_preflight_peak("manual", 1, peak), cancel_check=cancel.is_set,
    ))
    try:
        async with asyncio.timeout(5):
            while not (peak := store.list_preflight_runs()[0]["peak_rss_bytes"]):
                await asyncio.sleep(0.03)
        assert not task.done()
    finally:
        cancel.set()
        result = await task
    assert result.status == "cancelled" and stats["peak_rss_bytes"] >= peak > 0


async def test_shared_admission_for_manual_and_event_commands(tmp_path, monkeypatch):
    """自动与手动使用同一个状态库，忙时不重叠，已启动的命令自然完成。"""

    config = configuration(tmp_path, steps=[{"name": "长检查", "command": [
        sys.executable, "-c", "import time; time.sleep(0.32)"]}])
    monkeypatch.setattr("teamwork_review_agents.preflight.command_capacity", lambda *_: (1, "模拟主机繁忙"))
    store = StateStore(config.database.path)
    store.initialize()

    async def run(key, manual):
        """复用真实的 SQLite 原子名额申请。"""

        store.create_manual_preflight_run(run_id=key, repository_id="demo", config_revision="1")
        store.initialize_preflight_steps(key, [config.repositories[0].preflight.steps[0].model_dump()])

        async def record(update):
            return store.update_preflight_step(
                key, update.step_index, status=update.status, concurrency_limit=update.concurrency_limit,
            )

        stats = {}
        result = await run_ci_pipeline(
            config, config.repositories[0], cwd=tmp_path, environment=build_preflight_environment(),
            on_step_update=record, on_output=AsyncMock(), performance=stats, secrets=(), unlimited=manual,
        )
        assert result.status == "success" and stats["command_limit"] == 1
        return store.get_preflight_run(key)["steps"][0], stats

    first, second = sorted(await asyncio.gather(run("a", True), run("b", False)), key=lambda r: r[0]["started_at"])
    assert second[0]["started_at"] >= first[0]["finished_at"]
    assert second[1]["queue_seconds"] >= 0.3 and "queue_seconds" not in first[1]
    assert first[1]["queue_only_seconds"] == 0
    assert second[1]["queue_only_seconds"] == second[1]["queue_seconds"]


def test_queue_clock_accounts_only_for_idle_intervals(monkeypatch):
    """并行等待按时间并集扣除，执行和等待重叠的部分仍然消耗总预算。"""

    from teamwork_review_agents import ci_performance as timing

    now = 0
    monkeypatch.setattr(timing.time, "monotonic", lambda: now)
    clock = timing.CIExecutionClock(10)
    clock.update(0, "waiting")
    now = 2
    clock.update(1, "waiting")
    now = 15
    assert clock.remaining() == 10
    clock.update(0, "running")
    now = 19
    clock.update(0, "finished")
    now = 24
    assert clock.remaining() == 6
    clock.finish_phase()
    stats = {}
    clock.record_wait(stats)
    # 两条命令分别等了 15 和 22 秒，本次 CI 只有前 15 和后 5 秒完全空闲。
    assert stats == {"queue_only_seconds": 20, "queue_seconds": 37}
    now = 30
    assert clock.remaining() == 0


async def test_prepare_and_check_share_budget_across_queues(tmp_path):
    """两个阶段各等待三轮后，正式检查只拿到扣除准备执行时间的剩余预算。"""

    config = configuration(
        tmp_path, timeout_seconds=1, parallel_enabled=True,
        prepare_steps=[{"name": "准备", "command": [sys.executable, "-c", "import time; time.sleep(0.3)"]}],
    )
    config.runtime.ci_shared_host = False
    attempts = [0, 0]
    admitted = []

    async def admit(update):
        """按本次运行的全局步骤编号模拟两次排队。"""

        if update.status == "running":
            attempts[update.step_index] += 1
            if attempts[update.step_index] <= 3:
                return False
            admitted.append(update.timeout_seconds)

    stats = {}
    transitions = []
    async with asyncio.timeout(5):
        result = await run_ci_pipeline(
            config, config.repositories[0], cwd=tmp_path, environment=build_preflight_environment(),
            on_step_update=admit, on_output=AsyncMock(), performance=stats, secrets=(),
            publish_queue=lambda seconds, start: transitions.append((seconds, start)),
        )
    # 两阶段各只发布一次进入和退出，重复申请不写入，上一段等待只计一次。
    assert [start is not None for _, start in transitions] == [True, False, True, False]
    assert transitions[0][0] == 0
    assert 0 < transitions[1][0] == transitions[2][0] < transitions[3][0] == stats["queue_only_seconds"]
    assert result.status == "success" and attempts == [4, 4]
    assert 0 < admitted[1] <= admitted[0] - 0.3
    assert stats["queue_seconds"] == stats["queue_only_seconds"] >= 1.2
    assert 0.3 <= stats["prepare_seconds"] + stats["check_seconds"] < 1


def test_bounded_script_stage_parser(monkeypatch):
    """分块、彩色标题和超长日志不会污染其他阶段，也不识别 pytest 的慢用例汇总标题。"""

    from teamwork_review_agents import ci_performance as timing

    now = 0
    monkeypatch.setattr(timing.time, "monotonic", lambda: now)
    results = []
    tracker = timing.ScriptStages("单脚本", results)
    tracker.feed("\x1b[32m[G1.")
    tracker.feed("1] 安装\x1b[0m\r\n" + "a" * 20000)
    tracker.feed("[G1.2] 假标题\n================ slowest 20 durations ================\n")
    now = 7
    tracker.feed("===== 准备：测试 =====\n")
    now = 10
    tracker.finish()
    assert [(s["name"], s["seconds"]) for s in results] == [("[G1.1] 安装", 7), ("准备：测试", 3)]
    tracker.feed("::group::任意标题\n::endgroup::\n" * 500)
    tracker.finish()
    assert len(results) == 100 and all("seconds" in stage for stage in results)


async def test_parallel_stage_timing_after_redaction(tmp_path):
    """各并行进程在添加步骤前缀前计时，限制标题长度且不展示敏感值。"""

    config = configuration(
        tmp_path, parallel_enabled=True,
        steps=[{"name": name, "depends_on": [], "command": [sys.executable, "-c",
                "print('[TRA:stage] fake-secret 检查',flush=True); import time; time.sleep(0.4)"]}
               for name in ("甲", "乙")],
    )
    stats = {}
    result = await run_ci_pipeline(
        config, config.repositories[0], cwd=tmp_path, environment=build_preflight_environment(),
        on_step_update=AsyncMock(), on_output=AsyncMock(), performance=stats, secrets=("fake-secret",),
    )
    assert result.status == "success" and "fake-secret" not in str(stats) + result.output
    assert {r["step"] for r in stats["script_stages"]} == {"甲", "乙"}
    assert all(r["seconds"] > 0 and r["name"] == "******** 检查" for r in stats["script_stages"])


async def test_runtime_under_venv_needs_prepared_parent(tmp_path):
    """恢复子目录不能提前创建无效的 .venv，已有虚拟环境则可安全复用。"""

    config = configuration(
        tmp_path, runtime_cache_paths=[".venv/ci-node"],
        steps=[{"name": "自检", "command": [sys.executable, "-c",
            "from pathlib import Path; v=Path('.venv'); assert not v.exists() or (v/'pyvenv.cfg').is_file(); "
            "p=v/'ci-node'; print('cached' if p.exists() else 'install'); p.mkdir(parents=True, exist_ok=True)"]}],
    )
    for index, expected in enumerate(("fallback", "miss", "hit")):
        cwd = tmp_path / str(index)
        cwd.mkdir()
        (cwd / "requirements.txt").touch()
        if index:
            (cwd / ".venv").mkdir()
            (cwd / ".venv/pyvenv.cfg").touch()
        stats = {}
        result = await run_ci_pipeline(
            config, config.repositories[0], cwd=cwd, environment=build_preflight_environment(),
            on_step_update=AsyncMock(), on_output=AsyncMock(), performance=stats, secrets=(),
        )
        assert result.status == "success" and stats["runtime_cache"] == expected
        assert ("cached" in result.output) == (expected == "hit")


async def test_capacity_rechecked_when_host_recovers(tmp_path, monkeypatch):
    """排队中重新评估资源，空闲后无需等现有命令结束即可使用第二个名额。"""

    config = configuration(tmp_path)
    limits = iter([(1, "繁忙"), (2, "空闲")])
    monkeypatch.setattr("teamwork_review_agents.preflight.command_capacity", lambda *_: next(limits))
    attempts = []

    async def admit(update):
        """模拟已经有一条命令占用名额。"""

        if update.status == "running":
            attempts.append(update.concurrency_limit)
            return update.concurrency_limit > 1

    stats = {}
    logs = AsyncMock()
    result = await run_ci_pipeline(
        config, config.repositories[0], cwd=tmp_path, environment=build_preflight_environment(),
        on_step_update=admit, on_output=logs, performance=stats, secrets=(),
    )
    assert result.status == "success" and attempts == [1, 2]
    assert stats["command_limit"] == 2 and stats["queue_seconds"] > 0
    assert str(logs.await_args_list).count("等待全局名额") == 1


@pytest.mark.parametrize("name", [
    "", "..", "feat/**", "release/*/**", "a/?", "[a]", "refs/heads/*", "-x", "dev:", "a//b", "HEAD", "dev.lock",
])
def test_trusted_branch_config_rejects_unsafe_patterns(name):
    """单层星号以外的 Git 表达式不能作为预热规则。"""

    with pytest.raises(ValueError, match="可信预热"):
        PreflightConfig(trusted_warmup_branches=[name])


@pytest.mark.parametrize("rules", [["release/v1", "release/v2"], ["release/*"]])
async def test_trusted_branch_cache_scope_and_failure(tmp_path, rules):
    """只有可信分支可写入对应公共键。不同目标、不同输入以及未授权请求仍保持隔离。"""

    config = configuration(
        tmp_path, trusted_warmup_branches=rules, runtime_cache_paths=["tools"],
        steps=[{"name": "检查", "command": [sys.executable, "-c",
            "from pathlib import Path; p=Path('tools'); print('hit' if p.exists() else 'cold'); "
            "p.mkdir(exist_ok=True); (p/'file').write_text('ok'); assert not Path('bad').exists()"]}],
    )
    repo = config.repositories[0]

    async def run(name, target, number=None, *, lock="v1", fail=False):
        """模拟干净检出并保留每次正式检查的输出。"""

        cwd = tmp_path / name
        cwd.mkdir()
        (cwd / "requirements.txt").write_text(lock)
        if fail:
            (cwd / "bad").touch()
        stats = {}
        outcome = await run_ci_pipeline(
            config, repo, cwd=cwd, environment=build_preflight_environment(), on_step_update=AsyncMock(),
            on_output=AsyncMock(), performance=stats, secrets=(), target_branch=target,
            scope=(number, "owner/demo") if number else None,
        )
        assert outcome.status == ("failure" if fail else "success")
        assert ("hit" if stats["runtime_cache"] == "hit" else "cold") in outcome.output
        return stats["runtime_cache_reason"]

    await run("failed", "release/v1", fail=True)
    assert "命中" not in await run("first", "release/v1", 1)
    assert "命中" not in await run("other", "release/v1", 2)
    assert "命中" not in await run("warm", "release/v1")
    assert await run("hit", "release/v1", 3) == "命中可信目标分支预热"
    assert "命中" not in await run("different", "release/v2", 4)
    assert "命中" not in await run("changed", "release/v1", 5, lock="v2")
    repo.preflight.trusted_warmup_branches.clear()
    assert "命中" not in await run("removed", "release/v1", 6)


@pytest.mark.parametrize("wildcard", [False, True])
async def test_trusted_warmup_idle_and_dependency_changes(tmp_path, monkeypatch, snapshot_factory, wildcard):
    """真实 Git 远端只在空闲且缺少归档时执行，输入更新才重建，删分支不能回退旧引用。"""

    import subprocess
    from types import SimpleNamespace
    from teamwork_review_agents.preflight_manager import ManualPreflightManager
    from teamwork_review_agents.workspace import WorkspaceError, prepare_trusted_branch_workspace

    branch = "release/stable"
    origin = tmp_path / "origin"
    origin.mkdir()

    def git(*args):
        """只使用临时仓库，不访问外部远端。"""

        return subprocess.check_output(
            ["git", "-C", str(origin), "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", *args], text=True,
        ).strip()

    git("init", "-q", "-b", "main")
    lock = origin / "requirements.txt"
    lock.write_text("main")
    git("add", ".")
    git("commit", "-qm", "默认分支")
    git("checkout", "-qb", branch)
    lock.write_text("release")
    git("commit", "-qam", "可信分支")
    config = configuration(
        tmp_path, trusted_warmup_branches=["release/*"] if wildcard else [branch, "release/*"],
        runtime_cache_paths=["tools"],
        prepare_steps=[{"name": "准备", "command": [sys.executable, "-c", "print('ready')"]}],
        steps=[{"name": "验证", "command": [sys.executable, "-c",
            "from pathlib import Path; assert Path('requirements.txt').read_text().startswith('release'); "
            "Path('tools').mkdir(); Path('tools/node').write_text('ok')"]}],
    )
    repo = config.repositories[0]
    repo.clone_url = str(origin)
    store = StateStore(config.database.path)
    store.initialize()
    manager = ManualPreflightManager(SimpleNamespace(config=config, store=store))
    remote = AsyncMock(return_value=True)
    monkeypatch.setattr("teamwork_review_agents.preflight_manager._has_open_target", remote)
    if wildcard:
        store.save_snapshot_and_events(snapshot_factory(provider=repo.provider, target_branch=branch), [])

    async def tick():
        """模拟下一轮探测，同步等到后台任务和清理均完成。"""

        manager._next_probe.clear()
        await manager.warm_if_idle()
        await asyncio.gather(*list(manager._tasks.values()))
        return store.list_preflight_runs()

    store.create_manual_preflight_run(run_id="busy", repository_id="another", config_revision="v1")
    assert len(await tick()) == 1 and not repo.workspace.exists()
    from teamwork_review_agents.models import PreflightResult
    store.finish_preflight_run(PreflightResult(run_id="busy", repository_id="another", head_sha="", status="success"))
    if wildcard:
        # 平台比扫描先得知关闭时连检出都跳过，检出期间才关闭也不能启动检查。
        remote.side_effect = [False, True, False]
        assert len(await tick()) == 1 and not repo.workspace.exists()
        assert len(await tick()) == 1 and repo.workspace.exists()
        remote.side_effect = None
    runs = await tick()
    if not wildcard:
        remote.assert_not_awaited()
    assert len(runs) == 2
    assert runs[0]["trigger_source"] == "warmup" and runs[0]["branch"] == branch
    assert runs[0]["status"] == "success" and runs[0]["head_sha"] == git("rev-parse", "HEAD")
    assert runs[0]["number"] is None and not runs[0]["status_published"]
    with monkeypatch.context() as probe:
        probe.setattr("teamwork_review_agents.preflight_manager.temporary_branch_worktree",
                      lambda *args, **kwargs: pytest.fail("相同提交已预热，无须重复检出"))
        assert len(await tick()) == 2
    lock.write_text("release2")
    git("commit", "-qam", "更新依赖")
    assert len(await tick()) == 3

    # 预热正式执行后沿用管理页取消接口。取消只影响本次独立运行。
    lock.write_text("release3")
    git("commit", "-qam", "触发可取消预热")
    waiting = asyncio.Event()

    async def wait_for_cancel(*args, cancel_check, **kwargs):
        """用可控的等待阶段验证取消能传递到执行器。"""

        waiting.set()
        while not cancel_check():
            await asyncio.sleep(0.01)
        return StepExecutionOutcome("cancelled")

    monkeypatch.setattr("teamwork_review_agents.preflight_manager.run_ci_pipeline", wait_for_cancel)
    manager._next_probe.clear()
    await manager.warm_if_idle()
    await asyncio.wait_for(waiting.wait(), 10)
    run_id = store.list_preflight_runs()[0]["run_id"]
    assert await manager.cancel(run_id)
    await asyncio.gather(*list(manager._tasks.values()))
    assert store.get_preflight_run(run_id)["status"] == "cancelled"
    git("checkout", "-q", "main")
    git("branch", "-D", branch)
    with pytest.raises(WorkspaceError):
        prepare_trusted_branch_workspace(config.providers[repo.provider], repo, branch)
    await manager.close()


def test_warmup_matches_exact_segments_only():
    """按分支段匹配，大小写、斜杠和字面量点都具有确定含义。"""

    ci = PreflightConfig(trusted_warmup_branches=["main", "feat/agent-1.0.*", "release/*"])
    for name in ("main", "feat/agent-1.0.12", "feat/agent-1.0.13", "release/stable"):
        assert ci.trusts_warmup_branch(name)
    for name in (None, "Main", "feat/agent-1x0x1", "feat/agent-1.1.1", "feat/agent-1.0.12/other",
                 "release/*", "release/HEAD:tmp", "release/../dev", "release/.private", "refs/heads/main"):
        assert not ci.trusts_warmup_branch(name)


async def test_warmup_expands_only_current_open_targets(tmp_path, snapshot_factory, monkeypatch):
    """同仓库同平台的开放目标去重，最后一个请求改投或合并后清除内存提示。"""

    from types import SimpleNamespace
    from teamwork_review_agents.preflight_manager import ManualPreflightManager

    config = configuration(tmp_path, trusted_warmup_branches=["feat/agent-*", "feat/agent-1.0.*"],
                           runtime_cache_paths=["tools"])
    repo = config.repositories[0]
    store = StateStore(config.database.path)
    store.initialize()
    manager = ManualPreflightManager(SimpleNamespace(config=config, store=store))
    old, new = "feat/agent-1.0.12", "feat/agent-1.0.13"
    launched = []

    def save(number, target, state="opened", **kwargs):
        """只写快照，避免事件执行干扰空闲调度。"""

        data = dict(provider=repo.provider, number=number, target_branch=target, state=state)
        store.save_snapshot_and_events(snapshot_factory(**(data | kwargs)), [])

    save(1, "main", source_branch=old)
    save(2, old, "closed")
    save(3, old, "merged")
    save(4, old, repository_id="other")
    save(5, old, provider="another-provider")
    save(6, "feat/agent-1.0.13/nested")
    monkeypatch.setattr(manager, "_launch", lambda *args: launched.append(args[-1]))
    await manager.warm_if_idle()
    assert not launched

    save(7, old)
    save(8, old)
    assert manager._warmup_targets([repo]) == [(repo, old)]
    await manager.warm_if_idle()
    assert launched == [old]
    manager._next_probe[repo.id, old] = float("inf")
    save(7, new)
    await manager.warm_if_idle()
    assert launched == [old, new]
    assert (repo.id, old) in manager._next_probe
    save(8, old, "closed")
    save(7, new, "merged")
    await manager.warm_if_idle()
    assert launched == [old, new] and not manager._next_probe
    # 远端确认后、本次领取前落库的关闭结果也能阻止预热。
    assert store.create_manual_preflight_run(
        run_id="stale", repository_id=repo.id, config_revision=config.revision,
        warmup_branch=new, require_open_provider=repo.provider,
    ) is None
    assert not store.list_preflight_runs()


@pytest.mark.parametrize("kind", ["github", "gitlab"])
async def test_live_target_filter_checks_platform_response(tmp_path, monkeypatch, kind):
    """按受监控项目和实际分支过滤开放请求，拒绝仅源分支匹配、关闭或无效的响应。"""

    from teamwork_review_agents import preflight_manager

    config = configuration(tmp_path)
    repo = config.repositories[0]
    config.providers[repo.provider].kind = kind
    remote = AsyncMock()
    remote.__aenter__.return_value = remote
    monkeypatch.setattr(preflight_manager, "create_provider", lambda *args, **kwargs: remote)
    branch = "feat/agent-1.0.13"
    if kind == "github":
        path = "repos/owner/demo/pulls"
        params = {"base": branch, "state": "open", "per_page": 1}
        opened = {"state": "open", "base": {"ref": branch}}
        wrong = {"state": "open", "head": {"ref": branch}, "base": {"ref": "main"}}
    else:
        path = "projects/owner%2Fdemo/merge_requests"
        params = {"target_branch": branch, "state": "opened", "scope": "all", "per_page": 1}
        opened = {"state": "opened", "target_branch": branch}
        wrong = {"state": "opened", "source_branch": branch, "target_branch": "main"}
    remote.get_json.return_value = [opened]
    assert await preflight_manager._has_open_target(config, repo, branch, "test")
    remote.get_json.assert_awaited_once_with(path, params=params)
    for bad in (None, [], {}, [None], [wrong], [{**opened, "state": "closed"}]):
        remote.get_json.return_value = bad
        assert not await preflight_manager._has_open_target(config, repo, branch, "test")
