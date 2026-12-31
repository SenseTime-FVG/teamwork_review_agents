"""Prompt 的 Jinja 条件渲染与旧变量语法兼容测试。"""

import shlex
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from teamwork_review_agents.config import RepositoryConfig, load_config
from teamwork_review_agents.environment import (
    PromptRenderError,
    render_prompt,
    resolve_environment,
)
from teamwork_review_agents.webapp import create_app


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_legacy_and_native_variables_render_together() -> None:
    """旧变量语法与 Jinja 原生变量应得到相同的兼容结果。"""

    rendered = render_prompt(
        "旧=${{OLD}} 新={{ NEW }} 缺失=${{MISSING}}/{{ ALSO_MISSING }}",
        {"OLD": "旧值", "NEW": "新值"},
    )

    assert rendered == "旧=旧值 新=新值 缺失=/"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", "开启"),
        (" TRUE ", "开启"),
        ("false", "关闭"),
        ("1", "关闭"),
        ("", "关闭"),
        (None, "关闭"),
    ],
)
def test_as_bool_only_accepts_explicit_true(
    value: str | None,
    expected: str,
) -> None:
    """自动合并开关只有显式 true 才能进入真分支。"""

    values = {} if value is None else {"FLAG": value}
    rendered = render_prompt(
        "{% if FLAG | as_bool %}开启{% else %}关闭{% endif %}",
        values,
    )

    assert rendered == expected


def test_nested_conditions_and_variable_content_are_safe() -> None:
    """嵌套条件可用，变量内的 Jinja 标记不得被二次执行。"""

    template = (
        "{% if OUTER | as_bool %}"
        "{% if INNER | as_bool %}${{VALUE}}{% else %}内层关闭{% endif %}"
        "{% else %}外层关闭{% endif %}"
    )
    payload = "{% if true %}不应执行{% endif %}"

    assert render_prompt(
        template,
        {"OUTER": "true", "INNER": "true", "VALUE": payload},
    ) == payload
    assert render_prompt(
        template,
        {"OUTER": "true", "INNER": "false", "VALUE": payload},
    ) == "内层关闭"


def test_invalid_jinja_is_reported_as_prompt_error() -> None:
    """模板语法错误应转换成稳定的 Prompt 配置错误。"""

    with pytest.raises(PromptRenderError, match="Prompt 模板渲染失败"):
        render_prompt("{% if FLAG %}缺少结束标签", {"FLAG": "true"})


def test_general_review_renders_exclusive_final_policy() -> None:
    """通用审核 Prompt 每次只能保留一种最终处理策略。"""

    template = (PROJECT_ROOT / "prompts" / "general-review.md").read_text(
        encoding="utf-8"
    )
    automatic = render_prompt(template, {"REVIEW_AUTO_MERGE": "true"})
    review_only = render_prompt(template, {"REVIEW_AUTO_MERGE": "false"})
    missing = render_prompt(template, {})

    assert "本轮操作模式：审核并自动合并" in automatic
    assert "## 合并方式" in automatic
    assert "## 仅审核结束" not in automatic
    assert "本轮操作模式：仅审核，不自动合并" not in automatic

    for rendered in (review_only, missing):
        assert "本轮操作模式：仅审核，不自动合并" in rendered
        assert "## 仅审核结束" in rendered
        assert "## 合并方式" not in rendered
        assert "本轮操作模式：审核并自动合并" not in rendered


