"""模型 Provider 选择、继承和运行快照解析。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .codex_settings import codex_home, read_user_inherited_settings, read_user_model
from .config import (
    DEFAULT_CONTEXT_WINDOW_TOKENS, AgentConfig, AppConfig, ModelProviderConfig, ModelSelectionConfig,
    TemporaryModelConfig,
)


class ModelProviderUnavailableError(RuntimeError):
    """表示有效模型 Provider 不存在、已停用或没有可解析模型。"""


@dataclass(frozen=True)
class ResolvedModelSelection:
    """一次 Agent 运行实际使用的 Provider 与模型。"""

    provider_id: str
    provider: ModelProviderConfig
    model: str | None
    model_source: str
    resolved_label: str
    reasoning_effort: str | None = None
    unresolved_reason: str | None = None
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    context_window_source: str = "system_default"


@dataclass(frozen=True)
class ResolvedModelPlan:
    """一次 Agent 运行按优先级展开后的去重模型候选链。"""

    selections: tuple[ResolvedModelSelection, ...]
    primary: ResolvedModelSelection
    agent_fallbacks: tuple[ResolvedModelSelection, ...]
    global_default: ResolvedModelSelection
    global_fallbacks: tuple[ResolvedModelSelection, ...]
    temporary_expires_at: str | None = None


def _resolve_provider_selection(
    config: AppConfig,
    *,
    provider_id: str,
    configured_model: str | None,
    configured_reasoning_effort: str | None = None,
    configured_context_window: int | None = None,
    context_window_source: str | None = None,
    source: str,
    require_enabled: bool,
) -> ResolvedModelSelection:
    """解析一个显式 Provider/模型节点，不读取其他 Agent 的覆盖。"""

    provider = config.model_providers.get(provider_id)
    if provider is None:
        raise ModelProviderUnavailableError(f"模型 Provider 不存在：{provider_id}")
    if require_enabled and not provider.enabled:
        raise ModelProviderUnavailableError(
            f"模型 Provider 已停用：{provider.display_name}（{provider_id}）"
        )

    if configured_model:
        model = configured_model
        model_source = source
    elif provider.default_model:
        model = provider.default_model
        model_source = "provider"
    elif provider.models:
        model = provider.models[0]
        model_source = "provider"
    else:
        model = None
        model_source = "provider_default"

    unresolved_reason: str | None = None
    if model is None and provider.driver == "codex_cli":
        runtime_model = config.runtime.codex.model
        user_model, error, _ = read_user_model(codex_home(config.runtime.codex_home))
        if runtime_model:
            model = runtime_model
            model_source = "runtime"
        elif user_model:
            model = user_model
            model_source = "codex_user"
        else:
            unresolved_reason = error or "Codex 配置和账号目录未给出具体默认模型"
    elif model is None:
        unresolved_reason = "Provider 未配置默认模型"

    concrete = model or f"暂未解析：{unresolved_reason}"
    if source == "temporary_global":
        model_source = source
        label = f"临时全局模型（{provider.display_name} / {concrete}）"
    elif source == "global":
        label = f"继承全局默认（{provider.display_name} / {concrete}）"
    elif source == "agent":
        label = f"{provider.display_name} / {concrete}"
    elif source == "agent_fallback":
        label = f"Agent 回退（{provider.display_name} / {concrete}）"
    elif source == "global_fallback":
        label = f"全局回退（{provider.display_name} / {concrete}）"
    else:
        label = f"{provider.display_name} / Provider 默认模型（{concrete}）"
    # 窗口与模型候选一同解析，所有驱动使用同一套显式配置和继承语义。
    if configured_context_window is not None:
        window = configured_context_window
        window_source = context_window_source or source
    elif provider.context_window_tokens is not None:
        window = provider.context_window_tokens
        window_source = f"provider:{provider_id}"
    else:
        window = DEFAULT_CONTEXT_WINDOW_TOKENS
        window_source = "system_default"
    return ResolvedModelSelection(
        provider_id=provider_id,
        provider=provider,
        model=model,
        model_source=model_source,
        resolved_label=label,
        reasoning_effort=configured_reasoning_effort,
        unresolved_reason=unresolved_reason,
        context_window_tokens=window,
        context_window_source=window_source,
    )


def supports_reasoning_effort(
    provider: ModelProviderConfig,
    model: str | None,
) -> bool:
    """判断最终 Provider/模型是否支持推理 effort。"""

    if not model:
        return False
    if provider.driver == "codex_cli":
        return True
    return provider.driver in {
        "openai_responses",
        "openai_chat_completions",
    } and model.strip().lower().startswith("gpt-")


def active_temporary_model(config: AppConfig, now: datetime | None = None) -> TemporaryModelConfig | None:
    """只在构建新运行时判断到期，停用的 Provider 不再接管全局首选。"""

    temporary = config.runtime.temporary_model
    if (temporary is not None and temporary.expires_at > (now or datetime.now(UTC))
            and config.model_providers[temporary.provider].enabled):
        return temporary
    return None


def _resolve_primary(
    config: AppConfig, agent: AgentConfig, temporary: TemporaryModelConfig | None, require_enabled: bool,
) -> ResolvedModelSelection:
    """显式指定模型或 Provider 的 Agent 不改变主模型和窗口继承来源。"""

    inherits = not (agent.model_provider or agent.model)
    default = temporary if inherits and temporary else config.runtime.default_model
    source = ("temporary_global" if temporary else "global") if inherits else ("agent" if agent.model else "provider")
    window = agent.context_window_tokens
    return _resolve_provider_selection(
        config,
        provider_id=agent.model_provider or default.provider,
        configured_model=default.model if inherits else agent.model,
        configured_context_window=default.context_window_tokens if inherits and window is None else window,
        context_window_source="agent" if window is not None else source,
        configured_reasoning_effort=default.reasoning_effort if inherits else None,
        source=source,
        require_enabled=require_enabled,
    )


def resolve_model_selection(
    config: AppConfig,
    agent: AgentConfig,
    *,
    require_enabled: bool = True,
) -> ResolvedModelSelection:
    """按 Agent、当前全局首选和 Provider 默认顺序解析有效模型。"""

    return _resolve_primary(config, agent, active_temporary_model(config), require_enabled)


def resolve_model_plan(
    config: AppConfig, agent: AgentConfig, *, now: datetime | None = None,
) -> ResolvedModelPlan:
    """启动时一次性确定临时项、常驻项和回退顺序，后续请求沿用同一计划。"""

    def resolve(item: ModelSelectionConfig, source: str) -> ResolvedModelSelection:
        """保留各节点自己的模型参数，不把临时项的设置带到后续回退。"""

        return _resolve_provider_selection(
            config, provider_id=item.provider, configured_model=item.model,
            configured_reasoning_effort=item.reasoning_effort,
            configured_context_window=item.context_window_tokens, source=source, require_enabled=False,
        )

    temporary = active_temporary_model(config, now)
    primary = _resolve_primary(config, agent, temporary, require_enabled=False)
    agent_fallbacks = tuple(resolve(item, "agent_fallback") for item in (agent.model_fallbacks or []))
    global_default = resolve(temporary or config.runtime.default_model, "temporary_global" if temporary else "global")
    global_fallbacks = tuple(resolve(item, "global_fallback") for item in config.runtime.default_model_fallbacks)
    if temporary:
        original = resolve(config.runtime.default_model, "global_fallback")
        global_fallbacks = (original,) + global_fallbacks

    candidates: list[ResolvedModelSelection] = []
    if temporary and not (agent.model_provider or agent.model):
        # 继承全局的 Agent 总是先回到常驻默认，再尝试自己的备用节点。
        ordered = (primary, global_fallbacks[0]) + agent_fallbacks + global_fallbacks[1:]
    else:
        ordered = (primary,) + agent_fallbacks + (global_default,) + global_fallbacks
    seen: set[tuple[str, str | None]] = set()
    for selection in ordered:
        identity = (selection.provider_id, selection.model)
        if identity in seen:
            continue
        seen.add(identity)
        candidates.append(selection)
    return ResolvedModelPlan(
        selections=tuple(candidates),
        primary=primary,
        agent_fallbacks=agent_fallbacks,
        global_default=global_default,
        global_fallbacks=global_fallbacks,
        temporary_expires_at=temporary.expires_at.isoformat() if temporary else None,
    )


def effective_agent_config(
    config: AppConfig,
    agent: AgentConfig,
    selection: ResolvedModelSelection,
) -> AgentConfig:
    """把 Provider 和全局默认折叠为 Runner 可直接使用的 Agent 配置。"""

    provider = selection.provider
    updates: dict[str, Any] = {
        "model_provider": selection.provider_id,
        "model": selection.model,
        "context_window_tokens": selection.context_window_tokens,
    }
    if supports_reasoning_effort(provider, selection.model):
        if selection.reasoning_effort:
            updates["model_reasoning_effort"] = selection.reasoning_effort
        elif agent.model_reasoning_effort is None and provider.model_reasoning_effort:
            updates["model_reasoning_effort"] = provider.model_reasoning_effort
    else:
        updates["model_reasoning_effort"] = None
    if agent.model_verbosity is None and provider.model_verbosity:
        updates["model_verbosity"] = provider.model_verbosity
    if agent.personality is None and provider.personality:
        updates["personality"] = provider.personality
    return agent.model_copy(update=updates)


def resolve_model_snapshot(
    config: AppConfig,
    agent: AgentConfig,
    configured_home: Path | None = None,
    plan: ResolvedModelPlan | None = None,
) -> dict[str, Any]:
    """执行器传入已确定的计划，避免跨越到期时刻后展示与执行不一致。"""

    plan = plan or resolve_model_plan(config, agent)
    selection = plan.selections[0]
    effective_agent = effective_agent_config(config, agent, selection)
    provider = selection.provider
    inherited, _ = read_user_inherited_settings(codex_home(configured_home))

    def inherited_value(key: str) -> str | None:
        item = inherited.get(key)
        value = item.get("value") if isinstance(item, dict) else None
        return str(value) if value is not None else None

    if effective_agent.model_reasoning_effort and supports_reasoning_effort(
        provider,
        selection.model,
    ):
        reasoning = effective_agent.model_reasoning_effort
        reasoning_source = (
            "model_selection"
            if selection.reasoning_effort
            else "agent"
            if agent.model_reasoning_effort
            else "provider"
        )
    elif provider.driver == "codex_cli":
        reasoning = (
            config.runtime.codex.model_reasoning_effort
            or inherited_value("model_reasoning_effort")
        )
        reasoning_source = (
            "runtime"
            if config.runtime.codex.model_reasoning_effort
            else "codex_user"
            if reasoning is not None
            else "codex_default"
        )
    else:
        reasoning = None
        reasoning_source = (
            "provider_default"
            if supports_reasoning_effort(provider, selection.model)
            else "unsupported"
            if selection.model
            else "provider_default"
        )

    if agent.fast_mode != "inherit":
        fast_mode = agent.fast_mode
        fast_source = "agent"
    elif provider.driver == "codex_cli":
        fast_mode = config.runtime.codex.fast_mode
        if fast_mode == "inherit":
            fast_mode = inherited_value("fast_mode") or "standard"
            fast_source = (
                "codex_user"
                if inherited_value("fast_mode") is not None
                else "codex_default"
            )
        else:
            fast_source = "runtime"
    else:
        fast_mode = "standard"
        fast_source = "provider_default"

    if effective_agent.model_verbosity:
        verbosity = effective_agent.model_verbosity
        verbosity_source = "agent" if agent.model_verbosity else "provider"
    elif provider.driver == "codex_cli":
        verbosity = (
            config.runtime.codex.model_verbosity
            or inherited_value("model_verbosity")
        )
        verbosity_source = (
            "runtime"
            if config.runtime.codex.model_verbosity
            else "codex_user"
            if verbosity is not None
            else "codex_default"
        )
    else:
        verbosity = None
        verbosity_source = "provider_default"

    snapshot = {
        "execution_mode": (
            config.runtime.codex.execution_mode
            if provider.driver == "codex_cli"
            else "model"
        ),
        "provider_id": selection.provider_id,
        "provider_name": provider.display_name,
        "provider_driver": provider.driver,
        "provider_enabled": provider.enabled,
        "model": selection.model,
        "model_source": selection.model_source,
        "resolved_label": selection.resolved_label,
        "context_window_tokens": selection.context_window_tokens,
        "context_window_source": selection.context_window_source,
        "unresolved_reason": selection.unresolved_reason,
        "reasoning_effort": reasoning,
        "reasoning_effort_source": reasoning_source,
        "fast_mode": fast_mode,
        "fast_mode_source": fast_source,
        "verbosity": verbosity,
        "verbosity_source": verbosity_source,
    }
    if plan.temporary_expires_at is not None:
        snapshot["temporary_model_expires_at"] = plan.temporary_expires_at
    snapshot["fallback_plan"] = [
        {
            "provider_id": item.provider_id,
            "provider_name": item.provider.display_name,
            "provider_driver": item.provider.driver,
            "provider_enabled": item.provider.enabled,
            "model": item.model,
            "model_source": item.model_source,
            "resolved_label": item.resolved_label,
            "context_window_tokens": item.context_window_tokens,
            "context_window_source": item.context_window_source,
            "reasoning_effort": (
                item.reasoning_effort
                if supports_reasoning_effort(item.provider, item.model)
                else None
            ),
            "reasoning_effort_source": (
                "model_selection"
                if item.reasoning_effort and supports_reasoning_effort(item.provider, item.model)
                else "unsupported"
                if item.model and not supports_reasoning_effort(item.provider, item.model)
                else "provider_default"
            ),
            "unresolved_reason": item.unresolved_reason,
        }
        for item in plan.selections
    ]
    snapshot["fallback_attempts"] = []
    snapshot["fallback_used"] = False
    return snapshot
