"""仅预热最新版本的分支筛选、真实缓存发布和主动回收。"""

import asyncio
import json
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from teamwork_review_agents.ci_warmup_cleanup import retire_old_warmups
from teamwork_review_agents.config import PreflightConfig, parse_config_data
from teamwork_review_agents.dependency_cache import RepositoryCacheUsage
from teamwork_review_agents.models import stable_hash
from teamwork_review_agents.orchestrator import CycleSummary, Orchestrator
from teamwork_review_agents.preflight_cache import repository_cache_root
from teamwork_review_agents.preflight_manager import ManualPreflightManager
from teamwork_review_agents.state import StateStore
from teamwork_review_agents.workspace_snapshot import ARCHIVE_FILE_NAME, METADATA_FILE_NAME


def test_numeric_winners_are_per_rule_and_opt_in():
    """版本按数值逐段比较。精确项保留，无版本的通配符目标仅在普通模式下参与。"""

    ci = PreflightConfig(trusted_warmup_branches=["main", "feat/agent-*", "feat/agent-1.*", "release/*"])
    opened = ["feat/agent-1.0.9", "feat/agent-1.0.12", "feat/agent-2.0.0", "release/v9", "release/v10",
              "release/stable", "feat/agent-1.0.13/child"]
    assert not ci.warmup_latest_version_only
    assert set(ci.warmup_targets(opened)) == {"main", *opened[:-1]}
    ci.warmup_latest_version_only = True
    assert ci.warmup_targets(opened) == {
        "main": set(), "feat/agent-1.0.12": {"feat/agent-1.*"}, "feat/agent-2.0.0": {"feat/agent-*"},
        "release/v10": {"release/*"},
    }
    assert ci.warmup_targets(opened[:2]) == {
        "main": set(), "feat/agent-1.0.12": {"feat/agent-1.*", "feat/agent-*"},
    }


