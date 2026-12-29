"""系统内部使用的统一数据模型。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


ChangeRequestState = Literal["opened", "closed", "merged"]


class ChangeRequestSnapshot(BaseModel):
    """GitHub PR 与 GitLab MR 的统一快照。"""

    provider: str
    repository_id: str
    number: int
    title: str
    state: ChangeRequestState
    draft: bool = False
    source_branch: str
    target_branch: str
    head_sha: str
    source_project: str = ""
    target_head_sha: str = ""
    labels: tuple[str, ...] = ()
    approvals: int = 0
    pipeline_status: str = "unknown"
    merge_status: str = "unknown"
    created_at: datetime | None = None
    updated_at: datetime
    web_url: str
    raw: dict[str, Any] = Field(default_factory=dict)

    @property
    def key(self) -> str:
        """返回适合持久化的稳定快照键。"""

        return f"{self.repository_id}:{self.number}"

    def normalized_payload(self) -> dict[str, Any]:
        """返回排除平台易变原始字段后的可比较数据。"""

        return self.model_dump(mode="json", exclude={"raw"})


class ChangeRequestActivity(BaseModel):
    """Provider 活动流中的一条稳定 MR/PR 动作。"""

    id: str
    type: str
    occurred_at: datetime | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class ChangeRequestActivityBatch(BaseModel):
    """一次活动流增量读取结果及下一次使用的不透明游标。"""

    activities: tuple[ChangeRequestActivity, ...] = ()
    latest_activity: ChangeRequestActivity | None = None
    cursor: dict[str, Any] = Field(default_factory=dict)
    baseline: bool = False
    observed_head_sha: str | None = None
    observed_state: str | None = None


class ChangeEvent(BaseModel):
    """由快照差异或 Provider 活动生成的语义事件。"""

    id: str
    type: str
    provider: str
    repository_id: str
    number: int
    old: ChangeRequestSnapshot | None
    new: ChangeRequestSnapshot
    current: ChangeRequestSnapshot | None = None
    batch_id: str = ""
    changed_fields: tuple[str, ...] = ()
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    origin: Literal["scanner", "manual"] = "scanner"
    source_activity_id: str | None = None
    source_activity_type: str | None = None
    source_occurred_at: datetime | None = None
    source_event_id: str | None = None
    source_event_occurred_at: datetime | None = None
    # 仅强制重跑入口写入原 CI 编号，普通事件重放不继承本次请求。
    preflight_rerun_of: str | None = None
    deduplication_occurred_at: datetime | None = None
    # 精简事件移除平台响应后仍须区分同仓库、不同 Fork 和来源不明的分支。
    deduplication_project: tuple[str, ...] = ()
    source_generation: int = Field(default=1, ge=1)

    @property
    def source_project_key(self) -> tuple[str, ...]:
        """源分支按项目隔离，无法确认来源时仅在同一 MR / PR 内去重。"""

        if self.deduplication_project:
            return self.deduplication_project
        snapshot = self.current_snapshot
        source_id = target_id = None
        project = snapshot.source_project.strip()
        target = ""
        pull = snapshot.raw.get("pull_request")
        merge = snapshot.raw.get("merge_request")
        if isinstance(pull, dict):
            # GitHub 删除 Fork 后 head.repo 可能为 null，不能仅凭 source_project 为空判定同仓库。
            def repo(side: str) -> dict[str, Any]:
                """从对应引用提取可用的仓库信息。"""

                ref = pull.get(side)
                value = ref.get("repo") if isinstance(ref, dict) else None
                return value if isinstance(value, dict) else {}

            head, base = repo("head"), repo("base")
            source_id, target_id = head.get("id"), base.get("id")
            name = head.get("full_name")
            if isinstance(name, str) and name.strip():
                project = name.strip()
            project = project.casefold()
            target = str(base.get("full_name") or "").strip().casefold()
        elif isinstance(merge, dict):
            # GitLab 的项目路径查询可能失败，MR 自带的数字 ID 不受路径和权限变化影响。
            source_id, target_id = merge.get("source_project_id"), merge.get("target_project_id")

        # 同仓库由外层仓库键确定。只有项目 ID 或完整路径可作为跨请求的来源证据。
        if str(source_id).isdecimal() and str(source_id) != "0":
            return ("local",) if str(source_id) == str(target_id) else ("id", str(source_id))
        if project:
            return ("local",) if project == target else ("path", project)
        return ("request", str(snapshot.number))

    def compact_payload(self) -> str:
        """目标分支事件入队及历史归档时，在去掉原始响应前固化当前源项目身份。"""

        compact = self.model_copy(update={"deduplication_project": self.source_project_key})
        return compact.model_dump_json(exclude={name: {"raw"} for name in ("old", "new", "current")})

    @property
    def deduplication_time(self) -> datetime:
        """手动重放按原始时间去重，兼容旧载荷；扫描仍按事件产生时间。"""

        if self.origin == "manual":
            return (
                self.deduplication_occurred_at
                or self.source_event_occurred_at
                or self.source_occurred_at
                or self.occurred_at
            )
        return self.occurred_at

    @property
    def resource_key(self) -> str:
        """返回变更请求级资源键。"""

        return f"{self.provider}:{self.repository_id}:{self.number}"

    @property
    def current_snapshot(self) -> ChangeRequestSnapshot:
        """返回扫描结束时的当前快照，兼容旧事件数据。"""

        return self.current or self.new


class AgentResult(BaseModel):
    """Codex CLI 或内嵌模型单次运行的结构化结果。"""

    run_id: str
    root_run_id: str
    parent_run_id: str | None = None
    agent_name: str
    status: Literal["completed", "failed", "timed_out", "cancelled"]
    final_message: str = ""
    thread_id: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    events: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None

    # 默认沿用历史重试行为，只有显式分类的确定性错误才停止自动调度。
    error_code: str | None = None
    retryable: bool = True


class CommitStatusTarget(BaseModel):
    """一次 CI 固定的状态写回位置，不随并发创建的流水线切换。"""

    project: str = Field(min_length=1)
    sha: str = Field(min_length=1)
    ref: str | None = None
    pipeline_id: int | None = Field(default=None, gt=0)
    # GitHub 每次写入都创建新记录，取消时只允许收尾本次实际发布的等待状态。
    github_status_id: int | None = Field(default=None, gt=0)


class PreflightResult(BaseModel):
    """一次确定性 CI 前置检查的最终结果。"""

    run_id: str
    repository_id: str
    number: int | None = None
    head_sha: str
    source_generation: int = Field(default=1, ge=1)
    status: Literal[
        "running",
        "success",
        "failure",
        "timed_out",
        "error",
        "cancelled",
        "superseded",
        "waiting_for_space",
    ]
    failed_step: str | None = None
    exit_code: int | None = None
    output: str = ""
    error: str | None = None
    status_published: bool = False
    # 共享门禁下重试耗尽的基础设施异常，只发布当前 PR 的证据。
    github_report_only: bool = False
    remote_status_target: CommitStatusTarget | None = None
    reused: bool = False
    # 已过期的历史只复用门禁结论，不再发布日志或触发失败诊断。
    history_expired: bool = False
    disk_wait: dict[str, Any] | None = None


class LocalPreflightContext(BaseModel):
    """后台已完成的本地门禁摘要，不包含日志或诊断工具授权。"""

    repository_id: str
    number: int
    head_sha: str
    status: Literal["passed", "skipped"]
    reason: str
    run_id: str | None = None
    reused: bool = False

    @model_validator(mode="after")
    def validate_gate_evidence(self) -> "LocalPreflightContext":
        """通过必须绑定实际运行，跳过不能携带成功或复用证据。"""

        if self.status == "passed" and not self.run_id:
            raise ValueError("本地 CI 已通过状态必须包含运行 ID")
        if self.status == "skipped" and (self.run_id is not None or self.reused):
            raise ValueError("本地 CI 已跳过状态不能包含运行 ID 或复用标记")
        return self


class ScheduledRunContext(BaseModel):
    """一次定时周期传递给根 Agent 与 sub-agent 的可信上下文。"""

    rule_name: str
    occurrence_id: str
    scheduled_at: datetime
    created_at: datetime
    repository_id: str
    branch: str = ""
    head_sha: str = ""


class InvocationContext(BaseModel):
    """传递给 sub-agent MCP Server 的最小调用上下文。"""

    config_path: str
    current_agent: str
    run_id: str
    root_run_id: str
    depth: int = 0
    call_chain: tuple[str, ...] = ()
    inherit_workspace: bool = False
    active_workspace: str = ""
    # 本轮服务端按角色模板与实际模式固定工具可见性；旧上下文保持原有能力。
    allow_ci_wait: bool = True
    # 仅审核默认也不等待，但仍会查询。单独固定是否省略本轮的远端取证。
    ignore_review_remote_ci: bool = False
    # 只读差异工具绑定启动时已解析的目标提交，调用方不能通过工具参数改写。
    review_target_sha: str | None = None
    # 只有显式指定了必要 Skill 或文档目录，才可能因其配置错误提前结束。
    review_has_requirements: bool = False
    # 服务端绑定的 CI 运行，仅允许诊断工具读取该次日志及其提交。
    preflight_run_id: str | None = None
    # 自动摘要省略的原始行范围（从 1 开始，含两端），由服务端决定是否强制检索。
    ci_log_gap: tuple[int, int] | None = None
    # 普通审核仅继承后台门禁摘要，不因此获得 CI 诊断权限。
    local_preflight: LocalPreflightContext | None = None
    event: ChangeEvent | None = None
    schedule: ScheduledRunContext | None = None

    @model_validator(mode="after")
    def validate_trigger_context(self) -> "InvocationContext":
        """一次调用必须且只能携带一种根触发来源。"""

        if (self.event is None) == (self.schedule is None):
            raise ValueError("调用上下文必须且只能包含事件或定时触发来源")
        # 忽略优先于自动合并模式的等待权限，CLI、内嵌模型和 MCP 共用这一结果。
        if self.ignore_review_remote_ci:
            self.allow_ci_wait = False
        return self


def stable_hash(*parts: Any) -> str:
    """对可序列化内容计算稳定 SHA-256。"""

    encoded = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
