"""事件历史清理。只回收终态事件正文，不回收运行审计、扫描基线和幂等凭据。"""

from __future__ import annotations

import sqlite3

from .models import ChangeEvent, ChangeRequestSnapshot


# 首次升级可能清理上万条记录，限制每次持有写锁的工作量。
_BATCH_SIZE = 100


def latest_detected_row(db: sqlite3.Connection, snapshot: ChangeRequestSnapshot) -> sqlite3.Row | None:
    """在当前源版本的真实扫描事件与已保存的单条重放候选之间按原规则选最新。"""

    return db.execute(
        """
        WITH sources AS (
            SELECT event_id, event_type, payload, created_at, rowid AS position
            FROM event_inbox WHERE repository_id = :repo AND number = :number
            UNION ALL
            SELECT event_id, event_type, payload, created_at, position
            FROM event_receipts WHERE repository_id = :repo AND number = :number AND replay=1
        )
        SELECT event_id, payload FROM sources
        WHERE json_extract(payload, '$.provider') = :provider
          AND COALESCE(json_extract(payload, '$.origin'), 'scanner') = 'scanner'
          AND COALESCE(json_extract(payload, '$.source_generation'), 1) = COALESCE((
              SELECT generation FROM change_request_source_generations
              WHERE repository_id = :repo AND number = :number
          ), 1)
          AND COALESCE(json_extract(payload, '$.current.head_sha'), json_extract(payload, '$.new.head_sha')) = :head
          AND COALESCE(json_extract(payload, '$.current.state'), json_extract(payload, '$.new.state')) = :state
          AND COALESCE(json_extract(payload, '$.current.target_head_sha'), json_extract(payload, '$.new.target_head_sha'), '') = :target
        ORDER BY julianday(json_extract(payload, '$.occurred_at')) DESC, created_at DESC,
                 CASE WHEN event_type = 'change_request.updated' THEN 1 ELSE 0 END, position DESC
        LIMIT 1
        """,
        {"repo": snapshot.repository_id, "number": snapshot.number, "provider": snapshot.provider,
         "head": snapshot.head_sha, "state": snapshot.state, "target": snapshot.target_head_sha},
    ).fetchone()


def _terminal(row: sqlite3.Row, max_attempts: int) -> bool:
    """未知状态与仍可重试的失败一律保留。"""

    return row["status"] in ("completed", "unmatched", "cancelled") or (
        row["status"] == "failed" and (not row["retryable"] or row["attempts"] >= max_attempts)
    )


def _protected(db: sqlite3.Connection, max_attempts: int) -> set[str]:
    """保护正在使用的原始事件、复用同一次 CI 的事件和完整的活动手动批次。"""

    protected = {row[0] for row in db.execute("""
        WITH active_ci AS (
            SELECT run_id FROM preflight_runs WHERE status IN ('running','queued','preparing','waiting_for_space')
            UNION SELECT preflight_run_id FROM preflight_diagnoses WHERE status IN ('queued','running')
            UNION SELECT run_id FROM preflight_log_deliveries WHERE status IN ('queued','running')
        ), active_agents AS (
            SELECT event_id, root_run_id FROM agent_runs WHERE status IN ('queued','preparing','running')
        ), active_roots AS (
            SELECT event_id, idempotency_key FROM agent_runs
            WHERE run_id IN (SELECT root_run_id FROM active_agents)
        )
        SELECT event_id FROM preflight_runs WHERE run_id IN (SELECT run_id FROM active_ci)
        UNION ALL SELECT event_id FROM event_preflight_links WHERE run_id IN (SELECT run_id FROM active_ci)
        UNION ALL SELECT event_id FROM active_agents
        UNION ALL SELECT event_id FROM active_roots
        UNION ALL SELECT dispatch.event_id FROM active_roots AS root
            JOIN event_agent_dispatches AS dispatch ON dispatch.idempotency_key = root.idempotency_key
    """) if row[0]}
    # 只读手动事件的部分索引，避免扫描全部平台事件的 JSON。
    members = db.execute("""
        SELECT event_id, status, attempts, retryable, json_extract(payload, '$.batch_id') AS batch_id
        FROM event_inbox INDEXED BY idx_event_inbox_manual_batch
        WHERE json_extract(payload, '$.origin') = 'manual'
    """).fetchall()
    active = {row["batch_id"] for row in members if row["batch_id"] and (
        row["event_id"] in protected or not _terminal(row, max_attempts)
    )}
    protected.update(row["event_id"] for row in members if row["batch_id"] in active)
    return protected


