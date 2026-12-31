"""YAML 配置加载与跨引用校验。"""

from __future__ import annotations

import copy
import os
import hashlib
import re
from collections.abc import Iterable
from fnmatch import fnmatchcase
from graphlib import CycleError, TopologicalSorter
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal
from urllib.parse import urlparse, urlsplit, urlunsplit

import yaml
from croniter import croniter
from pydantic import AliasChoices, AwareDatetime, BaseModel, Field, PositiveInt, field_validator, model_validator


CodexConfigPrimitive = str | int | float | bool
CodexConfigValue = CodexConfigPrimitive | list[CodexConfigPrimitive]
# 全部保留动态语义，空列表和 null 均表示禁止所有，非空列表只允许所选 ID。
SkillPolicy = Literal["all"] | list[str] | None

BUILTIN_CODEX_CLI_PROVIDER_ID = "codex-cli"
LEGACY_CODEX_OAUTH_PROVIDER_ID = "codex-oauth"
DEFAULT_CONTEXT_WINDOW_TOKENS = 272000

CODEX_STRUCTURED_CONFIG_KEYS = {
    "execution_mode",
    "model",
    "model_reasoning_effort",
    "model_verbosity",
    "personality",
    "web_search",
    "features.fast_mode",
    "service_tier",
}
CODEX_MANAGED_CONFIG_KEYS = {
    "approval_policy",
    "chatgpt_base_url",
    "hooks",
    "model_provider",
    "notify",
    "openai_base_url",
    "profile",
    "project_doc_max_bytes",
    "sandbox_mode",
    "sandbox_workspace_write",
    "shell_environment_policy",
    "features.network_proxy",
    "features.code_mode.direct_only_tool_namespaces",
}
CODEX_MANAGED_CONFIG_PREFIXES = (
    "agents.",
    "hooks.",
    "mcp_servers.",
    "skills.",
    "permissions.",
    "profiles.",
    "model_providers.",
    "otel.",
    "features.network_proxy.",
    "sandbox_workspace_write.",
    "shell_environment_policy.",
)

CODEX_SECURITY_CLI_OPTIONS = {
    "--ask-for-approval",
    "--cd",
    "--dangerously-bypass-approvals-and-sandbox",
    "--full-auto",
    "--permission-profile",
    "--profile",
    "--sandbox",
    "--yolo",
    "-C",
    "-a",
    "-p",
    "-s",
}
CODEX_SECURITY_CONFIG_KEYS = {
    "approval_policy",
    "default_permissions",
    "features.network_proxy",
    "profile",
    "sandbox_mode",
    "sandbox_workspace_write",
}
CODEX_SECURITY_CONFIG_PREFIXES = (
    "features.network_proxy.",
    "permissions.",
    "profiles.",
    "sandbox_workspace_write.",
)


class DatabaseConfig(BaseModel):
    """状态数据库配置。"""

    path: Path


class ScannerConfig(BaseModel):
    """轮询扫描配置。"""

    interval_seconds: PositiveInt = 300
    # 只限制同时扫描的仓库数量，CI 命令和 Agent 使用各自的调度额度。
    max_concurrent_repositories: PositiveInt = 2
    max_items_per_repository: PositiveInt = 100
    api_page_size: int = Field(default=50, ge=1, le=100)
    emit_initial_events: bool = False

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_pagination(cls, value: Any) -> Any:
        """兼容旧版 max_pages 与 page_size，并迁移为数量上限。"""

        if not isinstance(value, dict):
            return value
        data = dict(value)
        legacy_page_size = data.pop("page_size", None)
        legacy_max_pages = data.pop("max_pages", None)
        if "api_page_size" not in data and legacy_page_size is not None:
            data["api_page_size"] = legacy_page_size
        if (
            "max_items_per_repository" not in data
            and legacy_max_pages is not None
        ):
            page_size = legacy_page_size or data.get("api_page_size", 50)
            data["max_items_per_repository"] = int(legacy_max_pages) * int(page_size)
        return data


class CodexRuntimeConfig(BaseModel):
    """Teamwork 使用 Codex CLI 或内嵌模型客户端时的默认运行参数。"""

    execution_mode: Literal["cli", "model"] = "model"
    model: str | None = None
    model_reasoning_effort: str | None = None
    fast_mode: Literal["inherit", "standard", "fast"] = "inherit"
    model_verbosity: Literal["low", "medium", "high"] | None = None
    personality: Literal["none", "friendly", "pragmatic"] | None = None
    web_search: Literal["disabled", "cached", "live"] | None = None
    extra_config: dict[str, CodexConfigValue] = Field(default_factory=dict)

    @field_validator("extra_config")
    @classmethod
    def validate_extra_config(
        cls,
        value: dict[str, CodexConfigValue],
    ) -> dict[str, CodexConfigValue]:
        """禁止高级项绕过结构化字段和应用托管的安全边界。"""

        invalid_format = sorted(
            key
            for key in value
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", key) is None
        )
        if invalid_format:
            raise ValueError(
                f"Codex 高级配置键格式无效：{invalid_format}"
            )
        protected = sorted(
            key
            for key in value
            if key in CODEX_STRUCTURED_CONFIG_KEYS
            or key in CODEX_MANAGED_CONFIG_KEYS
            or key.startswith(CODEX_MANAGED_CONFIG_PREFIXES)
        )
        if protected:
            raise ValueError(
                "Codex 高级配置不能覆盖结构化字段或应用托管配置："
                f"{protected}"
            )
        return value


class ManagedSandboxConfig(BaseModel):
    """Teamwork 托管的跨平台外层沙盒配置。"""

    enabled: bool = True
    fail_closed: bool = True
    python_binary: Path | None = None
    curl_binary: Path | None = None
    curl_auto_prepare: bool = True

    @field_validator("python_binary", "curl_binary", mode="before")
    @classmethod
    def normalize_binary_path(cls, value: Any) -> Any:
        """空路径表示自动发现，不能将空字符串解析为当前目录。"""

        return None if isinstance(value, str) and not value.strip() else value


class ModelSelectionConfig(BaseModel):
    """由 Provider 与模型 ID 共同组成的模型身份。"""

    provider: str = BUILTIN_CODEX_CLI_PROVIDER_ID
    model: str | None = None
    reasoning_effort: str | None = None
    # 留空继承当前节点的 Provider，不固化解析后的默认值。
    context_window_tokens: int | None = Field(default=None, ge=2048, strict=True)


class TemporaryModelConfig(ModelSelectionConfig):
    """临时首选项始终保存绝对时间，重启和重新加载不会延长有效期。"""

    expires_at: AwareDatetime


class ModelProviderConfig(BaseModel):
    """一个可供 Agent 选择的模型执行后端。"""

    display_name: str = Field(min_length=1)
    driver: Literal[
        "codex_cli",
        "openai_responses",
        "openai_chat_completions",
        "anthropic_messages",
        "gemini_generate_content",
    ]
    enabled: bool = True
    base_url: str | None = None
    default_model: str | None = None
    models: list[str] = Field(default_factory=list)
    request_timeout_seconds: PositiveInt = 120
    max_concurrency: PositiveInt | None = None
    model_reasoning_effort: str | None = None
    model_verbosity: Literal["low", "medium", "high"] | None = None
    personality: Literal["none", "friendly", "pragmatic"] | None = None

    # 未配置时统一采用项目默认窗口，不能由本机模型缓存隐式覆盖。
    context_window_tokens: int | None = Field(default=None, ge=2048, strict=True)

    @field_validator("base_url")
    @classmethod
    def normalize_base_url(cls, value: str | None) -> str | None:
        """规范化外部模型服务根地址。"""

        if value is None or not value.strip():
            return None
        text = value.strip().rstrip("/")
        parsed = urlsplit(text)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("模型 Provider Base URL 必须是 HTTP(S) 绝对地址")
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))

    @field_validator("models")
    @classmethod
    def normalize_models(cls, value: list[str]) -> list[str]:
        """去除空模型与重复模型，同时保留配置顺序。"""

        result: list[str] = []
        seen: set[str] = set()
        for raw_model in value:
            model = raw_model.strip()
            if model and model not in seen:
                seen.add(model)
                result.append(model)
        return result

    @model_validator(mode="after")
    def validate_driver_fields(self) -> "ModelProviderConfig":
        """外部 API 驱动必须配置服务地址和可用默认模型。"""

        if self.driver != "codex_cli":
            if self.base_url is None:
                raise ValueError("外部模型 Provider 必须配置 Base URL")
            if self.default_model is None and not self.models:
                raise ValueError("外部模型 Provider 必须配置默认模型或模型目录")
        return self