@pytest.fixture
def warmup(tmp_path, monkeypatch, snapshot_factory):
    """使用临时 Git 远端、真实 SQLite、两种归档与独立 CI 执行器。"""

    origin = tmp_path / "origin"
    origin.mkdir()

    def git(*args):
        """构造独立的版本分支，无须访问真实仓库。"""

        subprocess.run(["git", "-C", str(origin), "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "初始版本")
    config = parse_config_data({
        "database": {"path": str(tmp_path / "state.db")},
        "providers": {"gh": {"kind": "github", "base_url": "https://api.github.com", "token_env": "GITHUB_TOKEN"}},
        "repositories": [{
            "id": "demo", "provider": "gh", "project": "owner/demo", "workspace": str(tmp_path / "base"),
            "environment": {"GITHUB_TOKEN": {"value": "test-credential"}},
            "preflight": {
                "enabled": True, "trusted_warmup_branches": ["feat/agent-*"], "warmup_latest_version_only": True,
                "snapshot_enabled": True, "snapshot_paths": ["deps"], "runtime_cache_paths": ["tools"],
                "prepare_steps": [{"name": "安装", "command": [sys.executable, "-c",
                    "from pathlib import Path; Path('deps').mkdir(); Path('deps/a').write_text('v')"]}],
                "steps": [{"name": "检查", "command": [sys.executable, "-c",
                    "from pathlib import Path; assert not Path('broken').exists(); "
                    "Path('tools').mkdir(exist_ok=True); Path('tools/b').write_text('ok')"]}],
            },
        }],
    }, tmp_path / "config.yaml")
    repo = config.repositories[0]
    repo.clone_url = str(origin)
    store = StateStore(config.database.path)
    store.initialize()
    root = repository_cache_root(config, repo)
    manager = ManualPreflightManager(SimpleNamespace(config=config, store=store))
    monkeypatch.setattr("teamwork_review_agents.preflight_manager._has_open_target", AsyncMock(return_value=True))

    def add(number, *, broken=False):
        """模拟扫描发现开放请求，旧目标依然保持开放。"""

        name = f"feat/agent-1.0.{number}"
        git("checkout", "-qB", name, "main")
        (origin / "requirements.txt").write_text(name)
        if broken:
            (origin / "broken").touch()
        git("add", ".")
        git("commit", "-qm", name)
        store.save_snapshot_and_events(
            snapshot_factory(provider="gh", number=number, target_branch=name), [], warmup_policy=repo.preflight,
        )
        return name

    def close(number, state="merged"):
        """只改变请求状态，模拟新版不再有开放目标，旧版仍有请求。"""

        snapshot = store.load_snapshot(f"{repo.id}:{number}")
        store.save_snapshot_and_events(snapshot.model_copy(update={"state": state}), [], warmup_policy=repo.preflight)

    async def tick():
        """推进到下一次空闲探测，并等到所有锁释放。"""

        manager._next_probe.clear()
        await manager.warm_if_idle()
        await asyncio.gather(*list(manager._tasks.values()))
        return store.list_preflight_runs()

    def archives():
        """仅枚举真实缓存归档，忽略锁文件和使用标记。"""

        return {m.parent for m in (root / "ci-snapshots").glob("*/" + METADATA_FILE_NAME)}

    return SimpleNamespace(
        config=config, repo=repo, root=root, store=store, manager=manager, add=add, close=close, tick=tick, archives=archives,
    )


@pytest.mark.parametrize("busy", [False, True])
async def test_replace_after_success_and_retry_when_busy(warmup, busy):
    """忙碌时先保留，空闲后基于已成功的记录补做，不重跑 CI。"""

    w = warmup
    old = w.add(9)
    assert (await w.tick())[0]["status"] == "success"
    previous = w.archives()
    assert len(previous) == 2
    # 模拟升级前只有公共输入指纹、没有分支名的历史归档。
    for folder in previous:
        path = folder / METADATA_FILE_NAME
        data = json.loads(path.read_text())
        assert data.pop("ci_trusted_branch") == old
        path.write_text(json.dumps(data))
    new = w.add(12)
    async with RepositoryCacheUsage(w.root if busy else None):
        runs = await w.tick()
        assert runs[0]["branch"] == new and runs[0]["status"] == "success"
        assert len(runs) == 2
        assert len(w.archives()) == (4 if busy else 2)
    if busy:
        w.manager._probes.clear()
        assert len(await w.tick()) == 2
    assert len(w.archives()) == 2 and not w.archives().intersection(previous)


async def test_failed_warmup_and_failed_archive_keep_old(warmup, monkeypatch):
    """准备成功、正式检查失败，或命令成功但工具归档失败，均不得清除旧版本。"""

    from teamwork_review_agents.ci_snapshot import CISnapshot

    w = warmup
    w.add(9)
    await w.tick()
    previous = w.archives()
    w.add(12, broken=True)
    assert (await w.tick())[0]["status"] == "failure"
    assert previous <= w.archives()
    w.close(12, "closed")
    assert not w.manager._warmup_targets([w.repo])
    # 同一版本重新出现后，失败的预热仍有机会补建。
    w.add(12)
    save = CISnapshot.save

    def fail_runtime(plan, *args):
        """只让工具保存失败，保留已成功的准备快照。"""

        if plan.kind == "runtime":
            raise OSError("写入失败")
        return save(plan, *args)

    with monkeypatch.context() as patch:
        patch.setattr(CISnapshot, "save", fail_runtime)
        assert (await w.tick())[0]["status"] == "success"
        assert previous <= w.archives()
    await w.tick()
    assert not previous.intersection(w.archives())


async def test_version_cleanup_respects_other_rules_keys_and_corruption(warmup):
    """保护其他规则胜者、显式项、默认预热、请求私有缓存和无法确认的目录。"""

    w = warmup
    old = w.add(9)
    await w.tick()
    previous = w.archives()
    new = w.add(12)
    # 容量暂忙，获得切换前同时存在的两份归档。
    async with RepositoryCacheUsage(w.root):
        await w.tick()
    current = w.archives() - previous
    assert len(current) == len(previous) == 2

    def cleanup():
        """直接验证锁内回收逻辑。"""

        return retire_old_warmups(w.config, w.repo, new, w.store, lambda: False)

    ci = w.repo.preflight
    for protected in (old, "feat/agent-1.0.9*"):
        ci.trusted_warmup_branches.append(protected)
        assert cleanup() == 0
        ci.trusted_warmup_branches.pop()
    ci.warmup_latest_version_only = False
    assert cleanup() == 0
    ci.warmup_latest_version_only = True
    archive = next(iter(current)) / ARCHIVE_FILE_NAME
    data = archive.read_bytes()
    archive.write_bytes(b"x" + data[1:])
    assert cleanup() == 0
    archive.write_bytes(data)
    # 即便错误元数据声明了旧分支，也只能回收键能按公共缓存规则精确复算的目录。
    sample = json.loads((next(iter(previous)) / METADATA_FILE_NAME).read_text())
    common = sample["ci_common_key"]
    protected = {common, stable_hash(common, (9, "owner/demo")), stable_hash("unknown")}
    for key in protected:
        folder = w.root / "ci-snapshots" / key
        folder.mkdir()
        (folder / METADATA_FILE_NAME).write_text(json.dumps(dict(sample, fingerprint=key)))
        (folder / ARCHIVE_FILE_NAME).touch()
    # 目录内有非受管文件的旧归档也不可递归删除。
    extra = next(iter(previous)) / "personal.txt"
    extra.write_text("keep")
    assert cleanup() == 1 and extra.exists()
    extra.unlink()
    assert cleanup() == 1
    assert {p.name for p in w.archives()} == protected | {p.name for p in current}


async def test_newer_target_wins_before_claim_and_before_cleanup(warmup):
    """扫描推进时，过时的领取和迟到的成功均不能执行版本切换。"""

    w = warmup
    w.add(9)
    await w.tick()
    previous = w.archives()
    branch = w.add(12)
    async with RepositoryCacheUsage(w.root):
        await w.tick()
    w.add(13)
    w.close(13)
    assert w.store.create_manual_preflight_run(
        run_id="late", repository_id=w.repo.id, config_revision=w.config.revision,
        warmup_branch=branch, require_open_provider=w.repo.provider, warmup_policy=w.repo.preflight,
    ) is None
    assert retire_old_warmups(w.config, w.repo, branch, w.store, lambda: False) == 0
    assert previous <= w.archives()


async def test_merged_latest_version_survives_retention_and_restart(warmup):
    """新版本合并、清理运行记录和缓存、服务重启后，都不能重新预热仍开放的旧分支。"""

    w = warmup
    old = w.add(12)
    await w.tick()
    previous = w.archives()
    newest = w.add(13)
    assert (await w.tick())[0]["branch"] == newest
    assert not previous.intersection(w.archives())
    w.close(13)
    assert w.store.open_target_branches(w.repo.id, w.repo.provider) == [old]
    assert len(await w.tick()) == 2 and not previous.intersection(w.archives())
    cutoff = time.time() + 60
    w.store.prune_run_history(ci_cutoff=cutoff, ci_limit=10, agent_cutoff=cutoff, agent_limit=10, max_attempts=3)
    assert not w.store.list_preflight_runs()
    for folder in w.archives():
        (folder / ARCHIVE_FILE_NAME).unlink()
        (folder / METADATA_FILE_NAME).unlink()
        folder.rmdir()
    restarted = StateStore(w.config.database.path)
    restarted.initialize()
    manager = ManualPreflightManager(SimpleNamespace(config=w.config, store=restarted))
    assert manager._warmup_targets([w.repo]) == []
    w.add(13)
    assert manager._warmup_targets([w.repo]) == [(w.repo, newest)]
    higher = w.add(14)
    assert manager._warmup_targets([w.repo]) == [(w.repo, higher)]


async def test_scan_records_highest_before_idle_probe(warmup, snapshot_factory):
    """通过实际扫描路径模拟忙碌期间新目标出现又合并，未曾启动预热也不能回退。"""

    w = warmup
    scanner = Orchestrator(w.config, recover_interrupted=False)
    old = snapshot_factory(provider="gh", number=12, target_branch="feat/agent-1.0.12")
    new = snapshot_factory(provider="gh", number=13, target_branch="feat/agent-1.0.13")
    provider = SimpleNamespace(name="gh", list_change_request_activities=AsyncMock(return_value=None),
                               list_change_requests=AsyncMock(side_effect=[
                                   [old, new], [new.model_copy(update={"state": "merged"})],
                               ]))
    for batch in ("found", "merged"):
        await scanner._scan_repository(provider, w.repo, batch, CycleSummary())
    assert not w.store.list_preflight_runs()
    assert w.store.open_target_branches(w.repo.id, w.repo.provider) == [old.target_branch]
    assert w.manager._warmup_targets([w.repo]) == []


def test_version_history_is_scoped_and_paused_while_disabled(warmup, snapshot_factory):
    """同名规则在不同仓库独立，重叠规则各自判断，开关关闭期间不读写最高版本。"""

    w = warmup
    ci = w.repo.preflight
    broad, narrow = "feat/agent-*", "feat/agent-1.*"
    ci.trusted_warmup_branches = [broad, narrow]
    old, newer, newest = "feat/agent-1.0.9", "feat/agent-1.0.12", "feat/agent-2.0.0"

    def save(number, target, state="opened", repository="demo"):
        """模拟目标变更，源分支版本和已合并请求不应推进最高版本。"""

        snapshot = snapshot_factory(provider="gh", repository_id=repository, number=number, state=state,
                                    target_branch=target, source_branch="feat/agent-99")
        w.store.save_snapshot_and_events(snapshot, [], warmup_policy=ci)

    def select(repository="demo"):
        """按当前配置从持久化快照中选择。"""

        return w.store.select_warmup_targets(repository, "gh", ci)

    save(1, old)
    save(2, newest)
    save(3, "feat/agent-98", "closed")
    save(1, old, repository="another")
    assert select() == {old: {narrow}, newest: {broad}}
    save(2, newest, "merged")
    assert select() == {old: {narrow}}
    save(4, newer)
    save(4, newer, "merged")
    assert select() == {}
    assert select("another") == {old: {broad, narrow}}
    ci.warmup_latest_version_only = False
    save(5, "feat/agent-9")
    assert set(select()) == {old, "feat/agent-9"}
    save(5, "feat/agent-9", "closed")
    ci.warmup_latest_version_only = True
    assert select() == {}
    ci.trusted_warmup_branches.append(old)
    assert select() == {old: set()}
    save(2, newest)
    assert select() == {old: set(), newest: {broad}}