def _retire(db: sqlite3.Connection, row: sqlite3.Row, replay: bool) -> None:
    """先固化历史运行归属和必要的精简上下文，再回收事件及其调度关联。"""

    event_id = row["event_id"]
    db.execute("""
        UPDATE agent_runs SET repository_id=COALESCE(repository_id, :repository_id),
            change_request_number=COALESCE(change_request_number, :number),
            change_request_title=COALESCE(change_request_title,
                json_extract(:payload, '$.current.title'), json_extract(:payload, '$.new.title')),
            change_request_url=COALESCE(change_request_url,
                json_extract(:payload, '$.current.web_url'), json_extract(:payload, '$.new.web_url'))
        WHERE event_id=:event_id AND (repository_id IS NULL OR change_request_number IS NULL
            OR change_request_title IS NULL OR change_request_url IS NULL)
    """, dict(row))
    if replay:
        # 每个变更请求只保存一份最新扫描候选。旧候选仍用于失败诊断时保留精简副本。
        db.execute("""
            UPDATE event_receipts SET replay=0, payload=CASE WHEN keep_context THEN payload END
            WHERE repository_id=? AND number=? AND replay=1
        """, (row["repository_id"], row["number"]))
    # 仅重放和诊断所需的事件保留精简正文，其余历史不必反序列化。
    payload = None
    if replay or row["keep_context"]:
        payload = ChangeEvent.model_validate_json(row["payload"]).compact_payload()
    db.execute("""
        INSERT INTO event_receipts
            (event_id, repository_id, number, event_type, created_at, position, replay, keep_context, payload)
        SELECT event_id, repository_id, number, event_type, created_at, rowid, :replay, :keep, :payload
        FROM event_inbox WHERE event_id=:id
    """, {"replay": replay, "keep": row["keep_context"], "payload": payload, "id": event_id})
    db.execute("DELETE FROM event_inbox WHERE event_id=?", (event_id,))


def prune_event_history(
    db: sqlite3.Connection, *, older_than: float, unmatched_older_than: float,
    max_events: int, max_attempts: int,
) -> int:
    """先处理到期记录，剩余记录超限时再从最旧的可清理事件开始。"""

    if max_events < 1 or max_attempts < 1:
        raise ValueError("事件保留上限和最大尝试次数必须为正数")
    rows = db.execute("""
        SELECT event_id, updated_at, status, attempts, retryable, repository_id, number
        FROM event_inbox INDEXED BY idx_event_retention
        ORDER BY updated_at, created_at, event_id
    """).fetchall()
    if len(rows) <= max_events and (not rows or rows[0]["updated_at"] > max(older_than, unmatched_older_than)):
        return 0
    protected = _protected(db, max_attempts)
    expired: list[sqlite3.Row] = []
    others: list[sqlite3.Row] = []
    for row in rows:
        if row["event_id"] in protected or not _terminal(row, max_attempts):
            continue
        cutoff = unmatched_older_than if row["status"] == "unmatched" else older_than
        if row["updated_at"] <= cutoff:
            expired.append(row)
        else:
            others.append(row)

    # 在写事务外找出每个受影响 MR 的重放入口，每个 MR 只查一次。
    latest: dict[tuple[str, int], str | None] = {}
    removed = 0
    for due, candidates in (
        (True, expired),
        (False, others[:max(0, len(rows) - len(expired) - max_events)]),
    ):
        for start in range(0, len(candidates), _BATCH_SIZE):
            batch = candidates[start:start + _BATCH_SIZE]
            for row in batch:
                key = row["repository_id"], row["number"]
                if key in latest:
                    continue
                snapshot = db.execute(
                    "SELECT payload FROM snapshots WHERE snapshot_key=?", (f"{key[0]}:{key[1]}",),
                ).fetchone()
                source = latest_detected_row(db, ChangeRequestSnapshot.model_validate_json(snapshot[0])) if snapshot else None
                latest[key] = source["event_id"] if source else None

            # 每批重新检查运行保护和数量，避免并发重试、调度或另一轮清理造成误删。
            with db:
                db.execute("BEGIN IMMEDIATE")
                quota = len(batch) if due else db.execute("SELECT COUNT(*) FROM event_inbox").fetchone()[0] - max_events
                if quota <= 0:
                    return removed
                protected = _protected(db, max_attempts)
                for row in batch:
                    if row["event_id"] in protected:
                        continue
                    # 手动审批可能被再次重放，失败的 CI 也可能收到重新诊断请求。
                    current = db.execute("""
                        SELECT e.*, ((e.event_type='change_request.approvals_changed'
                            AND json_extract(e.payload,'$.source_event_id') IS NOT NULL)
                            OR EXISTS (SELECT 1 FROM preflight_runs p WHERE p.event_id=e.event_id
                                       AND p.status IN ('failure','timed_out','error'))) AS keep_context
                        FROM event_inbox e WHERE event_id=? AND status=? AND updated_at=?
                          AND repository_id=? AND number=?
                    """, (row["event_id"], row["status"], row["updated_at"], row["repository_id"], row["number"])).fetchone()
                    if not current or not _terminal(current, max_attempts):
                        continue
                    _retire(db, current, latest[(row["repository_id"], row["number"])] == row["event_id"])
                    removed += 1
                    quota -= 1
                    if not quota:
                        break
    return removed
