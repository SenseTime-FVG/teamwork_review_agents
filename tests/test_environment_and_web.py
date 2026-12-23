"""分层环境、配置管理和 Web API 测试。"""

from __future__ import annotations

import os

import pytest
import yaml
from fastapi.testclient import TestClient

from teamwork_review_agents.config import EnvironmentVariable, load_config
from teamwork_review_agents.config_manager import ConfigManager, ConfigRevisionConflict
from teamwork_review_agents.codex_account import CodexRuntimeSnapshot
from teamwork_review_agents.codex_settings import read_user_inherited_settings
from teamwork_review_agents.environment import (
    MASK,
    SecretRedactor,
    render_prompt,
    resolve_environment,
    resolve_provider_token,
    resolve_repository_process_environment,
)
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.models import (
    AgentResult,
    ChangeRequestActivity,
    PreflightResult,
)
from teamwork_review_agents.webapp import create_app


def write_config(tmp_path):
    """创建包含两级 Secret 和内联 Prompt 的最小配置。"""

    first_workspace = tmp_path / "first"
    second_workspace = tmp_path / "second"
    first_workspace.mkdir()
    second_workspace.mkdir()
    document = {
        "database": {"path": str(tmp_path / "state.db")},
        "scanner": {"interval_seconds": 60},
        "environment": {
            "global": {
                "LEVEL": "global",
                "GITHUB_TEST_TOKEN": {
                    "value": "provider-secret",
                    "secret": False,
                    "expose_to_prompt": True,
                    "expose_to_process": True,
                },
                "GLOBAL_SECRET": {
                    "from_system": "TEST_GLOBAL_SECRET",
                    "secret": True,
                },
            }
        },
        "providers": {
            "provider-main": {
                "kind": "github",
                "base_url": "https://api.github.com",
                "token_env": "GITHUB_TEST_TOKEN",
            }
        },
        "repositories": [
            {
                "id": "first",
                "provider": "provider-main",
                "project": "owner/first",
                "workspace": str(first_workspace),
                "environment": {
                    "LEVEL": "repository",
                    "REPOSITORY_SECRET": {
                        "value": "first-secret",
                        "secret": True,
                    },
                },
            },
            {
                "id": "second",
                "provider": "provider-main",
                "project": "owner/second",
                "workspace": str(second_workspace),
                "environment": {
                    "REPOSITORY_SECRET": {
                        "value": "second-secret",
                        "secret": True,
                    }
                },
            },
        ],
        "agents": {
            "reviewer": {
                "prompt": "级别=${{LEVEL}} Secret=${{GLOBAL_SECRET}} Missing=${{MISSING}}",
                "sandbox": "read-only",
                "environment": {
                    "LEVEL": "agent",
                    "MR_NUMBER": "不能覆盖运行变量",
                },
            }
        },
        "rules": [
            {
                "name": "review",
                "events": ["change_request.discovered"],
                "agents": ["reviewer"],
            }
        ],
    }
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def test_environment_precedence_template_and_redaction(
    tmp_path,
    monkeypatch,
    snapshot_factory,
) -> None:
    config_path = write_config(tmp_path)
    monkeypatch.setenv("TEST_GLOBAL_SECRET", "system-secret")
    config = load_config(config_path)
    repository = config.repository_map()["first"]
    snapshot = snapshot_factory(
        provider=repository.provider,
        repository_id=repository.id,
    )
    event = detect_events(None, snapshot, emit_initial=True)[0]
    resolved = resolve_environment(
        config,
        repository,
        config.agents["reviewer"],
        event,
        "run-test",
    )

    assert resolved.all_values["LEVEL"] == "repository"
    assert resolved.all_values["MR_NUMBER"] == "7"
    assert resolved.prompt_values["GLOBAL_SECRET"] == ""
    assert resolved.process_values["GLOBAL_SECRET"] == "system-secret"
    assert resolved.audit_values["GLOBAL_SECRET"] == MASK
    assert resolved.prompt_values["GITHUB_TEST_TOKEN"] == "provider-secret"
    assert resolved.process_values["GITHUB_TEST_TOKEN"] == "provider-secret"
    assert resolved.audit_values["GITHUB_TEST_TOKEN"] == MASK
    assert render_prompt("${{LEVEL}}/${{MISSING}}", resolved.prompt_values) == "repository/"
    assert SecretRedactor(resolved.secret_values).text(
        "system-secret first-secret"
    ) == f"{MASK} {MASK}"

    delegated = resolve_environment(
        config,
        repository,
        config.agents["reviewer"],
        event,
        "run-child",
        include_change_request=False,
    )
    assert delegated.all_values["REPOSITORY_ID"] == repository.id
    assert delegated.all_values["RUN_ID"] == "run-child"
    assert "MR_TITLE" not in delegated.all_values
    assert "EVENT_TYPE" not in delegated.process_values
    assert delegated.all_values["LEVEL"] == "repository"


@pytest.mark.parametrize(("repository_has_value", "agent_has_value", "expected"), [
    (True, True, "repository"), (False, True, "agent"), (False, False, "global"),
])
def test_environment_priority_falls_back_only_when_definition_is_absent(
    configured_app_factory, repository_has_value, agent_has_value, expected,
) -> None:
    """仓库优先于 Agent，只有缺少整项配置才继续使用低优先级默认值。"""

    config = configured_app_factory()
    repository = config.repositories[0]
    agent = config.agents["code-reviewer"]
    config.environment.global_variables["LEVEL"] = EnvironmentVariable(value="global")
    if agent_has_value:
        agent.environment["LEVEL"] = EnvironmentVariable(value="agent")
    if repository_has_value:
        repository.environment["LEVEL"] = EnvironmentVariable(value="repository")
    resolved = resolve_environment(config, repository, agent, None, "priority-test")
    assert resolved.all_values["LEVEL"] == expected
    assert resolved.prompt_values["LEVEL"] == expected
    assert resolved.process_values["LEVEL"] == expected
    assert resolved.audit_values["LEVEL"] == expected


def test_same_agent_uses_each_repository_without_mutating_configuration(configured_app_factory) -> None:
    """复用 Agent 时仓库值彼此隔离，解析不能回写共享 Agent 或全局配置。"""

    config = configured_app_factory()
    agent = config.agents["code-reviewer"]
    agent.environment["LEVEL"] = EnvironmentVariable(value="agent")
    first = config.repositories[0]
    first.environment["LEVEL"] = EnvironmentVariable(value="first")
    second = first.model_copy(deep=True, update={"id": "second", "environment": {"LEVEL": EnvironmentVariable(value="second")}})
    before = config.model_dump()
    for repository, expected in ((first, "first"), (second, "second"), (first, "first")):
        assert resolve_environment(config, repository, agent, None, "reuse-test").process_values["LEVEL"] == expected
    assert config.model_dump() == before


@pytest.mark.parametrize(("secret", "prompt", "process"), [
    (True, False, False), (False, True, True), (True, True, False), (True, False, True),
])
def test_repository_overrides_source_secret_and_exposure_as_one_definition(
    configured_app_factory, monkeypatch, secret, prompt, process,
) -> None:
    """仓库来源与全部开关一起生效，不能继承同名 Agent 变量的个别字段。"""

    config = configured_app_factory()
    repository = config.repositories[0]
    agent = config.agents["code-reviewer"]
    agent.environment["CHOICE"] = EnvironmentVariable(
        value="unused-agent-value", secret=not secret, expose_to_prompt=not prompt, expose_to_process=not process,
    )
    repository.environment["CHOICE"] = EnvironmentVariable(
        from_system="TEST_REPOSITORY_SETTING", secret=secret, expose_to_prompt=prompt, expose_to_process=process,
    )
    monkeypatch.setenv("TEST_REPOSITORY_SETTING", "repository-value")
    resolved = resolve_environment(config, repository, agent, None, "definition-test")
    assert resolved.all_values["CHOICE"] == "repository-value"
    assert resolved.prompt_values["CHOICE"] == ("repository-value" if prompt else "")
    assert resolved.process_values.get("CHOICE") == ("repository-value" if process else None)
    assert resolved.audit_values["CHOICE"] == (MASK if secret else "repository-value")
    assert ("repository-value" in resolved.secret_values) is secret
    assert "unused-agent-value" not in resolved.secret_values


@pytest.mark.parametrize("from_system", [False, True])
def test_empty_repository_value_does_not_restore_agent_value(configured_app_factory, monkeypatch, from_system) -> None:
    """显式空值或缺失宿主机引用仍覆盖低优先级，不能悄悄换用其他环境。"""

    config = configured_app_factory()
    repository = config.repositories[0]
    agent = config.agents["code-reviewer"]
    config.environment.global_variables["LEVEL"] = EnvironmentVariable(value="global")
    agent.environment["LEVEL"] = EnvironmentVariable(value="agent")
    monkeypatch.delenv("TEST_ABSENT_REPOSITORY_SETTING", raising=False)
    repository.environment["LEVEL"] = EnvironmentVariable(
        **({"from_system": "TEST_ABSENT_REPOSITORY_SETTING"} if from_system else {"value": ""}),
    )
    resolved = resolve_environment(config, repository, agent, None, "empty-test")
    assert resolved.all_values["LEVEL"] == resolved.prompt_values["LEVEL"] == resolved.process_values["LEVEL"] == ""


def test_repository_cannot_override_builtin_run_variables(configured_app_factory, snapshot_factory) -> None:
    """即使仓库优先级提高，系统运行身份和工作目录依然由服务决定。"""

    config = configured_app_factory()
    repository = config.repositories[0]
    agent = config.agents["code-reviewer"]
    names = ("RUN_ID", "REPOSITORY_ID", "REPOSITORY_WORKSPACE", "MR_NUMBER")
    for environment in (config.environment.global_variables, agent.environment, repository.environment):
        environment.update({name: EnvironmentVariable(value="cannot-override") for name in names})
    event = detect_events(None, snapshot_factory(provider=repository.provider), emit_initial=True)[0]
    resolved = resolve_environment(config, repository, agent, event, "real-run")
    for values in (resolved.all_values, resolved.prompt_values, resolved.process_values, resolved.audit_values):
        assert values["RUN_ID"] == "real-run"
        assert values["REPOSITORY_ID"] == repository.id
        assert values["REPOSITORY_WORKSPACE"] == str(repository.workspace)
        assert values["MR_NUMBER"] == str(event.number)


