"""YAML 配置热加载、原子保存、Secret 占位合并和版本记录。"""

from __future__ import annotations

import copy
import os
import re
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from .builtin_agents import CI_DIAGNOSIS_AGENT
from .config import (
    AppConfig,
    ModelSelectionConfig,
    RepositoryConfig,
    BUILTIN_CODEX_CLI_PROVIDER_ID,
    document_environment_maps,
    load_config,
    normalize_model_provider_document,
    parse_config_data,
    protect_provider_credentials,
)
from .environment import MASK
from .state import StateStore
from .repository_migration import (
    has_pending_repository_migration,
    migrate_repository,
    recover_repository_migration,
)
from .repository_remote import project_identity, remote_changed
from .repository_sync import RepositorySync


class ConfigRevisionConflict(ValueError):
    """配置版本已经变化，当前修改不能安全合并。"""


def _apply_new_provider_credential_exposure_defaults(
    document: dict[str, Any],
    token_names: set[str],
) -> None:
    """让新成为 Provider Token 的同名变量采用凭据暴露默认值。"""

    if not token_names:
        return
    for environment_map in document_environment_maps(document):
        for name in token_names & environment_map.keys():
            definition = environment_map[name]
            if isinstance(definition, dict):
                definition = dict(definition)
            elif isinstance(definition, (str, int, float, bool)) or definition is None:
                definition = {"value": "" if definition is None else str(definition)}
            else:
                # 非法结构仍交给配置校验报告，不在保存过程中静默修正。
                continue
            definition["secret"] = True
            definition["expose_to_prompt"] = False
            definition["expose_to_process"] = True
            environment_map[name] = definition


