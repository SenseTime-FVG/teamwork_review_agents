"""版本预热成功后的公共归档回收，不涉及请求私有缓存和共享下载目录。"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from .config import AppConfig, RepositoryConfig, warmup_version
from .dependency_cache import _plain_directory
from .filesystem import remove_tree
from .models import stable_hash
from .preflight_cache import repository_cache_root
from .state import StateStore
from .workspace_snapshot import (
    ARCHIVE_FILE_NAME, METADATA_FILE_NAME, _hash_file, _read_metadata, _snapshot_lock,
)


def _metadata(directory: Path) -> dict | None:
    """只接受受管目录和普通元数据、归档文件，重新计算目录键前不信任分支标记。"""

    if not re.fullmatch(r"[0-9a-f]{64}", directory.name):
        return None
    try:
        _plain_directory(directory)
        # 目录内有未知文件时保守跳过，不递归删除非归档内容。
        if {item.name for item in directory.iterdir()} != {METADATA_FILE_NAME, ARCHIVE_FILE_NAME}:
            return None
        for name in (METADATA_FILE_NAME, ARCHIVE_FILE_NAME):
            path = directory / name
            if path.is_symlink() or not path.is_file():
                return None
        metadata = _read_metadata(directory)
    except (OSError, ValueError):
        return None
    if not metadata or metadata.get("ci_kind") not in ("runtime", "snapshot"):
        return None
    common = metadata.get("ci_common_key")
    if not isinstance(common, str) or not re.fullmatch(r"[0-9a-f]{64}", common):
        return None
    return metadata


def _owner(path: Path, previous: set[str]) -> str | None:
    """新版读取分支标记，旧版仅用历史分支反查精确键。默认公共键和私有键均不命中。"""

    metadata = _metadata(path)
    if not metadata or metadata["ci_common_key"] == path.name:
        return None
    branch = metadata.get("ci_trusted_branch")
    names = previous if branch is None else [branch]
    for name in names:
        if isinstance(name, str) and stable_hash("ci-trusted-v1", metadata["ci_common_key"], name) == path.name:
            return name
    return None


def _verified(root: Path, repository: RepositoryConfig, branch: str, artifacts: dict,
              cancelled: Callable[[], bool]) -> bool:
    """所有启用的缓存都必须有本次成功使用的公共键和可复核的实际内容。"""

    ci = repository.preflight
    for kind, enabled in (("snapshot", ci.snapshot_enabled), ("runtime", ci.runtime_cache_paths)):
        if not enabled:
            continue
        record = artifacts.get(kind) or {}
        key = record.get("key")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            return False
        directory = root / key
        metadata = _metadata(directory)
        if not metadata or metadata["ci_kind"] != kind:
            return False
        common = metadata["ci_common_key"]
        if key not in (common, stable_hash("ci-trusted-v1", common, branch)):
            return False
        archive = directory / ARCHIVE_FILE_NAME
        if (metadata.get("sha256") != record.get("sha256") or metadata.get("size_bytes") != archive.stat().st_size
                or _hash_file(archive, cancelled) != record.get("sha256")):
            return False
    return True


def retire_old_warmups(
    config: AppConfig, repository: RepositoryConfig, branch: str, store: StateStore,
    cancelled: Callable[[], bool],
) -> int:
    """调用方持有仓库独占锁。摘要计算后再复核目标，防止旧任务迟到时误删。"""

    ci = repository.preflight
    version = warmup_version(branch)
    if (not ci.warmup_latest_version_only or not version or not ci.cache_enabled
            or not (ci.snapshot_enabled or ci.runtime_cache_paths) or cancelled()):
        return 0
    root = repository_cache_root(config, repository) / "ci-snapshots"
    _plain_directory(root.parent)
    _plain_directory(root)
    with _snapshot_lock(root, cancelled):
        def targets() -> dict[str, set[str]]:
            """在读取大归档前后分别核对，避免为不相干的旧分支反复计算摘要。"""

            return ci.warmup_targets(store.open_target_branches(repository.id, repository.provider))

        selected = targets()
        rules = selected.get(branch)
        if not rules:
            return 0
        previous = store.previous_warmup_branches(repository.id)
        candidates = []
        for path in root.iterdir():
            owner = _owner(path, previous)
            # 重叠规则选出的其他最高版本和精确项都保留。
            if not owner or owner in selected or not any(ci.matches_warmup_branch(rule, owner) for rule in rules):
                continue
            old_version = warmup_version(owner)
            if old_version and old_version < version:
                candidates.append((path, owner))
        if not candidates:
            return 0
        artifacts = store.warmup_artifacts(repository.id, branch)
        if not artifacts or not _verified(root, repository, branch, artifacts, cancelled):
            return 0
        if targets() != selected:
            return 0
        removed = 0
        for path, owner in candidates:
            if cancelled() or _owner(path, previous) != owner:
                continue
            remove_tree(path)
            removed += 1
        return removed