class ContextCompactionConfig(BaseModel):
    """自建模型循环的上下文预算；不修改完整 Codex CLI 的压缩设置。"""

    enabled: bool = True
    reserved_output_tokens: int = Field(default=4096, ge=256)
    # 比例按完整模型窗口计算，运行时仍保留输出空间的安全保护。
    trigger_ratio: float = Field(default=0.90, gt=0, lt=1)
    target_ratio: float = Field(default=0.5, gt=0, lt=1)
    keep_recent_rounds: int = Field(default=2, ge=0, le=16)
    # 旧字段名误用了 token 和 max；兼容读取，但统一输出明确的软目标名称。
    summary_target_bytes: int = Field(
        default=2048, ge=128,
        validation_alias=AliasChoices("summary_target_bytes", "max_summary_tokens"),
    )
    # 仅决定返回正文还是完整文件引用；旧 tool_output_tokens 作为未知字段忽略。
    tool_output_inline_bytes: int = Field(default=65536, ge=4096, le=1048576)
    max_compaction_requests: int = Field(default=16, ge=1, le=64)
    max_summary_rewrites: int = Field(default=2, ge=0, le=4)

    @model_validator(mode="after")
    def validate_budget(self) -> "ContextCompactionConfig":
        """压缩目标必须低于触发阈值；窗口余量在完整配置中校验。"""

        if self.target_ratio >= self.trigger_ratio:
            raise ValueError("上下文压缩目标必须低于触发阈值")
        return self


class WorkspaceCleanupConfig(BaseModel):
    """按服务主机本地时间执行的工作区清理计划。"""

    enabled: bool = True
    kind: Literal["interval", "hourly", "daily", "weekly"] = "daily"
    interval_value: PositiveInt = 1
    interval_unit: Literal["hours", "days"] = "days"
    hour: int = Field(default=6, ge=0, le=23)
    minute: int = Field(default=0, ge=0, le=59)
    weekday: int = Field(default=0, ge=0, le=6)


class RuntimeConfig(BaseModel):
    """Agent 运行、重试与资源锁配置。"""

    # 活跃任务保留会话和租约；远程请求与本地执行分开限制。
    agent_active_limit: int = Field(default=12, ge=1, strict=True)
    model_request_limit: int = Field(default=8, ge=1, strict=True)
    # 既有两项并发配置共同约束本地执行，动态调度只会收紧准入。
    max_concurrent_agents: PositiveInt = 8
    agent_concurrency_limit: PositiveInt = 8
    agent_dynamic_concurrency: bool = True
    agent_min_concurrency: int = Field(default=1, ge=1, le=8, strict=True)
    agent_sample_interval_seconds: int = Field(default=5, ge=1, le=30, strict=True)
    # 留空沿用既有调度容量，配置后限制所有仓库的本地 CI 命令数。
    ci_step_concurrency_limit: PositiveInt | None = None
    # 共享电脑按整机 CPU 和可用内存限制新命令，不覆盖工具内部的工作进程数。
    ci_shared_host: bool = True
    lock_timeout_seconds: PositiveInt = 300
    lock_ttl_seconds: PositiveInt = 120
    max_sub_agent_depth: int = Field(default=2, ge=0)
    max_agent_runs_per_root: PositiveInt = 8
    event_retry_count: int = Field(default=2, ge=0)
    worktree_retention_days: PositiveInt = 7
    dependency_cache_retention_days: PositiveInt = 7
    workspace_cleanup: WorkspaceCleanupConfig = Field(default_factory=WorkspaceCleanupConfig)
    codex_binary: str = "codex"
    codex_home: Path | None = None
    expected_codex_version: str | None = None
    inherit_user_mcp_servers: bool = False
    allowed_user_mcp_servers: list[str] = Field(default_factory=list)
    # 保留旧键以兼容已有配置，含义改为连续没有有效 Git 进展的时限。
    repository_initialization_timeout_seconds: PositiveInt = 1800
    git_timeout_seconds: PositiveInt = 600
    agent_idle_timeout_seconds: PositiveInt = 300
    # 单次自研模型循环的请求轮数；同轮多工具、摘要及回退不额外计数。
    max_tool_rounds: int = Field(default=256, gt=0, strict=True)
    # 远端 CI 排队与执行共用等待期限，与本地 Preflight 超时独立。
    remote_ci_wait_timeout_seconds: PositiveInt = 1800
    managed_sandbox: ManagedSandboxConfig = Field(
        default_factory=ManagedSandboxConfig,
    )
    default_model: ModelSelectionConfig = Field(
        default_factory=ModelSelectionConfig,
    )
    default_model_fallbacks: list[ModelSelectionConfig] = Field(default_factory=list)
    temporary_model: TemporaryModelConfig | None = None
    context_compaction: ContextCompactionConfig = Field(default_factory=ContextCompactionConfig)
    codex: CodexRuntimeConfig = Field(default_factory=CodexRuntimeConfig)
    mcp_startup_timeout_seconds: PositiveInt = 15
    mcp_tool_timeout_seconds: PositiveInt = 1800
    max_jsonl_events: PositiveInt = 2000

    @model_validator(mode="after")
    def validate_agent_capacity(self) -> RuntimeConfig:
        """拒绝无法满足的常规并发区间，保留关闭动态策略的兼容入口。"""

        if self.agent_dynamic_concurrency and self.agent_min_concurrency > min(
            self.max_concurrent_agents, self.agent_concurrency_limit,
        ):
            raise ValueError("Agent 最小并发不能超过全局和运行时并发上限")
        return self


