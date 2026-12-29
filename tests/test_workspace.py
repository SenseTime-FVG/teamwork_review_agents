"""本地 Git 工作目录自动管理测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

import teamwork_review_agents.workspace as workspace_module
from teamwork_review_agents.config import ProviderConfig, RepositoryConfig
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.git_auth import GitCredentialContext
from teamwork_review_agents.executor import AgentExecutor
from teamwork_review_agents.state import StateStore
from teamwork_review_agents.workspace import (
    _run_git,
    _safe_git_command,
    cleanup_run_worktree,
    ensure_isolated_clone,
    ensure_isolated_worktree,
    prepare_change_request_workspace,
    retained_marker_path,
    run_workspace_kind,
    temporary_change_request_worktree,
    validate_isolated_clone,
    validate_linked_workspace,
    validate_run_workspace,
    publish_isolated_clone,
    workspace_publish_lock_key,
    WorkspaceCancelled,
    WorkspaceError,
    WorkspaceSnapshotSuperseded,
    worktree_ref_head,
)


def run_git(*arguments: str, cwd=None) -> str:
    """运行测试用 Git 命令并返回标准输出。"""

    result = subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.stdout.strip()


def test_publish_isolated_clone_retries_windows_permission_error(
    tmp_path,
    monkeypatch,
) -> None:
    """临时文件占用返回 WinError 5 时应退避后继续发布。"""

    source = tmp_path / "source"
    staged = tmp_path / "staged"
    target = tmp_path / "target"
    source.mkdir()
    staged.mkdir()
    attempts = 0
    original_rename = Path.rename

    def flaky_rename(path: Path, destination: Path) -> Path:
        nonlocal attempts
        if path == staged and attempts == 0:
            attempts += 1
            error = PermissionError("文件暂时被占用")
            error.winerror = 5
            raise error
        attempts += 1
        return original_rename(path, destination)

    monkeypatch.setattr(Path, "rename", flaky_rename)
    monkeypatch.setattr(
        workspace_module,
        "validate_isolated_clone",
        lambda _source, candidate, *, timeout_seconds: candidate,
    )

    result = publish_isolated_clone(
        source,
        staged,
        target,
        timeout_seconds=1,
    )

    assert result == target.resolve()
    assert target.is_dir()
    assert not staged.exists()
    assert attempts == 2


def test_publish_isolated_clone_retries_windows_sharing_violation(
    tmp_path,
    monkeypatch,
) -> None:
    """临时文件占用返回 WinError 32 时也应退避后继续发布。"""

    source = tmp_path / "source"
    staged = tmp_path / "staged"
    target = tmp_path / "target"
    source.mkdir()
    staged.mkdir()
    attempts = 0
    original_rename = Path.rename

    def flaky_rename(path: Path, destination: Path) -> Path:
        nonlocal attempts
        if path == staged and attempts == 0:
            attempts += 1
            error = PermissionError("文件共享冲突")
            error.winerror = 32
            raise error
        attempts += 1
        return original_rename(path, destination)

    monkeypatch.setattr(Path, "rename", flaky_rename)
    monkeypatch.setattr(
        workspace_module,
        "validate_isolated_clone",
        lambda _source, candidate, *, timeout_seconds: candidate,
    )

    assert publish_isolated_clone(source, staged, target, timeout_seconds=1) == (
        target.resolve()
    )
    assert attempts == 2


def test_publish_isolated_clone_does_not_retry_unrelated_os_error(
    tmp_path,
    monkeypatch,
) -> None:
    """非 WinError 5/32 的系统错误不得被吞掉或重复执行。"""

    source = tmp_path / "source"
    staged = tmp_path / "staged"
    target = tmp_path / "target"
    source.mkdir()
    staged.mkdir()
    attempts = 0

    def failing_rename(_path: Path, _destination: Path) -> Path:
        nonlocal attempts
        attempts += 1
        error = PermissionError("其他系统错误")
        error.winerror = 87
        raise error

    monkeypatch.setattr(Path, "rename", failing_rename)

    with pytest.raises(PermissionError, match="其他系统错误"):
        publish_isolated_clone(source, staged, target)

    assert attempts == 1


def test_publish_isolated_clone_reuses_target_created_during_publish(
    tmp_path,
    monkeypatch,
) -> None:
    """发布竞态中目标目录出现且有效时应复用目标，不覆盖它。"""

    source = tmp_path / "source"
    staged = tmp_path / "staged"
    target = tmp_path / "target"
    source.mkdir()
    staged.mkdir()
    target_created = False

    def competing_rename(path: Path, destination: Path) -> Path:
        nonlocal target_created
        destination.mkdir()
        target_created = True
        error = PermissionError("目标已被其他流程创建")
        error.winerror = 5
        raise error

    monkeypatch.setattr(Path, "rename", competing_rename)
    monkeypatch.setattr(
        workspace_module,
        "validate_isolated_clone",
        lambda _source, candidate, *, timeout_seconds: candidate,
    )

    result = publish_isolated_clone(source, staged, target)

    assert target_created
    assert result == target.resolve()
    assert target.is_dir()
    assert staged.is_dir()


def test_publish_isolated_clone_does_not_replace_invalid_target(
    tmp_path,
    monkeypatch,
) -> None:
    """已有目标校验失败时应保留目标并立即报错。"""

    source = tmp_path / "source"
    staged = tmp_path / "staged"
    target = tmp_path / "target"
    source.mkdir()
    staged.mkdir()
    target.mkdir()
    marker = target / "保留现场.txt"
    marker.write_text("保留", encoding="utf-8")

    def invalid_target(*_args, **_kwargs):
        raise WorkspaceError("目标不是有效 clone")

    monkeypatch.setattr(workspace_module, "validate_isolated_clone", invalid_target)

    with pytest.raises(WorkspaceError, match="目标不是有效 clone"):
        publish_isolated_clone(source, staged, target)

    assert marker.read_text(encoding="utf-8") == "保留"
    assert staged.is_dir()


def test_workspace_publish_lock_key_uses_absolute_target(tmp_path) -> None:
    """发布锁键应稳定绑定到目标目录绝对路径。"""

    target = tmp_path / "worktree"

    assert workspace_publish_lock_key(target) == (
        f"workspace_publish:{target.resolve()}"
    )


def test_git_command_display_removes_url_credentials_and_query() -> None:
    """Git 详情命令不得暴露 URL 用户信息或查询参数。"""

    command = _safe_git_command(
        [
            "clone",
            "https://user:secret@example.com/owner/demo.git?token=hidden",
            "/tmp/demo",
        ]
    )
    assert command == "git clone https://example.com/owner/demo.git /tmp/demo"
    assert "secret" not in command
    assert "hidden" not in command


def test_git_credential_context_authenticates_without_exposing_token(
    tmp_path,
    monkeypatch,
) -> None:
    """原生 Git 子进程应能调用临时 askpass，命令参数和 helper 不保存 Token。"""

    fake_git = tmp_path / "fake-git"
    fake_git.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$GIT_ASKPASS\"\n"
        "printf '%s\\n' \"$TEAMWORK_GIT_TOKEN\"\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setattr(
        "teamwork_review_agents.workspace.shutil.which",
        lambda _: str(fake_git),
    )

    with GitCredentialContext("provider-secret", provider_kind="github") as context:
        result = _run_git(["fetch", "origin"])
        assert result.stdout.splitlines()[1] == "provider-secret"
        helper = Path(context.environment["GIT_ASKPASS"])
        assert helper.exists()

    assert not helper.exists()


@pytest.mark.skipif(
    os.name == "nt",
    reason="该用例使用 POSIX shell 构造 Git 子进程，Windows 由跨平台进程树测试覆盖",
)
def test_git_cancel_terminates_process_group_and_reports_safe_progress(
    tmp_path,
    monkeypatch,
) -> None:
    """准备阶段取消应终止 Git 及其子进程，并只报告脱敏阶段信息。"""

    fake_git = tmp_path / "fake-git"
    child_pid_path = tmp_path / "child.pid"
    fake_git.write_text(
        "#!/bin/sh\n"
        "sleep 30 &\n"
        "child=$!\n"
        "printf '%s' \"$child\" > \"$1\"\n"
        "wait \"$child\"\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setattr(
        "teamwork_review_agents.workspace.shutil.which",
        lambda _: str(fake_git),
    )
    progress = []

    with pytest.raises(WorkspaceCancelled):
        _run_git(
            [str(child_pid_path)],
            timeout_seconds=5,
            operation="测试 Git 操作",
            cancel_check=child_pid_path.exists,
            progress_callback=progress.append,
        )

    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    for _ in range(50):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("Git 子进程在取消后仍然存活")
    assert progress[0].operation == "测试 Git 操作"
    assert progress[0].state == "started"
    assert progress[0].elapsed_seconds == 0
    assert progress[0].command.startswith("git ")
    assert progress[-1].state == "cancelled"
    assert progress[-1].error == "Git 操作已由管理员取消"


@pytest.mark.skipif(
    os.name == "nt",
    reason="该用例使用 POSIX shell 构造 Git 子进程，Windows 由跨平台进程树测试覆盖",
)
def test_git_timeout_terminates_process_group(tmp_path, monkeypatch) -> None:
    """Git 超时应结束整个进程组，而不是只结束直接 git 进程。"""

    fake_git = tmp_path / "fake-git"
    child_pid_path = tmp_path / "timeout-child.pid"
    fake_git.write_text(
        "#!/bin/sh\n"
        "sleep 30 &\n"
        "child=$!\n"
        "printf '%s' \"$child\" > \"$1\"\n"
        "wait \"$child\"\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setattr(
        "teamwork_review_agents.workspace.shutil.which",
        lambda _: str(fake_git),
    )

    with pytest.raises(WorkspaceError, match="超过 1 秒"):
        _run_git([str(child_pid_path)], timeout_seconds=1)

    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    for _ in range(50):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("Git 子进程在超时后仍然存活")


def test_workspace_is_cloned_and_change_request_ref_is_fetched(
    tmp_path,
    snapshot_factory,
) -> None:
    """缺失工作目录应自动克隆，并准备稳定的 PR 引用。"""

    origin = tmp_path / "origin.git"
    source = tmp_path / "source"
    workspace = tmp_path / "managed" / "demo"
    run_git("init", "--bare", str(origin))
    source.mkdir()
    run_git("init", "--initial-branch=main", cwd=source)
    run_git("config", "user.name", "Test User", cwd=source)
    run_git("config", "user.email", "test@example.com", cwd=source)
    (source / "README.md").write_text("测试仓库\n", encoding="utf-8")
    run_git("add", "README.md", cwd=source)
    run_git("commit", "-m", "初始化", cwd=source)
    head_sha = run_git("rev-parse", "HEAD", cwd=source)
    run_git("remote", "add", "origin", str(origin), cwd=source)
    run_git("push", "origin", "main", cwd=source)
    run_git("--git-dir", str(origin), "symbolic-ref", "HEAD", "refs/heads/main")
    run_git("push", "origin", "HEAD:refs/pull/7/head", cwd=source)

    provider = ProviderConfig(
        kind="github",
        base_url="https://api.github.com",
        token_env="GITHUB_TOKEN",
    )
    repository = RepositoryConfig(
        id="demo",
        provider="github-main",
        project="owner/demo",
        clone_url=str(origin),
        workspace=workspace,
    )
    snapshot = snapshot_factory(
        provider="github-main",
        repository_id="demo",
        number=7,
        head_sha=head_sha,
    )

    change_ref = prepare_change_request_workspace(provider, repository, snapshot)

    assert change_ref == "refs/teamwork/change-requests/7/head"
    assert (workspace / ".git").exists()
    assert run_git("rev-parse", change_ref, cwd=workspace) == head_sha
    assert worktree_ref_head(workspace, "refs/remotes/origin/main") == head_sha
    with pytest.raises(WorkspaceError, match="无法读取目标分支引用"):
        worktree_ref_head(workspace, "refs/remotes/origin/missing")

    (workspace / "parent-only.txt").write_text("父工作区未提交文件\n", encoding="utf-8")
    isolated = ensure_isolated_worktree(
        workspace,
        tmp_path / "data" / "worktrees" / "child",
        change_ref,
    )
    assert isolated != workspace.resolve()
    assert run_git("rev-parse", "HEAD", cwd=isolated) == head_sha
    assert not (isolated / "parent-only.txt").exists()
    assert validate_linked_workspace(workspace, workspace) == workspace.resolve()
    assert ensure_isolated_worktree(workspace, isolated, change_ref) == isolated

    cleanup = cleanup_run_worktree(
        workspace,
        isolated,
        run_status="completed",
        starting_head=head_sha,
        retention_days=7,
    )
    assert cleanup.status == "removed", cleanup.reason
    assert not isolated.exists()

    cloned = ensure_isolated_clone(
        workspace,
        tmp_path / "data" / "worktrees" / "writable-clone",
        change_ref,
        change_ref=change_ref,
    )
    assert run_workspace_kind(cloned) == "clone"
    assert (cloned / ".git").is_dir()
    assert not (cloned / ".git/objects/info/alternates").exists()
    assert validate_isolated_clone(workspace, cloned) == cloned
    assert validate_run_workspace(workspace, cloned) == cloned
    assert run_git("rev-parse", "HEAD", cwd=cloned) == head_sha
    assert run_git("rev-parse", change_ref, cwd=cloned) == head_sha
    assert worktree_ref_head(cloned, "refs/remotes/origin/main") == head_sha
    assert run_git("remote", "get-url", "origin", cwd=cloned) == str(origin)
    run_git("config", "user.name", "Clone User", cwd=cloned)
    run_git("config", "user.email", "clone@example.com", cwd=cloned)
    run_git("switch", "-c", "agent-output", cwd=cloned)
    (cloned / "agent-output.txt").write_text("独立提交\n", encoding="utf-8")
    run_git("add", "agent-output.txt", cwd=cloned)
    run_git("commit", "-m", "增加独立提交", cwd=cloned)
    run_git("push", "origin", "HEAD:refs/heads/agent-output", cwd=cloned)
    assert run_git("branch", "--show-current", cwd=workspace) == "main"
    assert not (workspace / "agent-output.txt").exists()
    cleanup = cleanup_run_worktree(
        workspace,
        cloned,
        run_status="completed",
        starting_head=head_sha,
        retention_days=7,
    )
    assert cleanup.status == "removed", cleanup.reason
    assert not cloned.exists()

    retained_clone = ensure_isolated_clone(
        workspace,
        tmp_path / "data" / "worktrees" / "retained-clone",
        change_ref,
        change_ref=change_ref,
    )
    (retained_clone / "待清理.txt").write_text("未提交内容随终态删除\n", encoding="utf-8")
    cleanup = cleanup_run_worktree(
        workspace,
        retained_clone,
        run_status="completed",
        starting_head=head_sha,
        retention_days=7,
    )
    assert cleanup.status == "removed"
    assert not retained_clone.exists()

    retained = ensure_isolated_worktree(
        workspace,
        tmp_path / "data" / "worktrees" / "retained",
        change_ref,
    )
    (retained / "未提交.txt").write_text("终态清理\n", encoding="utf-8")
    cleanup = cleanup_run_worktree(
        workspace,
        retained,
        run_status="completed",
        starting_head=head_sha,
        retention_days=7,
    )
    assert cleanup.status == "removed"
    assert not retained.exists()
    assert not retained_marker_path(retained).exists()


@pytest.mark.parametrize("python_mode", ["disabled", "ready"])
async def test_root_agent_runs_in_its_own_temporary_worktree(
    tmp_path,
    snapshot_factory,
    configured_app_factory,
    monkeypatch,
    python_mode,
) -> None:
    """根 Agent 不应直接在基础仓库运行，干净结束后应删除临时目录。"""

    origin = tmp_path / "agent-origin.git"
    source = tmp_path / "agent-source"
    run_git("init", "--bare", str(origin))
    source.mkdir()
    run_git("init", "--initial-branch=main", cwd=source)
    run_git("config", "user.name", "Test User", cwd=source)
    run_git("config", "user.email", "test@example.com", cwd=source)
    (source / "README.md").write_text("Agent 测试\n", encoding="utf-8")
    run_git("add", "README.md", cwd=source)
    run_git("commit", "-m", "初始化 Agent 测试", cwd=source)
    target_head_sha = run_git("rev-parse", "HEAD", cwd=source)
    run_git("remote", "add", "origin", str(origin), cwd=source)
    run_git("push", "origin", "main", cwd=source)
    run_git("--git-dir", str(origin), "symbolic-ref", "HEAD", "refs/heads/main")
    (source / "feature.txt").write_text("PR 变更\n", encoding="utf-8")
    run_git("add", "feature.txt", cwd=source)
    run_git("commit", "-m", "增加 PR 变更", cwd=source)
    head_sha = run_git("rev-parse", "HEAD", cwd=source)
    run_git("push", "origin", "HEAD:refs/pull/7/head", cwd=source)

    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        f"""#!{sys.executable}
