"""用临时 Git 提交和离线构建替身验证生成物的覆盖范围，不安装依赖或访问网络。"""

import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from teamwork_review_agents import review_artifacts as artifacts
from teamwork_review_agents.environment import SecretRedactor
from teamwork_review_agents.review_progress import ReviewProgress
from teamwork_review_agents.subprocess_utils import ProcessLaunch
from teamwork_review_agents.tool_results import ToolResultStore
from test_agent_acceleration import _reader, git, remote


def _write_dist(root, value):
    """模拟输出文件名随源码变化的构建，保留一个不变的文件。"""

    dist = root / artifacts.DIST
    (dist / "assets").mkdir(exist_ok=True, parents=True)
    (dist / "index.html").write_bytes(b"index:" + value)
    (dist / "assets/index-12345678.css").write_bytes(b"css")
    (dist / ("assets/index-" + value.decode() + ".js")).write_bytes(b"compiled:" + value)


@pytest.fixture
def project(configured_app_factory, snapshot_factory, remote, tmp_path, monkeypatch):
    """只替换构建进程和外层沙盒启动，保留实际 Git 快照、校验、差异与页回执。"""

    root, _ = remote
    ui = root / "ui"
    (ui / "src").mkdir(parents=True)
    trusted = tmp_path / "installed-ui"
    trusted.mkdir()
    for name in artifacts._RECIPE:
        (trusted / name).write_bytes(b"trusted")
        (ui / name).write_bytes(b"trusted")
    (ui / "index.html").write_bytes(b"entry")
    (ui / "src/main.ts").write_bytes(b"previous")
    _write_dist(root, b"previous")
    git(root, "add", ".")
    git(root, "commit", "-m", "base")
    base = git(root, "rev-parse", "HEAD")
    (ui / "src/main.ts").write_bytes(b"modified")
    (root / artifacts.DIST / "assets/index-previous.js").unlink()
    _write_dist(root, b"modified")
    (root / "other.txt").write_text("must remain")
    (trusted / "node_modules/vite/bin").mkdir(parents=True)
    (trusted / "node_modules/vite/bin/vite.js").touch()
    monkeypatch.setattr(artifacts, "_UI", trusted)
    monkeypatch.setattr(artifacts, "resolve_codex_executable", lambda _: "codex")
    monkeypatch.setattr(artifacts, "shutil", SimpleNamespace(which=lambda _: "node"))
    builds = []

    def launch(**kwargs):
        """不实际启动构建程序，核实其环境隔离。"""

        assert not kwargs["agent"].network_access
        assert "GITHUB_TOKEN" not in kwargs["environment"]
        return ProcessLaunch(["fake-build"], kwargs["environment"])

    def commit():
        """冻结两端提交后改动工作区，保证校验不受工作区状态影响。"""

        git(root, "add", ".")
        git(root, "commit", "-m", "source")
        head = git(root, "rev-parse", "HEAD")
        (ui / "src/main.ts").write_text("dirty")
        reader = _reader(configured_app_factory(), snapshot_factory, root, head, base)
        reader.repository.project = "SenseTime-FVG/teamwork_review_agents"
        reader.agent.sandbox = "workspace-write"
        reader.managed_sandbox = True
        reader.environment["GITHUB_TOKEN"] = "private-token"
        monkeypatch.setattr(reader, "_wrap", lambda cmd, environment: ProcessLaunch(cmd, environment))
        original = reader._run_process

        async def run(command, **kwargs):
            """从临时目录中实际提取的源码生成结果，不依赖测试期望中的产物。"""

            if command.command != ["fake-build"]:
                return await original(command, **kwargs)
            cwd = kwargs["cwd"]
            builds.append(cwd)
            _write_dist(cwd, (cwd / "ui/src/main.ts").read_bytes())
            return {"exit_code": 0, "timed_out": False}

        monkeypatch.setattr(reader, "_run_process", run)
        return reader

    monkeypatch.setattr(artifacts, "wrap_managed_sandbox_command", launch)
    return root, commit, builds


