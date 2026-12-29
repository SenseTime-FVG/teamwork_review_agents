"""按事件的最后一个引用回收运行。独立运行才使用各自的期限与数量。"""

from __future__ import annotations

import json
import sqlite3


def initialize_run_retention(db: sqlite3.Connection) -> None:
    """旧库补齐列后建立索引，避免每轮读取日志或模型上下文。"""

    db.execute("CREATE INDEX IF NOT EXISTS idx_ci_link_run ON event_preflight_links(run_id, event_id)")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_ci_retention
                  ON preflight_runs(run_id, event_id, finished_at, status, trigger_source, attempts)""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_agent_retention
                  ON agent_runs(root_run_id, event_id, run_id, idempotency_key, finished_at, status,
                                workspace_status, retryable, attempts)""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_agent_copies
                  ON agent_runs(finished_at, run_id) WHERE events IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_ci_output
                  ON preflight_runs(finished_at, run_id) WHERE output != ''""")
    # 仅待补发的终态保留固定回写位置。归档不含输出、步骤、错误正文或平台令牌。
    db.execute("""CREATE TABLE IF NOT EXISTS preflight_receipts (
        idempotency_key TEXT PRIMARY KEY, run_id TEXT NOT NULL, repository_id TEXT NOT NULL,
        number INTEGER NOT NULL, head_sha TEXT NOT NULL, source_generation INTEGER NOT NULL,
        status TEXT NOT NULL, failed_step TEXT, exit_code INTEGER, config_revision TEXT NOT NULL,
        started_at REAL NOT NULL, finished_at REAL NOT NULL, status_published INTEGER NOT NULL,
        remote_status_target TEXT, attempts INTEGER NOT NULL DEFAULT 1
    )""")
    # 临时检出的归属判断不应依赖尚未过期的运行详情。
    db.execute("""CREATE TABLE IF NOT EXISTS preflight_checkout_history (
        repository_id TEXT NOT NULL, head_sha TEXT NOT NULL, finished_at REAL NOT NULL,
        PRIMARY KEY(repository_id, head_sha)
    )""")


# 诊断、日志投递和远端卷的清理都依赖原始运行。远端删除仍由已有投递任务负责。
_CI_BUSY = """
    EXISTS (SELECT 1 FROM preflight_diagnoses WHERE preflight_run_id=p.run_id AND status IN ('queued','running'))
    OR EXISTS (SELECT 1 FROM preflight_log_deliveries WHERE run_id=p.run_id AND status IN ('queued','running'))
    OR EXISTS (SELECT 1 FROM preflight_log_uploads WHERE run_id=p.run_id AND status='uploading')
"""

_CI = f"""
    SELECT p.run_id AS key, p.finished_at AS ended, 1 AS size,
           p.event_id IS NOT NULL AS linked,
           (p.finished_at IS NULL OR p.status NOT IN ('success','failure','cancelled','timed_out','superseded','error')
            OR (p.status='error' AND p.trigger_source='event' AND p.attempts < :attempts)
            OR EXISTS (SELECT 1 FROM event_inbox WHERE event_id=p.event_id)
            OR EXISTS (SELECT 1 FROM event_preflight_links WHERE run_id=p.run_id)
            OR EXISTS (SELECT 1 FROM preflight_disk_waits WHERE run_id=p.run_id)
            OR EXISTS (SELECT 1 FROM preflight_log_artifacts WHERE run_id=p.run_id)
            OR {_CI_BUSY}) AS protected
    FROM preflight_runs AS p INDEXED BY idx_ci_retention
    WHERE {{scope}}
"""

# 子任务可能没有事件 ID。整树检查原始事件、实际调度关系、诊断关联和工作区归属。
_AGENT = """
    SELECT a.root_run_id AS key, MAX(a.finished_at) AS ended, COUNT(*) AS size,
           MAX(a.event_id IS NOT NULL) AS linked,
           MAX(a.finished_at IS NULL OR a.status NOT IN ('completed','failed','timed_out','cancelled')
               OR COALESCE(a.workspace_status IN ('active','retained'),0)
               OR (a.status IN ('failed','timed_out') AND a.retryable AND a.attempts < :attempts)
               OR (a.status='cancelled' AND EXISTS (
                   SELECT 1 FROM agent_runs r WHERE r.run_id=a.run_id AND r.cancel_source='service_shutdown'))
               OR EXISTS (SELECT 1 FROM event_inbox WHERE event_id=a.event_id)
               OR EXISTS (SELECT 1 FROM event_agent_dispatches WHERE idempotency_key=a.idempotency_key)
               OR a.run_id IN (SELECT agent_run_id FROM preflight_diagnoses WHERE agent_run_id IS NOT NULL
                               UNION ALL SELECT agent_run_id FROM preflight_diagnosis_history WHERE agent_run_id IS NOT NULL)
           ) AS protected
    FROM agent_runs AS a INDEXED BY idx_agent_retention
    WHERE {scope} GROUP BY a.root_run_id