import json
import os
import sys
prompt = sys.stdin.read()
message = json.dumps({{"venv": os.environ.get("VIRTUAL_ENV"), "python": os.environ.get("TEAMWORK_WORKSPACE_PYTHON"), "prompt": prompt}}, ensure_ascii=False)
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": message}}}}, ensure_ascii=False), flush=True)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    config = configured_app_factory()
    config.runtime.codex_binary = str(fake_codex)
    config.runtime.codex.execution_mode = "cli"
    config.runtime.managed_sandbox.enabled = False
    repository = config.repositories[0]
    repository.clone_url = str(origin)
    repository.workspace = tmp_path / "base-repository"
    if python_mode == "ready":
        from teamwork_review_agents.config import (
            AgentWorkspaceConfig,
            AgentWorkspacePrepareStepConfig,
        )

        config.agents["code-reviewer"].sandbox = "danger-full-access"
        repository.agent_workspace = AgentWorkspaceConfig(
            python_venv=".venv",
            python_check_modules=["json"],
            prepare_steps=[
                AgentWorkspacePrepareStepConfig(
                    name="准备测试环境",
                    command=[
                        sys.executable, "-m", "venv", "--copies", "--without-pip", ".venv"
                    ],
                )
            ],
        )
    snapshot = snapshot_factory(
        provider=repository.provider,
        repository_id=repository.id,
        head_sha=head_sha,
    )
    event = detect_events(None, snapshot, emit_initial=True)[0]
    store = StateStore(config.database.path)
    store.initialize()

    result = await AgentExecutor(config, store).execute(
        agent_name="code-reviewer",
        event=event,
        idempotency_key="root-worktree-run",
        rule_name="review",
    )

    assert result is not None
    detail = store.get_run(result.run_id)
    assert detail is not None
    assert detail["workspace_status"] == "removed"
    assert detail["workspace_path"] != str(repository.workspace.resolve())
    assert not Path(detail["workspace_path"]).exists()
    assert f'"head_sha": "{head_sha}"' in detail["prompt"]
    assert f'"target_head_sha": "{target_head_sha}"' in detail["prompt"]
    assert head_sha != target_head_sha
    log_types = {
        item["event_type"]
        for item in store.list_run_logs(result.run_id)
    }
    assert "workspace.git.started" in log_types
    assert "workspace.git.completed" in log_types
    assert "workspace.prepared" in log_types
    git_payloads = [
        json.loads(item["payload"])
        for item in store.list_run_logs(result.run_id)
        if item["event_type"].startswith("workspace.git.")
    ]
    assert all(payload["source"] == "agent" for payload in git_payloads)
    assert all(payload["run_id"] == result.run_id for payload in git_payloads)
    assert all(payload["command_id"] for payload in git_payloads)
    clone_payload = next(
        payload
        for payload in git_payloads
        if payload["operation"] == "克隆基础仓库"
    )
    assert clone_payload["timeout_seconds"] == 1800
    prepared_payload = json.loads(
        next(
            item["payload"]
            for item in store.list_run_logs(result.run_id)
            if item["event_type"] == "workspace.prepared"
        )
    )
    assert prepared_payload["mode"] == "root-worktree"

    if python_mode == "ready":
        from teamwork_review_agents.executor import AgentExecutionError

        payload = json.loads(result.final_message)
        assert payload["venv"] == str(Path(detail["workspace_path"]) / ".venv")
        assert payload["python"].startswith(payload["venv"])
        assert "-m pytest" in payload["prompt"]
        assert "-m pytest" in detail["prompt"]
        # 新运行没有虚拟环境时不能启动 CLI，也不能从头重试确定性环境错误。
        repository.agent_workspace.prepare_steps = []
        with pytest.raises(AgentExecutionError) as raised:
            await AgentExecutor(config, store).execute(
                agent_name="code-reviewer",
                event=event,
                idempotency_key="missing-python-environment",
                rule_name="review",
            )
        assert raised.value.retryable is False
        assert raised.value.error_code == "workspace_python_environment_unavailable"
        with store.connect() as connection:
            failed = connection.execute(
                "SELECT run_id, status FROM agent_runs WHERE idempotency_key = ?",
                ("missing-python-environment",),
            ).fetchone()
        assert failed["status"] == "failed"
        assert not any(
            item["event_type"] == "run.started"
            for item in store.list_run_logs(failed["run_id"])
        )
        return

    config.agents["code-reviewer"].sandbox = "workspace-write"
    config.agents["code-reviewer"].write_scopes = ["workspace"]
    fake_codex.write_text(
        f"""#!{sys.executable}
import json
import sys
from pathlib import Path
sys.stdin.read()
Path("agent-change.txt").write_text("尚未提交\\n", encoding="utf-8")
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "完成但有修改"}}}}, ensure_ascii=False), flush=True)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    retained_result = await AgentExecutor(config, store).execute(
        agent_name="code-reviewer",
        event=event,
        idempotency_key="root-worktree-retained",
        rule_name="review",
    )

    assert retained_result is not None
    retained_detail = store.get_run(retained_result.run_id)
    assert retained_detail is not None
    assert retained_detail["workspace_status"] == "removed"
    retained_workspace = Path(retained_detail["workspace_path"])
    assert not retained_workspace.exists()
    assert "已结束" in retained_detail["workspace_reason"]
    retained_prepared_payload = json.loads(
        next(
            item["payload"]
            for item in store.list_run_logs(retained_result.run_id)
            if item["event_type"] == "workspace.prepared"
        )
    )
    assert retained_prepared_payload["mode"] == "root-clone"

    # 继承测试使用仍在运行的父目录，不能继续使用已结束且已清理的运行。
    parent_reservation = store.begin_agent_run(
        proposed_run_id=str(uuid.uuid4()), root_run_id=None, parent_run_id=None,
        idempotency_key="active-parent", event_id=event.id, rule_name="review",
        agent_name="code-reviewer", resource_key=event.resource_key, prompt="",
        environment={}, config_revision=config.revision, max_attempts=1,
        repository_id=repository.id,
    )
    assert parent_reservation is not None
    parent_executor = AgentExecutor(config, store)
    inherited_workspace = ensure_isolated_clone(
        repository.workspace,
        parent_executor.run_workspace_path(repository, parent_reservation.run_id),
        "refs/teamwork/change-requests/7/head",
        change_ref="refs/teamwork/change-requests/7/head",
    )
    store.update_agent_run_workspace(parent_reservation.run_id, path=str(inherited_workspace), status="active")
    inherited_result = await AgentExecutor(config, store).execute(
        agent_name="code-reviewer",
        event=event,
        idempotency_key="sub-agent-inherited-clone",
        task="继续检查父 Agent 的本地修改",
        root_run_id=parent_reservation.root_run_id,
        parent_run_id=parent_reservation.run_id,
        depth=1,
        inherit_workspace=True,
        parent_workspace=inherited_workspace,
    )
    assert inherited_result is not None
    inherited_detail = store.get_run(inherited_result.run_id)
    assert inherited_detail is not None
    assert inherited_detail["workspace_status"] == "inherited"
    assert inherited_detail["workspace_path"] == str(inherited_workspace)
    assert inherited_workspace.exists()
    inherited_prepared_payload = json.loads(
        next(
            item["payload"]
            for item in store.list_run_logs(inherited_result.run_id)
            if item["event_type"] == "workspace.prepared"
        )
    )
    assert inherited_prepared_payload["mode"] == "inherited-clone"

    from teamwork_review_agents.codex_runner import CodexRunner
    from teamwork_review_agents.executor import AgentExecutionError
    from teamwork_review_agents.models import AgentResult

    for terminal_status in ["failed", "timed_out", "cancelled"]:
        async def terminal_run(self, **kwargs):
            """真实执行器收尾配合受控 Runner，验证失败、超时和取消都清理。"""

            return AgentResult(
                run_id=kwargs["run_id"], root_run_id=kwargs["root_run_id"],
                agent_name=kwargs["agent_name"], status=terminal_status, error="测试终态",
            )

        monkeypatch.setattr(CodexRunner, "run", terminal_run)
        with pytest.raises(AgentExecutionError):
            await AgentExecutor(config, store).execute(
                agent_name="code-reviewer", event=event,
                idempotency_key=f"terminal-{terminal_status}", rule_name="review",
            )
        with store.connect() as connection:
            record = connection.execute(
                "SELECT status, workspace_status, workspace_path FROM agent_runs WHERE idempotency_key = ?",
                (f"terminal-{terminal_status}",),
            ).fetchone()
        assert record["status"] == terminal_status
        assert record["workspace_status"] == "removed"
        assert not Path(record["workspace_path"]).exists()


def test_temporary_change_request_worktree_isolated_and_removed(
    tmp_path,
    snapshot_factory,
) -> None:
    """CI 检出必须使用临时 worktree，且不能改动持久工作目录。"""

    origin = tmp_path / "origin.git"
    source = tmp_path / "source"
    workspace = tmp_path / "managed" / "demo"
    run_git("init", "--bare", str(origin))
    source.mkdir()
    run_git("init", "--initial-branch=main", cwd=source)
    run_git("config", "user.name", "Test User", cwd=source)
    run_git("config", "user.email", "test@example.com", cwd=source)
    (source / "README.md").write_text("PR 内容\n", encoding="utf-8")
    run_git("add", "README.md", cwd=source)
    run_git("commit", "-m", "初始化", cwd=source)
    head_sha = run_git("rev-parse", "HEAD", cwd=source)
    run_git("remote", "add", "origin", str(origin), cwd=source)
    run_git("push", "origin", "main", cwd=source)
    run_git("--git-dir", str(origin), "symbolic-ref", "HEAD", "refs/heads/main")
    run_git("push", "origin", "HEAD:refs/pull/7/head", cwd=source)

    provider = ProviderConfig(
        kind="github",
        base_url="https://api.github.com",
        token_env="GITHUB_TOKEN",
    )
    repository = RepositoryConfig(
        id="demo",
        provider="github-main",
        project="owner/demo",
        clone_url=str(origin),
        workspace=workspace,
    )
    snapshot = snapshot_factory(
        provider="github-main",
        repository_id="demo",
        number=7,
        head_sha=head_sha,
    )
    prepare_change_request_workspace(provider, repository, snapshot)
    dirty_file = workspace / "local-notes.txt"
    dirty_file.write_text("保留本地修改\n", encoding="utf-8")

    with temporary_change_request_worktree(provider, repository, snapshot) as checkout:
        checkout_path = checkout
        assert checkout != workspace
        assert run_git("rev-parse", "HEAD", cwd=checkout) == head_sha
        assert (checkout / "README.md").read_text(encoding="utf-8") == "PR 内容\n"

    assert not checkout_path.exists()
    assert dirty_file.read_text(encoding="utf-8") == "保留本地修改\n"
    assert run_git("branch", "--show-current", cwd=workspace) == "main"


def test_temporary_change_request_worktree_uses_event_sha_after_force_push(
    tmp_path,
    snapshot_factory,
) -> None:
    """平台引用移动后，只要旧提交仍存在就必须检出事件记录的精确 SHA。"""

    origin = tmp_path / "origin.git"
    source = tmp_path / "source"
    workspace = tmp_path / "managed" / "demo"
    run_git("init", "--bare", str(origin))
    source.mkdir()
    run_git("init", "--initial-branch=main", cwd=source)
    run_git("config", "user.name", "Test User", cwd=source)
    run_git("config", "user.email", "test@example.com", cwd=source)
    (source / "README.md").write_text("基础内容\n", encoding="utf-8")
    run_git("add", "README.md", cwd=source)
    run_git("commit", "-m", "初始化", cwd=source)
    run_git("remote", "add", "origin", str(origin), cwd=source)
    run_git("push", "origin", "main", cwd=source)
    run_git("--git-dir", str(origin), "symbolic-ref", "HEAD", "refs/heads/main")
    (source / "feature.txt").write_text("旧提交\n", encoding="utf-8")
    run_git("add", "feature.txt", cwd=source)
    run_git("commit", "-m", "旧 PR 提交", cwd=source)
    event_head = run_git("rev-parse", "HEAD", cwd=source)
    run_git("push", "origin", "HEAD:refs/pull/7/head", cwd=source)

    provider = ProviderConfig(
        kind="github",
        base_url="https://api.github.com",
        token_env="GITHUB_TOKEN",
    )
    repository = RepositoryConfig(
        id="demo",
        provider="github-main",
        project="owner/demo",
        clone_url=str(origin),
        workspace=workspace,
    )
    snapshot = snapshot_factory(
        provider="github-main",
        repository_id="demo",
        number=7,
        head_sha=event_head,
    )
    change_ref = prepare_change_request_workspace(provider, repository, snapshot, require_current_head=True)

    run_git("reset", "--hard", "origin/main", cwd=source)
    (source / "feature.txt").write_text("强推后的新提交\n", encoding="utf-8")
    run_git("add", "feature.txt", cwd=source)
    run_git("commit", "-m", "替换 PR 提交", cwd=source)
    current_head = run_git("rev-parse", "HEAD", cwd=source)
    run_git("push", "--force", "origin", "HEAD:refs/pull/7/head", cwd=source)
    assert current_head != event_head

    # 强制重跑必须在写回旧引用前停止，即使旧对象仍在工作仓库中。
    with pytest.raises(WorkspaceSnapshotSuperseded) as exc:
        with temporary_change_request_worktree(provider, repository, snapshot, require_current_head=True):
            pytest.fail("过期的强制重跑不应创建工作区")
    assert (exc.value.expected_head, exc.value.current_head) == (event_head, current_head)
    assert run_git("rev-parse", change_ref, cwd=workspace) == current_head

    # 相同输入的普通历史重放仍可检出旧对象。
    with temporary_change_request_worktree(provider, repository, snapshot) as checkout:
        assert run_git("rev-parse", "HEAD", cwd=checkout) == event_head
        assert (checkout / "feature.txt").read_text(encoding="utf-8") == "旧提交\n"

    assert run_git("rev-parse", change_ref, cwd=workspace) == event_head


def test_prepare_change_request_workspace_marks_unavailable_old_sha_superseded(
    tmp_path,
    snapshot_factory,
) -> None:
    """强推后的旧提交已被远端清理时，应返回不可重试的事件过期结论。"""

    origin = tmp_path / "origin.git"
    source = tmp_path / "source"
    workspace = tmp_path / "managed" / "demo"
    run_git("init", "--bare", str(origin))
    source.mkdir()
    run_git("init", "--initial-branch=main", cwd=source)
    run_git("config", "user.name", "Test User", cwd=source)
    run_git("config", "user.email", "test@example.com", cwd=source)
    (source / "README.md").write_text("基础内容\n", encoding="utf-8")
    run_git("add", "README.md", cwd=source)
    run_git("commit", "-m", "初始化", cwd=source)
    run_git("remote", "add", "origin", str(origin), cwd=source)
    run_git("push", "origin", "main", cwd=source)
    run_git("--git-dir", str(origin), "symbolic-ref", "HEAD", "refs/heads/main")
    (source / "feature.txt").write_text("即将被替换\n", encoding="utf-8")
    run_git("add", "feature.txt", cwd=source)
    run_git("commit", "-m", "旧 PR 提交", cwd=source)
    event_head = run_git("rev-parse", "HEAD", cwd=source)
    run_git("push", "origin", "HEAD:refs/pull/7/head", cwd=source)
    run_git("reset", "--hard", "origin/main", cwd=source)
    (source / "feature.txt").write_text("强推后的新提交\n", encoding="utf-8")
    run_git("add", "feature.txt", cwd=source)
    run_git("commit", "-m", "替换 PR 提交", cwd=source)
    current_head = run_git("rev-parse", "HEAD", cwd=source)
    run_git("push", "--force", "origin", "HEAD:refs/pull/7/head", cwd=source)
    run_git("--git-dir", str(origin), "reflog", "expire", "--expire=now", "--all")
    run_git("--git-dir", str(origin), "gc", "--prune=now")

    provider = ProviderConfig(
        kind="github",
        base_url="https://api.github.com",
        token_env="GITHUB_TOKEN",
    )
    repository = RepositoryConfig(
        id="demo",
        provider="github-main",
        project="owner/demo",
        clone_url=str(origin),
        workspace=workspace,
    )
    snapshot = snapshot_factory(
        provider="github-main",
        repository_id="demo",
        number=7,
        head_sha=event_head,
    )

    with pytest.raises(WorkspaceSnapshotSuperseded) as raised:
        prepare_change_request_workspace(provider, repository, snapshot)

    assert raised.value.expected_head == event_head
    assert raised.value.current_head == current_head