def test_provider_service_token_and_repository_preparation_ignore_agent_overrides(configured_app_factory, monkeypatch) -> None:
    """平台 Token 与仓库准备保持原链路；Agent 环境中的仓库 Token 仍强制脱敏。"""

    config = configured_app_factory()
    repository = config.repositories[0]
    agent = config.agents["code-reviewer"]
    provider = config.providers[repository.provider]
    token_name = provider.token_env
    monkeypatch.setenv(token_name, "test-host-token")
    config.environment.global_variables[token_name] = EnvironmentVariable(value="test-global-token")
    agent.environment[token_name] = EnvironmentVariable(value="test-agent-token")
    repository.environment[token_name] = EnvironmentVariable(value="test-repository-token", secret=False)
    resolved = resolve_environment(config, repository, agent, None, "token-test")
    assert resolved.process_values[token_name] == "test-repository-token"
    assert resolved.audit_values[token_name] == MASK
    assert "test-repository-token" in resolved.secret_values
    assert resolve_provider_token(config, provider, repository) == "test-repository-token"
    assert resolve_repository_process_environment(config, repository, "prepare").process_values[token_name] == "test-repository-token"
    del repository.environment[token_name]
    assert resolve_provider_token(config, provider, repository) == "test-global-token"
    assert resolve_repository_process_environment(config, repository, "prepare").process_values[token_name] == "test-global-token"
    del config.environment.global_variables[token_name]
    assert resolve_provider_token(config, provider, repository) == "test-host-token"


def test_sub_agent_uses_own_defaults_below_repository(configured_app_factory) -> None:
    """子 Agent 使用自己的默认变量，仓库仍优先，父 Agent 的独有变量不传递。"""

    config = configured_app_factory()
    repository = config.repositories[0]
    parent = config.agents["code-reviewer"]
    child = config.agents["security-reviewer"]
    parent.environment.update(LEVEL=EnvironmentVariable(value="parent"), PARENT_ONLY=EnvironmentVariable(value="parent-only"))
    child.environment["LEVEL"] = EnvironmentVariable(value="child")
    repository.environment["LEVEL"] = EnvironmentVariable(value="repository")
    resolved = resolve_environment(config, repository, child, None, "child", include_change_request=False)
    assert resolved.process_values["LEVEL"] == "repository"
    assert "PARENT_ONLY" not in resolved.all_values
    del repository.environment["LEVEL"]
    assert resolve_environment(config, repository, child, None, "child").process_values["LEVEL"] == "child"


