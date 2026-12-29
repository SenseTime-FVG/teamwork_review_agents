"""验证通用审核的仓库策略、真实模板及两个平台的只读请求范围。"""

import json
from pathlib import Path

import pytest

from teamwork_review_agents.codex_runner import decode_invocation_context, encode_invocation_context
from teamwork_review_agents.config import ProviderConfig, RepositoryConfig
from teamwork_review_agents.config_manager import ConfigManager
from teamwork_review_agents.environment import SecretRedactor
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.executor import AgentExecutor
from teamwork_review_agents.model_tools import ModelToolExecutor
from teamwork_review_agents.models import InvocationContext
from teamwork_review_agents.providers import BaseProvider
from teamwork_review_agents.review_materials import review_brief
from teamwork_review_agents.state import StateStore
from test_environment_and_web import write_config


TEMPLATE = Path(__file__).resolve().parents[1] / "prompts/general-review.md"


def test_repository_policy_preserves_timeout_and_other_repositories(tmp_path):
    """单仓库保存、加载和校验都不更改其他仓库和等待工具的超时。"""

    path = write_config(tmp_path)
    manager = ConfigManager(path)
    first, second = manager.config.repositories
    assert first.review_remote_ci_policy == second.review_remote_ci_policy == "check"
    data = manager.document()["repositories"][0]
    data.update(review_remote_ci_policy="ignore", remote_ci_wait_timeout_seconds=777)
    manager.save_repository(
        expected_revision=manager.config.revision, original_id=first.id, repository_id=first.id, repository=data,
    )
    saved, untouched = ConfigManager(path).config.repositories
    assert saved.review_remote_ci_policy == "ignore"
    assert saved.remote_ci_wait_timeout_seconds == 777
    assert untouched.review_remote_ci_policy == "check"
    with pytest.raises(ValueError, match="review_remote_ci_policy"):
        RepositoryConfig.model_validate({**data, "review_remote_ci_policy": "invalid"})


@pytest.mark.parametrize("auto_merge", ["true", "false"])
def test_ignored_review_prompt_omits_remote_ci_only(configured_app_factory, snapshot_factory, auto_merge):
    """环境变量不能覆盖策略，审核和自动合并分开判定，扫描器保留原始证据。"""

    config = configured_app_factory()
    repo = config.repositories[0]
    agent = config.agents["code-reviewer"]
    agent.prompt, agent.prompt_file = None, TEMPLATE
    snapshot = snapshot_factory(provider=repo.provider).model_copy(update={
        "pipeline_status": "failed", "merge_status": "ci_must_pass",
    })
    event = detect_events(None, snapshot, emit_initial=True)[0]
    executor = AgentExecutor(config, StateStore(config.database.path))

    def build(repository, override):
        """用相同的事件分别构造两个仓库策略的模型输入。"""

        return executor.build_prompt(
            agent_name="code-reviewer", event=event, repository=repository,
            task=None, extra_context=None,
            prompt_values={"REVIEW_AUTO_MERGE": auto_merge, "REVIEW_REMOTE_CI_POLICY": override},
            change_ref="refs/teamwork/change-requests/7/head", actions=(event.type,), target_head_sha="d" * 40,
        )

    ignored = repo.model_copy(update={"review_remote_ci_policy": "ignore"})
    prompt = build(ignored, "check")
    for unwanted in ("wait_for_ci", "statusCheckRollup", "远端 CI 明确失败", "pipeline_status",
                     "ci_must_pass", "远端 CI：", "CI：通过", "未检测到 CI", "checks_pending"):
        assert unwanted not in prompt
    for required in ("本轮忽略远端 CI", "不得通过 CLI", "local_preflight", "REVIEW_TARGET_SHA",
                     "必须审核完整 diff", "源或目标 SHA 已变化", "不发布任何审核评论"):
        assert required in prompt
    if auto_merge == "true":
        assert "平台拒绝、尚未就绪或无法确认" in prompt
        assert "不得使用管理员覆盖" in prompt
    else:
        assert "禁止执行任何形式的合并" in prompt
        assert "## 执行合并" not in prompt
    checked = build(repo, "ignore")
    assert "远端 CI 明确失败就立即终止审核" in checked
    assert '"pipeline_status": "failed"' in checked
    assert "ci_must_pass" in checked
    agent.prompt, agent.prompt_file = "普通任务", None
    assert "wait_for_ci" in build(ignored, "ignore")