@pytest.mark.parametrize("policy", ["check", "ignore"])
@pytest.mark.parametrize("auto_merge", ["true", "false"])
def test_general_review_checks_related_paths_without_changing_reporting(policy: str, auto_merge: str) -> None:
    """所有通用审核模式都按根因复核，保留全量审核、非阻塞建议和无缺陷出口。"""

    template = (PROJECT_ROOT / "prompts/general-review.md").read_text(encoding="utf-8")
    rendered = render_prompt(template, {"REVIEW_AUTO_MERGE": auto_merge, "REVIEW_REMOTE_CI_POLICY": policy})
    assert "必须审核完整 diff" in rendered and "不读取任何人工或机器人顶层评论" in rendered
    assert "横向排查" in rendered and "纵向追踪" in rendered
    assert "同一根因合并说明" in rendered and "即使代码审核通过也要报告" in rendered
    assert "可以没有任何问题或建议" in rendered
    assert "related_paths" in rendered and "no_confirmed_defect" in rendered and "checked" in rendered
    assert "登记 `complete` 后用 `read_review_status`" in rendered
    assert "stop(reason=gate)" in rendered and "stop(reason=skip)" in rendered


@pytest.mark.parametrize("policy", ["check", "ignore"])
@pytest.mark.parametrize("auto_merge", ["true", "false", None])
def test_review_keeps_approval_restriction_out_of_comment(policy: str, auto_merge: str | None) -> None:
    """禁止正式审批，保留真实门禁报告，避免在评论中复述操作限制。"""

    template = (PROJECT_ROOT / "prompts/general-review.md").read_text(encoding="utf-8")
    values = {"REVIEW_REMOTE_CI_POLICY": policy}
    if auto_merge is not None:
        values["REVIEW_AUTO_MERGE"] = auto_merge
    rendered = render_prompt(template, values)
    assert "不执行 GitLab 或 GitHub 的正式 Approval/Approve 操作" in rendered
    comment = rendered.split("# 八、发布审核评论", 1)[1].split("# 九、", 1)[0]
    example, rules = comment.split("评论要求：", 1)
    assert "不附加关于评论效力、正式审批或合并授权的声明" in rules
    assert "必要审批不足" in rules
    assert "正式审批" not in example and "合并授权" not in example
    # 是否允许自动合并与审核图标独立，忽略远端 CI 时也不能补写检查结论。
    assert ("当前未启用自动合并，本轮未执行合并。" in rules) == (auto_merge != "true")
    assert ("结论中简述远端 CI" in rules) == (policy == "check")


@pytest.mark.parametrize("policy", ["check", "ignore"])
@pytest.mark.parametrize("auto_merge", ["true", "false"])
def test_review_comment_verdict_and_checks(policy: str, auto_merge: str) -> None:
    """共用评论格式，提前结束不报零问题，远端检查仍按仓库策略显示。"""

    template = (PROJECT_ROOT / "prompts/general-review.md").read_text(encoding="utf-8")
    prompt = render_prompt(template, {"REVIEW_AUTO_MERGE": auto_merge, "REVIEW_REMOTE_CI_POLICY": policy})
    comment = prompt.split("# 八、发布审核评论", 1)[1].split("# 九、", 1)[0]
    choices, body, rules = comment.split("```")
    for icon, verdict in (("✅", "通过"), ("❌", "未通过"), ("⚠️", "未完成")):
        # 每种标题与结论必须成对出现，避免选用不同的状态。
        line, = (line for line in choices.splitlines() if f"## {icon} 自动代码审核{verdict}" in line)
        assert f"{icon} **代码审核{verdict}**" in line
    assert "省略问题总数" in choices and "自动代码审核结果" not in body
    assert body.index("**阻塞问题 <数量> 项 · 非阻塞建议 <数量> 项**") < body.index("- **平台**")
    assert body.index("### 阻塞问题") < body.index("### 非阻塞建议") < body.index("### 结论")
    assert "**一致性审核**" in body and "**本地 CI**" in body
    assert body.count("**远端 CI**") == int(policy == "check")
    assert ("**可合并状态**" in body) == (policy == "check")
    assert "非阻塞建议可按需采纳" in rules and "没有非阻塞建议时省略该小节" in rules
    assert "⏭️ 已跳过" in rules and "⏳ 运行中" in rules