async def _page(reader, tmp_path):
    """走真实托管审核入口，只在本轮临时目录里存放数据。"""

    redactor = SecretRedactor(())
    state = ReviewProgress(reader.context, redactor, 120 * 1024)
    try:
        return await state.execute({"action": "next"}, reader, ToolResultStore(tmp_path, redactor))
    finally:
        state.close()


@pytest.mark.skipif(artifacts.sys.platform not in ("linux", "darwin"), reason="无离线复建支持时保留完整差异")
async def test_verified_both_sides_keep_all_source(project, tmp_path):
    """改名的旧、新产物都要复建，第三方文本与真实源码仍在审核页中。"""

    _, commit, builds = project
    page = await _page(commit(), tmp_path)
    assert len(builds) == 2 and not any(path.exists() for path in builds)
    assert "ui/src/main.ts" in page["diff"] and "must remain" in page["diff"]
    assert "modified" in page["diff"] and "dirty" not in page["diff"]
    assert artifacts.DIST not in page["diff"]
    proof = page["verified_build"]
    assert "assets/index-previous.js" in proof["base_sha256"]
    assert proof["head_sha256"]["assets/index-modified.js"] == hashlib.sha256(b"compiled:modified").hexdigest()


@pytest.mark.parametrize("case", [
    "modified", "deleted", "extra", "recipe", "build_error", "base", "foreign", "read_only", "only_dist", "symlink",
])
async def test_unproven_changes_retain_whole_diff(case, project, tmp_path, monkeypatch):
    """两端任何不一致、不支持的工程、受限权限或构建失败都不允许排除文件。"""

    root, commit, builds = project
    dist = root / artifacts.DIST
    if case == "only_dist":
        (root / "ui/src/main.ts").write_bytes(b"previous")
        (root / "other.txt").unlink()
    elif case == "symlink":
        if artifacts.sys.platform not in ("darwin", "linux"):
            pytest.skip("此平台不启用复建")
        (dist / "index.html").unlink()
        (dist / "index.html").symlink_to("assets/index-modified.js")
    elif case == "modified":
        (dist / "assets/index-modified.js").write_bytes(b"altered")
    elif case == "deleted":
        (dist / "index.html").unlink()
    elif case == "extra":
        (dist / "unrelated.txt").write_text("additional file")
    elif case == "recipe":
        (root / "ui/vite.config.ts").write_text("unexpected build script")
    elif case == "build_error":
        async def error(*args):
            """模拟本机缺少构建依赖。"""
            raise FileNotFoundError
        monkeypatch.setattr(artifacts, "_reproduce", error)
    elif case == "base":
        original = artifacts._compare

        def check(directory, files):
            """只破坏旧端，防止只核实新端就省略删除。"""
            if files["ui/src/main.ts"] == b"previous":
                (directory / artifacts.DIST / "index.html").write_bytes(b"broken")
            return original(directory, files)

        monkeypatch.setattr(artifacts, "_compare", check)
    reader = commit()
    if case == "foreign":
        reader.repository.project = "other/project"
    if case == "read_only":
        reader.agent.sandbox = "read-only"
    page = await _page(reader, tmp_path)
    assert "verified_build" not in page
    assert page["diff"].strip() == git(root, "diff", "--no-renames", "HEAD~...HEAD")
    assert "compiled:previous" in page["diff"] and not any(path.exists() for path in builds)
    if case in ("read_only", "foreign", "extra", "only_dist", "symlink"):
        assert not builds


@pytest.mark.skipif(artifacts.sys.platform not in ("linux", "darwin"), reason="无离线复建支持")
async def test_cancel_during_verification_propagates(project, tmp_path, monkeypatch):
    """取消应传播给审核任务，不能捕获后继续分页。"""

    async def cancel(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(artifacts, "_reproduce", cancel)
    with pytest.raises(asyncio.CancelledError):
        await _page(project[1](), tmp_path)