class ConfigManager:
    """维护最后一版有效配置，并允许 UI 与手工编辑安全共存。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser().resolve()
        self._lock = threading.RLock()
        recover_repository_migration(self.path)
        self._config = load_config(self.path)
        self._mtime_ns = self.path.stat().st_mtime_ns
        self.last_error: str | None = None
        self.store = StateStore(self._config.database.path)
        self.store.initialize()
        self._record_version(self._config, "startup")

    @property
    def config(self) -> AppConfig:
        """返回当前最后一版有效配置。"""

        # 写入方在持锁完成校验及持久化后整体替换引用。读取快照无需等待其他仓库的网络操作。
        return self._config

    def _read_raw(self) -> dict[str, Any]:
        """读取 YAML 原始结构并保持相对路径。"""

        with self.path.open("r", encoding="utf-8") as file:
            raw = yaml.safe_load(file) or {}
        if not isinstance(raw, dict):
            raise ValueError("配置文件顶层必须是对象")
        return normalize_model_provider_document(raw)

    @staticmethod
    def _mask_secrets(value: Any) -> Any:
        """递归隐藏环境变量对象中的字面 Secret。"""

        if isinstance(value, list):
            return [ConfigManager._mask_secrets(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {
            key: ConfigManager._mask_secrets(item)
            for key, item in value.items()
        }
        if result.get("secret") is True and "value" in result and result["value"]:
            result["value"] = MASK
        return result

    @staticmethod
    def _merge_masked(incoming: Any, current: Any) -> Any:
        """将 UI 未修改的 Secret 占位符还原为当前值。"""

        if incoming == MASK:
            return copy.deepcopy(current)
        if isinstance(incoming, list) and isinstance(current, list):
            # 仓库、规则等有稳定标识的列表按标识合并，避免 UI 重排后 Secret 串位。
            for identity in ("id", "name"):
                if (
                    all(isinstance(item, dict) and identity in item for item in incoming)
                    and all(isinstance(item, dict) and identity in item for item in current)
                ):
                    current_by_identity = {item[identity]: item for item in current}
                    return [
                        ConfigManager._merge_masked(
                            item,
                            current_by_identity.get(item[identity]),
                        )
                        for item in incoming
                    ]
            return [
                ConfigManager._merge_masked(item, current[index] if index < len(current) else None)
                for index, item in enumerate(incoming)
            ]
        if isinstance(incoming, dict) and isinstance(current, dict):
            return {
                key: ConfigManager._merge_masked(item, current.get(key))
                for key, item in incoming.items()
            }
        return copy.deepcopy(incoming)

    def document(self, *, mask_secrets: bool = True) -> dict[str, Any]:
        """返回 UI 使用的原始配置结构。"""

        with self._lock:
            raw = protect_provider_credentials(self._read_raw())
        return self._mask_secrets(raw) if mask_secrets else raw

    def document_snapshot(self) -> dict[str, Any]:
        """同一把锁内取得版本与脱敏文档，避免并发保存使两者错位。"""

        with self._lock:
            return {"revision": self._config.revision, "document": self.document()}

    def _record_version(self, config: AppConfig, source: str) -> None:
        """只保存脱敏后的配置历史。"""

        protected = protect_provider_credentials(self._read_raw())
        masked = self._mask_secrets(protected)
        content = yaml.safe_dump(masked, allow_unicode=True, sort_keys=False)
        self.store.save_config_version(config.revision, content, source)

    @staticmethod
    def recover_historical_config(
        config_path: Path, content: str, revision: str,
    ) -> AppConfig | None:
        """仅在能校验原始版本时，使用当前字面凭据还原历史占位。"""

        raw = yaml.safe_load(content)
        if MASK not in content:
            return parse_config_data(raw, config_path)
        with config_path.open("r", encoding="utf-8") as file:
            current = protect_provider_credentials(normalize_model_provider_document(yaml.safe_load(file) or {}))
        historical = parse_config_data(ConfigManager._merge_masked(raw, current), config_path)
        return historical if historical.revision == revision else None

    def validate(self, document: dict[str, Any]) -> AppConfig:
        """合并 Secret 占位并执行完整配置校验。"""

        current = protect_provider_credentials(self._read_raw())
        incoming = protect_provider_credentials(document)
        merged = protect_provider_credentials(self._merge_masked(incoming, current))
        # 旧客户端可能不认识内置模板版本，不能因此重新补回已删除的 Agent。
        merged["builtin_agents_version"] = current.get("builtin_agents_version", 1)
        return parse_config_data(merged, self.path)

    def save(
        self, document: dict[str, Any], *, source: str = "ui", expected_revision: str | None = None,
    ) -> AppConfig:
        """校验后在同目录原子替换 YAML，并更新有效配置。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            # 浏览器提交基准版本，必须在合并脱敏值和写文件前完成比较。
            if expected_revision is not None:
                self._assert_revision(current_raw, expected_revision)
            incoming = protect_provider_credentials(document)
            merged = protect_provider_credentials(
                self._merge_masked(incoming, current_raw)
            )
            merged["builtin_agents_version"] = current_raw.get("builtin_agents_version", 1)
            # 全量保存没有原仓库身份和维护窗口，目录变更必须走单仓库迁移入口。
            old_config = parse_config_data(current_raw, self.path)
            next_config = parse_config_data(merged, self.path)
            previous = old_config.repository_map()
            following = next_config.repository_map()
            for key in previous.keys() & following.keys():
                if (remote_changed(previous[key], following[key])
                        or project_identity(old_config, previous[key]) != project_identity(next_config, following[key])):
                    raise ValueError("修改仓库远端请进入仓库详情单独保存，以便同步 Git 和隔离旧项目")
            if any(
                previous[key].workspace != following[key].workspace
                for key in previous.keys() & following.keys()
            ):
                raise ValueError(
                    "修改仓库目录请进入仓库详情单独保存，以便安全迁移已有文件"
                )
            if (
                previous.keys() - following.keys()
                and following.keys() - previous.keys()
            ):
                raise ValueError("修改仓库 ID 请进入仓库详情单独保存，以便迁移历史关联")
            return self._persist_locked(merged, source=source)

    def save_agent(
        self,
        *,
        expected_revision: str,
        name: str,
        agent: dict[str, Any],
        original_name: str | None = None,
        source: str = "ui-agent",
    ) -> AppConfig:
        """基于最新配置原子创建或更新一个 Agent。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            next_name = name.strip()
            if not next_name:
                raise ValueError("Agent 名称不能为空")
            agents = current_raw.get("agents", {})
            if not isinstance(agents, dict):
                raise ValueError("agents 配置必须是对象")
            current_name = original_name.strip() if original_name is not None else None
            if current_name is None:
                if next_name in agents:
                    raise ValueError(f"Agent 已存在：{next_name}")
            else:
                if current_name not in agents:
                    raise ValueError(f"Agent 不存在：{current_name}")
                if next_name != current_name and next_name in agents:
                    raise ValueError(f"Agent 已存在：{next_name}")

            document = copy.deepcopy(current_raw)
            next_agents: dict[str, Any] = {}
            for agent_name, value in agents.items():
                if current_name is not None and agent_name == current_name:
                    next_agents[next_name] = copy.deepcopy(agent)
                    continue
                next_agents[agent_name] = copy.deepcopy(value)
            if current_name is None:
                next_agents[next_name] = copy.deepcopy(agent)

            if current_name is not None and current_name != next_name:
                for repository in document.get("repositories", []):
                    # 仓库中的两类独立配置都跟随 Agent 改名。
                    for field in ("agent_skills", "agent_environment"):
                        assignments = repository.get(field, {})
                        if current_name in assignments:
                            assignments[next_name] = assignments.pop(current_name)
                    preflight = repository.setdefault("preflight", {})
                    if preflight.get("failure_diagnosis_agent", CI_DIAGNOSIS_AGENT) == current_name:
                        preflight["failure_diagnosis_agent"] = next_name
                for value in next_agents.values():
                    if not isinstance(value, dict):
                        continue
                    allowed = value.get("allowed_sub_agents")
                    if isinstance(allowed, list):
                        value["allowed_sub_agents"] = [
                            next_name if item == current_name else item
                            for item in allowed
                        ]
                for rule in document.get("rules", []):
                    if (
                        not isinstance(rule, dict)
                        or not isinstance(rule.get("agents"), list)
                    ):
                        continue
                    rule["agents"] = [
                        next_name if item == current_name else item
                        for item in rule["agents"]
                    ]
                for rule in document.get("scheduled_rules", []):
                    if (
                        not isinstance(rule, dict)
                        or not isinstance(rule.get("agents"), list)
                    ):
                        continue
                    rule["agents"] = [
                        next_name if item == current_name else item
                        for item in rule["agents"]
                    ]
            document["agents"] = next_agents
            merged = protect_provider_credentials(
                self._merge_masked(document, current_raw)
            )
            return self._persist_locked(merged, source=source)

    def delete_agent(
        self,
        *,
        expected_revision: str,
        name: str,
        source: str = "ui-agent-delete",
    ) -> AppConfig:
        """删除一个 Agent，并同步清理规则和 sub-agent 引用。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            agents = current_raw.get("agents", {})
            if not isinstance(agents, dict) or name not in agents:
                raise ValueError(f"Agent 不存在：{name}")
            referencing_schedules = [
                str(rule.get("name", ""))
                for rule in current_raw.get("scheduled_rules", [])
                if isinstance(rule, dict)
                and isinstance(rule.get("agents"), list)
                and name in rule["agents"]
            ]
            if referencing_schedules:
                raise ValueError(
                    f"Agent {name} 仍被定时规则引用：{referencing_schedules}"
                )

            document = copy.deepcopy(current_raw)
            next_agents = {
                agent_name: copy.deepcopy(value)
                for agent_name, value in agents.items()
                if agent_name != name
            }
            for repository in document.get("repositories", []):
                for field in ("agent_skills", "agent_environment"):
                    repository.get(field, {}).pop(name, None)
            for value in next_agents.values():
                if not isinstance(value, dict):
                    continue
                allowed = value.get("allowed_sub_agents")
                if isinstance(allowed, list):
                    value["allowed_sub_agents"] = [
                        item for item in allowed if item != name
                    ]
            for rule in document.get("rules", []):
                if (
                    not isinstance(rule, dict)
                    or not isinstance(rule.get("agents"), list)
                ):
                    continue
                rule["agents"] = [item for item in rule["agents"] if item != name]
            document["agents"] = next_agents
            return self._persist_locked(document, source=source)

    def save_rule(
        self,
        *,
        expected_revision: str,
        name: str,
        rule: dict[str, Any],
        original_name: str | None = None,
        source: str = "ui-rule",
    ) -> AppConfig:
        """基于最新配置原子创建或更新一条触发规则。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            next_name = name.strip()
            if not next_name:
                raise ValueError("规则名称不能为空")
            rules = current_raw.get("rules", [])
            if not isinstance(rules, list):
                raise ValueError("rules 配置必须是数组")
            if not all(isinstance(item, dict) for item in rules):
                raise ValueError("rules 中的每一项都必须是对象")

            current_name = original_name.strip() if original_name is not None else None
            rule_names = [str(item.get("name", "")) for item in rules]
            if current_name is None:
                if next_name in rule_names:
                    raise ValueError(f"规则已存在：{next_name}")
                target_index = len(rules)
            else:
                if current_name not in rule_names:
                    raise ValueError(f"规则不存在：{current_name}")
                if next_name != current_name and next_name in rule_names:
                    raise ValueError(f"规则已存在：{next_name}")
                target_index = rule_names.index(current_name)

            next_rule = copy.deepcopy(rule)
            next_rule["name"] = next_name
            next_rules = [copy.deepcopy(item) for item in rules]
            if current_name is None:
                next_rules.append(next_rule)
            else:
                # 保留原数组位置，避免修改单条规则时改变匹配顺序。
                next_rules[target_index] = next_rule

            document = copy.deepcopy(current_raw)
            document["rules"] = next_rules
            merged = protect_provider_credentials(
                self._merge_masked(document, current_raw)
            )
            return self._persist_locked(merged, source=source)

    def delete_rule(
        self,
        *,
        expected_revision: str,
        name: str,
        source: str = "ui-rule-delete",
    ) -> AppConfig:
        """基于最新配置原子删除一条触发规则。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            rules = current_raw.get("rules", [])
            if not isinstance(rules, list):
                raise ValueError("rules 配置必须是数组")
            if not any(
                isinstance(item, dict) and item.get("name") == name
                for item in rules
            ):
                raise ValueError(f"规则不存在：{name}")

            document = copy.deepcopy(current_raw)
            document["rules"] = [
                copy.deepcopy(item)
                for item in rules
                if not (isinstance(item, dict) and item.get("name") == name)
            ]
            return self._persist_locked(document, source=source)

    def save_scheduled_rule(
        self,
        *,
        expected_revision: str,
        name: str,
        rule: dict[str, Any],
        original_name: str | None = None,
        source: str = "ui-scheduled-rule",
    ) -> AppConfig:
        """基于最新配置原子创建或更新一条定时触发规则。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            next_name = name.strip()
            if not next_name:
                raise ValueError("定时规则名称不能为空")
            rules = current_raw.get("scheduled_rules", [])
            if not isinstance(rules, list):
                raise ValueError("scheduled_rules 配置必须是数组")
            if not all(isinstance(item, dict) for item in rules):
                raise ValueError("scheduled_rules 中的每一项都必须是对象")

            current_name = original_name.strip() if original_name is not None else None
            rule_names = [str(item.get("name", "")) for item in rules]
            if current_name is None:
                if next_name in rule_names:
                    raise ValueError(f"定时规则已存在：{next_name}")
                target_index = len(rules)
            else:
                if current_name not in rule_names:
                    raise ValueError(f"定时规则不存在：{current_name}")
                if next_name != current_name and next_name in rule_names:
                    raise ValueError(f"定时规则已存在：{next_name}")
                target_index = rule_names.index(current_name)

            next_rule = copy.deepcopy(rule)
            next_rule["name"] = next_name
            next_rules = [copy.deepcopy(item) for item in rules]
            if current_name is None:
                next_rules.append(next_rule)
            else:
                next_rules[target_index] = next_rule
            document = copy.deepcopy(current_raw)
            document["scheduled_rules"] = next_rules
            merged = protect_provider_credentials(
                self._merge_masked(document, current_raw)
            )
            return self._persist_locked(merged, source=source)

    def delete_scheduled_rule(
        self,
        *,
        expected_revision: str,
        name: str,
        source: str = "ui-scheduled-rule-delete",
    ) -> AppConfig:
        """基于最新配置原子删除一条定时触发规则。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            rules = current_raw.get("scheduled_rules", [])
            if not isinstance(rules, list):
                raise ValueError("scheduled_rules 配置必须是数组")
            if not any(
                isinstance(item, dict) and item.get("name") == name
                for item in rules
            ):
                raise ValueError(f"定时规则不存在：{name}")
            document = copy.deepcopy(current_raw)
            document["scheduled_rules"] = [
                copy.deepcopy(item)
                for item in rules
                if not (isinstance(item, dict) and item.get("name") == name)
            ]
            return self._persist_locked(document, source=source)

    def save_provider(
        self,
        *,
        expected_revision: str,
        name: str,
        provider: dict[str, Any],
        original_name: str | None = None,
        source: str = "ui-provider",
    ) -> AppConfig:
        """基于最新配置原子创建或更新一个平台连接。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            next_name = name.strip()
            if not next_name:
                raise ValueError("平台连接名称不能为空")
            providers = current_raw.get("providers", {})
            if not isinstance(providers, dict):
                raise ValueError("providers 配置必须是对象")
            if not all(isinstance(item, dict) for item in providers.values()):
                raise ValueError("providers 中的每一项都必须是对象")
            previous_token_names = {
                str(item.get("token_env"))
                for item in providers.values()
                if item.get("token_env")
            }

            current_name = original_name.strip() if original_name is not None else None
            if current_name is None:
                if next_name in providers:
                    raise ValueError(f"平台连接已存在：{next_name}")
            else:
                if current_name not in providers:
                    raise ValueError(f"平台连接不存在：{current_name}")
                if next_name != current_name and next_name in providers:
                    raise ValueError(f"平台连接已存在：{next_name}")

            next_providers: dict[str, Any] = {}
            for provider_name, value in providers.items():
                if current_name is not None and provider_name == current_name:
                    next_providers[next_name] = copy.deepcopy(provider)
                    continue
                next_providers[provider_name] = copy.deepcopy(value)
            if current_name is None:
                next_providers[next_name] = copy.deepcopy(provider)

            document = copy.deepcopy(current_raw)
            document["providers"] = next_providers
            next_token_names = {
                str(item.get("token_env"))
                for item in next_providers.values()
                if isinstance(item, dict) and item.get("token_env")
            }
            _apply_new_provider_credential_exposure_defaults(
                document,
                next_token_names - previous_token_names,
            )
            if current_name is not None and current_name != next_name:
                for repository in document.get("repositories", []):
                    if (
                        isinstance(repository, dict)
                        and repository.get("provider") == current_name
                    ):
                        repository["provider"] = next_name
            # 已在使用的连接不能原地换站，否则所有仓库的扫描与本地 origin 会脱节。
            if current_name and any(r.provider == current_name for r in self.config.repositories):
                old_provider = self.config.providers[current_name]
                if (old_provider.kind != provider.get("kind")
                        or old_provider.base_url.rstrip("/") != str(provider.get("base_url", "")).rstrip("/")):
                    raise ValueError("平台连接正在使用，请新增目标连接后在仓库详情切换远端")
            merged = protect_provider_credentials(
                self._merge_masked(document, current_raw)
            )
            return self._persist_locked(merged, source=source)

    def delete_provider(
        self,
        *,
        expected_revision: str,
        name: str,
        source: str = "ui-provider-delete",
    ) -> AppConfig:
        """删除未被仓库引用的平台连接。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            providers = current_raw.get("providers", {})
            if not isinstance(providers, dict) or name not in providers:
                raise ValueError(f"平台连接不存在：{name}")
            referenced_repositories = [
                str(repository.get("id", ""))
                for repository in current_raw.get("repositories", [])
                if isinstance(repository, dict)
                and repository.get("provider") == name
            ]
            if referenced_repositories:
                raise ValueError(
                    f"平台连接 {name} 仍被仓库引用：{referenced_repositories}"
                )

            document = copy.deepcopy(current_raw)
            document["providers"] = {
                provider_name: copy.deepcopy(value)
                for provider_name, value in providers.items()
                if provider_name != name
            }
            return self._persist_locked(document, source=source)

    def change_temporary_model(
        self, *, expected_revision: str, action: str, selection: ModelSelectionConfig | None,
        duration_hours: int | None, expires_at: datetime | None,
    ) -> AppConfig:
        """只改临时项。有效时长从持锁保存时起算，延长则从原到期时间起算。"""

        with self._lock:
            document = protect_provider_credentials(self._read_raw())
            self._assert_revision(document, expected_revision)
            runtime = document.setdefault("runtime", {})
            now = datetime.now(UTC)
            if action == "end":
                if selection is not None or duration_hours is not None or expires_at is not None:
                    raise ValueError("结束临时模型时无需提交其他设置")
                runtime.pop("temporary_model", None)
            else:
                current = parse_config_data(document, self.path)
                start = now
                if action == "extend":
                    if selection is not None or expires_at is not None or duration_hours is None:
                        raise ValueError("延长有效期只需提供增加的时长")
                    selection = current.runtime.temporary_model
                    if selection is None or selection.expires_at <= now:
                        raise ValueError("临时全局模型已到期，请重新设置")
                    start = selection.expires_at.astimezone(UTC)
                elif action != "set" or selection is None:
                    raise ValueError("请选择临时全局模型")
                if (duration_hours is None) == (expires_at is None):
                    raise ValueError("请选择有效时长或截止时间中的一种")
                if duration_hours is not None:
                    try:
                        expires_at = start + timedelta(hours=duration_hours)
                    except OverflowError:
                        raise ValueError("有效时长超出可用日期范围") from None
                if expires_at is None or expires_at <= now:
                    raise ValueError("截止时间必须晚于当前时间")
                provider = current.model_providers.get(selection.provider)
                if not provider or not provider.enabled:
                    raise ValueError("请选择已启用的模型 Provider")
                # 拷贝节点参数，后续调整回退列表不会改变临时首选或重置有效期。
                runtime["temporary_model"] = {
                    **selection.model_dump(mode="json", exclude_none=True),
                    "expires_at": expires_at.astimezone(UTC).isoformat(),
                }
            return self._persist_locked(document, source="ui-temporary-model")

    def save_model_provider(
        self,
        *,
        expected_revision: str,
        provider_id: str,
        provider: dict[str, Any],
        codex_runtime: dict[str, Any] | None = None,
        source: str = "ui-model-provider",
    ) -> AppConfig:
        """基于最新配置创建或更新一个模型 Provider。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            normalized_id = provider_id.strip()
            if not normalized_id:
                raise ValueError("模型 Provider ID 不能为空")
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", normalized_id) is None:
                raise ValueError(
                    "模型 Provider ID 只能包含字母、数字、点、下划线和短横线，"
                    "且必须以字母开头"
                )
            model_providers = current_raw.get("model_providers", {})
            if not isinstance(model_providers, dict):
                raise ValueError("model_providers 配置必须是对象")
            next_provider = copy.deepcopy(provider)
            if normalized_id == BUILTIN_CODEX_CLI_PROVIDER_ID:
                existing = model_providers.get(normalized_id)
                if not isinstance(existing, dict):
                    raise ValueError("内置 Codex CLI Provider 不存在")
                if next_provider.get("driver") != "codex_cli":
                    raise ValueError("内置 Codex CLI Provider 不允许改变驱动类型")
            elif codex_runtime is not None:
                raise ValueError("只有内置 Codex CLI Provider 可以更新 Codex 运行参数")

            document = copy.deepcopy(current_raw)
            document["model_providers"] = {
                **copy.deepcopy(model_providers),
                normalized_id: next_provider,
            }
            if codex_runtime is not None:
                runtime = document.setdefault("runtime", {})
                if not isinstance(runtime, dict):
                    raise ValueError("runtime 配置必须是对象")
                allowed_keys = {
                    "codex_binary",
                    "codex_home",
                    "expected_codex_version",
                    "inherit_user_mcp_servers",
                    "allowed_user_mcp_servers",
                    "codex",
                }
                unknown_keys = sorted(set(codex_runtime) - allowed_keys)
                if unknown_keys:
                    raise ValueError(f"Codex Provider 运行参数包含未知字段：{unknown_keys}")
                for key, value in codex_runtime.items():
                    if value is None:
                        runtime.pop(key, None)
                    else:
                        runtime[key] = copy.deepcopy(value)
            return self._persist_locked(document, source=source)

    def delete_model_provider(
        self,
        *,
        expected_revision: str,
        provider_id: str,
        source: str = "ui-model-provider-delete",
    ) -> AppConfig:
        """删除外部模型 Provider，并原子迁移默认模型和 Agent 引用。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            normalized_id = provider_id.strip()
            if normalized_id == BUILTIN_CODEX_CLI_PROVIDER_ID:
                raise ValueError("内置 Codex CLI Provider 不允许删除")
            model_providers = current_raw.get("model_providers", {})
            if not isinstance(model_providers, dict) or normalized_id not in model_providers:
                raise ValueError(f"模型 Provider 不存在：{normalized_id}")

            document = copy.deepcopy(current_raw)
            document["model_providers"] = {
                key: copy.deepcopy(value)
                for key, value in model_providers.items()
                if key != normalized_id
            }
            runtime = document.setdefault("runtime", {})
            default_model = runtime.get("default_model") if isinstance(runtime, dict) else None
            if (
                isinstance(default_model, dict)
                and default_model.get("provider") == normalized_id
            ):
                runtime["default_model"] = {
                    "provider": BUILTIN_CODEX_CLI_PROVIDER_ID,
                }
            agents = document.get("agents", {})
            if isinstance(agents, dict):
                for agent in agents.values():
                    if not isinstance(agent, dict):
                        continue
                    if agent.get("model_provider") == normalized_id:
                        agent.pop("model_provider", None)
                        agent.pop("model", None)
                    fallbacks = agent.get("model_fallbacks")
                    if isinstance(fallbacks, list):
                        agent["model_fallbacks"] = [
                            item
                            for item in fallbacks
                            if not (
                                isinstance(item, dict)
                                and item.get("provider") == normalized_id
                            )
                        ]
            if isinstance(runtime, dict):
                temporary = runtime.get("temporary_model")
                if isinstance(temporary, dict) and temporary.get("provider") == normalized_id:
                    runtime.pop("temporary_model")
                fallbacks = runtime.get("default_model_fallbacks")
                if isinstance(fallbacks, list):
                    runtime["default_model_fallbacks"] = [
                        item
                        for item in fallbacks
                        if not (
                            isinstance(item, dict)
                            and item.get("provider") == normalized_id
                        )
                    ]
            return self._persist_locked(document, source=source)

    def save_repository(
        self,
        *,
        expected_revision: str,
        repository_id: str,
        repository: dict[str, Any],
        original_id: str | None = None,
        source: str = "ui-repository",
        sync: RepositorySync | None = None,
    ) -> AppConfig:
        """基于最新配置原子创建或更新一个仓库。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            next_id = repository_id.strip()
            if not next_id:
                raise ValueError("仓库 ID 不能为空")
            repositories = current_raw.get("repositories", [])
            if not isinstance(repositories, list):
                raise ValueError("repositories 配置必须是数组")
            if not all(isinstance(item, dict) for item in repositories):
                raise ValueError("repositories 中的每一项都必须是对象")

            current_id = original_id.strip() if original_id is not None else None
            repository_ids = [str(item.get("id", "")) for item in repositories]
            if current_id is None:
                if next_id in repository_ids:
                    raise ValueError(f"仓库已存在：{next_id}")
                target_index = len(repositories)
            else:
                if current_id not in repository_ids:
                    raise ValueError(f"仓库不存在：{current_id}")
                if next_id != current_id and next_id in repository_ids:
                    raise ValueError(f"仓库已存在：{next_id}")
                target_index = repository_ids.index(current_id)

            if current_id != next_id and (
                next_id in {".", ".."}
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', next_id)
                or next_id.endswith(".")
                or next_id.split(".", 1)[0].upper()
                in {
                    "CON",
                    "PRN",
                    "AUX",
                    "NUL",
                    *[f"COM{i}" for i in range(1, 10)],
                    *[f"LPT{i}" for i in range(1, 10)],
                }
            ):
                raise ValueError("仓库 ID 不能包含路径分隔符或文件名非法字符")
            # 先按原仓库还原 Secret，再变更身份，防止脱敏占位失去匹配对象。
            next_repository = self._merge_masked(
                repository,
                repositories[target_index] if current_id is not None else {},
            )
            next_repository["id"] = next_id
            name = str(next_repository.get("display_name") or "").strip()
            next_repository["display_name"] = name or None
            next_repositories = [copy.deepcopy(item) for item in repositories]
            if current_id is None:
                next_repositories.append(next_repository)
            else:
                # 保留仓库数组位置，避免局部保存造成无意义的配置重排。
                next_repositories[target_index] = next_repository

            document = copy.deepcopy(current_raw)
            document["repositories"] = next_repositories
            old_config = parse_config_data(current_raw, self.path)
            if current_id is not None and current_id != next_id:
                old_repository = old_config.repository_map()[current_id]
                requested = Path(str(next_repository.get("workspace", ""))).expanduser()
                absolute = (
                    requested
                    if requested.is_absolute()
                    else self.path.parent / requested
                )
                if absolute.resolve() == old_repository.workspace:
                    next_repository["workspace"] = str(requested.parent / next_id)
                for rule in [
                    *document.get("rules", []),
                    *document.get("scheduled_rules", []),
                ]:
                    if isinstance(rule.get("repositories"), list):
                        rule["repositories"] = [
                            next_id if item == current_id else item
                            for item in rule["repositories"]
                        ]
                    # 精确仓库条件也是引用，不能仅更新可视化仓库列表。
                    for key, value in rule.get("conditions", {}).items():
                        field, _, operator = key.partition("__")
                        if operator in {"", "ne", "in", "not_in"} and field in {
                            "repository_id",
                            "old.repository_id",
                            "new.repository_id",
                            "current.repository_id",
                        }:
                            rule["conditions"][key] = (
                                [
                                    next_id if item == current_id else item
                                    for item in value
                                ]
                                if isinstance(value, list)
                                else next_id
                                if value == current_id
                                else value
                            )
            merged = protect_provider_credentials(
                self._merge_masked(document, current_raw)
            )
            next_config = parse_config_data(merged, self.path)
            if current_id is not None:
                old_repository = old_config.repository_map()[current_id]
                new_repository = next_config.repository_map()[next_id]
                relocating = old_repository.id != new_repository.id or old_repository.workspace != new_repository.workspace
                switching = remote_changed(old_repository, new_repository)
                if relocating or switching:
                    if relocating and switching:
                        raise ValueError(
                            "迁移 ID 或目录时请保持平台连接和远端项目不变，分开保存"
                        )
                    return self._save_migration(
                        old_config, next_config, old_repository, new_repository, repositories[target_index],
                        next_repository, merged, source=source, switching=switching, sync=sync,
                    )
            return self._persist_locked(merged, source=source)

    def _save_migration(
        self, old_config: AppConfig, next_config: AppConfig, old_repository: RepositoryConfig,
        new_repository: RepositoryConfig, old_raw: dict[str, Any], new_raw: dict[str, Any],
        merged: dict[str, Any], *, source: str, switching: bool, sync: RepositorySync | None = None,
    ) -> AppConfig:
        """单仓库编辑和向导切换远端共用目录、配置与恢复保护。"""

        if next_config.database.path != self._config.database.path:
            raise ValueError("后台运行期间不允许修改 database.path")
        for item in (old_raw, new_raw):
            raw_path = Path(str(item["workspace"])).expanduser()
            raw_path = (
                raw_path
                if raw_path.is_absolute()
                else self.path.parent / raw_path
            )
            if raw_path.is_symlink():
                raise ValueError("迁移的基础目录不能是符号链接")
        migrate_repository(
            config_path=self.path,
            store=self.store,
            config=old_config,
            old=old_repository,
            new=new_repository,
            content=yaml.safe_dump(
                merged, allow_unicode=True, sort_keys=False
            ).encode(),
            revision=next_config.revision,
            masked_content=yaml.safe_dump(
                self._mask_secrets(merged),
                allow_unicode=True,
                sort_keys=False,
            ),
            source=source,
            remote_config=next_config if switching else None,
            sync=sync,
        )
        self._config = next_config
        self._mtime_ns = self.path.stat().st_mtime_ns
        self.last_error = None
        return next_config

    def delete_repository(
        self,
        *,
        expected_revision: str,
        repository_id: str,
        source: str = "ui-repository-delete",
    ) -> AppConfig:
        """删除未被触发规则显式引用的仓库配置。"""

        with self._lock:
            current_raw = protect_provider_credentials(self._read_raw())
            self._assert_revision(current_raw, expected_revision)
            repositories = current_raw.get("repositories", [])
            if not isinstance(repositories, list) or not any(
                isinstance(item, dict) and item.get("id") == repository_id
                for item in repositories
            ):
                raise ValueError(f"仓库不存在：{repository_id}")
            referencing_rules = [
                str(rule.get("name", ""))
                for rule in current_raw.get("rules", [])
                if isinstance(rule, dict)
                and isinstance(rule.get("repositories"), list)
                and repository_id in rule["repositories"]
            ]
            if referencing_rules:
                raise ValueError(
                    f"仓库 {repository_id} 仍被触发规则引用：{referencing_rules}"
                )
            referencing_schedules = [
                str(rule.get("name", ""))
                for rule in current_raw.get("scheduled_rules", [])
                if isinstance(rule, dict)
                and isinstance(rule.get("repositories"), list)
                and repository_id in rule["repositories"]
            ]
            if referencing_schedules:
                raise ValueError(
                    f"仓库 {repository_id} 仍被定时规则引用："
                    f"{referencing_schedules}"
                )

            document = copy.deepcopy(current_raw)
            document["repositories"] = [
                copy.deepcopy(item)
                for item in repositories
                if not (isinstance(item, dict) and item.get("id") == repository_id)
            ]
            return self._persist_locked(document, source=source)

    def prepare_setup(self, request: Any, *, persist: bool = False) -> tuple[AppConfig, str]:
        """在同一配置锁内构造并验证向导；确认时一次原子提交全部变更。"""

        from .quick_setup import build_setup_document

        with self._lock:
            current = protect_provider_credentials(self._read_raw())
            self._assert_revision(current, request.revision)
            document, repository_id = build_setup_document(current, request, self.path)
            # 向导不会改变项目身份，但可在更新已有仓库时切换 SSH 与 HTTPS。
            if persist and request.existing_repository_id:
                old_config = parse_config_data(current, self.path)
                next_config = parse_config_data(document, self.path)
                old = old_config.repository_map()[repository_id]
                new = next_config.repository_map()[repository_id]
                if old.workspace.exists() and remote_changed(old, new):
                    previous = next(r for r in current["repositories"] if r["id"] == repository_id)
                    following = next(r for r in document["repositories"] if r["id"] == repository_id)
                    return self._save_migration(
                        old_config, next_config, old, new, previous, following, document,
                        source="ui-quick-setup", switching=True,
                    ), repository_id
            config = (
                self._persist_locked(document, source="ui-quick-setup")
                if persist else parse_config_data(document, self.path)
            )
            return config, repository_id

    def _assert_revision(
        self,
        current_raw: dict[str, Any],
        expected_revision: str,
    ) -> None:
        """确认保存仍基于管理员打开编辑器时的配置版本。"""

        current_revision = parse_config_data(current_raw, self.path).revision
        if current_revision != expected_revision:
            raise ConfigRevisionConflict(
                "配置已经被其他操作更新，请重新加载后再编辑"
            )

    def _persist_locked(
        self,
        document: dict[str, Any],
        *,
        source: str,
    ) -> AppConfig:
        """在已经持有配置锁时校验并原子写入配置。"""

        if has_pending_repository_migration(self.path):
            raise ValueError("仓库迁移尚未恢复，请重启服务完成恢复后再保存配置")
        config = parse_config_data(document, self.path)
        if config.database.path != self._config.database.path:
            raise ValueError("后台运行期间不允许通过 UI 修改 database.path")
        content = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as file:
                temporary_path = file.name
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary_path, self.path)
        finally:
            if temporary_path and os.path.exists(temporary_path):
                os.unlink(temporary_path)
        self._config = config
        self._mtime_ns = self.path.stat().st_mtime_ns
        self.last_error = None
        self._record_version(config, source)
        return config

    def reload_if_changed(self) -> bool:
        """检测手工编辑；无效时保留上一版配置。"""

        with self._lock:
            mtime_ns = self.path.stat().st_mtime_ns
            if mtime_ns == self._mtime_ns:
                return False
            self._mtime_ns = mtime_ns
            try:
                config = load_config(self.path)
                if config.database.path != self._config.database.path:
                    raise ValueError("运行期间不允许热切换 database.path")
            except Exception as exc:
                self.last_error = str(exc)
                return False
            self._config = config
            self.last_error = None
            self._record_version(config, "file")
            return True