class WebConfig(BaseModel):
    """后台管理 API 与 UI 配置。"""

    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    admin_token_env: str | None = None
    public_url: str | None = None
    config_poll_seconds: PositiveInt = 2
    # 仅常驻进程检测已部署的后端源码，单次扫描不启动监听。
    backend_auto_update: bool = True
    log_retention_days: PositiveInt = 30
    # 事件按终态更新时间和全局条数单独清理，不受日志保留期影响。
    event_retention_days: int = Field(default=60, gt=0, strict=True)
    unmatched_event_retention_days: int = Field(default=30, gt=0, strict=True)
    event_retention_limit: int = Field(default=10_000, gt=0, strict=True)
    # 无关联事件的手动 CI 和定时 Agent 分别计算期限与全局上限。
    standalone_ci_retention_days: int = Field(default=60, gt=0, strict=True)
    standalone_ci_retention_limit: int = Field(default=5_000, gt=0, strict=True)
    standalone_agent_retention_days: int = Field(default=60, gt=0, strict=True)
    standalone_agent_retention_limit: int = Field(default=5_000, gt=0, strict=True)

    @field_validator("public_url")
    @classmethod
    def validate_public_url(cls, value: str | None) -> str | None:
        """对外链接只接受无凭据、查询参数及片段的 HTTP(S) 基础地址。"""

        if value is None or not value.strip():
            return None
        value = value.strip()
        try:
            parsed = urlsplit(value)
            port = parsed.port
            valid = (
                parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None
                and "?" not in value and "#" not in value
                and parsed.hostname not in {"0.0.0.0", "::"}
                and (port is None or 1 <= port <= 65535)
                and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
                and "\\" not in value
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("对外访问地址必须是无凭据、查询参数和片段的 HTTP(S) 地址，不能使用通配监听地址")
        return value.rstrip("/")


class EnvironmentVariable(BaseModel):
    """一个可来自字面值或宿主机环境的变量。"""

    value: str | None = None
    from_system: str | None = None
    secret: bool = False
    expose_to_prompt: bool | None = None
    expose_to_process: bool = True

    @model_validator(mode="before")
    @classmethod
    def accept_shorthand(cls, value: Any) -> Any:
        """允许 YAML 中使用字符串、数字和布尔值简写。"""

        if isinstance(value, (str, int, float, bool)) or value is None:
            return {"value": "" if value is None else str(value)}
        return value

    @model_validator(mode="after")
    def validate_source(self) -> "EnvironmentVariable":
        """限制变量只能有一个来源，并设置安全的 Prompt 默认值。"""

        if self.value is not None and self.from_system is not None:
            raise ValueError("环境变量不能同时配置 value 和 from_system")
        if self.value is None and self.from_system is None:
            self.value = ""
        if self.expose_to_prompt is None:
            self.expose_to_prompt = not self.secret
        return self


class EnvironmentConfig(BaseModel):
    """全局环境变量容器。"""

    global_variables: dict[str, EnvironmentVariable] = Field(
        default_factory=dict,
        alias="global",
    )

    model_config = {"populate_by_name": True}


class ProviderConfig(BaseModel):
    """代码托管平台连接配置。"""

    kind: Literal["github", "gitlab"]
    base_url: str
    token_env: str
    request_timeout_seconds: PositiveInt = 30


class SkillConfig(BaseModel):
    """一个可由 Agent 独立装载的 Codex Skill 目录。"""

    path: Path


class PreflightStepConfig(BaseModel):
    """一个按参数数组执行的确定性 CI 步骤。"""

    name: str = Field(min_length=1)
    command: list[str] = Field(min_length=1)
    timeout_seconds: PositiveInt | None = None

    @field_validator("command")
    @classmethod
    def validate_command_program(cls, value: list[str]) -> list[str]:
        """拒绝缺少执行程序的空命令，避免把配置错误推迟到运行期。"""

        if not value[0].strip():
            raise ValueError("命令步骤的执行程序不能为空")
        return value


class PreflightCheckStepConfig(PreflightStepConfig):
    """正式检查可指定前置步骤。未配置和显式空列表具有不同的含义。"""

    depends_on: list[str] | None = None


def warmup_version(branch: str) -> tuple[int, ...] | None:
    """按分支末尾的数字段比较版本，兼容 release/v1.2 和 feat/agent-1.0.12。"""

    match = re.search(r"(?:^|[/_-])[vV]?([0-9]+(?:\.[0-9]+)*)\Z", branch)
    if not match or len(match[1]) > 255:
        return None
    numbers = [int(part) for part in match[1].split(".")]
    # 等价版本只选一个名字预热，不相互删除归档。
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


class PreflightConfig(BaseModel):
    """仓库级 CI 能力与执行步骤配置。"""

    enabled: bool = False
    cache_enabled: bool = True
    publish_failure_comment: bool = False
    # 未配置时随本地 CI 默认启用诊断，明确配置 false 时保留用户选择。
    failure_diagnosis_enabled: bool = True
    # 保留失效引用供 UI 提示；Agent 被删除时运行期跳过诊断。
    failure_diagnosis_agent: str = "ci-failure-diagnoser"
    status_context: str = Field(default="teamwork/local-ci", min_length=1)
    timeout_seconds: PositiveInt = 1800
    max_output_bytes: PositiveInt = 1_000_000
    # 只有显式分离的准备步骤允许命中快照，原有 steps 始终执行。
    prepare_steps: list[PreflightStepConfig] = Field(default_factory=list)
    steps: list[PreflightCheckStepConfig] = Field(default_factory=list)
    parallel_enabled: bool = False
    max_parallel_steps: PositiveInt = 2
    fail_fast: bool = True
    snapshot_enabled: bool = False
    snapshot_paths: list[str] = Field(default_factory=list)
    snapshot_inputs: list[str] = Field(default_factory=list)
    # 仅复用正式检查中生成的可迁移工具目录，留空不收集任何运行产物。
    runtime_cache_paths: list[str] = Field(default_factory=list)
    runtime_cache_inputs: list[str] = Field(default_factory=list)
    # 管理员授权目标分支范围，模式只用于筛选，检出和归档都使用具体名称。
    trusted_warmup_branches: list[str] = Field(default_factory=list)
    # 只限制通配符自动预热，手动执行和普通事件检查不受影响。
    warmup_latest_version_only: bool = False
    # 新源版本默认取消旧版自动 CI，显式关闭时保留原选择。
    cancel_superseded: bool = True
    environment: dict[str, EnvironmentVariable] = Field(default_factory=dict, repr=False)

    @staticmethod
    def _valid_warmup_branch(name: str) -> bool:
        """检出只接收合法短分支名，即使平台返回异常数据也不能把模式交给 Git。"""

        return not (
            not name or name in {"HEAD", "@"} or name.startswith(("-", "refs/"))
            or name.endswith(".") or ".." in name or "@{" in name
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", name)
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in name.split("/"))
        )

    @field_validator("trusted_warmup_branches")
    @classmethod
    def validate_warmup_branches(cls, names: list[str]) -> list[str]:
        """仅星号具有模式语义，禁止递归通配符和 Git 引用表达式。"""

        for name in names:
            if "**" in name or not cls._valid_warmup_branch(name.replace("*", "x")):
                raise ValueError("可信预热分支只支持分支名和单层 * 通配符，不支持 ** 或 Git 引用")
        if len(set(names)) != len(names):
            raise ValueError("可信预热分支规则不能重复")
        return names

    @classmethod
    def matches_warmup_branch(cls, pattern: str, name: str) -> bool:
        """逐段区分大小写匹配，防止星号跨越斜杠扩大授权范围。"""

        if not cls._valid_warmup_branch(name):
            return False
        parts, segments = name.split("/"), pattern.split("/")
        return len(parts) == len(segments) and all(
            fnmatchcase(part, segment) for part, segment in zip(parts, segments)
        )

    def trusts_warmup_branch(self, name: str | None) -> bool:
        """校验具体分支的授权，旧版请求仍可读取自己原有的匹配缓存。"""

        return bool(name) and any(self.matches_warmup_branch(rule, name) for rule in self.trusted_warmup_branches)

    @property
    def auto_warmup_enabled(self) -> bool:
        """扫描记录版本与空闲调度使用相同的预热启用条件。"""

        return bool(self.enabled and self.cache_enabled and self.trusted_warmup_branches
                    and (self.snapshot_enabled or self.runtime_cache_paths))

    def warmup_targets(self, opened: list[str]) -> dict[str, set[str]]:
        """按实际分支去重，并记录它在哪些通配符规则中胜出，供回收时重新核对。"""

        targets: dict[str, set[str]] = {rule: set() for rule in self.trusted_warmup_branches if "*" not in rule}
        for rule in self.trusted_warmup_branches:
            if "*" not in rule:
                continue
            matches = [name for name in opened if self.matches_warmup_branch(rule, name)]
            if self.warmup_latest_version_only:
                versions = [(version, name) for name in matches if (version := warmup_version(name)) is not None]
                matches = [max(versions)[1]] if versions else []
            for name in matches:
                targets.setdefault(name, set()).add(rule)
        return targets

    @field_validator("snapshot_paths", "snapshot_inputs", "runtime_cache_paths", "runtime_cache_inputs")
    @classmethod
    def validate_snapshot_paths(cls, values: list[str]) -> list[str]:
        """只接受独立的仓库内路径，禁止覆盖工作区本身或 Git 元数据。"""

        paths: list[PurePosixPath] = []
        for value in values:
            path = PurePosixPath(value.strip().replace("\\", "/"))
            if (not path.parts or path.is_absolute() or PureWindowsPath(value.strip()).drive
                    or ".." in path.parts or any(part.lower() == ".git" for part in path.parts)):
                raise ValueError("CI 快照必须使用仓库内相对路径，禁止 .git 和上级目录")
            if any(path.is_relative_to(other) or other.is_relative_to(path) for other in paths):
                raise ValueError("CI 快照路径不能重复或嵌套")
            paths.append(path)
        return [path.as_posix() for path in paths]

    def check_dependencies(self) -> dict[str, set[str]]:
        """只有显式声明的独立步骤才可越过前面的检查。"""

        graph: dict[str, set[str]] = {}
        for step in self.steps:
            if not step.name.strip() or step.name in graph:
                raise ValueError("并行 CI 的正式步骤名称必须非空且唯一")
            graph[step.name] = set(graph if step.depends_on is None else step.depends_on)
        for name, required in graph.items():
            if name in required:
                raise ValueError(f"CI 步骤 {name} 不能依赖自身")
            unknown = required - graph.keys()
            if unknown:
                raise ValueError(f"CI 步骤 {name} 引用了不存在的前置步骤：{sorted(unknown)}")
        try:
            TopologicalSorter(graph).prepare()
        except CycleError as exc:
            raise ValueError("CI 步骤存在循环依赖：" + " → ".join(exc.args[1])) from exc
        return graph

    @model_validator(mode="after")
    def validate_enabled_steps(self) -> "PreflightConfig":
        """启用门禁时至少需要一个可执行步骤。"""

        if self.enabled and not self.steps:
            raise ValueError("启用 Preflight 时必须配置至少一个步骤")
        if self.parallel_enabled:
            self.check_dependencies()
        if self.snapshot_enabled and not (self.cache_enabled and self.prepare_steps and self.snapshot_paths):
            raise ValueError("CI 依赖快照需要启用仓库缓存并指定准备步骤和产物目录")
        if self.runtime_cache_paths and self.snapshot_enabled:
            # 恢复阶段不能相互覆盖，也不能将另一个缓存中的旧文件重新归档。
            self.validate_snapshot_paths([*self.snapshot_paths, *self.runtime_cache_paths])
        for name, variable in self.environment.items():
            variable.expose_to_prompt = False
            if name.upper() in {
                "CI", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PYTHONUNBUFFERED",
                "PYTHONUTF8", "PYTHONIOENCODING", "GITHUB_TOKEN", "GITLAB_TOKEN",
            } or name.upper().startswith(("GIT_", "TEAMWORK_")):
                raise ValueError(f"CI 独立变量不能覆盖平台保留变量 {name}")
        return self


