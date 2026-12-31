"""本地 CI 的依赖产物快照，与 Agent 工作区及其他合并请求隔离。"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import AgentWorkspaceConfig, AgentWorkspacePrepareStepConfig, AppConfig, RepositoryConfig
from .filesystem import temporary_directory
from .models import stable_hash
from .preflight_cache import repository_cache_root
from .subprocess_utils import resolve_ci_executable
from .workspace_python import relocate_python_script_paths
from .workspace_snapshot import (
    WorkspaceSnapshotCancelled, WorkspaceSnapshotError, _dependency_descriptors, _hash_file, _read_metadata,
    create_workspace_snapshot, invalidate_workspace_snapshot, restore_workspace_snapshot,
    workspace_preparation_signature,
)


def _checked_directory(workspace: Path, name: str) -> Path:
    """拒绝工作区中指向其他位置的目录，包含路径中间的符号链接。"""

    path = workspace / name
    if path.resolve() != path or path.is_symlink():
        raise WorkspaceSnapshotError("快照目录不能经过符号链接")
    return path


def _cache_signature(
    repository: RepositoryConfig, workspace: Path, environment: dict[str, str],
    variables: dict[str, str], runtime: bool,
) -> tuple[RepositoryConfig, str]:
    """不依赖检出内容的配置及工具版本签名，用于快速复核同一提交。"""

    ci = repository.preflight
    paths = ci.runtime_cache_paths if runtime else ci.snapshot_paths
    steps = [*ci.prepare_steps, *ci.steps] if runtime else ci.prepare_steps
    # 使用归档器已有的 Python 入口白名单和脚本重定位校验。
    venv = next((name for name in paths if Path(name).name in {".venv", "venv"}), None)
    preparation = AgentWorkspaceConfig(
        prepare_steps=[AgentWorkspacePrepareStepConfig(**step.model_dump()) for step in steps],
        python_venv=venv,
    )
    source = repository.model_copy(update={"workspace": workspace, "agent_workspace": preparation})
    step_signature = workspace_preparation_signature(source, environment)
    if runtime:
        # 步骤签名已记录串行声明顺序。并行时还要按调度器的实际依赖区分工具安装顺序。
        parallel = None
        if ci.parallel_enabled:
            parallel = {
                "max_parallel_steps": ci.max_parallel_steps,
                "dependencies": {name: sorted(required) for name, required in ci.check_dependencies().items()},
            }
        signature = stable_hash("ci-runtime-v2", step_signature, paths, variables, parallel)
    else:
        signature = stable_hash("ci-snapshot-v2", step_signature, paths, variables)
    return source, signature


@dataclass(frozen=True)
class WarmupCacheHint:
    """只记住输入摘要及候选归档位置，不保留配置对象、凭据或历史工作树。"""

    runtime: bool
    signature: str
    paths: tuple[Path, ...]

    def available(self, artifacts: dict[str, dict[str, str]] | None = None) -> bool:
        """可选核对成功运行实际用过的归档，不能把只有准备成功的快照当作预热成功。"""

        for path in self.paths:
            metadata = None if path.is_symlink() else _read_metadata(path)
            if not metadata:
                continue
            if artifacts is None:
                return True
            record = artifacts.get("runtime" if self.runtime else "snapshot", {})
            if record.get("key") == path.name and record.get("sha256") == metadata.get("sha256"):
                return True
        return False

    def current(
        self, repo: RepositoryConfig, environment: dict[str, str], variables: dict[str, str],
        artifacts: dict[str, dict[str, str]] | None = None,
    ) -> bool:
        """程序更新、CI 变量变化或容量淘汰均需要重新探测。"""

        _, signature = _cache_signature(repo, repo.workspace, environment, variables, self.runtime)
        return self.signature == signature and self.available(artifacts)


@dataclass
class CISnapshot:
    """默认分支、可信目标分支及各 PR 分开写入，最后一个键是唯一写入目标。"""

    config: AppConfig
    repository: RepositoryConfig
    root: Path
    signature: str
    keys: tuple[str, ...]
    paths: tuple[str, ...]
    kind: str
    reason: str = ""
    trusted_key: str | None = None
    trusted_branch: str | None = None
    # 只记录确实恢复或发布成功的归档，不以计划中的候选键证明预热完成。
    artifact: dict[str, str] | None = None

    @classmethod
    def plan(
        cls, config: AppConfig, repository: RepositoryConfig, cwd: Path, environment: dict[str, str],
        variables: dict[str, str], scope: tuple[int, str | None] | None, cancelled: Callable[[], bool],
        *, runtime: bool = False, target_branch: str | None = None, probe: bool = False,
    ) -> CISnapshot:
        """检查产物目录未被源码占用，用当前检出的依赖输入和工具版本计算指纹。"""

        workspace = cwd.resolve()
        ci = repository.preflight
        # 正式脚本产生的工具只能在准备之后恢复，使用单独的键，保留相同的隔离和容量约束。
        paths = ci.runtime_cache_paths if runtime else ci.snapshot_paths
        steps = [*ci.prepare_steps, *ci.steps] if runtime else ci.prepare_steps
        for name in paths:
            if _checked_directory(workspace, name).exists():
                raise WorkspaceSnapshotError("快照目录已存在，保留检出的文件")
            if runtime and not probe:
                # 不能在安装命令之前创建只有工具子目录的空壳虚拟环境，uv 会拒绝使用。
                for parent in Path(name).parents:
                    if parent.name in {".venv", "venv"} and not (workspace / parent / "pyvenv.cfg").is_file():
                        raise WorkspaceSnapshotError("请先在 CI 准备步骤中创建 Python 虚拟环境")
        descriptors = _dependency_descriptors(workspace, cancelled)
        inputs = set(ci.runtime_cache_inputs if runtime else ci.snapshot_inputs)
        if runtime and ci.snapshot_enabled:
            # 准备步骤的额外输入也可能改变后续工具安装的结果。
            inputs.update(ci.snapshot_inputs)
        if not descriptors and not inputs:
            raise WorkspaceSnapshotError("未发现依赖清单，请指定快照输入文件")
        # 只有依赖快照会跳过准备命令。可执行文件按实际启动路径定位，不受普通参数长度限制。
        programs = set()
        for step in steps:
            if not runtime:
                program = Path(resolve_ci_executable(step.command[0], workspace, environment))
                if not program.is_absolute() or not program.is_file() or not os.access(program, os.X_OK):
                    raise WorkspaceSnapshotError("无法确认准备程序可执行")
                if program.is_relative_to(workspace):
                    programs.add(program.relative_to(workspace).as_posix())
            # 解释器读取的脚本只需参与内容校验，内嵌 shell 依赖可通过额外输入声明。
            for arg in step.command:
                path = Path(arg)
                if not path.is_absolute() and ".." not in path.parts and len(arg) < 240 and (workspace / path).is_file():
                    inputs.add(path.as_posix())
        extra = {}
        for name in sorted(inputs | programs):
            path = workspace / name
            if path.resolve() != path or not path.is_file():
                raise WorkspaceSnapshotError("快照输入文件缺失或经过符号链接")
            digest = _hash_file(path, cancelled)
            if name in programs:
                # 不能用 Windows 模拟的 POSIX 权限位证明仓库程序可启动。
                mode = path.stat().st_mode
                if os.name != "posix" or not stat.S_ISREG(mode) or not mode & 0o111:
                    raise WorkspaceSnapshotError("无法确认仓库准备程序的执行权限")
                extra[name] = (digest, stat.S_IFMT(mode), mode & 0o111)
            else:
                extra[name] = digest
        source, signature = _cache_signature(repository, workspace, environment, variables, runtime)
        common = stable_hash(signature, descriptors, extra)
        keys = (common,)
        trusted = None
        if ci.trusts_warmup_branch(target_branch):
            trusted = stable_hash("ci-trusted-v1", common, target_branch)
            keys += (trusted,)
        elif target_branch is not None and scope is None:
            raise WorkspaceSnapshotError("可信预热分支已停用")
        if scope is not None:
            # 即使来自同仓库同名源分支，事件也只能写请求专属缓存。
            keys += (stable_hash(common, scope),)
        root = repository_cache_root(config, repository) / "ci-snapshots"
        if root.is_symlink():
            raise WorkspaceSnapshotError("CI 快照根目录不能是符号链接")
        return cls(config, source, root, signature, keys, tuple(paths), "runtime" if runtime else "snapshot",
                   trusted_key=trusted, trusted_branch=target_branch if trusted and scope is None else None)

    def warmup_hint(self) -> WarmupCacheHint:
        """已核对远端提交及配置时，可复用这次解析出的目录。"""

        return WarmupCacheHint(self.kind == "runtime", self.signature, tuple(self.root / key for key in self.keys))

    def _miss_reason(self) -> str:
        """只检查本地元数据，解释现存归档差异。诊断不参与选键，不读取其他请求的产物。"""

        matching_kind = False
        matching_signature = False
        try:
            for path in self.root.iterdir():
                if path.name.startswith(".") or path.is_symlink() or not path.is_dir():
                    continue
                meta = _read_metadata(path)
                if not meta or meta.get("ci_kind") != self.kind:
                    continue
                matching_kind = True
                if meta.get("ci_common_key") == self.keys[0]:
                    return "相同输入仅有其他请求的隔离缓存"
                if meta.get("preparation_signature") == self.signature:
                    matching_signature = True
        except OSError:
            return "没有可用缓存"
        if matching_signature:
            return "现有缓存的依赖清单或脚本输入不同"
        if matching_kind:
            if self.kind == "runtime":
                return "现有缓存的命令、步骤调度、环境或目录配置不同"
            return "现有缓存的命令、环境或目录配置不同"
        return "没有可比对的同类缓存"

    def restore(self, environment: dict[str, str], cancelled: Callable[[], bool]) -> bool:
        """先在同盘空目录校验并解包，再整体移入；失败时撤回已移动的目录。"""

        workspace = self.repository.workspace
        for key in self.keys:
            if (self.root / key).is_symlink():
                raise WorkspaceSnapshotError("CI 快照目录不能是符号链接")
            if not (self.root / key).is_dir():
                continue
            with temporary_directory(prefix="tra-ci-restore-", directory=workspace.parent) as staging:
                staged = self.repository.model_copy(update={"workspace": staging})
                try:
                    metadata = restore_workspace_snapshot(
                        self.config, staged, key, snapshot_root=self.root,
                        ci_kind=self.kind, ci_common_key=self.keys[0],
                        environment=environment, cancel_check=cancelled,
                    )
                    if not metadata:
                        continue
                    names = self.paths
                    if not all(_checked_directory(staging, name).is_dir() for name in names):
                        raise WorkspaceSnapshotError("快照缺少依赖目录")
                except WorkspaceSnapshotCancelled:
                    raise
                except WorkspaceSnapshotError:
                    invalidate_workspace_snapshot(self.config, self.repository, key, snapshot_root=self.root)
                    raise
                moved = []
                try:
                    for name in names:
                        target = _checked_directory(workspace, name)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        (staging / name).rename(target)
                        moved.append(name)
                    if venv := self.repository.agent_workspace.python_venv:
                        relocate_python_script_paths(workspace, venv)
                except Exception:
                    for name in reversed(moved):
                        (workspace / name).rename(staging / name)
                    raise
                self.artifact = {"key": key, "sha256": metadata["sha256"]}
                if key == self.trusted_key:
                    self.reason = "命中可信目标分支预热"
                else:
                    self.reason = "命中默认分支预热" if key == self.keys[0] else "命中本请求缓存"
                return True
        self.reason = self._miss_reason()
        return False

    def save(self, environment: dict[str, str], cancelled: Callable[[], bool]) -> None:
        """只归档指定目录下的文件、空目录及安全的相对链接。"""

        workspace = self.repository.workspace
        paths = []

        def raise_walk_error(error: OSError) -> None:
            """不能把缺少不可读子目录的产物当作完整快照。"""

            raise error

        for name in self.paths:
            directory = _checked_directory(workspace, name)
            if not directory.is_dir():
                raise WorkspaceSnapshotError("准备步骤未生成所需依赖目录")
            paths.append(Path(name))
            for current, dirs, files in os.walk(directory, onerror=raise_walk_error):
                if cancelled():
                    raise WorkspaceSnapshotCancelled("CI 快照创建已取消")
                for child in sorted(dirs + files):
                    if child.lower() == ".git":
                        raise WorkspaceSnapshotError("依赖目录不能包含 Git 元数据")
                    paths.append((Path(current) / child).relative_to(workspace))
        # 准备命令已执行完毕，再次确认写入目标仍在受管目录下。
        if self.root.is_symlink() or (self.root / self.keys[-1]).is_symlink():
            raise WorkspaceSnapshotError("CI 快照目录不能是符号链接")
        metadata = create_workspace_snapshot(
            self.config, self.repository, self.keys[-1], self.signature,
            ci_kind=self.kind, ci_common_key=self.keys[0], ci_trusted_branch=self.trusted_branch,
            environment=environment, cancel_check=cancelled, snapshot_root=self.root, artifact_paths=paths,
        )
        if metadata and metadata.get("sha256"):
            self.artifact = {"key": self.keys[-1], "sha256": metadata["sha256"]}