@pytest.mark.parametrize("kind", ["github", "gitlab"])
async def test_ignored_review_prefetch_and_refresh_skip_all_ci_reads(
    kind, configured_app_factory, snapshot_factory, monkeypatch,
):
    """启动和实时查询只读取详情、真实目标引用，不能暗中检查流水线或队列。"""

    config = configured_app_factory()
    repo = config.repositories[0]
    repo.review_remote_ci_policy = "ignore"
    config.providers[repo.provider] = ProviderConfig(
        kind=kind, base_url="https://example.test", token_env="TEST_TOKEN",
    )
    agent = config.agents["code-reviewer"]
    agent.network_access = True
    agent.network_domains = []
    source, target = "c" * 40, "d" * 40
    event = detect_events(None, snapshot_factory(provider=repo.provider, head_sha=source), emit_initial=True)[0]
    environment = {"TEST_TOKEN": "test-token"}
    calls = []

    async def get(self, path, **kwargs):
        """详情附带失败信息时只读取审核所需的字段。"""

        calls.append(path)
        if path.endswith("/pulls/7"):
            return {"state": "open", "title": "本轮", "head": {"sha": source}, "base": {"ref": "main"},
                    "mergeable_state": "unstable", "mergeable": True, "draft": False}
        if path.endswith("/merge_requests/7"):
            return {"state": "opened", "title": "本轮", "sha": source, "target_branch": "main",
                    "head_pipeline": {"sha": source, "status": "failed"}, "has_conflicts": False,
                    "detailed_merge_status": "ci_must_pass", "draft": False}
        if path.endswith("/git/ref/heads/main"):
            return {"object": {"sha": target}}
        if path.endswith("/repository/branches/main"):
            return {"commit": {"id": target}}
        pytest.fail(f"不应查询 {path}")

    async def reject(*args, **kwargs):
        """即使 GitLab 流水线就在详情中，也不调用汇总器。"""

        pytest.fail("不应读取 GitHub 检查、合并队列或 GitLab 流水线")

    monkeypatch.setattr(BaseProvider, "get_json", get)
    monkeypatch.setattr(BaseProvider, "post_json", reject)
    monkeypatch.setattr("teamwork_review_agents.review_materials.github_review_ci", reject)
    monkeypatch.setattr("teamwork_review_agents.review_materials.ci_snapshot", reject)
    monkeypatch.setattr("teamwork_review_agents.review_materials.change_overview", lambda *args: {})
    text = await review_brief(config, repo, event, target, environment, SecretRedactor(["test-token"]))
    initial = json.loads(text.splitlines()[-1])["platform"]
    context = InvocationContext(
        config_path=str(config.config_path), current_agent="code-reviewer", run_id="test", root_run_id="test",
        event=event, ignore_review_remote_ci=True, allow_ci_wait=True,
    )
    # 编辑仓库配置不能放宽在途审核的工具权限。
    repo.review_remote_ci_policy = "check"
    tools = ModelToolExecutor(
        config=config, agent=agent, repository=repo, context=decode_invocation_context(encode_invocation_context(context)),
        environment=environment, managed_sandbox=False, cancel_check=None,
        progress_callback=lambda: None, invoke_agent_callback=None,
    )
    refreshed = await tools.execute("read_review_status", {})
    assert refreshed == initial and len(calls) == 4
    assert refreshed["head_sha"] == source and refreshed["target_sha"] == target
    assert refreshed["draft"] is False
    if kind == "github":
        assert refreshed["mergeable"] is True
    else:
        assert refreshed["has_conflicts"] is False
    assert not {"ci", "head_pipeline", "merge_status", "pipeline_status"}.intersection(refreshed)
    with pytest.raises(PermissionError):
        await tools.execute("wait_for_ci", {"number": 7, "expected_head_sha": source})