class AgentWorkspacePrepareStepConfig(PreflightStepConfig):
    """一个在 Agent 模型启动前执行的工作区准备步骤。"""

    cwd: str = "."

    @field_validator("cwd")
    @classmethod
    def validate_relative_cwd(cls, value: str) -> str:
        """只接受跨平台可解释的仓库内相对目录。"""

        normalized = value.strip().replace("\\", "/") or "."
        posix_path = PurePosixPath(normalized)
        windows_path = PureWindowsPath(normalized)
        if posix_path.is_absolute() or windows_path.is_absolute() or windows_path.drive:
            raise ValueError("Agent 工作区准备目录必须是仓库内相对路径")
        if ".." in posix_path.parts:
            raise ValueError("Agent 工作区准备目录不能包含 ..")
        return posix_path.as_posix()


class AgentWorkspaceConfig(BaseModel):
    """仓库级 Agent 工作区准备与依赖下载缓存配置。"""

    cache_enabled: bool = False
    timeout_seconds: PositiveInt = 1800
    max_output_bytes: PositiveInt = 1_000_000
    prepare_steps: list[AgentWorkspacePrepareStepConfig] = Field(
        default_factory=list,
    )
    python_venv: str | None = None
    python_check_modules: list[str] = Field(default_factory=list)

    @field_validator("python_venv")
    @classmethod
    def validate_python_venv(cls, value: str | None) -> str | None:
        """虚拟环境只能位于当前运行工作区内，留空保持原行为。"""

        if value is None or not value.strip():
            return None
        normalized = AgentWorkspacePrepareStepConfig.validate_relative_cwd(value)
        if normalized == ".":
            raise ValueError("Python 虚拟环境必须是工作区内的独立目录")
        return normalized

    @field_validator("python_check_modules")
    @classmethod
    def validate_python_check_modules(cls, values: list[str]) -> list[str]:
        """只接受模块名，不把配置文本作为 Python 代码执行。"""

        modules: list[str] = []
        for value in values:
            name = value.strip()
            if not name or not all(
                part.isascii() and part.isidentifier() for part in name.split(".")
            ):
                raise ValueError("Python 校验模块必须是有效模块名，例如 pytest")
            if name not in modules:
                modules.append(name)
        return modules

    @model_validator(mode="after")
    def validate_python_checks_have_venv(self) -> "AgentWorkspaceConfig":
        """模块检查不能隐式落到宿主 Python 环境。"""

        if self.python_check_modules and self.python_venv is None:
            raise ValueError("配置 Python 校验模块时必须指定工作区虚拟环境")
        return self


class RepositoryConfig(BaseModel):
    """被扫描仓库及 Agent 本地工作目录配置。"""

    id: str
    display_name: str | None = None
    provider: str
    project: str
    workspace: Path
    clone_url: str | None = None
    enabled: bool = True
    remote_ci_wait_timeout_seconds: PositiveInt | None = None
    # 只控制通用审核的远端取证，独立于本地门禁及其他任务的等待超时。
    review_remote_ci_policy: Literal["check", "ignore"] = "check"
    allowed_skills: SkillPolicy = None
    # 只有显式添加的 Agent 才使用独立策略，删除键后恢复交集。
    agent_skills: dict[str, SkillPolicy] = Field(default_factory=dict)
    environment: dict[str, EnvironmentVariable] = Field(default_factory=dict)
    # 仅对本仓库运行的指定 Agent 生效，缺省继续继承公共配置。
    agent_environment: dict[str, dict[str, EnvironmentVariable]] = Field(default_factory=dict)
    agent_workspace: AgentWorkspaceConfig = Field(
        default_factory=AgentWorkspaceConfig,
    )
    preflight: PreflightConfig = Field(default_factory=PreflightConfig)

    @field_validator("display_name")
    @classmethod
    def normalize_display_name(cls, value: str | None) -> str | None:
        """名称只用于展示，空白值统一回退到仓库 ID。"""

        return value.strip() or None if value is not None else None

    @model_validator(mode="before")
    @classmethod
    def normalize_remote(cls, value: Any) -> Any:
        """保留可克隆地址，并把远端输入统一为平台项目路径。"""

        if not isinstance(value, dict):
            return value
        data = dict(value)
        project = str(data.get("project") or "").strip()
        is_remote_url = "://" in project or bool(
            re.match(r"^[^/@\s]+@[^:\s]+:", project)
        )
        if is_remote_url and not data.get("clone_url"):
            data["clone_url"] = project
        if "://" in project:
            project = urlparse(project).path
        elif re.match(r"^[^/@\s]+@[^:\s]+:", project):
            project = project.split(":", 1)[1]
        project = project.split("?", 1)[0].split("#", 1)[0].strip("/")
        if project.endswith(".git"):
            project = project[:-4]
        if not project or "/" not in project or any(
            segment in {"", ".", ".."} for segment in project.split("/")
        ):
            raise ValueError(
                "远端项目必须是 owner/repository、group/project、SSH 或 HTTPS 地址"
            )
        data["project"] = project
        return data


