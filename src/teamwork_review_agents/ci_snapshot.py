"""本地 CI 的依赖产物快照，与 Agent 工作区及其他合并请求隔离。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import AgentWorkspaceConfig, AgentWorkspacePrepareStepConfig, AppConfig, RepositoryConfig
from .filesystem import temporary_directory
from .models import stable_hash
from .preflight_cache import repository_cache_root
from .workspace_python import relocate_python_script_paths
from .workspace_snapshot import (
    WorkspaceSnapshotCancelled, WorkspaceSnapshotError, _dependency_descriptors, _hash_file,
    create_workspace_snapshot, invalidate_workspace_snapshot, restore_workspace_snapshot,
    workspace_preparation_signature,
)


def _checked_directory(workspace: Path, name: str) -> Path:
    """拒绝工作区中指向其他位置的目录，包含路径中间的符号链接。"""

    path = workspace / name
    if path.resolve() != path or path.is_symlink():
        raise WorkspaceSnapshotError("快照目录不能经过符号链接")
    return path


@dataclass
class CISnapshot:
    """公共快照只由手动默认分支预热写入，PR 使用自己的写入键。"""

    config: AppConfig
    repository: RepositoryConfig
    root: Path
    signature: str
    keys: tuple[str, ...]
    paths: tuple[str, ...]

    @classmethod
    def plan(
        cls, config: AppConfig, repository: RepositoryConfig, cwd: Path, environment: dict[str, str],
        variables: dict[str, str], scope: tuple[int, str | None] | None, cancelled: Callable[[], bool],
        *, runtime: bool = False,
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
            if runtime:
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
        # 命令参数直接引用的安装脚本也参与失效判断，内嵌 shell 依赖可通过额外输入声明。
        for step in steps:
            for arg in step.command:
                path = Path(arg)
                if not path.is_absolute() and ".." not in path.parts and len(arg) < 240 and (workspace / path).is_file():
                    inputs.add(path.as_posix())
        extra = {}
        for name in sorted(inputs):
            path = workspace / name
            if path.resolve() != path or not path.is_file():
                raise WorkspaceSnapshotError("快照输入文件缺失或经过符号链接")
            extra[name] = _hash_file(path, cancelled)
        # 使用归档器已有的 Python 入口白名单和脚本重定位校验。
        venv = next((name for name in paths if Path(name).name in {".venv", "venv"}), None)
        preparation = AgentWorkspaceConfig(
            prepare_steps=[AgentWorkspacePrepareStepConfig(**step.model_dump()) for step in steps],
            python_venv=venv,
        )
        source = repository.model_copy(update={"workspace": workspace, "agent_workspace": preparation})
        signature = stable_hash(
            "ci-runtime-v1" if runtime else "ci-snapshot-v1",
            workspace_preparation_signature(source, environment), paths, variables,
        )
        common = stable_hash(signature, descriptors, extra)
        keys = (common, stable_hash(common, scope)) if scope else (common,)
        root = repository_cache_root(config, repository) / "ci-snapshots"
        if root.is_symlink():
            raise WorkspaceSnapshotError("CI 快照根目录不能是符号链接")
        return cls(config, source, root, signature, keys, tuple(paths))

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
                return True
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
        create_workspace_snapshot(
            self.config, self.repository, self.keys[-1], self.signature,
            environment=environment, cancel_check=cancelled, snapshot_root=self.root, artifact_paths=paths,
        )