@pytest.mark.parametrize("skills", [None, "", "  \t\n", ", \n,\t", "security-review, team:style"])
def test_review_comment_omits_unconfigured_skill(skills: str | None) -> None:
    """空配置不生成字段。实际指定的 Skill 及其加载错误仍可报告，文档来源始终保留。"""

    template = (PROJECT_ROOT / "prompts/general-review.md").read_text(encoding="utf-8")
    prompt = render_prompt(template, {} if skills is None else {"REVIEW_SKILLS": skills})
    body = prompt.split("# 八、发布审核评论", 1)[1].split("```markdown", 1)[1].split("```", 1)[0]
    assert "**设计文档与历史变更**" in body
    assert "未配置" not in body
    if skills == "security-review, team:style":
        assert skills in prompt and "**项目审核 Skill**" in body and "加载失败" in body
        assert "说明哪个 Skill 无法加载" in prompt
    else:
        assert "Skill" not in body


@pytest.mark.parametrize("auto_merge", ["true", "false", None])
def test_general_review_ci_only_binds_current_source_commit(
    auto_merge: str | None,
) -> None:
    """两种审核模式均保留远端失败阻断，本地门禁仅报告后台摘要。"""

    template = (PROJECT_ROOT / "prompts/general-review.md").read_text(encoding="utf-8")
    values = {} if auto_merge is None else {"REVIEW_AUTO_MERGE": auto_merge}
    rendered = render_prompt(template, values)
    ci_policy = rendered.split("# 四、CI 门禁及等待策略", 1)[1].split("# 五、", 1)[0]

    assert "本轮有效的远端 CI 明确失败就立即终止审核" in rendered
    assert "远端任一有效结果明确失败，立即结束" in ci_policy
    assert "后台本地门禁成功不能抵消远端 CI 失败" in ci_policy
    assert "审核 Agent 不再查询、补跑或重新判定本地门禁" in ci_policy
    assert "`status=passed`" in ci_policy
    assert "`status=skipped`" in ci_policy
    assert "跳过不等于通过" in ci_policy
    assert "不得仅凭 Agent 已启动推测本地 CI 通过" in ci_policy
    assert "也不因摘要缺失而要求查询、补跑或终止审核" in ci_policy
    assert "不自动终止其余代码、设计和一致性审核" in ci_policy
    assert "不能因为后台 CI 成功而忽略真实缺陷" in ci_policy
    assert "远端成功也不能被补充验证的环境限制改写为 CI 失败" in ci_policy
    assert "先检查已提供的本地 Preflight 结果" not in rendered
    assert "本地或远端 CI 明确失败" not in rendered
    assert "非必要检查的明确失败也必须终止审核" in ci_policy
    assert "merged-results、test merge commit、merge queue" in ci_policy
    assert "合并结果 CI 的执行提交 SHA 可以不同于源 SHA" in ci_policy
    assert "不检查远端 CI 执行时的目标 SHA" in ci_policy
    assert "只要可靠关联当前源提交，就按成功处理" in ci_policy
    assert "不自行增加“目标分支变化后必须重跑 CI”的条件" in ci_policy
    assert "不另列“CI 过期”或“当前合并基准缺少 CI”作为阻断原因" in rendered

    # 只放宽 CI 测试时的目标版本，不放宽源版本、完整审核或平台合并门禁。
    assert "不得把其他源提交的 Pipeline、Check 或 Commit Status" in rendered
    assert "无法可靠确认源提交关联时，不得默认通过" in ci_policy
    assert "代码和目标分支语义一致性仍须完整审核" in ci_policy
    assert "源或目标 SHA 变化：立即结束，不评论、不合并" in ci_policy
    assert "当前目标 SHA 仍等于 `REVIEW_TARGET_SHA`" in rendered
    assert "项目要求的人工审批、讨论解决、分支保护和其他合并门禁均已满足" in rendered
    if auto_merge == "true":
        assert "不得使用管理员覆盖、绕过分支保护、跳过 CI、强制合并" in rendered
    else:
        assert "不得调用合并 API" in rendered

    for previous_rule in (
        "合并结果类 CI 还必须对应该对源、目标 SHA",
        "还必须能证明它对应 `REVIEW_HEAD_SHA` 与 `REVIEW_TARGET_SHA`",
        "merged-results Pipeline 必须同时对应 `REVIEW_TARGET_SHA`",
        "test merge commit 检查必须同时对应 `REVIEW_TARGET_SHA`",
    ):
        assert previous_rule not in rendered