class AgentConfig(BaseModel):
    """一个可由模型 Provider 执行的 Agent 配置。"""

    @property
    def uses_general_review(self) -> bool:
        """与仓库详情页按同一模板识别，允许重命名审核 Agent。"""

        return self.prompt_file is not None and self.prompt_file.name == "general-review.md"

    def ignores_remote_ci(self, repository: RepositoryConfig) -> bool:
        """同一仓库的依赖更新、诊断和其他自定义任务沿用自身的工具权限。"""

        return self.uses_general_review and repository.review_remote_ci_policy == "ignore"

    prompt_file: Path | None = None
    builtin_kind: Literal["ci_failure_diagnosis"] | None = None
    prompt: str | None = None
    model_provider: str | None = None
    model: str | None = None
    # 继承全局模型时跟随全局窗口；显式选 Provider 时跟随该 Provider。
    context_window_tokens: int | None = Field(default=None, ge=2048, strict=True)
    model_fallbacks: list[ModelSelectionConfig] | None = None
    model_reasoning_effort: str | None = None
    fast_mode: Literal["inherit", "standard", "fast"] = "inherit"
    model_verbosity: Literal["low", "medium", "high"] | None = None
    personality: Literal["none", "friendly", "pragmatic"] | None = None
    web_search: Literal["disabled", "cached", "live"] | None = None
    sandbox: Literal["read-only", "workspace-write", "danger-full-access"] = "read-only"
    home_mode: Literal["inherit", "temporary"] = "inherit"
    network_access: bool = False
    network_domains: list[str] = Field(default_factory=list)
    timeout_seconds: PositiveInt = 1200
    idle_timeout_seconds: PositiveInt | None = None
    # 留空继承全局轮数预算，根 Agent 与子 Agent 各自计数。
    max_tool_rounds: int | None = Field(default=None, gt=0, strict=True)
    max_concurrent_runs: PositiveInt | None = None
    write_scopes: list[Literal["change_request", "workspace"]] = Field(default_factory=list)
    managed_comment: bool = False
    managed_comment_model_signature: bool = False
    # 签名文案独立于 Prompt 语言，旧配置默认保持中文。
    managed_comment_model_signature_language: Literal["zh", "en", "bilingual"] = "zh"
    managed_comment_slot: str | None = Field(default=None, min_length=1, max_length=128)
    allowed_sub_agents: list[str] = Field(default_factory=list)
    skills: SkillPolicy = Field(default_factory=list)
    output_schema: Path | None = None
    skip_git_repo_check: bool = False
    extra_codex_args: list[str] = Field(default_factory=list)
    environment: dict[str, EnvironmentVariable] = Field(default_factory=dict)

    @field_validator("network_domains")
    @classmethod
    def validate_network_domains(cls, value: list[str]) -> list[str]:
        """规范化命令联网域名，并拒绝 URL、端口和过宽通配符。"""

        domains: list[str] = []
        seen: set[str] = set()
        domain_pattern = re.compile(
            r"(?:(?:\*\*|\*)\.)?"
            r"(?=.{1,253}$)"
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        )
        for raw_domain in value:
            domain = raw_domain.strip().lower()
            if not domain or domain_pattern.fullmatch(domain) is None:
                raise ValueError(
                    "命令联网域名必须是主机名、*.example.com 或 **.example.com，"
                    f"不能包含协议、端口或路径：{raw_domain!r}"
                )
            if domain not in seen:
                seen.add(domain)
                domains.append(domain)
        return domains

    @field_validator("extra_codex_args")
    @classmethod
    def validate_extra_codex_args(cls, value: list[str]) -> list[str]:
        """禁止自定义 CLI 参数绕过 Teamwork 托管的执行边界。"""

        index = 0
        while index < len(value):
            argument = value[index]
            option = argument.split("=", 1)[0]
            attached_short_option = argument.startswith(("-C", "-a", "-p", "-s"))
            if option in CODEX_SECURITY_CLI_OPTIONS or (
                attached_short_option and not argument.startswith("--")
            ):
                raise ValueError(
                    "Agent extra_codex_args 不能覆盖沙盒、审批、权限档案或工作目录："
                    f"{argument}"
                )
            config_value: str | None = None
            if argument in {"--config", "-c"}:
                if index + 1 < len(value):
                    config_value = value[index + 1]
                index += 1
            elif argument.startswith("--config="):
                config_value = argument.removeprefix("--config=")
            if config_value and "=" in config_value:
                key = config_value.split("=", 1)[0].strip()
                if key in CODEX_SECURITY_CONFIG_KEYS or key.startswith(
                    CODEX_SECURITY_CONFIG_PREFIXES
                ):
                    raise ValueError(
                        "Agent extra_codex_args 不能覆盖 Teamwork 托管的安全配置："
                        f"{key}"
                    )
            index += 1
        return value

    @model_validator(mode="after")
    def validate_prompt_source(self) -> "AgentConfig":
        """要求 Agent 恰好配置一种 Prompt 来源。"""

        if bool(self.prompt_file) == bool(self.prompt):
            raise ValueError("Agent 必须且只能配置 prompt_file 或 prompt")
        return self

    @model_validator(mode="after")
    def validate_managed_comment(self) -> "AgentConfig":
        """启用托管评论时要求存在不会随 Agent 重命名变化的槽位。"""

        if self.managed_comment and not self.managed_comment_slot:
            raise ValueError("启用托管顶层评论时必须配置 managed_comment_slot")
        if self.managed_comment_slot and re.fullmatch(
            r"[A-Za-z0-9._:-]+",
            self.managed_comment_slot,
        ) is None:
            raise ValueError(
                "managed_comment_slot 只能包含字母、数字、点、下划线、冒号和短横线"
            )
        return self

    @model_validator(mode="after")
    def validate_network_access(self) -> "AgentConfig":
        """校验命令联网、临时 HOME 与本地沙箱的可执行组合。"""

        if self.sandbox == "read-only" and self.home_mode == "temporary":
            raise ValueError("read-only 沙箱不能配置可写的临时 HOME")
        if self.network_domains and not self.network_access:
            raise ValueError("配置命令联网域名白名单前必须先允许命令联网")
        if self.sandbox == "read-only" and self.network_access:
            raise ValueError("read-only 沙箱不能通过 Agent 配置允许命令联网")
        if self.sandbox == "danger-full-access":
            if self.network_domains:
                raise ValueError(
                    "danger-full-access 的网络不受域名白名单保护，"
                    "不能配置 network_domains"
                )
            # 完全访问沙箱本身不隔离网络，统一记录为真实的有效状态。
            self.network_access = True
        return self


def effective_skill_ids(
    agent: AgentConfig,
    repository: RepositoryConfig,
    agent_name: str | None = None,
    available_skills: Iterable[str] = (),
) -> list[str]:
    """独立策略直接生效，否则按 Agent 顺序取交集。全部按本轮已注册的清单展开。"""

    if agent_name is not None and agent_name in repository.agent_skills:
        selected = repository.agent_skills[agent_name]
    elif agent.skills == "all":
        selected = repository.allowed_skills
    elif repository.allowed_skills == "all":
        selected = agent.skills
    else:
        allowed = set(repository.allowed_skills or ())
        selected = [key for key in agent.skills or () if key in allowed]
    return list(dict.fromkeys(available_skills if selected == "all" else selected or ()))


def explicit_skill_ids(policy: SkillPolicy) -> list[str]:
    """只有固定列表引用了具体的 Skill ID。"""

    return policy if isinstance(policy, list) else []


# 布尔值兼容旧配置，跨轮只作用于未领取的扫描事件。
DeduplicationMode = bool | Literal["across_scans"]


class RuleConfig(BaseModel):
    """事件到 Agent 的映射规则。"""

    name: str
    events: list[str]
    agents: list[str]
    repositories: list[str] | None = None
    conditions: dict[str, Any] = Field(default_factory=dict)
    deduplicate_per_scan: DeduplicationMode = False
    deduplicate_source_branch_per_scan: DeduplicationMode = False
    deduplicate_target_branch_per_scan: DeduplicationMode = False
    inherit_workspace: bool = False
    run_preflight: bool = False
    enabled: bool = True


class ScheduleConfig(BaseModel):
    """固定间隔或 Cron 调度定义。"""

    kind: Literal["interval", "cron"] = "interval"
    interval_value: PositiveInt = 1
    interval_unit: Literal["minutes", "hours", "days"] = "hours"
    cron: str = "0 * * * *"
    timezone: str = "Asia/Shanghai"

    @model_validator(mode="after")
    def validate_schedule(self) -> "ScheduleConfig":
        """校验五段 Cron 和 IANA 时区，阻止运行期才暴露配置错误。"""

        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"无效时区：{self.timezone}") from exc
        if self.kind == "cron":
            fields = self.cron.split()
            if len(fields) != 5 or not croniter.is_valid(self.cron):
                raise ValueError("Cron 表达式必须是有效的标准五段格式")
        return self


class ScheduledRuleConfig(BaseModel):
    """按时间为仓库与 Agent 创建独立根运行的规则。"""

    name: str
    agents: list[str]
    repositories: list[str] = Field(default_factory=list)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    inherit_workspace: bool = False
    enabled: bool = True

    @model_validator(mode="after")
    def validate_targets(self) -> "ScheduledRuleConfig":
        """定时规则必须显式选择 Agent，空仓库范围表示全部。"""

        if not self.name.strip():
            raise ValueError("定时规则名称不能为空")
        if not self.agents:
            raise ValueError(f"定时规则 {self.name} 至少需要一个 Agent")
        return self


