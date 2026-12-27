"""第二期提速的隔离、顺序、版本和取消边界。"""

import asyncio
import json
import shutil
import subprocess
import time

import pytest

from teamwork_review_agents.agent_reads import ordered_tools, read_command
from teamwork_review_agents.config import ProviderConfig, RepositoryConfig
from teamwork_review_agents.environment import SecretRedactor
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.git_acceleration import GitAcceleration
from teamwork_review_agents.models import InvocationContext
from teamwork_review_agents.review_materials import change_overview, review_brief
from teamwork_review_agents.state import StateStore
from teamwork_review_agents.workspace import ensure_isolated_clone, prepare_change_request_workspace


async def test_concurrent_read_batches_keep_write_barriers_and_order():
    """四个并发读逆序结束，模型按原顺序接收；含任意命令的组不重叠。"""

    active = set()
    started = []
    names = ["read_repository"] * 5 + ["execute_command", "apply_patch", "invoke_agent", "publish_comment",
                                       "wait_for_ci", "unknown", "read_ci_source", "read_ci_log"]
    limit = 0
    ready = asyncio.Event()

    async def execute(call):
        """用栅栏确认实际同时运行，避免只依靠墙钟阈值。"""

        nonlocal limit
        index = call["index"]
        if 5 <= index <= 10:
            assert not active
        active.add(index)
        started.append(index)
        limit = max(limit, len(active))
        if len(active) == 4:
            ready.set()
        if index < 4:
            await asyncio.wait_for(ready.wait(), 2)
            await asyncio.sleep((4 - index) / 1000)
        active.remove(index)
        return str(index), str(index)

    calls = [{"name": name, "index": i} for i, name in enumerate(names)]
    result = [item async for item in ordered_tools(calls, execute)]
    assert limit == 4 and started == list(range(len(names)))
    assert result == [(i, str(i), str(i)) for i in range(len(names))]


async def test_read_failure_stops_batch_and_later_writes():
    """致命错误必须等待正在运行的兄弟任务取消，且不再启动后续写操作。"""

    stopped = asyncio.Event()
    started = asyncio.Event()

    async def execute(call):
        """模拟一个故障和一个持续读取。"""

        if call["name"] == "read_ci_source":
            await started.wait()
            raise RuntimeError("读取失败")
        assert call["name"] == "read_repository"
        try:
            started.set()
            await asyncio.Future()
        finally:
            stopped.set()

    with pytest.raises(RuntimeError, match="读取失败"):
        [item async for item in ordered_tools(
            [{"name": name} for name in ["read_ci_source", "read_repository", "apply_patch"]], execute)]
    assert stopped.is_set()