@pytest.mark.parametrize("auto_merge", ["true", "false", None])
def test_general_review_preserves_description_without_reading_comments(
    auto_merge: str | None,
) -> None:
    """所有审核模式保留描述，禁止读取评论，并继续检查门禁和发布本轮结果。"""

    template = (PROJECT_ROOT / "prompts/general-review.md").read_text(encoding="utf-8")
    values = {} if auto_merge is None else {"REVIEW_AUTO_MERGE": auto_merge}
    rendered = render_prompt(template, values)
    boundary = rendered.split("## 审核材料边界", 1)[1].split("# 三、", 1)[0]

    assert "GitHub `body` / GitLab `description`" in rendered
    assert "正常读取 MR/PR 标题和描述正文" in boundary
    assert "描述也不属于评论列表" in boundary
    assert "描述为空时如实记录，不读取第一条评论补全描述" in boundary
    assert "不读取任何人工或机器人顶层评论" in boundary
    assert "历史自动审核结果、行内评审评论、评审意见正文及讨论线程" in boundary
    assert "不保留按需读取人工讨论的例外" in boundary
    assert "不得请求 `comments`、`notes`、讨论正文或完整评审正文" in boundary
    assert "不使用 `--comments`" in boundary
    assert "不将其作为审核证据、本轮执行事实或继续获取讨论的依据" in boundary
    assert "已有讨论" not in rendered
    assert "不因为历史评论声称已审核过就跳过当前任务" not in rendered

    # 示例必须选择描述字段，不能通过完整 PR 输出重新带入评论或评审正文。
    command = next(line.strip() for line in boundary.splitlines() if line.strip().startswith("gh pr view "))
    arguments = shlex.split(command)
    fields = set(arguments[arguments.index("--json") + 1].split(","))
    assert {"title", "body", "commits", "reviewDecision", "statusCheckRollup"} <= fields
    assert not fields.intersection({"comments", "reviews", "latestReviews", "reviewThreads", "timelineItems"})
    assert "--comments" not in arguments

    # 不读意见正文不能放宽审批、讨论解决状态或其他平台门禁。
    assert "审批是否满足、讨论是否已解决、CI、分支保护和可合并状态等平台门禁仍须检查" in boundary
    assert "无法可靠确认门禁时，按原有门禁规则处理，不得默认放行" in boundary
    assert "项目要求的人工审批、讨论解决、分支保护和其他合并门禁均已满足" in rendered
    assert "最终顶层评论必须调用该工具进行发布或更新" in rendered
    assert "不得使用 `gh`、`glab` 或平台 API 另行发布顶层总结评论" in rendered