"""


def _delete_ci(db: sqlite3.Connection, key: str, max_attempts: int) -> None:
    """回收详情，保留已验证的门禁结果及工作区回收所需的提交依据。"""

    # 只保留当前键已耗尽的异常。被手动重开替换的历史键不再参与调度。
    db.execute("""
        INSERT OR REPLACE INTO preflight_receipts (
            idempotency_key, run_id, repository_id, number, head_sha, source_generation, status,
            failed_step, exit_code, config_revision, started_at, finished_at, status_published,
            remote_status_target, github_terminal_key, attempts
        )
        SELECT idempotency_key, run_id, repository_id, number, head_sha, source_generation, status,
               failed_step, exit_code, config_revision, started_at, finished_at, status_published,
               CASE WHEN status!='error' AND status_published=0 THEN remote_status_target END,
               CASE WHEN status!='error' THEN github_terminal_key END, attempts
        FROM preflight_runs WHERE run_id=? AND trigger_source='event' AND number IS NOT NULL
             AND instr(idempotency_key, ':replaced:')=0
             AND (status IN ('success','failure','timed_out')
                  OR (status='error' AND attempts>=? AND instr(idempotency_key, ':exhausted:')=0))
    """, (key, max_attempts))
    db.execute("""
        INSERT INTO preflight_checkout_history
        SELECT repository_id, head_sha, finished_at FROM preflight_runs
        WHERE run_id=? AND status IN ('success','failure','error','timed_out','cancelled','superseded')
        ON CONFLICT(repository_id,head_sha) DO UPDATE SET finished_at=MIN(finished_at,excluded.finished_at)
    """, (key,))
    db.execute("DELETE FROM preflight_runs WHERE run_id=?", (key,))


def _prune(db: sqlite3.Connection, *, ci: bool, cutoff: float, limit: int, attempts: int) -> int:
    """事务外规划，事务内复核整棵树和所有引用。每批限制级联写入量。"""

    query, column, batch = (_CI, "p.run_id", 5) if ci else (_AGENT, "a.root_run_id", 20)
    params = {"attempts": attempts}
    rows = db.execute(query.format(scope="1") + " ORDER BY ended, key", params).fetchall()
    remaining = sum(row["size"] for row in rows if not row["linked"])
    candidates = []
    for row in rows:
        if row["protected"]:
            continue
        if not row["linked"]:
            if row["ended"] > cutoff and remaining <= limit:
                continue
            remaining -= row["size"]
        candidates.append(row)

    check = query.format(scope=f"{column}=:key")
    removed = 0
    for start in range(0, len(candidates), batch):
        with db:
            db.execute("BEGIN IMMEDIATE")
            for row in candidates[start:start + batch]:
                key = row["key"]
                current = db.execute(check, {**params, "key": key}).fetchone()
                if current is None or tuple(current) != tuple(row):
                    continue
                if ci:
                    _delete_ci(db, key, attempts)
                else:
                    db.execute("DELETE FROM agent_runs WHERE root_run_id=?", (key,))
                removed += row["size"]
    return removed


def prune_run_history(
    db: sqlite3.Connection, *, ci_cutoff: float, ci_limit: int,
    agent_cutoff: float, agent_limit: int, max_attempts: int,
) -> tuple[int, int]:
    """先处理 CI，仍被保留的诊断记录继续保护对应的 Agent 树。"""

    if min(ci_limit, agent_limit, max_attempts) < 1:
        raise ValueError("运行保留上限与最大尝试次数必须为正数")
    ci = _prune(db, ci=True, cutoff=ci_cutoff, limit=ci_limit, attempts=max_attempts)
    agents = _prune(db, ci=False, cutoff=agent_cutoff, limit=agent_limit, attempts=max_attempts)
    if ci:
        # 原始事件可能早已过期。最后一次失败诊断随 CI 回收后不再保留它的专用上下文。
        with db:
            db.execute("""
                UPDATE event_receipts SET keep_context=0, payload=CASE WHEN replay THEN payload END
                WHERE keep_context=1 AND NOT (event_type='change_request.approvals_changed'
                    AND json_extract(payload,'$.source_event_id') IS NOT NULL)
                AND NOT EXISTS (SELECT 1 FROM preflight_runs p WHERE p.event_id=event_receipts.event_id
                                AND p.status IN ('failure','timed_out','error'))
            """)
    return ci, agents


def trim_expired_copies(db: sqlite3.Connection, cutoff: float, *, ci: bool) -> int:
    """每批单独提交，持续处理到本次没有过期副本，不限制每天的总条数。"""

    if ci:
        table, clear = "preflight_runs", "output=''"
        where = f"""p.output != '' AND p.status IN ('success','failure','error','timed_out','cancelled','superseded')
                     AND NOT ({_CI_BUSY})"""
    else:
        table, clear = "agent_runs", "events=NULL"
        where = "p.events IS NOT NULL AND p.status IN ('completed','failed','cancelled','timed_out')"
    total = 0
    while True:
        with db:
            count = db.execute(f"""
                UPDATE {table} SET {clear} WHERE run_id IN (
                    SELECT p.run_id FROM {table} p WHERE p.finished_at < ? AND {where} LIMIT 25
                )
            """, (cutoff,)).rowcount
        total += count
        if count < 25:
            return total


def prune_logs(db: sqlite3.Connection, cutoff: float) -> int:
    """只在短写事务中删除过期分块，不在持有写锁时遍历整张日志表。"""

    total = 0
    for logs, runs, busy in (
        ("run_logs", "agent_runs", "p.status IN ('running','queued','preparing')"),
        ("preflight_logs", "preflight_runs", f"p.status IN ('running','waiting_for_space') OR {_CI_BUSY}"),
    ):
        after = 0
        while True:
            rows = db.execute(f"""
                SELECT id FROM {logs} WHERE id > ? AND created_at < ? ORDER BY id LIMIT 4096
            """, (after, cutoff)).fetchall()
            if not rows:
                break
            with db:
                # 复核投递和活动状态。仅按命中的 ID 删除，避免稀疏旧日志扩大写锁范围。
                total += db.execute(f"""
                    DELETE FROM {logs} WHERE id IN (SELECT value FROM json_each(?)) AND created_at < ?
                    AND run_id NOT IN (SELECT p.run_id FROM {runs} p WHERE {busy})
                """, (json.dumps([row[0] for row in rows]), cutoff)).rowcount
            after = rows[-1][0]
            if len(rows) < 4096:
                break
    return total
