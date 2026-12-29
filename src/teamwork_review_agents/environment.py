"""分层环境变量解析、Prompt 模板渲染与 Secret 脱敏。"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Undefined, meta, nodes
from jinja2.exceptions import TemplateError
from jinja2.sandbox import SandboxedEnvironment

from .config import (
    AgentConfig,
    AppConfig,
    EnvironmentVariable,
    ProviderConfig,
    RepositoryConfig,
)
from .models import ChangeEvent, ScheduledRunContext


TEMPLATE_PATTERN = re.compile(r"\$\{\{\s*([A-Za-z][A-Za-z0-9_]*)\s*\}\}")
MASK = "********"


class PromptRenderError(ValueError):
    """表示 Prompt 模板无法安全完成渲染。"""


def _as_bool(value: Any) -> bool:
    """只把显式布尔真或字符串 true 解释为开启。"""

    if value is True:
        return True
    if not isinstance(value, str):
        return False
    return value.strip().lower() == "true"


def _prompt_language(agent_language: Any, global_language: Any = None) -> str:
    """优先使用 Agent 专用语言，再回退全局语言，均为空时默认中文。"""

    aliases = {
        "中文": "中文", "zh": "中文", "zh-cn": "中文", "chinese": "中文",
        "英文": "英文", "en": "英文", "en-us": "英文", "english": "英文",
    }
    for value in (agent_language, global_language):
        if value is None or isinstance(value, Undefined):
            continue
        if isinstance(value, str):
            language = value.strip()
            if not language:
                continue
            # 字典只规范中英文别名；其他语言保留原文与大小写，不二次渲染。
            return aliases.get(language.lower(), language)
        # 非字符串属于调用类型错误，不回显配置原值。
        raise PromptRenderError("Prompt 语言配置无效：语言值必须是字符串")
    return "中文"


PROMPT_TEMPLATE_ENVIRONMENT = SandboxedEnvironment(
    autoescape=False,
    loader=None,
    undefined=Undefined,
    keep_trailing_newline=True,
)
# Prompt 不需要 Jinja 默认全局对象，只保留模板语法和安全过滤器。
PROMPT_TEMPLATE_ENVIRONMENT.globals.clear()
PROMPT_TEMPLATE_ENVIRONMENT.filters["as_bool"] = _as_bool
PROMPT_TEMPLATE_ENVIRONMENT.filters["prompt_language"] = _prompt_language


@dataclass(frozen=True)
class ResolvedEnvironment:
    """一次 Agent 运行最终使用的环境变量集合。"""

    all_values: dict[str, str]
    prompt_values: dict[str, str]
    process_values: dict[str, str]
    audit_values: dict[str, str]
    secret_values: tuple[str, ...]


def _resolve_variable(variable: EnvironmentVariable) -> str:
    """读取变量字面值或显式宿主机环境引用。"""

    if variable.from_system is not None:
        return os.getenv(variable.from_system, "")
    return variable.value or ""


def resolve_provider_token(
    config: AppConfig,
    provider: ProviderConfig,
    repository: RepositoryConfig,
) -> str:
    """按仓库、全局、宿主机顺序解析 Provider Token。"""

    definition = repository.environment.get(provider.token_env)
    if definition is not None:
        return _resolve_variable(definition)
    definition = config.environment.global_variables.get(provider.token_env)
    if definition is not None:
        return _resolve_variable(definition)
    return os.getenv(provider.token_env, "")


def _repository_cli_defaults(
    config: AppConfig,
    repository: RepositoryConfig,
) -> dict[str, EnvironmentVariable]:
    """为当前 GitLab 仓库补齐 CLI 主机默认值，不隐式开放任何凭据。"""

    # Prompt 预览可使用尚未绑定 Provider 的仓库占位，不为它猜测平台主机。
    provider = config.providers.get(repository.provider)
    if provider is None or provider.kind != "gitlab":
        return {}
    try:
        parsed = urlsplit(provider.base_url)
        hostname = parsed.hostname
        port = parsed.port
        if parsed.scheme not in {"http", "https"} or not hostname:
            raise ValueError
    except ValueError:
        # URL 可能含用户信息，报错不能回显原始值。
        raise ValueError("无法生成 GITLAB_HOST：GitLab Provider 的 API 地址必须是有效的 HTTP/HTTPS URL") from None
    host = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        host = f"{host}:{port}"
    return {
        "GITLAB_HOST": EnvironmentVariable(
            value=host, expose_to_prompt=False, expose_to_process=True,
        ),
    }


# 这些名称由服务按运行场景注入，不能通过 Agent 环境变量覆盖。
RUNTIME_VARIABLE_NAMES = frozenset({
    "REPOSITORY_ID", "REPOSITORY_PROJECT", "REPOSITORY_WORKSPACE", "RUN_ID",
    "SCHEDULE_RULE_NAME", "SCHEDULE_OCCURRENCE_ID", "SCHEDULED_AT",
    "SCHEDULE_BRANCH", "SCHEDULE_HEAD_SHA",
    "MR_NUMBER", "MR_TITLE", "MR_STATE", "MR_HEAD_SHA", "MR_SOURCE_BRANCH",
    "MR_TARGET_BRANCH", "MR_URL", "EVENT_TYPE", "REVIEW_REMOTE_CI_POLICY",
})


def runtime_variables(
    repository: RepositoryConfig,
    event: ChangeEvent | None,
    run_id: str,
    *,
    include_change_request: bool = True,
    schedule: ScheduledRunContext | None = None,
) -> dict[str, str]:
    """生成不可由用户覆盖的仓库、MR 和运行变量。"""

    variables = {
        "REPOSITORY_ID": repository.id,
        "REPOSITORY_PROJECT": repository.project,
        "REPOSITORY_WORKSPACE": str(repository.workspace),
        "RUN_ID": run_id,
    }
    if schedule is not None:
        variables.update({
            "SCHEDULE_RULE_NAME": schedule.rule_name,
            "SCHEDULE_OCCURRENCE_ID": schedule.occurrence_id,
            "SCHEDULED_AT": schedule.scheduled_at.isoformat(),
            "SCHEDULE_BRANCH": schedule.branch,
            "SCHEDULE_HEAD_SHA": schedule.head_sha,
        })
    if not include_change_request or event is None:
        return variables

    snapshot = event.current_snapshot
    variables.update({
        "MR_NUMBER": str(snapshot.number),
        "MR_TITLE": snapshot.title,
        "MR_STATE": snapshot.state,
        "MR_HEAD_SHA": snapshot.head_sha,
        "MR_SOURCE_BRANCH": snapshot.source_branch,
        "MR_TARGET_BRANCH": snapshot.target_branch,
        "MR_URL": snapshot.web_url,
        "EVENT_TYPE": event.type,
    })
    return variables


def resolve_environment(
    config: AppConfig,
    repository: RepositoryConfig,
    agent: AgentConfig,
    event: ChangeEvent | None,
    run_id: str,
    *,
    agent_name: str | None = None,
    include_change_request: bool = True,
    schedule: ScheduledRunContext | None = None,
) -> ResolvedEnvironment:
    """依次合并全局、Agent、仓库公共、仓库内 Agent 独立变量，内置运行变量最后注入。"""

    # 自动主机只作为默认值，显式配置仍整项覆盖，包括空值与暴露开关。
    definitions = _repository_cli_defaults(config, repository)
    definitions.update(config.environment.global_variables)
    definitions.update(agent.environment)
    # Agent 提供复用默认值，当前仓库统一覆盖值、来源及暴露开关。
    definitions.update(repository.environment)
    # 执行器会复制 Agent 应用模型回退，必须按运行名称匹配。直接使用原配置的调用方可按身份识别。
    if repository.agent_environment:
        if agent_name is None:
            agent_name = next((name for name, item in config.agents.items() if item is agent), None)
        if agent_name is not None:
            definitions.update(repository.agent_environment.get(agent_name, {}))
    provider_token_names = {
        provider.token_env for provider in config.providers.values()
    }

    all_values: dict[str, str] = {}
    prompt_values: dict[str, str] = {}
    process_values: dict[str, str] = {}
    audit_values: dict[str, str] = {}
    secrets: list[str] = []
    for name, definition in definitions.items():
        value = _resolve_variable(definition)
        is_provider_credential = name in provider_token_names
        is_secret = bool(definition.secret) or is_provider_credential
        all_values[name] = value
        prompt_values[name] = value if definition.expose_to_prompt else ""
        if definition.expose_to_process:
            process_values[name] = value
        audit_values[name] = MASK if is_secret and value else value
        if is_secret and value:
            secrets.append(value)

    builtins = runtime_variables(
        repository,
        event,
        run_id,
        include_change_request=include_change_request,
        schedule=schedule,
    )
    all_values.update(builtins)
    prompt_values.update(builtins)
    process_values.update(builtins)
    audit_values.update(builtins)
    return ResolvedEnvironment(
        all_values=all_values,
        prompt_values=prompt_values,
        process_values=process_values,
        audit_values=audit_values,
        secret_values=tuple(sorted(set(secrets), key=len, reverse=True)),
    )


def resolve_repository_process_environment(
    config: AppConfig,
    repository: RepositoryConfig,
    run_id: str,
) -> ResolvedEnvironment:
    """为不隶属具体 Agent 或变更请求的仓库准备任务解析环境。"""

    definitions = _repository_cli_defaults(config, repository)
    definitions.update(config.environment.global_variables)
    definitions.update(repository.environment)
    provider_token_names = {
        provider.token_env for provider in config.providers.values()
    }

    all_values: dict[str, str] = {}
    prompt_values: dict[str, str] = {}
    process_values: dict[str, str] = {}
    audit_values: dict[str, str] = {}
    secrets: list[str] = []
    for name, definition in definitions.items():
        value = _resolve_variable(definition)
        is_provider_credential = name in provider_token_names
        is_secret = bool(definition.secret) or is_provider_credential
        all_values[name] = value
        prompt_values[name] = value if definition.expose_to_prompt else ""
        if definition.expose_to_process:
            process_values[name] = value
        audit_values[name] = MASK if is_secret and value else value
        if is_secret and value:
            secrets.append(value)

    builtins = {
        "REPOSITORY_ID": repository.id,
        "REPOSITORY_PROJECT": repository.project,
        "REPOSITORY_WORKSPACE": str(repository.workspace),
        "RUN_ID": run_id,
    }
    all_values.update(builtins)
    prompt_values.update(builtins)
    process_values.update(builtins)
    audit_values.update(builtins)
    return ResolvedEnvironment(
        all_values=all_values,
        prompt_values=prompt_values,
        process_values=process_values,
        audit_values=audit_values,
        secret_values=tuple(sorted(set(secrets), key=len, reverse=True)),
    )


def _normalize_prompt(template: str) -> str:
    """变量识别、工具选择和渲染共用旧式占位符转换规则。"""

    return TEMPLATE_PATTERN.sub(lambda match: "{{ " + match.group(1) + " }}", template)


def prompt_variable_names(template: str) -> list[str]:
    """按模板引用顺序列出可配置的外部变量，不读取变量值或渲染模板。"""

    try:
        syntax = PROMPT_TEMPLATE_ENVIRONMENT.parse(_normalize_prompt(template))
        external = meta.find_undeclared_variables(syntax) - RUNTIME_VARIABLE_NAMES
    except TemplateError as exc:
        # 文件可能含有私有内容，识别失败只返回行号。
        line = getattr(exc, "lineno", None)
        location = f"第 {line} 行" if line else ""
        raise PromptRenderError(f"请检查 Prompt {location}的模板语法") from exc
    except RecursionError as exc:
        raise PromptRenderError("Prompt 模板嵌套过深") from exc

    # Jinja 的外部变量集合会排除循环变量、宏参数和局部赋值，但不保留顺序。
    return list(dict.fromkeys(
        node.name for node in syntax.find_all(nodes.Name)
        if node.ctx == "load" and node.name in external
        and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", node.name)
    ))


def prompt_allows_ci_wait(template: str, values: dict[str, str]) -> bool:
    """使用审核开关的模板按实际模式裁剪等待工具，普通 Agent 保持原有能力。"""

    try:
        syntax = PROMPT_TEMPLATE_ENVIRONMENT.parse(_normalize_prompt(template))
    except TemplateError as exc:
        message = getattr(exc, "message", None) or str(exc)
        raise PromptRenderError(f"Prompt 模板渲染失败：{message}") from exc
    # 只识别可信模板中的真实变量引用，避免文字、注释或 Agent 改名影响工具目录。
    uses_review_mode = any(node.name == "REVIEW_AUTO_MERGE" for node in syntax.find_all(nodes.Name))
    return not uses_review_mode or _as_bool(values.get("REVIEW_AUTO_MERGE"))


def render_prompt(template: str, values: dict[str, str]) -> str:
    """使用沙盒 Jinja 渲染 Prompt，并兼容旧 `${{NAME}}` 语法。"""

    try:
        return PROMPT_TEMPLATE_ENVIRONMENT.from_string(_normalize_prompt(template)).render(values)
    except TemplateError as exc:
        message = getattr(exc, "message", None) or str(exc)
        raise PromptRenderError(f"Prompt 模板渲染失败：{message}") from exc


class SecretRedactor:
    """对文本和嵌套 JSON 数据执行确定性 Secret 替换。"""

    def __init__(self, secret_values: tuple[str, ...] | list[str]) -> None:
        self.secret_values = tuple(
            value for value in sorted(set(secret_values), key=len, reverse=True) if value
        )

    def text(self, value: str) -> str:
        """脱敏文本中的全部已知 Secret。"""

        redacted = value
        for secret in self.secret_values:
            redacted = redacted.replace(secret, MASK)
        return redacted

    def data(self, value: Any) -> Any:
        """递归脱敏可序列化对象。"""

        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.data(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.data(item) for item in value)
        if isinstance(value, dict):
            return {key: self.data(item) for key, item in value.items()}
        return value

    def json(self, value: Any) -> str:
        """脱敏后编码为 JSON。"""

        return json.dumps(self.data(value), ensure_ascii=False)


class StreamingRedactor:
    """日志按块处理时，保留可能横跨下一块的 Secret 前缀。"""

    def __init__(self, redactor: SecretRedactor) -> None:
        secrets = redactor.secret_values
        self.single_line = all("\n" not in secret for secret in secrets)
        self.pattern = re.compile("|".join(re.escape(s) for s in secrets)) if secrets else None
        self.overlap = max((len(s) for s in secrets), default=1) - 1
        self.pending = ""

    def feed(self, text: str, *, final: bool = False) -> str:
        """完整匹配可以跨过分界点，但不能把一部分明文提前写出。"""

        if not self.pattern:
            return text
        pending = self.pending + text
        cutoff = len(pending) if final else max(0, len(pending) - self.overlap)
        if self.single_line:
            # 单行凭据不会跨越换行符，低频的进度行也能及时发送。
            cutoff = max(cutoff, pending.rfind("\n") + 1)
        start = 0
        result = []
        for match in self.pattern.finditer(pending):
            if match.start() >= cutoff:
                break
            result.extend((pending[start:match.start()], MASK))
            start = match.end()
            cutoff = max(cutoff, start)
        result.append(pending[start:cutoff])
        self.pending = pending[cutoff:]
        return "".join(result)
