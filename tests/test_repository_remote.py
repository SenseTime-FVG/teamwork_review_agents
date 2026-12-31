"""远端换址使用临时 Git 和模拟平台接口，验证保存、数据隔离和中断恢复。"""

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from teamwork_review_agents import repository_migration as migration
from teamwork_review_agents import repository_remote as remote
from teamwork_review_agents.config_manager import ConfigManager
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.models import stable_hash
from teamwork_review_agents.preflight_cache import repository_cache_root
from teamwork_review_agents.webapp import create_app
from teamwork_review_agents.workspace import ensure_isolated_clone, temporary_change_request_worktree
from test_environment_and_web import write_config
from test_repository_migration import git, save, seed_history, seed_workspace

OLD = "git@sh.example:team/boxrunner.git"
NEW = "git@bj.example:race/boxrunner.git"


@pytest.fixture
def case(tmp_path, monkeypatch, snapshot_factory):
    """实际运行 Git 命令，用临时目录模拟两个不同实例的同名仓库。"""

    path = write_config(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw["providers"]["provider-main"].update(kind="gitlab", base_url="https://sh.example/api/v4")
    raw["providers"]["beijing"] = dict(raw["providers"]["provider-main"], base_url="https://bj.example/api/v4",
                                        token_env="BEIJING_TEST_TOKEN")
    monkeypatch.setenv("BEIJING_TEST_TOKEN", "target-provider-token")
    raw["repositories"][0]["project"] = OLD
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    manager = ConfigManager(path)
    base = manager.config.repositories[0].workspace
    linked, clone, cache, head = seed_workspace(manager)
    git(base, "remote", "add", "origin", OLD)
    git(base, "branch", "old-only", head)
    git(base, "tag", "old-release", head)
    git(base, "update-ref", "refs/remotes/origin/legacy", head)
    git(base, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/legacy")
    git(base, "update-ref", "refs/teamwork/change-requests/7/head", head)
    (base / "tracked.txt").write_text("暂存内容", encoding="utf-8")
    git(base, "add", "tracked.txt")
    (base / "tracked.txt").write_text("待保存内容", encoding="utf-8")
    event_id = seed_history(manager, snapshot_factory, linked, clone, cache)
    incoming = tmp_path / "upstream"
    incoming.mkdir()
    git(incoming, "init", "-b", "trunk")
    git(incoming, "-c", "user.name=CI", "-c", "user.email=a@example.org", "-c", "commit.gpgsign=false",
        "commit", "--allow-empty", "-m", "新仓库")
    git(incoming, "branch", "next")
    # 仅替换测试命令中的网络目标，保留配置文件中的真实形态和所有 Git 行为。
    original = remote._run_git

    def local_git(args, **kwargs):
        """测试环境只从独立的本地上游克隆，再还原配置中的网络地址。"""

        if "clone" in args:
            index = args.index("--") + 1
            result = original([*args[:index], str(incoming), *args[index + 1:]], **kwargs)
            git(args[-1], "remote", "set-url", "origin", args[index])
            return result
        if "ls-remote" in args or "fetch" in args:
            index = args.index("--") + 1
            args = [*args[:index], str(incoming), *args[index + 1:]]
        return original(args, **kwargs)

    monkeypatch.setattr(remote, "_run_git", local_git)
    api = Mock(return_value=httpx.Response(200, json={"id": 2}, request=httpx.Request("GET", "https://bj.example")))
    monkeypatch.setattr(remote.httpx, "get", api)
    return SimpleNamespace(manager=manager, base=base, linked=linked, clone=clone, cache=cache,
                           event_id=event_id, head=head, incoming=incoming, api=api, root=tmp_path)


def assert_local_files(case, workspace=None):
    """原库或归档应完整保留本地分支、标签及两层修改。"""

    base = workspace or case.base
    assert git(base, "rev-parse", "HEAD") == case.head
    assert git(base, "rev-parse", "old-only") == git(base, "rev-parse", "old-release") == case.head
    assert git(base, "show", ":tracked.txt") == "暂存内容"
    assert (base / "tracked.txt").read_text(encoding="utf-8") == "待保存内容"
    assert (base / "local.txt").exists()


def test_cross_instance(case, snapshot_factory):
    """跨 GitLab 实例后新 MR 可重新使用相同编号，旧任务和写回记录仅保存在归档。"""

    with case.manager.store.connect() as db:
        db.execute("INSERT INTO preflight_log_deliveries(run_id,ci_attempt) VALUES('ci',1)")
        db.execute("INSERT INTO preflight_diagnoses(preflight_run_id,agent_name,status,created_at) VALUES('ci','agent','completed',0)")
    other = snapshot_factory(repository_id="second", provider="provider-main")
    case.manager.store.save_snapshot_and_events(other, [])
    updated = save(case.manager, provider="beijing", project=NEW)
    repo = updated.repositories[0]
    assert case.api.call_args.args[0] == "https://bj.example/api/v4/projects/race%2Fboxrunner"
    assert repo.workspace == case.base and repo.project == "race/boxrunner"
    assert git(case.base, "remote", "get-url", "origin") == NEW
    assert git(case.base, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/trunk"
    assert git(case.base, "rev-parse", "origin/next") == git(case.incoming, "rev-parse", "HEAD")
    assert not git(case.base, "for-each-ref", "refs/remotes/origin/legacy", "refs/teamwork/")
    assert not case.cache.exists() and not repository_cache_root(updated, repo).exists()
    archive, = (case.root / "repository-archives").iterdir()
    assert_local_files(case, archive / "workspace")
    assert git(archive / "workspace", "remote", "get-url", "origin") == OLD
    assert (archive / "cache" / "download.bin").exists()
    assert git(archive / "worktrees/linked", "rev-parse", "HEAD") == case.head
    assert (archive / "worktrees/clone/untracked.txt").exists()
    with closing(sqlite3.connect(archive / "history.sqlite3")) as history, case.manager.store.connect() as db:
        for name in ("event_inbox", "managed_comments", "provider_activity_cursors", "change_request_source_generations",
                     "preflight_runs", "preflight_warmup_versions", "preflight_log_deliveries", "preflight_diagnoses",
                     "agent_runs", "run_logs"):
            assert history.execute(f"SELECT count(*) FROM {name}").fetchone()[0] > 0
            if name == "change_request_source_generations":
                # 对照仓库的版本计数必须原样保留。
                assert [r[0] for r in db.execute(f"SELECT repository_id FROM {name}")] == ["second"]
            else:
                assert db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] == 0, name
        assert history.execute("SELECT snapshot_key FROM snapshots").fetchall() == [("first:7",)]
        assert db.execute("SELECT snapshot_key FROM snapshots").fetchone()[0] == "second:7"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert not case.manager.store.get_service_state("repository_scan:first")
    fresh = snapshot_factory(provider="beijing", repository_id="first")
    assert case.manager.store.save_snapshot_and_events(fresh, detect_events(None, fresh, emit_initial=True)) == 1


@pytest.mark.parametrize("copy", [False, True])
def test_cross_project_isolates_git_objects(case, monkeypatch, snapshot_factory, copy):
    """两库无共同历史，新库、可写 Agent 和 CI 工作树都不能读到旧项目独有内容。"""

    monkeypatch.setattr(migration, "_needs_copy", lambda *_: copy)
    head = git(case.incoming, "rev-parse", "HEAD")
    git(case.incoming, "update-ref", "refs/merge-requests/7/head", head)
    config = save(case.manager, provider="beijing", project=NEW)
    repo = config.repositories[0]
    archive, = (case.root / "repository-archives").iterdir()
    location = case.manager.store.get_service_state("repository_archive:first")
    expected = (case.base.parent / f".teamwork-archive-{archive.name}" if copy else archive) / "workspace"
    assert Path(location["workspace"]) == expected and Path(location["archive"]) == archive
    assert_local_files(case, expected)
    assert git(archive / "worktrees/linked", "show", "HEAD:tracked.txt") == "已提交"
    assert git(archive / "worktrees/clone", "show", "HEAD:tracked.txt") == "已提交"
    assert not list(case.root.glob(".first.new-*"))
    # 将后续 CI 抓取也指向测试上游，不访问外部平台。
    git(case.base, "remote", "set-url", "origin", str(case.incoming))
    snapshot = snapshot_factory(repository_id=repo.id, provider=repo.provider, head_sha=head)
    with temporary_change_request_worktree(config.providers[repo.provider], repo, snapshot) as checkout:
        agent = ensure_isolated_clone(case.base, case.root / "agent", head,
                                      change_ref="refs/teamwork/change-requests/7/head")
        for path in (case.base, agent, checkout):
            assert git(path, "rev-parse", "HEAD") == head
            assert "old-only" not in git(path, "for-each-ref")
            assert not git(path, "tag", "--list", "old-release")
            assert not (path / "local.txt").exists()
            with pytest.raises(subprocess.CalledProcessError):
                git(path, "cat-file", "-e", case.head)


def test_cross_disk_keeps_edits_during_copy_and_reports_location(case, monkeypatch):
    """复制其他目录期间编辑器保存、暂存和再次编辑，原件必须完整且重启后可定位。"""

    identity = migration._directory_identity(case.base)
    copytree = migration.shutil.copytree

    def save_during_copy(source, target, *args, **kwargs):
        """模拟本地编辑器在最后一批复制结束时继续写入。"""

        assert source != case.base
        result = copytree(source, target, *args, **kwargs)
        if source == case.cache:
            (case.base / "tracked.txt").write_text("新暂存", encoding="utf-8")
            git(case.base, "add", "tracked.txt")
            (case.base / "tracked.txt").write_text("新修改", encoding="utf-8")
            (case.base / "new.txt").write_text("未跟踪", encoding="utf-8")
        return result

    monkeypatch.setattr(migration, "_needs_copy", lambda *_: True)
    monkeypatch.setattr(migration.shutil, "copytree", save_during_copy)
    save(case.manager, provider="beijing", project=NEW)
    with TestClient(create_app(case.manager.path, start_scheduler=False)) as client:
        info = client.get("/api/repositories/first/workspace").json()["last_archive"]
        rows = client.get("/api/repositories/workspaces").json()
        assert next(row for row in rows if row["repository_id"] == "first")["last_archive"] == info
    original = Path(info["workspace"])
    assert original.parent.parent == case.base.parent
    assert migration._directory_identity(original) == identity
    assert (Path(info["archive"]) / "history.sqlite3").exists()
    assert git(original, "show", ":tracked.txt") == "新暂存"
    assert (original / "tracked.txt").read_text(encoding="utf-8") == "新修改"
    assert (original / "new.txt").read_text(encoding="utf-8") == "未跟踪"
    assert not (case.base / "new.txt").exists()


def test_restart_keeps_retired_workspace_from_committed_legacy_copy(case):
    """旧版提交后中断时，重启不能再删除跨盘复制后移开的原件。"""

    original = case.root / ".old-retired"
    original.mkdir()
    (original / "saved.txt").write_text("最后的保存", encoding="utf-8")
    archive = case.root / "archive"
    archive.mkdir()
    store = case.manager.store
    journal = {
        "database": str(case.manager.config.database.path),
        "marker": "repository-migration:old",
        "archive": str(archive),
        "replacement": {
            "workspace": str(case.base), "staging": str(case.root / ".staging"),
            "identity": migration._directory_identity(case.base), "prepared": True,
            "retired": str(original), "original_identity": migration._directory_identity(original),
        },
        "moves": [{"retired": str(original), "source": str(case.base), "copy": True}],
    }
    store.set_service_state(journal["marker"], {"new_id": "first"})
    path = migration._journal_path(case.manager.path)
    path.write_text(json.dumps(journal), encoding="utf-8")
    migration.recover_repository_migration(case.manager.path)
    assert not path.exists()
    assert store.get_service_state("repository_archive:first")["workspace"] == str(original)
    assert (original / "saved.txt").read_text(encoding="utf-8") == "最后的保存"


def test_github_case_only_update_preserves_history(case):
    """同一 GitHub 实例仅调整项目名大小写时沿用原库、事件和缓存。"""

    raw = yaml.safe_load(case.manager.path.read_text(encoding="utf-8"))
    raw["providers"]["provider-main"].update(kind="github", base_url="https://sh.example/api/v3")
    case.manager.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    manager = ConfigManager(case.manager.path)
    updated = save(manager, project="Team/BoxRunner", clone_url="git@sh.example:TEAM/boxrunner.git")
    assert manager.store.load_event(case.event_id)
    assert (repository_cache_root(updated, updated.repositories[0]) / "download.bin").exists()
    assert not (case.root / "repository-archives").exists()
    assert_local_files(case)


def test_github_case_only_update_upgrades_scopes_atomically(case, monkeypatch):
    """旧版未确认分卷只能随同项目换址提交，配置写入失败时必须保持原指纹。"""

    raw = yaml.safe_load(case.manager.path.read_text(encoding="utf-8"))
    base = "https://sh.example/api/v3"
    raw["providers"]["provider-main"].update(kind="github", base_url=base)
    case.manager.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    manager = ConfigManager(case.manager.path)
    save(manager, project="Team/BoxRunner", clone_url="git@sh.example:Team/BoxRunner.git")
    manager.store.save_preflight_log_upload("ci", 1, status="failed", attempts=1)
    name = f"CI 第1卷 - {stable_hash('ci', 1)[:12]}"
    legacy = stable_hash(base, "Team/BoxRunner", 7, name, "sha")
    manager.store.reserve_preflight_log_artifact("ci", 1, 1, "digest", legacy)
    manager.store.reserve_preflight_log_artifact("ci", 1, 2, "digest", "不匹配的目标")
    original = migration._atomic_write

    def fail(path, data, mode=0o600):
        """在登记升级之后让配置发布失败。"""

        if path == manager.path:
            raise OSError("配置发布失败")
        original(path, data, mode)

    def scopes():
        """同时检查匹配和不匹配的分卷。"""

        with manager.store.connect() as db:
            return [row[0] for row in db.execute("SELECT upload_scope FROM preflight_log_artifacts ORDER BY part")]

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_atomic_write", fail)
        with pytest.raises(OSError, match="配置发布失败"):
            save(manager, project=OLD, clone_url=OLD)
    assert scopes() == [legacy, "不匹配的目标"]
    save(manager, project=OLD, clone_url=OLD)
    assert scopes() == [stable_hash(base, "team/boxrunner", 7, name, "sha"), "不匹配的目标"]


def test_archived_worktrees_survive_next_migration(case):
    """跨站归档后还能再次换协议、移动基础目录，旧工作区的 Git 指针保持有效。"""

    save(case.manager, provider="beijing", project=NEW)
    address = "https://bj.example/race/boxrunner.git"
    save(case.manager, project=address)
    moved = case.root / "moved"
    save(case.manager, workspace=str(moved))
    assert git(moved, "remote", "get-url", "origin") == address
    archive, = (case.root / "repository-archives").iterdir()
    assert git(archive / "worktrees/linked", "rev-parse", "HEAD") == case.head
    assert git(archive / "worktrees/clone", "show", "HEAD:tracked.txt") == "已提交"


def test_same_project_transport(case):
    """同一项目切换协议只同步 origin，保留业务记录、缓存和本地工作树。"""

    address = "https://sh.example/team/boxrunner.git"
    save(case.manager, project=address)
    assert git(case.base, "remote", "get-url", "origin") == address
    assert case.manager.store.load_event(case.event_id)
    assert git(case.base, "rev-parse", "refs/teamwork/change-requests/7/head") == case.head
    assert case.cache.exists() and case.linked.exists()
    assert_local_files(case)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("copy", [False, True])
def test_rollback_after_archive(case, monkeypatch, restart, copy):
    """配置写入失败或者进程中断后恢复所有业务数据和原有 Git 状态。"""

    original = migration._atomic_write
    initial = case.manager.path.read_bytes()
    old_git = (case.base / ".git/config").read_bytes()

    def fail(path, data, mode=0o600):
        if path == case.manager.path and data != initial:
            raise OSError("模拟写入失败")
        original(path, data, mode)

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_needs_copy", lambda *_: copy)
        patch.setattr(migration, "_atomic_write", fail)
        if restart:
            patch.setattr(migration, "_finish_journal", lambda *a, **kw: None)
        with pytest.raises(OSError, match="模拟写入失败"):
            save(case.manager, provider="beijing", project=NEW)
    restored = ConfigManager(case.manager.path)
    assert restored.path.read_bytes() == initial and (case.base / ".git/config").read_bytes() == old_git
    assert restored.store.load_event(case.event_id)
    assert git(case.base, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/legacy"
    assert git(case.base, "rev-parse", "origin/legacy") == case.head
    assert git(case.base, "rev-parse", "refs/teamwork/change-requests/7/head") == case.head
    assert not git(case.base, "for-each-ref", "refs/remotes/origin/trunk")
    assert case.cache.exists() and case.linked.exists()
    assert git(case.linked, "rev-parse", "HEAD") == case.head
    assert not migration.has_pending_repository_migration(restored.path)
    assert not list(case.root.glob("repository-archives/*"))
    assert not list(case.root.glob(".teamwork-archive-*"))
    assert restored.store.get_service_state("repository_archive:first") is None
    assert not list(case.root.glob(".first.new-*"))
    assert_local_files(case)


def test_reject_wrong_host_or_bad_credentials(case):
    """目标地址和授权必须匹配，失败时不得写入配置或泄露凭据。"""

    original = (case.base / ".git/config").stat().st_mtime_ns
    with pytest.raises(ValueError, match="主机不匹配"):
        save(case.manager, project=NEW)
    with pytest.raises(ValueError, match="不能沿用旧实例凭据"):
        save(case.manager, project=NEW, provider="beijing",
             environment={"BEIJING_TEST_TOKEN": {"value": "provider-secret"}})
    case.api.assert_not_called()
    case.api.side_effect = httpx.ConnectError("target-provider-token")
    with pytest.raises(ValueError, match="平台项目") as error:
        save(case.manager, provider="beijing", project=NEW)
    assert "target-provider-token" not in str(error.value)
    assert (case.base / ".git/config").stat().st_mtime_ns == original
    assert git(case.base, "remote", "get-url", "origin") == OLD
    assert case.manager.store.load_event(case.event_id)
    assert_local_files(case)


@pytest.mark.parametrize(("result", "hint"), [
    (401, "认证失败"), (403, "访问被拒绝"), (404, "项目不存在或当前账号无权查看"),
    (302, "重定向"), (429, "请求过于频繁"), (503, "平台服务异常"), (504, "请求超时"),
    (200, "未返回有效项目信息"), (httpx.ReadTimeout, "请求超时"), (httpx.ConnectError, "连接失败"),
])
def test_project_failure_hints(tmp_path, monkeypatch, result, hint):
    """仅向调用方报告平台和故障类别，代理地址、响应正文、异常及 Token 均不可见。"""

    config = ConfigManager(write_config(tmp_path)).config
    repo = config.repositories[0]
    config.providers[repo.provider].kind = "gitlab"
    secret = "private-test-token"
    if isinstance(result, int):
        response = httpx.Response(result, text=secret, headers={"Location": f"https://private.example/{secret}"})
        request = Mock(return_value=response)
    else:
        request = Mock(side_effect=result(secret))
    monkeypatch.setattr(remote.httpx, "get", request)
    with pytest.raises(ValueError) as error:
        remote._verify_api(config, repo, secret)
    message = str(error.value)
    assert "GitLab" in message and hint in message
    assert secret not in message and "private.example" not in message
    if isinstance(result, int):
        assert f"HTTP {result}" in message
    assert request.call_args.kwargs["follow_redirects"] is False
    request.assert_called_once()


def test_failed_remote_save_reports_upstream_status(case):
    """校验失败会保留原配置、目录和历史，接口只返回安全提示。"""

    app = create_app(case.manager.path, start_scheduler=False)
    before = case.manager.path.read_bytes()
    repo = case.manager.document()["repositories"][0]
    repo.update(project=NEW, provider="beijing")
    case.api.return_value = httpx.Response(403, text="target-provider-token")
    with TestClient(app) as client:
        response = client.put("/api/config/repositories/first", json={
            "revision": case.manager.config.revision, "repository_id": "first", "repository": repo,
        })
        progress = client.get("/api/repository-sync?repository_id=first").json()
        assert progress["stage"] == "api" and progress["status"] == "failed"
        assert progress["error"] == response.json()["detail"]
        assert "target-provider-token" not in json.dumps(progress)
    assert response.status_code == 422
    assert "GitLab HTTP 403" in response.json()["detail"] and "Token 权限" in response.json()["detail"]
    assert "target-provider-token" not in response.text
    assert case.manager.path.read_bytes() == before
    assert git(case.base, "remote", "get-url", "origin") == OLD
    assert case.manager.store.load_event(case.event_id)
    assert_local_files(case)


def test_sync_progress_during_fetch(case, monkeypatch):
    """验证真实抓取中的独立查询、心跳、鉴权与失败回滚，进度不包含 Git 原文。"""

    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from teamwork_review_agents.workspace import GitProgressEvent

    ready, resume = Event(), Event()
    original = remote._run_git

    def pause_fetch(args, **kwargs):
        """在写入恢复日志之后模拟抓取中断。"""

        if "fetch" not in args:
            return original(args, **kwargs)
        now = time.time()
        fields = dict(command_id="test", operation="fetch", command="secret-command", elapsed_seconds=1,
                      timeout_seconds=60, started_at=now - 1, last_progress_at=now)
        kwargs["progress_callback"](GitProgressEvent(**fields, state="progress", progress={
            "stage": "Receiving objects", "label": "接收对象", "current": 68, "total": 100, "percent": 68,
            "received_bytes": 123, "bytes_per_second": 12, "raw": "secret-output",
        }))
        ready.set()
        assert resume.wait(5)
        kwargs["progress_callback"](GitProgressEvent(**fields, state="timed_out"))
        raise ValueError("模拟抓取超时")

    monkeypatch.setattr(remote, "_run_git", pause_fetch)
    monkeypatch.setenv("TEST_SYNC_ADMIN", "test-admin")
    raw = yaml.safe_load(case.manager.path.read_text())
    raw.setdefault("web", {})["admin_token_env"] = "TEST_SYNC_ADMIN"
    case.manager.path.write_text(yaml.safe_dump(raw, allow_unicode=True))
    manager = ConfigManager(case.manager.path)
    repo = {**manager.document()["repositories"][0], "project": "https://sh.example/team/boxrunner.git"}
    app = create_app(manager.path, start_scheduler=False)
    endpoint = "/api/repository-sync?repository_id=first"
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        assert client.get(endpoint).status_code == 401
        client.headers["X-Admin-Token"] = "test-admin"
        assert client.get(endpoint).json() is None
        request = pool.submit(client.put, "/api/config/repositories/first", json={
            "revision": manager.config.revision, "repository_id": "first", "repository": repo, "sync_id": "a" * 32,
        })
        try:
            assert ready.wait(5)
            response = client.get(endpoint + "&operation_id=" + "a" * 32)
            info = response.json()
            assert response.headers["Cache-Control"] == "no-store" and "secret-" not in response.text
            assert info["stage"] == "fetch" and info["status"] == "running"
            assert [step["key"] for step in info["steps"]] == ["check", "api", "remote", "fetch", "publish"]
            assert info["progress"]["percent"] == 68 and info["progress"]["bytes_per_second"] == 12
            assert client.get(endpoint).json()["last_progress_at"] == info["last_progress_at"]
            assert client.get(endpoint + "&operation_id=" + "c" * 32).json() is None
            assert client.get("/api/repository-sync?repository_id=second").json() is None
        finally:
            resume.set()
        assert request.result().status_code == 422
        final = client.get(endpoint).json()
        assert final["status"] == "failed" and not final["recovering"] and "60 秒" in final["error"]
        assert git(case.base, "remote", "get-url", "origin") == OLD
        assert_local_files(case)


def test_remote_api_requires_maintenance(case):
    """后台运行时拒绝远端切换，全量保存也不能绕过维护窗口。"""

    document = case.manager.document()
    repo = document["repositories"][0]
    repo.update(project=NEW, provider="beijing")
    with pytest.raises(ValueError, match="仓库详情单独保存"):
        case.manager.save(document)
    app = create_app(case.manager.path, start_scheduler=False)
    with TestClient(app) as client:
        app.state.runtime.running_cycle = True
        body = {"revision": case.manager.config.revision, "repository_id": "first", "repository": repo}
        response = client.put("/api/config/repositories/first", json=body)
        assert response.status_code == 422 and "后台" in response.text
        case.api.assert_not_called()
        app.state.runtime.running_cycle = False
        response = client.put("/api/config/repositories/first", json=body)
        assert response.status_code == 200, response.text
        assert git(case.base, "remote", "get-url", "origin") == NEW


def test_clone_rechecks_workspace_metadata_before_switch(case, monkeypatch):
    """网络操作期间保留标记被修改时，拒绝用旧内容覆盖用户更新。"""

    marker = case.clone.parent / ".clone.retained.json"
    original = remote._clone_project

    def change_marker(*args):
        """模拟克隆尚未结束时外部工具更新了旧工作区的保留原因。"""

        original(*args)
        payload = json.loads(marker.read_text(encoding="utf-8"))
        payload["reason"] = "人工保留"
        marker.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(remote, "_clone_project", change_marker)
    with pytest.raises(ValueError, match="工作区登记发生变化"):
        save(case.manager, provider="beijing", project=NEW)
    assert "人工保留" in marker.read_text(encoding="utf-8")
    assert not list(case.root.glob(".first.new-*"))
    assert case.manager.store.load_event(case.event_id)
    assert_local_files(case)


def test_clone_fails_without_changing_history(case, monkeypatch):
    """平台读取成功但 Git 无权拉取时不得产生半迁移。"""

    original = remote._run_git

    def reject_clone(args, **kwargs):
        """在临时目录中模拟目标仓库不可克隆。"""

        if "clone" in args:
            raise RuntimeError("模拟 Git 拉取失败")
        return original(args, **kwargs)

    monkeypatch.setattr(remote, "_run_git", reject_clone)
    with pytest.raises(RuntimeError, match="模拟 Git 拉取失败"):
        save(case.manager, provider="beijing", project=NEW)
    assert git(case.base, "remote", "get-url", "origin") == OLD
    assert case.manager.store.load_event(case.event_id)
    assert case.cache.exists() and case.linked.exists()
    assert not migration.has_pending_repository_migration(case.manager.path)
    assert not list(case.root.glob(".first.new-*"))
    assert_local_files(case)


@pytest.mark.parametrize("copy", [False, True])
def test_same_token_variable_and_restart_after_commit(case, monkeypatch, copy):
    """两个 GitLab 都使用同名仓库变量时必须替换旧值，提交后中断不得恢复旧站。"""

    config = yaml.safe_load(case.manager.path.read_text(encoding="utf-8"))
    config["providers"]["beijing"]["token_env"] = "GITHUB_TEST_TOKEN"
    config["repositories"][0]["environment"]["GITHUB_TEST_TOKEN"] = {"value": "old-instance-token", "secret": True}
    case.manager.path.write_text(yaml.safe_dump(config), encoding="utf-8")
    manager = ConfigManager(case.manager.path)
    with pytest.raises(ValueError, match="不能沿用旧实例凭据"):
        save(manager, provider="beijing", project=NEW)
    case.api.assert_not_called()
    variables = manager.document()["repositories"][0]["environment"]
    variables["GITHUB_TEST_TOKEN"]["value"] = "new-instance-token"
    with monkeypatch.context() as patch:
        patch.setattr(migration, "_needs_copy", lambda *_: copy)
        patch.setattr(migration, "_finish_journal", lambda *a, **kw: None)
        save(manager, provider="beijing", project=NEW, environment=variables)
    assert case.api.call_args.kwargs["headers"]["PRIVATE-TOKEN"] == "new-instance-token"
    recovered = ConfigManager(manager.path)
    assert recovered.config.repositories[0].project == "race/boxrunner"
    assert git(case.base, "remote", "get-url", "origin") == NEW
    assert not recovered.store.load_event(case.event_id)
    assert list(case.root.glob("repository-archives/*/history.sqlite3"))
    assert_local_files(case, Path(recovered.store.get_service_state("repository_archive:first")["workspace"]))
    assert not list(case.root.glob(".first.new-*"))
    assert git(case.base, "rev-parse", "HEAD") == git(case.incoming, "rev-parse", "HEAD")
    assert not migration.has_pending_repository_migration(manager.path)


def test_wizard_updates_existing_origin(case):
    """快速配置向导切换同一项目协议时也要同步基础仓库。"""

    app = create_app(case.manager.path, start_scheduler=False)
    new_url = "https://sh.example/team/boxrunner.git"
    with TestClient(app) as client:
        response = client.post("/api/setup/complete", json={
            "revision": case.manager.config.revision, "kind": "gitlab", "base_url": "https://sh.example/api/v4",
            "remote": new_url, "existing_repository_id": "first", "token_source": "existing",
        })
        assert response.status_code == 200, response.text
    assert git(case.base, "remote", "get-url", "origin") == new_url
    assert case.manager.store.load_event(case.event_id)


def test_same_instance_different_project_and_plain_path(case):
    """同一实例换项目时从连接推导 SSH 地址并隔离旧数据。"""

    save(case.manager, project="other/boxrunner")
    assert git(case.base, "remote", "get-url", "origin") == "git@sh.example:other/boxrunner.git"
    assert not case.manager.store.load_event(case.event_id)
    archive, = (case.root / "repository-archives").iterdir()
    assert_local_files(case, archive / "workspace")


@pytest.mark.parametrize("disconnect", [False, True])
async def test_cross_instance_while_other_review_runs(case, monkeypatch, snapshot_factory, disconnect):
    """还原其他仓库审核期间切换实例，验证旧任务和租约保持有效且能自然结束。"""

    import asyncio
    from threading import Event

    from teamwork_review_agents.orchestrator import Orchestrator
    from test_repository_save_performance import _add_run

    app = create_app(case.manager.path, start_scheduler=False)
    runtime = app.state.runtime
    store = runtime.store
    snapshot = snapshot_factory(repository_id="second", number=595, provider="provider-main")
    event = detect_events(None, snapshot, emit_initial=True)[0]
    store.save_snapshot_and_events(snapshot, [event])
    started, finish = asyncio.Event(), asyncio.Event()
    validating, proceed = Event(), Event()
    original = Orchestrator._process_resource_events

    async def review(worker, summary, resource, *args):
        """模拟其他仓库审核仍在运行，保留真实数据库状态和租约。"""

        if resource[0] != "second":
            return await original(worker, summary, resource, *args)
        assert store.claim_event_batch([event.id], 3)
        _add_run(store, "review-595", repository_id="second", event_id=event.id, status="running")
        keys = ["change_request:provider-main:second:595"]
        assert store.acquire_locks(keys, "review-595", 60, repository_id="second")
        try:
            started.set()
            await finish.wait()
            with store.connect() as db:
                db.execute("UPDATE agent_runs SET status='completed' WHERE run_id='review-595'")
            store.finish_event(event.id)
        finally:
            store.release_locks(keys, "review-595")

    def pause_network(*args, **kwargs):
        """延长模拟网络校验，确认管理接口和其他仓库未被配置锁卡住。"""

        validating.set()
        assert proceed.wait(timeout=6)
        return case.api.return_value

    monkeypatch.setattr(Orchestrator, "_process_resource_events", review)
    case.api.side_effect = pause_network
    with store.connect() as db:
        db.execute("UPDATE event_inbox SET status='completed' WHERE repository_id='first'")
    repository = {**case.manager.document()["repositories"][0], "project": NEW, "provider": "beijing"}
    body = {"revision": case.manager.config.revision, "repository_id": "first", "repository": repository}
    async with asyncio.timeout(12), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        dispatch = asyncio.create_task(runtime._run_dispatch_cycle())
        try:
            await started.wait()
            request = asyncio.create_task(client.put("/api/config/repositories/first", json=body))
            assert await asyncio.to_thread(validating.wait, 3)
            assert runtime.activity.blocked == {"first"}
            endpoint = "/api/repository-sync?repository_id=first"
            info = (await client.get(endpoint)).json()
            assert (await client.get("/api/config")).status_code == 409
            assert info["stage"] == "api" and info["status"] == "running"
            assert [step["key"] for step in info["steps"]] == ["check", "api", "remote", "clone", "archive", "publish"]
            assert (await client.get("/api/status")).status_code == 200
            assert (await client.get("/api/runs")).status_code == 200
            # 只允许其他仓库启动新任务，替身避免真的执行测试命令。
            async def start(repo):
                return {"accepted": True, "repository_id": repo}

            monkeypatch.setattr(app.state.manual_preflight_manager, "start", start)
            assert (await client.post("/api/repositories/first/preflight/start")).status_code == 409
            assert (await client.post("/api/repositories/second/preflight/start")).json()["accepted"]
            if disconnect:
                # 刷新页面可能取消原请求，新的只读请求仍需看见最终结果。
                request.cancel()
                await asyncio.sleep(0)
            proceed.set()
            if disconnect:
                with pytest.raises(asyncio.CancelledError):
                    await request
            else:
                response = await request
                assert response.status_code == 200, response.text
            final = (await client.get(endpoint)).json()
            while final["status"] == "running":
                await asyncio.sleep(0.05)
                final = (await client.get(endpoint)).json()
            assert final["operation_id"] == info["operation_id"]
            assert final["status"] == "completed" and final["stage"] == "publish" and final["progress"] is None
            assert git(case.base, "remote", "get-url", "origin") == NEW
            assert not dispatch.done()
            assert store.get_run("review-595")["status"] == "running"
            assert not store.acquire_locks(["change_request:provider-main:second:595"], "other", 60)
        finally:
            proceed.set()
            finish.set()
            await dispatch
    assert store.get_run("review-595")["status"] == "completed"
    assert store.get_event_detail(event.id)["status"] == "completed"
