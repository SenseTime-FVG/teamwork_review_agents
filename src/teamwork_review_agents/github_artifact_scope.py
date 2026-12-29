"""GitHub 日志分卷的项目身份和旧版登记兼容。"""

from __future__ import annotations

import sqlite3

import yaml

from .config import RepositoryConfig
from .models import stable_hash
from .project_access import project_path_key


def artifact_name(run_id: str, attempt: int, part: int) -> str:
    """上传、迁移及清理使用同一卷名，卷号放在侧栏可见的开头。"""

    return f"CI 第{part}卷 - {stable_hash(run_id, attempt)[:12]}"


def artifact_scope(base_url: str, project: str, number: int, name: str, head: str) -> str:
    """与仓库迁移使用相同的实例和项目比较方式，其他归属字段保持原值。"""

    return stable_hash(base_url.rstrip("/"), project_path_key("github", project), number, name, head)


def upgrade_artifact_scopes(db: sqlite3.Connection, repo_id: str, base_url: str, project: str) -> None:
    """在同项目换址事务内，用切换前的确切路径核验每一卷，再更新旧版指纹。"""

    if base_url.rstrip("/") == base_url and project_path_key("github", project) == project:
        return
    rows = db.execute(
        """SELECT a.run_id, a.ci_attempt, a.part, a.upload_scope, r.number, r.head_sha
           FROM preflight_log_artifacts a JOIN preflight_runs r USING (run_id)
           WHERE r.repository_id=? AND r.number IS NOT NULL AND a.upload_scope!=''""", (repo_id,),
    ).fetchall()
    for run_id, attempt, part, old, number, head in rows:
        name = artifact_name(run_id, attempt, part)
        current = artifact_scope(base_url, project, number, name, head)
        if old != current and old == stable_hash(base_url, project, number, name, head):
            db.execute(
                """UPDATE preflight_log_artifacts SET upload_scope=?
                   WHERE run_id=? AND ci_attempt=? AND part=? AND upload_scope=?""",
                (current, run_id, attempt, part, old),
            )


def legacy_target(content: str, repository: RepositoryConfig, base_url: str) -> tuple[str, str] | None:
    """升级前已改名时，只读取本次 CI 的脱敏历史配置，不还原凭据或尝试猜测原大小写。"""

    try:
        document = yaml.safe_load(content)
        raw = next(item for item in document["repositories"] if item["id"] == repository.id)
        provider = document["providers"][raw["provider"]]
        previous = RepositoryConfig.model_validate({key: raw[key] for key in ("id", "provider", "project", "workspace")})
        original = provider["base_url"]
        if (provider["kind"] == "github" and isinstance(original, str)
                and original.rstrip("/") == base_url.rstrip("/")
                and project_path_key("github", previous.project) == project_path_key("github", repository.project)):
            return original, previous.project
    except (yaml.YAMLError, KeyError, TypeError, ValueError, StopIteration):
        # 无法确定原始目标时继续保护旧卷。
        pass
    return None