def test_builtin_prompts_render_configured_environment_values_directly() -> None:
    """内置 Prompt 应直接显示已暴露配置，不要求模型通过 Shell 读取。"""

    general_template = (PROJECT_ROOT / "prompts" / "general-review.md").read_text(
        encoding="utf-8"
    )
    general = render_prompt(
        general_template,
        {
            "REVIEW_AUTO_MERGE": "false",
            "REVIEW_SKILLS": "security-review, style-review",
            "REVIEW_DESIGN_DOC_DIR": "docs/design",
            "REVIEW_CHANGE_HISTORY_DIR": "docs/changes",
        },
    )

    assert "security-review, style-review" in general
    assert "docs/design" in general
    assert "docs/changes" in general
    assert "Teamwork" not in general
    assert "REVIEW_SKILLS" not in general
    assert "REVIEW_DESIGN_DOC_DIR" not in general
    assert "REVIEW_CHANGE_HISTORY_DIR" not in general

    runner_template = (
        PROJECT_ROOT / "prompts/依赖review&增量文档更新 入口.md"
    ).read_text(
        encoding="utf-8"
    )
    runner = render_prompt(
        runner_template,
        {
            "DEPENDENCY_REVIEWER_AGENT_NAME": "dependency-reviewer",
            "INCREMENTAL_DOC_UPDATER_AGENT_NAME": "incremental-doc-updater",
        },
    )
    assert "<依赖更新 Agent 名称>\ndependency-reviewer\n</依赖更新 Agent 名称>" in runner
    assert "<文档更新 Agent 名称>\nincremental-doc-updater\n</文档更新 Agent 名称>" in runner
    assert "DEPENDENCY_REVIEWER_AGENT_NAME" not in runner
    assert "INCREMENTAL_DOC_UPDATER_AGENT_NAME" not in runner

    updater_template = (PROJECT_ROOT / "prompts/增量文档更新.md").read_text(
        encoding="utf-8"
    )
    updater = render_prompt(
        updater_template,
        {
            "DOC_UPDATE_REPOSITORY_ROOT": "/workspace/project",
            "DOC_UPDATE_EXCLUDE_DIRECTORIES": ".cache, generated",
            "DOC_UPDATE_INDEX_PATH": "docs/index.md",
        },
    )
    assert "/workspace/project" in updater
    assert ".cache, generated" in updater
    assert "docs/index.md" in updater
    assert "${DOC_UPDATE_REPOSITORY_ROOT}" not in updater
    assert "${DOC_UPDATE_EXCLUDE_DIRECTORIES}" not in updater
    assert "${DOC_UPDATE_INDEX_PATH}" not in updater
    assert "DOC_UPDATE_REPOSITORY_ROOT" not in updater
    assert "DOC_UPDATE_EXCLUDE_DIRECTORIES" not in updater
    assert "DOC_UPDATE_INDEX_PATH" not in updater


def test_example_config_renders_callable_sub_agent_names(tmp_path: Path) -> None:
    """真实示例配置经环境解析后，必须渲染出已配置且允许调用的子 Agent。"""

    config = load_config(PROJECT_ROOT / "config_example.yaml")
    agent = config.agents["dependency&incremental-doc-update-runner"]
    # 示例不预置仓库；这里只补充解析所需上下文，不访问网络或实际工作区。
    repository = RepositoryConfig(
        id="prompt-test",
        provider="github",
        project="example/prompt-test",
        workspace=tmp_path / "workspace",
    )
    resolved = resolve_environment(config, repository, agent, None, "prompt-test")
    assert agent.prompt_file is not None
    rendered = render_prompt(
        agent.prompt_file.read_text(encoding="utf-8"), resolved.prompt_values,
    )

    for variable, label, expected in (
        ("DEPENDENCY_REVIEWER_AGENT_NAME", "依赖更新 Agent 名称", "dependency-reviewer"),
        ("INCREMENTAL_DOC_UPDATER_AGENT_NAME", "文档更新 Agent 名称", "incremental-doc-updater"),
    ):
        assert resolved.prompt_values[variable] == expected
        assert f"<{label}>\n{expected}\n</{label}>" in rendered
        assert expected in config.agents
        assert expected in agent.allowed_sub_agents
        assert variable not in resolved.process_values

    assert "DEPENDENCY_AUTO_UPDATE_AGENT_NAME" not in agent.environment
    assert "INCREMENTAL_DOC_UPDATE_AGENT_NAME" not in agent.environment


