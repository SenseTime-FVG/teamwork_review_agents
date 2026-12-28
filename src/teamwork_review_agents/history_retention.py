"""后台历史清理与升级前只读预览共用同一轮清理逻辑。"""

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import AppConfig
from .state import StateStore


def prune_history(
    store: StateStore, config: AppConfig, now: float, *, include_logs: bool,
) -> tuple[int, int, int]:
    """先释放事件引用，再检查运行与诊断，最后按独立期限处理剩余日志。"""

    web = config.web
    attempts = config.runtime.event_retry_count + 1
    removed = store.prune_events(
        older_than=now - web.event_retention_days * 86400,
        unmatched_older_than=now - web.unmatched_event_retention_days * 86400,
        max_events=web.event_retention_limit, max_attempts=attempts,
    )
    # 即使本轮没有过期事件，仍需处理旧数据、独立任务和已解除保护的记录。
    ci, agents = store.prune_run_history(
        ci_cutoff=now - web.standalone_ci_retention_days * 86400,
        ci_limit=web.standalone_ci_retention_limit,
        agent_cutoff=now - web.standalone_agent_retention_days * 86400,
        agent_limit=web.standalone_agent_retention_limit, max_attempts=attempts,
    )
    if include_logs:
        store.prune_run_logs(now - web.log_retention_days * 86400)
    return removed, ci, agents


def _counts(store: StateStore) -> dict[str, int]:
    """前后分别计数，包含随事件或运行级联删除的记录，避免漏计日志。"""

    with store.connect() as db:
        row = db.execute("""
            SELECT (SELECT COUNT(*) FROM event_inbox) AS events,
                   (SELECT COUNT(*) FROM preflight_runs) AS ci_runs,
                   (SELECT COUNT(*) FROM agent_runs) AS agent_runs,
                   (SELECT COUNT(*) FROM preflight_logs) AS ci_logs,
                   (SELECT COUNT(*) FROM run_logs) AS agent_logs,
                   (SELECT COUNT(*) FROM preflight_runs WHERE output != '') AS ci_outputs,
                   (SELECT COUNT(*) FROM agent_runs WHERE events IS NOT NULL) AS agent_messages
        """).fetchone()
    return dict(row)


def preview_retention(config: AppConfig) -> dict[str, dict[str, int]]:
    """只读打开原库，在隔离快照上升级表结构并模拟服务启动后的首轮清理。"""

    with TemporaryDirectory(prefix="tra-retention-") as directory:
        copy = StateStore(Path(directory) / "preview.db")
        # 原库不能经 StateStore 打开，否则可能创建空库或修改 journal_mode。
        uri = config.database.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as source:
            source.execute("BEGIN")
            if not source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_inbox'").fetchone():
                raise ValueError("数据库中未找到 TRA 事件表，请检查配置中的数据库路径")
            # SQLite 备份包含 WAL 中已提交的更改。固定读快照，复制结束后立即释放。
            with closing(sqlite3.connect(copy.path)) as destination:
                source.backup(destination, pages=1024)
        copy.initialize()
        before = _counts(copy)
        prune_history(copy, config, time.time(), include_logs=True)
        after = _counts(copy)
        return {
            key: {"before": value, "would_remove": value - after[key], "remaining": after[key]}
            for key, value in before.items()
        }
