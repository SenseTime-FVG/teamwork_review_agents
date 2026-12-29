"""快速配置的范围矩阵、原子保存、凭据保护及仓库 Skill 隔离。"""

import copy
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from teamwork_review_agents import quick_setup
from teamwork_review_agents.codex_model_runner import _instructions
from teamwork_review_agents.config import AgentConfig, RepositoryConfig, effective_skill_ids
from teamwork_review_agents.config_manager import ConfigManager, ConfigRevisionConflict
from teamwork_review_agents.environment import resolve_provider_token
from teamwork_review_agents.git_auth import current_git_environment
from teamwork_review_agents.quick_setup import SetupRequest, apply_rule_selection, check_setup_connection
from teamwork_review_agents.webapp import create_app
from teamwork_review_agents.workspace import WorkspaceError


@pytest.fixture
def setup_manager(tmp_path):
    """保留一个暂时停用仓库，确保范围转换不会丢掉它的规则关系。"""

    document = {
        "database": {"path": "./state.db"},
        "providers": {"github": {"kind": "github", "base_url": "https://api.github.com", "token_env": "GITHUB_TOKEN"}},
        "environment": {"global": {"GITHUB_TOKEN": {"value": "old-secret", "secret": True}}},
        "repositories": [
            {"id": name, "provider": "github", "project": f"owner/{name}", "workspace": f"./{name}", "enabled": name != "old-b"}
            for name in ("old-a", "old-b")
        ],
        "agents": {"review": {"prompt": "审核", "allowed_sub_agents": ["child"]}, "child": {"prompt": "辅助"}},
        "rules": [
            {"name": "all", "events": ["change_request.opened"], "agents": ["review"], "deduplicate_per_scan": True},
            {"name": "some", "events": ["change_request.commits_changed"], "agents": ["review"], "repositories": ["old-a"]},
            {"name": "off", "events": ["change_request.merged"], "agents": ["review"], "enabled": False},
        ],
        "scheduled_rules": [{"name": "all", "agents": ["review"], "schedule": {"kind": "cron", "cron": "0 * * * *"}}],
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    return ConfigManager(path)


def draft(manager, **kwargs):
    """按当前配置版本生成新仓库请求，避免使用真实凭据。"""

    return SetupRequest(**{
        "revision": manager.config.revision, "kind": "github", "base_url": "https://api.github.com",
        "remote": "https://github.com/owner/new.git", "token": "setup-test-secret", **kwargs,
    })


@pytest.mark.parametrize("scope, enabled, selected, expected_scope, expected_enabled", [
    (None, True, True, None, True),
    ([], True, True, [], True),
    ([], True, False, ["old-a", "old-b"], True),
    (["old-a"], True, True, ["old-a", "new"], True),
    (["old-a"], True, False, ["old-a"], True),
    (["new"], True, False, [], False),
    ([], False, True, ["new"], True),
    (["old-a"], False, True, ["new"], True),
    (["old-a"], False, False, ["old-a"], False),
])
def test_rule_scope_matrix(scope, enabled, selected, expected_scope, expected_enabled):
    """全量、白名单、关闭三种原状态均只改变目标仓库的适用性。"""

    rule = {"name": "dynamic", "repositories": scope, "enabled": enabled, "agents": ["worker"]}
    original = copy.deepcopy(rule)
    result = apply_rule_selection(rule, "new", ["old-a", "old-b"], selected)
    assert result["repositories"] == expected_scope
    assert result["enabled"] is expected_enabled
    assert rule == original


def test_first_repository_unselected_rule_is_disabled():
    """零仓库不应被写成空白名单并错误启用全局规则。"""

    assert apply_rule_selection({"enabled": True}, "first", [], False) == {"enabled": False, "repositories": []}


def test_preview_then_atomic_save_preserves_other_configuration(setup_manager):
    """预览不落盘；完成时同步保存仓库、Token 和两类动态规则。"""

    manager = setup_manager
    original = manager.path.read_bytes()
    request = draft(manager, event_rules=["all", "off"])
    preview, repository_id = manager.prepare_setup(request)
    assert manager.path.read_bytes() == original
    assert not preview.repository_map()[repository_id].workspace.exists()
    config, saved_id = manager.prepare_setup(request, persist=True)
    assert saved_id == repository_id
    assert config.rules[0].repositories is None
    assert config.rules[1].repositories == ["old-a"]
    assert config.rules[2].repositories == [repository_id]
    assert config.scheduled_rules[0].repositories == ["old-a", "old-b"]
    assert config.rules[0].deduplicate_per_scan
    repository = config.repository_map()[repository_id]
    credential = repository.environment["GITHUB_TOKEN"]
    assert credential.secret and credential.expose_to_process and not credential.expose_to_prompt
    assert resolve_provider_token(config, config.providers[repository.provider], repository) == "setup-test-secret"
    assert resolve_provider_token(config, config.providers["github"], config.repositories[0]) == "old-secret"
    assert repository.allowed_skills is None
    assert config.runtime.default_model.provider == "codex-cli"
    assert "setup-test-secret" not in str(manager.document())
    assert len(config.providers) == 1
    with pytest.raises(ConfigRevisionConflict):
        manager.prepare_setup(request, persist=True)


def test_reject_duplicate_and_allow_explicit_update(setup_manager):
    """同平台项目必须明确更新，保留旧仓库身份、目录与停用状态。"""

    manager = setup_manager
    with pytest.raises(ValueError, match="已配置"):
        manager.prepare_setup(draft(manager, remote="https://github.com/owner/old-b.git"))
    config, repository_id = manager.prepare_setup(draft(
        manager, remote="git@github.com:owner/old-b.git", existing_repository_id="old-b",
        token_source="existing", display_name="新名称", scheduled_rules=["all"],
    ), persist=True)
    assert repository_id == "old-b" and len(config.repositories) == 2
    repository = config.repository_map()[repository_id]
    assert not repository.enabled and repository.workspace == manager.path.parent / "old-b"
    assert config.rules[0].repositories == ["old-a"]
    assert config.scheduled_rules[0].repositories == []


@pytest.mark.parametrize("overrides", [
    {"event_rules": ["不存在"]},
    {"token": "********"},
    {"base_url": "http://api.github.com"},
    {"remote": "https://user:secret@github.com/owner/repo.git"},
    {"remote": "http://github.com/owner/repo.git"},
    {"remote": "https://evil.example/owner/repo.git"},
    {"remote": "https://github.com/owner/repo.git?token=secret"},
    {"remote": "--upload-pack=unsafe"},
    {"token_source": "existing"},
    {"token_source": "system", "token_system_variable": "INVALID-NAME"},
    {"use_skills": True, "event_rules": ["all"], "agent_skills": {"review": ["missing"]}},
])
def test_invalid_draft_cannot_partially_save(setup_manager, overrides):
    """所有配置校验必须在任何落盘动作之前完成。"""

    previous = setup_manager.path.read_bytes()
    with pytest.raises(ValueError):
        setup_manager.prepare_setup(draft(setup_manager, **overrides), persist=True)
    assert setup_manager.path.read_bytes() == previous


@pytest.mark.parametrize("register", [False, True])
def test_setup_registers_explicit_additions_without_granting_access(setup_manager, tmp_path, register):
    """明确添加的目录完成后才注册，旧客户端仍忽略未选目录，两者都不改变授权。"""

    manager = setup_manager
    directory = tmp_path / "draft"
    directory.mkdir()
    (directory / "SKILL.md").write_text("---\nname: local-review\ndescription: 本地审核\n---\n说明", encoding="utf-8")
    request = draft(
        manager, event_rules=["all"], allowed_skills=None,
        new_skills={"local": "./draft"}, register_new_skills=register,
    )
    original = manager.path.read_bytes()
    preview, key = manager.prepare_setup(request)
    assert ("local" in preview.skills) is register
    assert manager.path.read_bytes() == original
    saved, _ = manager.prepare_setup(request, persist=True)
    assert ("local" in saved.skills) is register
    repository = saved.repository_map()[key]
    assert repository.allowed_skills is None
    assert repository.agent_skills == {}
    assert saved.agents["review"].skills == []
    assert effective_skill_ids(saved.agents["review"], repository, "review") == []


def test_gitlab_system_token_and_scoped_skills(setup_manager, tmp_path, monkeypatch):
    """自建 GitLab、子组项目、宿主机 Token 与 sub-agent 独立 Skill 分配。"""

    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: test-skill\ndescription: 测试技能\n---\n技能正文", encoding="utf-8")
    monkeypatch.setenv("SETUP_GITLAB_TOKEN", "gitlab-test-secret")
    request = draft(setup_manager, kind="gitlab", base_url="https://git.example.com/api/v4",
                    remote="ssh://git@git.example.com/group/sub/project.git", token_source="system",
                    token_system_variable="SETUP_GITLAB_TOKEN", event_rules=["all"], use_skills=True,
                    new_skills={"test-skill": str(skill), "unused": "/missing/unused-skill"}, agent_skills={"child": ["test-skill"]})
    config, repository_id = setup_manager.prepare_setup(request, persist=True)
    repository = config.repository_map()[repository_id]
    assert "unused" not in config.skills
    assert repository.project == "group/sub/project"
    assert resolve_provider_token(config, config.providers[repository.provider], repository) == "gitlab-test-secret"
    assert effective_skill_ids(config.agents["child"], repository, "child") == ["test-skill"]
    assert effective_skill_ids(config.agents["review"], repository, "review") == []
    assert config.agents["child"].skills == []
    assert effective_skill_ids(config.agents["child"], config.repositories[0], "child") == []
    # 共享工作区时仅子 Agent 的清单包含该 Skill，双方都不预载正文。
    for name in ("child", "review"):
        instructions = _instructions(
            repository=repository,
            agent=config.agents[name],
            agent_name=name,
            personality=None,
            skill_files={"test-skill": skill / "SKILL.md"},
        )
        assert ("测试技能" in instructions) == (name == "child")
        assert "技能正文" not in instructions
    updated = setup_manager.save_agent(expected_revision=config.revision, name="renamed", original_name="child", agent={"prompt": "辅助"})
    assert "renamed" in updated.repository_map()[repository_id].agent_skills
    deleted = setup_manager.delete_agent(expected_revision=updated.revision, name="renamed")
    assert "renamed" not in deleted.repository_map()[repository_id].agent_skills


def test_independent_policy_replaces_both_defaults():
    """只有显式配置的 Agent 可以独立于仓库和 Agent 默认策略。"""

    agent = AgentConfig(prompt="测试", skills=["global"])
    repository = RepositoryConfig(id="repo", provider="github", project="a/b", workspace=".", agent_skills={"worker": ["local", "global"]}, allowed_skills=["local"])
    assert effective_skill_ids(agent, repository, "worker") == ["local", "global"]
    repository.allowed_skills = None
    assert effective_skill_ids(agent, repository, "worker") == ["local", "global"]
    assert effective_skill_ids(agent, repository, "other") == []


def test_setup_keeps_dynamic_policy_and_unrelated_agent_overrides(setup_manager):
    """向导保留显式禁用与动态全部，未参与当前规则的独立项不受影响。"""

    manager = setup_manager
    request = draft(
        manager, event_rules=["all"], allowed_skills=None,
        agent_skills={"child": "all", "review": None},
    )
    config, key = manager.prepare_setup(request, persist=True)
    assert config.repository_map()[key].agent_skills == {"child": "all", "review": None}
    config, _ = manager.prepare_setup(draft(
        manager, existing_repository_id=key, token_source="existing", allowed_skills="all",
    ), persist=True)
    assert config.repository_map()[key].allowed_skills == "all"
    assert config.repository_map()[key].agent_skills == {"child": "all", "review": None}
    config, _ = manager.prepare_setup(draft(
        manager, existing_repository_id=key, token_source="existing", event_rules=["all"],
        allowed_skills="all", agent_skills={"child": None},
    ))
    assert config.repository_map()[key].agent_skills == {"child": None}


def test_setup_environment_preview_and_save(setup_manager):
    """第 5 步随仓库一次提交，预览只列名称，独立配置不改变共享 Agent。"""

    manager = setup_manager
    client = TestClient(create_app(manager.path, start_scheduler=False))
    original = manager.path.read_bytes()
    payload = draft(manager, scheduled_rules=["all"]).model_dump(mode="json")
    payload.update(
        token="test-credential",
        environment={
            "REVIEW_SKILLS": "demo-review",
            "SETTING": {"from_system": "LOCAL_SETTING", "expose_to_process": False},
            "PRIVATE": {"value": "private-public-value", "secret": True},
        },
        agent_environment={
            "child": {"PRIVATE": {"value": "private-child-value", "secret": True}},
            "review": {"REVIEW_SKILLS": {"value": "another-review", "expose_to_process": False}},
        },
    )
    preview = client.post("/api/setup/preview", json=payload)
    assert preview.status_code == 200, preview.text
    assert manager.path.read_bytes() == original
    assert preview.json()["environment_names"] == ["REVIEW_SKILLS", "SETTING", "PRIVATE"]
    assert preview.json()["agent_environment_names"] == {"child": ["PRIVATE"], "review": ["REVIEW_SKILLS"]}
    for value in ("demo-review", "another-review", "LOCAL_SETTING"):
        assert value not in preview.text
    saved = client.post("/api/setup/complete", json=payload)
    assert saved.status_code == 200, saved.text
    repo = saved.json()["document"]["repositories"][-1]
    assert repo["environment"]["PRIVATE"]["value"] == "********"
    assert repo["agent_environment"]["child"]["PRIVATE"]["value"] == "********"
    manager.reload_if_changed()
    config = manager.config.repository_map()[repo["id"]]
    assert config.environment["GITHUB_TOKEN"].value == "test-credential"
    assert config.environment["SETTING"].from_system == "LOCAL_SETTING"
    assert not config.environment["SETTING"].expose_to_process
    assert config.agent_environment["review"]["REVIEW_SKILLS"].value == "another-review"
    assert not manager.config.agents["review"].environment
    assert not manager.config.repository_map()["old-a"].environment
    with manager.store.connect() as connection:
        versions = str([tuple(row) for row in connection.execute("SELECT * FROM config_versions")])
    for value in ("test-credential", "private-public-value", "private-child-value"):
        assert value not in preview.text + saved.text + versions


def test_setup_environment_update_skip_and_clear(setup_manager):
    """同名掩码分别还原，未选规则的独立配置保留，显式清空不影响第 2 步。"""

    manager = setup_manager
    original = manager.document(mask_secrets=False)
    original["agents"]["other"] = {"prompt": "其他规则"}
    original["repositories"][0].update(
        environment={
            "GITHUB_TOKEN": {"secret": True, "value": "existing-provider", "expose_to_process": False},
            "SHARED": {"secret": True, "value": "original-public"},
        },
        agent_environment={
            "child": {"SHARED": {"secret": True, "value": "original-child"}},
            "other": {"OTHER": "unchanged"},
        },
    )
    manager.path.write_text(yaml.safe_dump(original), encoding="utf-8")
    manager.reload_if_changed()
    target = dict(existing_repository_id="old-a", remote="https://github.com/owner/old-a",
                  token_source="existing", event_rules=["all"])
    config, key = manager.prepare_setup(draft(manager, **target))
    assert config.repository_map()[key].environment == manager.config.repository_map()[key].environment
    assert config.repository_map()[key].agent_environment == manager.config.repository_map()[key].agent_environment
    masked = {"secret": True, "value": "********", "expose_to_process": False}
    config, _ = manager.prepare_setup(draft(
        manager, **target, environment={"SHARED": masked, "NEW": True},
        agent_environment={"child": {"SHARED": masked}, "review": {}},
    ), persist=True)
    repo = config.repository_map()[key]
    assert repo.environment["SHARED"].value == "original-public"
    assert repo.agent_environment["child"]["SHARED"].value == "original-child"
    assert not repo.agent_environment["child"]["SHARED"].expose_to_process
    assert repo.agent_environment["other"]["OTHER"].value == "unchanged"
    assert "review" not in repo.agent_environment
    cleared, _ = manager.prepare_setup(draft(manager, **target, environment={}, agent_environment={}), persist=True)
    repo = cleared.repository_map()[key]
    assert set(repo.environment) == {"GITHUB_TOKEN"}
    assert repo.environment["GITHUB_TOKEN"].value == "existing-provider"
    assert not repo.environment["GITHUB_TOKEN"].expose_to_process
    assert set(repo.agent_environment) == {"other"}


@pytest.mark.parametrize("changes", [
    {"agent_environment": {"child": {"A": "out-of-scope"}}},
    {"environment": {"GITHUB_TOKEN": {"value": "duplicate"}}},
    {"environment": {"RENAMED": {"secret": True, "value": "********"}}},
    {"environment": {"BAD-NAME": {"secret": True, "value": "invalid-secret"}}},
])
def test_setup_invalid_variables_cannot_partially_save(setup_manager, changes):
    """未选 Agent、重复凭证、失去来源的掩码和非法变量名都不能部分写入。"""

    original = setup_manager.path.read_bytes()
    with pytest.raises(ValueError):
        setup_manager.prepare_setup(draft(setup_manager, **changes), persist=True)
    assert setup_manager.path.read_bytes() == original


def test_setup_api_masks_success_error_and_validation(setup_manager):
    """成功、业务失败及请求体格式错误均不能返回 Token 明文。"""

    client = TestClient(create_app(setup_manager.path, start_scheduler=False))
    payload = draft(setup_manager, event_rules=["all"]).model_dump(mode="json")
    payload["token"] = "visible-only-in-request"
    original = setup_manager.path.read_bytes()
    preview = client.post("/api/setup/preview", json=payload)
    assert preview.status_code == 200, preview.text
    assert setup_manager.path.read_bytes() == original
    invalid = client.post("/api/setup/preview", json={**payload, "kind": "unsupported"})
    missing = client.post("/api/setup/preview", json={"token": payload["token"]})
    invalid_skill = client.post("/api/setup/preview", json={
        **payload, "use_skills": True, "agent_skills": {"review": [payload["token"]]},
    })
    assert invalid.status_code == missing.status_code == 422
    assert invalid_skill.status_code == 422
    saved = client.post("/api/setup/complete", json=payload)
    assert saved.status_code == 200, saved.text
    conflict = client.post("/api/setup/complete", json=payload)
    assert conflict.status_code == 409
    for response in (preview, invalid, missing, invalid_skill, saved, conflict):
        assert payload["token"] not in response.text
    with setup_manager.store.connect() as connection:
        rows = connection.execute("SELECT * FROM config_versions").fetchall()
        assert payload["token"] not in str([tuple(row) for row in rows])


def test_setup_routes_require_admin_auth(setup_manager, monkeypatch):
    """快速入口仍受现有管理鉴权保护，包括只读预览和连接检查。"""

    document = setup_manager.document(mask_secrets=False)
    document["web"] = {"admin_token_env": "SETUP_TEST_ADMIN"}
    monkeypatch.setenv("SETUP_TEST_ADMIN", "admin-test-secret")
    setup_manager.save(document)
    client = TestClient(create_app(setup_manager.path, start_scheduler=False))
    for endpoint in ("preview", "check", "complete"):
        response = client.post(f"/api/setup/{endpoint}", json={})
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_connection_probe_reads_only_and_cleans_credentials(setup_manager, monkeypatch):
    """API 使用仓库 Token，Git Token 不在参数中，检测完销毁临时凭据。"""

    config, repository_id = setup_manager.prepare_setup(draft(setup_manager))
    response = httpx.Response(200, json={"id": 7})
    client = AsyncMock()
    client.get.return_value = response
    client.__aenter__.return_value = client
    monkeypatch.setattr(quick_setup.httpx, "AsyncClient", Mock(return_value=client))
    def git(arguments, **kwargs):
        """检查 Git 使用独立环境，禁止执行 clone/fetch/push。"""
        assert arguments[0] == "ls-remote"
        assert "setup-test-secret" not in str(arguments)
        assert current_git_environment()["TEAMWORK_GIT_TOKEN"] == "setup-test-secret"
        assert kwargs["timeout_seconds"] == 15
    monkeypatch.setattr(quick_setup, "_run_git", git)
    result = await check_setup_connection(config, repository_id)
    assert all(item["ok"] for item in result)
    assert current_git_environment() is None
    assert client.get.call_args.kwargs["headers"] == {"Authorization": "Bearer setup-test-secret"}


@pytest.mark.asyncio
async def test_connection_probe_reports_hidden_project(setup_manager, monkeypatch):
    """向导与远端保存共用项目提示，API 失败仍单独显示 Git 验证结果。"""

    config, repository_id = setup_manager.prepare_setup(draft(setup_manager))
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.return_value = httpx.Response(404, text="setup-test-secret")
    monkeypatch.setattr(quick_setup.httpx, "AsyncClient", Mock(return_value=client))
    monkeypatch.setattr(quick_setup, "_run_git", Mock())
    api, git = await check_setup_connection(config, repository_id)
    assert not api["ok"] and git["ok"]
    assert "GitHub HTTP 404" in api["detail"] and "无权查看" in api["detail"]
    assert "setup-test-secret" not in api["detail"]


@pytest.mark.asyncio
async def test_probe_errors_never_echo_upstream_secret(setup_manager, monkeypatch):
    """网络或 Git 错误可能包含敏感数据，只返回固定排障提示。"""

    config, repository_id = setup_manager.prepare_setup(draft(setup_manager))
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.side_effect = RuntimeError("setup-test-secret")
    monkeypatch.setattr(quick_setup.httpx, "AsyncClient", Mock(return_value=client))
    monkeypatch.setattr(quick_setup, "_run_git", Mock(side_effect=RuntimeError("setup-test-secret")))
    result = await check_setup_connection(config, repository_id)
    assert all(not item["ok"] for item in result)
    assert "setup-test-secret" not in str(result)
    assert current_git_environment() is None


@pytest.mark.parametrize("message", [
    "fatal: cannot exec '/tmp/askpass.sh': No such file or directory",
    "fatal: Authentication failed for 'https://github.com/owner/new.git'",
    "Git 操作超过 15 秒，请检查网络和 SSH 认证",
    "schannel: AcquireCredentialsHandle failed: SEC_E_NO_CREDENTIALS",
])
async def test_git_failure_keeps_safe_diagnostic(setup_manager, monkeypatch, message):
    """API 成功而 Git 失败时，界面保留原生错误线索且不回显敏感信息。"""

    config, repository_id = setup_manager.prepare_setup(draft(setup_manager))
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.return_value = httpx.Response(200, json={"id": 7})
    monkeypatch.setattr(quick_setup.httpx, "AsyncClient", Mock(return_value=client))
    upstream = message + "\nsetup-test-secret\nhttps://user:proxy-secret@proxy.test/?key=query-secret"
    monkeypatch.setattr(quick_setup, "_run_git", Mock(side_effect=WorkspaceError(upstream)))
    result = await check_setup_connection(config, repository_id)
    assert result[0]["ok"] is True and result[1]["ok"] is False
    assert message in result[1]["detail"]
    assert all(secret not in str(result) for secret in ("setup-test-secret", "proxy-secret", "query-secret"))
    assert current_git_environment() is None


def test_check_api_returns_sanitized_git_detail_without_saving(setup_manager, monkeypatch):
    """向导实际 API 返回安全 Git 错误，但不保存草稿或触发后台任务。"""

    api_client = AsyncMock()
    api_client.__aenter__.return_value = api_client
    api_client.get.return_value = httpx.Response(200, json={"id": 7})
    monkeypatch.setattr(quick_setup.httpx, "AsyncClient", Mock(return_value=api_client))
    monkeypatch.setattr(quick_setup, "_run_git", Mock(side_effect=WorkspaceError(
        "fatal: cannot exec askpass.sh: No such file or directory\nsetup-test-secret",
    )))
    original = setup_manager.path.read_bytes()
    client = TestClient(create_app(setup_manager.path, start_scheduler=False))
    payload = draft(setup_manager).model_dump(mode="json")
    payload["token"] = "setup-test-secret"
    response = client.post("/api/setup/check", json=payload)
    assert response.status_code == 200
    checks = response.json()["checks"]
    assert checks[0]["ok"] is True and checks[1]["ok"] is False
    assert "cannot exec askpass.sh" in checks[1]["detail"]
    assert "setup-test-secret" not in response.text
    assert setup_manager.path.read_bytes() == original


@pytest.mark.parametrize("kind, base_url, remote", [
    ("github", "https://api.github.com", "https://github.com/owner/new"),
    ("gitlab", "https://git.example.com/api/v4", "https://git.example.com/group/team/new"),
])
def test_setup_preflight_preview_and_save(setup_manager, kind, base_url, remote):
    """第 6 步与环境变量一起提交，预览不写入，摘要不包含命令参数。"""

    manager = setup_manager
    document = manager.document(mask_secrets=False)
    document["rules"][1]["run_preflight"] = True
    manager.save(document)
    before = manager.path.read_bytes()
    client = TestClient(create_app(manager.path, start_scheduler=False))
    ci = {
        "enabled": True, "status_context": "teamwork/test", "timeout_seconds": 450,
        "max_output_bytes": 12345, "cache_enabled": False, "publish_failure_comment": True,
        "failure_diagnosis_enabled": True, "failure_diagnosis_agent": "child",
        "steps": [
            {"name": "build", "command": ["bash", "ci/private-script.sh"], "timeout_seconds": 20},
            {"name": "test", "command": ["npm", "test"]},
        ],
    }
    payload = draft(
        manager, kind=kind, base_url=base_url, remote=remote, event_rules=["all", "some"],
        scheduled_rules=["all"], environment={"CI_MODE": "test"},
    ).model_dump(mode="json")
    payload.update(preflight=ci, token="setup-test-secret")
    preview = client.post("/api/setup/preview", json=payload)
    assert preview.status_code == 200, preview.text
    assert preview.json()["preflight"] == {
        "enabled": True, "timeout_seconds": 450, "step_count": 2, "rules": ["some"],
    }
    assert "private-script" not in preview.text and payload["token"] not in preview.text
    assert manager.path.read_bytes() == before
    saved = client.post("/api/setup/complete", json=payload)
    assert saved.status_code == 200, saved.text
    config = ConfigManager(manager.path).config
    repository = config.repository_map()[preview.json()["repository_id"]]
    # 旧客户端不扩写字段，运行时默认启用源提交变化取消，快照仍须主动开启。
    assert repository.preflight.model_dump(exclude_none=True, exclude_unset=True) == ci
    assert not repository.preflight.snapshot_enabled and repository.preflight.cancel_superseded
    assert repository.environment["CI_MODE"].value == "test"
    assert [rule.run_preflight for rule in config.rules] == [False, True, False]
    assert not config.repository_map()["old-a"].preflight.enabled
    assert not config.repository_map()["old-b"].preflight.enabled


def test_setup_preflight_skip_edit_and_disable(setup_manager):
    """已有仓库跳过保持原值，允许没有关联规则的门禁，关闭后保留命令。"""

    manager = setup_manager
    config, key = manager.prepare_setup(draft(manager), persist=True)
    assert not config.repository_map()[key].preflight.enabled
    target = dict(existing_repository_id=key, token_source="existing", scheduled_rules=["all"])
    ci = {
        "enabled": True, "steps": [{"name": "checks", "command": ["make", "test"]}],
        "failure_diagnosis_enabled": False, "timeout_seconds": 60,
    }
    config, _ = manager.prepare_setup(draft(manager, **target, preflight=ci), persist=True)
    original = config.repository_map()[key].preflight
    assert original.enabled and not original.failure_diagnosis_enabled
    assert quick_setup.setup_summary(config, key)["preflight"]["rules"] == []
    config, _ = manager.prepare_setup(draft(manager, **target), persist=True)
    assert config.repository_map()[key].preflight == original
    config, _ = manager.prepare_setup(draft(manager, **target, preflight={"enabled": False}), persist=True)
    assert config.repository_map()[key].preflight == original.model_copy(update={"enabled": False})


@pytest.mark.parametrize("bad", [
    {"enabled": True, "steps": []},
    {"enabled": True, "steps": [{"name": "empty", "command": [" ", "private-arg"]}]},
    {"enabled": True, "steps": [{"name": "test", "command": ["make"]}], "timeout_seconds": 0},
])
def test_invalid_setup_preflight_rejected_before_probe_or_save(setup_manager, bad):
    """三种入口都应在读取连接或保存之前拒绝无效命令，避免回显字段。"""

    client = TestClient(create_app(setup_manager.path, start_scheduler=False))
    payload = draft(setup_manager).model_dump(mode="json")
    payload.update(preflight=bad, token="setup-test-secret")
    original = setup_manager.path.read_bytes()
    for endpoint in ("preview", "check", "complete"):
        response = client.post(f"/api/setup/{endpoint}", json=payload)
        assert response.status_code == 422
        assert "private-arg" not in response.text and payload["token"] not in response.text
    assert setup_manager.path.read_bytes() == original


def test_setup_ci_environment_keeps_own_masked_secret(setup_manager):
    """快速配置只从同一 CI 作用域还原 Secret，摘要和配置预览不包含明文。"""

    manager = setup_manager
    ci = {
        "enabled": True, "steps": [{"name": "checks", "command": ["make", "test"]}],
        "environment": {"BUILD_KEY": {"secret": True, "value": "ci-private-value"}},
    }
    config, key = manager.prepare_setup(draft(manager, preflight=ci), persist=True)
    assert "ci-private-value" not in str(manager.document())
    assert "ci-private-value" not in str(quick_setup.setup_summary(config, key))
    ci["environment"]["BUILD_KEY"]["value"] = "********"
    config, _ = manager.prepare_setup(draft(
        manager, existing_repository_id=key, token_source="existing", scheduled_rules=["all"], preflight=ci,
        environment={"BUILD_KEY": "shared"},
    ), persist=True)
    assert config.repository_map()[key].preflight.environment["BUILD_KEY"].value == "ci-private-value"