class AppConfig(BaseModel):
    """应用完整配置。"""

    database: DatabaseConfig
    scanner: ScannerConfig = Field(default_factory=ScannerConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    environment: EnvironmentConfig = Field(default_factory=EnvironmentConfig)
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    model_providers: dict[str, ModelProviderConfig] = Field(default_factory=dict)
    repositories: list[RepositoryConfig] = Field(default_factory=list)
    skills: dict[str, SkillConfig] = Field(default_factory=dict)
    agents: dict[str, AgentConfig] = Field(default_factory=dict)
    builtin_agents_version: int = Field(default=0, ge=0)
    skill_policy_version: Literal[2] = 2
    rules: list[RuleConfig] = Field(default_factory=list)
    scheduled_rules: list[ScheduledRuleConfig] = Field(default_factory=list)
    config_path: Path = Field(exclude=True)
    revision: str = Field(exclude=True)

    @model_validator(mode="before")
    @classmethod
    def default_provider_credential_exposure(cls, value: Any) -> Any:
        """Provider Token 始终脱敏，默认只允许进入运行进程。"""

        if isinstance(value, dict):
            return protect_provider_credentials(value)
        return value

    @model_validator(mode="after")
    def validate_references(self) -> "AppConfig":
        """检查配置中的名称引用，尽早阻止运行期错误。"""

        repository_ids = [repository.id for repository in self.repositories]
        if len(repository_ids) != len(set(repository_ids)):
            raise ValueError("repositories 中存在重复 id")

        builtin_codex = self.model_providers.get(BUILTIN_CODEX_CLI_PROVIDER_ID)
        if builtin_codex is None or builtin_codex.driver != "codex_cli":
            raise ValueError("内置 codex-cli 模型 Provider 缺失或驱动类型无效")
        invalid_model_provider_ids = sorted(
            provider_id
            for provider_id in self.model_providers
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", provider_id) is None
        )
        if invalid_model_provider_ids:
            raise ValueError(
                "模型 Provider ID 只能包含字母、数字、点、下划线和短横线，"
                f"且必须以字母开头：{invalid_model_provider_ids}"
            )
        if self.runtime.default_model.provider not in self.model_providers:
            raise ValueError(
                "全局默认模型引用了不存在的 Provider："
                f"{self.runtime.default_model.provider}"
            )
        temporary = self.runtime.temporary_model
        if temporary is not None and temporary.provider not in self.model_providers:
            raise ValueError(f"临时全局模型引用了不存在的 Provider：{temporary.provider}")
        for selection in self.runtime.default_model_fallbacks:
            if selection.provider not in self.model_providers:
                raise ValueError(
                    "全局模型回退链引用了不存在的 Provider："
                    f"{selection.provider}"
                )

        # 每个可配置节点都需容纳输出预留；继承结果只来自这些值或系统默认。
        window_nodes = [
            *self.model_providers.values(), self.runtime.default_model,
            *self.runtime.default_model_fallbacks, *self.agents.values(),
        ]
        if temporary is not None:
            window_nodes.append(temporary)
        window_nodes.extend(
            item for agent in self.agents.values() for item in (agent.model_fallbacks or [])
        )
        windows = [
            provider.context_window_tokens or DEFAULT_CONTEXT_WINDOW_TOKENS
            for provider in self.model_providers.values()
        ] + [
            node.context_window_tokens for node in window_nodes if node.context_window_tokens is not None
        ]
        if min(windows) <= self.runtime.context_compaction.reserved_output_tokens + 512:
            raise ValueError("上下文窗口必须大于输出预留及 512 的结构余量之和")

        reserved_token_names = {"CODEX_API_KEY", "OPENAI_API_KEY"}
        provider_token_names = {
            provider.token_env for provider in self.providers.values()
        }
        for provider_name, provider in self.providers.items():
            if provider.token_env in reserved_token_names:
                raise ValueError(
                    f"Provider {provider_name} 的 token_env 不能复用 Codex 凭据变量："
                    f"{provider.token_env}"
                )

        # Provider Token 始终是 Secret；是否暴露由对应变量的显式配置决定。
        environment_maps = [self.environment.global_variables]
        for repository in self.repositories:
            environment_maps.append(repository.environment)
            environment_maps.append(repository.preflight.environment)
            if {name.upper() for name in repository.preflight.environment} & {name.upper() for name in provider_token_names}:
                raise ValueError("CI 独立变量不能覆盖 Provider 凭据")
            environment_maps.extend(repository.agent_environment.values())
        environment_maps.extend(agent.environment for agent in self.agents.values())
        for environment_map in environment_maps:
            for name in provider_token_names & environment_map.keys():
                definition = environment_map[name]
                definition.secret = True

        environment_names = {name for variables in environment_maps for name in variables}
        invalid_environment_names = sorted(
            name
            for name in environment_names
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) is None
        )
        if invalid_environment_names:
            raise ValueError(
                f"环境变量名只能包含字母、数字和下划线，且必须以字母开头："
                f"{invalid_environment_names}"
            )

        for repository in self.repositories:
            if repository.provider not in self.providers:
                raise ValueError(
                    f"仓库 {repository.id} 引用了不存在的 Provider：{repository.provider}"
                )

        agent_names = set(self.agents)
        skill_names = set(self.skills)
        skill_metadata_names: dict[str, str] = {}
        from .skill_files import read_skill_metadata

        for skill_id, skill in self.skills.items():
            try:
                metadata = read_skill_metadata(skill.path)
            except ValueError as exc:
                raise ValueError(f"Skill {skill_id} 无效：{exc}") from exc
            previous = skill_metadata_names.get(metadata.name)
            if previous is not None:
                raise ValueError(
                    f"Skill {skill_id} 与 {previous} 的 SKILL.md name 重复："
                    f"{metadata.name}"
                )
            skill_metadata_names[metadata.name] = skill_id
        for repository in self.repositories:
            unknown_skills = set(explicit_skill_ids(repository.allowed_skills)) - skill_names
            if set(repository.agent_environment) - agent_names:
                raise ValueError(f"仓库 {repository.id} 的环境变量引用了不存在的 Agent")
            if set(repository.agent_skills) - agent_names:
                raise ValueError(f"仓库 {repository.id} 的 Skill 分配引用了不存在的 Agent")
            unknown_skills |= {
                skill for selected in repository.agent_skills.values() for skill in explicit_skill_ids(selected)
            } - skill_names
            if unknown_skills:
                raise ValueError(
                    f"仓库 {repository.id} 引用了不存在的 Skill："
                    f"{sorted(unknown_skills)}"
                )
        for agent_name, agent in self.agents.items():
            if (
                agent.model_provider is not None
                and agent.model_provider not in self.model_providers
            ):
                raise ValueError(
                    f"Agent {agent_name} 引用了不存在的模型 Provider："
                    f"{agent.model_provider}"
                )
            if agent.model is not None and agent.model_provider is None:
                raise ValueError(
                    f"Agent {agent_name} 指定模型时必须同时指定模型 Provider"
                )
            if agent.model_fallbacks is not None:
                for selection in agent.model_fallbacks:
                    if selection.provider not in self.model_providers:
                        raise ValueError(
                            f"Agent {agent_name} 的模型回退链引用了不存在的 Provider："
                            f"{selection.provider}"
                        )
            unknown = set(agent.allowed_sub_agents) - agent_names
            if unknown:
                raise ValueError(
                    f"Agent {agent_name} 引用了不存在的 sub-agent：{sorted(unknown)}"
                )
            unknown_skills = set(explicit_skill_ids(agent.skills)) - skill_names
            if unknown_skills:
                raise ValueError(
                    f"Agent {agent_name} 引用了不存在的 Skill：{sorted(unknown_skills)}"
                )
            if "workspace" in agent.write_scopes and agent.sandbox == "read-only":
                raise ValueError(
                    f"Agent {agent_name} 声明 workspace 写作用域，但 sandbox 是 read-only"
                )
            if agent.sandbox != "read-only" and "workspace" not in agent.write_scopes:
                raise ValueError(
                    f"Agent {agent_name} 使用可写 sandbox，但没有声明 workspace 写作用域"
                )
            if agent.managed_comment and "change_request" not in agent.write_scopes:
                raise ValueError(
                    f"Agent {agent_name} 启用了托管顶层评论，"
                    "但没有声明 change_request 写作用域"
                )

        known_repositories = set(repository_ids)
        rule_names: set[str] = set()
        for rule in self.rules:
            if rule.name in rule_names:
                raise ValueError(f"存在重复规则名：{rule.name}")
            rule_names.add(rule.name)
            unknown_agents = set(rule.agents) - agent_names
            if unknown_agents:
                raise ValueError(
                    f"规则 {rule.name} 引用了不存在的 Agent：{sorted(unknown_agents)}"
                )
            if rule.repositories:
                unknown_repositories = set(rule.repositories) - known_repositories
                if unknown_repositories:
                    raise ValueError(
                        f"规则 {rule.name} 引用了不存在的仓库：{sorted(unknown_repositories)}"
                    )
        scheduled_rule_names: set[str] = set()
        for rule in self.scheduled_rules:
            if rule.name in scheduled_rule_names:
                raise ValueError(f"存在重复定时规则名：{rule.name}")
            scheduled_rule_names.add(rule.name)
            unknown_agents = set(rule.agents) - agent_names
            if unknown_agents:
                raise ValueError(
                    f"定时规则 {rule.name} 引用了不存在的 Agent："
                    f"{sorted(unknown_agents)}"
                )
            unknown_repositories = set(rule.repositories) - known_repositories
            if unknown_repositories:
                raise ValueError(
                    f"定时规则 {rule.name} 引用了不存在的仓库："
                    f"{sorted(unknown_repositories)}"
                )
        return self

    def repository_map(self) -> dict[str, RepositoryConfig]:
        """按仓库 id 返回索引。"""

        return {repository.id: repository for repository in self.repositories}


