"""按 Git 登记和 CI 历史核实异常退出后遗留的临时检出目录。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
import re
import stat
import time
import uuid

from .config import RepositoryConfig
from .filesystem import _is_junction
from .locks import LockTimeoutError, ResourceLease
from .state import StateStore
from .workspace import WorkspaceError, _run_git, repository_git_lock_key, validate_linked_workspace


def preflight_candidates(repository: RepositoryConfig) -> Iterator[Path]:
    """只枚举本仓库 mkdtemp 创建的两类同级目录，仓库名按原文匹配。"""

    source = repository.workspace
    if not source.is_dir() or source.is_symlink() or _is_junction(source.lstat()):
        return
    pattern = re.compile(rf"\.{re.escape(source.name)}\.(?:manual-)?preflight-[a-z0-9_]{{8}}")
    for path in source.parent.iterdir():
        if pattern.fullmatch(path.name):
            yield path


def _plain(path: Path, *, directory: bool = True) -> None:
    """不跟随目录联接、符号链接或异常的元数据文件。"""

    info = path.lstat()
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_size <= 8192
    if not expected or _is_junction(info):
        raise WorkspaceError("CI 临时目录或 Git 登记类型异常")


def _checkout_head(source: Path, path: Path, cutoff: float) -> str:
    """验证双向登记与分离的 HEAD，跳过锁定工作树及包含其他内容的目录。"""

    checkout = path / "checkout"
    for folder in (path, checkout, source, source / ".git", source / ".git/worktrees"):
        _plain(folder)
    if list(path.iterdir()) != [checkout] or max(path.stat().st_mtime, checkout.stat().st_mtime) >= cutoff:
        raise WorkspaceError("CI 目录有额外文件或仍在保留期内")
    pointer = checkout / ".git"
    _plain(pointer, directory=False)
    prefix, _, value = pointer.read_text(encoding="utf-8").strip().partition(": ")
    admin = Path(value)
    if prefix != "gitdir" or not admin.is_absolute() or admin.parent != source / ".git/worktrees":
        raise WorkspaceError("CI 临时检出与基础仓库不匹配")
    _plain(admin)
    if (admin / "locked").exists() or (admin / "locked").is_symlink():
        raise WorkspaceError("Git 工作树已锁定")
    for file in (admin / "gitdir", admin / "HEAD", admin / "commondir"):
        _plain(file, directory=False)
    if Path((admin / "gitdir").read_text(encoding="utf-8").strip()) != pointer:
        raise WorkspaceError("Git 反向登记不匹配")
    head = (admin / "HEAD").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head):
        raise WorkspaceError("CI 工作树未处于分离提交状态")
    validate_linked_workspace(source, checkout, timeout_seconds=30)
    return head


async def recover_preflight(
    store: StateStore, repository: RepositoryConfig, path: Path, retention_days: int,
    interrupted: Callable[[], bool],
) -> dict:
    """清理前持有仓库租约，保护使用中的 CI，仅通过 Git 注销目标工作树。"""

    result = {"path": str(path)}
    source = repository.workspace
    cutoff = time.time() - retention_days * 86400
    try:
        # 入口再次限定范围，避免把名称相似的普通工作树当成 CI。
        if path not in preflight_candidates(repository) or path.lstat().st_mtime >= cutoff:
            raise WorkspaceError("不属于待回收的过期 CI 目录")
        async with ResourceLease(
            store, [repository_git_lock_key(repository)], f"preflight-cleanup:{uuid.uuid4()}",
            ttl_seconds=120, timeout_seconds=0,
        ) as lease:
            def perform() -> None:
                """同一仓库的运行中 CI 和未知历史均不能自动删除。"""

                head = _checkout_head(source, path, cutoff)
                if not store.expired_preflight_checkout(repository.id, head, cutoff):
                    raise WorkspaceError("仓库仍有活动 CI 或缺少过期 CI 记录")
                if interrupted() or lease.lost:
                    raise WorkspaceError("清理已中断或仓库使用租约失效")
                _run_git(
                    ["-C", str(source), "worktree", "remove", "--force", str(path / "checkout")],
                    timeout_seconds=60, operation="清理过期 CI 临时工作树",
                )
                # 只允许移除空父目录，不递归删除检查后新增的内容。
                path.rmdir()

            await asyncio.to_thread(perform)
        result.update(status="removed", reason="已回收过期 CI 工作区")
    except LockTimeoutError:
        result.update(status="skipped", reason="基础仓库正在使用")
    except WorkspaceError as exc:
        result.update(status="skipped", reason=str(exc))
    except Exception as exc:
        result.update(status="failed", reason=f"CI 工作区回收失败（{type(exc).__name__}）")
    return result
