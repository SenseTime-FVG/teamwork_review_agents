"""只复建服务已知的 TRA 管理前端，无法证明的文件仍交给完整差异审核。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from .codex_executable import resolve_codex_executable
from .managed_sandbox import wrap_managed_sandbox_command
from .review_materials import review_sha

if TYPE_CHECKING:
    from .model_tools import ModelToolExecutor


DIST = "src/teamwork_review_agents/web/dist"
_UI = Path(__file__).resolve().parents[2] / "ui"
_RECIPE = {"package.json", "package-lock.json", "tsconfig.json", "tsconfig.app.json", "tsconfig.node.json", "vite.config.ts"}
_SOURCE = re.compile(r"src/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.d)?\.(?:ts|tsx|css)")
_ASSET = re.compile(r"assets/index-[a-zA-Z0-9_-]{8,32}\.(?:js|css)")
_LOG = logging.getLogger(__name__)


def _check(ok: bool) -> None:
    """只返回常量错误，避免输出提交内容、路径或工具日志。"""

    if not ok:
        raise ValueError("前端构建证据不完整或不一致")


def _snapshot(tree: str) -> dict[str, tuple[str, int]]:
    """只接受已知前端布局和普通文件。构建入口、额外插件、符号链接等变化均回退。"""

    entries = {}
    for row in tree.rstrip("\0").split("\0"):
        header, path = row.split("\t", 1)
        mode, kind, oid, size = header.split()
        _check(mode == "100644" and kind == "blob" and review_sha(oid) is not None)
        if path.startswith("ui/tests/"):
            continue
        if path.startswith("ui/"):
            name = path[3:]
            _check(name in _RECIPE or name == "index.html" or bool(_SOURCE.fullmatch(name)))
        else:
            _check(path.startswith(DIST + "/"))
            name = path[len(DIST) + 1:]
            _check(name == "index.html" or bool(_ASSET.fullmatch(name)))
        _check(path not in entries)
        entries[path] = (oid, int(size))
    _check(all("ui/" + name in entries for name in _RECIPE | {"index.html"}))
    _check(0 < len(entries) <= 512 and sum(n for _, n in entries.values()) <= 8 * 1024 ** 2)
    return entries


async def _git(executor: ModelToolExecutor, *args: str, stdin: str | None = None) -> str:
    """只读取固定对象，不解析工作区内可能已被命令改写的内容。"""

    command = ["git", "--no-replace-objects", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args]
    launch = executor._wrap(command, environment={**executor.environment, "GIT_NO_LAZY_FETCH": "1"})
    result = await executor._run_process(
        launch, cwd=executor.repository.workspace, timeout_seconds=10, input_text=stdin, strict_utf8=True,
    )
    _check(not result["exit_code"] and not result["timed_out"] and not result["truncated"])
    return result["stdout"]


async def _blobs(executor: ModelToolExecutor, entries: dict[str, tuple[str, int]]) -> dict[str, bytes]:
    """一次取回所需的 UTF-8 文件，严格校验每个对象的边界与顺序。"""

    batch = "".join(oid + "\n" for oid, _ in entries.values())
    data = (await _git(executor, "cat-file", "--batch", stdin=batch)).encode()
    pos = 0
    files = {}
    for path, (oid, size) in entries.items():
        header = f"{oid} blob {size}\n".encode()
        _check(data.startswith(header, pos))
        pos += len(header)
        files[path] = data[pos:pos + size]
        pos += size
        _check(data[pos:pos + 1] == b"\n")
        pos += 1
    _check(pos == len(data))
    return files


def _prepare(root: Path, files: dict[str, bytes]) -> Path:
    """只使用服务安装目录的构建配方和依赖，不安装包、不运行仓库脚本。"""

    ui = root / "ui"
    ui.mkdir()
    for name in _RECIPE:
        trusted = (_UI / name).read_bytes()
        _check(files["ui/" + name] == trusted)
        (ui / name).write_bytes(trusted)
    for path, data in files.items():
        if path.startswith("ui/src/") or path == "ui/index.html":
            target = root / path
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(data)
    (ui / "node_modules").symlink_to(_UI / "node_modules", target_is_directory=True)
    return ui


def _compare(root: Path, files: dict[str, bytes]) -> dict[str, str]:
    """两端各自比对完整输出集合，遗漏、多余或任何字节不同均不能省略。"""

    dist = root / DIST
    expected = {name[len(DIST) + 1:]: data for name, data in files.items() if name.startswith(DIST + "/")}
    _check(len(expected) == 3 and "index.html" in expected and dist.is_dir() and not dist.is_symlink())
    actual = set()
    for path in dist.rglob("*"):
        _check(not path.is_symlink())
        if path.is_dir():
            continue
        name = path.relative_to(dist).as_posix()
        _check(path.is_file() and name in expected and path.stat().st_size == len(expected[name]))
        _check(path.read_bytes() == expected[name])
        actual.add(name)
    _check(actual == set(expected))
    return {name: hashlib.sha256(content).hexdigest() for name, content in expected.items()}


async def _reproduce(executor: ModelToolExecutor, files: dict[str, bytes]) -> dict[str, str]:
    """在断网临时工作区构建，不带 Agent 环境、平台凭据或 PR 的 node_modules。"""

    node = shutil.which("node")
    vite = _UI / "node_modules/vite/bin/vite.js"
    _check(bool(node) and vite.is_file())
    with tempfile.TemporaryDirectory(prefix="tra-verify-") as directory:
        root = Path(directory).resolve()
        ui = _prepare(root, files)
        (root / ".codex").mkdir()
        # 使用全新的临时主目录，禁止加载用户级环境和原仓库的 .env。
        environment = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(root),
                       "TMPDIR": str(root), "CODEX_HOME": str(root / ".codex"), "CI": "true"}
        agent = executor.agent.model_copy(update={"network_access": False, "network_domains": []})
        launch = wrap_managed_sandbox_command(
            codex_binary=resolve_codex_executable(executor.config.runtime.codex_binary),
            workspace=root, agent=agent, environment=environment,
            inner_command=[node, str(vite), "build", str(ui), "--configLoader", "runner"],
        )
        result = await executor._run_process(launch, cwd=root, timeout_seconds=20)
        _check(result["exit_code"] == 0 and not result["timed_out"])
        return _compare(root, files)


async def _verify(executor: ModelToolExecutor, source: str, target: str) -> dict | None:
    """三点差异的旧端是合并基点。多基点、仅改输出或任一端无法复建时保留全部正文。"""

    base = review_sha((await _git(executor, "merge-base", "--all", target, source)).strip())
    _check(base is not None)
    trees = [_snapshot(await _git(executor, "ls-tree", "-rlz", ref, "--", "ui", DIST)) for ref in (base, source)]
    changed = {path for path in trees[0].keys() | trees[1].keys() if trees[0].get(path) != trees[1].get(path)}
    if not any(p.startswith(DIST + "/") for p in changed):
        return None
    _check(any(p.startswith("ui/src/") or p == "ui/index.html" for p in changed))
    # 串行执行两次构建，避免大 PR 短时间内占用多个构建进程。
    old, new = [await _reproduce(executor, await _blobs(executor, tree)) for tree in trees]
    return {"directory": DIST, "merge_base": base, "head": source, "base_sha256": old, "head_sha256": new,
            "verification": "两端独立离线复建，路径与内容逐字节一致。仅省略已验证产物正文，仍需审核源码、构建关系和影响。"}


async def verified_ui_build(executor: ModelToolExecutor) -> dict | None:
    """仅服务自有的 GitHub 工程和已有受限可写沙盒适用，失败绝不影响普通审核。"""

    repo, context = executor.repository, executor.context
    provider = executor.config.providers.get(repo.provider)
    if (sys.platform not in ("darwin", "linux") or not executor.managed_sandbox
            or executor.agent.sandbox != "workspace-write" or not provider or provider.kind != "github"
            or provider.base_url.rstrip("/") != "https://api.github.com"
            or repo.project.lower() != "sensetime-fvg/teamwork_review_agents"
            or not context.event or context.event.repository_id != repo.id):
        return None
    source, target = review_sha(context.event.current_snapshot.head_sha), review_sha(context.review_target_sha)
    if not source or not target:
        return None
    try:
        return await asyncio.wait_for(_verify(executor, source, target), timeout=45)
    except Exception as exc:
        # 取消信号必须向上传递。普通失败只记类型，不记录构建输出或仓库内容。
        _LOG.info("前端产物校验未通过，恢复完整差异审核（%s）", type(exc).__name__)
        return None