def _resolve_path(base_dir: Path, value: str | Path) -> Path:
    """展开环境变量和用户目录，并以配置目录解析相对路径。"""

    expanded = Path(os.path.expandvars(os.path.expanduser(str(value))))
    if not expanded.is_absolute():
        expanded = base_dir / expanded
    return expanded.resolve()


def document_environment_maps(data: dict[str, Any]) -> list[dict[str, Any]]:
    """统一遍历原始配置各作用域的变量，确保保存与加载时的凭据保护范围一致。"""

    maps: list[Any] = []
    environment = data.get("environment", {})
    if isinstance(environment, dict):
        maps.append(environment.get("global", {}))
    repositories = data.get("repositories", [])
    if isinstance(repositories, list):
        for repository in repositories:
            if not isinstance(repository, dict):
                continue
            maps.append(repository.get("environment", {}))
            preflight = repository.get("preflight", {})
            if isinstance(preflight, dict):
                maps.append(preflight.get("environment", {}))
            overrides = repository.get("agent_environment", {})
            if isinstance(overrides, dict):
                maps.extend(overrides.values())
    agents = data.get("agents", {})
    if isinstance(agents, dict):
        maps.extend(agent.get("environment", {}) for agent in agents.values() if isinstance(agent, dict))
    return [item for item in maps if isinstance(item, dict)]


def protect_provider_credentials(raw: dict[str, Any]) -> dict[str, Any]:
    """复制配置并为所有 Provider Token 设置默认暴露策略。"""

    data = copy.deepcopy(raw)
    providers = data.get("providers", {})
    if not isinstance(providers, dict):
        return data
    token_names = {
        str(provider.get("token_env"))
        for provider in providers.values()
        if isinstance(provider, dict) and provider.get("token_env")
    }
    if not token_names:
        return data

    for environment_map in document_environment_maps(data):
        for name in token_names & environment_map.keys():
            raw_definition = environment_map[name]
            if isinstance(raw_definition, dict):
                definition = dict(raw_definition)
            elif isinstance(raw_definition, (str, int, float, bool)) or raw_definition is None:
                definition = {
                    "value": "" if raw_definition is None else str(raw_definition)
                }
            else:
                # 非法结构留给 Pydantic 给出原始校验错误。
                continue
            definition["secret"] = True
            definition.setdefault("expose_to_prompt", False)
            definition.setdefault("expose_to_process", True)
            environment_map[name] = definition
    return data


def _migrate_skill_policies(data: dict[str, Any]) -> None:
    """旧覆盖只在仓库范围内生效，迁移为独立项前先保留原交集。"""

    if data.get("skill_policy_version", 1) != 1:
        return
    data["skill_policy_version"] = 2
    for repository in data.get("repositories", []):
        if not isinstance(repository, dict):
            continue
        allowed = repository.get("allowed_skills", [])
        if allowed == []:
            repository["allowed_skills"] = "all"
            continue
        assignments = repository.get("agent_skills", {})
        if not isinstance(assignments, dict) or not (allowed is None or isinstance(allowed, list)):
            continue
        for name, selected in assignments.items():
            if isinstance(selected, list):
                assignments[name] = [key for key in selected if key in (allowed or [])]


def normalize_model_provider_document(raw: dict[str, Any]) -> dict[str, Any]:
    """补齐唯一内置 Provider，并折叠历史 OAuth Provider 引用。"""

    data = copy.deepcopy(raw)
    from .builtin_agents import install_builtin_agents

    _migrate_skill_policies(data)
    install_builtin_agents(data)
    runtime = data.setdefault("runtime", {})
    if not isinstance(runtime, dict):
        return data
    codex = runtime.setdefault("codex", {})
    if not isinstance(codex, dict):
        codex = {}
        runtime["codex"] = codex
    providers = data.setdefault("model_providers", {})
    if not isinstance(providers, dict):
        return data
    providers.setdefault(
        BUILTIN_CODEX_CLI_PROVIDER_ID,
        {
            "display_name": "Codex CLI",
            "driver": "codex_cli",
            "enabled": True,
            **(
                {"default_model": codex.get("model")}
                if codex.get("model")
                else {}
            ),
        },
    )
    legacy_model = codex.get("model")
    builtin_provider = providers.get(BUILTIN_CODEX_CLI_PROVIDER_ID)
    if (
        isinstance(builtin_provider, dict)
        and legacy_model
        and not builtin_provider.get("default_model")
    ):
        builtin_provider["default_model"] = legacy_model

    default_model = runtime.get("default_model")
    agents = data.get("agents", {})
    legacy_provider_ids = {
        provider_id
        for provider_id, value in providers.items()
        if provider_id == LEGACY_CODEX_OAUTH_PROVIDER_ID
        or (isinstance(value, dict) and value.get("driver") == "codex_oauth")
    }
    referenced_legacy_ids: set[str] = set()
    if (
        isinstance(default_model, dict)
        and default_model.get("provider") in legacy_provider_ids
    ):
        referenced_legacy_ids.add(str(default_model["provider"]))
    if isinstance(agents, dict):
        referenced_legacy_ids.update(
            str(value.get("model_provider"))
            for value in agents.values()
            if isinstance(value, dict)
            and value.get("model_provider") in legacy_provider_ids
        )

    # 旧 OAuth Provider 的模型参数并入唯一的 Codex CLI Provider。
    if isinstance(builtin_provider, dict):
        for provider_id in sorted(
            legacy_provider_ids,
            key=lambda item: item not in referenced_legacy_ids,
        ):
            legacy_provider = providers.get(provider_id)
            if not isinstance(legacy_provider, dict):
                continue
            for key in (
                "default_model",
                "models",
                "model_reasoning_effort",
                "model_verbosity",
                "personality",
            ):
                legacy_value = legacy_provider.get(key)
                if legacy_value in (None, "", []):
                    continue
                if provider_id in referenced_legacy_ids or not builtin_provider.get(key):
                    builtin_provider[key] = copy.deepcopy(legacy_value)
    for provider_id in legacy_provider_ids:
        providers.pop(provider_id, None)

    if referenced_legacy_ids:
        codex["execution_mode"] = "model"
    else:
        codex.setdefault("execution_mode", "model")
    runtime.setdefault(
        "default_model",
        {
            "provider": BUILTIN_CODEX_CLI_PROVIDER_ID,
            **({"model": codex.get("model")} if codex.get("model") else {}),
        },
    )
    # 旧字段已经迁移到 Provider 与全局默认模型，避免后续形成隐藏的第二默认值。
    codex.pop("model", None)

    default_model = runtime.get("default_model")
    if (
        isinstance(default_model, dict)
        and default_model.get("provider") in legacy_provider_ids
    ):
        default_model["provider"] = BUILTIN_CODEX_CLI_PROVIDER_ID
    default_provider = (
        str(default_model.get("provider"))
        if isinstance(default_model, dict) and default_model.get("provider")
        else BUILTIN_CODEX_CLI_PROVIDER_ID
    )
    if isinstance(agents, dict):
        for value in agents.values():
            if (
                isinstance(value, dict)
                and value.get("model_provider") in legacy_provider_ids
            ):
                value["model_provider"] = BUILTIN_CODEX_CLI_PROVIDER_ID
            if (
                isinstance(value, dict)
                and value.get("model")
                and not value.get("model_provider")
            ):
                value["model_provider"] = default_provider
    _migrate_context_windows(data)
    return data