def test_config_manager_masks_and_merges_reordered_repositories(tmp_path) -> None:
    config_path = write_config(tmp_path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["repositories"][0]["environment"]["GITHUB_TEST_TOKEN"] = {
        "value": "repository-provider-secret",
        "secret": False,
        "expose_to_prompt": True,
        "expose_to_process": True,
    }
    config_path.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    manager = ConfigManager(config_path)
    document = manager.document()
    provider_token = document["environment"]["global"]["GITHUB_TEST_TOKEN"]
    assert provider_token["value"] == MASK
    assert provider_token["secret"] is True
    assert provider_token["expose_to_prompt"] is True
    assert provider_token["expose_to_process"] is True
    assert document["repositories"][0]["environment"]["REPOSITORY_SECRET"]["value"] == MASK
    assert document["repositories"][1]["environment"]["REPOSITORY_SECRET"]["value"] == MASK
    repository_provider_token = document["repositories"][0]["environment"][
        "GITHUB_TEST_TOKEN"
    ]
    assert repository_provider_token["value"] == MASK
    assert repository_provider_token["secret"] is True
    assert repository_provider_token["expose_to_prompt"] is True
    assert repository_provider_token["expose_to_process"] is True

    document["repositories"].reverse()
    manager.save(document)
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    secrets = {
        item["id"]: item["environment"]["REPOSITORY_SECRET"]["value"]
        for item in saved["repositories"]
    }
    assert secrets == {"first": "first-secret", "second": "second-secret"}
    saved_provider_token = saved["environment"]["global"]["GITHUB_TEST_TOKEN"]
    assert saved_provider_token["value"] == "provider-secret"
    assert saved_provider_token["secret"] is True
    assert saved_provider_token["expose_to_prompt"] is True
    assert saved_provider_token["expose_to_process"] is True
    saved_repository_provider_token = next(
        item for item in saved["repositories"] if item["id"] == "first"
    )["environment"]["GITHUB_TEST_TOKEN"]
    assert saved_repository_provider_token["value"] == "repository-provider-secret"
    assert saved_repository_provider_token["secret"] is True
    assert saved_repository_provider_token["expose_to_prompt"] is True
    assert saved_repository_provider_token["expose_to_process"] is True
    versions = manager.store.list_config_versions()
    assert versions
    assert MASK in manager.store.get_config_version(versions[0]["revision"])["content"]
    assert "first-secret" not in manager.store.get_config_version(versions[0]["revision"])["content"]
    assert "provider-secret" not in manager.store.get_config_version(versions[0]["revision"])["content"]


def test_provider_token_defaults_to_secret_with_process_exposure(tmp_path) -> None:
    """Provider Token 未显式声明时应脱敏、避开 Prompt 并进入进程。"""

    config_path = write_config(tmp_path)
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["environment"]["global"]["GITHUB_TEST_TOKEN"] = {
        "value": "provider-secret",
        "secret": False,
    }
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    config = load_config(config_path)
    definition = config.environment.global_variables["GITHUB_TEST_TOKEN"]
    assert definition.secret is True
    assert definition.expose_to_prompt is False
    assert definition.expose_to_process is True

    repository = config.repository_map()["first"]
    resolved = resolve_repository_process_environment(config, repository, "manual-ci")
    assert resolved.prompt_values["GITHUB_TEST_TOKEN"] == ""
    assert resolved.process_values["GITHUB_TEST_TOKEN"] == "provider-secret"
    assert resolved.audit_values["GITHUB_TEST_TOKEN"] == MASK


def test_provider_token_preserves_explicit_process_opt_out(tmp_path) -> None:
    """已有 Provider Token 明确关闭进程暴露时必须继续保持关闭。"""

    config_path = write_config(tmp_path)
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["environment"]["global"]["GITHUB_TEST_TOKEN"] = {
        "value": "provider-secret",
        "secret": False,
        "expose_to_prompt": False,
        "expose_to_process": False,
    }
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    config = load_config(config_path)
    definition = config.environment.global_variables["GITHUB_TEST_TOKEN"]
    assert definition.secret is True
    assert definition.expose_to_prompt is False
    assert definition.expose_to_process is False

    repository = config.repository_map()["first"]
    resolved = resolve_repository_process_environment(config, repository, "manual-ci")
    assert "GITHUB_TEST_TOKEN" not in resolved.process_values
    assert resolved.audit_values["GITHUB_TEST_TOKEN"] == MASK


def test_config_manager_saves_one_agent_and_updates_references(tmp_path) -> None:
    """单 Agent 保存应保护版本，并原子维护全部名称引用。"""

    config_path = write_config(tmp_path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["agents"]["helper"] = {
        "prompt": "协助审核。",
        "sandbox": "read-only",
        "allowed_sub_agents": ["reviewer"],
    }
    raw["rules"][0]["agents"].append("helper")
    config_path.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    manager = ConfigManager(config_path)
    revision = manager.config.revision
    reviewer = manager.document()["agents"]["reviewer"]
    reviewer["prompt"] = "执行独立审核。"

    updated = manager.save_agent(
        expected_revision=revision,
        original_name="reviewer",
        name="primary-reviewer",
        agent=reviewer,
    )
    document = manager.document(mask_secrets=False)
    assert "reviewer" not in document["agents"]
    assert document["agents"]["primary-reviewer"]["prompt"] == "执行独立审核。"
    assert document["agents"]["helper"]["allowed_sub_agents"] == [
        "primary-reviewer"
    ]
    assert document["rules"][0]["agents"] == ["primary-reviewer", "helper"]

    with pytest.raises(ConfigRevisionConflict):
        manager.delete_agent(expected_revision=revision, name="helper")

    deleted = manager.delete_agent(
        expected_revision=updated.revision,
        name="helper",
    )
    document = manager.document(mask_secrets=False)
    assert "helper" not in deleted.agents
    assert document["rules"][0]["agents"] == ["primary-reviewer"]


def test_config_manager_saves_one_rule_without_changing_order(tmp_path) -> None:
    """单规则保存应保护版本，并在重命名时保持原匹配位置。"""

    config_path = write_config(tmp_path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["rules"].append(
        {
            "name": "secondary",
            "events": ["change_request.updated"],
            "agents": ["reviewer"],
            "enabled": True,
        }
    )
    config_path.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    manager = ConfigManager(config_path)
    revision = manager.config.revision
    rule = manager.document()["rules"][0]
    rule["events"] = ["change_request.opened"]
    rule["enabled"] = False

    updated = manager.save_rule(
        expected_revision=revision,
        original_name="review",
        name="primary-review",
        rule=rule,
    )
    document = manager.document(mask_secrets=False)
    assert [item["name"] for item in document["rules"]] == [
        "primary-review",
        "secondary",
    ]
    assert document["rules"][0]["events"] == ["change_request.opened"]
    assert document["rules"][0]["enabled"] is False

    with pytest.raises(ConfigRevisionConflict):
        manager.delete_rule(expected_revision=revision, name="secondary")

    manager.delete_rule(
        expected_revision=updated.revision,
        name="secondary",
    )
    assert [item["name"] for item in manager.document()["rules"]] == [
        "primary-review"
    ]


def test_web_api_manages_scheduled_rules_with_revision_checks(tmp_path) -> None:
    """定时规则应支持单项创建、更新、删除和配置热加载通知。"""

    config_path = write_config(tmp_path)
    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        current = client.get("/api/config").json()
        created = client.post(
            "/api/config/scheduled-rules",
            json={
                "revision": current["revision"],
                "name": "hourly-review",
                "rule": {
                    "name": "hourly-review",
                    "agents": ["reviewer"],
                    "repositories": [],
                    "inherit_workspace": True,
                    "schedule": {
                        "kind": "interval",
                        "interval_value": 1,
                        "interval_unit": "hours",
                        "timezone": "Asia/Shanghai",
                    },
                    "enabled": True,
                },
            },
        )
        assert created.status_code == 200
        created_body = created.json()
        assert created_body["document"]["scheduled_rules"][0]["name"] == "hourly-review"
        assert created_body["document"]["scheduled_rules"][0]["repositories"] == []
        assert created_body["document"]["scheduled_rules"][0]["inherit_workspace"] is True

        stale = client.put(
            "/api/config/scheduled-rules/hourly-review",
            json={
                "revision": current["revision"],
                "name": "weekday-review",
                "rule": created_body["document"]["scheduled_rules"][0],
            },
        )
        assert stale.status_code == 409

        rule = created_body["document"]["scheduled_rules"][0]
        rule["schedule"] = {
            "kind": "cron",
            "cron": "0 9 * * 1-5",
            "timezone": "Asia/Shanghai",
        }
        updated = client.put(
            "/api/config/scheduled-rules/hourly-review",
            json={
                "revision": created_body["revision"],
                "name": "weekday-review",
                "rule": rule,
            },
        )
        assert updated.status_code == 200
        updated_body = updated.json()
        assert updated_body["document"]["scheduled_rules"][0]["name"] == "weekday-review"
        assert updated_body["document"]["scheduled_rules"][0]["schedule"]["kind"] == "cron"

        blocked_agent_delete = client.request(
            "DELETE",
            "/api/config/agents/reviewer",
            json={"revision": updated_body["revision"]},
        )
        assert blocked_agent_delete.status_code == 422
        assert "定时规则" in blocked_agent_delete.json()["detail"]

        deleted = client.request(
            "DELETE",
            "/api/config/scheduled-rules/weekday-review",
            json={"revision": updated_body["revision"]},
        )
        assert deleted.status_code == 200
        assert deleted.json()["document"]["scheduled_rules"] == []


def test_config_manager_saves_and_safely_deletes_one_repository(tmp_path) -> None:
    """单仓库保存应保持身份和顺序，并阻止删除规则引用。"""

    config_path = write_config(tmp_path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["rules"][0]["repositories"] = ["first"]
    config_path.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    manager = ConfigManager(config_path)
    revision = manager.config.revision
    repository = manager.document()["repositories"][0]
    repository["enabled"] = False

    updated = manager.save_repository(
        expected_revision=revision,
        original_id="first",
        repository_id="first",
        repository=repository,
    )
    document = manager.document(mask_secrets=False)
    assert [item["id"] for item in document["repositories"]] == [
        "first",
        "second",
    ]
    assert document["repositories"][0]["enabled"] is False

    with pytest.raises(ValueError, match="仓库已存在"):
        manager.save_repository(
            expected_revision=updated.revision,
            original_id="first",
            repository_id="second",
            repository=repository,
        )

    with pytest.raises(ValueError, match="仍被触发规则引用"):
        manager.delete_repository(
            expected_revision=updated.revision,
            repository_id="first",
        )

    with pytest.raises(ConfigRevisionConflict):
        manager.delete_repository(
            expected_revision=revision,
            repository_id="second",
        )

    manager.delete_repository(
        expected_revision=updated.revision,
        repository_id="second",
    )
    assert [item["id"] for item in manager.document()["repositories"]] == [
        "first"
    ]


def test_provider_token_uses_repository_global_and_host_precedence(
    tmp_path,
    monkeypatch,
) -> None:
    """Provider Token 应按仓库、全局、直接宿主机顺序解析。"""

    config_path = write_config(tmp_path)
    monkeypatch.setenv("GITHUB_TEST_TOKEN", "host-fallback-token")
    config = load_config(config_path)
    provider = config.providers["provider-main"]
    repository = config.repository_map()["first"]
    assert resolve_provider_token(config, provider, repository) == "provider-secret"

    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["repositories"][0]["environment"]["GITHUB_TEST_TOKEN"] = {
        "value": "repository-secret",
    }
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert resolve_provider_token(
        config,
        config.providers["provider-main"],
        config.repository_map()["first"],
    ) == "repository-secret"

    document["repositories"][0]["environment"]["GITHUB_TEST_TOKEN"] = {
        "from_system": "TEAMWORK_REPOSITORY_GITHUB_TOKEN",
    }
    monkeypatch.setenv(
        "TEAMWORK_REPOSITORY_GITHUB_TOKEN",
        "repository-referenced-host-token",
    )
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert resolve_provider_token(
        config,
        config.providers["provider-main"],
        config.repository_map()["first"],
    ) == "repository-referenced-host-token"

    document["repositories"][0]["environment"]["GITHUB_TEST_TOKEN"] = {
        "from_system": "MISSING_REPOSITORY_GITHUB_TOKEN",
    }
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert resolve_provider_token(
        config,
        config.providers["provider-main"],
        config.repository_map()["first"],
    ) == ""

    del document["repositories"][0]["environment"]["GITHUB_TEST_TOKEN"]
    document["environment"]["global"]["GITHUB_TEST_TOKEN"] = {
        "from_system": "TEAMWORK_GITHUB_TOKEN",
    }
    monkeypatch.setenv("TEAMWORK_GITHUB_TOKEN", "referenced-host-token")
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert resolve_provider_token(
        config,
        config.providers["provider-main"],
        config.repository_map()["first"],
    ) == "referenced-host-token"

    document["environment"]["global"]["GITHUB_TEST_TOKEN"] = {
        "from_system": "MISSING_GLOBAL_GITHUB_TOKEN",
    }
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert resolve_provider_token(
        config,
        config.providers["provider-main"],
        config.repository_map()["first"],
    ) == ""

    del document["environment"]["global"]["GITHUB_TEST_TOKEN"]
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert resolve_provider_token(
        config,
        config.providers["provider-main"],
        config.repository_map()["first"],
    ) == "host-fallback-token"


def test_web_api_saves_agents_independently_with_revision_guard(tmp_path) -> None:
    """Agent 管理 API 应支持创建、重命名、删除和版本冲突。"""

    config_path = write_config(tmp_path)
    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        current = client.get("/api/config").json()
        created = client.post(
            "/api/config/agents",
            json={
                "revision": current["revision"],
                "name": "helper",
                "agent": {
                    "prompt": "协助审核。",
                    "sandbox": "read-only",
                    "allowed_sub_agents": ["reviewer"],
                },
            },
        )
        assert created.status_code == 200
        created_body = created.json()
        assert "helper" in created_body["document"]["agents"]

        renamed = client.put(
            "/api/config/agents/helper",
            json={
                "revision": created_body["revision"],
                "name": "assistant",
                "agent": created_body["document"]["agents"]["helper"],
            },
        )
        assert renamed.status_code == 200
        renamed_body = renamed.json()
        assert "helper" not in renamed_body["document"]["agents"]
        assert "assistant" in renamed_body["document"]["agents"]

        conflict = client.request(
            "DELETE",
            "/api/config/agents/assistant",
            json={"revision": current["revision"]},
        )
        assert conflict.status_code == 409

        deleted = client.request(
            "DELETE",
            "/api/config/agents/assistant",
            json={"revision": renamed_body["revision"]},
        )
        assert deleted.status_code == 200
        assert "assistant" not in deleted.json()["document"]["agents"]


def test_web_api_saves_rules_independently_with_revision_guard(tmp_path) -> None:
    """触发规则管理 API 应支持启停、创建、重命名、删除和版本冲突。"""

    config_path = write_config(tmp_path)
    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        current = client.get("/api/config").json()
        created = client.post(
            "/api/config/rules",
            json={
                "revision": current["revision"],
                "name": "secondary",
                "rule": {
                    "name": "secondary",
                    "events": ["change_request.updated"],
                    "agents": ["reviewer"],
                    "enabled": True,
                },
            },
        )
        assert created.status_code == 200
        created_body = created.json()
        assert [item["name"] for item in created_body["document"]["rules"]] == [
            "review",
            "secondary",
        ]

        rule = created_body["document"]["rules"][1]
        rule["enabled"] = False
        toggled = client.put(
            "/api/config/rules/secondary",
            json={
                "revision": created_body["revision"],
                "name": "secondary",
                "rule": rule,
            },
        )
        assert toggled.status_code == 200
        toggled_body = toggled.json()
        assert toggled_body["document"]["rules"][0] == created_body["document"][
            "rules"
        ][0]
        assert toggled_body["document"]["rules"][1]["enabled"] is False

        renamed = client.put(
            "/api/config/rules/secondary",
            json={
                "revision": toggled_body["revision"],
                "name": "manual-review",
                "rule": rule,
            },
        )
        assert renamed.status_code == 200
        renamed_body = renamed.json()
        assert [item["name"] for item in renamed_body["document"]["rules"]] == [
            "review",
            "manual-review",
        ]
        assert renamed_body["document"]["rules"][1]["enabled"] is False

        conflict = client.request(
            "DELETE",
            "/api/config/rules/manual-review",
            json={"revision": current["revision"]},
        )
        assert conflict.status_code == 409

        deleted = client.request(
            "DELETE",
            "/api/config/rules/manual-review",
            json={"revision": renamed_body["revision"]},
        )
        assert deleted.status_code == 200
        assert [item["name"] for item in deleted.json()["document"]["rules"]] == [
            "review"
        ]


def test_web_api_saves_repositories_independently_and_blocks_references(
    tmp_path,
) -> None:
    """仓库管理 API 应独立保存，并保护身份、版本和规则引用。"""

    config_path = write_config(tmp_path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["rules"][0]["repositories"] = ["first"]
    config_path.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        current = client.get("/api/config").json()
        created = client.post(
            "/api/config/repositories",
            json={
                "revision": current["revision"],
                "repository_id": "third",
                "repository": {
                    "id": "third",
                    "provider": "provider-main",
                    "project": "owner/third",
                    "workspace": "./workspaces/third",
                    "enabled": False,
                    "environment": {},
                    "agent_workspace": {
                        "cache_enabled": True,
                        "timeout_seconds": 1200,
                        "max_output_bytes": 500000,
                        "python_venv": ".venv",
                        "python_check_modules": ["pytest"],
                        "prepare_steps": [
                            {
                                "name": "安装前端依赖",
                                "cwd": "ui",
                                "command": ["npm", "ci"],
                                "timeout_seconds": 600,
                            }
                        ],
                    },
                },
            },
        )
        assert created.status_code == 200
        created_body = created.json()
        assert [item["id"] for item in created_body["document"]["repositories"]] == [
            "first",
            "second",
            "third",
        ]
        assert created_body["document"]["repositories"][2]["agent_workspace"] == {
            "cache_enabled": True,
            "timeout_seconds": 1200,
            "max_output_bytes": 500000,
            "python_venv": ".venv",
            "python_check_modules": ["pytest"],
            "prepare_steps": [
                {
                    "name": "安装前端依赖",
                    "cwd": "ui",
                    "command": ["npm", "ci"],
                    "timeout_seconds": 600,
                }
            ],
        }

        repository = created_body["document"]["repositories"][2]
        repository["project"] = "owner/third-updated"
        updated = client.put(
            "/api/config/repositories/third",
            json={
                "revision": created_body["revision"],
                "repository_id": "third",
                "repository": repository,
            },
        )
        assert updated.status_code == 200
        updated_body = updated.json()
        assert updated_body["document"]["repositories"][2]["project"] == (
            "owner/third-updated"
        )

        repository = updated_body["document"]["repositories"][2]
        toggled = client.put(
            "/api/config/repositories/third",
            json={
                "revision": updated_body["revision"],
                "repository_id": "third",
                "repository": {**repository, "enabled": True},
            },
        )
        assert toggled.status_code == 200
        updated_body = toggled.json()
        repository = updated_body["document"]["repositories"][2]
        assert repository["enabled"] is True

        renamed = client.put(
            "/api/config/repositories/third",
            json={
                "revision": updated_body["revision"],
                "repository_id": "second",
                "repository": {**repository, "id": "second"},
            },
        )
        assert renamed.status_code == 422

        referenced = client.request(
            "DELETE",
            "/api/config/repositories/first",
            json={"revision": updated_body["revision"]},
        )
        assert referenced.status_code == 422
        assert "review" in referenced.json()["detail"]

        conflict = client.request(
            "DELETE",
            "/api/config/repositories/third",
            json={"revision": current["revision"]},
        )
        assert conflict.status_code == 409

        deleted = client.request(
            "DELETE",
            "/api/config/repositories/third",
            json={"revision": updated_body["revision"]},
        )
        assert deleted.status_code == 200
        assert [item["id"] for item in deleted.json()["document"]["repositories"]] == [
            "first",
            "second",
        ]


def test_web_api_saves_providers_independently_and_updates_references(
    tmp_path,
) -> None:
    """平台连接 API 应原子保存，并保护版本和仓库引用。"""

    config_path = write_config(tmp_path)
    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        current = client.get("/api/config").json()
        created = client.post(
            "/api/config/providers",
            json={
                "revision": current["revision"],
                "name": "provider-secondary",
                "provider": {
                    "kind": "gitlab",
                    "base_url": "https://gitlab.example/api/v4",
                    "token_env": "GITLAB_TOKEN",
                },
            },
        )
        assert created.status_code == 200
        created_body = created.json()
        assert list(created_body["document"]["providers"]) == [
            "provider-main",
            "provider-secondary",
        ]

        renamed = client.put(
            "/api/config/providers/provider-main",
            json={
                "revision": created_body["revision"],
                "name": "provider-renamed",
                "provider": created_body["document"]["providers"]["provider-main"],
            },
        )
        assert renamed.status_code == 200
        renamed_body = renamed.json()
        assert list(renamed_body["document"]["providers"]) == [
            "provider-renamed",
            "provider-secondary",
        ]
        assert {
            repository["provider"]
            for repository in renamed_body["document"]["repositories"]
        } == {"provider-renamed"}

        conflict = client.request(
            "DELETE",
            "/api/config/providers/provider-secondary",
            json={"revision": current["revision"]},
        )
        assert conflict.status_code == 409

        referenced = client.request(
            "DELETE",
            "/api/config/providers/provider-renamed",
            json={"revision": renamed_body["revision"]},
        )
        assert referenced.status_code == 422
        assert "first" in referenced.json()["detail"]

        deleted = client.request(
            "DELETE",
            "/api/config/providers/provider-secondary",
            json={"revision": renamed_body["revision"]},
        )
        assert deleted.status_code == 200
        assert list(deleted.json()["document"]["providers"]) == [
            "provider-renamed"
        ]


def test_new_provider_token_name_resets_existing_variable_exposure(tmp_path) -> None:
    """普通变量新成为 Provider Token 时应关闭 Prompt 并开启进程。"""

    config_path = write_config(tmp_path)
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["environment"]["global"]["SECONDARY_TOKEN"] = {
        "value": "secondary-secret",
        "secret": False,
        "expose_to_prompt": True,
        "expose_to_process": True,
    }
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        current = client.get("/api/config").json()
        created = client.post(
            "/api/config/providers",
            json={
                "revision": current["revision"],
                "name": "provider-secondary",
                "provider": {
                    "kind": "gitlab",
                    "base_url": "https://gitlab.example/api/v4",
                    "token_env": "SECONDARY_TOKEN",
                },
            },
        )

    assert created.status_code == 200
    variable = created.json()["document"]["environment"]["global"][
        "SECONDARY_TOKEN"
    ]
    assert variable["value"] == MASK
    assert variable["secret"] is True
    assert variable["expose_to_prompt"] is False
    assert variable["expose_to_process"] is True


def test_event_detail_retry_pending_respects_attempt_budget(tmp_path, snapshot_factory) -> None:
    """事件总耗时需跨过退避时间，并在耗尽次数或不允许重试时停止。"""

    app = create_app(write_config(tmp_path), start_scheduler=False)
    with TestClient(app) as client:
        store = app.state.config_manager.store
        max_attempts = app.state.config_manager.config.runtime.event_retry_count + 1
        assert max_attempts > 1
        for number, retryable in [(1, True), (2, False)]:
            snapshot = snapshot_factory(provider="provider-main", repository_id="first", number=number)
            event = detect_events(None, snapshot, emit_initial=True)[0]
            store.save_snapshot_and_events(snapshot, [event])
            url = f"/api/events/{event.id}"
            created_at = client.get(url).json()["created_at"]
            for attempt in range(1, (max_attempts if retryable else 1) + 1):
                assert store.claim_event(event.id, max_attempts)
                store.finish_event(event.id, error="测试失败", retryable=retryable)
                detail = client.get(url).json()
                assert detail["created_at"] == created_at
                assert detail["retry_pending"] == (retryable and attempt < max_attempts)


def test_web_api_config_preview_logs_and_static_ui(tmp_path, snapshot_factory) -> None:
    config_path = write_config(tmp_path)
    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["status"] == "ok"
        assert health["pid"] == os.getpid()
        response = client.get("/api/config")
        assert response.status_code == 200
        document = response.json()["document"]
        assert document["repositories"][0]["environment"]["REPOSITORY_SECRET"]["value"] == MASK

        preview = client.post(
            "/api/prompts/preview",
            json={"template": "A=${{A}}, B=${{B}}", "variables": {"A": "1"}},
        )
        assert preview.json()["rendered"] == "A=1, B="

        assert client.get("/api/prompt-files").json() == []
        imported = client.post(
            "/api/prompt-files/import",
            files={"file": ("review prompt.md", "请审查当前变更。", "text/markdown")},
        )
        assert imported.status_code == 200
        assert imported.json()["path"] == "./prompts/review-prompt.md"
        assert client.get("/api/prompt-files").json()[0]["name"] == "review-prompt.md"

        duplicate = client.post(
            "/api/prompt-files/import",
            files={"file": ("review prompt.md", "请审查当前变更。", "text/markdown")},
        )
        assert duplicate.json()["path"] == "./prompts/review-prompt.md"

        renamed = client.post(
            "/api/prompt-files/import",
            files={"file": ("review prompt.md", "不同的内容", "text/markdown")},
        )
        assert renamed.json()["path"] == "./prompts/review-prompt-2.md"

        unsupported = client.post(
            "/api/prompt-files/import",
            files={"file": ("prompt.json", "{}", "application/json")},
        )
        assert unsupported.status_code == 422

        invalid = document | {
            "agents": {
                **document["agents"],
                "reviewer": {**document["agents"]["reviewer"], "prompt": ""},
            }
        }
        assert client.put("/api/config", json={"revision": response.json()["revision"], "document": invalid}).status_code == 422

        store = app.state.config_manager.store
        snapshot = snapshot_factory(
            provider="provider-main",
            repository_id="first",
            number=12,
            title="等待首次事件的 PR",
        )
        store.save_snapshot_and_events(snapshot, [])
        change_requests = client.get("/api/change-requests").json()
        assert change_requests[0]["number"] == 12
        assert change_requests[0]["discovered_event_emitted"] is False
        assert change_requests[0]["latest_event_supported"] is True
        assert change_requests[0]["latest_event_checked"] is False
        assert client.get("/api/status").json()["stats"]["change_requests"] == {
            "total": 1,
            "opened": 1,
        }

        emitted = client.post(
            "/api/change-requests/first/12/emit-discovered"
        ).json()
        assert emitted["created"] is True
        repeated = client.post(
            "/api/change-requests/first/12/emit-discovered"
        ).json()
        assert repeated == {"created": False, "reason": "首次发现事件已经存在"}
        assert client.get("/api/change-requests").json()[0][
            "discovered_event_emitted"
        ] is True
        assert len(store.pending_events()) == 1
        event_record = client.get("/api/events").json()[0]
        assert event_record["status"] == "pending"
        assert event_record["trigger_count"] == 0
        assert event_record["sub_agent_count"] == 0
        assert event_record["agent_running_count"] == 0
        event_detail = client.get(
            f"/api/events/{event_record['event_id']}"
        ).json()
        assert event_detail["change_request_url"] == snapshot.web_url
        assert event_detail["dispatches"] == []
        assert event_detail["agent_runs"] == []
        assert event_detail["preflight"] is None
        assert client.get("/api/events/unknown-event").status_code == 404
        assert client.post(
            "/api/change-requests/first/999/emit-discovered"
        ).status_code == 404

        latest_activity = ChangeRequestActivity(
            id="timeline-merged",
            type="merged",
            occurred_at="2026-08-17T08:00:00Z",
        )
        store.save_activity_cursor(
            snapshot.provider,
            snapshot.repository_id,
            snapshot.number,
            {
                "page": 3,
                "item_id": latest_activity.id,
                "latest_activity_checked": True,
                "latest_activity": latest_activity.model_dump(mode="json"),
            },
        )
        latest_event = client.get("/api/change-requests").json()[0]["latest_event"]
        assert latest_event["event_type"] == "change_request.merged"
        assert latest_event["provider_event_id"] == "timeline-merged"
        assert client.get("/api/change-requests").json()[0][
            "latest_event_checked"
        ] is True

        first_manual = client.post(
            "/api/change-requests/first/12/trigger-latest-event"
        )
        second_manual = client.post(
            "/api/change-requests/first/12/trigger-latest-event"
        )
        assert first_manual.status_code == 200
        assert second_manual.status_code == 200
        assert first_manual.json()["event_type"] == "change_request.merged"
        assert first_manual.json()["event_id"] != second_manual.json()["event_id"]
        manual_records = [
            item for item in client.get("/api/events").json()
            if item["origin"] == "manual"
        ]
        assert len(manual_records) == 2
        assert {item["source_activity_id"] for item in manual_records} == {
            "timeline-merged"
        }

        no_latest_snapshot = snapshot_factory(
            provider="provider-main",
            repository_id="first",
            number=13,
        )
        store.save_snapshot_and_events(no_latest_snapshot, [])
        assert client.post(
            "/api/change-requests/first/13/trigger-latest-event"
        ).status_code == 409

        committed_snapshot = snapshot_factory(
            provider="provider-main",
            repository_id="second",
            number=14,
        )
        store.save_snapshot_and_events(committed_snapshot, [])
        committed_activity = ChangeRequestActivity(
            id="timeline-committed",
            type="committed",
            occurred_at="2026-08-18T09:00:00Z",
        )
        store.save_activity_cursor(
            committed_snapshot.provider,
            committed_snapshot.repository_id,
            committed_snapshot.number,
            {
                "item_id": committed_activity.id,
                "latest_activity_checked": True,
                "latest_activity": committed_activity.model_dump(mode="json"),
            },
        )
        dispatch_calls: list[bool] = []
        app.state.runtime.dispatch_events_now = lambda: dispatch_calls.append(True)
        batch_manual = client.post(
            "/api/change-requests/trigger-latest-events",
            json={
                "targets": [
                    {"repository_id": "first", "number": 12},
                    {"repository_id": "second", "number": 14},
                    {"repository_id": "first", "number": 12},
                    {"repository_id": "first", "number": 13},
                ]
            },
        )
        assert batch_manual.status_code == 200
        batch_body = batch_manual.json()
        assert batch_body["requested"] == 4
        assert batch_body["created"] == 2
        assert batch_body["failed"] == 2
        assert [item["event_type"] for item in batch_body["results"] if item["created"]] == [
            "change_request.merged",
            "change_request.commits_changed",
        ]
        assert batch_body["results"][2]["reason"] == "批量请求中存在重复目标"
        assert batch_body["results"][3]["status_code"] == 409
        assert dispatch_calls == [True]
        assert client.post(
            "/api/change-requests/trigger-latest-events",
            json={"targets": []},
        ).status_code == 422

        source_event_id = event_record["event_id"]
        source_status = client.get(f"/api/events/{source_event_id}").json()["status"]
        replayed = client.post(f"/api/events/{source_event_id}/replay")
        assert replayed.status_code == 200
        replayed_body = replayed.json()
        assert replayed_body["source_event_id"] == source_event_id
        assert replayed_body["event_id"] != source_event_id
        replayed_detail = client.get(
            f"/api/events/{replayed_body['event_id']}"
        ).json()
        assert replayed_detail["origin"] == "manual"
        assert replayed_detail["source_event_id"] == source_event_id
        assert replayed_detail["source_event_occurred_at"] == event_record[
            "occurred_at"
        ]
        assert client.get(f"/api/events/{source_event_id}").json()[
            "status"
        ] == source_status
        assert dispatch_calls == [True, True]
        assert client.post("/api/events/unknown-event/replay").status_code == 404
        configured_repository = app.state.config_manager.config.repository_map()[
            "first"
        ]
        configured_repository.enabled = False
        try:
            disabled_replay = client.post(f"/api/events/{source_event_id}/replay")
            assert disabled_replay.status_code == 409
            assert disabled_replay.json()["detail"] == (
                "仓库未启用，不能手动触发事件"
            )
        finally:
            configured_repository.enabled = True

        replay_batch = client.post(
            "/api/events/replay",
            json={
                "event_ids": [
                    source_event_id,
                    manual_records[0]["event_id"],
                    source_event_id,
                    "unknown-event",
                ]
            },
        )
        assert replay_batch.status_code == 200
        replay_batch_body = replay_batch.json()
        assert replay_batch_body["requested"] == 4
        assert replay_batch_body["created"] == 2
        assert replay_batch_body["failed"] == 2
        assert replay_batch_body["results"][2]["reason"] == (
            "批量请求中存在重复事件"
        )
        assert replay_batch_body["results"][3]["status_code"] == 404
        assert dispatch_calls == [True, True, True]
        assert client.post(
            "/api/events/replay",
            json={"event_ids": []},
        ).status_code == 422

        reservation = store.begin_agent_run(
            proposed_run_id="run-web",
            root_run_id=None,
            parent_run_id=None,
            idempotency_key="web-test",
            event_id=None,
            rule_name="review",
            agent_name="reviewer",
            resource_key="github:first:7",
            prompt="测试 Prompt",
            environment={"SECRET": MASK},
            config_revision="revision-test",
            max_attempts=1,
            model_snapshot={
                "execution_mode": "cli",
                "model": "gpt-web",
                "model_source": "runtime",
            },
        )
        assert reservation is not None
        store.append_run_log(
            "run-web",
            stream="stdout",
            event_type="item.completed",
            payload={"message": "完成"},
        )
        store.finish_agent_run(
            AgentResult(
                run_id="run-web",
                root_run_id="run-web",
                agent_name="reviewer",
                status="completed",
                final_message="完成",
            )
        )
        run_detail = client.get("/api/runs/run-web").json()
        assert run_detail["environment"] == {"SECRET": MASK}
        assert run_detail["model_snapshot"] == {
            "execution_mode": "cli",
            "model": "gpt-web",
            "model_source": "runtime",
        }
        assert client.get("/api/runs/run-web/logs").json()[0]["event_type"] == "item.completed"
        stream = client.get("/api/runs/run-web/stream")
        assert "event: item.completed" in stream.text
        assert "event: end" in stream.text

        cancellable = store.begin_agent_run(
            proposed_run_id="run-web-cancel",
            root_run_id=None,
            parent_run_id=None,
            idempotency_key="web-cancel-test",
            event_id=None,
            rule_name="review",
            agent_name="reviewer",
            resource_key="github:first:12",
            prompt="等待执行",
            max_attempts=1,
        )
        assert cancellable is not None
        cancelled = client.post("/api/runs/run-web-cancel/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["accepted"] is True
        assert client.get("/api/runs/run-web-cancel").json()["status"] == "cancelled"
        cancel_logs = client.get("/api/runs/run-web-cancel/logs").json()
        assert cancel_logs[-1]["event_type"] == "run.cancel_requested"
        assert client.post("/api/runs/unknown/cancel").status_code == 404

        static = client.get("/")
        assert static.status_code == 200
        assert "Teamwork Review Agents" in static.text


def test_overview_status_repository_scope_preserves_global_controls(
    tmp_path,
    snapshot_factory,
) -> None:
    """仓库概览与列表使用同一范围，但不改变全局服务状态或扫描操作。"""

    app = create_app(write_config(tmp_path), start_scheduler=False)
    with TestClient(app) as client:
        store = app.state.config_manager.store
        for repository_id, number, state in [("first", 1, "opened"), ("first", 2, "closed"), ("second", 3, "merged")]:
            snapshot = snapshot_factory(provider="provider-main", repository_id=repository_id, number=number, state=state)
            store.save_snapshot_and_events(snapshot, detect_events(None, snapshot, emit_initial=True))
        completed_at = "2026-09-15T12:00:00+00:00"
        store.set_service_state("repository_scan:first", {"completed_at": completed_at, "started_at": "2026-09-15T11:59:00+00:00"})
        runtime = app.state.runtime
        runtime.paused = True
        runtime.running_cycle = True
        runtime.last_started_at = 1234.0
        runtime.last_finished_at = 2345.0

        all_status = client.get("/api/status").json()
        assert all_status["repository_id"] is None
        assert all_status["stats"]["change_requests"]["total"] == 3
        assert client.get("/api/status?repository_id=").json()["stats"] == all_status["stats"]
        first = client.get("/api/status?repository_id=first").json()
        assert first["stats"]["change_requests"] == {"total": 2, "opened": 1, "closed": 1}
        assert first["repository_id"] == "first"
        assert first["repository_last_scan_completed_at"] == completed_at
        for name in ("paused", "running_cycle", "last_started_at", "last_finished_at"):
            assert first[name] == all_status[name]
        # 列表可以继续缩小范围，但概览统计必须统计仓库全部记录。
        page = client.get("/api/change-requests?repository_id=first&status=opened&page=1&limit=1").json()
        assert page["total"] == 1
        assert page["items"][0]["repository_id"] == "first"
        events = client.get("/api/events?repository_id=first&page=1&limit=1").json()
        assert events["total"] == sum(first["stats"]["events"].values())
        assert events["items"][0]["repository_id"] == "first"
        for repository_id, expected_total in [("second", 1), ("unknown", 0)]:
            result = client.get("/api/status", params={"repository_id": repository_id}).json()
            assert result["repository_id"] == repository_id
            assert result["stats"]["change_requests"]["total"] == expected_total
            assert result["repository_last_scan_completed_at"] is None
        assert runtime.paused is True
        assert runtime.running_cycle is True
        assert client.get("/api/status").json()["stats"] == all_status["stats"]


def test_overview_api_filters_status_repository_and_limit(
    tmp_path,
    snapshot_factory,
) -> None:
    """概览 API 应组合过滤条件并支持自定义数量与全部模式。"""

    config_path = write_config(tmp_path)
    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        store = app.state.config_manager.store
        first = snapshot_factory(
            provider="provider-main",
            repository_id="first",
            number=1,
            state="opened",
            updated_at="2026-08-18T10:00:00Z",
        )
        second = snapshot_factory(
            provider="provider-main",
            repository_id="second",
            number=2,
            state="closed",
            updated_at="2026-08-18T09:00:00Z",
        )
        first_event = detect_events(None, first, emit_initial=True)[0]
        second_event = detect_events(None, second, emit_initial=True)[0]
        store.save_snapshot_and_events(first, [first_event])
        store.save_snapshot_and_events(second, [second_event])
        assert store.claim_event(second_event.id, 2)
        store.record_event_dispatches([second_event.id], [])
        store.finish_event(
            second_event.id,
            status="cancelled",
            error="关联 Agent 运行已由管理员取消",
        )

        assert len(client.get("/api/change-requests?limit=1").json()) == 1
        all_snapshots = client.get(
            "/api/change-requests?all_records=true"
        ).json()
        assert [item["snapshot_key"] for item in all_snapshots] == [
            first.key,
            second.key,
        ]
        snapshots_by_number = client.get(
            "/api/change-requests?all_records=true&sort_by=number&sort_direction=desc"
        ).json()
        assert [item["snapshot_key"] for item in snapshots_by_number] == [
            second.key,
            first.key,
        ]
        filtered_snapshots = client.get(
            "/api/change-requests?repository_id=second&status=closed&limit=10"
        ).json()
        assert [item["snapshot_key"] for item in filtered_snapshots] == [second.key]
        multi_status_snapshots = client.get(
            "/api/change-requests?status=opened&status=closed&limit=10"
        ).json()
        assert [item["snapshot_key"] for item in multi_status_snapshots] == [
            first.key,
            second.key,
        ]
        multi_status_page = client.get(
            "/api/change-requests?status=opened&status=closed&page=1&limit=1"
        ).json()
        assert multi_status_page["total"] == 2
        assert multi_status_page["total_pages"] == 2
        first_snapshot_page = client.get(
            "/api/change-requests?page=1&limit=1"
        ).json()
        assert first_snapshot_page["total"] == 2
        assert first_snapshot_page["page"] == 1
        assert first_snapshot_page["total_pages"] == 2
        assert [item["snapshot_key"] for item in first_snapshot_page["items"]] == [
            first.key
        ]
        last_snapshot_page = client.get(
            "/api/change-requests?page=99&limit=1"
        ).json()
        assert last_snapshot_page["page"] == 2
        assert [item["snapshot_key"] for item in last_snapshot_page["items"]] == [
            second.key
        ]
        all_snapshot_page = client.get(
            "/api/change-requests?page=2&all_records=true"
        ).json()
        assert all_snapshot_page["page"] == 1
        assert all_snapshot_page["total_pages"] == 1
        assert len(all_snapshot_page["items"]) == 2
        change_request_detail = client.get(
            "/api/change-request-detail?repository_id=second&number=2"
        )
        assert change_request_detail.status_code == 200
        assert change_request_detail.json()["snapshot_key"] == second.key
        assert [
            item["event_id"]
            for item in change_request_detail.json()["events"]
        ] == [second_event.id]
        assert client.get(
            "/api/change-request-detail?repository_id=second&number=999"
        ).status_code == 404

        assert len(client.get("/api/events?limit=1").json()) == 1
        all_events = client.get("/api/events?all_records=true").json()
        assert [item["event_id"] for item in all_events] == [
            first_event.id,
            second_event.id,
        ]
        events_by_number = client.get(
            "/api/events?all_records=true&sort_by=number&sort_direction=desc"
        ).json()
        assert [item["event_id"] for item in events_by_number] == [
            second_event.id,
            first_event.id,
        ]
        filtered_events = client.get(
            "/api/events?repository_id=second&status=cancelled&limit=10"
        ).json()
        assert [item["event_id"] for item in filtered_events] == [second_event.id]
        multi_status_events = client.get(
            "/api/events?status=pending&status=cancelled&limit=10"
        ).json()
        assert [item["event_id"] for item in multi_status_events] == [
            first_event.id,
            second_event.id,
        ]
        multi_status_event_page = client.get(
            "/api/events?status=pending&status=cancelled&page=1&limit=1"
        ).json()
        assert multi_status_event_page["total"] == 2
        assert multi_status_event_page["total_pages"] == 2
        number_events = client.get("/api/events?number=2&limit=10").json()
        assert [item["event_id"] for item in number_events] == [second_event.id]
        first_event_page = client.get("/api/events?page=1&limit=1").json()
        assert first_event_page["total"] == 2
        assert first_event_page["page"] == 1
        assert first_event_page["total_pages"] == 2
        assert [item["event_id"] for item in first_event_page["items"]] == [
            first_event.id
        ]
        last_event_page = client.get("/api/events?page=99&limit=1").json()
        assert last_event_page["page"] == 2
        assert [item["event_id"] for item in last_event_page["items"]] == [
            second_event.id
        ]

        reservation = store.begin_preflight_run(
            proposed_run_id="web-preflight",
            idempotency_key="first:1:web-preflight",
            event_id=first_event.id,
            repository_id="first",
            number=1,
            head_sha=first.head_sha,
            config_revision="revision-web",
            max_attempts=2,
        )
        assert reservation is not None
        store.initialize_preflight_steps(
            reservation.run_id,
            [{"name": "tests", "command": ["python", "-m", "pytest"]}],
        )
        store.update_preflight_step(
            reservation.run_id,
            0,
            status="running",
            timeout_seconds=120,
        )
        store.update_preflight_step(
            reservation.run_id,
            0,
            status="failure",
            timeout_seconds=120,
            exit_code=1,
        )
        store.finish_preflight_run(
            PreflightResult(
                run_id=reservation.run_id,
                repository_id="first",
                number=1,
                head_sha=first.head_sha,
                status="failure",
                failed_step="tests",
                exit_code=1,
                output="pytest failed",
            )
        )
        agent_reservation = store.begin_agent_run(
            proposed_run_id="web-filter-agent",
            root_run_id=None,
            parent_run_id=None,
            idempotency_key="web-filter-agent-key",
            event_id=first_event.id,
            rule_name="review",
            agent_name="reviewer",
            resource_key=first_event.resource_key,
            prompt="筛选测试",
            max_attempts=1,
        )
        assert agent_reservation is not None
        store.finish_agent_run(
            AgentResult(
                run_id=agent_reservation.run_id,
                root_run_id=agent_reservation.root_run_id,
                agent_name="reviewer",
                status="completed",
            )
        )

        filtered_runs = client.get(
            "/api/runs?repository_id=first&number=1&status_group=success&limit=10"
        ).json()
        assert [item["run_id"] for item in filtered_runs] == [
            agent_reservation.run_id
        ]
        assert client.get("/api/runs?status_group=failure").json() == []
        multi_status_runs = client.get(
            "/api/runs?status_group=success&status_group=failure&limit=10"
        ).json()
        assert [item["run_id"] for item in multi_status_runs] == [
            agent_reservation.run_id
        ]
        assert len(client.get("/api/runs?all_records=true").json()) == 1
        assert client.get("/api/runs?status_group=unknown").status_code == 422
        assert client.get(
            "/api/runs?status=completed&status_group=success"
        ).status_code == 422

        preflight_summaries = client.get("/api/preflight-runs").json()
        assert preflight_summaries[0]["run_id"] == reservation.run_id
        assert preflight_summaries[0]["event_type"] == first_event.type
        assert preflight_summaries[0]["trigger_source"] == "event"
        assert preflight_summaries[0]["phase"] == "finished"
        assert "output" not in preflight_summaries[0]
        filtered_preflights = client.get(
            "/api/preflight-runs?repository_id=first&number=1"
            "&status_group=failure&limit=10"
        ).json()
        assert [item["run_id"] for item in filtered_preflights] == [
            reservation.run_id
        ]
        assert client.get(
            "/api/preflight-runs?status_group=waiting"
        ).json() == []
        multi_status_preflights = client.get(
            "/api/preflight-runs?status_group=running"
            "&status_group=failure&limit=10"
        ).json()
        assert [item["run_id"] for item in multi_status_preflights] == [
            reservation.run_id
        ]
        assert len(
            client.get("/api/preflight-runs?all_records=true").json()
        ) == 1
        assert client.get(
            "/api/preflight-runs?status=failure&status_group=failure"
        ).status_code == 422
        preflight_detail = client.get(
            f"/api/preflight-runs/{reservation.run_id}"
        ).json()
        assert preflight_detail["output"] == "pytest failed"
        assert preflight_detail["steps"][0]["name"] == "tests"
        assert preflight_detail["steps"][0]["command"] == ["python", "-m", "pytest"]
        assert preflight_detail["steps"][0]["status"] == "failure"
        assert preflight_detail["linked_events"][0]["event_id"] == first_event.id
        log_id = store.append_preflight_log(
            reservation.run_id,
            stream="stdout",
            event_type="output",
            payload="live pytest output\n",
        )
        preflight_logs = client.get(
            f"/api/preflight-runs/{reservation.run_id}/logs"
        ).json()
        assert preflight_logs == [
            {
                "id": log_id,
                "run_id": reservation.run_id,
                "created_at": preflight_logs[0]["created_at"],
                "stream": "stdout",
                "event_type": "output",
                "payload": "live pytest output\n",
            }
        ]
        superseded = store.begin_preflight_run(
            proposed_run_id="web-preflight-superseded",
            idempotency_key="second:2:web-preflight-superseded",
            event_id=second_event.id,
            repository_id="second",
            number=2,
            head_sha=second.head_sha,
            config_revision="revision-web",
            max_attempts=2,
        )
        assert superseded is not None
        store.finish_preflight_run(
            PreflightResult(
                run_id=superseded.run_id,
                repository_id="second",
                number=2,
                head_sha=second.head_sha,
                status="superseded",
                error="事件 Head 已被后续提交取代",
            )
        )
        superseded_runs = client.get(
            "/api/preflight-runs?status=superseded"
        ).json()
        assert [item["run_id"] for item in superseded_runs] == [superseded.run_id]
        superseded_detail = client.get(
            f"/api/preflight-runs/{superseded.run_id}"
        ).json()
        assert superseded_detail["status"] == "superseded"
        assert superseded_detail["error"] == "事件 Head 已被后续提交取代"
        assert client.get("/api/preflight-runs/missing").status_code == 404
        assert client.get("/api/events?status=unknown").status_code == 422
        assert client.get("/api/events?number=0").status_code == 422
        assert client.get("/api/events?sort_by=unknown").status_code == 422
        assert client.get("/api/events?sort_direction=sideways").status_code == 422
        assert client.get("/api/change-requests?status=unknown").status_code == 422
        assert client.get("/api/change-requests?sort_by=unknown").status_code == 422
        assert client.get(
            "/api/change-requests?sort_direction=sideways"
        ).status_code == 422


def test_codex_runtime_options_report_catalog_and_user_model(
    tmp_path,
    monkeypatch,
) -> None:
    """运行时接口应返回本机模型目录和可验证的用户模型来源。"""

    config_path = write_config(tmp_path)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model = "gpt-user"\n'
        'model_reasoning_effort = "high"\n'
        'service_tier = "fast"\n'
        'model_verbosity = "low"\n'
        'personality = "friendly"\n'
        'web_search = "live"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/bin/sh\n"
        "printf '%s' '{\"models\":[{\"slug\":\"gpt-test\",\"display_name\":\"GPT Test\",\"default_reasoning_level\":\"medium\",\"supported_reasoning_levels\":[{\"effort\":\"low\"},{\"effort\":\"medium\"}],\"additional_speed_tiers\":[\"fast\"]}]}'\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["runtime"] = {"codex_binary": str(fake_codex)}
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    async def effective_config(*_args):
        return CodexRuntimeSnapshot(config={
            "model": "gpt-user",
            "model_reasoning_effort": "high",
            "service_tier": "priority",
            "model_verbosity": "low",
            "personality": "friendly",
            "web_search": "live",
            "credential": "不得返回的配置",
        }, models_error="model/list 不可用")

    monkeypatch.setattr(
        "teamwork_review_agents.webapp.read_codex_runtime_snapshot",
        effective_config,
    )

    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        result = client.get("/api/codex/runtime-options").json()

    assert result["models"][0]["slug"] == "gpt-test"
    assert result["models"][0]["supported_reasoning_levels"] == ["low", "medium"]
    assert result["models"][0]["supports_fast_mode"] is True
    assert result["catalog_source"] == "bundled"
    assert result["user_model"] == "gpt-user"
    assert result["inherited_model"] == {
        "value": "gpt-user",
        "source": "codex",
        "label": "继承 Codex 有效配置（gpt-user）",
    }
    assert result["codex_model"] == "gpt-user"
    assert result["codex_model_source"] == "codex"
    assert result["inherited_settings"] == {
        "model_reasoning_effort": {
            "value": "high",
            "source": "codex",
            "known": True,
        },
        "fast_mode": {"value": "fast", "source": "codex", "known": True},
        "model_verbosity": {
            "value": "low",
            "source": "codex",
            "known": True,
        },
        "personality": {
            "value": "friendly",
            "source": "codex",
            "known": True,
        },
        "web_search": {"value": "live", "source": "codex", "known": True},
    }
    assert "credential" not in result
    assert "不得返回的配置" not in str(result)


@pytest.mark.parametrize("models", [[], [{"model": "fresh-model", "displayName": "Fresh", "private": "不得返回"}]])
def test_codex_runtime_options_live_catalog_does_not_change_config(tmp_path, monkeypatch, models):
    """HTTP 目录刷新只读，成功空列表不回填旧缓存，不返回配置或模型的私密字段。"""

    config_path = write_config(tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    (home / "models_cache.json").write_text(
        '{"models":[{"slug":"old","visibility":"list"}]}', encoding="utf-8",
    )
    from types import SimpleNamespace
    from teamwork_review_agents import codex_settings
    monkeypatch.setattr(codex_settings, "inspect_codex_binary", lambda *_: {})
    monkeypatch.setattr(codex_settings, "inspect_managed_sandbox", lambda *_: SimpleNamespace(as_dict=lambda: {}))

    async def snapshot(binary, selected_home):
        assert selected_home == home
        return CodexRuntimeSnapshot(config={"model": "keep-selected", "private": "不得返回"}, models=models)

    monkeypatch.setattr("teamwork_review_agents.webapp.read_codex_runtime_snapshot", snapshot)
    app = create_app(config_path, start_scheduler=False)
    before = config_path.read_bytes()
    with TestClient(app) as client:
        response = client.get("/api/codex/runtime-options")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["catalog_source"] == "app_server"
    assert [item["slug"] for item in result["models"]] == (["fresh-model"] if models else [])
    assert result["inherited_model"]["value"] == "keep-selected"
    assert "不得返回" not in response.text
    assert config_path.read_bytes() == before


def test_codex_runtime_options_fall_back_to_visible_account_models(
    tmp_path,
    monkeypatch,
) -> None:
    """实时查询失败才回退账号可见模型，并明确标记回退。"""

    config_path = write_config(tmp_path)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "models_cache.json").write_text(
        '{"client_version":"0.148.0","models":['
        '{"slug":"gpt-5.3-codex-spark","display_name":"GPT-5.3-Codex-Spark",'
        '"visibility":"list","default_reasoning_level":"medium",'
        '"supported_reasoning_levels":[{"effort":"low"},{"effort":"high"}]},'
        '{"slug":"hidden-model","display_name":"Hidden",'
        '"visibility":"hide","supported_reasoning_levels":[]}]}',
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/bin/sh\n"
        "printf '%s' '{\"models\":[{\"slug\":\"legacy-bundled\"}]}'\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["runtime"] = {"codex_binary": str(fake_codex)}
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    async def effective_config(*_args):
        return CodexRuntimeSnapshot(config={}, models_error="model/list 不可用")

    monkeypatch.setattr(
        "teamwork_review_agents.webapp.read_codex_runtime_snapshot",
        effective_config,
    )

    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        result = client.get("/api/codex/runtime-options").json()

    assert result["catalog_source"] == "account_cache"
    assert result["catalog_error"] == "model/list 不可用"
    assert "可能已过期" in result["catalog_warning"]
    assert result["models"] == [
        {
            "slug": "gpt-5.3-codex-spark",
            "display_name": "GPT-5.3-Codex-Spark",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": ["low", "high"],
            "supports_fast_mode": False,
        }
    ]


def test_codex_runtime_options_degrades_when_app_server_diagnostics_fail(
    tmp_path,
    monkeypatch,
) -> None:
    """App Server 诊断失败时运行时选项接口仍应返回可用响应。"""

    config_path = write_config(tmp_path)

    async def effective_config(*_args):
        return CodexRuntimeSnapshot(config_error="Codex App Server 单条响应超过安全上限（8 MiB）")

    def runtime_options(*args):
        return {
            "effective_config": args[4],
            "effective_config_error": args[5],
        }

    monkeypatch.setattr(
        "teamwork_review_agents.webapp.read_codex_runtime_snapshot",
        effective_config,
    )
    monkeypatch.setattr(
        "teamwork_review_agents.webapp.inspect_runtime_options",
        runtime_options,
    )

    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        response = client.get("/api/codex/runtime-options")

    assert response.status_code == 200
    assert response.json() == {
        "effective_config": None,
        "effective_config_error": "Codex App Server 单条响应超过安全上限（8 MiB）",
    }


def test_codex_runtime_options_use_known_defaults_and_unknown_markers(
    tmp_path,
    monkeypatch,
) -> None:
    """未配置的公开默认应解析，未公开值应保持未知。"""

    config_path = write_config(tmp_path)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/bin/sh\n"
        "printf '%s' '{\"models\":[]}'\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["runtime"] = {"codex_binary": str(fake_codex)}
    config_path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    async def effective_config(*_args):
        return CodexRuntimeSnapshot(config={}, models=[])

    monkeypatch.setattr(
        "teamwork_review_agents.webapp.read_codex_runtime_snapshot",
        effective_config,
    )

    app = create_app(config_path, start_scheduler=False)
    with TestClient(app) as client:
        settings = client.get("/api/codex/runtime-options").json()[
            "inherited_settings"
        ]

    assert settings["fast_mode"] == {
        "value": "standard",
        "source": "builtin",
        "known": True,
    }
    assert settings["web_search"] == {
        "value": "cached",
        "source": "builtin",
        "known": True,
    }
    assert settings["model_reasoning_effort"] == {
        "value": None,
        "source": "unknown",
        "known": False,
    }
    assert settings["model_verbosity"]["known"] is False
    assert settings["personality"]["known"] is False


def test_user_config_fallback_does_not_guess_missing_layered_values(tmp_path) -> None:
    """无法读取完整配置分层时，缺失字段必须保持未知。"""

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("", encoding="utf-8")

    settings, error = read_user_inherited_settings(codex_home)

    assert error is None
    assert settings["fast_mode"] == {
        "value": None,
        "source": "unknown",
        "known": False,
    }
    assert settings["web_search"] == {
        "value": None,
        "source": "unknown",
        "known": False,
    }


def test_repository_agent_environment_isolated_from_other_runs(tmp_path, monkeypatch):
    """运行副本按名称选择覆盖层，独立项不会流到子 Agent、其他仓库或公共任务。"""

    path = write_config(tmp_path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["agents"]["child"] = {"prompt": "子任务"}
    document["repositories"][0]["agent_environment"] = {
        "reviewer": {
            "LEVEL": {"from_system": "TEST_REVIEW_LEVEL", "secret": True, "expose_to_process": False},
            "ONLY_ROOT": {"value": "yes", "expose_to_process": False},
            "RUN_ID": "不覆盖系统变量",
            "GITHUB_TEST_TOKEN": "test-private",
        },
        "child": {"CHILD_ONLY": "child"},
    }
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setenv("TEST_REVIEW_LEVEL", "private-level")
    config = load_config(path)
    first, second = config.repositories
    root = config.agents["reviewer"].model_copy(deep=True)
    result = resolve_environment(config, first, root, None, "run", agent_name="reviewer")
    assert result.all_values["LEVEL"] == "private-level"
    assert result.prompt_values["LEVEL"] == ""
    assert result.audit_values["LEVEL"] == MASK
    assert "LEVEL" not in result.process_values
    assert result.prompt_values["ONLY_ROOT"] == "yes"
    assert "ONLY_ROOT" not in result.process_values
    assert result.prompt_values["RUN_ID"] == "run"
    assert result.prompt_values["GITHUB_TEST_TOKEN"] == ""
    assert result.process_values["GITHUB_TEST_TOKEN"] == "test-private"
    assert result.audit_values["GITHUB_TEST_TOKEN"] == MASK
    assert resolve_provider_token(config, config.providers[first.provider], first) == "provider-secret"
    child = resolve_environment(config, first, config.agents["child"], None, "sub", agent_name="child")
    assert child.prompt_values["LEVEL"] == "repository"
    assert child.prompt_values["CHILD_ONLY"] == "child"
    assert "ONLY_ROOT" not in child.all_values
    assert "ONLY_ROOT" not in resolve_environment(config, second, root, None, "other", agent_name="reviewer").all_values
    shared = resolve_repository_process_environment(config, first, "ci")
    assert "ONLY_ROOT" not in shared.all_values and "CHILD_ONLY" not in shared.all_values
    assert shared.process_values["LEVEL"] == "repository"
    assert shared.process_values["GITHUB_TEST_TOKEN"] == "provider-secret"


def test_repository_agent_environment_masked_save_and_rename(tmp_path):
    """仓库局部保存、Agent 更名和删除都应保留正确的配置归属和脱敏行为。"""

    manager = ConfigManager(write_config(tmp_path))
    repo = manager.document()["repositories"][0]
    repo["agent_environment"] = {"reviewer": {
        "GITHUB_TEST_TOKEN": "nested-test-value",
        "CUSTOM": {"value": "nested-custom", "secret": True},
    }}
    manager.save_repository(expected_revision=manager.config.revision, original_id="first",
                            repository_id="first", repository=repo)
    masked = manager.document()["repositories"][0]
    assert masked["agent_environment"]["reviewer"]["GITHUB_TEST_TOKEN"]["value"] == MASK
    assert masked["agent_environment"]["reviewer"]["CUSTOM"]["value"] == MASK
    masked["display_name"] = "新名称"
    manager.save_repository(expected_revision=manager.config.revision, original_id="first",
                            repository_id="first", repository=masked)
    agent = manager.document()["agents"]["reviewer"]
    updated = manager.save_agent(expected_revision=manager.config.revision, original_name="reviewer",
                                 name="renamed", agent=agent)
    mapping = updated.repositories[0].agent_environment
    assert list(mapping) == ["renamed"]
    assert mapping["renamed"]["GITHUB_TEST_TOKEN"].value == "nested-test-value"
    assert mapping["renamed"]["CUSTOM"].value == "nested-custom"
    updated = manager.delete_agent(expected_revision=updated.revision, name="renamed")
    assert not updated.repositories[0].agent_environment


@pytest.mark.parametrize("agent, key", [("missing", "OK"), ("reviewer", "invalid-name")])
def test_repository_agent_environment_rejects_unknown_references(tmp_path, agent, key):
    """与已有的仓库配置使用相同的引用和变量名称约束。"""

    path = write_config(tmp_path)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["repositories"][0]["agent_environment"] = {agent: {key: "test"}}
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(ValueError, match="环境变量"):
        load_config(path)


def test_repository_prompt_variable_catalog(tmp_path):
    """按 Agent 返回模板名称，坏模板独立报错，结果不包含内容、变量值和局部变量。"""

    path = write_config(tmp_path)
    (tmp_path / "example.md").write_text("内部文字 {{ FILE_VAR }} {{ RUN_ID }} {{ FILE_VAR }}", encoding="utf-8")
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["agents"]["file"] = {"prompt_file": "./example.md"}
    document["agents"]["broken"] = {"prompt": "私有文本 {{ BAD + }}"}
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with TestClient(create_app(path, start_scheduler=False)) as client:
        response = client.get("/api/prompts/agent-variables")
        assert response.status_code == 200
        catalog = response.json()
        assert catalog["names"]["file"] == ["FILE_VAR"]
        assert catalog["names"]["reviewer"] == ["LEVEL", "GLOBAL_SECRET", "MISSING"]
        assert "RUN_ID" in catalog["reserved"]
        assert "broken" in catalog["errors"]
        for text in ("私有文本", "内部文字", "provider-secret", "first-secret"):
            assert text not in response.text


def test_browser_config_versions_and_stale_full_save(tmp_path):
    """两个浏览器从同一版本开始，后提交者不能覆盖先提交者的结果。"""

    app = create_app(write_config(tmp_path), start_scheduler=False)
    with TestClient(app) as client:
        initial = client.get("/api/config").json()
        draft = client.get("/api/config").json()
        initial["document"]["environment"]["global"]["LEVEL"] = "latest"
        result = client.put("/api/config", json=initial)
        assert result.status_code == 200
        saved = result.json()
        assert draft["revision"] != saved["revision"]
        # 关闭调度器时也能观察到保存版本，且无需额外触发扫描。
        status = client.get("/api/status").json()
        assert status["saved_config_revision"] == saved["revision"]
        draft["document"]["environment"]["global"]["LEVEL"] = "stale"
        assert client.put("/api/config", json=draft).status_code == 409
        missing = client.put("/api/config", json={"document": draft["document"]})
        assert missing.status_code == 422 and "stale" not in missing.text
        current = client.get("/api/config").json()
        assert current["revision"] == saved["revision"]
        assert current["document"]["environment"]["global"]["LEVEL"] == "latest"
        assert current["document"]["environment"]["global"]["GITHUB_TEST_TOKEN"]["value"] == MASK
        assert client.post("/api/config/validate", json={"document": current["document"]}).status_code == 200


def test_ui_version_available_only_with_ready_assets(tmp_path):
    """构建完成前不能让浏览器加载缺少脚本的入口。"""

    from teamwork_review_agents.webapp import _ui_version

    index = tmp_path / "index.html"
    assert _ui_version(index) is None
    assets = tmp_path / "assets"
    assets.mkdir()
    version = "a" * 24
    index.write_text(f'<meta name="teamwork-ui-version" content="{version}">'
                     '<script src="/assets/example.js"></script><link href="/assets/example.css">')
    (assets / "example.js").touch()
    assert _ui_version(index) is None
    (assets / "example.css").touch()
    assert _ui_version(index) == version
    index.write_text(index.read_text().replace(version, "b" * 24))
    assert _ui_version(index) == "b" * 24


def test_browser_build_matches_served_entry(tmp_path):
    """浏览器当前读取的构建标识与状态接口一致，入口缓存要求重新验证。"""

    with TestClient(create_app(write_config(tmp_path), start_scheduler=False)) as client:
        version = client.get("/api/status").json()["ui_version"]
        assert version
        for path in ["/", "/index.html"]:
            entry = client.get(path)
            assert f'name="teamwork-ui-version" content="{version}"' in entry.text
            assert "no-cache" in entry.headers["cache-control"]
