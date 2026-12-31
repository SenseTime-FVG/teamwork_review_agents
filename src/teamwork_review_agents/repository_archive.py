"""按旧项目范围归档业务记录，避免新实例复用旧的编号、幂等键和待投递操作。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from .config import RepositoryConfig


def archive_repository(db: sqlite3.Connection, repo: RepositoryConfig, path: Path) -> None:
    """先提交独立的本地归档，再从调用方事务移出原记录。主库回滚时由恢复日志清理副本。"""

    prefix = f"{repo.provider}:{repo.id}:"
    args = {"id": repo.id, "scan": f"repository_scan:{repo.id}", "prefix": prefix}
    # 旧版子运行可能只有事件、根运行或资源键，先固定整棵树及所有关联键。
    db.execute("""CREATE TEMP TABLE old_events AS
        SELECT event_id FROM event_inbox WHERE repository_id=:id UNION
        SELECT event_id FROM event_receipts WHERE repository_id=:id""", args)
    db.execute("CREATE UNIQUE INDEX old_event_ids ON old_events(event_id)")
    db.execute("""CREATE TEMP TABLE old_ci AS
        SELECT run_id FROM preflight_runs WHERE repository_id=:id""", args)
    db.execute("CREATE UNIQUE INDEX old_ci_ids ON old_ci(run_id)")
    db.execute("""CREATE TEMP TABLE old_agents AS
        SELECT run_id FROM agent_runs WHERE root_run_id IN (
            SELECT root_run_id FROM agent_runs WHERE repository_id=:id OR
                (repository_id IS NULL AND (event_id IN old_events
                  OR substr(resource_key,1,length(:prefix))=:prefix
                  OR run_id IN (SELECT agent_run_id FROM preflight_diagnoses WHERE preflight_run_id IN old_ci)
                  OR run_id IN (SELECT agent_run_id FROM preflight_diagnosis_history WHERE preflight_run_id IN old_ci)))
        )""", args)
    db.execute("CREATE UNIQUE INDEX old_agent_ids ON old_agents(run_id)")
    # 仅导出目标仓库的数据。子表先复制，最后由主表删除及外键级联统一完成隔离。
    scopes = {
        "snapshots": "json_extract(payload,'$.repository_id')=:id",
        "service_state": "state_key=:scan",
        "agent_runs": "run_id IN old_agents",
        "event_inbox": "repository_id=:id",
        "preflight_runs": "repository_id=:id",
        "preflight_warmup_versions": "repository_id=:id",
        "event_receipts": "repository_id=:id",
        "provider_activity_cursors": "repository_id=:id",
        "change_request_source_generations": "repository_id=:id",
        "managed_comments": "repository_id=:id",
        "preflight_receipts": "repository_id=:id",
        "preflight_checkout_history": "repository_id=:id",
        "preflight_failure_comments": "repository_id=:id",
    }
    children = {
        "event_rule_suppressions": "event_id IN old_events",
        "event_agent_dispatches": "event_id IN old_events",
        "event_preflight_links": "event_id IN old_events OR run_id IN old_ci",
        "run_logs": "run_id IN old_agents",
        "agent_run_waits": "run_id IN old_agents",
        "preflight_diagnoses": "preflight_run_id IN old_ci",
        "preflight_diagnosis_history": "preflight_run_id IN old_ci",
        **{name: "run_id IN old_ci" for name in (
            "preflight_step_runs", "preflight_logs", "preflight_log_deliveries", "preflight_log_uploads",
            "preflight_log_artifacts", "preflight_disk_waits",
        )},
    }
    # 分表流式写入，避免把大段 CI 日志、提示词和命令输出一次性载入内存。
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as archive, archive:
        archive.execute("CREATE TABLE source(repository_id TEXT, provider TEXT, project TEXT)")
        archive.execute("INSERT INTO source VALUES (?,?,?)", (repo.id, repo.provider, repo.project))
        for table, condition in {**scopes, **children}.items():
            query = db.execute(f"SELECT * FROM {table} WHERE {condition}", args)
            columns = ", ".join(f'"{field[0]}"' for field in query.description)
            archive.execute(f"CREATE TABLE {table} ({columns})")
            placeholders = ",".join("?" for _ in query.description)
            archive.executemany(f"INSERT INTO {table} VALUES ({placeholders})", query)
    for table, condition in scopes.items():
        db.execute(f"DELETE FROM {table} WHERE {condition}", args)