def _migrate_context_windows(data: dict[str, Any]) -> None:
    """旧预算仅迁移一次到可见字段，未启用模型的覆盖保留归档。"""

    runtime = data.get("runtime", {})
    settings = runtime.get("context_compaction")
    if not isinstance(settings, dict):
        return
    providers = data["model_providers"]
    if "default_context_window_tokens" in settings:
        default = settings.pop("default_context_window_tokens")
        # 使用相同字段校验，避免迁移静默接受非法窗口。
        ModelSelectionConfig(context_window_tokens=default)
        for provider in providers.values():
            if isinstance(provider, dict):
                provider.setdefault("context_window_tokens", default)
    overrides = settings.pop("model_context_windows", None)
    if overrides is None:
        return
    if not isinstance(overrides, dict):
        raise ValueError("旧 model_context_windows 必须为 Provider / 模型窗口映射")
    for models in overrides.values():
        if not isinstance(models, dict):
            raise ValueError("旧 model_context_windows 必须为 Provider / 模型窗口映射")
        for size in models.values():
            ModelSelectionConfig(context_window_tokens=size)
    remaining = copy.deepcopy(overrides)

    def migrate_node(node: Any, *, agent_node: bool = False) -> None:
        """只折叠可确定的显式模型节点；继承全局的 Agent 不生成覆盖。"""

        if not isinstance(node, dict):
            return
        provider_id = node.get("model_provider" if agent_node else "provider")
        if agent_node and not provider_id:
            return
        provider_id = provider_id or BUILTIN_CODEX_CLI_PROVIDER_ID
        provider = providers.get(provider_id, {})
        if not isinstance(provider, dict):
            return
        model = node.get("model") or provider.get("default_model") or next(iter(provider.get("models") or []), None)
        size = overrides.get(provider_id, {}).get(model)
        if size is not None:
            node.setdefault("context_window_tokens", size)
            remaining[provider_id].pop(model, None)

    migrate_node(runtime.get("default_model"))
    migrate_node(runtime.get("temporary_model"))
    for node in runtime.get("default_model_fallbacks") or []:
        migrate_node(node)
    for agent in (data.get("agents") or {}).values():
        migrate_node(agent, agent_node=True)
        if isinstance(agent, dict):
            for node in agent.get("model_fallbacks") or []:
                migrate_node(node)
    unused = {key: models for key, models in remaining.items() if models}
    if unused:
        archived = settings.setdefault("legacy_model_context_windows", {})
        for key, models in unused.items():
            archived.setdefault(key, {}).update(models)


def _resolve_config_paths(raw: dict[str, Any], base_dir: Path) -> dict[str, Any]:
    """原地复制并规范化所有文件系统路径。"""

    data = dict(raw)
    data["database"] = dict(data.get("database", {}))
    if "path" in data["database"]:
        data["database"]["path"] = _resolve_path(base_dir, data["database"]["path"])

    data["runtime"] = dict(data.get("runtime", {}))
    managed = dict(data["runtime"].get("managed_sandbox") or {})
    for name in ("python_binary", "curl_binary"):
        binary = managed.get(name)
        if isinstance(binary, str):
            binary = binary.strip()
        if name in managed:
            managed[name] = _resolve_path(base_dir, binary) if binary else None
    if managed:
        data["runtime"]["managed_sandbox"] = managed
    if data["runtime"].get("codex_home"):
        data["runtime"]["codex_home"] = _resolve_path(
            base_dir,
            data["runtime"]["codex_home"],
        )

    repositories: list[dict[str, Any]] = []
    for item in data.get("repositories", []):
        repository = dict(item)
        if "workspace" in repository:
            repository["workspace"] = _resolve_path(base_dir, repository["workspace"])
        repositories.append(repository)
    data["repositories"] = repositories

    skills: dict[str, dict[str, Any]] = {}
    for name, item in data.get("skills", {}).items():
        skill = dict(item)
        if skill.get("path"):
            skill["path"] = _resolve_path(base_dir, skill["path"])
        skills[name] = skill
    data["skills"] = skills

    agents: dict[str, dict[str, Any]] = {}
    for name, item in data.get("agents", {}).items():
        agent = dict(item)
        if agent.get("prompt_file"):
            agent["prompt_file"] = _resolve_path(base_dir, agent["prompt_file"])
        if agent.get("output_schema"):
            agent["output_schema"] = _resolve_path(base_dir, agent["output_schema"])
        agents[name] = agent
    data["agents"] = agents
    return data


def parse_config_data(raw: dict[str, Any], config_path: str | Path) -> AppConfig:
    """解析已经读取的配置数据，供文件加载和 UI 保存前校验复用。"""

    resolved_path = Path(config_path).expanduser().resolve()
    if not isinstance(raw, dict):
        raise ValueError("配置文件顶层必须是对象")
    normalized = normalize_model_provider_document(raw)
    protected = protect_provider_credentials(normalized)
    resolved = _resolve_config_paths(protected, resolved_path.parent)
    serialized = yaml.safe_dump(protected, allow_unicode=True, sort_keys=False)
    resolved["config_path"] = resolved_path
    resolved["revision"] = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return AppConfig.model_validate(resolved)


def load_config(path: str | Path) -> AppConfig:
    """从 YAML 文件加载、解析并校验应用配置。"""

    config_path = Path(path).expanduser().resolve()
    with config_path.open("r", encoding="utf-8") as file:
        raw = yaml.safe_load(file) or {}
    return parse_config_data(raw, config_path)


def validate_runtime_files(config: AppConfig) -> list[str]:
    """返回提示词、工作目录和可选 Schema 的文件问题。"""

    errors: list[str] = []
    skill_metadata_names: dict[str, str] = {}
    from .skill_files import read_skill_metadata

    for skill_id, skill in config.skills.items():
        try:
            metadata = read_skill_metadata(skill.path)
        except ValueError as exc:
            errors.append(f"Skill {skill_id} 无效：{exc}")
            continue
        previous = skill_metadata_names.get(metadata.name)
        if previous is not None:
            errors.append(
                f"Skill {skill_id} 与 {previous} 的 SKILL.md name 重复：{metadata.name}"
            )
        else:
            skill_metadata_names[metadata.name] = skill_id
    for name, agent in config.agents.items():
        if agent.prompt_file and not agent.prompt_file.is_file():
            errors.append(f"Agent {name} 的提示词文件不存在：{agent.prompt_file}")
        if agent.output_schema and not agent.output_schema.is_file():
            errors.append(f"Agent {name} 的输出 Schema 不存在：{agent.output_schema}")
    for repository in config.repositories:
        if repository.enabled and repository.workspace.exists():
            if not repository.workspace.is_dir():
                errors.append(
                    f"仓库 {repository.id} 的本地工作目录不是文件夹："
                    f"{repository.workspace}"
                )
            elif not (repository.workspace / ".git").exists():
                errors.append(
                    f"仓库 {repository.id} 的本地工作目录已存在但不是 Git 仓库："
                    f"{repository.workspace}"
                )
    if config.web.admin_token_env and not os.getenv(config.web.admin_token_env):
        errors.append(
            f"后台管理员 Token 环境变量不存在：{config.web.admin_token_env}"
        )
    if config.web.host not in {"127.0.0.1", "localhost", "::1"} and not config.web.admin_token_env:
        errors.append("后台监听非本机地址时必须配置 web.admin_token_env")
    return errors
