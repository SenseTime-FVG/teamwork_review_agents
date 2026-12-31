"""SQLite 状态、事件、运行审计与资源租约。"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from itertools import chain
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from .agent_performance import agent_performance
from .ci_performance import notify_commands
from .ci_analysis import analyze_test_timings, config_change_reason
from .config import PreflightConfig, warmup_version
from .disk_space import is_disk_full_error
from .event_retention import latest_detected_row, prune_event_history
from .events import TARGET_COMMITS_CHANGED_EVENT, activity_event_type
from .models import (
    AgentResult,
    ChangeEvent,
    ChangeRequestActivity,
    ChangeRequestSnapshot,
    CommitStatusTarget,
    PreflightResult,
)
from .sqlite_diagnostics import log_sqlite_failure
from . import run_retention


CANCEL_SOURCE_ADMINISTRATOR = "administrator"
CANCEL_SOURCE_SERVICE_SHUTDOWN = "service_shutdown"
# 兼容历史终态记录，仅此等待状态可以在异常保留期前重新尝试清理。
TERMINAL_WORKSPACE_PENDING = "运行已结束，等待父子任务释放工作区后清理"
# 目标分支批量更新时让新提交先取得空位，等待满两分钟后不再让行。
TARGET_PRIORITY_AGE_SECONDS = 120
SOURCE_REVIEW_EVENTS = frozenset({"change_request.opened", "change_request.reopened", "change_request.commits_changed"})
# 复查必须先在有序队列中按规则选胜，再判断胜者能否替代当前事件。
ScanReplacement = Callable[[list[ChangeEvent], dict[str, set[str]]], ChangeEvent | None]
LEGACY_CANCELLED_RETRY_ERROR = (
    "幂等任务已经达到重试上限，当前状态：cancelled"
)
_RUN_REPOSITORY_CONDITION = (
    "(agent_runs.repository_id = ? OR event_inbox.repository_id = ? "
    "OR (agent_runs.repository_id IS NULL AND event_inbox.repository_id IS NULL "
    "AND agent_runs.resource_key LIKE ?))"
)


@dataclass(frozen=True)
class InboxTip:
    """新增事件改变队尾，已入库的扫描批次结束则减少写入中的事件数。"""

    event_id: str | None
    writing_count: int


@dataclass(frozen=True)
class PreflightOutputWindow:
    """同一份 CI 日志中的连续区间，保留起始行号和区间前省略的字符数。"""

    chunks: Iterable[str]
    first_line: int = 1
    skipped_chars: int = 0


@dataclass(frozen=True)
class RunReservation:
    """一次新建或重试的 Agent 运行占位。"""

    run_id: str
    root_run_id: str
    parent_run_id: str | None
    attempts: int


@dataclass(frozen=True)
class PreflightReservation:
    """一次新建或基础设施错误重试的 CI 运行占位。"""

    run_id: str
    attempts: int
    started_at: float


class PreflightRerunConflict(ValueError):
    """重跑目标已变化，自动重试无法恢复用户确认时的状态。"""


class StateStore:
    """每个方法使用独立连接，以支持主进程和 MCP 子进程共享。"""

    # 同一进程的调度、配置和手动预热各有连接。只登记已确认命令退出的尝试。
    _deferred_lock = threading.Lock()
    _deferred: dict[tuple[Path, str, float], PreflightResult] = {}

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._database_key = self.path.resolve()
        # 详情轮询只缓存汇总和原因，原日志和历史配置不进入缓存。
        self._test_timings = lru_cache(maxsize=32)(self._read_test_timings)
        self._config_change = lru_cache(maxsize=64)(self._compare_ci_versions)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """创建 WAL 连接，按阶段记录故障并保留最初的操作异常。"""

        connection: sqlite3.Connection | None = None
        failure: BaseException | None = None
        operation_error: BaseException | None = None
        phase = "open"
        try:
            new_database = not self.path.exists() or self.path.stat().st_size == 0
            connection = sqlite3.connect(self.path, timeout=30)
            phase = "row_factory"
            connection.row_factory = sqlite3.Row
            # 新库须在开启 WAL 之前设置增量回收，旧库复用空页，避免在线重写整个库。
            if new_database:
                phase = "enable_incremental_vacuum"
                connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            phase = "enable_wal"
            connection.execute("PRAGMA journal_mode=WAL")
            phase = "enable_foreign_keys"
            connection.execute("PRAGMA foreign_keys=ON")
            phase = "set_busy_timeout"
            connection.execute("PRAGMA busy_timeout=30000")
            phase = "enter_transaction"
            with connection:
                try:
                    yield connection
                except BaseException as exc:
                    operation_error = exc
                    phase = "rollback"
                    raise
                phase = "commit"
        except BaseException as exc:
            failure = operation_error if operation_error is not None else exc
            log_sqlite_failure(self.path, "operation" if operation_error is not None else phase, failure)
            if exc is not failure:
                log_sqlite_failure(self.path, phase, exc, secondary=True)
                # 回滚失败只能作为附加原因，不能遮住最初的业务操作异常。
                raise failure from exc
            raise
        finally:
            if connection is not None:
                try:
                    connection.close()
                except BaseException as exc:
                    log_sqlite_failure(self.path, "close", exc, secondary=failure is not None)
                    if failure is None:
                        raise

    def initialize(self) -> None:
        """创建数据库目录和全部基础表。"""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    snapshot_key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                -- 只索引开放请求的实际目标。空闲探测不反复反序列化历史 PR/MR 的完整响应。
                CREATE INDEX IF NOT EXISTS idx_open_snapshot_targets
                ON snapshots(json_extract(payload, '$.repository_id'), json_extract(payload, '$.provider'),
                             json_extract(payload, '$.target_branch'))
                WHERE json_extract(payload, '$.state') = 'opened';

                -- 最高版本独立于运行历史和缓存，按仓库及原始通配符规则分别保留。
                CREATE TABLE IF NOT EXISTS preflight_warmup_versions (
                    repository_id TEXT NOT NULL,
                    pattern TEXT NOT NULL,
                    highest_version TEXT NOT NULL,
                    PRIMARY KEY (repository_id, pattern)
                );

                CREATE TABLE IF NOT EXISTS event_inbox (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    queue_reason TEXT,
                    unmatched_reason TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_event_inbox_status
                ON event_inbox(status, updated_at);

                CREATE INDEX IF NOT EXISTS idx_event_inbox_change_request
                ON event_inbox(repository_id, number, created_at DESC);

                -- 将原始时间排序表达式和分页需要的字段放在同一索引，避免逐行读取大段事件正文。
                CREATE INDEX IF NOT EXISTS idx_event_inbox_timeline
                ON event_inbox(
                    julianday(json_extract(payload, '$.occurred_at')) DESC,
                    repository_id ASC, number DESC, created_at DESC, event_id DESC, status
                );

                -- 状态放在首列，选定仓库或跨仓库按编号筛选时都能在索引内计数。
                CREATE INDEX IF NOT EXISTS idx_event_inbox_status_repository
                ON event_inbox(status, repository_id, number);

                -- 已过期的历史正文不再对外可见，仅保存幂等凭据和必要的精简上下文。
                CREATE TABLE IF NOT EXISTS event_receipts (
                    event_id TEXT PRIMARY KEY,
                    repository_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    position INTEGER NOT NULL,
                    replay INTEGER NOT NULL DEFAULT 0,
                    keep_context INTEGER NOT NULL DEFAULT 0,
                    payload TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_event_receipts_type
                ON event_receipts(repository_id, number, event_type);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_event_receipts_replay
                ON event_receipts(repository_id, number) WHERE replay=1;

                CREATE INDEX IF NOT EXISTS idx_event_inbox_manual_batch
                ON event_inbox(json_extract(payload, '$.batch_id'))
                WHERE json_extract(payload, '$.origin') = 'manual';

                -- 按规则记录去重，保留其他规则的独立执行和重试机会。
                CREATE TABLE IF NOT EXISTS event_rule_suppressions (
                    event_id TEXT NOT NULL REFERENCES event_inbox(event_id) ON DELETE CASCADE,
                    rule_name TEXT NOT NULL,
                    post_ci_replacement TEXT,
                    PRIMARY KEY(event_id, rule_name)
                );

                CREATE TABLE IF NOT EXISTS event_agent_dispatches (
                    event_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    rule_name TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(event_id, idempotency_key),
                    FOREIGN KEY(event_id) REFERENCES event_inbox(event_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_event_agent_dispatches_key
                ON event_agent_dispatches(idempotency_key);

                CREATE TABLE IF NOT EXISTS provider_activity_cursors (
                    provider TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    cursor TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(provider, repository_id, number)
                );

                CREATE TABLE IF NOT EXISTS agent_runs (
                    run_id TEXT PRIMARY KEY,
                    root_run_id TEXT NOT NULL,
                    parent_run_id TEXT,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    event_id TEXT,
                    rule_name TEXT,
                    agent_name TEXT NOT NULL,
                    resource_key TEXT NOT NULL,
                    repository_id TEXT,
                    change_request_number INTEGER,
                    change_request_title TEXT,
                    change_request_url TEXT,
                    trigger_source TEXT NOT NULL DEFAULT 'event',
                    trigger_context TEXT,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    prompt TEXT NOT NULL,
                    environment TEXT NOT NULL DEFAULT '{}',
                    config_revision TEXT,
                    model_snapshot TEXT,
                    final_message TEXT,
                    thread_id TEXT,
                    usage TEXT,
                    events TEXT,
                    error TEXT,
                    workspace_path TEXT,
                    workspace_status TEXT,
                    workspace_reason TEXT,
                    workspace_started_at REAL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    cancel_source TEXT,
                    concurrency_acquired INTEGER NOT NULL DEFAULT 0,
                    queue_reason TEXT,
                    queue_only_seconds REAL,
                    queue_started_at REAL,
                    resource_usage TEXT,
                    started_at REAL NOT NULL,
                    finished_at REAL
                );

                CREATE INDEX IF NOT EXISTS idx_agent_runs_root
                ON agent_runs(root_run_id, started_at);

                CREATE TABLE IF NOT EXISTS scheduled_occurrences (
                    occurrence_id TEXT PRIMARY KEY,
                    rule_name TEXT NOT NULL,
                    schedule_signature TEXT NOT NULL,
                    scheduled_at REAL NOT NULL,
                    config_revision TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_scheduled_occurrences_time
                ON scheduled_occurrences(scheduled_at DESC);

                CREATE TABLE IF NOT EXISTS preflight_runs (
                    run_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    event_id TEXT,
                    repository_id TEXT NOT NULL,
                    number INTEGER,
                    head_sha TEXT NOT NULL,
                    source_generation INTEGER NOT NULL DEFAULT 1,
                    config_revision TEXT NOT NULL,
                    trigger_source TEXT NOT NULL DEFAULT 'event',
                    branch TEXT,
                    phase TEXT NOT NULL DEFAULT 'queued',
                    cache_path TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    failed_step TEXT,
                    exit_code INTEGER,
                    output TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    status_published INTEGER NOT NULL DEFAULT 0,
                    remote_status_target TEXT,
                    started_at REAL NOT NULL,
                    finished_at REAL
                );

                CREATE INDEX IF NOT EXISTS idx_preflight_runs_change_request
                ON preflight_runs(repository_id, number, head_sha);

                CREATE INDEX IF NOT EXISTS idx_preflight_runs_event_started
                ON preflight_runs(event_id, started_at DESC);

                CREATE INDEX IF NOT EXISTS idx_preflight_runs_started
                ON preflight_runs(started_at DESC);

                CREATE TABLE IF NOT EXISTS preflight_disk_waits (
                    run_id TEXT PRIMARY KEY,
                    next_check_at REAL NOT NULL,
                    payload TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES preflight_runs(run_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS preflight_step_runs (
                    run_id TEXT NOT NULL,
                    step_index INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    command TEXT NOT NULL,
                    status TEXT NOT NULL,
                    timeout_seconds REAL,
                    started_at REAL,
                    finished_at REAL,
                    exit_code INTEGER,
                    error TEXT,
                    PRIMARY KEY(run_id, step_index),
                    FOREIGN KEY(run_id) REFERENCES preflight_runs(run_id) ON DELETE CASCADE
                );

                -- 仅就绪且已申请过的步骤参与排队，重建尝试或删除历史时级联删除。
                CREATE TABLE IF NOT EXISTS preflight_step_queue (
                    ticket INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    step_index INTEGER NOT NULL,
                    UNIQUE(run_id, step_index),
                    FOREIGN KEY(run_id, step_index)
                        REFERENCES preflight_step_runs(run_id, step_index) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_preflight_steps_running
                ON preflight_step_runs(status) WHERE status = 'running';

                CREATE INDEX IF NOT EXISTS idx_preflight_step_runs_status
                ON preflight_step_runs(run_id, status, step_index);

                CREATE TABLE IF NOT EXISTS preflight_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    stream TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    output_chars INTEGER,
                    output_newlines INTEGER,
                    FOREIGN KEY(run_id) REFERENCES preflight_runs(run_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_preflight_logs_cursor
                ON preflight_logs(run_id, id);

                CREATE TABLE IF NOT EXISTS preflight_failure_comments (
                    repository_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    status_context TEXT NOT NULL,
                    remote_comment_id TEXT NOT NULL,
                    head_sha TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(repository_id, number)
                );

                CREATE TABLE IF NOT EXISTS change_request_source_generations (
                    repository_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    head_sha TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(repository_id, number)
                );

                CREATE TABLE IF NOT EXISTS managed_comments (
                    repository_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    namespace TEXT NOT NULL,
                    slot TEXT NOT NULL,
                    source_generation INTEGER NOT NULL,
                    remote_comment_id TEXT NOT NULL,
                    source_head_sha TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(
                        repository_id, number, namespace, slot,
                        source_generation
                    )
                );

                CREATE INDEX IF NOT EXISTS idx_managed_comments_remote
                ON managed_comments(repository_id, number, remote_comment_id);

                CREATE TABLE IF NOT EXISTS event_preflight_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    reused INTEGER NOT NULL DEFAULT 0,
                    linked_at REAL NOT NULL,
                    UNIQUE(event_id, run_id),
                    FOREIGN KEY(event_id) REFERENCES event_inbox(event_id) ON DELETE CASCADE,
                    FOREIGN KEY(run_id) REFERENCES preflight_runs(run_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_event_preflight_links_event
                ON event_preflight_links(event_id, linked_at DESC);

                CREATE TABLE IF NOT EXISTS run_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    stream TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_run_logs_cursor
                ON run_logs(run_id, id);

                CREATE TABLE IF NOT EXISTS agent_run_waits (
                    run_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    wait_key TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    deadline REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'waiting',
                    detail TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY(run_id, kind, wait_key),
                    FOREIGN KEY(run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS config_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    revision TEXT NOT NULL UNIQUE,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS service_state (
                    state_key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS resource_locks (
                    resource_key TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    hold_count INTEGER NOT NULL,
                    expires_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            # 评论与 GitHub 状态锁名经过摘要，额外记录所属仓库供迁移判断，不改变锁的互斥范围。
            self._ensure_column(connection, "resource_locks", "repository_id", "TEXT")
            self._migrate_preflight_runs_for_manual(connection)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_preflight_repo_started "
                "ON preflight_runs(repository_id, started_at DESC)"
            )
            connection.execute("""
                CREATE TABLE IF NOT EXISTS preflight_log_deliveries (
                    run_id TEXT NOT NULL,
                    ci_attempt INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    next_attempt_at REAL NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(run_id, ci_attempt),
                    FOREIGN KEY(run_id) REFERENCES preflight_runs(run_id) ON DELETE CASCADE
                )
            """)
            # 旧记录的替代事件为空，沿用入队去重的展示方式。
            self._ensure_column(connection, "event_rule_suppressions", "post_ci_replacement", "TEXT")
            self._ensure_column(connection, "preflight_log_deliveries", "revision", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(connection, "preflight_log_deliveries", "cleanup_only", "INTEGER NOT NULL DEFAULT 0")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS preflight_log_uploads (
                    run_id TEXT NOT NULL,
                    ci_attempt INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    url TEXT,
                    inline_body TEXT NOT NULL DEFAULT '',
                    layout_key TEXT NOT NULL DEFAULT '',
                    artifact_count INTEGER,
                    comment_body_bytes INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(run_id, ci_attempt),
                    FOREIGN KEY(run_id) REFERENCES preflight_runs(run_id) ON DELETE CASCADE
                )
            """)
            self._ensure_column(connection, "preflight_log_uploads", "inline_body", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(connection, "preflight_log_uploads", "layout_key", "TEXT NOT NULL DEFAULT ''")
            # 旧目录可能只展示搜索入口，无法从评论还原卷数，空值表示保留同次全部登记。
            self._ensure_column(connection, "preflight_log_uploads", "artifact_count", "INTEGER")
            self._ensure_column(connection, "preflight_log_uploads", "comment_body_bytes", "INTEGER NOT NULL DEFAULT 0")
            # 只保存各卷摘要和入口，日志正文沿用原始记录，清理运行时级联删除。
            connection.execute("""
                CREATE TABLE IF NOT EXISTS preflight_log_artifacts (
                    run_id TEXT NOT NULL,
                    ci_attempt INTEGER NOT NULL,
                    part INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    url TEXT NOT NULL,
                    PRIMARY KEY(run_id, ci_attempt, part),
                    FOREIGN KEY(run_id, ci_attempt) REFERENCES preflight_log_uploads(run_id, ci_attempt)
                        ON DELETE CASCADE
                )
            """)
            # 尚未收到编号的卷用空链接表示，平台和项目指纹约束后续补偿范围。
            self._ensure_column(connection, "preflight_log_artifacts", "upload_scope", "TEXT NOT NULL DEFAULT ''")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS preflight_diagnoses (
                    preflight_run_id TEXT PRIMARY KEY,
                    agent_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    agent_run_id TEXT,
                    report TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    comment_error TEXT,
                    created_at REAL NOT NULL,
                    finished_at REAL,
                    FOREIGN KEY(preflight_run_id) REFERENCES preflight_runs(run_id) ON DELETE CASCADE
                )
            """)
            # 旧记录视为首轮。仅在手动重试时归档上一轮，自动去重仍使用原主键。
            self._ensure_column(connection, "preflight_diagnoses", "attempt", "INTEGER NOT NULL DEFAULT 1")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS preflight_diagnosis_history (
                    preflight_run_id TEXT NOT NULL REFERENCES preflight_runs(run_id) ON DELETE CASCADE,
                    attempt INTEGER NOT NULL,
                    agent_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    agent_run_id TEXT,
                    error TEXT,
                    comment_error TEXT,
                    created_at REAL NOT NULL,
                    finished_at REAL,
                    PRIMARY KEY(preflight_run_id, attempt)
                )
            """)
            self._ensure_column(
                connection,
                "agent_runs",
                "environment",
                "TEXT NOT NULL DEFAULT '{}'",
            )
            self._ensure_column(
                connection,
                "agent_runs",
                "config_revision",
                "TEXT",
            )
            self._ensure_column(connection, "agent_runs", "workspace_path", "TEXT")
            self._ensure_column(connection, "agent_runs", "workspace_status", "TEXT")
            self._ensure_column(connection, "agent_runs", "workspace_reason", "TEXT")
            self._ensure_column(connection, "agent_runs", "workspace_started_at", "REAL")
            self._ensure_workspace_indexes(connection)
            self._ensure_column(connection, "agent_runs", "repository_id", "TEXT")
            self._ensure_column(
                connection,
                "agent_runs",
                "change_request_number",
                "INTEGER",
            )
            self._ensure_column(
                connection,
                "agent_runs",
                "change_request_title",
                "TEXT",
            )
            self._ensure_column(
                connection,
                "agent_runs",
                "change_request_url",
                "TEXT",
            )
            self._ensure_column(
                connection,
                "agent_runs",
                "cancel_requested",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(
                connection,
                "agent_runs",
                "concurrency_acquired",
                "INTEGER NOT NULL DEFAULT 0",
            )
            # 老版本持有名额的运行视为在本地执行，阶段索引仅覆盖尚未交还名额的记录。
            self._ensure_column(connection, "agent_runs", "execution_phase", "TEXT NOT NULL DEFAULT 'local'")
            self._ensure_column(connection, "agent_runs", "phase_since", "REAL")
            self._ensure_column(connection, "agent_runs", "model_provider_id", "TEXT")
            self._ensure_column(connection, "agent_runs", "model_provider_limit", "INTEGER")
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_agent_capacity_phase
                ON agent_runs(execution_phase, phase_since) WHERE concurrency_acquired = 1
            """)
            self._ensure_column(connection, "agent_runs", "queue_reason", "TEXT")
            # 历史运行没有可靠的准入时间，保留空值与新运行的零等待区分。
            self._ensure_column(connection, "agent_runs", "queue_only_seconds", "REAL")
            self._ensure_column(connection, "agent_runs", "queue_started_at", "REAL")
            self._ensure_column(connection, "agent_runs", "resource_usage", "TEXT")
            self._ensure_column(connection, "agent_runs", "model_snapshot", "TEXT")
            self._ensure_column(
                connection,
                "agent_runs",
                "trigger_source",
                "TEXT NOT NULL DEFAULT 'event'",
            )
            self._ensure_column(connection, "agent_runs", "trigger_context", "TEXT")
            # 覆盖排序、归属及轻量状态字段，避免轮询扫描包含大段审计内容的运行行。
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_agent_runs_recent_summary
                ON agent_runs(started_at DESC, run_id DESC, repository_id,
                              event_id, resource_key, status, finished_at)
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_agent_runs_preparing_repository
                ON agent_runs(repository_id, event_id, resource_key)
                WHERE status='preparing'
            """)
            # 每次准入只比较同一 Agent 仍在排队的根任务。
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_agent_queued_roots ON agent_runs(agent_name, started_at, event_id)
                WHERE status='queued' AND parent_run_id IS NULL
            """)
            self._ensure_column(connection, "event_inbox", "queue_reason", "TEXT")
            self._ensure_column(connection, "event_inbox", "unmatched_reason", "TEXT")
            # 旧库无法证明扫描是否完整。存量事件仍可执行，但不能替代其他请求的审核。
            self._ensure_column(connection, "event_inbox", "scan_status", "TEXT NOT NULL DEFAULT 'unknown'")
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_event_writing_scan ON event_inbox(repository_id)
                WHERE scan_status='writing'
            """)
            for table in ("agent_runs", "event_inbox"):
                # 历史记录默认仍可重试；迁移不改变旧任务的调度语义。
                self._ensure_column(connection, table, "retryable", "INTEGER NOT NULL DEFAULT 1")
                self._ensure_column(connection, table, "error_code", "TEXT")
            # 旧库补齐 retryable 列后再建立索引，日常清理无需扫描事件和运行正文。
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_event_retention
                ON event_inbox(updated_at, created_at, event_id, status, attempts, retryable, repository_id, number)
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_agent_runs_event_status ON agent_runs(event_id, status, root_run_id)
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_preflight_status_event ON preflight_runs(status, event_id, run_id)
            """)
            cancel_source_added = self._ensure_column(
                connection,
                "agent_runs",
                "cancel_source",
                "TEXT",
            )
            self._ensure_column(
                connection,
                "preflight_runs",
                "status_published",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(
                connection,
                "preflight_runs",
                "trigger_source",
                "TEXT NOT NULL DEFAULT 'event'",
            )
            self._ensure_column(connection, "preflight_runs", "branch", "TEXT")
            self._ensure_column(
                connection,
                "preflight_runs",
                "phase",
                "TEXT NOT NULL DEFAULT 'queued'",
            )
            self._ensure_column(connection, "preflight_runs", "cache_path", "TEXT")
            self._ensure_column(connection, "preflight_runs", "performance", "TEXT")
            self._ensure_column(connection, "preflight_runs", "remote_status_target", "TEXT")
            # 历史日志不做全库回填，首次诊断时按需计算缺失的块计数。
            self._ensure_column(connection, "preflight_logs", "output_chars", "INTEGER")
            self._ensure_column(connection, "preflight_logs", "output_newlines", "INTEGER")
            # 与提交状态是否发布分开记录，旧运行不会因升级被重新投递。
            self._ensure_column(connection, "preflight_runs", "github_report_only", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(
                connection,
                "preflight_runs",
                "source_generation",
                "INTEGER NOT NULL DEFAULT 1",
            )
            self._ensure_column(
                connection,
                "preflight_runs",
                "cancel_requested",
                "INTEGER NOT NULL DEFAULT 0",
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO event_preflight_links (
                    event_id, run_id, reused, linked_at
                )
                SELECT preflight.event_id, preflight.run_id, 0,
                       preflight.started_at
                FROM preflight_runs AS preflight
                JOIN event_inbox AS event
                    ON event.event_id = preflight.event_id
                """
            )
            if cancel_source_added:
                self._recover_legacy_shutdown_cancellations(connection)
            run_retention.initialize_run_retention(connection)
            self._ensure_column(connection, "preflight_receipts", "remote_status_target", "TEXT")
            self._ensure_column(connection, "preflight_receipts", "attempts", "INTEGER NOT NULL DEFAULT 1")
            # 只记录 GitHub 已实际发布的终态位置摘要，运行过期后沿用精简凭据。
            for table in ("preflight_runs", "preflight_receipts"):
                self._ensure_column(connection, table, "github_terminal_key", "TEXT")
                connection.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{table}_github_terminal ON {table}(head_sha COLLATE NOCASE, github_terminal_key)"
                )
            self._migrate_managed_comment_state(connection)

    @staticmethod
    def _migrate_managed_comment_state(
        connection: sqlite3.Connection,
    ) -> None:
        """初始化源代次并保留旧版 Preflight 失败评论映射。"""

        now = time.time()
        connection.execute(
            """
            INSERT OR IGNORE INTO change_request_source_generations (
                repository_id, number, head_sha, generation, updated_at
            )
            SELECT json_extract(payload, '$.repository_id'),
                   CAST(json_extract(payload, '$.number') AS INTEGER),
                   COALESCE(json_extract(payload, '$.head_sha'), ''),
                   1, ?
            FROM snapshots
            WHERE json_extract(payload, '$.repository_id') IS NOT NULL
              AND json_extract(payload, '$.number') IS NOT NULL
            """,
            (now,),
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO managed_comments (
                repository_id, number, namespace, slot, source_generation,
                remote_comment_id, source_head_sha, content_hash, updated_at
            )
            SELECT repository_id, number, 'preflight', status_context, 1,
                   remote_comment_id, head_sha, content_hash, updated_at
            FROM preflight_failure_comments
            """
        )
        # 旧表只用于一次性迁移；清空后可避免服务重启时把已删除的映射重新导入。
        connection.execute("DELETE FROM preflight_failure_comments")

    @staticmethod
    def _migrate_preflight_runs_for_manual(
        connection: sqlite3.Connection,
    ) -> None:
        """把旧版强制绑定事件和编号的 CI 表迁移为通用运行表。"""

        columns = {
            str(row["name"]): row
            for row in connection.execute(
                "PRAGMA table_info(preflight_runs)"
            ).fetchall()
        }
        if not columns or (
            not int(columns["event_id"]["notnull"])
            and not int(columns["number"]["notnull"])
        ):
            return
        connection.commit()
        connection.execute("PRAGMA foreign_keys=OFF")
        try:
            connection.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE preflight_runs_migrated (
                    run_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    event_id TEXT,
                    repository_id TEXT NOT NULL,
                    number INTEGER,
                    head_sha TEXT NOT NULL,
                    source_generation INTEGER NOT NULL DEFAULT 1,
                    config_revision TEXT NOT NULL,
                    trigger_source TEXT NOT NULL DEFAULT 'event',
                    branch TEXT,
                    phase TEXT NOT NULL DEFAULT 'finished',
                    cache_path TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    failed_step TEXT,
                    exit_code INTEGER,
                    output TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    status_published INTEGER NOT NULL DEFAULT 0,
                    started_at REAL NOT NULL,
                    finished_at REAL
                );
                INSERT INTO preflight_runs_migrated (
                    run_id, idempotency_key, event_id, repository_id, number,
                    head_sha, source_generation, config_revision, trigger_source, phase, status,
                    attempts, failed_step, exit_code, output, error,
                    status_published, started_at, finished_at
                )
                SELECT run_id, idempotency_key, event_id, repository_id, number,
                       head_sha, 1, config_revision, 'event',
                       CASE WHEN status = 'running' THEN 'running_steps'
                            ELSE 'finished' END,
                       status, attempts, failed_step, exit_code, output, error,
                       status_published, started_at, finished_at
                FROM preflight_runs;
                DROP TABLE preflight_runs;
                ALTER TABLE preflight_runs_migrated RENAME TO preflight_runs;
                CREATE INDEX idx_preflight_runs_change_request
                ON preflight_runs(repository_id, number, head_sha);
                CREATE INDEX idx_preflight_runs_event_started
                ON preflight_runs(event_id, started_at DESC);
                CREATE INDEX idx_preflight_runs_started
                ON preflight_runs(started_at DESC);
                COMMIT;
                """
            )
        finally:
            connection.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        definition: str,
    ) -> bool:
        """为已有 SQLite 数据库执行轻量兼容迁移。"""

        columns = {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            return True
        return False

    @staticmethod
    def _recover_legacy_shutdown_cancellations(
        connection: sqlite3.Connection,
    ) -> None:
        """一次性恢复旧版本中被服务重启耗尽重试的取消事件。"""

        candidates = connection.execute(
            """
            SELECT event_inbox.event_id
            FROM event_inbox
            JOIN event_agent_dispatches AS dispatch
                ON dispatch.event_id = event_inbox.event_id
            JOIN agent_runs AS run
                ON run.idempotency_key = dispatch.idempotency_key
            WHERE event_inbox.status = 'failed'
              AND event_inbox.error = ?
            GROUP BY event_inbox.event_id
            HAVING COUNT(*) > 0
               AND SUM(
                   CASE
                       WHEN run.status = 'cancelled'
                        AND run.attempts = 1
                        AND run.cancel_source IS NULL
                       THEN 0 ELSE 1
                   END
               ) = 0
            """,
            (LEGACY_CANCELLED_RETRY_ERROR,),
        ).fetchall()
        event_ids = [str(row["event_id"]) for row in candidates]
        if not event_ids:
            return
        placeholders = ", ".join("?" for _ in event_ids)
        now = time.time()
        connection.execute(
            f"""
            UPDATE event_inbox
            SET status = 'pending', attempts = 0,
                error = '旧版本服务重启中断，事件已重新入队', updated_at = ?
            WHERE event_id IN ({placeholders})
            """,
            (now, *event_ids),
        )
        connection.execute(
            f"""
            UPDATE agent_runs
            SET cancel_source = ?
            WHERE idempotency_key IN (
                SELECT idempotency_key
                FROM event_agent_dispatches
                WHERE event_id IN ({placeholders})
            )
              AND status = 'cancelled'
              AND attempts = 1
              AND cancel_source IS NULL
            """,
            (CANCEL_SOURCE_SERVICE_SHUTDOWN, *event_ids),
        )

    def recover_interrupted_work(self) -> None:
        """单实例服务启动时恢复上次异常退出遗留的未完成状态。"""

        now = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # 服务中断前已提交的单条事件仍有效，仓库批次未完成则不能用于去重。
            connection.execute("UPDATE event_inbox SET scan_status='failed' WHERE scan_status='writing'")
            connection.execute(
                """
                UPDATE event_inbox
                SET status = 'pending', error = '服务异常退出，事件已重新入队',
                    queue_reason = NULL, updated_at = ?
                WHERE status IN ('processing', 'triggered')
                """,
                (now,),
            )
            connection.execute(
                """
                UPDATE event_inbox SET queue_reason = NULL
                WHERE status = 'pending' AND queue_reason IS NOT NULL
                """
            )
            connection.execute(
                """
                UPDATE agent_runs
                SET status = 'failed', error = '服务异常退出，运行未正常结束',
                    concurrency_acquired = 0, queue_reason = NULL,
                    execution_phase = 'local', phase_since = NULL, model_provider_id = NULL, model_provider_limit = NULL,
                    workspace_status = CASE
                        WHEN workspace_status = 'active' THEN 'retained'
                        ELSE workspace_status
                    END,
                    workspace_reason = CASE
                        WHEN workspace_status = 'active'
                        THEN '服务异常退出，保留临时工作区用于恢复'
                        ELSE workspace_reason
                    END,
                    finished_at = ?
                WHERE status IN ('queued', 'preparing', 'running')
                  AND NOT (status = 'queued' AND COALESCE(queue_reason, '') = 'backend_update')
                """,
                (now,),
            )
            connection.execute(
                """
                UPDATE preflight_step_runs
                SET status = 'error',
                    error = COALESCE(error, '服务异常退出，CI 步骤未正常结束'),
                    finished_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            connection.execute(
                """
                UPDATE preflight_step_runs
                SET status = 'skipped',
                    error = COALESCE(error, '服务异常退出，步骤未执行'),
                    finished_at = ?
                WHERE status = 'pending'
                """,
                (now,),
            )
            connection.execute(
                """
                UPDATE preflight_runs
                SET status = 'error', phase = 'finished',
                    error = '服务异常退出，CI 运行未正常结束', finished_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            connection.execute("DELETE FROM resource_locks")
            # 异常退出可能在远端留下“诊断中”。仅刷新已有失败评论对应的发布任务，
            # 由工作器在重新核对最新 CI 后写入中断原因，不重复运行诊断。
            connection.execute(
                """UPDATE preflight_log_deliveries SET status='queued', attempts=0, next_attempt_at=0,
                       revision=revision+1, cleanup_only=0, error=NULL
                   WHERE (run_id, ci_attempt) IN (
                       SELECT r.run_id, r.attempts FROM preflight_diagnoses d
                       JOIN preflight_runs r ON r.run_id=d.preflight_run_id
                       JOIN managed_comments c ON c.repository_id=r.repository_id AND c.number=r.number
                           AND c.namespace='preflight' AND c.source_head_sha=r.head_sha
                       WHERE d.status='running' AND (r.status_published=1 OR r.github_report_only=1)
                           AND r.status IN ('failure','timed_out','error')
                   )"""
            )
            connection.execute(
                """UPDATE preflight_diagnoses SET status = 'failed',
                       error = '服务异常退出，CI 诊断未完成', finished_at = ?
                   WHERE status IN ('queued', 'running')""", (now,),
            )
            connection.commit()

    def load_snapshot(self, snapshot_key: str) -> ChangeRequestSnapshot | None:
        """读取上一次扫描的变更请求快照。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM snapshots WHERE snapshot_key = ?",
                (snapshot_key,),
            ).fetchone()
        if row is None:
            return None
        return ChangeRequestSnapshot.model_validate_json(row["payload"])

    def load_activity_cursor(
        self,
        provider: str,
        repository_id: str,
        number: int,
    ) -> dict[str, Any] | None:
        """读取 Provider 为单个 MR/PR 保存的不透明活动游标。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT cursor FROM provider_activity_cursors
                WHERE provider = ? AND repository_id = ? AND number = ?
                """,
                (provider, repository_id, number),
            ).fetchone()
        if row is None:
            return None
        value = json.loads(row["cursor"])
        return value if isinstance(value, dict) else None

    def snapshots_without_activity_cursor(
        self,
        provider: str,
        repository_id: str,
        *,
        limit: int = 100,
    ) -> list[ChangeRequestSnapshot]:
        """返回尚无活动游标或最新活动缓存的已有快照。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT snapshot.payload
                FROM snapshots AS snapshot
                LEFT JOIN provider_activity_cursors AS activity
                  ON activity.provider = ?
                 AND activity.repository_id = ?
                 AND activity.number = json_extract(snapshot.payload, '$.number')
                WHERE json_extract(snapshot.payload, '$.provider') = ?
                  AND json_extract(snapshot.payload, '$.repository_id') = ?
                  AND (
                      activity.provider IS NULL
                      OR COALESCE(
                          json_extract(
                              activity.cursor, '$.latest_activity_checked'
                          ),
                          0
                      ) != 1
                      OR json_extract(activity.cursor, '$.activity_error') IS NOT NULL
                  )
                ORDER BY snapshot.updated_at ASC
                LIMIT ?
                """,
                (provider, repository_id, provider, repository_id, limit),
            ).fetchall()
        return [
            ChangeRequestSnapshot.model_validate_json(row["payload"])
            for row in rows
        ]

    @staticmethod
    def _open_targets(connection: sqlite3.Connection, repository_id: str, provider: str) -> list[str]:
        """按受监控仓库和 Provider 筛选，多个开放请求共用同一目标时只取一次。"""

        rows = connection.execute(
            """SELECT DISTINCT json_extract(payload, '$.target_branch') AS branch
               FROM snapshots WHERE json_extract(payload, '$.state') = 'opened'
                 AND json_extract(payload, '$.repository_id') = ? AND json_extract(payload, '$.provider') = ?
               ORDER BY branch""",
            (repository_id, provider),
        )
        return [row[0] for row in rows if isinstance(row[0], str) and row[0]]

    def open_target_branches(self, repository_id: str, provider: str) -> list[str]:
        """只提供候选目标，实际预热前还需核对平台开放状态。"""

        with self.connect() as connection:
            return self._open_targets(connection, repository_id, provider)

    @staticmethod
    def _select_warmup_targets(
        connection: sqlite3.Connection, repository_id: str, policy: PreflightConfig, opened: list[str],
    ) -> dict[str, set[str]]:
        """在同一写事务内按规则推进最高版本。没有达到历史版本的开放目标时，该规则暂停。"""

        targets = policy.warmup_targets(opened)
        if not policy.warmup_latest_version_only:
            return targets
        selected: dict[str, set[str]] = {}
        for branch, rules in targets.items():
            # 精确项总能独立入选，但只能代表它真正胜出的通配符清理旧缓存。
            if branch in policy.trusted_warmup_branches:
                selected[branch] = set()
            version = warmup_version(branch)
            if version is None:
                continue
            for pattern in rules:
                row = connection.execute(
                    "SELECT highest_version FROM preflight_warmup_versions WHERE repository_id=? AND pattern=?",
                    (repository_id, pattern),
                ).fetchone()
                # 版本按数值逐段比较，避免字典序将 1.0.9 排在 1.0.13 之后。
                highest = tuple(map(int, row[0].split("."))) if row else ()
                if version < highest:
                    continue
                if version > highest:
                    connection.execute(
                        """INSERT INTO preflight_warmup_versions(repository_id, pattern, highest_version)
                           VALUES (?, ?, ?) ON CONFLICT(repository_id, pattern)
                           DO UPDATE SET highest_version=excluded.highest_version""",
                        (repository_id, pattern, ".".join(map(str, version))),
                    )
                selected.setdefault(branch, set()).add(pattern)
        return selected

    def select_warmup_targets(
        self, repository_id: str, provider: str, policy: PreflightConfig,
    ) -> dict[str, set[str]]:
        """空闲时也纳入开启选项前就已保存的开放目标。版本选择与快照读取不可交错。"""

        if not any("*" in rule for rule in policy.trusted_warmup_branches):
            return policy.warmup_targets([])
        with self.connect() as connection:
            if policy.warmup_latest_version_only:
                connection.execute("BEGIN IMMEDIATE")
            opened = self._open_targets(connection, repository_id, provider)
            return self._select_warmup_targets(connection, repository_id, policy, opened)

    def repository_snapshots(
        self,
        provider: str,
        repository_id: str,
    ) -> list[ChangeRequestSnapshot]:
        """返回指定仓库已经保存的全部 MR/PR 快照。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT payload FROM snapshots
                WHERE json_extract(payload, '$.provider') = ?
                  AND json_extract(payload, '$.repository_id') = ?
                ORDER BY updated_at ASC
                """,
                (provider, repository_id),
            ).fetchall()
        return [
            ChangeRequestSnapshot.model_validate_json(row["payload"])
            for row in rows
        ]

    @staticmethod
    def _latest_activity_from_cursor(
        cursor: dict[str, Any] | None,
    ) -> ChangeRequestActivity | None:
        """从兼容游标中读取最新 Provider 活动。"""

        if not cursor or not isinstance(cursor.get("latest_activity"), dict):
            return None
        try:
            return ChangeRequestActivity.model_validate(cursor["latest_activity"])
        except (TypeError, ValueError):
            return None

    def load_latest_activity(
        self,
        provider: str,
        repository_id: str,
        number: int,
    ) -> ChangeRequestActivity | None:
        """读取指定 MR/PR 已缓存的最新可触发 Provider 活动。"""

        cursor = self.load_activity_cursor(provider, repository_id, number)
        return self._latest_activity_from_cursor(cursor)

    def save_activity_cursor(
        self,
        provider: str,
        repository_id: str,
        number: int,
        cursor: dict[str, Any],
    ) -> None:
        """单独保存首次初始化的 Provider 活动游标。"""

        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO provider_activity_cursors (
                    provider, repository_id, number, cursor, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(provider, repository_id, number) DO UPDATE SET
                    cursor = excluded.cursor,
                    updated_at = excluded.updated_at
                """,
                (
                    provider,
                    repository_id,
                    number,
                    json.dumps(cursor, ensure_ascii=False),
                    time.time(),
                ),
            )

    @staticmethod
    def _insert_events(
        connection: sqlite3.Connection,
        events: Iterable[ChangeEvent],
        now: float,
        *,
        scanning: bool = False,
    ) -> int:
        """在已有事务中幂等写入事件并返回新增数量。"""

        inserted = 0
        for event in events:
            if event.type == TARGET_COMMITS_CHANGED_EVENT:
                payload = event.compact_payload()
            else:
                payload = event.model_dump_json()
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO event_inbox (
                    event_id, event_type, repository_id, number, payload,
                    status, attempts, created_at, updated_at, scan_status
                ) SELECT ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?
                  WHERE NOT EXISTS (SELECT 1 FROM event_receipts WHERE event_id = ?)
                """,
                (
                    event.id,
                    event.type,
                    event.repository_id,
                    event.number,
                    payload,
                    now,
                    now,
                    "writing" if scanning else "completed",
                    event.id,
                ),
            )
            inserted += cursor.rowcount
        return inserted

    @staticmethod
    def _resolve_source_generation(
        connection: sqlite3.Connection,
        *,
        repository_id: str,
        number: int,
        head_sha: str,
        now: float,
        increment_on_change: bool,
    ) -> int:
        """在事务内读取或推进 MR / PR 的单调源版本代次。"""

        row = connection.execute(
            """
            SELECT head_sha, generation
            FROM change_request_source_generations
            WHERE repository_id = ? AND number = ?
            """,
            (repository_id, number),
        ).fetchone()
        if row is None:
            generation = 1
            connection.execute(
                """
                INSERT INTO change_request_source_generations (
                    repository_id, number, head_sha, generation, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (repository_id, number, head_sha, generation, now),
            )
            return generation
        generation = int(row["generation"])
        if increment_on_change and str(row["head_sha"]) != head_sha:
            generation += 1
            connection.execute(
                """
                UPDATE change_request_source_generations
                SET head_sha = ?, generation = ?, updated_at = ?
                WHERE repository_id = ? AND number = ?
                """,
                (head_sha, generation, now, repository_id, number),
            )
        return generation

    def enqueue_events(
        self, events: Iterable[ChangeEvent], *, require_all: bool = False,
    ) -> int:
        """不改写快照，幂等追加管理员补发或其他外部产生的事件。"""

        now = time.time()
        pending = list(events)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            annotated: list[ChangeEvent] = []
            for event in pending:
                generation = event.source_generation
                if event.source_event_id is None:
                    generation = self._resolve_source_generation(
                        connection,
                        repository_id=event.repository_id,
                        number=event.number,
                        head_sha=event.current_snapshot.head_sha,
                        now=now,
                        increment_on_change=False,
                    )
                annotated.append(
                    event.model_copy(update={"source_generation": generation})
                )
            inserted = self._insert_events(connection, annotated, now)
            if require_all and inserted != len(pending):
                # 批量手动触发必须整体可见，冲突时回滚，不能让半个批次参与去重。
                raise ValueError("手动批次未能完整写入，请重新操作")
            connection.commit()
        return inserted

    @staticmethod
    def _check_preflight_rerun_target(
        db: sqlite3.Connection, run_id: str, repository_id: str, number: int, sha: str, generation: int,
    ) -> None:
        """入队和实际领取都在写锁内复查，防止排队时源版本或最新结果发生变化。"""

        if not db.execute(
            """SELECT 1 FROM snapshots s JOIN change_request_source_generations g
               ON s.snapshot_key=g.repository_id || ':' || g.number
               WHERE g.repository_id=? AND g.number=? AND g.head_sha=?
                 AND g.generation=? AND json_extract(s.payload,'$.state')='opened'""",
            (repository_id, number, sha, generation),
        ).fetchone():
            raise PreflightRerunConflict("MR / PR 已关闭或源提交已变化，请查看最新事件")
        latest = db.execute(
            """SELECT p.run_id, p.status, d.status AS diagnosis_status
               FROM preflight_runs p LEFT JOIN preflight_diagnoses d ON d.preflight_run_id=p.run_id
               WHERE p.repository_id=? AND p.number=? AND p.trigger_source='event'
               ORDER BY p.started_at DESC, p.rowid DESC LIMIT 1""",
            (repository_id, number),
        ).fetchone()
        if (not latest or latest["run_id"] != run_id
                or latest["status"] not in {"success", "failure", "timed_out", "error"}
                or latest["diagnosis_status"] in {"queued", "running"}):
            raise PreflightRerunConflict("CI 正在执行或记录已变化，请打开最新的已结束事件")

    def enqueue_preflight_rerun(self, event: ChangeEvent, *, max_attempts: int) -> None:
        """在同一写事务核实页面看到的终态和当前源版本，防止多次点击或并发入队。"""

        snapshot = event.current_snapshot
        if event.origin != "manual" or not event.source_event_id or not event.preflight_rerun_of:
            raise ValueError("缺少重新运行 CI 的来源事件或运行记录")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            params = {
                "source": event.source_event_id, "run": event.preflight_rerun_of,
                "repo": event.repository_id, "number": event.number, "sha": snapshot.head_sha,
                "attempts": max_attempts,
            }
            current = db.execute(
                """SELECT 1 FROM event_preflight_links l
                   JOIN preflight_runs p ON p.run_id=l.run_id
                   JOIN event_inbox e ON e.event_id=l.event_id
                   WHERE l.event_id=:source AND l.run_id=:run AND p.trigger_source='event'
                     AND p.repository_id=:repo AND p.number=:number AND p.head_sha=:sha
                     AND (e.status='completed' OR (e.status='failed' AND (e.retryable=0 OR e.attempts>=:attempts)))""",
                params,
            ).fetchone()
            if not current:
                raise ValueError("CI 正在执行或记录已变化，请打开最新的已结束事件")
            self._check_preflight_rerun_target(
                db, event.preflight_rerun_of, event.repository_id, event.number, snapshot.head_sha, event.source_generation,
            )
            if db.execute(
                """SELECT 1 FROM event_inbox WHERE repository_id=:repo AND number=:number
                   AND (status IN ('pending','processing','waiting_for_space')
                        OR (status='failed' AND retryable=1 AND attempts<:attempts))
                   AND json_extract(payload,'$.preflight_rerun_of')=:run""", params,
            ).fetchone():
                raise ValueError("该 CI 已提交重跑，请查看最新事件")
            if self._insert_events(db, [event], time.time()) != 1:
                raise ValueError("重跑事件已存在")

    def manual_events_for_batch(self, batch_id: str) -> list[ChangeEvent]:
        """读取完整手动批次，保留已结束候选，防止旧事件在重试或分页时补触发。"""

        if not batch_id:
            return []
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT payload FROM event_inbox
                WHERE json_extract(payload, '$.batch_id') = ?
                  AND json_extract(payload, '$.origin') = 'manual'
                ORDER BY created_at, event_id
                """,
                (batch_id,),
            ).fetchall()
        return [ChangeEvent.model_validate_json(row["payload"]) for row in rows]

    def load_event(self, event_id: str) -> ChangeEvent | None:
        """按事件 ID 读取完整事件载荷。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM event_inbox WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        if row is None:
            return None
        return ChangeEvent.model_validate_json(row["payload"])

    def load_event_context(self, event_id: str) -> ChangeEvent | None:
        """仅供 CI 诊断和审批链读取过期上下文，历史重放接口仍只读活动表。"""

        with self.connect() as connection:
            row = connection.execute(
                """SELECT payload FROM event_inbox WHERE event_id = :id
                   UNION ALL
                   SELECT payload FROM event_receipts WHERE event_id = :id AND payload IS NOT NULL
                   LIMIT 1""",
                {"id": event_id},
            ).fetchone()
        return ChangeEvent.model_validate_json(row["payload"]) if row else None

    def has_event_type(
        self,
        repository_id: str,
        number: int,
        event_type: str,
    ) -> bool:
        """判断指定 MR/PR 是否已经产生过某类事件。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM event_inbox
                WHERE repository_id = ?1 AND number = ?2 AND event_type = ?3
                UNION ALL SELECT 1 FROM event_receipts
                WHERE repository_id = ?1 AND number = ?2 AND event_type = ?3
                LIMIT 1
                """,
                (repository_id, number, event_type),
            ).fetchone()
        return row is not None

    def load_latest_detected_event(self, snapshot: ChangeRequestSnapshot) -> ChangeEvent | None:
        """只选当前源版本的真实扫描事件，不把手动重放再次当成检测结果。"""

        with self.connect() as connection:
            row = latest_detected_row(connection, snapshot)
        return ChangeEvent.model_validate_json(row["payload"]) if row else None

    def list_snapshots(
        self,
        limit: int | None = 100,
        *,
        offset: int = 0,
        repository_id: str | None = None,
        number: int | None = None,
        status: str | Sequence[str] | None = None,
        sort_by: str = "updated_at",
        sort_direction: str = "desc",
    ) -> list[dict[str, Any]]:
        """返回已扫描 MR/PR 的最新快照摘要，不暴露平台原始响应。"""

        sort_expressions = {
            "updated_at": "julianday(json_extract(snapshots.payload, '$.updated_at'))",
            "number": "CAST(json_extract(snapshots.payload, '$.number') AS INTEGER)",
            "scanned_at": "snapshots.updated_at",
            "latest_event_at": (
                "julianday(json_extract("
                "activity.cursor, '$.latest_activity.occurred_at'))"
            ),
        }
        if sort_by not in sort_expressions:
            raise ValueError(f"不支持的 MR/PR 排序字段：{sort_by}")
        normalized_direction = sort_direction.lower()
        if normalized_direction not in {"asc", "desc"}:
            raise ValueError(f"不支持的排序方向：{sort_direction}")
        sort_expression = sort_expressions[sort_by]
        order_direction = normalized_direction.upper()

        conditions: list[str] = []
        parameters: list[Any] = []
        if repository_id:
            conditions.append(
                "json_extract(snapshots.payload, '$.repository_id') = ?"
            )
            parameters.append(repository_id)
        if number is not None:
            conditions.append(
                "CAST(json_extract(snapshots.payload, '$.number') AS INTEGER) = ?"
            )
            parameters.append(number)
        statuses = [status] if isinstance(status, str) else list(status or ())
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            conditions.append(
                f"json_extract(snapshots.payload, '$.state') IN ({placeholders})"
            )
            parameters.extend(statuses)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit_clause = ""
        if limit is not None:
            limit_clause = "LIMIT ? OFFSET ?"
            parameters.extend((limit, max(0, offset)))
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT snapshots.snapshot_key, snapshots.payload,
                       snapshots.updated_at, activity.cursor AS activity_cursor,
                       EXISTS(
                           SELECT 1 FROM event_inbox event
                           WHERE event.repository_id = json_extract(snapshots.payload, '$.repository_id')
                             AND event.number = json_extract(snapshots.payload, '$.number')
                             AND event.event_type = 'change_request.discovered'
                           UNION ALL
                           SELECT 1 FROM event_receipts receipt
                           WHERE receipt.repository_id = json_extract(snapshots.payload, '$.repository_id')
                             AND receipt.number = json_extract(snapshots.payload, '$.number')
                             AND receipt.event_type = 'change_request.discovered'
                       ) AS discovered_event_emitted
                FROM snapshots
                LEFT JOIN provider_activity_cursors AS activity
                  ON activity.provider = json_extract(snapshots.payload, '$.provider')
                 AND activity.repository_id = json_extract(
                         snapshots.payload, '$.repository_id'
                     )
                 AND activity.number = json_extract(snapshots.payload, '$.number')
                {where}
                ORDER BY CASE WHEN {sort_expression} IS NULL THEN 1 ELSE 0 END ASC,
                         {sort_expression} {order_direction},
                         json_extract(snapshots.payload, '$.repository_id') ASC,
                         CAST(
                             json_extract(snapshots.payload, '$.number') AS INTEGER
                         ) DESC,
                         snapshots.snapshot_key ASC
                {limit_clause}
                """,
                parameters,
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            snapshot = ChangeRequestSnapshot.model_validate_json(row["payload"])
            activity_cursor = (
                json.loads(row["activity_cursor"])
                if row["activity_cursor"]
                else None
            )
            latest_activity = self._latest_activity_from_cursor(activity_cursor)
            latest_event_type = (
                activity_event_type(latest_activity.type)
                if latest_activity is not None
                else None
            )
            summary = snapshot.model_dump(mode="json", exclude={"raw"})
            summary.update(
                {
                    "snapshot_key": row["snapshot_key"],
                    "scanned_at": row["updated_at"],
                    "discovered_event_emitted": bool(row["discovered_event_emitted"]),
                    "latest_event_checked": bool(
                        activity_cursor
                        and activity_cursor.get("latest_activity_checked") is True
                    ),
                    "latest_event": (
                        {
                            "event_type": latest_event_type,
                            "provider_event_type": latest_activity.type,
                            "provider_event_id": latest_activity.id,
                            "occurred_at": (
                                latest_activity.occurred_at.isoformat()
                                if latest_activity.occurred_at is not None
                                else None
                            ),
                        }
                        if latest_activity is not None and latest_event_type is not None
                        else None
                    ),
                }
            )
            activity_error = (activity_cursor or {}).get("activity_error")
            summary["latest_event_error"] = activity_error
            # 平台事件列不混入系统事件；手动候选单独声明来源。
            latest_event = summary["latest_event"]
            manual_event = {**latest_event, "source": "platform"} if latest_event and not activity_error else None
            if manual_event is None:
                detected = self.load_latest_detected_event(snapshot)
                if detected is not None:
                    manual_event = {
                        "event_type": detected.type, "source": "system",
                        "source_event_id": detected.id,
                        "occurred_at": detected.occurred_at.isoformat(),
                    }
            summary["manual_event"] = manual_event
            results.append(summary)
        return results

    def count_snapshots(
        self,
        *,
        repository_id: str | None = None,
        number: int | None = None,
        status: str | Sequence[str] | None = None,
    ) -> int:
        """返回与快照列表筛选条件一致的记录总数。"""

        conditions: list[str] = []
        parameters: list[Any] = []
        if repository_id:
            conditions.append("json_extract(payload, '$.repository_id') = ?")
            parameters.append(repository_id)
        if number is not None:
            conditions.append(
                "CAST(json_extract(payload, '$.number') AS INTEGER) = ?"
            )
            parameters.append(number)
        statuses = [status] if isinstance(status, str) else list(status or ())
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            conditions.append(
                f"json_extract(payload, '$.state') IN ({placeholders})"
            )
            parameters.extend(statuses)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with self.connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS count FROM snapshots {where}",
                parameters,
            ).fetchone()
        return int(row["count"])

    def get_change_request_detail(
        self,
        repository_id: str,
        number: int,
    ) -> dict[str, Any] | None:
        """按需返回 MR/PR 当前快照及其全部关联事件摘要。"""

        snapshots = self.list_snapshots(
            None,
            repository_id=repository_id,
            number=number,
        )
        if not snapshots:
            return None
        return {
            **snapshots[0],
            "events": self.list_events(
                None,
                repository_id=repository_id,
                number=number,
            ),
        }

    def save_snapshot_and_events(
        self,
        snapshot: ChangeRequestSnapshot,
        events: Iterable[ChangeEvent],
        *,
        activity_cursor: dict[str, Any] | None = None,
        scanning: bool = False,
        warmup_policy: PreflightConfig | None = None,
    ) -> int:
        """在一个事务中更新快照、预热最高版本、事件和可选 Provider 活动游标。"""

        now = time.time()
        pending = list(events)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            generation = self._resolve_source_generation(
                connection,
                repository_id=snapshot.repository_id,
                number=snapshot.number,
                head_sha=snapshot.head_sha,
                now=now,
                increment_on_change=True,
            )
            annotated = [
                event.model_copy(update={"source_generation": generation})
                for event in pending
            ]
            inserted = self._insert_events(connection, annotated, now, scanning=scanning)
            connection.execute(
                """
                INSERT INTO snapshots (snapshot_key, payload, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(snapshot_key) DO UPDATE SET
                    payload = excluded.payload,
                    updated_at = excluded.updated_at
                """,
                (snapshot.key, snapshot.model_dump_json(), now),
            )
            # 不能等空闲调度或预热成功才记录，较新版本可能在两次探测之间就已合并。
            if (snapshot.state == "opened" and warmup_policy is not None
                    and warmup_policy.warmup_latest_version_only and warmup_policy.auto_warmup_enabled):
                self._select_warmup_targets(
                    connection, snapshot.repository_id, warmup_policy, [snapshot.target_branch],
                )
            if activity_cursor is not None:
                connection.execute(
                    """
                    INSERT INTO provider_activity_cursors (
                        provider, repository_id, number, cursor, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(provider, repository_id, number) DO UPDATE SET
                        cursor = excluded.cursor,
                        updated_at = excluded.updated_at
                    """,
                    (
                        snapshot.provider,
                        snapshot.repository_id,
                        snapshot.number,
                        json.dumps(activity_cursor, ensure_ascii=False),
                        now,
                    ),
                )
            connection.commit()
        return inserted

    def finish_scan_batch(
        self, repository_id: str, batch_id: str, *, watermark: dict[str, str] | None = None,
    ) -> None:
        """仅整仓成功才同时确认批次和推进水位，失败保留已写入的事件供独立调度。"""

        with self.connect() as connection:
            connection.execute(
                """UPDATE event_inbox SET scan_status=?
                   WHERE repository_id=? AND scan_status='writing' AND json_extract(payload, '$.batch_id')=?""",
                ("completed" if watermark is not None else "failed", repository_id, batch_id),
            )
            if watermark is not None:
                self._write_service_state(connection, f"repository_scan:{repository_id}", watermark)

    def newer_source_head(self, repository_id: str, number: int, generation: int) -> str | None:
        """只返回同一变更请求中代次更高的提交，忽略同一提交上的状态或标签变化。"""

        with self.connect() as connection:
            row = connection.execute(
                """SELECT head_sha FROM change_request_source_generations
                   WHERE repository_id = ? AND number = ? AND generation > ?""",
                (repository_id, number, generation),
            ).fetchone()
        return row["head_sha"] if row else None

    def source_generation(self, repository_id: str, number: int) -> int | None:
        """读取 MR / PR 当前已观察到的源版本代次。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT generation FROM change_request_source_generations
                WHERE repository_id = ? AND number = ?
                """,
                (repository_id, number),
            ).fetchone()
        return int(row["generation"]) if row is not None else None

    def pending_events(self, limit: int = 100) -> list[ChangeEvent]:
        """按创建顺序读取待处理或待重试事件。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT payload FROM event_inbox
                WHERE status = 'pending' OR (status = 'failed' AND retryable = 1)
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [ChangeEvent.model_validate_json(row["payload"]) for row in rows]

    @staticmethod
    def _inbox_tip(connection: sqlite3.Connection) -> InboxTip:
        """同一快照内读取队尾和写入中的事件数，后者只扫描未完成批次的部分索引。"""

        # 只有插入新行才会进入 writing。队尾不变时，任一批次成功或失败都会使计数下降。
        row = connection.execute("""
            SELECT (SELECT event_id FROM event_inbox ORDER BY rowid DESC LIMIT 1),
                   (SELECT COUNT(*) FROM event_inbox WHERE scan_status='writing')
        """).fetchone()
        return InboxTip(*row)

    def inbox_tip(self) -> InboxTip:
        """未写入新事件时无需反复反序列化整个排队列表。"""

        with self.connect() as connection:
            return self._inbox_tip(connection)

    @staticmethod
    def _pending_scan_rows(
        connection: sqlite3.Connection, *, repository_id: str | None = None,
    ) -> list[sqlite3.Row]:
        """复查使用同仓库的完整队列，较早的待处理事件也可能连接多个去重组。"""

        return connection.execute(
            """
            SELECT e.rowid AS position, event_id, payload,
                (SELECT json_group_array(rule_name) FROM event_rule_suppressions s
                 WHERE s.event_id = e.event_id) AS suppressed
            FROM event_inbox e
            WHERE status = 'pending' AND attempts = 0 AND scan_status = 'completed'
              AND (:repo IS NULL OR e.repository_id = :repo)
              AND COALESCE(json_extract(payload, '$.origin'), 'scanner') = 'scanner'
              AND NOT EXISTS (SELECT 1 FROM event_agent_dispatches d WHERE d.event_id = e.event_id)
              AND NOT EXISTS (SELECT 1 FROM event_preflight_links l WHERE l.event_id = e.event_id)
            ORDER BY e.rowid
            """,
            {"repo": repository_id},
        ).fetchall()

    @staticmethod
    def _scan_candidates(rows: list[sqlite3.Row]) -> tuple[list[ChangeEvent], dict[str, set[str]]]:
        """保持入队顺序和按规则记录的跳过状态。"""

        return (
            [ChangeEvent.model_validate_json(row["payload"]) for row in rows],
            {row["event_id"]: set(json.loads(row["suppressed"])) for row in rows if row["suppressed"] != "[]"},
        )

    def pending_scan_candidates(
        self, expected_tip: InboxTip | None = None,
    ) -> tuple[list[ChangeEvent], dict[str, set[str]]] | None:
        """None 表示采样后队列已变化，不能当作没有候选继续领取。"""

        with self.connect() as connection:
            connection.execute("BEGIN")
            if expected_tip is not None and self._inbox_tip(connection) != expected_tip:
                return None
            rows = self._pending_scan_rows(connection)
        return self._scan_candidates(rows)

    def apply_scan_deduplication(
        self, expected_tip: InboxTip, candidates: dict[str, set[str]],
        suppressions: list[tuple[str, str]], terminal: dict[str, str],
    ) -> bool:
        """复核后一次提交整轮去重。False 表示未写入，调度器须重新选胜。"""

        # 规则匹配和参数准备都在锁外完成。只复核有写入的仓库，不读取事件正文。
        ids = json.dumps(list(candidates))
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._inbox_tip(connection) != expected_tip:
                return False
            # 同一队尾下其他任务也可能已领取候选或跳过部分规则，包括本轮的胜者。
            rows = connection.execute("""
                SELECT e.event_id, s.rule_name FROM event_inbox e
                LEFT JOIN event_rule_suppressions s ON s.event_id = e.event_id
                WHERE e.event_id IN (SELECT value FROM json_each(?))
                  AND e.status='pending' AND e.attempts=0 AND e.scan_status='completed'
                  AND NOT EXISTS (SELECT 1 FROM event_agent_dispatches d WHERE d.event_id=e.event_id)
                  AND NOT EXISTS (SELECT 1 FROM event_preflight_links l WHERE l.event_id=e.event_id)
            """, (ids,))
            current: dict[str, set[str]] = {}
            for event_id, rule in rows:
                skipped = current.setdefault(event_id, set())
                if rule is not None:
                    skipped.add(rule)
            if current != candidates:
                return False
            connection.executemany(
                "INSERT INTO event_rule_suppressions (event_id, rule_name) VALUES (?, ?)",
                suppressions,
            )
            now = time.time()
            connection.executemany("""
                UPDATE event_inbox SET status='unmatched', error=NULL, queue_reason=NULL,
                    unmatched_reason=?, updated_at=? WHERE event_id=?
            """, ((reason, now, event_id) for event_id, reason in terminal.items()))
        return True

    def suppress_event_rules(self, pairs: Iterable[tuple[str, str]]) -> None:
        """按事件和规则持久化部分去重，避免较新的事件完成后旧调用在下一轮复活。"""

        with self.connect() as connection:
            connection.executemany(
                """INSERT OR IGNORE INTO event_rule_suppressions (event_id, rule_name)
                   SELECT event_id, ? FROM event_inbox
                   WHERE event_id = ? AND status = 'pending' AND attempts = 0""",
                ((rule, event_id) for event_id, rule in pairs),
            )

    def pending_event_resources(
        self,
        max_attempts: int,
        limit: int = 100,
        *,
        scanning: Sequence[tuple[str, str]] = (),
        excluded_repositories: Sequence[str] = (),
    ) -> list[tuple[str, int]]:
        """按最早事件顺序返回存在待处理工作的变更请求。"""

        # 在分页前排除仍在写入的自动批次，避免慢仓的前 100 个 PR 挡住已扫完的仓库。
        exclusion = ""
        parameters: list[Any] = [max_attempts]
        if scanning:
            pairs = ", ".join("(?, ?)" for _ in scanning)
            exclusion = f"""
                AND (json_extract(payload, '$.origin') = 'manual'
                     OR (repository_id, COALESCE(json_extract(payload, '$.batch_id'), ''))
                        NOT IN (VALUES {pairs}))
            """
            for pair in scanning:
                parameters.extend(pair)
        # 在分页前排除维护仓库，避免它的待办挤占其他仓库的整页名额。
        if excluded_repositories:
            placeholders = ",".join("?" for _ in excluded_repositories)
            exclusion += f" AND repository_id NOT IN ({placeholders})"
            parameters.extend(excluded_repositories)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT repository_id, number, MIN(created_at) AS first_created_at
                FROM event_inbox
                WHERE (status = 'pending'
                   OR (status = 'failed' AND attempts < ? AND retryable = 1))
                {exclusion}
                GROUP BY repository_id, number
                ORDER BY first_created_at ASC, repository_id ASC, number ASC
                LIMIT ?
                """,
                (*parameters, limit),
            ).fetchall()
        return [(str(row["repository_id"]), int(row["number"])) for row in rows]

    def pending_events_for_resource(
        self,
        repository_id: str,
        number: int,
        *,
        max_attempts: int,
        limit: int = 100,
    ) -> list[ChangeEvent]:
        """读取单个 PR / MR 尚未处理的事件。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT payload FROM event_inbox
                WHERE repository_id = ? AND number = ?
                  AND (
                      status = 'pending'
                      OR (status = 'failed' AND attempts < ? AND retryable = 1)
                  )
                ORDER BY created_at ASC, event_id ASC
                LIMIT ?
                """,
                (repository_id, number, max_attempts, limit),
            ).fetchall()
        return [ChangeEvent.model_validate_json(row["payload"]) for row in rows]

    def has_retryable_failed_events_for_resource(
        self,
        repository_id: str,
        number: int,
        *,
        max_attempts: int,
    ) -> bool:
        """判断指定变更请求是否仍有允许重试的失败事件。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM event_inbox
                WHERE repository_id = ? AND number = ?
                  AND status = 'failed' AND attempts < ? AND retryable = 1
                LIMIT 1
                """,
                (repository_id, number, max_attempts),
            ).fetchone()
        return row is not None

    def set_event_queue_reason(
        self,
        event_ids: Iterable[str],
        reason: str | None,
    ) -> None:
        """记录待处理事件尚未被领取的结构化原因。"""

        ids = tuple(dict.fromkeys(event_ids))
        if not ids:
            return
        placeholders = ", ".join("?" for _ in ids)
        with self.connect() as connection:
            connection.execute(
                f"""
                UPDATE event_inbox
                SET queue_reason = ?, updated_at = ?
                WHERE event_id IN ({placeholders}) AND status = 'pending'
                """,
                (reason, time.time(), *ids),
            )

    def settle_pending_events_as_unmatched(
        self,
        event_ids: Iterable[str],
    ) -> tuple[str, ...]:
        """原子收敛仍待处理的未匹配事件，并返回实际完成的事件 ID。"""

        ids = tuple(dict.fromkeys(event_ids))
        if not ids:
            return ()
        placeholders = ", ".join("?" for _ in ids)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                f"""
                SELECT event_id FROM event_inbox
                WHERE event_id IN ({placeholders}) AND status = 'pending'
                """,
                ids,
            ).fetchall()
            pending_ids = {str(row["event_id"]) for row in rows}
            if pending_ids:
                pending_placeholders = ", ".join("?" for _ in pending_ids)
                connection.execute(
                    f"""
                    UPDATE event_inbox
                    SET status = 'unmatched', error = NULL,
                        queue_reason = NULL, unmatched_reason = NULL, updated_at = ?
                    WHERE event_id IN ({pending_placeholders})
                      AND status = 'pending'
                    """,
                    (time.time(), *pending_ids),
                )
            connection.commit()
        return tuple(event_id for event_id in ids if event_id in pending_ids)

    def settle_events_as_unmatched(
        self,
        event_ids: Iterable[str],
        *,
        max_attempts: int,
        reason: str | None = None,
    ) -> tuple[str, ...]:
        """原子收敛当前可重试事件，供扫描周期去重抑制旧事件。"""

        ids = tuple(dict.fromkeys(event_ids))
        if not ids:
            return ()
        placeholders = ", ".join("?" for _ in ids)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                f"""
                SELECT event_id FROM event_inbox
                WHERE event_id IN ({placeholders})
                  AND (
                      status = 'pending'
                      OR (status = 'failed' AND attempts < ? AND retryable = 1)
                  )
                """,
                (*ids, max_attempts),
            ).fetchall()
            matched_ids = {str(row["event_id"]) for row in rows}
            if matched_ids:
                matched_placeholders = ", ".join("?" for _ in matched_ids)
                connection.execute(
                    f"""
                    UPDATE event_inbox
                    SET status = 'unmatched', error = NULL,
                        queue_reason = NULL, unmatched_reason = ?, updated_at = ?
                    WHERE event_id IN ({matched_placeholders})
                      AND (
                          status = 'pending'
                          OR (status = 'failed' AND attempts < ? AND retryable = 1)
                      )
                    """,
                    (reason, time.time(), *matched_ids, max_attempts),
                )
            connection.commit()
        return tuple(event_id for event_id in ids if event_id in matched_ids)

    def claim_event(self, event_id: str, max_attempts: int) -> bool:
        """单事件领取沿用批次的原子检查。"""

        return bool(self.claim_event_batch([event_id], max_attempts))

    def claim_event_batch(
        self, event_ids: Sequence[str], max_attempts: int, *, expected_tip: InboxTip | None = None,
    ) -> dict[str, set[str]] | None:
        """在同一事务复查队列版本并领取批次。None 表示须先重新去重。"""

        if not event_ids:
            return {}
        placeholders = ",".join("?" for _ in event_ids)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if expected_tip is not None and self._inbox_tip(connection) != expected_tip:
                return None
            rows = connection.execute(
                f"""SELECT e.event_id, s.rule_name FROM event_inbox e
                    LEFT JOIN event_rule_suppressions s ON s.event_id = e.event_id
                    WHERE e.event_id IN ({placeholders}) AND e.attempts < ?
                      AND (e.status = 'pending' OR (e.status = 'failed' AND e.retryable = 1))""",
                (*event_ids, max_attempts),
            ).fetchall()
            claimed: dict[str, set[str]] = {}
            for row in rows:
                suppressed = claimed.setdefault(row["event_id"], set())
                if row["rule_name"] is not None:
                    suppressed.add(row["rule_name"])
            now = time.time()
            connection.executemany(
                """UPDATE event_inbox SET status = 'processing', attempts = attempts + 1,
                   error = NULL, queue_reason = NULL, unmatched_reason = NULL,
                   error_code = NULL, retryable = 1, updated_at = ? WHERE event_id = ?""",
                ((now, event_id) for event_id in claimed),
            )
        return claimed

    def scan_replacements(
        self, checks: dict[tuple[str, str], ScanReplacement],
    ) -> dict[tuple[str, str], ChangeEvent]:
        """按同一快照复查活跃规则。只处理首轮自动任务，必须有已确认的更新批次。"""

        if not checks:
            return {}
        with self.connect() as connection:
            connection.execute("BEGIN")
            return self._scan_replacements(connection, checks)

    def _scan_replacements(
        self, connection: sqlite3.Connection, checks: dict[tuple[str, str], ScanReplacement],
    ) -> dict[tuple[str, str], ChangeEvent]:
        """读取和登记复用同一套选胜条件，写事务内不另开连接。"""

        ids = list(dict.fromkeys(key[0] for key in checks))
        sources = connection.execute(
            """SELECT rowid, event_id, repository_id, number FROM event_inbox
               WHERE event_id IN (SELECT value FROM json_each(?))
                 AND attempts=1 AND status IN ('processing','triggered')
                 AND COALESCE(json_extract(payload,'$.origin'),'scanner')='scanner'""",
            (json.dumps(ids),),
        ).fetchall()
        if not sources:
            return {}
        # 一份检查只服务同一仓库的一批事件。大多数轮询没有新扫描，跳过事件正文读取。
        repo = sources[0]["repository_id"]
        first = min(row["rowid"] for row in sources)
        if not connection.execute(
            """SELECT 1 FROM event_inbox NOT INDEXED WHERE rowid>? AND repository_id=?
               AND scan_status='completed' LIMIT 1""", (first, repo),
        ).fetchone():
            return {}
        rows = self._pending_scan_rows(connection, repository_id=repo)
        # 分支规则可以跨 PR。另一 PR 可能在本任务的两次检查之间已被领取甚至完成。
        taken = connection.execute(
            """SELECT e.rowid AS position, event_id, payload,
                  (SELECT json_group_array(rule_name) FROM event_rule_suppressions s
                   WHERE s.event_id = e.event_id) AS suppressed
               FROM event_inbox e NOT INDEXED WHERE repository_id=? AND e.rowid>? AND number<>?
                 AND scan_status='completed' AND attempts>0
                 AND status IN ('processing','triggered','completed','failed','waiting_for_space')
                 AND COALESCE(json_extract(payload,'$.origin'),'scanner')='scanner'""",
            (repo, first, sources[0]["number"]),
        ).fetchall()
        rows.extend(taken)
        if not rows:
            return {}
        rows.sort(key=lambda row: row["position"])
        events, suppressed = self._scan_candidates(rows)
        positions = {row["event_id"]: row["position"] for row in rows}
        previous = {row["event_id"]: row["rowid"] for row in sources}
        replacements = {}
        for key, select in checks.items():
            if key[0] in previous:
                winner = select(events, suppressed)
                if winner and positions[winner.id] > previous[key[0]]:
                    replacements[key] = winner
        return replacements

    def _recheck_after_ci(
        self,
        connection: sqlite3.Connection,
        checks: dict[tuple[str, str], ScanReplacement],
        *, queued: bool = False,
    ) -> set[tuple[str, str]]:
        """已登记的调用只在各自的排队或运行边界退出，不在重新登记时改写。"""

        if not queued:
            dispatched = {
                (row["event_id"], row["rule_name"]) for row in connection.execute(
                    """SELECT event_id,rule_name FROM event_agent_dispatches
                       WHERE event_id IN (SELECT value FROM json_each(?))""",
                    (json.dumps(list({key[0] for key in checks})),),
                )
            }
            checks = {key: select for key, select in checks.items() if key not in dispatched}
        winners = self._scan_replacements(connection, checks) if checks else {}
        # 同规则的多个 Agent 可能先后退出，保留第一次替代的对象。
        connection.executemany(
            """INSERT OR IGNORE INTO event_rule_suppressions(event_id,rule_name,post_ci_replacement)
               VALUES (?, ?, ?)""",
            [(event, name, winner.id) for (event, name), winner in winners.items()],
        )
        return set(winners)

    def supersede_deferred_reviews(
        self, checks: dict[tuple[str, str], ScanReplacement],
    ) -> set[tuple[str, str]]:
        """交接后先结清过时的排队记录，防止旧 CI 已失效时再也走不到 Agent 准入。"""

        skipped = set()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            deferred = connection.execute(
                """SELECT run_id, event_id, rule_name FROM agent_runs
                   WHERE status='queued' AND queue_reason='backend_update' AND parent_run_id IS NULL
                     AND event_id IN (SELECT value FROM json_each(?))""",
                (json.dumps(list({key[0] for key in checks})),),
            ).fetchall()
            for row in deferred:
                key = (row["event_id"], row["rule_name"])
                if key in checks and self._supersede_queued_agent(connection, row["run_id"], checks[key]):
                    skipped.add(key)
        return skipped

    def record_event_dispatches(
        self,
        event_ids: Iterable[str],
        dispatches: Iterable[tuple[str, str, str, str]],
        *,
        post_ci_checks: dict[tuple[str, str], ScanReplacement] | None = None,
    ) -> set[tuple[str, str]]:
        """原子记录调度关系，返回 CI 通过后被更新事件替代的事件与规则。"""

        ids = tuple(dict.fromkeys(event_ids))
        items = tuple(dispatches)
        now = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            skipped = self._recheck_after_ci(connection, post_ci_checks) if post_ci_checks else set()
            if skipped:
                items = tuple(item for item in items if (item[0], item[2]) not in skipped)
                # 已通过 CI 的事件由编排器正常结算，不覆盖其他直接触发的规则状态。
                ids = tuple(dict.fromkeys(item[0] for item in items))
            matched_ids = {event_id for event_id, *_ in items}
            connection.executemany(
                """
                INSERT OR IGNORE INTO event_agent_dispatches (
                    event_id, idempotency_key, rule_name, agent_name, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [(*item, now) for item in items],
            )
            for event_id in ids:
                connection.execute(
                    """
                    UPDATE event_inbox
                    SET status = ?, error = NULL, queue_reason = NULL,
                        unmatched_reason = NULL, updated_at = ?
                    WHERE event_id = ?
                    """,
                    (
                        "triggered" if event_id in matched_ids else "unmatched",
                        now,
                        event_id,
                    ),
                )
            connection.commit()
        return skipped

    def finish_event(
        self,
        event_id: str,
        *,
        error: str | None = None,
        status: str | None = None,
        retryable: bool = True,
        error_code: str | None = None,
        unmatched_reason: str | None = None,
    ) -> None:
        """将事件标记为指定的终态，默认根据错误选择完成或失败。"""

        final_status = status or ("failed" if error else "completed")

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE event_inbox
                SET status = ?, error = ?, retryable = ?, error_code = ?, queue_reason = NULL,
                    unmatched_reason = ?, updated_at = ?
                WHERE event_id = ?
                """,
                (
                    final_status, error, int(retryable), error_code,
                    unmatched_reason if final_status == "unmatched" else None,
                    time.time(), event_id,
                ),
            )

    def release_event_after_service_shutdown(self, event_id: str, *, updating: bool = False) -> bool:
        """服务停止时退回事件，并抵消本轮领取增加的尝试次数。"""

        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE event_inbox
                SET status = 'pending',
                    attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                    error = ?,
                    error_code = NULL, retryable = 1,
                    queue_reason = NULL, unmatched_reason = NULL, updated_at = ?
                WHERE event_id = ?
                  AND status IN ('processing', 'triggered', 'failed')
                """,
                (None if updating else "服务停止中断，事件已重新入队", time.time(), event_id),
            )
        return cursor.rowcount == 1

    def finalize_terminal_target_event_context(self, event_id: str) -> bool:
        """为终态目标分支事件固化运行上下文，并保留事件供历史查询。"""

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT payload FROM event_inbox
                WHERE event_id = ? AND event_type = ?
                  AND status IN ('completed', 'unmatched', 'failed', 'cancelled')
                """,
                (event_id, TARGET_COMMITS_CHANGED_EVENT),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            event = ChangeEvent.model_validate_json(row["payload"])
            snapshot = event.current_snapshot
            connection.execute(
                """
                UPDATE agent_runs
                SET repository_id = COALESCE(repository_id, ?),
                    change_request_number = COALESCE(change_request_number, ?),
                    change_request_title = COALESCE(change_request_title, ?),
                    change_request_url = COALESCE(change_request_url, ?)
                WHERE event_id = ?
                """,
                (
                    event.repository_id,
                    event.number,
                    snapshot.title,
                    snapshot.web_url,
                    event_id,
                ),
            )
            connection.commit()
        return True

    def begin_preflight_diagnosis(self, run_id: str, agent_name: str, *, skip_reason: str | None = None) -> bool:
        """按 CI 运行原子占位，复用事件和并发调度都只生成一份报告。"""

        now = time.time()
        with self.connect() as connection:
            cursor = connection.execute(
                """INSERT OR IGNORE INTO preflight_diagnoses
                   (preflight_run_id, agent_name, status, error, created_at, finished_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (run_id, agent_name, "skipped" if skip_reason else "queued", skip_reason, now, now if skip_reason else None),
            )
            return cursor.rowcount == 1

    def retry_preflight_diagnosis(
        self, run_id: str, agent_name: str, *, expected_attempt: int, ci_attempt: int,
    ) -> int:
        """仅领取用户看到的失败轮次，防止并发点击或旧页面重放。"""

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT d.attempt, d.status, p.output FROM preflight_diagnoses d
                   JOIN preflight_runs p ON p.run_id = d.preflight_run_id
                   WHERE p.run_id = ? AND p.trigger_source = 'event' AND p.attempts = ?
                     AND p.status IN ('failure', 'timed_out', 'error')""",
                (run_id, ci_attempt),
            ).fetchone()
            if not row or row["attempt"] != expected_attempt or row["status"] not in {"failed", "timed_out", "cancelled"}:
                raise ValueError("诊断状态已变化，只有失败、超时或取消的诊断可以重试")
            # 与 iter_preflight_output 一致，历史记录没有分块时可使用保留的终态输出。
            if not (row["output"] or "").strip() and not connection.execute(
                """SELECT 1 FROM preflight_logs WHERE run_id = ? AND event_type = 'output'
                   AND length(trim(payload)) > 0 LIMIT 1""", (run_id,),
            ).fetchone():
                raise ValueError("没有可用的本地 CI 日志，无法重新诊断")
            connection.execute(
                """INSERT INTO preflight_diagnosis_history
                   (preflight_run_id, attempt, agent_name, status, agent_run_id, error, comment_error, created_at, finished_at)
                   SELECT preflight_run_id, attempt, agent_name, status, agent_run_id, error, comment_error, created_at, finished_at
                   FROM preflight_diagnoses WHERE preflight_run_id = ?""", (run_id,),
            )
            connection.execute(
                """UPDATE preflight_diagnoses SET attempt = attempt + 1, agent_name = ?, status = 'queued',
                   agent_run_id = NULL, report = '', error = NULL, comment_error = NULL, created_at = ?, finished_at = NULL
                   WHERE preflight_run_id = ?""", (agent_name, time.time(), run_id),
            )
        return expected_attempt + 1

    def link_preflight_diagnosis_run(self, run_id: str, agent_run_id: str, *, attempt: int = 1) -> None:
        """只登记本轮排队运行，供管理页查看日志和取消。"""

        with self.connect() as connection:
            connection.execute(
                """UPDATE preflight_diagnoses SET agent_run_id = ?
                   WHERE preflight_run_id = ? AND attempt = ? AND status = 'queued' AND agent_run_id IS NULL""",
                (agent_run_id, run_id, attempt),
            )

    def mark_preflight_diagnosis_running(self, run_id: str, agent_run_id: str, *, attempt: int = 1) -> bool:
        """仅允许本轮关联运行从排队转为诊断中，忽略重复或迟到的执行回调。"""

        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE preflight_diagnoses SET status = 'running'
                   WHERE preflight_run_id = ? AND attempt = ? AND agent_run_id = ? AND status = 'queued'""",
                (run_id, attempt, agent_run_id),
            )
        return cursor.rowcount == 1

    def finish_preflight_diagnosis(
        self, run_id: str, *, status: str, report: str = "", error: str | None = None, attempt: int = 1,
    ) -> None:
        """诊断终态与 CI 结果分开保存，中断恢复后的迟到结果不再覆盖。"""

        if status not in {"completed", "failed", "timed_out", "cancelled"}:
            raise ValueError("无效的 CI 诊断终态")
        with self.connect() as connection:
            connection.execute(
                """UPDATE preflight_diagnoses SET status = ?, report = ?, error = ?, finished_at = ?
                   WHERE preflight_run_id = ? AND attempt = ? AND status IN ('queued', 'running')""",
                (status, report, error, time.time(), run_id, attempt),
            )

    def get_preflight_diagnosis(self, run_id: str) -> dict[str, Any] | None:
        """读取报告或跳过、失败原因，不触发新的诊断。"""

        with self.connect() as connection:
            row = connection.execute("SELECT * FROM preflight_diagnoses WHERE preflight_run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def set_preflight_diagnosis_comment_error(self, run_id: str, error: str | None, *, attempt: int | None = None) -> None:
        """评论同步失败仍保留本地完整报告。"""

        with self.connect() as connection:
            connection.execute(
                """UPDATE preflight_diagnoses SET comment_error = ?
                   WHERE preflight_run_id = ? AND (? IS NULL OR attempt = ?)""", (error, run_id, attempt, attempt),
            )

    def latest_preflight_run_id(self, repository_id: str, number: int) -> str | None:
        """报告写回只针对同一 MR/PR 最新的真实 CI，兼容同 SHA 重跑。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT run_id FROM preflight_runs WHERE repository_id = ? AND number = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (repository_id, number),
            ).fetchone()
        return str(row["run_id"]) if row else None

    def enqueue_preflight_log_delivery(
        self, run_id: str, *, refresh: bool = False, cleanup_only: bool = False,
    ) -> None:
        """仅允许已发布的自动 CI 和明确保留共享门禁的异常报告入队。"""

        with self.connect() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO preflight_log_deliveries (run_id, ci_attempt, cleanup_only)
                SELECT run_id, attempts, ? FROM preflight_runs WHERE run_id=?
                AND trigger_source='event' AND (status_published=1 OR (github_report_only=1 AND status='error'))
                AND status IN ('success', 'failure', 'timed_out', 'error', 'cancelled')""",
                (cleanup_only, run_id),
            )
            if refresh:
                # 新诊断是新材料；运行中的旧发布不能用其终态覆盖这次刷新请求。
                connection.execute(
                    """UPDATE preflight_log_deliveries SET revision=revision+1, cleanup_only=0,
                    status='queued', attempts=0, error=NULL, next_attempt_at=0
                    WHERE run_id=? AND ci_attempt=(SELECT attempts FROM preflight_runs WHERE run_id=?)""",
                    (run_id, run_id),
                )

    def mark_preflight_cleanup_only(self, run_id: str, ci_attempt: int, revision: int) -> None:
        """报告入口已发布。清理重试不能重复发布状态，也不能覆盖并发到达的诊断刷新。"""

        with self.connect() as connection:
            connection.execute(
                """UPDATE preflight_log_deliveries SET cleanup_only=1
                WHERE run_id=? AND ci_attempt=? AND revision=?""", (run_id, ci_attempt, revision),
            )

    def pending_preflight_log_deliveries(self) -> list[dict[str, Any]]:
        """读取当前执行尝试的待办；running 项可在进程中断后由租约保护恢复。"""

        with self.connect() as connection:
            rows = connection.execute(
                """SELECT job.*, run.repository_id FROM preflight_log_deliveries AS job
                JOIN preflight_runs AS run ON run.run_id=job.run_id AND run.attempts=job.ci_attempt
                WHERE job.status IN ('queued', 'running') AND job.next_attempt_at<=?
                AND (run.status_published=1 OR (run.github_report_only=1 AND run.status='error'))
                AND run.status NOT IN ('running', 'waiting_for_space')
                ORDER BY run.started_at LIMIT 32""", (time.time(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_preflight_log_delivery(self, run_id: str) -> dict[str, Any] | None:
        """附件发布状态单独展示，不与测试终态混淆。"""

        with self.connect() as connection:
            row = connection.execute(
                """SELECT job.* FROM preflight_log_deliveries AS job JOIN preflight_runs AS run
                ON run.run_id=job.run_id AND run.attempts=job.ci_attempt WHERE job.run_id=?""",
                (run_id,),
            ).fetchone()
        return {**dict(row), "cleanup_only": bool(row["cleanup_only"])} if row else None

    @staticmethod
    def preflight_log_delivery_key(run_id: str, ci_attempt: int) -> str:
        """同次执行的投递领取和终态结算使用同一把租约。"""

        return f"ci-log-delivery:{run_id}:{ci_attempt}"

    def update_preflight_log_delivery(
        self, run_id: str, ci_attempt: int, *, status: str, attempts: int,
        error: str | None = None, next_attempt_at: float = 0,
        expected_revision: int | None = None, lease_owner: str | None = None,
    ) -> bool:
        """在同一事务内更新投递和中断的上传，拒绝已失去租约或版本过期的工作器。"""

        with self.connect() as connection:
            if lease_owner is not None:
                connection.execute("BEGIN IMMEDIATE")
                if not connection.execute(
                    "SELECT 1 FROM resource_locks WHERE resource_key=? AND owner=? AND expires_at>?",
                    (self.preflight_log_delivery_key(run_id, ci_attempt), lease_owner, time.time()),
                ).fetchone():
                    return False
            updated = connection.execute(
                """UPDATE preflight_log_deliveries SET status=?, attempts=?, error=?, next_attempt_at=?
                WHERE run_id=? AND ci_attempt=? AND (? IS NULL OR revision=?)""",
                (status, attempts, error, next_attempt_at, run_id, ci_attempt, expected_revision, expected_revision),
            )
            if not updated.rowcount:
                return False
            if status in {"failed", "obsolete", "completed"}:
                # 首卷登记前也可能中断。投递完成不代表残留上传成功，保留分卷及布局供精确清理。
                connection.execute(
                    """UPDATE preflight_log_uploads SET status=?, error=?, updated_at=?
                    WHERE run_id=? AND ci_attempt=? AND status='uploading'""",
                    ("failed" if status == "failed" else "obsolete", error, time.time(), run_id, ci_attempt),
                )
            return True

    def get_preflight_log_upload(self, run_id: str) -> dict[str, Any] | None:
        """只读取本次执行尝试的附件，避免基础设施重试复用旧日志。"""

        with self.connect() as connection:
            row = connection.execute(
                """SELECT upload.* FROM preflight_log_uploads AS upload
                JOIN preflight_runs AS run ON run.run_id = upload.run_id
                    AND run.attempts = upload.ci_attempt WHERE upload.run_id = ?""",
                (run_id,),
            ).fetchone()
        return dict(row) if row else None

    def save_preflight_log_upload(
        self, run_id: str, ci_attempt: int, *, status: str,
        attempts: int, url: str | None = None, error: str | None = None,
        inline_body: str = "",
        layout_key: str = "",
        artifact_count: int | None = None,
        comment_body_bytes: int = 0,
    ) -> None:
        """附件的传输状态独立于 CI 终态，失败不能改写测试结论。"""

        with self.connect() as connection:
            connection.execute(
                """INSERT INTO preflight_log_uploads
                (run_id, ci_attempt, status, attempts, url, error, updated_at, inline_body, layout_key,
                 artifact_count, comment_body_bytes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, ci_attempt) DO UPDATE SET
                status=excluded.status, attempts=excluded.attempts, url=excluded.url,
                error=excluded.error, updated_at=excluded.updated_at, inline_body=excluded.inline_body,
                layout_key=excluded.layout_key, artifact_count=excluded.artifact_count,
                comment_body_bytes=CASE WHEN excluded.comment_body_bytes>0 THEN excluded.comment_body_bytes
                    ELSE preflight_log_uploads.comment_body_bytes END""",
                (run_id, ci_attempt, status, attempts, url, error, time.time(), inline_body, layout_key,
                 artifact_count, comment_body_bytes),
            )

    def preflight_log_artifacts(self, run_id: str, ci_attempt: int) -> dict[int, tuple[str, str]]:
        """恢复当前执行已上传的各卷，只有摘要一致时才能复用链接。"""

        with self.connect() as connection:
            rows = connection.execute(
                "SELECT part, digest, url FROM preflight_log_artifacts WHERE run_id=? AND ci_attempt=? AND url!=''",
                (run_id, ci_attempt),
            )
            return {row["part"]: (row["digest"], row["url"]) for row in rows}

    def reserve_preflight_log_artifact(
        self, run_id: str, ci_attempt: int, part: int, digest: str, scope: str,
        *, legacy_scopes: tuple[str, ...] = (),
    ) -> None:
        """先提交上传意图。已确认的链接保留至重传成功，未确认的卷禁止换目标重传。"""

        with self.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO preflight_log_artifacts (run_id, ci_attempt, part, digest, url, upload_scope)
                   VALUES (?, ?, ?, ?, '', ?)
                   ON CONFLICT(run_id, ci_attempt, part) DO UPDATE SET
                       digest=CASE WHEN url='' THEN excluded.digest ELSE digest END,
                       upload_scope=excluded.upload_scope
                   WHERE (upload_scope='' AND url!='') OR upload_scope=excluded.upload_scope
                      OR upload_scope IN (SELECT value FROM json_each(?))""",
                (run_id, ci_attempt, part, digest, scope, json.dumps(legacy_scopes)),
            )
            if not cursor.rowcount:
                raise ValueError("CI 分卷上传目标已改变，保留原登记")

    def save_preflight_log_artifact(
        self, run_id: str, ci_attempt: int, part: int, digest: str, url: str,
    ) -> None:
        """每卷上传成功就保存，超时或服务中断后无需重复传输。"""

        with self.connect() as connection:
            connection.execute(
                """INSERT INTO preflight_log_artifacts (run_id, ci_attempt, part, digest, url)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(run_id, ci_attempt, part)
                DO UPDATE SET digest=excluded.digest, url=excluded.url""",
                (run_id, ci_attempt, part, digest, url),
            )

    def needs_github_log_cleanup(
        self, repository_id: str, number: int, layout_key: str, *, status_context: str | None = None,
    ) -> bool:
        """检查历史日志及当前检查名下尚未删除的失败评论，后者可能从未生成附件。"""

        with self.connect() as connection:
            return connection.execute(
                """SELECT 1 FROM preflight_runs AS r
                JOIN preflight_log_uploads AS u ON u.run_id=r.run_id
                WHERE r.repository_id=? AND r.number=? AND r.trigger_source='event' AND u.layout_key=?
                AND (u.status='uploading' OR EXISTS (
                    SELECT 1 FROM preflight_log_artifacts AS a
                    WHERE a.run_id=u.run_id AND a.ci_attempt=u.ci_attempt
                ))
                UNION ALL
                SELECT 1 FROM managed_comments
                WHERE repository_id=? AND number=?
                AND (namespace='preflight-log' OR (namespace='preflight' AND slot=?))
                LIMIT 1""", (repository_id, number, layout_key, repository_id, number, status_context),
            ).fetchone() is not None

    def obsolete_preflight_artifacts(self, run: dict, layout_key: str) -> list[dict[str, Any]]:
        """同次重传按连续卷号保留新报告，其他运行也不能删除新报告正在使用的链接。"""

        with self.connect() as connection:
            rows = connection.execute(
                """WITH active AS (
                    SELECT part, preflight_log_artifacts.url AS url FROM preflight_log_artifacts
                    JOIN preflight_log_uploads USING (run_id, ci_attempt)
                    WHERE run_id=:keep AND ci_attempt=:attempt
                      AND (artifact_count IS NULL OR part<=artifact_count)
                )
                SELECT a.*, r.head_sha, r.config_revision, (a.run_id IS :keep AND a.ci_attempt=:attempt) AS same_attempt
                FROM preflight_runs AS r
                JOIN preflight_log_uploads AS u ON u.run_id=r.run_id
                JOIN preflight_log_artifacts AS a ON a.run_id=u.run_id AND a.ci_attempt=u.ci_attempt
                WHERE r.repository_id=:repo AND r.number=:number AND r.trigger_source='event' AND u.layout_key=:layout
                AND NOT (a.run_id IS :keep AND a.ci_attempt=:attempt AND a.part IN (SELECT part FROM active))
                AND a.url NOT IN (SELECT url FROM active WHERE url!='')
                ORDER BY a.url=''""",
                {"repo": run["repository_id"], "number": run["number"], "layout": layout_key,
                 "keep": run["run_id"] if run["status"] != "success" else None, "attempt": run["attempts"]},
            ).fetchall()
        return [dict(row) for row in rows]

    def forget_preflight_artifact(self, artifact: dict[str, Any]) -> None:
        """远端确认删除后逐卷保存进度，并撤下包含失效链接的旧目录。"""

        with self.connect() as connection:
            deleted = connection.execute(
                """DELETE FROM preflight_log_artifacts
                WHERE run_id=:run_id AND ci_attempt=:ci_attempt AND part=:part AND url=:url
                  AND digest=:digest AND upload_scope=:upload_scope""", artifact,
            )
            # 同次缩卷仅撤销多余分卷，当前入口和投递重试仍依赖已完成的上传记录。
            if deleted.rowcount and not artifact["same_attempt"]:
                connection.execute(
                    """UPDATE preflight_log_uploads SET status='obsolete', url=NULL, inline_body='', updated_at=?
                    WHERE run_id=? AND ci_attempt=?""", (time.time(), artifact["run_id"], artifact["ci_attempt"]),
                )

    def list_preflight_log_comments(self, run_id: str, ci_attempt: int | None = None) -> list[dict[str, Any]]:
        """按当前运行确定仓库和 PR，旧续页与索引的原始运行可能已经过期。"""

        prefix = f"{run_id}:{ci_attempt}:" if ci_attempt is not None else ""
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT comment.* FROM managed_comments AS comment
                JOIN preflight_runs AS run ON run.repository_id=comment.repository_id
                    AND run.number=comment.number
                WHERE run.run_id=? AND run.trigger_source='event' AND comment.namespace='preflight-log'
                    AND comment.source_generation<=run.source_generation
                ORDER BY comment.source_generation, comment.slot""", (run_id,),
            ).fetchall()
        # 仅识别旧版发布器写入的两种槽位，不依据评论内容或标题猜测归属。
        return [
            dict(row) for row in rows
            if row["slot"].startswith(prefix)
            and re.fullmatch(r"[^:]+:[1-9][0-9]*:(?:index|part:[1-9][0-9]*)", row["slot"])
        ]

    def iter_preflight_logs(self, run_id: str) -> Iterator[dict[str, Any]]:
        """按写入顺序流式导出准备过程和输出，不使用详情页分页上限。"""

        with self.connect() as connection:
            for row in connection.execute(
                "SELECT id, created_at, stream, event_type, payload FROM preflight_logs WHERE run_id=? ORDER BY id",
                (run_id,),
            ):
                yield dict(row)

    def iter_preflight_output(self, run_id: str) -> Iterator[str]:
        """流式读取保留的完整输出；旧记录没有逐块日志时回退终态输出。"""

        with self.connect() as connection:
            found = False
            for row in connection.execute(
                "SELECT payload FROM preflight_logs WHERE run_id = ? AND event_type = 'output' ORDER BY id", (run_id,),
            ):
                found = True
                yield str(row["payload"])
            if not found:
                row = connection.execute("SELECT output FROM preflight_runs WHERE run_id = ?", (run_id,)).fetchone()
                if row:
                    yield str(row["output"])

    @contextmanager
    def preflight_excerpt_windows(
        self, run_id: str, *, head_chars: int, tail_chars: int,
    ) -> Iterator[tuple[PreflightOutputWindow, ...]]:
        """在同一读快照中定位首尾区间，短日志只读一次，长日志按原顺序逐块取证。"""

        with self.connect() as connection:
            connection.execute("BEGIN")
            total = newlines = 0
            has_output = False
            boundary = None
            # 从末尾倒数，多定位一个字符以判断末段是否恰好从行首开始。
            for row in connection.execute(
                """SELECT id, output_chars, output_newlines,
                          CASE WHEN output_chars IS NULL OR output_newlines IS NULL THEN payload END AS legacy
                   FROM preflight_logs WHERE run_id = ? AND event_type = 'output' ORDER BY id DESC""",
                (run_id,),
            ):
                has_output = True
                legacy = row["legacy"]
                total += len(legacy) if legacy is not None else row["output_chars"]
                newlines += legacy.count("\n") if legacy is not None else row["output_newlines"]
                if boundary is None and total > tail_chars:
                    boundary = (row["id"], total - tail_chars, newlines)

            fallback = None
            if not has_output:
                # 只有终态尾部的旧记录沿用完整日志工具的回退规则，空输出块不回退。
                row = connection.execute(
                    "SELECT output FROM preflight_runs WHERE run_id = ?", (run_id,),
                ).fetchone()
                if row:
                    fallback = row["output"]
                    total, newlines = len(fallback), fallback.count("\n")
                    boundary = (0, total - tail_chars, newlines)

            def read(start_id: int = 0) -> Iterator[str]:
                """定位后按写入顺序输出，不在内存中逆序缓存尾部。"""

                if fallback is not None:
                    yield fallback
                    return
                for block in connection.execute(
                    """SELECT payload FROM preflight_logs
                       WHERE run_id = ? AND event_type = 'output' AND id >= ? ORDER BY id""",
                    (run_id, start_id),
                ):
                    yield block["payload"]

            if total <= head_chars + tail_chars:
                yield (PreflightOutputWindow(read()),)
                return

            def head() -> Iterator[str]:
                """到达首段预算立即停止，不向后拉取中间日志。"""

                remaining = head_chars
                for block in read():
                    yield block[:remaining]
                    remaining -= len(block)
                    if remaining <= 0:
                        return

            # 超过总预算时，倒序计数必然已找到末段的前一个字符。
            assert boundary is not None
            start_id, offset, suffix_newlines = boundary
            blocks = read(start_id)
            block = next(blocks)
            line = 1 + newlines - suffix_newlines + block.count("\n", 0, offset)
            skipped = total - head_chars - tail_chars
            partial = block[offset - 1] != "\n"
            block = block[offset:]
            # 末段切到半行时跳过残片，避免把密钥后缀或半句错误拼到首段。
            if partial:
                while (end := block.find("\n")) < 0:
                    skipped += len(block)
                    block = next(blocks, None)
                    if block is None:
                        block = ""
                        break
                else:
                    skipped += end + 1
                    block = block[end + 1:]
                line += 1
            yield (PreflightOutputWindow(head()), PreflightOutputWindow(chain((block,), blocks), line, skipped))

    def preflight_rerun_pending(self, event: ChangeEvent) -> bool:
        """只在重跑事件首次领取 CI 时绕过缓存，重试审核或补发状态不再重跑。"""

        with self.connect() as db:
            return not db.execute(
                "SELECT 1 FROM event_preflight_links WHERE event_id=?", (event.id,),
            ).fetchone()

    def begin_preflight_run(
        self,
        *,
        proposed_run_id: str,
        idempotency_key: str,
        event_id: str,
        repository_id: str,
        number: int,
        head_sha: str,
        source_generation: int = 1,
        config_revision: str,
        max_attempts: int,
        restart_exhausted_error: bool = False,
        rerun_of: str | None = None,
        event_ids: Iterable[str] | None = None,
    ) -> PreflightReservation | None:
        """幂等创建 CI 运行，并允许手动事件换代已耗尽的异常记录。"""

        linked_event_ids = tuple(dict.fromkeys(event_ids if event_ids is not None else (event_id,)))
        now = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT run_id, status, attempts
                FROM preflight_runs WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            if rerun_of:
                # 领取、替换复用键和关联新事件必须同事务完成。另一执行者抢先领取时不能重复替换。
                if connection.execute(
                    "SELECT 1 FROM event_preflight_links WHERE event_id=?", (event_id,),
                ).fetchone():
                    return None
                self._check_preflight_rerun_target(
                    connection, rerun_of, repository_id, number, head_sha, source_generation,
                )
                if row and row["status"] not in {"success", "failure", "timed_out", "error"}:
                    raise PreflightRerunConflict("当前 CI 尚未结束或已被新提交替代")
                if row:
                    connection.execute(
                        "UPDATE preflight_runs SET idempotency_key=? WHERE run_id=?",
                        (f"{idempotency_key}:replaced:{row['run_id']}", row["run_id"]),
                    )
                    row = None
            if row is None:
                # 查询缓存后旧运行可能刚被清理。持有写锁复查，只有手动重开才可消费耗尽凭据。
                receipt = connection.execute(
                    "SELECT status FROM preflight_receipts WHERE idempotency_key=?", (idempotency_key,),
                ).fetchone()
                if receipt is not None:
                    if not rerun_of and (receipt["status"] != "error" or not restart_exhausted_error):
                        self._restore_preflight_receipt(
                            connection, idempotency_key, event_id, repository_id, number, head_sha,
                        )
                        return None
                    connection.execute("DELETE FROM preflight_receipts WHERE idempotency_key=?", (idempotency_key,))
                connection.execute(
                    """
                    INSERT INTO preflight_runs (
                        run_id, idempotency_key, event_id, repository_id, number,
                        head_sha, source_generation, config_revision, trigger_source, phase,
                        status, attempts, started_at, performance
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'event', 'preparing',
                              'running', 1, ?, json_object('queue_only_seconds', 0))
                    """,
                    (
                        proposed_run_id,
                        idempotency_key,
                        event_id,
                        repository_id,
                        number,
                        head_sha,
                        source_generation,
                        config_revision,
                        now,
                    ),
                )
                self._link_events_to_preflight(
                    connection, linked_event_ids, proposed_run_id, reused=False, linked_at=now,
                )
                connection.commit()
                return PreflightReservation(proposed_run_id, 1, now)

            if row["status"] != "error":
                connection.rollback()
                return None
            if row["attempts"] >= max_attempts:
                if not restart_exhausted_error:
                    connection.rollback()
                    return None
                archived_key = (
                    f"{idempotency_key}:exhausted:{row['run_id']}"
                )
                connection.execute(
                    """
                    UPDATE preflight_runs
                    SET idempotency_key = ?
                    WHERE run_id = ? AND idempotency_key = ?
                    """,
                    (archived_key, row["run_id"], idempotency_key),
                )
                connection.execute(
                    """
                    INSERT INTO preflight_runs (
                        run_id, idempotency_key, event_id, repository_id, number,
                        head_sha, source_generation, config_revision, trigger_source, phase,
                        status, attempts, started_at, performance
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'event', 'preparing',
                              'running', 1, ?, json_object('queue_only_seconds', 0))
                    """,
                    (
                        proposed_run_id,
                        idempotency_key,
                        event_id,
                        repository_id,
                        number,
                        head_sha,
                        source_generation,
                        config_revision,
                        now,
                    ),
                )
                self._link_events_to_preflight(
                    connection, linked_event_ids, proposed_run_id, reused=False, linked_at=now,
                )
                connection.commit()
                return PreflightReservation(proposed_run_id, 1, now)
            attempts = int(row["attempts"]) + 1
            connection.execute(
                """
                UPDATE preflight_runs
                SET status = 'running', attempts = ?, event_id = ?,
                    source_generation = ?, config_revision = ?,
                    trigger_source = 'event', phase = 'preparing',
                    branch = NULL, cache_path = NULL, cancel_requested = 0,
                    performance = json_object('queue_only_seconds', 0),
                    remote_status_target = NULL, status_published = 0, github_report_only = 0,
                    failed_step = NULL, exit_code = NULL, output = '', error = NULL,
                    started_at = ?, finished_at = NULL
                WHERE run_id = ?
                """,
                (attempts, event_id, source_generation, config_revision, now, row["run_id"]),
            )
            self._link_events_to_preflight(
                connection, linked_event_ids, str(row["run_id"]), reused=False, linked_at=now,
            )
            connection.commit()
            return PreflightReservation(str(row["run_id"]), attempts, now)

    @staticmethod
    def _ci_idle(connection: sqlite3.Connection) -> bool:
        """已排队或执行中的用户任务优先，自动预热只在无待办时领取。"""

        return not connection.execute(
            """SELECT EXISTS(SELECT 1 FROM preflight_runs WHERE status='running')
                   OR EXISTS(SELECT 1 FROM agent_runs WHERE status IN ('queued','preparing','running'))
                   OR EXISTS(SELECT 1 FROM event_inbox WHERE status IN ('pending','processing'))"""
        ).fetchone()[0]

    def ci_idle(self) -> bool:
        """避免忙碌期间检出仓库，正式领取前还会在事务中复查。"""

        with self.connect() as connection:
            return self._ci_idle(connection)

    def warmup_artifacts(self, repository_id: str, branch: str) -> dict[str, dict[str, str]]:
        """只承认最近一次成功结算的独立预热，重启后也可补做因缓存繁忙而延迟的回收。"""

        with self.connect() as connection:
            row = connection.execute(
                """SELECT status, performance FROM preflight_runs
                   WHERE repository_id=? AND trigger_source='warmup' AND branch=?
                   ORDER BY started_at DESC LIMIT 1""", (repository_id, branch),
            ).fetchone()
        if not row or row["status"] != "success":
            return {}
        return json.loads(row["performance"] or "{}").get("warmup_artifacts", {})

    def previous_warmup_branches(self, repository_id: str) -> set[str]:
        """老归档没有分支字段，用本仓库历史预热分支重算键，不能仅靠提交号认领。"""

        with self.connect() as connection:
            return {row[0] for row in connection.execute(
                """SELECT DISTINCT branch FROM preflight_runs WHERE repository_id=?
                   AND trigger_source='warmup' AND branch IS NOT NULL""", (repository_id,),
            )}

    def create_manual_preflight_run(
        self,
        *,
        run_id: str,
        repository_id: str,
        config_revision: str,
        warmup_branch: str | None = None,
        require_open_provider: str | None = None,
        warmup_policy: PreflightConfig | None = None,
    ) -> float | None:
        """创建独立 CI，自动预热还要在同一写事务内确认空闲。"""

        started_at = time.time()
        with self.connect() as connection:
            if warmup_branch is not None:
                connection.execute("BEGIN IMMEDIATE")
                if not self._ci_idle(connection):
                    return None
                # 平台查询期间可能已完成新一轮扫描，防止关闭或改投的请求继续触发预热。
                if require_open_provider is not None:
                    opened = self._open_targets(connection, repository_id, require_open_provider)
                    # 更高版本即使刚刚合并，也不能让之前排队的旧目标重新取得资格。
                    if warmup_branch not in opened:
                        return None
                    if warmup_policy is not None and warmup_branch not in self._select_warmup_targets(
                        connection, repository_id, warmup_policy, opened,
                    ):
                        return None
            connection.execute(
                """
                INSERT INTO preflight_runs (
                    run_id, idempotency_key, event_id, repository_id, number,
                    head_sha, config_revision, trigger_source, branch, phase,
                    status, attempts, started_at, performance
                ) VALUES (?, ?, NULL, ?, NULL, '', ?, ?, ?, 'queued',
                          'running', 1, ?, json_object('queue_only_seconds', 0))
                """,
                (
                    run_id,
                    f"manual:{run_id}",
                    repository_id,
                    config_revision,
                    "warmup" if warmup_branch else "manual",
                    warmup_branch,
                    started_at,
                ),
            )
        return started_at

    def set_preflight_phase(
        self,
        run_id: str,
        phase: str,
        *,
        branch: str | None = None,
        head_sha: str | None = None,
        cache_path: str | None = None,
    ) -> None:
        """更新 CI 当前阶段，并按需补充实际分支、提交和缓存目录。"""

        assignments = ["phase = ?"]
        parameters: list[Any] = [phase]
        for column, value in (
            ("branch", branch),
            ("head_sha", head_sha),
            ("cache_path", cache_path),
        ):
            if value is not None:
                assignments.append(f"{column} = ?")
                parameters.append(value)
        parameters.append(run_id)
        with self.connect() as connection:
            connection.execute(
                f"UPDATE preflight_runs SET {', '.join(assignments)} "
                "WHERE run_id = ?",
                parameters,
            )

    def preflight_cancel_requested(self, run_id: str) -> bool:
        """返回手动 CI 是否已收到取消请求。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT cancel_requested FROM preflight_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return row is not None and bool(row["cancel_requested"])

    def request_cancel_preflight(self, run_id: str) -> bool:
        """为仍在运行的手动 CI 设置取消标记。"""

        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE preflight_runs
                SET cancel_requested = 1, phase = 'cancelling'
                WHERE run_id = ? AND trigger_source IN ('manual','warmup')
                  AND status = 'running'
                """,
                (run_id,),
            )
        if cursor.rowcount:
            notify_commands(self._database_key)
        return cursor.rowcount > 0

    def link_events_to_preflight(
        self,
        event_ids: Iterable[str],
        run_id: str,
        *,
        reused: bool,
    ) -> None:
        """立即关联一次复用的 CI，或幂等补全当前匹配事件的终态关系。"""

        ids = tuple(dict.fromkeys(event_ids))
        if not ids:
            return
        now = time.time()
        with self.connect() as connection:
            self._link_events_to_preflight(connection, ids, run_id, reused=reused, linked_at=now)

    @staticmethod
    def _link_events_to_preflight(
        connection: sqlite3.Connection,
        event_ids: Iterable[str],
        run_id: str,
        *,
        reused: bool,
        linked_at: float,
    ) -> None:
        """沿用调用方事务，使 CI 创建/重试与全部匹配事件关联一起提交。"""

        connection.executemany(
            """
            INSERT INTO event_preflight_links (
                event_id, run_id, reused, linked_at
            )
            SELECT ?, ?, ?, ?
            WHERE EXISTS (
                SELECT 1 FROM event_inbox WHERE event_id = ?
            ) AND EXISTS (
                SELECT 1 FROM preflight_runs WHERE run_id = ?
            )
            ON CONFLICT(event_id, run_id) DO UPDATE SET
                -- 强制重跑后仅重试审核时，保留本次新执行标记，普通事件沿用原逻辑。
                reused = CASE WHEN event_preflight_links.reused=0 AND excluded.reused=1 AND EXISTS (
                    SELECT 1 FROM event_inbox WHERE event_id=excluded.event_id
                    AND json_extract(payload, '$.preflight_rerun_of') IS NOT NULL
                ) THEN 0 ELSE excluded.reused END,
                linked_at = excluded.linked_at
            """,
            [(event_id, run_id, int(reused), linked_at, event_id, run_id) for event_id in event_ids],
        )

    def review_check_summary(self, event: ChangeEvent, run_id: str) -> dict[str, list[str]]:
        """只取本事件实际关联的同源通过记录，历史记录缺失时不根据当前配置猜测。"""

        with self.connect() as connection:
            row = connection.execute(
                """SELECT p.performance FROM preflight_runs p
                   JOIN event_preflight_links l ON l.run_id = p.run_id
                   WHERE p.run_id = ? AND l.event_id = ? AND p.repository_id = ?
                     AND p.number = ? AND p.head_sha = ? AND p.status = 'success'""",
                (run_id, event.id, event.repository_id, event.number, event.current_snapshot.head_sha),
            ).fetchone()
        if not row or not row[0]:
            return {}
        try:
            stats = json.loads(row[0])
        except ValueError:
            return {}
        if not isinstance(stats, dict):
            return {}
        summary = {}
        steps = stats.get("checked_steps")
        if isinstance(steps, list):
            summary["checked_steps"] = [name[:100] for name in steps[:16] if isinstance(name, str)]
        # 脚本标题来自不可信输出，只作范围线索，不作为测试通过或覆盖的证据。
        stages = stats.get("script_stages")
        if isinstance(stages, list):
            summary["stage_hints"] = [stage["name"][:100] for stage in stages[:16]
                                      if isinstance(stage, dict) and isinstance(stage.get("name"), str)]
        return {key: names for key, names in summary.items() if names}

    def initialize_preflight_steps(
        self,
        run_id: str,
        steps: Iterable[dict[str, Any]],
    ) -> None:
        """为当前 Preflight 尝试重建不可变的命令步骤快照。"""

        records = tuple(steps)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM preflight_step_runs WHERE run_id = ?",
                (run_id,),
            )
            connection.executemany(
                """
                INSERT INTO preflight_step_runs (
                    run_id, step_index, name, command, status, timeout_seconds
                ) VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                [
                    (
                        run_id,
                        index,
                        str(step["name"]),
                        json.dumps(list(step["command"]), ensure_ascii=False),
                        step.get("timeout_seconds"),
                    )
                    for index, step in enumerate(records)
                ],
            )

    def update_preflight_queue(
        self, run_id: str, attempt: int, seconds: float, started_at: float | None,
    ) -> None:
        """仅在整次 CI 进入或退出纯等待时写入，拒绝旧尝试和终态后的更新。"""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE preflight_runs
                SET performance = json_set(COALESCE(performance, '{}'),
                    '$.queue_only_seconds', ?, '$.queue_started_at', ?)
                WHERE run_id = ? AND attempts = ? AND status = 'running'
                """,
                (seconds, started_at, run_id, attempt),
            )

    def update_preflight_peak(self, run_id: str, attempt: int, peak: int) -> None:
        """只更新当前执行轮次的峰值，迟到的采样不能覆盖重试或终态。"""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE preflight_runs
                SET performance = json_set(COALESCE(performance, '{}'), '$.peak_rss_bytes', ?)
                WHERE run_id = ? AND attempts = ? AND status = 'running'
                  AND COALESCE(json_extract(performance, '$.peak_rss_bytes'), 0) < ?
                """,
                (peak, run_id, attempt, peak),
            )

    def defer_preflight(self, result: PreflightResult, started_at: float) -> None:
        """满盘时只在内存暂存精简结果，进程重启后由原有中断恢复接管。"""

        with self._deferred_lock:
            self._deferred[self._database_key, result.run_id, started_at] = result
        notify_commands(self._database_key)

    def _deferred_attempts(self) -> list[tuple[str, float, PreflightResult]]:
        """复制本库待补交的尝试，避免持锁访问数据库。"""

        with self._deferred_lock:
            return [(run_id, start, result) for (path, run_id, start), result in self._deferred.items()
                    if path == self._database_key]

    def recover_deferred_preflights(self) -> None:
        """每次仅尝试补交一次。若已被启动恢复或新尝试接管，同样移除旧标记。"""

        for run_id, start, result in self._deferred_attempts():
            try:
                self.finish_preflight_run(result, expected_started_at=start)
            except Exception as exc:
                if is_disk_full_error(exc):
                    return
                raise
            with self._deferred_lock:
                self._deferred.pop((self._database_key, run_id, start), None)

    def update_preflight_step(
        self,
        run_id: str,
        step_index: int,
        *,
        status: str,
        timeout_seconds: float | None = None,
        exit_code: int | None = None,
        error: str | None = None,
        performance: dict[str, Any] | None = None,
        concurrency_limit: int | None = None,
    ) -> bool:
        """原子申请全局 CI 名额并更新步骤及耗时，容量已满时由执行器稍后重试。"""

        terminal = status in {
            "success",
            "failure",
            "timed_out",
            "error",
            "cancelled",
            "skipped",
        }
        with self.connect() as connection:
            if status == "running" and concurrency_limit is not None:
                connection.execute("BEGIN IMMEDIATE")
                # 只保留仍在等待的有效尝试。取消、启动恢复和遗留终态不能挡住队首。
                connection.execute(
                    """DELETE FROM preflight_step_queue AS q WHERE NOT EXISTS (
                        SELECT 1 FROM preflight_step_runs s JOIN preflight_runs r USING(run_id)
                        WHERE s.run_id=q.run_id AND s.step_index=q.step_index AND s.status='pending'
                          AND r.status='running' AND r.cancel_requested=0)"""
                )
                for finished_id, start, _ in self._deferred_attempts():
                    connection.execute(
                        """DELETE FROM preflight_step_queue WHERE run_id=? AND EXISTS (
                            SELECT 1 FROM preflight_runs WHERE run_id=? AND started_at=?)""",
                        (finished_id, finished_id, start),
                    )
                # 首次申请取得不可变序号，再次尝试不会移到队尾。
                connection.execute(
                    """INSERT OR IGNORE INTO preflight_step_queue(run_id,step_index)
                       SELECT s.run_id,s.step_index FROM preflight_step_runs s JOIN preflight_runs r USING(run_id)
                       WHERE s.run_id=? AND s.step_index=? AND s.status='pending'
                         AND r.status='running' AND r.cancel_requested=0""", (run_id, step_index),
                )
                first = connection.execute(
                    "SELECT run_id,step_index FROM preflight_step_queue ORDER BY ticket LIMIT 1"
                ).fetchone()
                if first is None or tuple(first) != (run_id, step_index):
                    return False
                active = connection.execute(
                    "SELECT COUNT(*) FROM preflight_step_runs WHERE status = 'running'"
                ).fetchone()[0]
                if active >= concurrency_limit:
                    # 运行已结算，或命令确认退出但无法写回完整结果时，才可回收步骤名额。
                    released = connection.execute(
                        """UPDATE preflight_step_runs SET status = 'error', finished_at = ?,
                           error = COALESCE(error, 'CI 已结束，回收未结算的步骤名额')
                           WHERE status = 'running' AND EXISTS (
                               SELECT 1 FROM preflight_runs AS parent
                               WHERE parent.run_id = preflight_step_runs.run_id AND parent.status <> 'running'
                           )""",
                        (time.time(),),
                    ).rowcount
                    for finished_id, start, _ in self._deferred_attempts():
                        # 磁盘等待可复用运行 ID 和次数，必须在准入事务内再核对开始时间。
                        released += connection.execute(
                            """UPDATE preflight_step_runs SET status = 'error', finished_at = ?
                               WHERE run_id = ? AND status = 'running' AND EXISTS (
                                   SELECT 1 FROM preflight_runs
                                   WHERE run_id = ? AND status = 'running' AND started_at = ?
                               )""",
                            (time.time(), finished_id, finished_id, start),
                        ).rowcount
                    if active - released >= concurrency_limit:
                        return False
            connection.execute(
                "DELETE FROM preflight_step_queue WHERE run_id=? AND step_index=?", (run_id, step_index),
            )
            # 等待写锁期间前一步可能刚刚结束，确认有名额后再记录本步的开始时间。
            now = time.time()
            connection.execute(
                """
                UPDATE preflight_step_runs
                SET status = ?,
                    timeout_seconds = COALESCE(?, timeout_seconds),
                    started_at = CASE
                        WHEN ? = 'running' THEN COALESCE(started_at, ?)
                        ELSE started_at
                    END,
                    finished_at = CASE WHEN ? THEN ? ELSE NULL END,
                    exit_code = ?, error = ?
                WHERE run_id = ? AND step_index = ?
                """,
                (
                    status,
                    timeout_seconds,
                    status,
                    now,
                    int(terminal),
                    now,
                    exit_code,
                    error,
                    run_id,
                    step_index,
                ),
            )

            if performance:
                # 并行分支的准入快照可能过期，峰值和纯排队进度由各自的采集逻辑维护。
                metrics = {key: value for key, value in performance.items()
                           if key not in {"peak_rss_bytes", "queue_only_seconds", "queue_started_at"}}
                connection.execute(
                    """UPDATE preflight_runs SET performance = json_patch(COALESCE(performance, '{}'), ?)
                       WHERE run_id = ? AND status = 'running'""",
                    (json.dumps(metrics), run_id),
                )

        # 多个名额同时空闲时，队首领取后立即唤醒下一位。
        notify_commands(self._database_key)
        return True

    def latest_event_preflight_key(
        self, repository_id: str, number: int, head_sha: str,
    ) -> tuple[str, str] | None:
        """获取同一提交最近一次事件 CI 的键和审计版本。"""

        with self.connect() as connection:
            row = connection.execute(
                """SELECT idempotency_key, config_revision FROM preflight_runs
                   WHERE repository_id = ? AND number = ? AND head_sha = ? AND trigger_source = 'event'
                   ORDER BY started_at DESC, run_id DESC LIMIT 1""",
                (repository_id, number, head_sha),
            ).fetchone()
        return None if row is None else (row["idempotency_key"], row["config_revision"])

    def migrate_preflight_key(self, old_key: str, new_key: str) -> None:
        """仅在新键没有运行时接管旧记录，兼容并发调用。"""

        with self.connect() as connection:
            connection.execute(
                "UPDATE OR IGNORE preflight_runs SET idempotency_key = ? WHERE idempotency_key = ?",
                (new_key, old_key),
            )

    def restore_preflight_result(self, key: str, event: ChangeEvent) -> PreflightResult | None:
        """仅真实事件命中同一门禁键时恢复结论，并在同一事务中建立新引用。"""

        with self.connect() as connection:
            restored = self._restore_preflight_receipt(
                connection, key, event.id, event.repository_id, event.number, event.current_snapshot.head_sha,
                manual=event.origin == "manual",
            )
        return self.load_preflight_result(key) if restored else None

    def _restore_preflight_receipt(
        self, connection: sqlite3.Connection, key: str, event_id: str, repository_id: str,
        number: int, head_sha: str, *, manual: bool = False,
    ) -> bool:
        """沿用查询或领取事务。手动重开只应关联新运行，不先恢复已耗尽的历史异常。"""

        cursor = connection.execute("""
            INSERT OR IGNORE INTO preflight_runs (
                run_id, idempotency_key, event_id, repository_id, number, head_sha,
                source_generation, config_revision, phase, status, failed_step, exit_code,
                started_at, finished_at, status_published, remote_status_target, github_terminal_key,
                attempts, error, performance
            )
            SELECT run_id, idempotency_key, :event, repository_id, number, head_sha,
                   source_generation, config_revision, 'finished', status, failed_step, exit_code,
                   started_at, finished_at, status_published, remote_status_target, github_terminal_key,
                   attempts, CASE WHEN status='error' THEN '本地 CI 基础设施异常已耗尽重试额度，历史详情已过期，可手动重新触发' END,
                   '{"history_expired":true}'
            FROM preflight_receipts
            WHERE idempotency_key=:key AND repository_id=:repository AND number=:number AND head_sha=:head
              AND (status!='error' OR :manual=0)
              AND EXISTS (SELECT 1 FROM event_inbox WHERE event_id=:event)
        """, {"key": key, "event": event_id, "repository": repository_id,
              "number": number, "head": head_sha, "manual": manual})
        if not cursor.rowcount:
            return False
        run_id = connection.execute(
            "SELECT run_id FROM preflight_receipts WHERE idempotency_key=?", (key,),
        ).fetchone()[0]
        self._link_events_to_preflight(connection, (event_id,), run_id, reused=True, linked_at=time.time())
        # 当前运行接管补发进度和尝试次数，下次归档使用最新状态。
        connection.execute("DELETE FROM preflight_receipts WHERE idempotency_key=?", (key,))
        return True

    def load_preflight_result(self, idempotency_key: str) -> PreflightResult | None:
        """按幂等键读取当前 CI 结果。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT run_id, repository_id, number, head_sha, status,
                       source_generation, failed_step, exit_code, output, error,
                       status_published, github_report_only, remote_status_target, json_extract(performance,'$.history_expired') AS expired,
                       (SELECT payload FROM preflight_disk_waits WHERE run_id = preflight_runs.run_id) AS disk_wait
                FROM preflight_runs WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        return PreflightResult(
            run_id=str(row["run_id"]),
            repository_id=str(row["repository_id"]),
            number=None if row["number"] is None else int(row["number"]),
            head_sha=str(row["head_sha"]),
            source_generation=int(row["source_generation"] or 1),
            status=str(row["status"]),
            failed_step=row["failed_step"],
            exit_code=row["exit_code"],
            output=str(row["output"] or ""),
            history_expired=bool(row["expired"]),
            error=row["error"],
            status_published=bool(row["status_published"]),
            github_report_only=bool(row["github_report_only"]),
            disk_wait=json.loads(row["disk_wait"]) if row["disk_wait"] else None,
            remote_status_target=(
                CommitStatusTarget.model_validate_json(row["remote_status_target"])
                if row["remote_status_target"] else None
            ),
        )

    def set_preflight_status_target(self, run_id: str, target: CommitStatusTarget) -> None:
        """在命令执行前保存远端状态位置，支持重启后的准确终态补发。"""

        with self.connect() as connection:
            connection.execute(
                "UPDATE preflight_runs SET remote_status_target = ? WHERE run_id = ?",
                (target.model_dump_json(), run_id),
            )

    def finish_preflight_run(
        self, result: PreflightResult, *, performance: dict[str, Any] | None = None,
        expected_started_at: float | None = None, release_key: bool = False,
    ) -> bool:
        """原子结算运行和全部未结束的步骤，拒绝补偿事务覆盖后续尝试。"""

        finished_at = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # 磁盘等待会退回尝试次数，恢复后的新执行可能复用原 run_id 和次数。
            updated = connection.execute(
                """
                UPDATE preflight_runs
                SET status = ?, failed_step = ?, exit_code = ?, output = ?,
                    error = ?, status_published = ?, github_report_only = ?, phase = 'finished',
                    finished_at = ?, performance = COALESCE(?, performance),
                    remote_status_target = COALESCE(?, remote_status_target)
                WHERE run_id = ? AND (? IS NULL OR (status = 'running' AND started_at = ?))
                """,
                (
                    result.status,
                    result.failed_step,
                    result.exit_code,
                    result.output,
                    result.error,
                    int(result.status_published),
                    int(result.github_report_only),
                    finished_at,
                    json.dumps(performance) if performance else None,
                    result.remote_status_target.model_dump_json() if result.remote_status_target else None,
                    result.run_id,
                    expected_started_at,
                    expected_started_at,
                ),
            )
            if not updated.rowcount:
                return False
            if result.status == "superseded":
                # 跨轮替代可能仅由配置或其他 PR 引起，不能让被中断的运行占住可复用键。
                # 强制重跑若在检出阶段失效，同一 SHA 重新打开时也应能正常领取。
                connection.execute(
                    """UPDATE preflight_runs SET idempotency_key=idempotency_key || ':replaced:' || run_id
                       WHERE run_id=? AND instr(idempotency_key, ':replaced:')=0 AND (? OR EXISTS (
                           SELECT 1 FROM event_inbox WHERE event_id=preflight_runs.event_id
                           AND json_extract(payload, '$.origin')='manual'
                           AND json_extract(payload, '$.preflight_rerun_of') IS NOT NULL
                       ))""", (result.run_id, release_key),
                )
            connection.execute("DELETE FROM preflight_step_queue WHERE run_id=?", (result.run_id,))
            if result.status == "waiting_for_space" and result.disk_wait:
                self._park_preflight_for_disk(connection, result.run_id, result.disk_wait)
            connection.execute(
                """
                UPDATE preflight_step_runs
                SET status = CASE
                        WHEN ? = 'cancelled' AND status = 'running'
                        THEN 'cancelled'
                        WHEN status = 'running' THEN 'error'
                        ELSE 'skipped'
                    END,
                    error = COALESCE(
                        error,
                        CASE
                            WHEN status = 'running'
                            THEN CASE
                                WHEN ? = 'cancelled' THEN '用户取消了手动 CI'
                                WHEN ? = 'superseded'
                                THEN '事件 Head 已更新，本步骤未执行'
                                ELSE 'Preflight 已结束，但步骤未正常收尾'
                            END
                            ELSE CASE
                                WHEN ? = 'superseded'
                                THEN '事件 Head 已更新，本步骤未执行'
                                ELSE '前序步骤结束后未执行'
                            END
                        END
                    ),
                    finished_at = ?
                WHERE run_id = ? AND status IN ('pending', 'running')
                """,
                (
                    result.status,
                    result.status,
                    result.status,
                    result.status,
                    finished_at,
                    result.run_id,
                ),
            )

        notify_commands(self._database_key)
        return True

    @staticmethod
    def _park_preflight_for_disk(
        connection: sqlite3.Connection, run_id: str, wait: dict[str, Any],
    ) -> None:
        """原子保存资源等待并退回本次尝试；重复调用不会重复扣减。"""

        existing = connection.execute(
            "SELECT 1 FROM preflight_disk_waits WHERE run_id = ?", (run_id,),
        ).fetchone()
        connection.execute(
            """INSERT INTO preflight_disk_waits (run_id, next_check_at, payload)
               VALUES (?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET
               next_check_at = excluded.next_check_at, payload = excluded.payload""",
            (run_id, wait["next_check_at"], json.dumps(wait, ensure_ascii=False)),
        )
        connection.execute(
            """UPDATE preflight_runs SET status = 'waiting_for_space',
               phase = 'waiting_for_space', finished_at = NULL, status_published = 0,
               attempts = MAX(0, attempts - ?) WHERE run_id = ?""",
            (int(existing is None), run_id),
        )
        connection.execute(
            """UPDATE event_inbox SET status = 'waiting_for_space',
               queue_reason = 'disk_space', error_code = 'disk_space',
               error = '磁盘空间不足，等待恢复后自动重新执行本地 CI',
               attempts = MAX(0, attempts - 1), updated_at = ?
               WHERE event_id IN (SELECT event_id FROM event_preflight_links WHERE run_id = ?)
               AND status IN ('processing', 'triggered', 'pending', 'failed')""",
            (time.time(), run_id),
        )

    def park_preflight_for_disk(self, run_id: str, wait: dict[str, Any]) -> None:
        """迁移旧空间不足记录，或把复用同一等待记录的新事件一起挂起。"""

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._park_preflight_for_disk(connection, run_id, wait)

    def disk_wait_delay(self) -> float | None:
        """返回最近一次资源检查的剩余时间，供后台唤醒使用。"""

        with self.connect() as connection:
            row = connection.execute("SELECT MIN(next_check_at) AS due FROM preflight_disk_waits").fetchone()
        return max(0.1, float(row["due"]) - time.time()) if row["due"] is not None else None

    def due_disk_waits(self) -> list[dict[str, Any]]:
        """只读取到期的等待，不占用执行槽或启动子进程。"""

        with self.connect() as connection:
            rows = connection.execute(
                """SELECT run.*, wait.payload AS disk_wait FROM preflight_disk_waits AS wait
                   JOIN preflight_runs AS run ON run.run_id = wait.run_id
                   WHERE wait.next_check_at <= ?""", (time.time(),),
            ).fetchall()
        return [{**dict(row), "disk_wait": json.loads(row["disk_wait"])} for row in rows]

    def update_disk_wait(self, run_id: str, wait: dict[str, Any]) -> None:
        """刷新剩余空间和检查时间，不创建新的 CI 尝试。"""

        with self.connect() as connection:
            connection.execute(
                "UPDATE preflight_disk_waits SET next_check_at = ?, payload = ? WHERE run_id = ?",
                (wait["next_check_at"], json.dumps(wait, ensure_ascii=False), run_id),
            )

    def release_disk_wait(self, run_id: str, *, obsolete: bool = False) -> None:
        """资源恢复时入队；已失效的源版本只收敛为跳过。"""

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """UPDATE event_inbox SET status = ?, queue_reason = NULL,
                   error = NULL, error_code = NULL, unmatched_reason = ?, updated_at = ?
                   WHERE status = 'waiting_for_space' AND event_id IN (
                       SELECT event_id FROM event_preflight_links WHERE run_id = ?)""",
                ("unmatched" if obsolete else "pending",
                 "disk_wait_superseded" if obsolete else None, time.time(), run_id),
            )
            connection.execute(
                """UPDATE preflight_runs SET status = ?, phase = 'finished', finished_at = ?
                   WHERE run_id = ? AND status = 'waiting_for_space'""",
                ("superseded" if obsolete else "error", time.time(), run_id),
            )
            connection.execute("DELETE FROM preflight_disk_waits WHERE run_id = ?", (run_id,))

    def legacy_disk_error_candidates(self) -> list[dict[str, Any]]:
        """仅迁移仍有失败事件关联的自动 CI，排除已被后续运行替代的记录。"""

        with self.connect() as connection:
            rows = connection.execute(
                """SELECT DISTINCT run.* FROM preflight_runs AS run
                   JOIN event_preflight_links AS link ON link.run_id = run.run_id
                   JOIN event_inbox AS event ON event.event_id = link.event_id
                   WHERE run.status = 'error' AND run.trigger_source = 'event'
                     AND event.status = 'failed' AND event.retryable = 1
                     AND link.id = (SELECT MAX(latest.id) FROM event_preflight_links AS latest
                                    WHERE latest.event_id = event.event_id)
                     AND NOT EXISTS (SELECT 1 FROM preflight_runs AS newer
                         WHERE newer.repository_id = run.repository_id AND newer.number = run.number
                         AND newer.started_at > run.started_at)""",
            ).fetchall()
        return [dict(row) for row in rows]

    def remember_github_terminal(self, run_id: str, key: str) -> None:
        """在释放 GitHub 状态租约前记录已发布的终态，防止其他 PR 紧接着写入等待状态。"""

        with self.connect() as connection:
            connection.execute(
                "UPDATE preflight_runs SET github_terminal_key=? WHERE run_id=? AND trigger_source='event'",
                (key, run_id),
            )

    def other_pr_github_terminal(
        self, key: str, number: int, sha: str, repository_id: str, config_revision: str,
    ) -> tuple[int, int, str] | None:
        """取其他打开 PR 的最近终态，由调用方用当前执行配置复核该 PR 的幂等键。"""

        with self.connect() as connection:
            # 旧版没有位置摘要，额外要求完整配置相同且终态已发布。
            row = connection.execute(
                """WITH published AS (
                       SELECT repository_id, number, source_generation, github_terminal_key, status_published,
                              config_revision, idempotency_key, finished_at
                       FROM preflight_runs WHERE head_sha=:sha COLLATE NOCASE AND number!=:number
                           AND trigger_source='event' AND status IN ('success','failure','timed_out')
                       UNION ALL
                       SELECT repository_id, number, source_generation, github_terminal_key, status_published,
                              config_revision, idempotency_key, finished_at
                       FROM preflight_receipts WHERE head_sha=:sha COLLATE NOCASE AND number!=:number
                           AND status IN ('success','failure','timed_out')
                   )
                   SELECT p.number, p.source_generation, p.idempotency_key FROM published AS p
                   JOIN change_request_source_generations AS g
                     ON g.repository_id=p.repository_id AND g.number=p.number
                   JOIN snapshots AS s ON s.snapshot_key=p.repository_id || ':' || p.number
                   WHERE p.repository_id=:repo AND (p.github_terminal_key=:key OR (
                         p.github_terminal_key IS NULL AND p.status_published=1 AND p.config_revision=:revision))
                     AND g.generation=p.source_generation AND g.head_sha=:sha COLLATE NOCASE
                     AND json_extract(s.payload, '$.state')='opened'
                   ORDER BY p.finished_at DESC LIMIT 1""",
                {"key": key, "number": number, "sha": sha, "repo": repository_id, "revision": config_revision},
            ).fetchone()
        return (row["number"], row["source_generation"], row["idempotency_key"]) if row else None

    def github_head_in_use(self, repository_id: str, sha: str) -> bool:
        """检查当前打开的 PR（含强推回原提交）和未完成的自动 CI，避免取消共享状态。"""

        with self.connect() as connection:
            return connection.execute(
                """SELECT 1 FROM change_request_source_generations g
                   JOIN snapshots s ON s.snapshot_key=g.repository_id || ':' || g.number
                   WHERE g.repository_id=:repo AND g.head_sha=:sha COLLATE NOCASE
                     AND json_extract(s.payload, '$.state')='opened'
                   UNION ALL
                   SELECT 1 FROM preflight_runs WHERE repository_id=:repo AND head_sha=:sha COLLATE NOCASE
                     AND trigger_source='event' AND status IN ('running','waiting_for_space','queued','preparing')
                   LIMIT 1""",
                {"repo": repository_id, "sha": sha},
            ).fetchone() is not None

    def mark_preflight_status_published(self, run_id: str) -> None:
        """记录终态 Commit Status 已成功发布，重试时无需重新执行 CI。"""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE preflight_runs
                SET status_published = 1
                WHERE run_id = ?
                """,
                (run_id,),
            )

    def get_preflight_failure_comment(
        self,
        repository_id: str,
        number: int,
    ) -> dict[str, object] | None:
        """读取一个 MR/PR 当前由服务维护的失败评论映射。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT repository_id, number, status_context, remote_comment_id,
                       head_sha, content_hash, updated_at
                FROM preflight_failure_comments
                WHERE repository_id = ? AND number = ?
                """,
                (repository_id, number),
            ).fetchone()
        return dict(row) if row is not None else None

    def save_preflight_failure_comment(
        self,
        *,
        repository_id: str,
        number: int,
        status_context: str,
        remote_comment_id: str,
        head_sha: str,
        content_hash: str,
    ) -> None:
        """保存或更新失败评论映射，确保后续失败复用同一条评论。"""

        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO preflight_failure_comments (
                    repository_id, number, status_context, remote_comment_id,
                    head_sha, content_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repository_id, number) DO UPDATE SET
                    status_context = excluded.status_context,
                    remote_comment_id = excluded.remote_comment_id,
                    head_sha = excluded.head_sha,
                    content_hash = excluded.content_hash,
                    updated_at = excluded.updated_at
                """,
                (
                    repository_id,
                    number,
                    status_context,
                    remote_comment_id,
                    head_sha,
                    content_hash,
                    time.time(),
                ),
            )

    def delete_preflight_failure_comment(
        self,
        repository_id: str,
        number: int,
    ) -> None:
        """删除本地失败评论映射；远端删除应由调用方先完成。"""

        with self.connect() as connection:
            connection.execute(
                """
                DELETE FROM preflight_failure_comments
                WHERE repository_id = ? AND number = ?
                """,
                (repository_id, number),
            )

    def get_managed_comment(
        self,
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
        source_generation: int,
    ) -> dict[str, object] | None:
        """读取一个命名槽位在指定源代次维护的远端评论。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT repository_id, number, namespace, slot,
                       source_generation, remote_comment_id, source_head_sha,
                       content_hash, updated_at
                FROM managed_comments
                WHERE repository_id = ? AND number = ?
                  AND namespace = ? AND slot = ?
                  AND source_generation = ?
                """,
                (
                    repository_id,
                    number,
                    namespace,
                    slot,
                    source_generation,
                ),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_managed_comments(
        self,
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
    ) -> list[dict[str, object]]:
        """读取一个命名槽位下全部源代次的托管评论映射。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT repository_id, number, namespace, slot,
                       source_generation, remote_comment_id, source_head_sha,
                       content_hash, updated_at
                FROM managed_comments
                WHERE repository_id = ? AND number = ?
                  AND namespace = ? AND slot = ?
                ORDER BY source_generation ASC, updated_at ASC
                """,
                (
                    repository_id,
                    number,
                    namespace,
                    slot,
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_managed_comment(
        self,
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
        source_generation: int,
        remote_comment_id: str,
        source_head_sha: str,
        content_hash: str,
    ) -> None:
        """原子保存一个托管评论槽位的最新远端映射。"""

        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO managed_comments (
                    repository_id, number, namespace, slot,
                    source_generation, remote_comment_id, source_head_sha,
                    content_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(
                    repository_id, number, namespace, slot,
                    source_generation
                ) DO UPDATE SET
                    remote_comment_id = excluded.remote_comment_id,
                    source_head_sha = excluded.source_head_sha,
                    content_hash = excluded.content_hash,
                    updated_at = excluded.updated_at
                """,
                (
                    repository_id,
                    number,
                    namespace,
                    slot,
                    source_generation,
                    remote_comment_id,
                    source_head_sha,
                    content_hash,
                    time.time(),
                ),
            )

    def delete_managed_comment(
        self,
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
        source_generation: int,
        remote_comment_id: str | None = None,
    ) -> None:
        """指定远端编号时，仅撤销该编号的登记，避免覆盖并发更新的映射。"""

        with self.connect() as connection:
            connection.execute(
                """
                DELETE FROM managed_comments
                WHERE repository_id = ? AND number = ?
                  AND namespace = ? AND slot = ?
                  AND source_generation = ?
                  AND (? IS NULL OR remote_comment_id = ?)
                """,
                (
                    repository_id,
                    number,
                    namespace,
                    slot,
                    source_generation,
                    remote_comment_id,
                    remote_comment_id,
                ),
            )

    def begin_agent_run(
        self,
        *,
        proposed_run_id: str,
        root_run_id: str | None,
        parent_run_id: str | None,
        idempotency_key: str,
        event_id: str | None,
        rule_name: str | None,
        agent_name: str,
        resource_key: str,
        prompt: str,
        environment: dict[str, str] | None = None,
        config_revision: str | None = None,
        max_attempts: int,
        model_snapshot: dict[str, Any] | None = None,
        repository_id: str | None = None,
        trigger_source: str = "event",
        trigger_context: dict[str, Any] | None = None,
    ) -> RunReservation | None:
        """幂等创建 Agent 运行，失败记录可在上限内复用重试。"""

        now = time.time()
        root = root_run_id or proposed_run_id
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT run_id, root_run_id, parent_run_id, status, attempts,
                       cancel_source, retryable, queue_reason, repository_id, started_at,
                       workspace_path, workspace_status, workspace_reason, workspace_started_at
                FROM agent_runs WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO agent_runs (
                        run_id, root_run_id, parent_run_id, idempotency_key,
                        event_id, rule_name, agent_name, resource_key,
                        repository_id, trigger_source, trigger_context,
                        status, attempts, prompt, environment, config_revision,
                        model_snapshot, started_at, queue_started_at, queue_only_seconds
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 1,
                              ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        proposed_run_id,
                        root,
                        parent_run_id,
                        idempotency_key,
                        event_id,
                        rule_name,
                        agent_name,
                        resource_key,
                        repository_id,
                        trigger_source,
                        (
                            json.dumps(trigger_context, ensure_ascii=False)
                            if trigger_context is not None
                            else None
                        ),
                        prompt,
                        json.dumps(environment or {}, ensure_ascii=False),
                        config_revision,
                        (
                            json.dumps(model_snapshot, ensure_ascii=False)
                            if model_snapshot is not None
                            else None
                        ),
                        now,
                        now,
                    ),
                )
                connection.commit()
                return RunReservation(proposed_run_id, root, parent_run_id, 1)

            # 自动更新仅交还未开始的根任务，重新领取时沿用运行 ID 和本轮次数。
            deferred = row["status"] == "queued" and row["queue_reason"] == "backend_update"
            service_interrupted = (
                row["status"] == "cancelled"
                and row["cancel_source"] == CANCEL_SOURCE_SERVICE_SHUTDOWN
            )
            retryable_failure = (
                row["status"] in {"failed", "timed_out"}
                and row["retryable"]
                and row["attempts"] < max_attempts
            )
            if not (deferred or service_interrupted or retryable_failure):
                connection.rollback()
                return None
            attempts = (
                int(row["attempts"])
                if service_interrupted or deferred
                else int(row["attempts"]) + 1
            )
            # 重试沿用运行 ID。前次独立目录可能还在等待锁，不能在排队时丢失其归属。
            keep_workspace = (
                row["workspace_status"] in {"active", "retained"}
                and bool(row["workspace_path"])
                and (repository_id is None or row["repository_id"] == repository_id)
            )
            # 热更新只移交尚未执行的任务，等待沿用本轮起点，真正重试则重新计时。
            started_at = row["started_at"] if deferred else now
            # 旧库首次重试时仍能从尚未覆盖的 started_at 取得原尝试时间。
            workspace_start = row["workspace_started_at"] if row["workspace_started_at"] is not None else row["started_at"]
            connection.execute(
                """
                UPDATE agent_runs
                SET status = 'queued', attempts = ?, prompt = ?, environment = ?,
                    config_revision = ?, model_snapshot = ?,
                    repository_id = COALESCE(?, repository_id),
                    trigger_source = ?, trigger_context = ?, error = NULL,
                    error_code = NULL, retryable = 1,
                    final_message = NULL, events = NULL, usage = NULL,
                    workspace_path = ?, workspace_status = ?, workspace_reason = ?,
                    workspace_started_at = ?, cancel_requested = 0,
                    cancel_source = NULL, concurrency_acquired = 0,
                    execution_phase = 'local', phase_since = NULL, model_provider_id = NULL, model_provider_limit = NULL,
                    queue_reason = NULL, queue_started_at = ?, queue_only_seconds = 0, resource_usage = NULL,
                    started_at = ?, finished_at = NULL
                WHERE run_id = ?
                """,
                (
                    attempts,
                    prompt,
                    json.dumps(environment or {}, ensure_ascii=False),
                    config_revision,
                    (
                        json.dumps(model_snapshot, ensure_ascii=False)
                        if model_snapshot is not None
                        else None
                    ),
                    repository_id,
                    trigger_source,
                    (
                        json.dumps(trigger_context, ensure_ascii=False)
                        if trigger_context is not None
                        else None
                    ),
                    row["workspace_path"] if keep_workspace else None,
                    "retained" if keep_workspace else None,
                    row["workspace_reason"] if keep_workspace else None,
                    workspace_start if keep_workspace else None,
                    started_at,
                    started_at,
                    row["run_id"],
                ),
            )
            if deferred:
                self._queue_marker(connection, row["run_id"], None)
            connection.commit()
            return RunReservation(
                row["run_id"],
                row["root_run_id"],
                row["parent_run_id"],
                attempts,
            )

    def reserve_scheduled_occurrence(
        self,
        *,
        occurrence_id: str,
        rule_name: str,
        schedule_signature: str,
        scheduled_at: float,
        config_revision: str,
    ) -> bool:
        """幂等记录一次到期周期，重复唤醒不能再次分发。"""

        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO scheduled_occurrences (
                    occurrence_id, rule_name, schedule_signature,
                    scheduled_at, config_revision, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    occurrence_id,
                    rule_name,
                    schedule_signature,
                    scheduled_at,
                    config_revision,
                    time.time(),
                ),
            )
        return cursor.rowcount == 1

    def update_agent_run_trigger_context(
        self,
        run_id: str,
        context: dict[str, Any],
    ) -> None:
        """在默认分支解析完成后固化定时运行上下文。"""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE agent_runs SET trigger_context = ? WHERE run_id = ?
                """,
                (json.dumps(context, ensure_ascii=False), run_id),
            )

    @staticmethod
    def _queue_marker(connection: sqlite3.Connection, run_id: str, reason: str | None) -> None:
        """只在等待原因变化时追加时间点，和准入事务一同提交，不保存锁键或平台正文。"""

        connection.execute(
            """INSERT INTO run_logs(run_id, created_at, stream, event_type, payload)
               VALUES (?, ?, 'system', 'run.queue', json_object('reason', ?))""",
            (run_id, time.time(), reason),
        )

    @staticmethod
    def _queue_priority_wait(
        connection: sqlite3.Connection, run: sqlite3.Row, *, last_slot: bool,
    ) -> str | None:
        """同一审核队列里优先处理源提交。锁冲突、交接、手动触发和诊断均不参与竞争。"""

        if not run["event_id"] or run["trigger_context"] or run["attempts"] != 1:
            return None
        current = connection.execute(
            """SELECT event_type FROM event_inbox WHERE event_id = ?
               AND COALESCE(json_extract(payload, '$.origin'), 'scanner') = 'scanner'""", (run["event_id"],),
        ).fetchone()
        if not current:
            return None
        target = current[0] == TARGET_COMMITS_CHANGED_EVENT
        cutoff = time.time() - TARGET_PRIORITY_AGE_SECONDS
        if (target and run["started_at"] <= cutoff) or (not target and current[0] not in SOURCE_REVIEW_EVENTS):
            return None
        # 已被资源锁挡住的任务不能让可运行的另一条任务空等。老目标任务恢复优先权时
        # 使用同一个时间分界，避免与源提交互相让行。
        candidates = connection.execute(
            """SELECT e.event_type, a.started_at FROM agent_runs a
               JOIN event_inbox e ON e.event_id = a.event_id
               WHERE a.status='queued' AND a.parent_run_id IS NULL AND a.agent_name = ?
                 AND a.run_id <> ? AND a.concurrency_acquired = 0 AND a.cancel_requested = 0
                 AND (? OR a.repository_id = ?)
                 AND a.attempts = 1 AND a.trigger_context IS NULL
                 AND COALESCE(a.queue_reason, '') NOT IN ('repository_lock', 'resource_lock', 'backend_update')
                 AND COALESCE(json_extract(e.payload, '$.origin'), 'scanner') = 'scanner'""",
            (run["agent_name"], run["run_id"], last_slot, run["repository_id"]),
        )
        for kind, started in candidates:
            if target and kind in SOURCE_REVIEW_EVENTS:
                return "source_priority"
            if not target and kind == TARGET_COMMITS_CHANGED_EVENT and started <= cutoff and started < run["started_at"]:
                return "aged_priority"
        return None

    def try_acquire_agent_run_capacity(
        self,
        run_id: str,
        *,
        global_limit: int,
        runtime_limit: int,
        agent_limit: int | None,
        acquire_global: bool,
        active_limit: int = 12,
        host_limit: int | None = None,
        host_reason: str = "host_unavailable",
        lock_groups: Sequence[tuple[str, list[str], str, int]] = (),
        queue_check: ScanReplacement | None = None,
    ) -> tuple[bool, str | None]:
        """同一事务申请额度和全部租约，未获准的任务不会占用其中任何一项。"""

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT run_id, agent_name, status, cancel_requested, queue_reason,
                       concurrency_acquired, started_at, event_id, trigger_context, attempts, repository_id
                FROM agent_runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if (
                row is None
                or row["status"] not in {"queued", "preparing", "running"}
                or row["cancel_requested"]
            ):
                connection.rollback()
                return False, None
            if row["concurrency_acquired"]:
                connection.rollback()
                return True, None

            reason: str | None = None
            last_slot = False
            if acquire_global:
                global_count = connection.execute(
                    """
                    SELECT COUNT(*) AS active,
                           COUNT(CASE WHEN execution_phase = 'local' THEN 1 END) AS local,
                           COUNT(CASE WHEN execution_phase = 'resuming' THEN 1 END) AS resuming
                    FROM agent_runs WHERE concurrency_acquired = 1
                      AND parent_run_id IS NULL
                      AND status IN ('queued', 'preparing', 'running')
                    """
                ).fetchone()
                active_roots = global_count["active"]
                local = global_count["local"]
                # 动态额度为零时只暂停新的根任务，不阻塞已获准任务的子调用。
                ceiling = min(global_limit, runtime_limit)
                effective = min(ceiling, host_limit) if host_limit is not None else ceiling
                last_slot = active_roots + 1 >= active_limit or local + 1 >= effective
                if active_roots >= active_limit:
                    reason = "active_concurrency"
                elif effective < ceiling and local >= effective:
                    reason = host_reason
                elif local >= global_limit:
                    reason = "global_concurrency"
                elif local >= runtime_limit:
                    reason = "runtime_concurrency"
                elif global_count["resuming"]:
                    # 新任务不能抢走等待模型结果的任务即将使用的执行名额。
                    reason = "resume_priority"
            if reason is None and agent_limit is not None:
                agent_count = connection.execute(
                    """
                    SELECT COUNT(*) AS count FROM agent_runs
                    WHERE concurrency_acquired = 1
                      AND agent_name = ?
                      AND status IN ('queued', 'preparing', 'running')
                    """,
                    (row["agent_name"],),
                ).fetchone()
                if int(agent_count["count"]) >= agent_limit:
                    reason = "agent_concurrency"
                last_slot = last_slot or int(agent_count["count"]) + 1 >= agent_limit

            if reason is None and acquire_global:
                reason = self._queue_priority_wait(connection, row, last_slot=last_slot)
            if reason is None and lock_groups:
                connection.execute("SAVEPOINT admission")
                for blocked, keys, owner, ttl in lock_groups:
                    if keys and not self._take_locks(connection, keys, owner, ttl, row["repository_id"]):
                        connection.execute("ROLLBACK TO admission")
                        reason = blocked
                        break
                connection.execute("RELEASE admission")
            if reason is not None:
                # 队列满时也能交还过时任务，让同一 PR 后续事件及时进入 CI。
                if queue_check and self._supersede_queued_agent(connection, run_id, queue_check):
                    return False, "cross_scan_deduplicated"
                if reason == row["queue_reason"]:
                    connection.rollback()
                    return False, reason
                self._queue_marker(connection, run_id, reason)
                connection.execute(
                    """
                    UPDATE agent_runs SET queue_reason = ?
                    WHERE run_id = ? AND status = 'queued'
                    """,
                    (reason, run_id),
                )
                connection.commit()
                return False, reason

            if row["queue_reason"]:
                self._queue_marker(connection, run_id, None)
            cursor = connection.execute(
                """
                UPDATE agent_runs
                SET concurrency_acquired = 1, queue_reason = NULL, execution_phase = 'local',
                    phase_since = NULL, model_provider_id = NULL, model_provider_limit = NULL
                WHERE run_id = ? AND status = 'queued'
                  AND cancel_requested = 0
                """,
                (run_id,),
            )
            if not cursor.rowcount:
                connection.rollback()
                return False, None
            connection.commit()
        return cursor.rowcount == 1, None

    def defer_queued_run(self, run_id: str) -> bool:
        """只移交尚未准备工作区的根任务，管理员取消始终优先。"""

        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE agent_runs SET queue_reason = 'backend_update', concurrency_acquired = 0
                   WHERE run_id = ? AND parent_run_id IS NULL AND status = 'queued'
                     AND cancel_requested = 0""", (run_id,),
            )
            if cursor.rowcount:
                self._queue_marker(connection, run_id, "backend_update")
            return cursor.rowcount == 1

    def deferred_schedules(self) -> list[dict[str, str]]:
        """只取已到期且尚未启动的定时任务，不重放整个周期。"""

        with self.connect() as connection:
            rows = connection.execute(
                """SELECT run_id, repository_id, agent_name, trigger_context, idempotency_key FROM agent_runs
                   WHERE trigger_source = 'schedule' AND status = 'queued'
                     AND queue_reason = 'backend_update' ORDER BY started_at"""
            ).fetchall()
        return [dict(row) for row in rows]

    def update_active_count(self) -> int:
        """统计全局未结束的 Agent，包含跨进程子任务，排除安全交还的排队记录。"""

        with self.connect() as connection:
            return connection.execute(
                """SELECT COUNT(*) FROM agent_runs
                   WHERE status IN ('preparing', 'running')
                      OR (status = 'queued' AND COALESCE(queue_reason, '') <> 'backend_update')"""
            ).fetchone()[0]

    def set_agent_run_queue_reason(
        self,
        run_id: str,
        reason: str | None,
    ) -> None:
        """更新仍在排队运行的结构化等待原因。"""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE agent_runs SET queue_reason = ?
                WHERE run_id = ? AND status = 'queued'
                """,
                (reason, run_id),
            )

    def agent_run_status(self, idempotency_key: str) -> str | None:
        """查询一个幂等运行当前状态。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT status FROM agent_runs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return None if row is None else str(row["status"])

    def _supersede_queued_agent(
        self, connection: sqlite3.Connection, run_id: str, check: ScanReplacement,
    ) -> bool:
        """只允许尚未准备的首轮扫描任务让位，保留排队审计和所属事件的 CI。"""

        run = connection.execute(
            """SELECT a.event_id, a.rule_name, a.idempotency_key FROM agent_runs a
               JOIN event_inbox e ON e.event_id = a.event_id
               JOIN event_agent_dispatches d ON d.event_id = e.event_id AND d.idempotency_key = a.idempotency_key
               WHERE a.run_id = ? AND a.status = 'queued' AND a.cancel_requested = 0
                 AND a.parent_run_id IS NULL AND a.attempts = 1 AND a.trigger_context IS NULL
                 AND a.workspace_path IS NULL AND e.attempts = 1
                 AND (e.status='triggered' OR (e.status='processing' AND a.queue_reason='backend_update'))
                 AND COALESCE(json_extract(e.payload, '$.origin'), 'scanner') = 'scanner'""", (run_id,),
        ).fetchone()
        if not run:
            return False
        # 同规则的兄弟任务分别结算，仅移除本条尚未启动的登记。
        if not self._recheck_after_ci(
            connection, {(run["event_id"], run["rule_name"]): check}, queued=True,
        ):
            return False
        now = time.time()
        connection.execute(
            """UPDATE agent_runs SET status='cancelled', error_code='cross_scan_deduplicated',
                      error='排队期间已有更新事件，跨轮去重，未启动 Agent', retryable=0,
                      concurrency_acquired=0, queue_reason=NULL, finished_at=?,
                      queue_only_seconds=MAX(0, ? - started_at), queue_started_at=NULL,
                      workspace_status='not-created' WHERE run_id=?""", (now, now, run_id),
        )
        # 事件只统计真正启动的调用。原排队记录仍通过 agent_runs.event_id 关联及回收。
        connection.execute(
            "DELETE FROM event_agent_dispatches WHERE event_id=? AND idempotency_key=?",
            (run["event_id"], run["idempotency_key"]),
        )
        return True

    def _start_agent_phase(
        self, run_id: str, phase: str, *, queue_check: ScanReplacement | None = None,
    ) -> bool | None:
        """首次进入准备或直接运行时结清等待，后续阶段转换保留原值。"""

        with self.connect() as connection:
            if queue_check:
                # 复查与 queued → preparing 在同一写事务中完成，排除新事件恰好插入的竞态。
                connection.execute("BEGIN IMMEDIATE")
                if self._supersede_queued_agent(connection, run_id, queue_check):
                    return None
            cursor = connection.execute(
                """
                UPDATE agent_runs
                SET status = ?, queue_reason = NULL,
                    queue_only_seconds = CASE WHEN queue_started_at IS NOT NULL
                        THEN MAX(0, ? - queue_started_at) ELSE queue_only_seconds END,
                    queue_started_at = NULL
                WHERE run_id = ? AND cancel_requested = 0
                  AND (status = 'queued' OR (status = 'preparing' AND ? = 'running'))
                """,
                (phase, time.time(), run_id, phase),
            )
        return cursor.rowcount == 1

    def mark_agent_run_running(self, run_id: str) -> bool:
        """模型即将启动时将 Agent 切换为执行中。"""

        return bool(self._start_agent_phase(run_id, "running"))

    def mark_agent_run_preparing(
        self, run_id: str, *, queue_check: ScanReplacement | None = None,
    ) -> bool | None:
        """取得名额和资源锁后准备环境。False 表示已取消，None 表示被更新扫描替代。"""

        return self._start_agent_phase(run_id, "preparing", queue_check=queue_check)

    def agent_run_cancel_requested(self, run_id: str) -> bool:
        """返回某次运行是否已收到持久化取消请求。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT cancel_requested FROM agent_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return bool(row and row["cancel_requested"])

    def agent_run_cancel_source(self, run_id: str) -> str | None:
        """返回某次运行最近一次取消请求的来源。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT cancel_source FROM agent_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return None if row is None or row["cancel_source"] is None else str(
            row["cancel_source"]
        )

    def agent_run_cancel_source_by_idempotency(
        self,
        idempotency_key: str,
    ) -> str | None:
        """按幂等键返回运行最近一次取消请求的来源。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT cancel_source FROM agent_runs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return None if row is None or row["cancel_source"] is None else str(
            row["cancel_source"]
        )

    def request_cancel_run(
        self,
        run_id: str,
        *,
        source: str = CANCEL_SOURCE_ADMINISTRATOR,
    ) -> list[str] | None:
        """取消指定运行及全部后代，并立即结束仍在排队的运行。"""

        if source not in {
            CANCEL_SOURCE_ADMINISTRATOR,
            CANCEL_SOURCE_SERVICE_SHUTDOWN,
        }:
            raise ValueError(f"不支持的取消来源：{source}")
        queued_error = (
            "服务正在停止，运行已取消"
            if source == CANCEL_SOURCE_SERVICE_SHUTDOWN
            else "运行已由管理员取消"
        )
        now = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            exists = connection.execute(
                "SELECT 1 FROM agent_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if exists is None:
                connection.rollback()
                return None
            rows = connection.execute(
                """
                WITH RECURSIVE descendants(run_id) AS (
                    SELECT run_id FROM agent_runs WHERE run_id = ?
                    UNION ALL
                    SELECT child.run_id
                    FROM agent_runs AS child
                    JOIN descendants AS parent
                        ON child.parent_run_id = parent.run_id
                )
                SELECT run_id, status FROM agent_runs
                WHERE run_id IN (SELECT run_id FROM descendants)
                """,
                (run_id,),
            ).fetchall()
            active_ids = [
                str(row["run_id"])
                for row in rows
                if row["status"] in {"queued", "preparing", "running"}
            ]
            if active_ids:
                placeholders = ", ".join("?" for _ in active_ids)
                connection.execute(
                    f"""
                    UPDATE agent_runs
                    SET cancel_requested = 1, cancel_source = ?,
                        status = CASE
                            WHEN status = 'queued' THEN 'cancelled'
                            ELSE status
                        END,
                        error = CASE
                            WHEN status = 'queued' THEN ?
                            ELSE error
                        END,
                        finished_at = CASE
                            WHEN status = 'queued' THEN ?
                            ELSE finished_at
                        END,
                        concurrency_acquired = CASE
                            WHEN status = 'queued' THEN 0
                            ELSE concurrency_acquired
                        END,
                        queue_reason = CASE
                            WHEN status = 'queued' THEN NULL
                            ELSE queue_reason
                        END
                    WHERE run_id IN ({placeholders})
                    """,
                    (source, queued_error, now, *active_ids),
                )
            connection.commit()
        return active_ids

    def request_cancel_active_runs(self) -> list[str]:
        """为服务内全部活动运行请求取消，并立即结束排队任务。"""

        now = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT run_id FROM agent_runs
                WHERE status IN ('queued', 'preparing', 'running')
                  AND cancel_requested = 0
                ORDER BY started_at ASC
                """
            ).fetchall()
            active_ids = [str(row["run_id"]) for row in rows]
            if active_ids:
                placeholders = ", ".join("?" for _ in active_ids)
                connection.execute(
                    f"""
                    UPDATE agent_runs
                    SET cancel_requested = 1, cancel_source = ?,
                        status = CASE
                            WHEN status = 'queued' THEN 'cancelled'
                            ELSE status
                        END,
                        error = CASE
                            WHEN status = 'queued' THEN '服务正在停止，运行已取消'
                            ELSE error
                        END,
                        finished_at = CASE
                            WHEN status = 'queued' THEN ?
                            ELSE finished_at
                        END,
                        concurrency_acquired = CASE
                            WHEN status = 'queued' THEN 0
                            ELSE concurrency_acquired
                        END,
                        queue_reason = CASE
                            WHEN status = 'queued' THEN NULL
                            ELSE queue_reason
                        END
                    WHERE run_id IN ({placeholders})
                    """,
                    (CANCEL_SOURCE_SERVICE_SHUTDOWN, now, *active_ids),
                )
            connection.commit()
        return active_ids

    def update_agent_run_inputs(
        self,
        run_id: str,
        *,
        prompt: str,
        environment: dict[str, str],
        config_revision: str,
    ) -> None:
        """在重试复用历史 run_id 时更新最终渲染输入。"""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE agent_runs
                SET prompt = ?, environment = ?, config_revision = ?
                WHERE run_id = ?
                """,
                (
                    prompt,
                    json.dumps(environment, ensure_ascii=False),
                    config_revision,
                    run_id,
                ),
            )

    def update_agent_run_model_snapshot(
        self,
        run_id: str,
        model_snapshot: dict[str, Any],
    ) -> None:
        """在模型回退或成功后更新当前运行的模型快照。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT model_snapshot FROM agent_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            existing: dict[str, Any] = {}
            if row is not None and row["model_snapshot"]:
                try:
                    parsed = json.loads(row["model_snapshot"])
                    if isinstance(parsed, dict):
                        existing = parsed
                except (TypeError, json.JSONDecodeError):
                    existing = {}
            merged = {**existing, **model_snapshot}
            connection.execute(
                """
                UPDATE agent_runs
                SET model_snapshot = ?
                WHERE run_id = ?
                """,
                (json.dumps(merged, ensure_ascii=False), run_id),
            )

    def update_agent_run_workspace(
        self,
        run_id: str,
        *,
        path: str,
        status: str,
        reason: str | None = None,
    ) -> None:
        """保存本轮实际工作区，前置检查失败时不得覆盖前次待回收的自有目录。"""

        with self.connect() as connection:
            connection.execute(
                """
                UPDATE agent_runs
                SET workspace_path = ?, workspace_status = ?, workspace_reason = ?,
                    workspace_started_at = CASE WHEN ? IN ('active', 'retained') THEN started_at END
                WHERE run_id = ?
                  AND (? != 'not-created' OR COALESCE(workspace_path, '') = ''
                       OR COALESCE(workspace_status, '') NOT IN ('active', 'retained'))
                """,
                (path, status, reason, status, run_id, status),
            )

    @staticmethod
    def _ensure_workspace_indexes(connection: sqlite3.Connection) -> None:
        """避免批量清理逐目录扫描包含原始事件和 Prompt 的运行大表。"""

        connection.execute("CREATE INDEX IF NOT EXISTS idx_agent_workspace_path ON agent_runs(workspace_path)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_agent_workspace_status ON agent_runs(workspace_status)")
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_agent_workspace_users ON agent_runs(status)
            WHERE status IN ('queued', 'preparing', 'running')
        """)

    def workspace_cleanup_record(self, run_id: str) -> dict[str, Any] | None:
        """仅返回清理归属核验需要的元数据，不读取 Prompt 或凭据。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT run_id, root_run_id, repository_id, status, workspace_path, "
                "workspace_status, workspace_reason, workspace_started_at, started_at, finished_at "
                "FROM agent_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return dict(row) if row else None

    def active_workspace_users(self) -> list[dict[str, Any]]:
        """活动父子任务与排队任务均可保护工作区，调用方在持锁后再次核对。"""

        with self.connect() as connection:
            rows = connection.execute(
                "SELECT run_id, root_run_id, workspace_path FROM agent_runs "
                "WHERE status IN ('queued', 'preparing', 'running')",
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_workspace_retries(self) -> list[dict[str, Any]]:
        """只取已结束且等待回收的自有工作区，保留其他异常现场。"""

        with self.connect() as connection:
            rows = connection.execute(
                "SELECT run_id, repository_id FROM agent_runs WHERE workspace_status='retained' "
                "AND workspace_reason=? AND status IN ('completed','failed','cancelled','timed_out') "
                "AND finished_at IS NOT NULL AND repository_id IS NOT NULL ORDER BY finished_at",
                (TERMINAL_WORKSPACE_PENDING,),
            ).fetchall()
        return [dict(row) for row in rows]

    def expired_preflight_checkout(self, repository_id: str, head: str, cutoff: float) -> bool:
        """确认有对应的旧 CI 记录，并保护同仓库尚未结束的门禁及预热任务。"""

        with self.connect() as connection:
            return bool(connection.execute(
                "SELECT EXISTS(SELECT 1 FROM preflight_runs WHERE repository_id=?1 AND head_sha=?2 "
                "AND status IN ('success','failure','error','timed_out','cancelled','superseded') AND finished_at < ?3 "
                "UNION ALL SELECT 1 FROM preflight_checkout_history "
                "WHERE repository_id=?1 AND head_sha=?2 AND finished_at < ?3) "
                "AND NOT EXISTS(SELECT 1 FROM preflight_runs WHERE repository_id=?1 "
                "AND (status='running' OR finished_at IS NULL))",
                (repository_id, head, cutoff),
            ).fetchone()[0])

    def trim_expired_event_copies(self, older_than: float) -> int:
        """分批释放已结束 Agent 的过期消息副本。"""

        with self.connect() as connection:
            count = run_retention.trim_expired_copies(connection, older_than, ci=False)
        # 对已支持增量回收的库限制单批耗时，大库的剩余空页供后续写入复用。
        with self.connect() as connection:
            if connection.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:
                connection.execute("PRAGMA incremental_vacuum(256)").fetchall()
        return count

    def run_workspace_cleanup_records(self, root_run_id: str) -> list[dict[str, Any]]:
        """只读取任务树自有工作区元数据，不加载 Prompt、环境或日志。"""

        with self.connect() as connection:
            rows = connection.execute(
                "SELECT run_id, repository_id, workspace_path FROM agent_runs "
                "WHERE root_run_id = ? AND workspace_status IN ('active', 'retained') "
                "AND workspace_path IS NOT NULL AND workspace_path != ''",
                (root_run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_workspace_cleanup(self, run_id: str, path: str, outcome: dict[str, Any]) -> None:
        """回写所有共享此目录的运行记录，并原子记录清理时间和原因。"""

        now = time.time()
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT run_id FROM agent_runs WHERE run_id = ? OR workspace_path = ?",
                (run_id, path),
            ).fetchall()
            for row in rows:
                if outcome["status"] == "removed":
                    connection.execute(
                        "UPDATE agent_runs SET workspace_status = 'removed', workspace_reason = ? "
                        "WHERE run_id = ?",
                        (outcome.get("reason") or "保留期已到，定时清理完成", row["run_id"]),
                    )
                connection.execute(
                    "INSERT INTO run_logs (run_id, created_at, stream, event_type, payload) "
                    "VALUES (?, ?, 'system', ?, ?)",
                    (row["run_id"], now, f"workspace.cleanup.{outcome['status']}",
                     json.dumps({**outcome, "cleaned_at": now}, ensure_ascii=False)),
                )

    def agent_run_failure(self, idempotency_key: str) -> dict[str, Any] | None:
        """供同一事件的其他分支重试时复用不可重试的失败分类。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT error, error_code, retryable FROM agent_runs "
                "WHERE idempotency_key = ? AND status IN ('failed', 'timed_out')",
                (idempotency_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def finish_agent_run(self, result: AgentResult, *, replacement_id: str | None = None) -> None:
        """保存运行结论。已启动的任务即使被替代，也保留调度关联和完整运行历史。"""

        with self.connect() as connection:
            if replacement_id:
                # 抑制记录与运行终态同时生效，避免重启时只写入其中一半。
                connection.execute(
                    """INSERT OR IGNORE INTO event_rule_suppressions(event_id,rule_name,post_ci_replacement)
                       SELECT event_id,rule_name,? FROM agent_runs WHERE run_id=? AND parent_run_id IS NULL
                         AND cancel_requested=0 AND status IN ('queued','preparing','running')""",
                    (replacement_id, result.run_id),
                )
                # 取得并发名额后仍可能在等缓存锁，此时尚未开始准备，按排队跳过结算。
                connection.execute(
                    """DELETE FROM event_agent_dispatches WHERE idempotency_key IN (
                           SELECT idempotency_key FROM agent_runs WHERE run_id=? AND status='queued'
                             AND parent_run_id IS NULL AND cancel_requested=0
                       )""", (result.run_id,),
                )
            connection.execute(
                """
                UPDATE agent_runs
                SET status = ?, final_message = ?, thread_id = ?, usage = ?,
                    events = ?, error = ?, error_code = ?, retryable = ?, concurrency_acquired = 0,
                    execution_phase = 'local', phase_since = NULL, model_provider_id = NULL, model_provider_limit = NULL,
                    queue_reason = NULL, finished_at = ?
                WHERE run_id = ?
                """,
                (
                    result.status,
                    result.final_message,
                    result.thread_id,
                    json.dumps(result.usage, ensure_ascii=False),
                    json.dumps(result.events, ensure_ascii=False),
                    result.error,
                    result.error_code,
                    int(result.retryable),
                    time.time(),
                    result.run_id,
                ),
            )

    def update_agent_resources(self, run_id: str, attempt: int, usage: dict[str, int | float]) -> None:
        """只接受当前尝试的采样，重试和清理都不允许旧任务回填。"""

        with self.connect() as connection:
            connection.execute(
                """UPDATE agent_runs SET resource_usage = ?
                   WHERE run_id = ? AND attempts = ? AND status IN ('preparing', 'running')""",
                (json.dumps(usage), run_id, attempt),
            )

    def count_root_runs(self, root_run_id: str) -> int:
        """统计一个根任务下创建的不同 Agent 运行数。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM agent_runs WHERE root_run_id = ?",
                (root_run_id,),
            ).fetchone()
        return int(row["count"])

    @staticmethod
    def _take_locks(
        connection: sqlite3.Connection, keys: list[str], owner: str, ttl_seconds: int,
        repository_id: str | None = None,
    ) -> bool:
        """由外层写事务决定提交或回滚，保证额度与可重入租约不可分割。"""

        now = time.time()
        expires_at = now + ttl_seconds
        connection.execute("DELETE FROM resource_locks WHERE expires_at <= ?", (now,))
        for key in keys:
            row = connection.execute(
                "SELECT owner FROM resource_locks WHERE resource_key = ?",
                (key,),
            ).fetchone()
            if row is not None and row["owner"] != owner:
                return False
        for key in keys:
            connection.execute(
                """
                INSERT INTO resource_locks (
                    resource_key, owner, hold_count, expires_at, updated_at, repository_id
                ) VALUES (?, ?, 1, ?, ?, ?)
                ON CONFLICT(resource_key) DO UPDATE SET
                    hold_count = hold_count + 1,
                    expires_at = excluded.expires_at,
                    updated_at = excluded.updated_at
                """,
                (key, owner, expires_at, now, repository_id),
            )
        return True

    def acquire_locks(
        self,
        resource_keys: Iterable[str],
        owner: str,
        ttl_seconds: int,
        repository_id: str | None = None,
    ) -> bool:
        """原子申请多个可重入资源租约。"""

        keys = sorted(set(resource_keys))
        if not keys:
            return True
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not self._take_locks(connection, keys, owner, ttl_seconds, repository_id):
                connection.rollback()
                return False
            connection.commit()
        return True

    def renew_locks(
        self,
        resource_keys: Iterable[str],
        owner: str,
        ttl_seconds: int,
    ) -> bool:
        """续期当前所有者持有的资源租约。"""

        keys = sorted(set(resource_keys))
        if not keys:
            return True
        now = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for key in keys:
                row = connection.execute(
                    "SELECT owner FROM resource_locks WHERE resource_key = ?",
                    (key,),
                ).fetchone()
                if row is None or row["owner"] != owner:
                    connection.rollback()
                    return False
            connection.executemany(
                """
                UPDATE resource_locks SET expires_at = ?, updated_at = ?
                WHERE resource_key = ? AND owner = ?
                """,
                [(now + ttl_seconds, now, key, owner) for key in keys],
            )
            connection.commit()
        return True

    def release_locks(self, resource_keys: Iterable[str], owner: str) -> None:
        """释放一次可重入持有计数。"""

        keys = sorted(set(resource_keys))
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for key in keys:
                row = connection.execute(
                    """
                    SELECT hold_count FROM resource_locks
                    WHERE resource_key = ? AND owner = ?
                    """,
                    (key, owner),
                ).fetchone()
                if row is None:
                    continue
                if row["hold_count"] <= 1:
                    connection.execute(
                        "DELETE FROM resource_locks WHERE resource_key = ? AND owner = ?",
                        (key, owner),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE resource_locks
                        SET hold_count = hold_count - 1, updated_at = ?
                        WHERE resource_key = ? AND owner = ?
                        """,
                        (time.time(), key, owner),
                    )
            connection.commit()

    def append_run_log(
        self,
        run_id: str,
        *,
        stream: str,
        event_type: str,
        payload: str | dict[str, Any] | list[Any],
    ) -> int:
        """追加一条可供 SSE 按游标读取的运行日志。"""

        encoded = (
            payload
            if isinstance(payload, str)
            else json.dumps(payload, ensure_ascii=False)
        )
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO run_logs (
                    run_id, created_at, stream, event_type, payload
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, time.time(), stream, event_type, encoded),
            )
        return int(cursor.lastrowid)

    def log_run_status(self, run_id: str, *, preflight: bool) -> str | None:
        """日志流只按主键读取运行状态，清理后不从门禁凭据恢复已删除的运行。"""

        query = (
            "SELECT status FROM preflight_runs WHERE run_id = ?"
            if preflight else "SELECT status FROM agent_runs WHERE run_id = ?"
        )
        with self.connect() as connection:
            row = connection.execute(query, (run_id,)).fetchone()
        return None if row is None else row["status"]

    def list_run_logs(
        self,
        run_id: str,
        *,
        after_id: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """返回某次运行在指定游标之后的日志。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, run_id, created_at, stream, event_type, payload
                FROM run_logs
                WHERE run_id = ? AND id > ?
                ORDER BY id ASC LIMIT ?
                """,
                (run_id, after_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_latest_git_logs(self, run_id: str) -> list[dict[str, Any]]:
        """按命令合并最新 Git 状态，不截取前若干日志而遗漏长任务进展。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                WITH valid_logs AS (
                    SELECT id,
                           CASE WHEN json_valid(payload)
                                THEN json_extract(payload, '$.command_id')
                                ELSE NULL END AS command_id
                    FROM run_logs
                    WHERE run_id = ? AND event_type GLOB 'workspace.git.*'
                ), commands AS (
                    SELECT MIN(id) AS first_id, MAX(id) AS latest_id
                    FROM valid_logs WHERE typeof(command_id) = 'text'
                    GROUP BY command_id
                )
                SELECT logs.* FROM commands
                JOIN run_logs AS logs ON logs.id = commands.latest_id
                ORDER BY commands.first_id
                """,
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def append_preflight_log(
        self,
        run_id: str,
        *,
        stream: str,
        event_type: str,
        payload: str | dict[str, Any] | list[Any],
    ) -> int:
        """追加一条可供 CI 详情页按游标实时读取的日志。"""

        encoded = (
            payload
            if isinstance(payload, str)
            else json.dumps(payload, ensure_ascii=False)
        )
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO preflight_logs (
                    run_id, created_at, stream, event_type, payload, output_chars, output_newlines
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, time.time(), stream, event_type, encoded,
                 len(encoded) if event_type == "output" else None,
                 encoded.count("\n") if event_type == "output" else None),
            )
        return int(cursor.lastrowid)

    def list_preflight_logs(
        self,
        run_id: str,
        *,
        after_id: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """返回某次 CI 在指定游标之后产生的实时日志。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, run_id, created_at, stream, event_type, payload
                FROM preflight_logs
                WHERE run_id = ? AND id > ?
                ORDER BY id ASC LIMIT ?
                """,
                (run_id, after_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """返回运行详情和直属 sub-agent。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT agent_runs.*,
                       event_inbox.repository_id AS event_repository_id,
                       event_inbox.number AS event_change_request_number,
                       event_inbox.payload AS event_payload
                FROM agent_runs
                LEFT JOIN event_inbox ON event_inbox.event_id = agent_runs.event_id
                WHERE agent_runs.run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            performance = agent_performance(connection, row)
            children = connection.execute(
                """
                SELECT run_id, agent_name, status, started_at, finished_at,
                       queue_reason, queue_only_seconds, queue_started_at,
                       workspace_path, workspace_status,
                       workspace_reason, error, error_code, retryable
                FROM agent_runs WHERE parent_run_id = ? ORDER BY started_at ASC
                """,
                (run_id,),
            ).fetchall()
        result = self._decorate_run_record(dict(row))
        for key in ("environment", "usage", "model_snapshot", "trigger_context", "resource_usage"):
            if result.get(key):
                result[key] = json.loads(result[key])
        result.pop("events", None)
        result["performance"] = performance
        result["children"] = [dict(child) for child in children]
        # 等待记录只含阶段、期限和安全摘要，不包含凭据或平台原始输出。
        from .run_waits import RunWaits

        result["waits"] = RunWaits(self).list(run_id)
        return result

    @staticmethod
    def _decorate_run_record(record: dict[str, Any]) -> dict[str, Any]:
        """从关联事件中提取运行列表需要的 MR/PR 摘要。"""

        event_repository_id = record.pop("event_repository_id", None)
        event_change_request_number = record.pop(
            "event_change_request_number",
            None,
        )
        if not record.get("repository_id") and event_repository_id:
            record["repository_id"] = event_repository_id
        if (
            record.get("change_request_number") is None
            and event_change_request_number is not None
        ):
            record["change_request_number"] = event_change_request_number
        event_payload = record.pop("event_payload", None)
        if not event_payload:
            return record
        try:
            event = json.loads(event_payload)
        except (TypeError, json.JSONDecodeError):
            return record
        snapshot = event.get("current") or event.get("new") or {}
        if not record.get("change_request_title"):
            record["change_request_title"] = snapshot.get("title")
        if not record.get("change_request_url"):
            record["change_request_url"] = snapshot.get("web_url")
        return record

    def latest_repository_run(self, repository_id: str) -> dict[str, Any] | None:
        """只读取仓库状态需要的最近运行元数据，兼容旧事件与资源键归属。"""

        with self.connect() as connection:
            row = connection.execute(
                f"""SELECT agent_runs.run_id, agent_runs.status,
                           agent_runs.started_at, agent_runs.finished_at
                    FROM agent_runs
                    LEFT JOIN event_inbox ON event_inbox.event_id=agent_runs.event_id
                    WHERE {_RUN_REPOSITORY_CONDITION}
                    ORDER BY agent_runs.started_at DESC, agent_runs.run_id DESC LIMIT 1""",
                (repository_id, repository_id, f"%:{repository_id}:%"),
            ).fetchone()
        return dict(row) if row else None

    def has_preparing_repository_run(self, repository_id: str) -> bool:
        """仅检查仍准备工作区的运行，不能被较新的已完成记录掩盖。"""

        with self.connect() as connection:
            row = connection.execute(
                f"""SELECT 1 FROM agent_runs
                    LEFT JOIN event_inbox ON event_inbox.event_id=agent_runs.event_id
                    WHERE agent_runs.status='preparing' AND {_RUN_REPOSITORY_CONDITION}
                    LIMIT 1""",
                (repository_id, repository_id, f"%:{repository_id}:%"),
            ).fetchone()
        return row is not None

    def list_runs(
        self,
        limit: int | None = 20,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        agent_name: str | None = None,
        repository_id: str | None = None,
        number: int | None = None,
    ) -> list[dict[str, Any]]:
        """按可选条件返回最近 Agent 运行摘要。"""

        conditions: list[str] = []
        parameters: list[Any] = []
        if statuses is not None:
            if not statuses:
                conditions.append("1 = 0")
            else:
                placeholders = ", ".join("?" for _ in statuses)
                conditions.append(f"agent_runs.status IN ({placeholders})")
                parameters.extend(statuses)
        elif status:
            conditions.append("agent_runs.status = ?")
            parameters.append(status)
        if agent_name:
            conditions.append("agent_runs.agent_name = ?")
            parameters.append(agent_name)
        if repository_id:
            conditions.append(_RUN_REPOSITORY_CONDITION)
            parameters.extend(
                (repository_id, repository_id, f"%:{repository_id}:%")
            )
        if number is not None:
            conditions.append(
                "(agent_runs.change_request_number = ? "
                "OR event_inbox.number = ?)"
            )
            parameters.extend((number, number))
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit_clause = ""
        if limit is not None:
            limit_clause = "LIMIT ?"
            parameters.append(limit)

        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT agent_runs.run_id, agent_runs.root_run_id,
                       agent_runs.parent_run_id, agent_runs.event_id,
                       agent_runs.rule_name, agent_runs.agent_name,
                       agent_runs.resource_key, agent_runs.status,
                       agent_runs.attempts, agent_runs.error,
                       agent_runs.error_code, agent_runs.retryable,
                       agent_runs.queue_reason, agent_runs.queue_only_seconds, agent_runs.queue_started_at,
                       agent_runs.execution_phase,
                       agent_runs.cancel_requested, agent_runs.cancel_source,
                       agent_runs.workspace_path, agent_runs.workspace_status,
                       agent_runs.workspace_reason, agent_runs.started_at,
                       agent_runs.finished_at, agent_runs.repository_id,
                       agent_runs.change_request_number,
                       agent_runs.change_request_title,
                       agent_runs.change_request_url,
                       agent_runs.trigger_source,
                       agent_runs.trigger_context,
                       event_inbox.repository_id AS event_repository_id,
                       event_inbox.number AS event_change_request_number,
                       event_inbox.payload AS event_payload
                FROM agent_runs
                LEFT JOIN event_inbox ON event_inbox.event_id = agent_runs.event_id
                {where}
                ORDER BY agent_runs.started_at DESC, agent_runs.run_id DESC
                {limit_clause}
                """,
                parameters,
            ).fetchall()
        results = [self._decorate_run_record(dict(row)) for row in rows]
        for result in results:
            if result.get("trigger_context"):
                result["trigger_context"] = json.loads(result["trigger_context"])
        return results

    def scheduler_counts(self) -> dict[str, int]:
        """与准入事务共用根运行和命令口径，始终按整机统计。"""

        with self.connect() as connection:
            row = connection.execute(
                """SELECT
                   COUNT(CASE WHEN parent_run_id IS NULL THEN 1 END) AS agents,
                   COUNT(CASE WHEN parent_run_id IS NULL AND execution_phase = 'local' THEN 1 END) AS local_agents,
                   COUNT(CASE WHEN execution_phase = 'model' THEN 1 END) AS model_requests,
                   COUNT(CASE WHEN execution_phase = 'model_queue' THEN 1 END) AS model_waiting,
                   COUNT(CASE WHEN execution_phase = 'resuming' THEN 1 END) AS resuming,
                   (SELECT count(*) FROM agent_runs WHERE parent_run_id IS NULL AND concurrency_acquired = 0
                    AND status = 'queued' AND cancel_requested = 0) AS waiting,
                   (SELECT count(*) FROM preflight_step_runs WHERE status = 'running') AS ci_commands
                   FROM agent_runs WHERE concurrency_acquired = 1 AND status IN ('queued','preparing','running')"""
            ).fetchone()
        return dict(row)

    def dashboard_stats(self, repository_id: str | None = None) -> dict[str, Any]:
        """按仓库范围统计概览，未指定仓库时保留全局汇总。"""

        run_where = ""
        run_parameters: tuple[Any, ...] = ()
        event_where = ""
        event_parameters: tuple[Any, ...] = ()
        if repository_id:
            # 新记录使用仓库字段；旧记录依次通过关联事件、资源键恢复归属。
            escaped_id = repository_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            run_where = """
                WHERE COALESCE(agent_runs.repository_id, event_inbox.repository_id) = ?
                   OR (agent_runs.repository_id IS NULL
                       AND event_inbox.repository_id IS NULL
                       AND agent_runs.resource_key LIKE ? ESCAPE '\\')
            """
            run_parameters = (repository_id, f"%:{escaped_id}:%")
            event_where = "WHERE repository_id = ?"
            event_parameters = (repository_id,)

        with self.connect() as connection:
            run_rows = connection.execute(
                f"""
                SELECT agent_runs.status, COUNT(*) AS count FROM agent_runs
                LEFT JOIN event_inbox ON event_inbox.event_id = agent_runs.event_id
                {run_where}
                GROUP BY agent_runs.status
                """,
                run_parameters,
            ).fetchall()
            event_rows = connection.execute(
                f"SELECT status, COUNT(*) AS count FROM event_inbox {event_where} GROUP BY status",
                event_parameters,
            ).fetchall()
            snapshot_rows = connection.execute(
                "SELECT payload FROM snapshots"
            ).fetchall()
        change_requests: dict[str, int] = {"total": 0}
        for row in snapshot_rows:
            snapshot = ChangeRequestSnapshot.model_validate_json(row["payload"])
            if repository_id and snapshot.repository_id != repository_id:
                continue
            state = snapshot.state
            change_requests["total"] += 1
            change_requests[state] = change_requests.get(state, 0) + 1
        return {
            "runs": {row["status"]: row["count"] for row in run_rows},
            "events": {row["status"]: row["count"] for row in event_rows},
            "change_requests": change_requests,
        }

    @staticmethod
    def _event_list_filter(
        status: str | Sequence[str] | None,
        repository_id: str | None,
        number: int | None,
        event_id: str | None,
    ) -> tuple[str, list[Any]]:
        """分页和总数共用事件表条件，所有筛选值都通过参数绑定。"""

        conditions: list[str] = []
        parameters: list[Any] = []
        statuses = [status] if isinstance(status, str) else list(status or ())
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            conditions.append(f"status IN ({placeholders})")
            parameters.extend(statuses)
        if repository_id:
            conditions.append("repository_id = ?")
            parameters.append(repository_id)
        if number is not None:
            conditions.append("number = ?")
            parameters.append(number)
        if event_id:
            conditions.append("event_id = ?")
            parameters.append(event_id)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return where, parameters

    def list_events(
        self,
        limit: int | None = 50,
        *,
        offset: int = 0,
        status: str | Sequence[str] | None = None,
        repository_id: str | None = None,
        number: int | None = None,
        event_id: str | None = None,
        sort_by: str = "occurred_at",
        sort_direction: str = "desc",
    ) -> list[dict[str, Any]]:
        """返回最近 MR/PR 语义事件。"""

        sort_expressions = {
            "occurred_at": (
                "julianday(json_extract(event_inbox.payload, '$.occurred_at'))"
            ),
            "number": "event_inbox.number",
        }
        if sort_by not in sort_expressions:
            raise ValueError(f"不支持的事件排序字段：{sort_by}")
        normalized_direction = sort_direction.lower()
        if normalized_direction not in {"asc", "desc"}:
            raise ValueError(f"不支持的排序方向：{sort_direction}")
        sort_expression = sort_expressions[sort_by]
        order_direction = normalized_direction.upper()

        where, parameters = self._event_list_filter(status, repository_id, number, event_id)
        # 精确定位沿用主键或 MR / PR 索引。宽范围筛选只扫时间索引，
        # 防止 SQLite 选用单列状态索引后，回表解析所有命中事件的正文再排序。
        index = "INDEXED BY idx_event_inbox_timeline"
        if event_id or (repository_id and number is not None):
            index = ""
        # 内外排序保持一致，即使多个扫描事件时间相同或历史时间缺失也能稳定翻页。
        order = f"""sort_value {order_direction} NULLS LAST,
                    event_inbox.repository_id ASC, event_inbox.number DESC,
                    event_inbox.created_at DESC, event_inbox.event_id DESC"""
        parameters.extend((limit, max(0, offset)) if limit is not None else (-1, 0))
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                WITH event_page AS (
                    SELECT event_id, {sort_expression} AS sort_value
                    FROM event_inbox {index}
                    {where}
                    ORDER BY {order}
                    LIMIT ? OFFSET ?
                )
                SELECT event_inbox.event_id, event_inbox.event_type,
                       event_inbox.repository_id, event_inbox.number,
                       event_inbox.status, event_inbox.attempts,
                       event_inbox.error, event_inbox.error_code,
                       event_inbox.retryable, event_inbox.queue_reason,
                       event_inbox.unmatched_reason,
                       (SELECT json_group_array(s.rule_name)
                        FROM event_rule_suppressions s
                        WHERE s.event_id = event_inbox.event_id AND s.post_ci_replacement IS NOT NULL
                       ) AS post_ci_skipped_rules,
                       event_inbox.created_at,
                       event_inbox.updated_at,
                       json_extract(event_inbox.payload, '$.occurred_at')
                           AS occurred_at,
                       COALESCE(
                           json_extract(event_inbox.payload, '$.origin'),
                           'scanner'
                       ) AS origin,
                       json_extract(event_inbox.payload, '$.source_activity_id')
                           AS source_activity_id,
                       json_extract(event_inbox.payload, '$.source_activity_type')
                           AS source_activity_type,
                       json_extract(event_inbox.payload, '$.source_occurred_at')
                           AS source_occurred_at,
                       json_extract(event_inbox.payload, '$.source_event_id')
                           AS source_event_id,
                       json_extract(event_inbox.payload, '$.source_event_occurred_at')
                           AS source_event_occurred_at,
                       preflight.status AS preflight_status,
                       CASE WHEN preflight.status='superseded' AND json_valid(preflight.performance)
                            THEN json_extract(preflight.performance, '$.replacement_event_id')
                       END AS preflight_replacement_event_id,
                       (SELECT payload FROM preflight_disk_waits WHERE run_id = preflight.run_id) AS disk_wait,
                       preflight.run_id AS preflight_run_id,
                       preflight.exit_code AS preflight_exit_code,
                       preflight.failed_step AS preflight_failed_step,
                       preflight.error AS preflight_error,
                       preflight.status_published AS preflight_status_published,
                       preflight_link.reused AS preflight_reused,
                       COALESCE(dispatch_stats.trigger_count, 0) AS trigger_count,
                       COALESCE(dispatch_stats.sub_agent_count, 0)
                           AS sub_agent_count,
                       COALESCE(dispatch_stats.agent_queued_count, 0)
                           AS agent_queued_count,
                       COALESCE(dispatch_stats.agent_preparing_count, 0)
                           AS agent_preparing_count,
                       COALESCE(dispatch_stats.agent_running_count, 0)
                           AS agent_running_count,
                       COALESCE(dispatch_stats.agent_completed_count, 0)
                           AS agent_completed_count,
                       COALESCE(dispatch_stats.agent_failed_count, 0)
                           AS agent_failed_count,
                       COALESCE(dispatch_stats.agent_timed_out_count, 0)
                           AS agent_timed_out_count,
                       COALESCE(dispatch_stats.agent_cancelled_count, 0)
                           AS agent_cancelled_count,
                       COALESCE(dispatch_stats.agent_deduplicated_count, 0)
                           AS agent_deduplicated_count
                FROM event_page
                JOIN event_inbox ON event_inbox.event_id = event_page.event_id
                LEFT JOIN (
                    SELECT dispatch.event_id,
                           COUNT(DISTINCT dispatch.idempotency_key)
                               AS trigger_count,
                           SUM(
                               CASE
                                   WHEN family.parent_run_id IS NOT NULL
                                   THEN 1 ELSE 0
                               END
                           ) AS sub_agent_count,
                           SUM(
                               CASE
                                   WHEN family.run_id IS NULL
                                     OR family.status = 'queued'
                                   THEN 1 ELSE 0
                               END
                           ) AS agent_queued_count,
                           SUM(CASE WHEN family.status = 'preparing' THEN 1 ELSE 0 END)
                               AS agent_preparing_count,
                           SUM(CASE WHEN family.status = 'running' THEN 1 ELSE 0 END)
                               AS agent_running_count,
                           SUM(CASE WHEN family.status = 'completed' THEN 1 ELSE 0 END)
                               AS agent_completed_count,
                           SUM(CASE WHEN family.status = 'failed' THEN 1 ELSE 0 END)
                               AS agent_failed_count,
                           SUM(CASE WHEN family.status = 'timed_out' THEN 1 ELSE 0 END)
                               AS agent_timed_out_count,
                           SUM(CASE WHEN family.status = 'cancelled' THEN 1 ELSE 0 END)
                               AS agent_cancelled_count,
                           SUM(CASE WHEN family.status = 'cancelled' AND family.error_code = 'cross_scan_deduplicated'
                                    THEN 1 ELSE 0 END) AS agent_deduplicated_count
                    FROM event_agent_dispatches AS dispatch
                    LEFT JOIN agent_runs AS root_run
                        ON root_run.idempotency_key = dispatch.idempotency_key
                    LEFT JOIN agent_runs AS family
                        ON family.root_run_id = root_run.run_id
                    -- 只汇总当页事件，保留同一事件的全部根任务和子任务。
                    WHERE dispatch.event_id IN (SELECT event_id FROM event_page)
                    GROUP BY dispatch.event_id
                ) AS dispatch_stats
                    ON dispatch_stats.event_id = event_inbox.event_id
                LEFT JOIN event_preflight_links AS preflight_link
                    ON preflight_link.id = (
                        SELECT candidate.id
                        FROM event_preflight_links AS candidate
                        WHERE candidate.event_id = event_inbox.event_id
                        ORDER BY candidate.linked_at DESC, candidate.id DESC
                        LIMIT 1
                    )
                LEFT JOIN preflight_runs AS preflight
                    ON preflight.run_id = preflight_link.run_id
                ORDER BY {order}
                """,
                parameters,
            ).fetchall()
        # 列表和详情复用同一组规则，部分跳过不能掩盖其他 Agent 的真实执行状态。
        return [{
            **dict(row),
            "disk_wait": json.loads(row["disk_wait"]) if row["disk_wait"] else None,
            "post_ci_skipped_rules": sorted(json.loads(row["post_ci_skipped_rules"])),
        } for row in rows]

    def count_events(
        self,
        *,
        status: str | Sequence[str] | None = None,
        repository_id: str | None = None,
        number: int | None = None,
        event_id: str | None = None,
    ) -> int:
        """返回与事件列表筛选条件一致的记录总数。"""

        where, parameters = self._event_list_filter(status, repository_id, number, event_id)
        with self.connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS count FROM event_inbox {where}",
                parameters,
            ).fetchone()
        return int(row["count"])

    def _read_test_timings(
        self, run_id: str, finished_at: float, steps: tuple[str, ...],
    ) -> dict[str, Any]:
        """结束时间区分复用同一运行 ID 的不同重试，流式读取保留的脱敏输出。"""

        return analyze_test_timings(self.iter_preflight_output(run_id), set(steps))

    def _compare_ci_versions(self, repo: str, previous: str, current: str) -> str:
        """两版历史均可读取时才细分变更，避免把无关配置保存当成重跑原因。"""

        versions = [self.get_config_version(rev) for rev in (previous, current)]
        return config_change_reason(repo, [v["content"] for v in versions if v])

    def _preflight_reason(self, connection: sqlite3.Connection, run: sqlite3.Row) -> str:
        """解释原始执行，与后续事件对本次结果的复用分开显示，不参与幂等判断。"""

        if run["trigger_source"] in ("manual", "warmup"):
            return run["trigger_source"]
        if run["attempts"] > 1:
            return "retry"
        # 同一运行后续被普通事件复用时，首次执行原因仍属于强制重跑。
        if connection.execute(
            """SELECT 1 FROM event_inbox WHERE event_id=?
               AND json_extract(payload, '$.preflight_rerun_of') IS NOT NULL""", (run["event_id"],),
        ).fetchone():
            return "forced"
        prior = connection.execute(
            """
            SELECT head_sha, source_generation, config_revision, status
            FROM preflight_runs
            WHERE repository_id = ? AND number = ? AND trigger_source = 'event'
              AND started_at < ?
            ORDER BY (head_sha = ?) DESC, started_at DESC LIMIT 1
            """,
            (run["repository_id"], run["number"], run["started_at"], run["head_sha"]),
        ).fetchone()
        if prior is None:
            return "no_history"
        if prior["head_sha"] != run["head_sha"]:
            return "source_changed"
        if prior["source_generation"] != run["source_generation"]:
            return "source_switched"
        if prior["config_revision"] != run["config_revision"]:
            reason = self._config_change(run["repository_id"], prior["config_revision"], run["config_revision"])
            if reason != "no_match":
                return reason
        if prior["status"] in {"cancelled", "superseded", "error"}:
            return "previous_incomplete"
        return "no_match"

    def get_event_detail(self, event_id: str) -> dict[str, Any] | None:
        """按需返回单个事件、Agent 调度和全部 CI 摘要。"""

        records = self.list_events(None, event_id=event_id)
        if not records:
            return None
        with self.connect() as connection:
            change_request_row = connection.execute(
                """
                SELECT COALESCE(
                           NULLIF(json_extract(event.payload, '$.current.web_url'), ''),
                           NULLIF(json_extract(event.payload, '$.new.web_url'), ''),
                           NULLIF(json_extract(event.payload, '$.old.web_url'), ''),
                           NULLIF(json_extract(snapshot.payload, '$.web_url'), '')
                       ) AS change_request_url,
                       COALESCE(json_extract(event.payload, '$.source_generation'), 1) AS generation
                FROM event_inbox AS event
                LEFT JOIN snapshots AS snapshot
                    ON snapshot.snapshot_key = (
                        event.repository_id || ':' || event.number
                    )
                WHERE event.event_id = ?
                """,
                (event_id,),
            ).fetchone()
            dispatch_rows = connection.execute(
                """
                SELECT dispatch.idempotency_key, dispatch.rule_name,
                       dispatch.agent_name, dispatch.created_at,
                       run.run_id, run.root_run_id, run.parent_run_id,
                       run.status AS run_status,
                       run.error AS run_error, run.error_code AS run_error_code,
                       run.retryable AS run_retryable, run.started_at,
                       run.finished_at, run.queue_only_seconds, run.queue_started_at
                FROM event_agent_dispatches AS dispatch
                LEFT JOIN agent_runs AS run
                    ON run.idempotency_key = dispatch.idempotency_key
                WHERE dispatch.event_id = ?
                ORDER BY dispatch.created_at, dispatch.rule_name,
                         dispatch.agent_name
                """,
                (event_id,),
            ).fetchall()
            agent_run_rows = connection.execute(
                """
                SELECT family.run_id, family.root_run_id,
                       family.parent_run_id, family.idempotency_key,
                       family.rule_name, family.agent_name,
                       family.status AS run_status,
                       family.error AS run_error,
                       family.error_code AS run_error_code,
                       family.retryable AS run_retryable, family.started_at,
                       family.finished_at, family.queue_only_seconds, family.queue_started_at
                FROM event_agent_dispatches AS dispatch
                JOIN agent_runs AS root_run
                    ON root_run.idempotency_key = dispatch.idempotency_key
                JOIN agent_runs AS family
                    ON family.root_run_id = root_run.run_id
                WHERE dispatch.event_id = ?
                ORDER BY family.started_at, family.run_id
                """,
                (event_id,),
            ).fetchall()
            # 失败诊断不属于普通规则调度树，事件计时只需它的状态和起止时间。
            preflight_rows = connection.execute(
                """
                SELECT preflight.run_id, preflight.event_id, preflight.repository_id,
                       preflight.number, preflight.head_sha,
                       preflight.source_generation, preflight.trigger_source,
                       preflight.config_revision, preflight.status,
                       preflight.attempts, preflight.failed_step,
                       preflight.exit_code,
                       preflight.error, preflight.status_published,
                       preflight.started_at, preflight.finished_at,
                       json_extract(preflight.performance, '$.peak_rss_bytes') AS peak_rss_bytes,
                       json_extract(preflight.performance, '$.queue_only_seconds') AS queue_only_seconds,
                       json_extract(preflight.performance, '$.queue_started_at') AS queue_started_at,
                       link.reused, link.linked_at,
                       diagnosis.status AS diagnosis_status,
                       diagnosis.attempt AS diagnosis_attempt,
                       diagnosis.error AS diagnosis_error,
                       COALESCE(first_diagnosis.created_at, diagnosis.created_at) AS diagnosis_created_at,
                       COALESCE(first_diagnosis.finished_at, diagnosis.finished_at) AS diagnosis_finished_at
                FROM event_preflight_links AS link
                JOIN preflight_runs AS preflight
                    ON preflight.run_id = link.run_id
                LEFT JOIN preflight_diagnoses AS diagnosis
                    ON diagnosis.preflight_run_id = link.run_id
                -- 手动重新诊断只刷新状态，原事件耗时仍按首轮诊断计算。
                LEFT JOIN preflight_diagnosis_history AS first_diagnosis
                    ON first_diagnosis.preflight_run_id = link.run_id AND first_diagnosis.attempt = 1
                WHERE link.event_id = ?
                ORDER BY link.linked_at DESC, link.id DESC
                """,
                (event_id,),
            ).fetchall()
            preflights = [
                {**dict(row), "reuse_reason": "reused" if row["reused"] else self._preflight_reason(connection, row)}
                for row in preflight_rows
            ]
            # 提前说明历史页面为什么不可重跑。真正提交时仍需在写事务中复核。
            if preflights and change_request_row and records[0]["status"] in {"completed", "failed"}:
                target = preflights[0]
                try:
                    self._check_preflight_rerun_target(
                        connection, target["run_id"], target["repository_id"], target["number"],
                        target["head_sha"], change_request_row["generation"],
                    )
                except PreflightRerunConflict as exc:
                    target["rerun_blocked_reason"] = str(exc)
        return {
            **records[0],
            "change_request_url": (
                change_request_row["change_request_url"]
                if change_request_row is not None
                else None
            ),
            "dispatches": [dict(row) for row in dispatch_rows],
            "agent_runs": [dict(row) for row in agent_run_rows],
            "preflights": preflights,
            # 保留最新单条字段，兼容只识别旧事件详情结构的客户端。
            "preflight": preflights[0] if preflights else None,
        }

    def list_preflight_runs(
        self,
        limit: int | None = 100,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        repository_id: str | None = None,
        number: int | None = None,
    ) -> list[dict[str, Any]]:
        """按可选条件返回最近本地 Preflight / CI 运行摘要。"""

        conditions: list[str] = []
        parameters: list[Any] = []
        if statuses is not None:
            if not statuses:
                conditions.append("1 = 0")
            else:
                placeholders = ", ".join("?" for _ in statuses)
                conditions.append(f"preflight.status IN ({placeholders})")
                parameters.extend(statuses)
        elif status:
            conditions.append("preflight.status = ?")
            parameters.append(status)
        if repository_id:
            conditions.append("preflight.repository_id = ?")
            parameters.append(repository_id)
        if number is not None:
            conditions.append("preflight.number = ?")
            parameters.append(number)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit_clause = ""
        if limit is not None:
            limit_clause = "LIMIT ?"
            parameters.append(limit)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT preflight.run_id, preflight.event_id,
                       preflight.repository_id, preflight.number,
                       preflight.head_sha, preflight.config_revision,
                       preflight.trigger_source, preflight.branch,
                       preflight.phase, preflight.cache_path,
                       preflight.cancel_requested,
                       preflight.status, preflight.attempts,
                       (SELECT payload FROM preflight_disk_waits WHERE run_id = preflight.run_id) AS disk_wait,
                       preflight.failed_step, preflight.exit_code,
                       preflight.error, preflight.status_published,
                       preflight.started_at, preflight.finished_at,
                       json_extract(preflight.performance, '$.peak_rss_bytes') AS peak_rss_bytes,
                       json_extract(preflight.performance, '$.queue_only_seconds') AS queue_only_seconds,
                       json_extract(preflight.performance, '$.queue_started_at') AS queue_started_at,
                       COALESCE(event.event_type, receipt.event_type) AS event_type,
                       json_extract(snapshot.payload, '$.title')
                           AS change_request_title,
                       json_extract(snapshot.payload, '$.web_url')
                           AS change_request_url,
                       COALESCE(link_stats.linked_event_count, 0)
                           AS linked_event_count,
                       COALESCE(link_stats.reused_event_count, 0)
                           AS reused_event_count
                FROM preflight_runs AS preflight
                LEFT JOIN event_inbox AS event
                    ON event.event_id = preflight.event_id
                LEFT JOIN event_receipts AS receipt ON receipt.event_id = preflight.event_id
                LEFT JOIN snapshots AS snapshot
                    ON snapshot.snapshot_key = (
                        preflight.repository_id || ':' || preflight.number
                    )
                LEFT JOIN (
                    SELECT run_id, COUNT(*) AS linked_event_count,
                           SUM(CASE WHEN reused = 1 THEN 1 ELSE 0 END)
                               AS reused_event_count
                    FROM event_preflight_links
                    GROUP BY run_id
                ) AS link_stats ON link_stats.run_id = preflight.run_id
                {where}
                ORDER BY preflight.started_at DESC, preflight.run_id DESC
                {limit_clause}
                """,
                parameters,
            ).fetchall()
        return [{**dict(row), "disk_wait": json.loads(row["disk_wait"]) if row["disk_wait"] else None} for row in rows]

    def get_preflight_run(
        self, run_id: str, *, include_history: bool = False,
    ) -> dict[str, Any] | None:
        """按需返回单次本地 Preflight / CI 的完整结果与事件关联。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT preflight.run_id, preflight.event_id,
                       preflight.repository_id, preflight.number,
                       preflight.head_sha, preflight.config_revision,
                       preflight.trigger_source, preflight.branch,
                       preflight.phase, preflight.cache_path, preflight.performance,
                       preflight.cancel_requested,
                       preflight.status, preflight.attempts,
                       (SELECT payload FROM preflight_disk_waits WHERE run_id = preflight.run_id) AS disk_wait,
                       preflight.failed_step, preflight.exit_code,
                       preflight.output, preflight.error,
                       preflight.source_generation, preflight.remote_status_target,
                       preflight.status_published, preflight.github_report_only, preflight.started_at,
                       preflight.finished_at,
                       COALESCE(event.event_type, receipt.event_type) AS event_type,
                       json_extract(snapshot.payload, '$.title')
                           AS change_request_title,
                       json_extract(snapshot.payload, '$.web_url')
                           AS change_request_url
                FROM preflight_runs AS preflight
                LEFT JOIN event_inbox AS event
                    ON event.event_id = preflight.event_id
                LEFT JOIN event_receipts AS receipt ON receipt.event_id = preflight.event_id
                LEFT JOIN snapshots AS snapshot
                    ON snapshot.snapshot_key = (
                        preflight.repository_id || ':' || preflight.number
                    )
                WHERE preflight.run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            event_rows = connection.execute(
                """
                SELECT event.event_id, event.event_type, event.status,
                       json_extract(event.payload, '$.occurred_at')
                           AS occurred_at,
                       link.reused, link.linked_at
                FROM event_preflight_links AS link
                JOIN event_inbox AS event ON event.event_id = link.event_id
                WHERE link.run_id = ?
                ORDER BY link.linked_at DESC, link.id DESC
                """,
                (run_id,),
            ).fetchall()
            step_rows = connection.execute(
                """
                SELECT step_index, name, command, status, timeout_seconds,
                       started_at, finished_at, exit_code, error
                FROM preflight_step_runs
                WHERE run_id = ?
                ORDER BY step_index
                """,
                (run_id,),
            ).fetchall()
            # 只在 UI 详情请求时聚合，实时日志轮询和附件导出不额外查询历史。
            diagnosis = connection.execute(
                "SELECT * FROM preflight_diagnoses WHERE preflight_run_id = ?", (run_id,),
            ).fetchone()
            diagnosis_history = []
            if include_history and diagnosis and diagnosis["attempt"] > 1:
                diagnosis_history = [dict(item) for item in connection.execute(
                    """SELECT * FROM preflight_diagnosis_history
                       WHERE preflight_run_id = ? AND attempt < ? ORDER BY attempt DESC""",
                    (run_id, diagnosis["attempt"]),
                )]
            history = {}
            analysis: dict[str, Any] = {}
            if include_history:
                analysis["reuse_reason"] = self._preflight_reason(connection, row)
            if include_history and step_rows:
                samples = connection.execute(
                    """
                    WITH recent AS (
                        SELECT run_id FROM preflight_runs
                        WHERE repository_id = ? AND started_at < ? AND finished_at IS NOT NULL
                        ORDER BY started_at DESC LIMIT 10
                    )
                    SELECT step.name, step.command, COUNT(*) AS samples,
                           AVG(step.finished_at - step.started_at) AS average_seconds
                    FROM recent JOIN preflight_step_runs AS step ON step.run_id = recent.run_id
                    WHERE step.status = 'success' AND step.finished_at >= step.started_at
                    GROUP BY step.name, step.command
                    """,
                    (row["repository_id"], row["started_at"]),
                ).fetchall()
                history = {(item["name"], item["command"]): item for item in samples}
        steps: list[dict[str, Any]] = []
        for step_row in step_rows:
            step = dict(step_row)
            if sample := history.get((step["name"], step["command"])):
                step.update(history_count=sample["samples"], history_average_seconds=sample["average_seconds"])
            try:
                command = json.loads(str(step["command"]))
            except (TypeError, ValueError):
                command = []
            step["command"] = command if isinstance(command, list) else []
            steps.append(step)
        # 实时输出、日志下载与结果回写均不读取历史日志，终态详情才做文件级统计。
        if include_history and row["finished_at"] is not None and row["status"] != "waiting_for_space":
            timings = self._test_timings(run_id, row["finished_at"], tuple(step["name"] for step in steps))
            if timings:
                analysis["test_timings"] = timings
        return {
            **dict(row),
            **analysis,
            "performance": json.loads(row["performance"]) if row["performance"] else None,
            "disk_wait": json.loads(row["disk_wait"]) if row["disk_wait"] else None,
            "linked_events": [dict(event_row) for event_row in event_rows],
            "steps": steps,
            "diagnosis": dict(diagnosis) if diagnosis else None,
            "diagnosis_history": diagnosis_history,
            "log_upload": self.get_preflight_log_upload(run_id),
            "log_delivery": self.get_preflight_log_delivery(run_id),
            "remote_status_target": json.loads(row["remote_status_target"]) if row["remote_status_target"] else None,
        }

    def save_config_version(
        self,
        revision: str,
        content: str,
        source: str,
    ) -> None:
        """幂等保存一版有效配置。"""

        with self.connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO config_versions (
                    revision, content, source, created_at
                ) VALUES (?, ?, ?, ?)
                """,
                (revision, content, source, time.time()),
            )

    def list_config_versions(self, limit: int = 20) -> list[dict[str, Any]]:
        """返回最近配置版本，不默认携带完整内容。"""

        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, revision, source, created_at
                FROM config_versions ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_config_version(self, revision: str) -> dict[str, Any] | None:
        """按 revision 返回配置历史内容。"""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT revision, content, source, created_at
                FROM config_versions WHERE revision = ?
                """,
                (revision,),
            ).fetchone()
        return None if row is None else dict(row)

    def set_service_state(self, key: str, payload: dict[str, Any]) -> None:
        """更新后台服务心跳或控制状态。"""

        with self.connect() as connection:
            self._write_service_state(connection, key, payload)

    @staticmethod
    def _write_service_state(connection: sqlite3.Connection, key: str, payload: dict[str, Any]) -> None:
        """复用调用方的事务，保证扫描水位与事件的去重资格一致。"""

        connection.execute(
            """INSERT INTO service_state (state_key, payload, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(state_key) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at""",
            (key, json.dumps(payload, ensure_ascii=False), time.time()),
        )

    def get_service_state(self, key: str) -> dict[str, Any] | None:
        """读取后台服务状态。"""

        with self.connect() as connection:
            row = connection.execute(
                "SELECT payload, updated_at FROM service_state WHERE state_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload"])
        payload["updated_at"] = row["updated_at"]
        return payload

    def prune_run_logs(self, older_than: float) -> int:
        """清理实时日志、消息副本及 CI 输出，删除条数仍按实时日志计算。"""

        with self.connect() as connection:
            run_retention.trim_expired_copies(connection, older_than, ci=False)
            run_retention.trim_expired_copies(connection, older_than, ci=True)
            return run_retention.prune_logs(connection, older_than)

    def prune_run_history(
        self, *, ci_cutoff: float, ci_limit: int, agent_cutoff: float, agent_limit: int, max_attempts: int,
    ) -> tuple[int, int]:
        """回收失去最后一个事件的终态运行，并单独限制无事件的运行历史。"""

        with self.connect() as connection:
            return run_retention.prune_run_history(
                connection, ci_cutoff=ci_cutoff, ci_limit=ci_limit, agent_cutoff=agent_cutoff,
                agent_limit=agent_limit, max_attempts=max_attempts,
            )

    def prune_events(
        self, *, older_than: float, unmatched_older_than: float, max_events: int, max_attempts: int,
    ) -> int:
        """按独立保留期和全局上限清理终态事件，保留调度与重放依据。"""

        with self.connect() as connection:
            return prune_event_history(
                connection, older_than=older_than, unmatched_older_than=unmatched_older_than,
                max_events=max_events, max_attempts=max_attempts,
            )
