"""验证 CI 提速路径不跳过检查、不跨请求复用未受信的准备产物。"""

import asyncio
import sys
from contextlib import contextmanager
from unittest.mock import AsyncMock

import pytest

from teamwork_review_agents.config import PreflightConfig, parse_config_data
from teamwork_review_agents.environment import SecretRedactor, resolve_repository_process_environment
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.preflight import (
    PreflightExecutor, _read_bounded_stream, build_preflight_environment, preflight_idempotency_key, run_ci_pipeline,
)
from teamwork_review_agents.preflight_cache import repository_cache_root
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
    assert len(list(root.iterdir())) == 3
    for archive in root.glob("*/artifacts.tar"):
        archive.write_bytes(b"broken")
    await run(8, None, lock="2", script="v2", expected="fallback")
    await run(9, None, lock="2", script="v2", expected="hit")
    monkeypatch.setenv("HOST_TEST_KEY", "other-secret")
    await run(10, None, lock="2", script="v2")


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


@pytest.mark.parametrize("enabled", [True, False])
async def test_new_head_stops_only_opted_in_ci(tmp_path, monkeypatch, snapshot_factory, enabled):
    """通过真实状态库推进代次。取消不能发布失败报告，也不能复用旧代次。"""

    config = configuration(tmp_path, cancel_superseded=enabled, steps=[{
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
    store.save_snapshot_and_events(snapshot.model_copy(update={"head_sha": "b" * 40}), [])
    result = await asyncio.wait_for(task, 5)
    assert result.status == ("superseded" if enabled else "success")
    detail = store.get_preflight_run(result.run_id)
    assert detail["performance"]["check_seconds"] > 0
    assert detail["steps"][0]["status"] == ("cancelled" if enabled else "success")
    assert statuses.await_args.kwargs["state"] == ("cancelled" if enabled else "success")
    if enabled:
        comments.assert_not_awaited()
        replay = event.model_copy(update={"source_generation": 3})
        assert preflight_idempotency_key(config, replay) != preflight_idempotency_key(config, event)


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
