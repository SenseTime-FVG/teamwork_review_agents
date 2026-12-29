"""仓库身份与本地目录的可恢复迁移，不改写历史日志和仓库内容。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from .config import AppConfig, RepositoryConfig
from .filesystem import remove_tree
from .models import stable_hash
from .preflight_cache import repository_cache_root
from .repository_archive import archive_repository
from .repository_remote import checked_remote, project_identity, restore_remote, snapshot_remote, sync_remote
from .state import StateStore
from .workspace_snapshot import SNAPSHOT_DIRECTORY_NAME


REPOSITORY_TABLES = (
    "event_inbox",
    "event_receipts",
    "provider_activity_cursors",
    "agent_runs",
    "preflight_runs",
    "preflight_receipts",
    "preflight_checkout_history",
    "preflight_failure_comments",
    "change_request_source_generations",
    "managed_comments",
)


def _atomic_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    """同目录原子替换；恢复日志仅本人可读，其他文件保留原权限。"""

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as file:
            temporary = Path(file.name)
            os.chmod(temporary, mode)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _journal_path(config_path: Path) -> Path:
    """每份配置至多允许一项尚未完成的迁移。"""

    return config_path.with_name(f".{config_path.name}.repository-migration.json")


def has_pending_repository_migration(config_path: Path) -> bool:
    """未完成恢复或清理时不能覆盖恢复日志，也不能继续使用半迁移目录。"""

    return _journal_path(config_path).exists()


def _mapped_path(value: str, moves: list[tuple[Path, Path]]) -> str:
    """只替换完整路径前缀，不误改相似名称或字符串中的仓库 ID。"""

    if not value:
        return value
    path = Path(value)
    for source, target in sorted(
        moves, key=lambda item: len(item[0].parts), reverse=True
    ):
        if path == source or source in path.parents:
            return str(target / path.relative_to(source))
    return value


def _overlaps(left: Path, right: Path) -> bool:
    """判断路径是否重合或互相包含。"""

    return left == right or left in right.parents or right in left.parents


def plan_repository_moves(
    config: AppConfig,
    old: RepositoryConfig,
    new: RepositoryConfig,
    config_path: Path,
    *,
    archive: Path | None = None,
) -> list[tuple[Path, Path]]:
    """规划基础仓库、运行目录和下载缓存，并拒绝覆盖或共享目录。"""

    data = config.database.path.parent.resolve()
    worktrees = data / "worktrees" / stable_hash(old.id)[:16]
    cache = repository_cache_root(config, old)
    next_cache = repository_cache_root(config, new)
    candidates = [
        (old.workspace, archive / "workspace" if archive else new.workspace),
        (worktrees, archive / "worktrees" if archive else data / "worktrees" / stable_hash(new.id)[:16]),
        (cache, archive / "cache" if archive else next_cache),
    ]
    if archive:
        # 切回曾使用过的地址时，也不能恢复该目录遗留的依赖快照。
        if archive.parent.is_symlink() or archive.exists() or archive.is_symlink():
            raise ValueError("归档目录已存在或为链接，无法安全隔离旧项目")
        if cache != next_cache and (next_cache.exists() or next_cache.is_symlink()):
            candidates.append((next_cache, archive / "previous-target-cache"))
    for index, pair in enumerate(candidates):
        if any(
            _overlaps(a.resolve(), b.resolve())
            for other in candidates[index + 1 :]
            for a in pair
            for b in other
        ):
            raise ValueError("基础仓库、运行工作区和缓存目录不能互相包含")
    moves = []
    for source, target in candidates:
        if source.is_symlink() or target.is_symlink():
            raise ValueError("迁移的来源或目标目录不能是符号链接")
        source, target = source.resolve(), target.resolve()
        if source == target:
            continue
        if _overlaps(source, target):
            raise ValueError("迁移的来源与目标目录不能互相包含")
        for protected in (config_path, config.database.path, Path.home()):
            if (
                protected == source
                or source in protected.parents
                or protected == target
                or target in protected.parents
            ):
                raise ValueError("不能迁移包含配置、数据库或用户主目录的路径")
        if target.exists():
            raise ValueError(f"目标目录已存在，不能覆盖或合并：{target}")
        if source.exists() and not source.is_dir():
            raise ValueError(f"来源不是目录：{source}")
        for other in config.repositories:
            if other.id == old.id:
                continue
            other_paths = (
                other.workspace,
                repository_cache_root(config, other),
                data / "worktrees" / stable_hash(other.id)[:16],
            )
            if any(
                _overlaps(path.resolve(), endpoint)
                for path in other_paths
                for endpoint in (source, target)
            ):
                raise ValueError(f"迁移目录与仓库 {other.id} 的目录重叠")
        moves.append((source, target))
    for index, pair in enumerate(moves):
        if any(
            _overlaps(a, b) for other in moves[index + 1 :] for a in pair for b in other
        ):
            raise ValueError("基础仓库、运行工作区和缓存的迁移路径不能互相包含")
    if (old.workspace / ".git").is_file():
        raise ValueError(
            "基础目录是外部 Git worktree，请使用独立克隆作为基础仓库后再迁移"
        )
    if (
        old.workspace.is_dir()
        and not (old.workspace / ".git").is_dir()
        and any(old.workspace.iterdir())
    ):
        raise ValueError("基础目录非空且不是独立 Git 仓库，不能自动搬移其中的文件")
    return moves


def _assert_idle(connection: sqlite3.Connection, old_id: str, new_id: str) -> None:
    """事务内再次检查活动运行、事件和资源租约，避免搬走使用中的文件。"""

    for table, statuses in (
        ("agent_runs", ("queued", "preparing", "running")),
        ("preflight_runs", ("running",)),
        ("event_inbox", ("processing", "triggered")),
    ):
        placeholders = ",".join("?" for _ in statuses)
        if connection.execute(
            f"SELECT 1 FROM {table} WHERE status IN ({placeholders}) LIMIT 1", statuses
        ).fetchone():
            raise ValueError("后台有待执行或运行中的任务，请等待任务完成后再迁移仓库")
    if connection.execute(
        "SELECT 1 FROM resource_locks WHERE expires_at > ? LIMIT 1", (time.time(),)
    ).fetchone():
        raise ValueError("后台仍持有工作资源锁，请等待操作完成后再迁移仓库")
    if old_id != new_id:
        for table in REPOSITORY_TABLES:
            if connection.execute(
                f"SELECT 1 FROM {table} WHERE repository_id = ? LIMIT 1", (new_id,)
            ).fetchone():
                raise ValueError(f"仓库 ID {new_id} 已有关联历史，不能合并")
        if connection.execute(
            "SELECT 1 FROM snapshots WHERE json_extract(payload, '$.repository_id') = ? LIMIT 1",
            (new_id,),
        ).fetchone():
            raise ValueError(f"仓库 ID {new_id} 已有 PR 快照，不能合并")
        if connection.execute(
            "SELECT 1 FROM service_state WHERE state_key=?",
            (f"repository_scan:{new_id}",),
        ).fetchone():
            raise ValueError(f"仓库 ID {new_id} 已有扫描历史，不能合并")


def migrate_repository_state(
    connection: sqlite3.Connection,
    old: RepositoryConfig,
    new: RepositoryConfig,
    moves: list[tuple[Path, Path]],
) -> None:
    """迁移查询关联与当前操作路径，保留事件 ID、运行 ID 和原始审计数据。"""

    old_prefix, new_prefix = f"{old.provider}:{old.id}:", f"{old.provider}:{new.id}:"
    rows = connection.execute(
        """SELECT * FROM agent_runs WHERE repository_id = ? OR event_id IN
        (SELECT event_id FROM event_inbox WHERE repository_id = ?)
        OR substr(resource_key, 1, ?) = ?""",
        (old.id, old.id, len(old_prefix), old_prefix),
    ).fetchall()
    for row in rows:
        key = row["resource_key"]
        if key.startswith(old_prefix):
            key = new_prefix + key[len(old_prefix) :]
        context = json.loads(row["trigger_context"]) if row["trigger_context"] else None
        if context and context.get("repository_id") == old.id:
            context["repository_id"] = new.id
            if row["trigger_source"] == "schedule":
                key = f"schedule:{context['rule_name']}:{new.id}:{context['occurrence_id']}"
        connection.execute(
            "UPDATE agent_runs SET repository_id=?, resource_key=?, workspace_path=?, trigger_context=? WHERE run_id=?",
            (
                new.id,
                key,
                _mapped_path(row["workspace_path"], moves)
                if row["workspace_path"]
                else None,
                json.dumps(context, ensure_ascii=False)
                if context
                else row["trigger_context"],
                row["run_id"],
            ),
        )
    for row in connection.execute(
        "SELECT run_id, cache_path FROM preflight_runs WHERE repository_id=?", (old.id,)
    ).fetchall():
        if row["cache_path"]:
            connection.execute(
                "UPDATE preflight_runs SET cache_path=? WHERE run_id=?",
                (_mapped_path(row["cache_path"], moves), row["run_id"]),
            )
    if old.id == new.id:
        return
    for row in connection.execute(
        "SELECT snapshot_key, payload FROM snapshots WHERE json_extract(payload, '$.repository_id')=?",
        (old.id,),
    ).fetchall():
        payload = json.loads(row["payload"])
        payload["repository_id"] = new.id
        connection.execute(
            "UPDATE snapshots SET snapshot_key=?, payload=? WHERE snapshot_key=?",
            (
                f"{new.id}:{payload['number']}",
                json.dumps(payload, ensure_ascii=False),
                row["snapshot_key"],
            ),
        )
    # 已清理事件的重放候选和诊断上下文也必须切换到新仓库标识。
    for table in ("event_inbox", "event_receipts"):
        for row in connection.execute(
            f"SELECT event_id, payload FROM {table} WHERE repository_id=? AND payload IS NOT NULL", (old.id,)
        ).fetchall():
            payload = json.loads(row["payload"])
            payload["repository_id"] = new.id
            for field in ("old", "new", "current"):
                if (
                    isinstance(payload.get(field), dict)
                    and payload[field].get("repository_id") == old.id
                ):
                    payload[field]["repository_id"] = new.id
            connection.execute(
                f"UPDATE {table} SET payload=? WHERE event_id=?",
                (json.dumps(payload, ensure_ascii=False), row["event_id"]),
            )
    for table in REPOSITORY_TABLES:
        connection.execute(
            f"UPDATE {table} SET repository_id=? WHERE repository_id=?",
            (new.id, old.id),
        )
    connection.execute(
        "UPDATE service_state SET state_key=? WHERE state_key=?",
        (f"repository_scan:{new.id}", f"repository_scan:{old.id}"),
    )


def _validate_metadata_path(path: Path, root: Path) -> None:
    """受管元数据不能经由中间符号链接写到其他目录。"""

    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Git 或快照元数据超出受管目录：{path}")
    for component in (path, *path.parents):
        if component.is_symlink():
            raise ValueError(f"Git 或快照元数据路径不能包含符号链接：{path}")
        if component == root:
            break


def _archived_worktrees(store: StateStore, data: Path) -> list[Path]:
    """只认可已提交的归档，避免把任意外部工作区当作可写目录。"""

    root = data / "repository-archives"
    if not root.is_dir() or root.is_symlink():
        return []
    with store.connect() as connection:
        rows = connection.execute(
            "SELECT payload FROM service_state WHERE state_key GLOB 'repository-migration:*'"
        ).fetchall()
    directories = []
    for row in rows:
        archive = json.loads(row[0]).get("archive")
        if not archive:
            continue
        folder = Path(archive)
        tree = folder / "worktrees"
        if (folder.parent == root and not folder.is_symlink()
                and tree.is_dir() and not tree.is_symlink()):
            directories.append(tree)
    return directories


def _metadata_edits(
    old: RepositoryConfig, moves: list[tuple[Path, Path]], data: Path, cache: Path,
    archives: list[Path],
) -> list[dict[str, Any]]:
    """只修复 Git 管理文件、保留标记和快照元数据，不替换用户文件。"""

    edits: dict[Path, bytes] = {}
    worktrees = data / "worktrees" / stable_hash(old.id)[:16]
    if (
        (old.workspace / ".git").is_symlink()
        or worktrees.is_symlink()
        or cache.is_symlink()
        or (data / "worktrees").is_symlink()
        or (data / "preflight-cache").is_symlink()
    ):
        raise ValueError("仓库管理目录不能是符号链接")
    for marker in worktrees.glob(".*.retained.json"):
        if marker.is_symlink():
            raise ValueError("工作区保留标记不能是符号链接")
        payload = json.loads(marker.read_text(encoding="utf-8"))
        payload["workspace"] = _mapped_path(str(payload["workspace"]), moves)
        edits[marker] = json.dumps(payload, ensure_ascii=False, indent=2).encode()
    admin_root = old.workspace / ".git" / "worktrees"
    if admin_root.is_symlink() or (cache / SNAPSHOT_DIRECTORY_NAME).is_symlink():
        raise ValueError("Git 管理目录和依赖快照目录不能是符号链接")
    for admin in admin_root.glob("*"):
        gitdir = admin / "gitdir"
        if not gitdir.is_file():
            continue
        if admin.is_symlink() or gitdir.is_symlink():
            raise ValueError("Git worktree 管理路径不能是符号链接")
        _validate_metadata_path(gitdir, old.workspace)
        pointer = Path(gitdir.read_text(encoding="utf-8").strip())
        if not pointer.is_absolute():
            pointer = gitdir.parent / pointer
        if pointer.is_symlink():
            raise ValueError("Git worktree 入口不能是符号链接")
        pointer = pointer.resolve()
        if not pointer.exists():
            # 已被外部删除的工作区只修正登记路径，不重新创建其文件。
            edits[gitdir] = (_mapped_path(str(pointer), moves) + "\n").encode()
            continue
        # 归档后的 linked worktree 仍登记在基础仓库中，后续搬迁必须一起修复。
        owner = next((root for root in (worktrees, old.workspace, *archives)
                      if pointer.is_relative_to(root)), None)
        if owner is None:
            raise ValueError(
                f"基础仓库关联了外部 worktree，暂不能迁移：{pointer.parent}"
            )
        _validate_metadata_path(pointer, owner)
        if pointer.name != ".git" or not pointer.is_file():
            raise ValueError(f"Git worktree 登记没有指向有效的 .git 文件：{pointer}")
        entry = pointer.read_text(encoding="utf-8").strip()
        linked_admin = Path(entry.removeprefix("gitdir: "))
        if not linked_admin.is_absolute():
            linked_admin = pointer.parent / linked_admin
        if (
            not entry.startswith("gitdir: ")
            or linked_admin.resolve() != admin.resolve()
        ):
            raise ValueError(f"Git worktree 双向登记不一致，请先修复：{pointer}")
        edits[gitdir] = (_mapped_path(str(pointer), moves) + "\n").encode()
        edits[pointer] = (
            "gitdir: " + _mapped_path(str(admin.resolve()), moves) + "\n"
        ).encode()
    alternates = []
    for workspace in [old.workspace, *worktrees.glob("*")]:
        if workspace.is_symlink() or (workspace / ".git").is_symlink():
            raise ValueError("运行工作区及 Git 管理目录不能是符号链接")
        alternates.append((workspace / ".git" / "objects" / "info" / "alternates", workspace))
    if any(source == old.workspace for source, _ in moves):
        # 归档的共享克隆可能仍从基础仓库读取 Git 对象，只处理引用本次搬迁路径的文件。
        for root in archives:
            alternates.extend((path, root) for path in root.glob("*/.git/objects/info/alternates"))
    for alternate, workspace in alternates:
        if alternate.is_file():
            if alternate.is_symlink():
                raise ValueError("Git 对象引用文件不能是符号链接")
            _validate_metadata_path(alternate, workspace)
            lines = alternate.read_text(encoding="utf-8").splitlines()
            mapped = [_mapped_path(line, moves) for line in lines]
            if mapped != lines:
                edits[alternate] = ("\n".join(mapped) + "\n").encode()
    if moves:
        # 快照中的虚拟环境可能含旧绝对路径，标记失效后让准备步骤重建。
        for path in (cache / SNAPSHOT_DIRECTORY_NAME).glob("*/metadata.json"):
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError("依赖快照元数据不能是符号链接")
            _validate_metadata_path(path, cache)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["invalidated_by_migration"] = True
            edits[path] = json.dumps(payload, ensure_ascii=False, indent=2).encode()
    return [
        {
            "old_path": str(path),
            "new_path": _mapped_path(str(path), moves),
            "before": base64.b64encode(path.read_bytes()).decode(),
            "after": base64.b64encode(content).decode(),
            "mode": path.stat().st_mode & 0o777,
        }
        for path, content in edits.items()
        if path.read_bytes() != content
    ]


def _check_directory(path: Path, identity: list[int]) -> None:
    """改名或移除前确认目录仍属于本次迁移，拒绝跟随替换后的链接。"""

    if path.is_symlink() or not path.is_dir() or _directory_identity(path) != identity:
        raise ValueError(f"仓库目录身份已变化，停止自动迁移：{path}")


def _recover_replacement(replacement: dict[str, Any], committed: bool) -> None:
    """先撤回已发布的新库，再由通用搬迁恢复旧库，跨盘时先找回同盘原件。"""

    workspace = Path(replacement["workspace"])
    staging = Path(replacement["staging"])
    identity = replacement["identity"]
    if committed:
        _check_directory(workspace, identity)
        return
    if workspace.is_symlink():
        raise ValueError("仓库目录已被链接替换，停止自动恢复")
    if workspace.exists() and _directory_identity(workspace) == identity:
        if staging.exists() or staging.is_symlink():
            raise ValueError("新仓库暂存路径已被占用，停止自动恢复")
        os.rename(workspace, staging)
    if replacement.get("retired"):
        retired = Path(replacement["retired"])
        if retired.exists() or retired.is_symlink():
            _check_directory(retired, replacement["original_identity"])
            if workspace.exists():
                raise ValueError("原仓库路径已被占用，停止自动恢复")
            os.rename(retired, workspace)
    if staging.exists() or staging.is_symlink():
        _check_directory(staging, identity)
        remove_tree(staging)


def _finish_journal(
    config_path: Path, journal: dict[str, Any], *, committed: bool
) -> None:
    """根据数据库提交标记完成清理或恢复；重复执行也能安全完成。"""

    replacement = journal.get("replacement")
    if replacement:
        _recover_replacement(replacement, committed)
        if not replacement.get("prepared"):
            # 克隆或再次校验期间未修改原仓库、配置和工作区，不回写可能已变化的旧文件。
            _journal_path(config_path).unlink(missing_ok=True)
            return
    if committed:
        for move in journal["moves"]:
            # 跨盘复制的旧基础库已经让出原路径，提交后只能清理移开的旧目录。
            source = Path(move.get("retired", move["source"]))
            if move["copy"] and source.exists():
                if (
                    source.is_symlink()
                    or _directory_identity(source) != move["source_identity"]
                ):
                    raise ValueError(f"原目录身份已变化，停止清理：{source}")
                target = Path(move["target"])
                if not target.exists() or _directory_identity(target) != move.get(
                    "target_identity"
                ):
                    raise ValueError(f"迁移目标缺失或发生变化，保留原目录：{source}")
                remove_tree(source)
    else:
        if journal.get("remote"):
            restore_remote(journal["remote"], _atomic_write)
        for move in reversed(journal["moves"]):
            source, target = Path(move["source"]), Path(move["target"])
            if not move["exists"]:
                continue
            if move["copy"]:
                if (
                    not source.exists()
                    or _directory_identity(source) != move["source_identity"]
                ):
                    raise ValueError(f"原目录缺失或发生变化，停止自动恢复：{source}")
                if target.exists() and _directory_identity(target) == move.get(
                    "target_identity"
                ):
                    remove_tree(target)
                staging = Path(move["staging"])
                if staging.exists():
                    remove_tree(staging)
            elif target.exists() and not source.exists():
                if (
                    target.is_symlink()
                    or _directory_identity(target) != move["source_identity"]
                ):
                    raise ValueError(f"迁移目标身份已变化，停止自动恢复：{target}")
                os.rename(target, source)
            if (
                not source.exists()
                or _directory_identity(source) != move["source_identity"]
            ):
                raise ValueError(f"无法安全恢复原目录：{source}")
        for edit in journal["edits"]:
            _atomic_write(
                Path(edit["old_path"]), base64.b64decode(edit["before"]), edit["mode"]
            )
        # 远端抓取可能持续较久。仅恢复本次已发布的配置，保留并发的手工编辑。
        if (not (journal.get("remote") or replacement) or not config_path.exists()
                or hashlib.sha256(config_path.read_bytes()).hexdigest() == journal["config_after_digest"]):
            _atomic_write(
                config_path,
                base64.b64decode(journal["config_before"]),
                journal["config_mode"],
            )
        if journal.get("archive"):
            # 旧目录、Git 和配置均已恢复，主库未提交，仅清理本次事务的归档文件。
            archive = Path(journal["archive"])
            for suffix in ("", "-journal"):
                (archive / f"history.sqlite3{suffix}").unlink(missing_ok=True)
        for parent in reversed(journal["parents"]):
            try:
                Path(parent).rmdir()
            except (FileNotFoundError, OSError):
                # 不删除并发用户操作创建的内容，只清理本次创建的空父目录。
                pass
    _journal_path(config_path).unlink(missing_ok=True)


def _directory_identity(path: Path) -> list[int]:
    """用目录对象身份区分本次复制结果与并发创建的同名目录。"""

    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def _needs_copy(source: Path, parent: Path) -> bool:
    """只有跨文件系统才复制，普通改名不产生第二份仓库。"""

    return source.exists() and source.stat().st_dev != parent.stat().st_dev


def recover_repository_migration(config_path: Path) -> None:
    """启动时优先恢复中断的迁移，再加载配置或恢复后台任务。"""

    path = _journal_path(config_path)
    if not path.exists():
        return
    journal = json.loads(path.read_text(encoding="utf-8"))
    with StateStore(journal["database"]).connect() as connection:
        committed = (
            connection.execute(
                "SELECT 1 FROM service_state WHERE state_key=?", (journal["marker"],)
            ).fetchone()
            is not None
        )
    _finish_journal(config_path, journal, committed=committed)


def migrate_repository(
    *,
    config_path: Path,
    store: StateStore,
    config: AppConfig,
    old: RepositoryConfig,
    new: RepositoryConfig,
    content: bytes,
    revision: str,
    masked_content: str,
    source: str,
    remote_config: AppConfig | None = None,
) -> None:
    """在单个数据库事务与持久恢复日志保护下迁移仓库。"""

    if has_pending_repository_migration(config_path):
        raise ValueError("上一次仓库迁移尚未恢复，请重启服务完成恢复后再操作")
    data = config.database.path.parent.resolve()
    archive = None
    remote = None
    if remote_config:
        remote = checked_remote(remote_config, new, old)
        if old.id != new.id or old.workspace != new.workspace:
            raise ValueError("远端变更与仓库 ID 或目录迁移请分开保存")
        if any(other.id != old.id and _overlaps(old.workspace, other.workspace) for other in config.repositories):
            raise ValueError("基础仓库与其他仓库目录重叠，不能切换远端")
        if project_identity(config, old) != project_identity(remote_config, new):
            archive = data / "repository-archives" / f"{stable_hash(old.id)[:16]}-{uuid.uuid4().hex}"
    moves = plan_repository_moves(config, old, new, config_path, archive=archive)
    def metadata_edits() -> list[dict[str, Any]]:
        """读取本次搬迁会改写的 Git 登记和工作区标记，供网络操作之后再次比对。"""

        return _metadata_edits(old, moves, data, repository_cache_root(config, old), _archived_worktrees(store, data))

    edits = metadata_edits()
    journal: dict[str, Any] = {
        "database": str(config.database.path),
        "marker": f"repository-migration:{uuid.uuid4().hex}",
        "config_before": base64.b64encode(config_path.read_bytes()).decode(),
        "config_after_digest": hashlib.sha256(content).hexdigest(),
        "config_mode": config_path.stat().st_mode & 0o777,
        "moves": [],
        "edits": edits,
        "parents": [],
    }
    if archive:
        journal["archive"] = str(archive)
    before = snapshot_remote(old.workspace) if remote_config and old.workspace.exists() else None
    if before and not archive:
        # 只有原地修改远端的操作才需要恢复 Git 配置，跨项目按目录整体恢复。
        journal["remote"] = before
    for origin, target in moves:
        parent = target.parent
        missing = []
        while not parent.exists():
            missing.append(str(parent))
            parent = parent.parent
        journal["parents"].extend(
            item for item in reversed(missing) if item not in journal["parents"]
        )
        journal["moves"].append(
            {
                "source": str(origin),
                "target": str(target),
                "exists": origin.exists(),
                "source_identity": _directory_identity(origin)
                if origin.exists()
                else None,
                "copy": _needs_copy(origin, parent),
                "staging": str(
                    target.with_name(f".{target.name}.migration-{uuid.uuid4().hex}")
                ),
            }
        )
    committed = False

    def persist_journal() -> None:
        """仅在首次写入 Git 或文件之前建立恢复点。"""

        if config_path.read_bytes() != base64.b64decode(journal["config_before"]):
            raise ValueError("同步期间配置已被修改，请重新加载后再保存")
        _atomic_write(_journal_path(config_path), json.dumps(journal, ensure_ascii=False).encode())

    def prepare_clone() -> Path:
        """把新库放在原目录同盘，克隆开始前登记目录身份供中断恢复。"""

        move = next(item for item in journal["moves"] if Path(item["source"]) == old.workspace)
        staging = Path(tempfile.mkdtemp(dir=old.workspace.parent, prefix=f".{old.workspace.name}.new-"))
        replacement = journal["replacement"] = {
            "workspace": str(old.workspace), "original_identity": move["source_identity"],
            "staging": str(staging), "identity": _directory_identity(staging),
        }
        if move["copy"]:
            # 原件保留到数据库提交成功，避免跨盘回滚依赖再复制整库。
            move["retired"] = replacement["retired"] = str(staging.with_name(staging.name + ".old"))
        try:
            persist_journal()
        except BaseException:
            staging.rmdir()
            raise
        return staging

    try:
        # 先持久化恢复信息，Git 网络访问期间不占用数据库写事务。
        # 未启用且还没有工作区的仓库允许离线编辑，跨项目时仍归档已有记录。
        if remote_config and remote and (old.enabled or new.enabled or old.workspace.exists()):
            with store.connect() as connection:
                _assert_idle(connection, old.id, new.id)
            sync_remote(remote_config, new, remote, before, prepare_write=persist_journal,
                        prepare_clone=prepare_clone if archive else None)
        replacement = journal.get("replacement")
        if replacement:
            _check_directory(old.workspace, replacement["original_identity"])
            if snapshot_remote(old.workspace) != before or metadata_edits() != edits:
                raise ValueError("克隆期间原仓库远端、引用或工作区登记发生变化，请重新保存")
        elif archive and (old.workspace.exists() or old.workspace.is_symlink()):
            raise ValueError("校验期间基础仓库目录已出现，请重新保存")
        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _assert_idle(connection, old.id, new.id)
            if replacement:
                replacement["prepared"] = True
            persist_journal()
            if archive:
                archive.mkdir(mode=0o700, parents=True)
                archive_repository(connection, old, archive / "history.sqlite3")
            for move in journal["moves"]:
                if not move["exists"]:
                    continue
                origin, target = Path(move["source"]), Path(move["target"])
                _check_directory(origin, move["source_identity"])
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    raise ValueError(f"目标目录已存在，不能覆盖：{target}")
                if move["copy"]:
                    # 跨盘先复制到专属暂存目录；失败恢复不会删除别人创建的目标。
                    staging = Path(move["staging"])
                    staging.mkdir()
                    move["target_identity"] = _directory_identity(staging)
                    _atomic_write(
                        _journal_path(config_path),
                        json.dumps(journal, ensure_ascii=False).encode(),
                    )
                    shutil.copytree(origin, staging, symlinks=True, dirs_exist_ok=True)
                    if target.exists():
                        raise ValueError(f"目标目录已存在，不能覆盖：{target}")
                    os.rename(staging, target)
                    if move.get("retired"):
                        retired = Path(move["retired"])
                        if retired.exists() or retired.is_symlink():
                            raise ValueError("原仓库暂存路径已被占用，已停止迁移")
                        os.rename(origin, retired)
                else:
                    os.rename(origin, target)
            for edit in edits:
                _atomic_write(
                    Path(edit["new_path"]),
                    base64.b64decode(edit["after"]),
                    edit["mode"],
                )
            if replacement:
                staging = Path(replacement["staging"])
                _check_directory(staging, replacement["identity"])
                if old.workspace.exists() or old.workspace.is_symlink():
                    raise ValueError("基础仓库路径已被占用，无法发布新仓库")
                os.rename(staging, old.workspace)
            if not remote_config or (not archive and moves):
                migrate_repository_state(connection, old, new, moves)
            _atomic_write(config_path, content, journal["config_mode"])
            connection.execute(
                "INSERT OR IGNORE INTO config_versions(revision, content, source, created_at) VALUES (?,?,?,?)",
                (revision, masked_content, source, time.time()),
            )
            connection.execute(
                "INSERT INTO service_state(state_key, payload, updated_at) VALUES (?, ?, ?)",
                (
                    journal["marker"],
                    json.dumps({"old_id": old.id, "new_id": new.id, "archive": journal.get("archive")}),
                    time.time(),
                ),
            )
        committed = True
    finally:
        if _journal_path(config_path).exists():
            # 提交阶段发生异常时，以持久标记为准，避免将已经提交的数据配上旧目录。
            if not committed:
                with store.connect() as connection:
                    committed = (
                        connection.execute(
                            "SELECT 1 FROM service_state WHERE state_key=?",
                            (journal["marker"],),
                        ).fetchone()
                        is not None
                    )
            _finish_journal(config_path, journal, committed=committed)