def test_combined_prompt_renders_custom_sub_agent_names() -> None:
    """使用新变量的自定义值，不写死默认名称，也不受残留旧变量影响。"""

    template = (PROJECT_ROOT / "prompts/依赖review&增量文档更新 入口.md").read_text(
        encoding="utf-8"
    )
    rendered = render_prompt(template, {
        "DEPENDENCY_REVIEWER_AGENT_NAME": "custom-dependency-agent",
        "INCREMENTAL_DOC_UPDATER_AGENT_NAME": "custom-document-agent",
        "DEPENDENCY_AUTO_UPDATE_AGENT_NAME": "legacy-dependency-agent",
        "INCREMENTAL_DOC_UPDATE_AGENT_NAME": "legacy-document-agent",
    })

    assert "<依赖更新 Agent 名称>\ncustom-dependency-agent\n</依赖更新 Agent 名称>" in rendered
    assert "<文档更新 Agent 名称>\ncustom-document-agent\n</文档更新 Agent 名称>" in rendered
    assert "legacy-dependency-agent" not in rendered
    assert "legacy-document-agent" not in rendered


@pytest.mark.parametrize("values", [
    {},
    {
        "DEPENDENCY_AUTO_UPDATE_AGENT_NAME": "legacy-dependency-agent",
        "INCREMENTAL_DOC_UPDATE_AGENT_NAME": "legacy-document-agent",
    },
    {"DEPENDENCY_REVIEWER_AGENT_NAME": "custom-dependency-agent"},
    {"INCREMENTAL_DOC_UPDATER_AGENT_NAME": "custom-document-agent"},
    {"DEPENDENCY_REVIEWER_AGENT_NAME": "", "INCREMENTAL_DOC_UPDATER_AGENT_NAME": ""},
])
def test_combined_prompt_does_not_invent_missing_sub_agent_names(
    values: dict[str, str],
) -> None:
    """缺失或为空的新变量保持空值，由入口校验停止，不回退旧名或默认值。"""

    template = (PROJECT_ROOT / "prompts/依赖review&增量文档更新 入口.md").read_text(
        encoding="utf-8"
    )
    rendered = render_prompt(template, values)

    for variable, label in (
        ("DEPENDENCY_REVIEWER_AGENT_NAME", "依赖更新 Agent 名称"),
        ("INCREMENTAL_DOC_UPDATER_AGENT_NAME", "文档更新 Agent 名称"),
    ):
        assert f"<{label}>\n{values.get(variable, '')}\n</{label}>" in rendered
    assert "任一名称为空，或者当前环境无法定位并调用对应 Agent 时，立即停止" in rendered
    assert "不得写死、猜测、补全或使用默认 Agent 替代" in rendered


def test_builtin_prompt_environment_values_default_to_empty() -> None:
    """未配置的环境变量应渲染为空，并交由 Prompt 的默认规则处理。"""

    updater_template = (PROJECT_ROOT / "prompts/增量文档更新.md").read_text(
        encoding="utf-8"
    )
    updater = render_prompt(updater_template, {})

    assert "<仓库根目录>\n\n</仓库根目录>" in updater
    assert "<排除目录>\n\n</排除目录>" in updater
    assert "<文档索引路径>\n\n</文档索引路径>" in updater


def test_prompt_preview_uses_same_jinja_renderer(tmp_path) -> None:
    """管理 API 预览必须与 Agent 执行复用同一渲染规则。"""

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {"database": {"path": str(tmp_path / "state.db")}},
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    app = create_app(config_path, start_scheduler=False)

    with TestClient(app) as client:
        response = client.post(
            "/api/prompts/preview",
            json={
                "template": (
                    "${{NAME}}："
                    "{% if REVIEW_AUTO_MERGE | as_bool %}合并{% else %}仅审核{% endif %}"
                ),
                "variables": {"NAME": "review", "REVIEW_AUTO_MERGE": "false"},
            },
        )
        invalid = client.post(
            "/api/prompts/preview",
            json={"template": "{% if FLAG %}", "variables": {"FLAG": "true"}},
        )

    assert response.status_code == 200
    assert response.json()["rendered"] == "review：仅审核"
    assert invalid.status_code == 422
    assert "Prompt 模板渲染失败" in invalid.json()["detail"]