def test_atomic_admission_leaves_slot_and_parent_lease_available(tmp_path):
    """仓库锁冲突回滚已申请的写锁和重入计数，不阻塞其他仓库。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    for run in ("blocked", "other"):
        store.begin_agent_run(proposed_run_id=run, root_run_id=None, parent_run_id=None, idempotency_key=run,
                              event_id=None, rule_name="review", agent_name="reviewer", resource_key=run,
                              repository_id="demo", prompt="测试", max_attempts=1)
    assert store.acquire_locks(["git"], "existing", 60)
    assert store.acquire_locks(["parent"], "root", 60)
    limits = dict(global_limit=1, runtime_limit=1, agent_limit=1, acquire_global=True)
    locks = [("resource_lock", ["parent", "write"], "root", 60), ("repository_lock", ["git"], "blocked", 60)]
    assert store.try_acquire_agent_run_capacity("blocked", **limits, lock_groups=locks) == (False, "repository_lock")
    assert store.get_run("blocked")["concurrency_acquired"] == 0
    store.release_locks(["parent"], "root")
    assert store.acquire_locks(["parent", "write"], "other", 60)
    assert store.try_acquire_agent_run_capacity("other", **limits) == (True, None)
    store.release_locks(["git"], "existing")
    assert store.try_acquire_agent_run_capacity("blocked", **limits, lock_groups=locks) == (False, "global_concurrency")
    assert store.acquire_locks(["git"], "someone", 60)


def git(root, *args):
    """只读写 pytest 临时仓库。"""

    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True, text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    """两个 PR 共用同一目标，但各自有仅本次变更可达的提交。"""

    root = tmp_path / "remote"
    root.mkdir()
    git(root, "init", "--initial-branch=main")
    git(root, "config", "user.email", "t@example.test")
    git(root, "config", "user.name", "test")
    (root / "base").write_text("base\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "base")
    heads = []
    for n in (7, 8):
        (root / "feature").write_text(f"feature {n}\n")
        git(root, "add", ".")
        git(root, "commit", "-m", f"change {n}")
        heads.append(git(root, "rev-parse", "HEAD"))
        git(root, "update-ref", f"refs/pull/{n}/head", "HEAD")
        git(root, "reset", "--hard", "HEAD~")
    return root, heads


@pytest.mark.parametrize("supported", [True, False])
def test_fetch_overlap_independent_clone_and_cache(tmp_path, remote, snapshot_factory, monkeypatch, supported):
    """重叠任务共享分支刷新，冷打包和热克隆都不能依赖基础对象或包含其他 PR 私有提交。"""

    root, heads = remote
    provider = ProviderConfig(kind="github", base_url="https://api.github.com", token_env="GITHUB_TOKEN")
    repo = RepositoryConfig(id="demo", provider="github-main", project="owner/demo", clone_url=str(root),
                            workspace=tmp_path / "checkout")
    cache = GitAcceleration(tmp_path / "cache")
    queued = time.monotonic()

    def copy(source, dest):
        """模拟支持和不支持两类文件系统。"""

        if not supported:
            raise OSError("不支持写时复制")
        shutil.copyfile(source, dest)

    monkeypatch.setattr("teamwork_review_agents.git_acceleration._clone_file", copy)
    for n, sha in enumerate(heads, 7):
        operations = []

        def progress(event):
            """记录命令的实际先后顺序。"""

            if event.state == "started":
                operations.append(event.operation)

        snapshot = snapshot_factory(number=n, provider="github-main", repository_id="demo", head_sha=sha,
                                    target_branch="main")
        ref = prepare_change_request_workspace(provider, repo, snapshot, acceleration=cache,
                                               queued_at=queued, progress_callback=progress)
        assert ("更新远端与变更请求引用" in operations) == (n == 7)
        clone = ensure_isolated_clone(repo.workspace, tmp_path / str(n), ref, change_ref=ref, acceleration=cache,
                                      progress_callback=progress, on_independent=lambda: operations.append("释放锁"))
        assert operations.index("释放锁") < operations.index("检出变更请求提交")
        assert ("打包基础仓库对象" in operations) == (supported and n == 7)
        assert ("解除基础仓库对象依赖" in operations) == (not supported)
        assert not (clone / ".git/objects/info/alternates").exists()
        assert git(clone, "rev-parse", "HEAD") == sha
        assert (clone / "feature").read_text() == f"feature {n}\n"
        assert heads[8-n] not in git(clone, "rev-list", "--all").splitlines()
    # 提交版本变动，后来的新请求必须重新抓取。
    (root / "base").write_text("new base\n")
    git(root, "commit", "-am", "update")
    prepare_change_request_workspace(provider, repo, snapshot, acceleration=cache, queued_at=time.monotonic())
    assert git(repo.workspace, "rev-parse", "origin/main") == git(root, "rev-parse", "HEAD")
    cache.clear()
    shutil.rmtree(repo.workspace)
    for n in (7, 8):
        git(tmp_path / str(n), "fsck", "--full")


async def test_review_facts_bound_to_event_and_redacted(configured_app_factory, snapshot_factory, remote, monkeypatch):
    """启动材料只取本轮元数据，明确标识缺失、跳过、截断和源版本变化。"""

    root, heads = remote
    config = configured_app_factory()
    repo = config.repositories[0]
    repo.workspace = root
    target = git(root, "rev-parse", "main")
    calls = []
    detail = {
        "head": {"sha": heads[0], "ref": "topic", "repo": {"full_name": "fork/demo"}},
        "base": {"ref": "main", "sha": "b" * 40}, "title": "功能",
        "state": "open", "comments": ["禁止带入"], "body": "说明 secret-test\n" + "长" * 2500,
    }

    async def get_json(self, path, **kwargs):
        """只模拟批准的元数据接口。"""

        calls.append(path)
        if path.endswith("/pulls/7"):
            return detail
        if path.endswith("/git/ref/heads/main"):
            return {"object": {"sha": target}}
        if path.endswith("/check-runs"):
            return {"check_runs": []}
        assert path.endswith("/status")
        return {"total_count": 0}

    monkeypatch.setattr("teamwork_review_agents.providers.BaseProvider.get_json", get_json)
    snapshot = snapshot_factory(provider=repo.provider, head_sha=heads[0])

    async def brief(value):
        """传入模拟平台令牌，不访问真实仓库。"""

        change = detect_events(None, value, emit_initial=True)[0]
        return await review_brief(config, repo, change, target, {"GITHUB_TOKEN": "secret-test"},
                                  SecretRedactor(["secret-test"]))

    assert not await brief(snapshot.model_copy(update={"title": " auto-update "}))
    assert not calls
    result = await brief(snapshot)
    assert "禁止带入" not in result and "secret-test" not in result
    data = json.loads(result.splitlines()[-1])
    assert data["platform"]["description_truncated"]
    assert data["platform"]["ci"]["status"] == "pending"
    assert data["git"]["merge_base"] == target
    assert "feature" in data["git"]["numstat"] and heads[0] in data["git"]["commits"]
    assert len(calls) == 4
    assert data["platform"]["target_sha"] == target
    assert data["platform"]["source_branch"] == "topic" and data["platform"]["source_project"] == "fork/demo"
    detail["head"] = {"sha": heads[1]}
    changed = json.loads((await brief(snapshot)).splitlines()[-1])
    assert changed["platform"]["baseline_changed"] and "git" not in changed
    detail["state"] = "closed"
    skipped = json.loads((await brief(snapshot)).splitlines()[-1])
    assert skipped["platform"]["skip"] and "git" not in skipped
    assert len(calls) == 6


def test_repository_reads_use_fixed_commit_and_literal_paths(snapshot_factory, remote):
    """读取固定 SHA 的证据，路径不能逃逸，搜索值中的 Shell 语法只作为数据。"""

    root, heads = remote
    event = detect_events(None, snapshot_factory(head_sha=heads[0]), emit_initial=True)[0]
    target = git(root, "rev-parse", "main")
    context = InvocationContext(config_path="demo", current_agent="reviewer", run_id="run", root_run_id="run",
                                review_target_sha=target, event=event)
    for action in ("file", "search", "diff"):
        cmd, _, _ = read_command(context, {"action": action, "path": "feature", "query": "feature"})
        assert "feature 7" in subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True).stdout
    for path in ("../secret", "/tmp/file", ".git/config", "file\\other", "dir/../../a"):
        with pytest.raises(ValueError):
            read_command(context, {"action": "file", "path": path})
    cmd, _, _ = read_command(context, {"action": "search", "query": "$(touch injected)"})
    assert subprocess.run(cmd, cwd=root, capture_output=True).returncode == 1
    assert not (root / "injected").exists()
    with pytest.raises(ValueError):
        change_overview(root, "--all", target)


def test_cache_refuses_mutation_and_new_base(tmp_path, monkeypatch):
    """缓存目录可被日常清理，内容不一致时不得发布半份对象。"""

    monkeypatch.setattr("teamwork_review_agents.git_acceleration._clone_file", shutil.copyfile)
    cache = GitAcceleration(tmp_path)
    source = tmp_path / "src"
    dest = tmp_path / "dest"
    for folder in (source, dest):
        (folder / "pack").mkdir(parents=True)
    name = "pack-" + "a" * 40
    for suffix in (".pack", ".idx"):
        (source / "pack" / (name + suffix)).write_bytes(b"source")
    cache.remember("old", source)
    assert not cache.restore("new", dest)
    next(tmp_path.glob(".git-base-*/*.pack")).write_bytes(b"changed")
    assert not cache.restore("old", dest)
    assert not list((dest / "pack").iterdir())


async def test_batched_repository_reads_share_slots(configured_app_factory, snapshot_factory, remote, monkeypatch):
    """真实 Git 同批混合读取，多批同时请求仍最多四项，参数越界时一项都不启动。"""

    import os
    from teamwork_review_agents.model_tools import ModelToolExecutor

    config = configured_app_factory()
    repo = config.repositories[0]
    repo.workspace, heads = remote
    event = detect_events(None, snapshot_factory(head_sha=heads[0]), emit_initial=True)[0]
    context = InvocationContext(config_path="demo", current_agent="code-reviewer", run_id="r", root_run_id="r",
                                review_target_sha=git(repo.workspace, "rev-parse", "main"), event=event)
    executor = ModelToolExecutor(
        config=config, agent=config.agents["code-reviewer"], repository=repo, context=context,
        environment={"PATH": os.environ["PATH"]}, managed_sandbox=False,
        cancel_check=None, progress_callback=lambda: None, invoke_agent_callback=None,
    )
    active = peak = started = 0
    barrier = asyncio.Event()
    run = executor._run_process

    async def tracked(*args, **kwargs):
        """在进程调用处固定栅栏，避免依赖调度或机器速度。"""

        nonlocal active, peak, started
        started += 1
        active += 1
        peak = max(active, peak)
        if active == 4:
            barrier.set()
        try:
            await asyncio.wait_for(barrier.wait(), 3)
            return await run(*args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(executor, "_run_process", tracked)
    items = [{"action": "file", "path": "feature"}, {"action": "search", "query": "feature"},
             {"action": "diff", "limit": 1}, {"action": "file", "path": "missing"}]

    async def batch(requests, **fields):
        """通过公开的模型工具入口调用。"""

        return await executor.execute("read_repository", {"action": "batch", "requests": requests, **fields})

    for bad in [[], items * 2, items[:1] + [{"action": "file", "path": "../escape"}],
                [{"action": "batch", "requests": items}], [{"action": "diff", "ref": "other"}]]:
        with pytest.raises(ValueError):
            await batch(bad)
    with pytest.raises(ValueError):
        await batch(items, ref="other")
    assert not started
    # 模型自动补全顶层字段时，仍只按子项独立读取和分页。
    first, second = await asyncio.gather(
        batch(items, path="", query="", offset=0, limit=1),
        batch(items, path="missing", query="ignored", offset=100, limit=100),
    )
    assert first == second and started == 8 and peak == 4 and active == 0
    file, search, diff, missing = first["results"]
    assert file["lines"] == ["feature 7"] and "feature 7" in search["lines"][0]
    assert diff["next_offset"] == 1 and missing["error"]


async def test_gitlab_live_target_and_ci(configured_app_factory, snapshot_factory, monkeypatch):
    """GitLab 目标分支实时查询失败时保留已验证字段，再查时不能复用旧值。"""

    from teamwork_review_agents.review_materials import platform_facts

    config = configured_app_factory()
    repo = config.repositories[0]
    config.providers[repo.provider] = ProviderConfig(
        kind="gitlab", base_url="https://example.test", token_env="LAB_TOKEN",
    )
    snapshot = snapshot_factory(provider=repo.provider, head_sha="c" * 40)
    event = detect_events(None, snapshot, emit_initial=True)[0]
    target = None

    async def get_json(self, path, **kwargs):
        """只允许读取 MR 和对应的真实目标分支。"""

        if path.endswith("/repository/branches/main"):
            return {"commit": {"id": target}}
        assert path.endswith("/merge_requests/7")
        return {"state": "opened", "title": "本轮", "target_branch": "main", "source_branch": "feature",
                "source_project_id": 123, "sha": snapshot.head_sha, "blocking_discussions_resolved": False,
                "head_pipeline": {"sha": snapshot.head_sha, "status": "success"}, "notes": ["历史内容"]}

    monkeypatch.setattr("teamwork_review_agents.providers.BaseProvider.get_json", get_json)
    for target in (None, "a" * 40, "b" * 40):
        facts = await platform_facts(config, repo, event, {"LAB_TOKEN": "fake-token"})
        assert facts["target_sha"] == target and facts["ci"]["status"] == "success"
        assert facts["discussions_resolved"] is False and "历史内容" not in str(facts)


def test_review_checks_bound_to_verified_run(configured_app_factory, snapshot_factory):
    """只读已关联的通过记录，不读取命令、输出或其他版本的检查名称。"""

    from teamwork_review_agents.models import PreflightResult

    store = StateStore(configured_app_factory().database.path)
    store.initialize()
    event = detect_events(None, snapshot_factory(head_sha="a" * 40), emit_initial=True)[0]
    store.enqueue_events([event])
    fields = dict(repository_id=event.repository_id, number=event.number, head_sha=event.current_snapshot.head_sha)
    store.begin_preflight_run(proposed_run_id="ci", idempotency_key="ci", event_id=event.id,
                              config_revision="rev", max_attempts=1, **fields)
    assert not store.review_check_summary(event, "ci")
    store.finish_preflight_run(PreflightResult(run_id="ci", status="success", output="私有日志", **fields),
                               performance={"checked_steps": ["unit"], "script_stages": [{"name": "pytest"}]})
    assert store.review_check_summary(event, "ci") == {"checked_steps": ["unit"], "stage_hints": ["pytest"]}
    assert not store.review_check_summary(event.model_copy(update={"number": 12}), "ci")
    assert not store.review_check_summary(event.model_copy(update={"id": "other"}), "ci")
