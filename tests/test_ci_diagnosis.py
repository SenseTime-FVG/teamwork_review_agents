"""CI 失败诊断的配置、去重、失败隔离与评论生命周期回归。"""

from __future__ import annotations

import asyncio
import html
import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from teamwork_review_agents.builtin_agents import CI_DIAGNOSIS_AGENT
from teamwork_review_agents.ci_diagnosis import DiagnosisRetryManager, diagnose_ci_failure
from teamwork_review_agents.ci_diagnosis_tools import ci_diagnosis_tools, execute_ci_diagnosis_tool
from teamwork_review_agents.config_manager import ConfigManager
from teamwork_review_agents.config import RuleConfig
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.environment import SecretRedactor
from teamwork_review_agents.executor import AgentExecutor
from teamwork_review_agents.managed_comments import ManagedCommentService
from teamwork_review_agents.models import AgentResult, InvocationContext, PreflightResult
from teamwork_review_agents.orchestrator import CycleSummary, Orchestrator
from teamwork_review_agents.preflight import PreflightExecutor, build_failure_comment_body
from teamwork_review_agents.state import StateStore
from teamwork_review_agents.webapp import create_app


# 用实际评论中的折叠标题核对两个平台的复制入口。
COPY_HEADING = "<summary>📋 复制诊断报告（Markdown）</summary>"


@pytest.fixture
def diagnosis_case(configured_app_factory, snapshot_factory, monkeypatch):
    """创建仅使用临时数据库和虚构凭据的真实失败 CI。"""

    config = configured_app_factory()
    config.runtime.codex.model = "gpt-5.6-terra"
    settings = config.repositories[0].preflight
    # 不显式开启诊断，覆盖配置缺省时的实际运行行为。
    settings.publish_failure_comment = False
    monkeypatch.setenv("GITHUB_TOKEN", "diagnosis-test-secret")
    snapshot = snapshot_factory(provider="github-main")
    event = detect_events(None, snapshot, emit_initial=True)[0].model_copy(update={"source_generation": 1})
    store = StateStore(config.database.path)
    store.initialize()
    store.save_snapshot_and_events(snapshot, [event])

    def create_run(run_id="ci-one", status="failure"):
        """创建同一提交的新检查记录，支持验证迟到报告。"""

        store.begin_preflight_run(
            proposed_run_id=run_id, idempotency_key=run_id, event_id=event.id,
            repository_id="demo", number=7, head_sha=snapshot.head_sha,
            config_revision=config.revision, max_attempts=3,
        )
        result = PreflightResult(
            run_id=run_id, repository_id="demo", number=7, head_sha=snapshot.head_sha,
            status=status, failed_step="test-all", exit_code=1, output="AssertionError: 预期拒绝，实际成功\n",
        )
        store.finish_preflight_run(result)
        return result

    result = create_run()
    execute = AsyncMock(return_value=AgentResult(
        run_id="diagnostic-agent-run", root_run_id="diagnostic-agent-run",
        agent_name=CI_DIAGNOSIS_AGENT, status="completed", final_message="## 错误报告\n测试断言失败。",
    ))
    return SimpleNamespace(config=config, store=store, event=event, result=result,
                           executor=SimpleNamespace(execute=execute), create_run=create_run)


async def diagnose(case):
    """通过生产调度入口执行诊断。"""

    return await diagnose_ci_failure(case.config, case.store, case.executor, case.event, case.result)


@pytest.mark.parametrize("configured", [None, False, True])
def test_ci_diagnosis_default_and_explicit_choice_survive_reload(configured_app_factory, configured):
    """旧仓库缺省诊断开启，明确关闭可跨 CI 开关切换、保存和重启保留。"""

    config = configured_app_factory()
    manager = ConfigManager(config.config_path)
    document = manager.document()
    preflight = {"enabled": True, "steps": [{"name": "test", "command": ["pytest"]}]}
    if configured is not None:
        preflight["failure_diagnosis_enabled"] = configured
    document["repositories"][0]["preflight"] = preflight
    expected = configured is not False
    for enabled in [True, False, True]:
        preflight["enabled"] = enabled
        manager.save(document)
        manager = ConfigManager(config.config_path)
        settings = manager.config.repositories[0].preflight
        assert settings.enabled is enabled
        assert settings.failure_diagnosis_enabled is expected
        assert settings.failure_diagnosis_agent == CI_DIAGNOSIS_AGENT


def test_diagnosis_round_limit_preserves_saved_overrides(configured_app_factory):
    """提高首次安装的诊断限额，同时保留已保存的独立轮数和全局配置。"""

    manager = ConfigManager(configured_app_factory().config_path)
    assert manager.config.agents[CI_DIAGNOSIS_AGENT].max_tool_rounds == 64
    assert manager.config.runtime.max_tool_rounds == 256
    document = manager.document()
    document["agents"][CI_DIAGNOSIS_AGENT]["max_tool_rounds"] = 32
    manager.save(document)
    assert ConfigManager(manager.config.config_path).config.agents[CI_DIAGNOSIS_AGENT].max_tool_rounds == 32


@pytest.mark.parametrize("explicit_reference", [False, True])
def test_builtin_can_rename_delete_and_remain_deleted(configured_app_factory, explicit_reference):
    """内置 Agent 可维护，删除后保留悬空引用，旧客户端保存与重启均不复活。"""

    config = configured_app_factory()
    manager = ConfigManager(config.config_path)
    document = manager.document()
    document["repositories"][0]["preflight"] = {"failure_diagnosis_enabled": True}
    if explicit_reference:
        document["repositories"][0]["preflight"]["failure_diagnosis_agent"] = CI_DIAGNOSIS_AGENT
    manager.save(document)
    agent = document["agents"][CI_DIAGNOSIS_AGENT]
    agent["prompt"] = "自定义 CI 分析提示词"
    manager.save_agent(expected_revision=manager.config.revision, name="ci-analysis",
                       original_name=CI_DIAGNOSIS_AGENT, agent=agent)
    assert manager.config.repositories[0].preflight.failure_diagnosis_agent == "ci-analysis"
    assert manager.config.agents["ci-analysis"].prompt == "自定义 CI 分析提示词"
    manager.delete_agent(expected_revision=manager.config.revision, name="ci-analysis")
    old_client = manager.document()
    old_client.pop("builtin_agents_version")
    assert CI_DIAGNOSIS_AGENT not in manager.validate(old_client).agents
    manager.save(old_client)
    restarted = ConfigManager(config.config_path)
    assert CI_DIAGNOSIS_AGENT not in restarted.config.agents
    assert "ci-analysis" not in restarted.config.agents
    assert restarted.config.repositories[0].preflight.failure_diagnosis_agent == "ci-analysis"
    assert restarted.document()["builtin_agents_version"] == 1


@pytest.mark.parametrize("status", ["success", "cancelled", "superseded", "running"])
async def test_non_failure_does_not_diagnose(diagnosis_case, status):
    """成功、取消、过期及执行中状态均不触发失败诊断。"""

    case = diagnosis_case
    case.store.finish_preflight_run(case.result.model_copy(update={"status": status}))
    assert not await diagnose(case)
    case.executor.execute.assert_not_called()
    assert case.store.get_preflight_diagnosis(case.result.run_id) is None


@pytest.mark.parametrize("disabled", ["setting", "manual"])
async def test_disabled_or_manual_ci_does_not_diagnose(diagnosis_case, disabled):
    """关掉诊断或默认分支手动 CI 不触发模型。"""

    case = diagnosis_case
    if disabled == "setting":
        case.config.repositories[0].preflight.failure_diagnosis_enabled = False
    else:
        with case.store.connect() as connection:
            connection.execute("UPDATE preflight_runs SET trigger_source='manual'")
    assert not await diagnose(case)
    case.executor.execute.assert_not_called()


async def test_deleted_agent_skips_without_fallback(diagnosis_case):
    """指定 Agent 已删除时只记录跳过，不能回退到其他审核 Agent。"""

    case = diagnosis_case
    del case.config.agents[CI_DIAGNOSIS_AGENT]
    assert not await diagnose(case)
    record = case.store.get_preflight_diagnosis(case.result.run_id)
    assert record["status"] == "skipped"
    assert "不存在或已删除" in record["error"]
    case.executor.execute.assert_not_called()


@pytest.mark.parametrize("status", ["failure", "timed_out"])
async def test_failure_diagnoses_once_and_preserves_ci(diagnosis_case, status):
    """真实失败和超时独立产生报告，并发事件和缓存复用均不能重复调用。"""

    case = diagnosis_case
    case.result = case.result.model_copy(update={"status": status})
    case.store.finish_preflight_run(case.result)
    results = await asyncio.gather(diagnose(case), diagnose(case))
    assert sorted(results) == [False, True]
    assert not await diagnose(case)
    case.executor.execute.assert_awaited_once()
    record = case.store.get_preflight_run(case.result.run_id)
    assert record["status"] == status
    assert record["diagnosis"]["status"] == "completed"
    assert "错误报告" in record["diagnosis"]["report"]
    assert case.executor.execute.call_args.kwargs["preflight_run_id"] == case.result.run_id
    assert case.executor.execute.call_args.kwargs["event"].current_snapshot.head_sha == case.result.head_sha


async def test_orchestrator_generates_report_without_starting_blocked_review(diagnosis_case):
    """完整编排保持失败门禁，只调用诊断角色并完成事件，不重跑 CI。"""

    case = diagnosis_case
    case.config.repositories[0].preflight.enabled = True
    case.config.rules = [RuleConfig(name="review", events=[case.event.type], agents=["code-reviewer"], run_preflight=True)]
    orchestrator = Orchestrator(case.config, recover_interrupted=False)
    orchestrator.executor = case.executor
    orchestrator.preflight = SimpleNamespace(ensure_passed=AsyncMock(return_value=case.result))
    summary = CycleSummary()
    await orchestrator.process_events(summary)
    case.executor.execute.assert_awaited_once()
    assert case.executor.execute.call_args.kwargs["agent_name"] == CI_DIAGNOSIS_AGENT
    assert summary.preflight_failures == 1
    assert orchestrator.store.pending_events() == []
    assert orchestrator.store.get_preflight_diagnosis(case.result.run_id)["status"] == "completed"


async def test_diagnosis_binds_stored_sha_even_when_event_has_new_current_snapshot(diagnosis_case):
    """旧事件的当前快照可被更新，报告必须仍读取失败 CI 的 SHA。"""

    case = diagnosis_case
    changed = case.event.model_copy(update={"current": case.event.current_snapshot.model_copy(update={"head_sha": "b" * 40})})
    with case.store.connect() as connection:
        connection.execute("UPDATE event_inbox SET payload=? WHERE event_id=?", (changed.model_dump_json(), case.event.id))
    assert await diagnose(case)
    assert case.executor.execute.call_args.kwargs["event"].current_snapshot.head_sha == case.result.head_sha


async def test_infrastructure_error_waits_for_last_retry(diagnosis_case):
    """Git 或进程故障只有在重试耗尽后才生成报告。"""

    case = diagnosis_case
    case.store.finish_preflight_run(case.result.model_copy(update={"status": "error"}))
    assert not await diagnose(case)
    with case.store.connect() as connection:
        connection.execute("UPDATE preflight_runs SET attempts=?", (case.config.runtime.event_retry_count + 1,))
    assert await diagnose(case)
    assert case.store.get_preflight_run(case.result.run_id)["status"] == "error"


async def test_model_error_is_redacted_and_does_not_change_ci(diagnosis_case):
    """诊断失败不覆盖 CI 失败，错误和报告中的凭据均脱敏。"""

    case = diagnosis_case
    case.executor.execute.side_effect = RuntimeError("模型错误 diagnosis-test-secret")
    assert await diagnose(case)
    record = case.store.get_preflight_run(case.result.run_id)
    assert record["status"] == "failure"
    assert record["diagnosis"]["status"] == "failed"
    assert "diagnosis-test-secret" not in record["diagnosis"]["error"]
    # 事件页沿用本次 CI 的脱敏诊断原因，不能混入命令输出或诊断报告。
    event = case.store.get_event_detail(case.event.id)
    check = event["preflights"][0]
    assert check == event["preflight"]
    assert check["status"] == "failure" and check["diagnosis_status"] == "failed"
    assert check["diagnosis_error"] == record["diagnosis"]["error"]
    assert "模型错误" in check["diagnosis_error"]
    assert "output" not in check and "report" not in check
    assert not await diagnose(case)


async def test_comment_failure_keeps_complete_redacted_report(diagnosis_case, monkeypatch):
    """远端评论失败只记录同步错误，完整报告仍可在 UI 复制。"""

    case = diagnosis_case
    case.config.repositories[0].preflight.publish_failure_comment = True
    case.executor.execute.return_value.final_message = "日志中的凭据 diagnosis-test-secret\n" + "报告" * 30000
    publish = AsyncMock(side_effect=RuntimeError("远端无权限 diagnosis-test-secret"))
    monkeypatch.setattr(ManagedCommentService, "publish_latest", publish)
    assert await diagnose(case)
    record = case.store.get_preflight_diagnosis(case.result.run_id)
    assert record["status"] == "completed"
    assert len(record["report"]) > 60000
    assert "diagnosis-test-secret" not in str(record)
    assert "远端无权限" in record["comment_error"]
    assert len(publish.call_args.kwargs["body"].encode()) < 60000


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_long_report_preserves_original_output_and_fold_structure(diagnosis_case, fence):
    """中文、HTML 转义和超长代码摘录共存时保留原日志、完整标签及截断提示。"""

    case = diagnosis_case
    result = case.result.model_copy(update={
        "output": "旧日志" * 10000 + "<&中文😀>" * 2000 + "最后一条失败信息 diagnosis-test-secret",
        "error": '错误 <&"' * 2000,
    })
    redactor = SecretRedactor(("diagnosis-test-secret",))
    original = build_failure_comment_body(case.config.repositories[0], result, redactor=redactor)
    report = f"## 失败原因\n\n{fence}text\n" + "堆栈日志😀\n" * 10000 + f"{fence}\n最终修复建议"
    body = build_failure_comment_body(
        case.config.repositories[0], result, redactor=redactor, diagnosis_report=report,
    )
    pattern = r"<details(?: open)?>.*?</details>"
    before = re.findall(pattern, original, flags=re.DOTALL)
    after = re.findall(pattern, body, flags=re.DOTALL)
    assert after[:-1] == before
    assert "最后一条失败信息" in body
    assert "diagnosis-test-secret" not in body
    assert "&lt;" in body
    assert len(body.encode("utf-8")) <= 54 * 1024
    assert body.count("<details>") == 2
    assert body.count("</details>") == 3
    assert after[-1].startswith("<details>\n<summary>✅ CI 失败诊断报告</summary>\n\n## 失败原因")
    assert f"\n{fence}\n\n> 诊断报告超过评论长度限制" in after[-1]
    assert "最终修复建议" not in body
    assert COPY_HEADING not in body
    assert body.endswith("本地 CI 通过后会自动删除活动失败评论。")


def test_report_fold_tags_cannot_close_outer_fold(diagnosis_case):
    """报告自带折叠标签和未闭合代码块时，外层诊断区仍默认折叠且可正常结束。"""

    report = "## 报告\n\n</details><DETAILS open><summary>内部</summary>\n\n```text\n错误"
    body = build_failure_comment_body(
        diagnosis_case.config.repositories[0], diagnosis_case.result,
        redactor=SecretRedactor(()), diagnosis_report=report,
    )
    reading, copy = body.split("\n\n<details>\n" + COPY_HEADING)
    assert reading.count("<details>") == reading.count("</details>") == 2
    assert "<details open>" not in reading
    assert html.escape("</details><DETAILS open><summary>内部</summary>") in reading
    assert reading.endswith("错误\n```\n\n</details>")
    # 复制区内的 HTML 和未闭合围栏都应当是字面内容，不能把阅读版的转义或补齐带进去。
    assert copy.startswith(f"\n\n````markdown\n{report}\n````\n\n</details>")


@pytest.mark.parametrize("github", [False, True])
def test_diagnosis_copy_preserves_redacted_markdown(diagnosis_case, github):
    """代码块内保留原始 Markdown，混用两种围栏或更长反引号也不能提前结束。"""

    report = "## 错误原因\n\n- 失败 😀\n\n`````python\nprint('<&>')\n`````\n\n~~~text\ndiagnosis-test-secret\n~~~"
    body = build_failure_comment_body(
        diagnosis_case.config.repositories[0], diagnosis_case.result, github=github,
        redactor=SecretRedactor(("diagnosis-test-secret",)), diagnosis_report=report,
    )
    safe = report.replace("diagnosis-test-secret", "********")
    assert "diagnosis-test-secret" not in body
    assert body.count(safe) == 2
    assert body.count(COPY_HEADING) == 1
    assert f"<details>\n{COPY_HEADING}\n\n``````markdown\n{safe}\n``````\n\n</details>" in body


@pytest.mark.parametrize("github, budget", [(False, 54 * 1024), (True, 60 * 1024)])
def test_copy_fold_budget_preserves_readable_report_and_evidence(diagnosis_case, github, budget):
    """按真实 UTF-8 字节测试刚好容纳和多出一字节，空间不足时只省略复制区。"""

    report = "## 根因\n" + "中文😀" * 2300

    def render(extra: str) -> str:
        """变化的日志说明只出现一次，可精确调整整条评论的大小。"""

        return build_failure_comment_body(
            diagnosis_case.config.repositories[0], diagnosis_case.result, github=github,
            redactor=SecretRedactor(()), diagnosis_report=report, log_details="日志链接" + extra,
        )

    padding = "x" * (budget - len(render("").encode()))
    exact = render(padding)
    assert len(exact.encode()) == budget and exact.count(report) == 2
    assert COPY_HEADING in exact
    overflow = render(padding + "x")
    assert COPY_HEADING not in overflow
    assert overflow.count(report) == 1 and "诊断报告超过" not in overflow
    assert "日志链接" + padding + "x" in overflow and "AssertionError" in overflow
    assert len(overflow.encode()) <= budget


async def test_cancelled_diagnosis_keeps_ci_result(diagnosis_case):
    """服务取消需要保留诊断终态并继续传播取消。"""

    case = diagnosis_case
    case.executor.execute.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await diagnose(case)
    assert case.store.get_preflight_diagnosis(case.result.run_id)["status"] == "cancelled"
    assert case.store.get_preflight_run(case.result.run_id)["status"] == "failure"


def test_atomic_claim_and_restart_recovery(diagnosis_case):
    """多线程原子占位与服务重启恢复不会重复创建或覆盖中断状态。"""

    case = diagnosis_case
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: case.store.begin_preflight_diagnosis(case.result.run_id, CI_DIAGNOSIS_AGENT), range(8)))
    assert sum(claims) == 1
    case.store.recover_interrupted_work()
    case.store.finish_preflight_diagnosis(case.result.run_id, status="completed", report="迟到报告")
    record = case.store.get_preflight_diagnosis(case.result.run_id)
    assert record["status"] == "failed"
    assert "异常退出" in record["error"]
    assert record["report"] == ""


@pytest.mark.parametrize("provider", ["github-main", "gitlab-main"])
async def test_report_updates_existing_comment_and_never_revives_stale_failure(diagnosis_case, monkeypatch, provider):
    """两个平台补充折叠报告并保留原始信息，无后台链接，成功后拒绝迟到写回。"""

    case = diagnosis_case
    case.config.repositories[0].provider = provider
    case.config.repositories[0].preflight.publish_failure_comment = True
    case.config.web.public_url = "http://10.151.92.100:8080"
    case.result = case.result.model_copy(update={"error": "测试断言失败"})
    case.store.finish_preflight_run(case.result)
    attachment = "https://gitlab.example.com/-/project/23/uploads/abc/ci.log" if provider == "gitlab-main" else None
    if attachment:
        case.store.save_preflight_log_upload(case.result.run_id, 1, status="completed", attempts=1, url=attachment)
    monkeypatch.setenv("GITLAB_TOKEN", "test-gitlab-secret")
    remote = SimpleNamespace(
        create_change_request_comment=AsyncMock(return_value="comment-1"),
        update_change_request_comment=AsyncMock(return_value=True),
        delete_change_request_comment=AsyncMock(),
    )

    class ProviderContext:
        """模拟平台上下文，不发起任何真实远端请求。"""

        async def __aenter__(self):
            return remote

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr("teamwork_review_agents.managed_comments.create_provider", lambda *_a, **_kw: ProviderContext())
    service = ManagedCommentService(case.config, case.store)
    args = dict(repository_id="demo", number=7, namespace="preflight", slot="teamwork/local-ci",
                source_generation=1, source_head_sha=case.result.head_sha, replace_existing=False)
    await PreflightExecutor(case.config, case.store)._sync_failure_comment(case.config.repositories[0], case.result)
    original = remote.create_change_request_comment.call_args.args[2]
    # 模拟调度只持有精简结果，原始失败信息仍须从持久化记录取回。
    case.result = case.result.model_copy(update={"output": "", "error": None})
    assert await diagnose(case)
    remote.update_change_request_comment.assert_awaited_once()
    remote.create_change_request_comment.assert_awaited_once()
    body = remote.update_change_request_comment.call_args.args[2]
    report_fold = re.search(r"\n<details>\n<summary>✅ CI 失败诊断报告</summary>.*?</details>", body, re.DOTALL)
    assert report_fold is not None
    copy_fold = f"\n<details>\n{COPY_HEADING}\n\n```markdown\n## 错误报告\n测试断言失败。\n```\n\n</details>"
    assert body.replace(report_fold.group(0) + "\n" + copy_fold + "\n", "", 1) == original
    assert "## 错误报告\n测试断言失败。" in report_fold.group(0)
    if provider == "github-main":
        assert "**末尾输出**" in body
    else:
        assert "<details>\n<summary>末尾输出</summary>" in body
    assert "- 失败步骤：`test-all`" in body
    assert "- 退出码：`1`" in body
    assert "AssertionError: 预期拒绝，实际成功" in body
    assert "测试断言失败" in body
    assert "#preflight=" not in body
    assert case.config.web.public_url not in body
    assert "查看 CI 日志与完整报告" not in body
    if attachment:
        assert f"[查看完整 CI 运行日志]({attachment})" in body
    assert "诊断报告超过评论长度限制" not in body
    case.create_run("ci-new-success", "success")
    assert (await service.publish_latest(**args, body="迟到报告", update_existing=True, preflight_run_id=case.result.run_id))["action"] == "obsolete"
    new = case.create_run("ci-next-failure")
    changed = case.event.current_snapshot.model_copy(update={"head_sha": "b" * 40})
    case.store.save_snapshot_and_events(changed, detect_events(case.event.current_snapshot, changed))
    assert (await service.publish_latest(**args, body="旧源报告", update_existing=True, preflight_run_id=new.run_id))["action"] == "obsolete"
    remote.update_change_request_comment.assert_awaited_once()


async def test_real_executor_diagnosis_skips_checkout_dependencies_and_links_audit(diagnosis_case, monkeypatch):
    """生产执行器只读分支仍保存正常审计运行，却不准备仓库或执行脚本。"""

    case = diagnosis_case
    case.executor = AgentExecutor(case.config, case.store)
    prepare = AsyncMock(side_effect=AssertionError("诊断不能安装依赖"))
    monkeypatch.setattr("teamwork_review_agents.executor.prepare_agent_workspace", prepare)
    monkeypatch.setattr("teamwork_review_agents.executor.check_runtime_readiness", AsyncMock(side_effect=AssertionError("诊断无需命令沙盒")))

    async def model_run(_self, **kwargs):
        """仅替代模型调用，保留整个执行器状态机。"""

        assert kwargs["context"].preflight_run_id == case.result.run_id
        assert kwargs["process_environment"] == {}
        assert kwargs["agent"].sandbox == "read-only"
        assert kwargs["agent"].allowed_sub_agents == []
        assert "read_ci_log" in kwargs["prompt"]
        assert "完整日志" in kwargs["prompt"]
        return AgentResult(run_id=kwargs["run_id"], root_run_id=kwargs["root_run_id"],
                           agent_name=kwargs["agent_name"], status="completed", final_message="## 失败报告\n证据已核对。")

    monkeypatch.setattr("teamwork_review_agents.codex_model_runner.CodexModelRunner.run", model_run)
    assert await diagnose(case)
    record = case.store.get_preflight_diagnosis(case.result.run_id)
    assert record["status"] == "completed", record
    run = case.store.get_run(record["agent_run_id"])
    assert run["status"] == "completed"
    assert run["workspace_status"] == "not-created"
    assert not run["workspace_path"]
    prepare.assert_not_called()


def diagnosis_context(case):
    """绑定测试用例的真实 CI 记录，工具不能由模型另选目标。"""

    return InvocationContext(config_path=str(case.config.config_path), current_agent=CI_DIAGNOSIS_AGENT,
                             run_id="diagnostic", root_run_id="diagnostic", event=case.event,
                             preflight_run_id=case.result.run_id)


def test_log_search_spans_chunks_and_paginates_original_line_numbers(diagnosis_case):
    """完整日志搜索不能遗漏输出块边界或末尾汇总之外的报错。"""

    case = diagnosis_case
    for chunk in ["准备\nTypeEr", "ror: 第一处\n成功\nTypeError: 第二处\n", "结束"]:
        case.store.append_preflight_log(case.result.run_id, stream="stdout", event_type="output", payload=chunk)
    context = diagnosis_context(case)
    first = execute_ci_diagnosis_tool(case.config, context, "read_ci_log", {"search": "typeerror", "limit": 1}, None)
    assert first["lines"] == [{"line": 2, "text": "TypeError: 第一处"}]
    assert first["has_more"]
    second = execute_ci_diagnosis_tool(case.config, context, "read_ci_log", {"search": "typeerror", "offset": first["next_offset"]}, None)
    assert second["lines"] == [{"line": 4, "text": "TypeError: 第二处"}]
    assert not second["has_more"]


async def test_diagnosis_extracts_redacted_errors_and_groups_log_matches(diagnosis_case):
    """跨块异常自动带入诊断，批量检索合并重叠邻行并保持下一页连续。"""

    case = diagnosis_case
    for chunk in ["启动\nTraceba", "ck (most recent call last):\n  at abc\nValueError: diagnosis-test-", "secret\n退出\n结束"]:
        case.store.append_preflight_log(case.result.run_id, stream="stdout", event_type="output", payload=chunk)
    assert await diagnose(case)
    excerpt = case.executor.execute.await_args.kwargs["extra_context"]["failure_excerpt"]
    assert excerpt[3] == {"line": 4, "text": "ValueError: ********"}
    args = {"searches": ["Traceback", "valueerror"], "context_lines": 1, "limit": 3}
    context = diagnosis_context(case)
    page = execute_ci_diagnosis_tool(case.config, context, "read_ci_log", args, None)
    assert [row["line"] for row in page["lines"]] == [1, 2, 3]
    args["offset"] = page["next_offset"]
    page = execute_ci_diagnosis_tool(case.config, context, "read_ci_log", args, None)
    assert [row["line"] for row in page["lines"]] == [4, 5]
    assert not page["has_more"]
    for bad in [{"searches": [""]}, {"searches": ["a"] * 9}, {"context_lines": 9}]:
        with pytest.raises(ValueError):
            execute_ci_diagnosis_tool(case.config, context, "read_ci_log", bad, None)


def test_historical_log_fallback_and_result_file_boundaries(diagnosis_case, tmp_path):
    """旧 CI 输出仍可检索，补读大结果只允许当前运行的受管文件。"""

    case = diagnosis_case
    context = diagnosis_context(case)
    result = execute_ci_diagnosis_tool(case.config, context, "read_ci_log", {}, None)
    assert result["lines"][0]["text"].startswith("AssertionError")
    root = tmp_path / "runtime"
    (root / "tool-results").mkdir(parents=True)
    (root / "tool-results" / "result-test.json").write_text("完整中文日志", encoding="utf-8")
    page = execute_ci_diagnosis_tool(case.config, context, "read_ci_tool_result", {"filename": "result-test.json", "limit": 2}, root)
    assert page == {"text": "完整", "next_offset": 2}
    with pytest.raises(ValueError):
        execute_ci_diagnosis_tool(case.config, context, "read_ci_tool_result", {"filename": "../auth.json"}, root)


@pytest.mark.parametrize("name", ["execute_command", "apply_patch", "wait_for_ci", "publish_comment", "invoke_agent"])
def test_diagnosis_rejects_all_writing_and_execution_tools(diagnosis_case, name):
    """即使模型猜出通用工具名称，也不能绕过诊断只读边界。"""

    case = diagnosis_case
    with pytest.raises(PermissionError):
        execute_ci_diagnosis_tool(case.config, diagnosis_context(case), name, {}, None)


def test_source_is_read_from_failure_commit_not_current_checkout(diagnosis_case):
    """真实 Git 对象读取固定失败提交，不受当前分支代码或未提交修改影响。"""

    case = diagnosis_case
    root = case.config.repositories[0].workspace

    def git(*args):
        """仅在临时测试仓库创建两个本地提交。"""

        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()

    git("init")
    git("config", "user.email", "ci-test@example.com")
    git("config", "user.name", "CI 测试")
    (root / "test.ts").write_text("失败提交的原始断言\n", encoding="utf-8")
    (root / "source.ts").write_text("第一行\n第二行\n", encoding="utf-8")
    git("add", "test.ts", "source.ts")
    git("commit", "-m", "初始测试")
    sha = git("rev-parse", "HEAD")
    (root / "test.ts").write_text("最新分支的新断言\n", encoding="utf-8")
    git("commit", "-am", "修改测试")
    with case.store.connect() as connection:
        connection.execute("UPDATE preflight_runs SET head_sha=?", (sha,))
    case.event = case.event.model_copy(update={"new": case.event.current_snapshot.model_copy(update={"head_sha": sha})})
    context = diagnosis_context(case)
    output = execute_ci_diagnosis_tool(case.config, context, "read_ci_source", {"path": "test.ts"}, None)
    assert output["sha"] == sha
    assert output["lines"][0]["text"] == "失败提交的原始断言"
    assert execute_ci_diagnosis_tool(case.config, context, "read_ci_source", {}, None)["lines"][0]["text"] == "source.ts"
    ranges = [{"path": "test.ts"}, {"path": "source.ts", "offset": 1}, {"path": "source.ts", "limit": 1}]
    batch = execute_ci_diagnosis_tool(case.config, context, "read_ci_source", {"ranges": ranges}, None)
    assert batch["sha"] == sha
    assert [page["lines"][0]["text"] for page in batch["ranges"]] == ["失败提交的原始断言", "第二行", "第一行"]
    # 重现模型自动填充顶层字段的请求，顶层路径即使不存在也不应被读取。
    schema = next(tool["parameters"] for tool in ci_diagnosis_tools() if tool["name"] == "read_ci_source")
    validator = Draft202012Validator(schema)
    for top in [
        {"path": "", "offset": 0, "limit": 100, "search": ""},
        {"path": "missing.ts", "offset": 50, "limit": 1, "search": "无匹配"},
    ]:
        arguments = {**top, "ranges": ranges}
        validator.validate(arguments)
        assert execute_ci_diagnosis_tool(case.config, context, "read_ci_source", arguments, None) == batch
    listing = {"ranges": [{"path": "", "search": "test.ts"}, {"path": "source.ts"}]}
    validator.validate(listing)
    pages = execute_ci_diagnosis_tool(case.config, context, "read_ci_source", listing, None)["ranges"]
    assert pages[0]["lines"] == [{"line": 2, "text": "test.ts"}]
    assert pages[1]["lines"][0]["text"] == "第一行"
    for bad in [None, [], ranges * 3, [{}], [{"path": "../secret"}], [{"path": "test.ts", "sha": sha}],
                [{"path": "test.ts", "offset": -1}], [{"path": "source.ts", "limit": True}]]:
        with pytest.raises(ValueError):
            execute_ci_diagnosis_tool(case.config, context, "read_ci_source", {"ranges": bad}, None)
    for bad in [{"sha": sha}, {"path": "/secret"}, {"limit": 101}, {"offset": -1}, {"search": 2}]:
        with pytest.raises(ValueError):
            execute_ci_diagnosis_tool(case.config, context, "read_ci_source", {**bad, "ranges": ranges}, None)
    with pytest.raises(ValueError):
        execute_ci_diagnosis_tool(case.config, context, "read_ci_source", {"path": "../auth.json"}, None)
    assert (root / "test.ts").read_text(encoding="utf-8") == "最新分支的新断言\n"


async def test_end_to_end_model_uses_only_diagnosis_tools_and_redacted_evidence(diagnosis_case, monkeypatch):
    """真实执行器及模型工具循环通过模拟 HTTP 完成报告，全程无沙盒脚本或远端调用。"""

    from teamwork_review_agents.codex_model_client import CodexResponsesClient

    case = diagnosis_case
    case.config.runtime.managed_sandbox.enabled = False
    case.executor = AgentExecutor(case.config, case.store)
    case.store.append_preflight_log(case.result.run_id, stream="stdout", event_type="output",
                                   payload="AssertionError: diagnosis-test-secret\n")
    payloads = []

    async def respond(_self, payload, **_kwargs):
        """模拟模型先读完整错误再返回报告，不读取真实账号或发 HTTP。"""

        payloads.append(payload)
        assert {tool["name"] for tool in payload["tools"]} == {"read_ci_log", "read_ci_source", "read_ci_tool_result"}
        if len(payloads) == 1:
            return {"id": "resp1", "output": [{"type": "function_call", "call_id": "call1", "name": "read_ci_log", "arguments": json.dumps({"search": "AssertionError"})}]}
        outputs = [entry for entry in payload["input"] if entry.get("type") == "function_call_output"]
        assert outputs and "AssertionError" in str(outputs)
        assert "diagnosis-test-secret" not in str(outputs)
        return {"id": "resp2", "output": [{"type": "message", "content": [{"type": "output_text", "text": "## 失败原因\n断言失败；具体根因待源码核对。"}]}]}

    monkeypatch.setattr(CodexResponsesClient, "create_response", respond)
    monkeypatch.setattr("teamwork_review_agents.codex_model_client._codex_client_version", lambda _command: "0.159.2")
    monkeypatch.setattr("teamwork_review_agents.codex_model_runner.SkillProjection", lambda *_args, **_kwargs: pytest.fail("诊断不能投影仓库技能"))
    assert await diagnose(case)
    record = case.store.get_preflight_diagnosis(case.result.run_id)
    assert record["status"] == "completed", record
    assert "具体根因待源码核对" in record["report"]
    assert len(payloads) == 2


@pytest.mark.parametrize("mode", ["gap", "no-match", "no-gap", "line-only"])
async def test_diagnosis_searches_gap_before_first_report(diagnosis_case, monkeypatch, mock_codex_client_version, mode):
    """模型首轮直接出报告时，省略区间仍须先检索，单行截短和普通日志不增加读取。"""

    from teamwork_review_agents.codex_model_client import CodexResponsesClient

    case = diagnosis_case
    case.config.runtime.managed_sandbox.enabled = False
    case.config.agents[CI_DIAGNOSIS_AGENT].max_tool_rounds = 1
    case.executor = AgentExecutor(case.config, case.store)
    # 前 40 行已超过普通搜索的页长，唯一的中间报错和凭据都跨输出块。
    head = "ERROR early\n" * 40
    tail = "ERROR late\n".rjust(len(head) * 3)
    monkeypatch.setattr("teamwork_review_agents.ci_diagnosis_tools._EXCERPT_SCAN_CHARS", len(head) * 4)
    chunks = {
        "gap": [head, "AssertionEr", "ror: 中间故障 diagnosis-test-", "secret\n", tail],
        "no-match": ["ok\n" * 1000],
        "no-gap": [head, tail],
        "line-only": ["普通超长行" * 30 + "\n"],
    }[mode]
    if mode == "line-only":
        monkeypatch.setattr("teamwork_review_agents.ci_diagnosis_tools._EXCERPT_LINE_CHARS", 20)
    for chunk in chunks:
        case.store.append_preflight_log(case.result.run_id, stream="stdout", event_type="output", payload=chunk)

    respond = AsyncMock(return_value={"id": "resp", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": "## 失败诊断\n已检查现有证据。"},
    ]}]})
    monkeypatch.setattr(CodexResponsesClient, "create_response", respond)
    assert await diagnose(case)
    record = case.store.get_preflight_diagnosis(case.result.run_id)
    assert record["status"] == "completed", record
    respond.assert_awaited_once()
    payload = respond.await_args.args[0]
    assert payload["tool_choice"] == "none"
    logs = case.store.list_run_logs(record["agent_run_id"])
    assert "diagnosis-test-secret" not in str([logs, payload])
    items = (json.loads(log["payload"])["item"] for log in logs if log["event_type"] == "item.completed")
    calls = [item for item in items if item.get("tool") == "read_ci_log"]
    if mode in {"no-gap", "line-only"}:
        assert not calls
        return
    call, = calls
    assert call["tool"] == "read_ci_log" and call["arguments"]["searches"]
    result = call["result"]
    assert result["full_scan"] and result["run_id"] == case.result.run_id
    assert result["scanned_lines"] == "".join(chunks).count("\n")
    assert result["match_count"] == (42 if mode == "gap" else 0)
    assert result["gap_match_count"] == (1 if mode == "gap" else 0)
    assert '"gap_match_count": ' + str(result["gap_match_count"]) in str(payload["input"])
    if mode == "gap":
        assert result["lines"] == [{"line": 41, "text": "AssertionError: 中间故障 ********"}]
        assert "中间故障" in str(payload["input"])


def test_full_log_search_counts_long_lines_beyond_preview_and_reads_to_eof(diagnosis_case):
    """超长行尾跨块命中，换行间不拼接关键词，首尾样例满后仍统计未换行的最后一行。"""

    case = diagnosis_case
    chunks = ["err\nor\n", "长" * 200_000, "EXCEP", "TION\n", "failed error\n" * 20, "PaNic"]
    for chunk in chunks:
        case.store.append_preflight_log(case.result.run_id, stream="stdout", event_type="output", payload=chunk)
    context = diagnosis_context(case).model_copy(update={"ci_log_gap": (1, 24)})
    result = execute_ci_diagnosis_tool(case.config, context, "read_ci_log", {
        "searches": ["error", "fail", "exception", "panic"],
    }, None, full_log_scan=True)
    assert result["scanned_lines"] == 24
    assert result["match_count"] == result["gap_match_count"] == 22
    assert [row["line"] for row in result["lines"]] == [3, 4, 5, 6, 7, 20, 21, 22, 23, 24]
    assert "超长行命中" in result["lines"][0]["text"]
    assert len(str(result)) < 1000


async def test_required_search_failure_blocks_report_and_retry_searches_again(
    diagnosis_case, monkeypatch, mock_codex_client_version,
):
    """中途读取异常不能以局部证据出报告；手动重新诊断恢复后仍先检索同一 CI。"""

    from teamwork_review_agents.codex_model_client import CodexResponsesClient

    case = diagnosis_case
    case.config.runtime.managed_sandbox.enabled = False
    case.config.repositories[0].preflight.enabled = True
    case.executor = AgentExecutor(case.config, case.store)
    run_id = case.result.run_id
    monkeypatch.setattr("teamwork_review_agents.ci_diagnosis_tools._EXCERPT_SCAN_CHARS", 40)
    case.store.append_preflight_log(run_id, stream="stdout", event_type="output",
                                    payload="a\n" * 5 + "fatal: 中间故障\n" + "b\n" * 15)

    def broken_read(_self, _run_id):
        """模拟读到第一个关键词后日志存储不可用。"""

        yield "ERROR\n"
        raise OSError("读取中断 diagnosis-test-secret")

    respond = AsyncMock(return_value={"id": "resp", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": "## 重新诊断报告"},
    ]}]})
    monkeypatch.setattr(CodexResponsesClient, "create_response", respond)
    with monkeypatch.context() as patch:
        patch.setattr(StateStore, "iter_preflight_output", broken_read)
        assert await diagnose(case)
    respond.assert_not_awaited()
    record = case.store.get_preflight_diagnosis(run_id)
    assert record["status"] == "failed" and not record["report"]
    assert "完整日志关键词检索" in record["error"] and "diagnosis-test-secret" not in str(record)
    assert case.store.get_preflight_run(run_id)["status"] == "failure"

    manager = DiagnosisRetryManager()
    assert await manager.start(case.config, case.store, run_id, 1) == 2
    async with asyncio.timeout(10):
        while manager.has_active_operations():
            await asyncio.sleep(0.01)
    record = case.store.get_preflight_diagnosis(run_id)
    assert record["status"] == "completed", record
    respond.assert_awaited_once()
    assert "fatal: 中间故障" in str(respond.await_args.args[0]["input"])
    assert case.store.get_preflight_run(run_id)["status"] == "failure"


@pytest.mark.parametrize(("limit", "rounds", "reason"), [
    (64, [[-1, -1, -1], [-1], [-1]], "连续 3 轮"),
    (64, [[-1], [-1], [-1, 0], [-1], [-1], [-1]], "连续 3 轮"),
    (64, [[-1], [-1], [101], [101], [101]], "连续 3 轮"),
    (3, [[0], [0]], "仅剩最后一轮"),
])
async def test_diagnosis_reserves_report_round(
    diagnosis_case, monkeypatch, mock_codex_client_version, limit, rounds, reason,
):
    """同轮并发失败只计一次，成功或错误变化中断连续失败，最后一轮只生成报告。"""

    from teamwork_review_agents.codex_model_client import CodexResponsesClient

    case = diagnosis_case
    case.config.runtime.managed_sandbox.enabled = False
    case.config.agents[CI_DIAGNOSIS_AGENT].max_tool_rounds = limit
    case.executor = AgentExecutor(case.config, case.store)
    payloads = []

    async def respond(_self, payload, **_kwargs):
        """用非法页码、非法页长和正常查询模拟真实的工具结果。"""

        index = len(payloads)
        payloads.append(payload)
        if index < len(rounds):
            calls = [{
                "type": "function_call", "call_id": f"call-{index}-{i}", "name": "read_ci_log",
                "arguments": json.dumps({"limit": value} if value == 101 else {"offset": value}),
            } for i, value in enumerate(rounds[index])]
            return {"id": f"resp-{index}", "output": calls}
        return {"id": "final", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": "## 失败原因\n部分证据缺失，具体原因待验证。"},
        ]}]}

    monkeypatch.setattr(CodexResponsesClient, "create_response", respond)
    assert await diagnose(case)
    record = case.store.get_preflight_diagnosis(case.result.run_id)
    assert record["status"] == "completed", record
    assert "证据缺失" in record["report"]
    assert [payload["tool_choice"] for payload in payloads] == ["auto"] * len(rounds) + ["none"]
    assert payloads[-1]["parallel_tool_calls"] is False
    assert reason in payloads[-1]["instructions"]
    assert case.store.get_preflight_run(case.result.run_id)["status"] == "failure"


async def test_diagnosis_rejects_calls_during_report(diagnosis_case, monkeypatch, mock_codex_client_version):
    """即使上游忽略禁用工具的要求，最后一轮也不会再执行工具或追加轮次。"""

    from teamwork_review_agents.codex_model_client import CodexResponsesClient
    from teamwork_review_agents.model_tools import ModelToolExecutor

    case = diagnosis_case
    case.config.runtime.managed_sandbox.enabled = False
    case.config.agents[CI_DIAGNOSIS_AGENT].max_tool_rounds = 1
    case.executor = AgentExecutor(case.config, case.store)
    respond = AsyncMock(return_value={"id": "resp", "output": [{
        "type": "function_call", "call_id": "call", "name": "read_ci_log", "arguments": "{}",
    }]})
    execute = AsyncMock()
    monkeypatch.setattr(CodexResponsesClient, "create_response", respond)
    monkeypatch.setattr(ModelToolExecutor, "execute", execute)
    assert await diagnose(case)
    record = case.store.get_preflight_diagnosis(case.result.run_id)
    assert record["status"] == "failed" and "已禁用工具" in record["error"]
    respond.assert_awaited_once()
    execute.assert_not_awaited()


@pytest.mark.parametrize("stop", ["timeout", "cancel"])
async def test_diagnosis_model_total_deadline_and_cancellation(diagnosis_case, monkeypatch, stop):
    """诊断根 Agent 也有总时限，且支持 UI 取消正在等待的模型。"""

    from teamwork_review_agents.codex_model_client import CodexResponsesClient
    from teamwork_review_agents.codex_model_runner import CodexModelRunner

    case = diagnosis_case
    agent = case.config.agents[CI_DIAGNOSIS_AGENT].model_copy(update={"timeout_seconds": 0.1})
    entered = asyncio.Event()

    async def pending(_self, _payload, **_kwargs):
        """模拟持续等待上游，验证看门狗真正中断请求。"""

        entered.set()
        await asyncio.Event().wait()

    async def cancelled():
        return stop == "cancel" and entered.is_set()

    monkeypatch.setattr(CodexResponsesClient, "create_response", pending)
    monkeypatch.setattr("teamwork_review_agents.codex_model_client._codex_client_version", lambda _command: "0.159.2")
    result = await asyncio.wait_for(CodexModelRunner(case.config).run(
        run_id="diagnostic", root_run_id="diagnostic", parent_run_id=None,
        agent_name=CI_DIAGNOSIS_AGENT, agent=agent, repository=case.config.repositories[0],
        context=diagnosis_context(case), prompt="诊断", process_environment={}, cancel_check=cancelled,
    ), timeout=5)
    assert result.status == ("cancelled" if stop == "cancel" else "timed_out")


@pytest.fixture(params=["github-main", "gitlab-main"])
def diagnosis_comments(diagnosis_case, request, monkeypatch):
    """两个平台均走真实评论锁，网络写入只保存到测试内存中。"""

    case = diagnosis_case
    case.repo = case.config.repositories[0]
    case.repo.provider = request.param
    case.repo.preflight.publish_failure_comment = True
    monkeypatch.setenv("GITLAB_TOKEN", "diagnosis-test-secret")
    remote = AsyncMock()
    remote.__aenter__.return_value = remote
    remote.create_change_request_comment.return_value = "123"
    remote.update_change_request_comment.return_value = True
    monkeypatch.setattr("teamwork_review_agents.managed_comments.create_provider", lambda *_a, **_kw: remote)
    case.remote = remote
    case.publisher = PreflightExecutor(case.config, case.store)
    return case


async def start_diagnosis_agent(kwargs, run_id="diagnostic-agent-run"):
    """模拟执行器先登记排队运行，再通知实际执行。"""

    reservation = SimpleNamespace(run_id=run_id)
    await kwargs["run_started_callback"](reservation)
    await kwargs["run_execution_callback"](reservation)


async def test_only_started_diagnosis_shows_progress_then_merges_log(diagnosis_comments):
    """排队不占位，启动才提示，日志补链仍留提示，最后报告在同一评论内替换提示。"""

    case = diagnosis_comments
    await case.publisher._sync_failure_comment(case.repo, case.result)
    assert "诊断" not in case.remote.create_change_request_comment.call_args.args[2]
    link = "https://example.com/ci/123"

    async def run(**kwargs):
        """模拟 Agent 启动前后各有一次附件补链。"""

        reservation = SimpleNamespace(run_id="diagnostic-agent-run")
        await kwargs["run_started_callback"](reservation)
        assert case.store.get_preflight_diagnosis(case.result.run_id)["status"] == "queued"
        case.remote.update_change_request_comment.assert_not_awaited()
        await case.publisher._sync_failure_comment(case.repo, case.result, replace_existing=False, update_existing=True)
        assert "诊断" not in case.remote.update_change_request_comment.call_args.args[2]
        await kwargs["run_execution_callback"](reservation)
        progress = case.remote.update_change_request_comment.call_args.args[2]
        assert "⏳ **CI 失败诊断中**" in progress and "完成后将自动更新本评论" in progress
        assert "CI 失败诊断报告" not in progress and COPY_HEADING not in progress
        options = {}
        if case.repo.provider == "github-main":
            from teamwork_review_agents.github_ci_logs import ARTIFACT_LAYOUT
            options = {"layout_key": ARTIFACT_LAYOUT, "inline_body": f"[查看完整 CI 运行日志]({link})"}
        case.store.save_preflight_log_upload(case.result.run_id, 1, status="completed", attempts=1, url=link, **options)
        await case.publisher._sync_failure_comment(case.repo, case.result, replace_existing=False, update_existing=True)
        updated = case.remote.update_change_request_comment.call_args.args[2]
        assert link in updated and updated.count("CI 失败诊断中") == 1
        return case.executor.execute.return_value

    case.executor.execute.side_effect = run
    assert await diagnose(case)
    final = case.remote.update_change_request_comment.call_args.args[2]
    assert link in final and "CI 失败诊断中" not in final
    assert "<summary>✅ CI 失败诊断报告</summary>" in final and "测试断言失败" in final
    assert final.count(COPY_HEADING) == 1
    assert "AssertionError" in final and "test-all" in final
    case.remote.create_change_request_comment.assert_awaited_once()
    case.remote.delete_change_request_comment.assert_not_awaited()
    assert all(call.args[1] == "123" for call in case.remote.update_change_request_comment.await_args_list)


@pytest.mark.parametrize("scenario", ["disabled", "skipped", "comments_off"])
async def test_no_placeholder_without_diagnosis_or_comment(diagnosis_comments, scenario):
    """关闭或跳过诊断不能显示提示，关闭评论时只生成本地报告。"""

    case = diagnosis_comments
    settings = case.repo.preflight
    if scenario == "disabled":
        settings.failure_diagnosis_enabled = False
    elif scenario == "skipped":
        del case.config.agents[settings.failure_diagnosis_agent]
    else:
        settings.publish_failure_comment = False

    async def start(**kwargs):
        """关闭评论时即使诊断确实启动，也不得远端写入。"""

        await start_diagnosis_agent(kwargs)
        return case.executor.execute.return_value

    case.executor.execute.side_effect = start
    await case.publisher._sync_failure_comment(case.repo, case.result)
    assert await diagnose(case) == (scenario == "comments_off")
    case.remote.update_change_request_comment.assert_not_awaited()
    if scenario == "comments_off":
        case.remote.create_change_request_comment.assert_not_awaited()
        return
    # 禁用配置下即使读取到切换前的运行记录，也不可重新生成进度占位。
    if scenario == "disabled":
        case.store.begin_preflight_diagnosis(case.result.run_id, CI_DIAGNOSIS_AGENT)
        case.store.link_preflight_diagnosis_run(case.result.run_id, "previous")
        assert case.store.mark_preflight_diagnosis_running(case.result.run_id, "previous")
    await case.publisher._sync_failure_comment(case.repo, case.result, replace_existing=False, update_existing=True)
    assert "诊断" not in case.remote.update_change_request_comment.call_args.args[2]


@pytest.mark.parametrize("outcome,label", [
    ("failed", "异常"), ("cancelled", "已取消"), ("timed_out", "超时"),
])
async def test_diagnosis_terminal_error_replaces_progress(diagnosis_comments, outcome, label, monkeypatch):
    """终态错误脱敏并按纯文本显示，不会破坏评论折叠或更改 CI 结果。"""

    case = diagnosis_comments
    await case.publisher._sync_failure_comment(case.repo, case.result)
    monkeypatch.setattr(case.store, "get_run", lambda _id: {"status": outcome})

    async def fail(**kwargs):
        """先触发真实的启动回调，再由执行器返回异常。"""

        await start_diagnosis_agent(kwargs, "failed-agent")
        assert "CI 失败诊断中" in case.remote.update_change_request_comment.call_args.args[2]
        if outcome == "cancelled":
            raise asyncio.CancelledError()
        raise RuntimeError("错误" * 2000 + "诊断中断 </pre> diagnosis-test-secret")

    case.executor.execute.side_effect = fail
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await diagnose(case)
    else:
        assert await diagnose(case)
    body = case.remote.update_change_request_comment.call_args.args[2]
    assert f"❌ **CI 失败诊断{label}**" in body
    assert "CI 失败诊断中" not in body and "CI 失败诊断报告" not in body
    assert COPY_HEADING not in body
    assert "diagnosis-test-secret" not in body and "失败步骤" in body
    if outcome != "cancelled":
        assert "诊断中断 &lt;/pre&gt; ********" in body
        assert len(body.rsplit("<pre>", 1)[1].split("</pre>")[0].encode()) <= 1024
    assert case.store.get_preflight_run(case.result.run_id)["status"] == "failure"
    case.remote.create_change_request_comment.assert_awaited_once()


async def test_failed_progress_write_does_not_stop_diagnosis(diagnosis_comments):
    """平台拒绝进度更新时仍执行诊断，完成后补入最终报告。"""

    case = diagnosis_comments
    await case.publisher._sync_failure_comment(case.repo, case.result)
    case.remote.update_change_request_comment.side_effect = [RuntimeError("临时失败"), True]

    async def run(**kwargs):
        """开始时的网络错误不应传给模型运行器。"""

        await start_diagnosis_agent(kwargs)
        return case.executor.execute.return_value

    case.executor.execute.side_effect = run
    assert await diagnose(case)
    assert case.store.get_preflight_diagnosis(case.result.run_id)["status"] == "completed"
    assert case.remote.update_change_request_comment.await_count == 2
    assert "CI 失败诊断报告" in case.remote.update_change_request_comment.call_args.args[2]


def seed_failed_diagnosis(case, status="failed"):
    """模拟升级前的失败记录，保留旧运行入口。"""

    run_id = case.result.run_id
    assert case.store.begin_preflight_diagnosis(run_id, "old-agent")
    case.store.link_preflight_diagnosis_run(run_id, "old-run")
    case.store.finish_preflight_diagnosis(run_id, status=status, error="旧诊断达到轮数上限")
    return run_id


@pytest.mark.parametrize("retry", [False, True], ids=["automatic", "retry"])
@pytest.mark.parametrize("cancel", [False, True], ids=["admit", "cancel"])
async def test_diagnosis_waits_for_agent_capacity(diagnosis_comments, retry, cancel, monkeypatch):
    """真实占满并发额度，诊断仍可查看和取消，只有正式执行才对外显示进度。"""

    case = diagnosis_comments
    store = case.store
    case.repo.preflight.enabled = True
    case.config.runtime.max_concurrent_agents = 1
    run_id = seed_failed_diagnosis(case) if retry else case.result.run_id
    await case.publisher._sync_failure_comment(case.repo, case.result)
    case.remote.reset_mock()
    updates = case.remote.update_change_request_comment
    # 让另一条根运行持有唯一名额，保留执行器和数据库的真实排队逻辑。
    assert store.begin_agent_run(
        proposed_run_id="busy", root_run_id=None, parent_run_id=None, idempotency_key="busy",
        event_id=None, rule_name=None, agent_name="code-reviewer", resource_key="demo:busy",
        prompt="", max_attempts=1,
    )
    assert store.try_acquire_agent_run_capacity(
        "busy", global_limit=1, runtime_limit=1, agent_limit=None, acquire_global=True,
    )[0]

    mark_running = store.mark_agent_run_running

    def finish_preparation(agent_run_id):
        """检查准备阶段的最后一刻，防止仅取得名额就提前显示进度。"""

        assert store.get_run(agent_run_id)["status"] == "preparing"
        assert store.get_preflight_diagnosis(run_id)["status"] == "queued"
        updates.assert_not_awaited()
        return mark_running(agent_run_id)

    monkeypatch.setattr(store, "mark_agent_run_running", finish_preparation)

    async def model_run(**kwargs):
        """模型接手时，关联运行、诊断和原评论应已同步进入执行阶段。"""

        diagnosis = store.get_preflight_diagnosis(run_id)
        assert diagnosis["agent_run_id"] == kwargs["run_id"]
        assert store.get_run(kwargs["run_id"])["status"] == diagnosis["status"] == "running"
        assert "CI 失败诊断中" in updates.await_args.args[2]
        return AgentResult(run_id=kwargs["run_id"], root_run_id=kwargs["root_run_id"],
                           agent_name=kwargs["agent_name"], status="completed", final_message="诊断完成")

    model = AsyncMock(side_effect=model_run)
    monkeypatch.setattr("teamwork_review_agents.codex_model_runner.CodexModelRunner.run", model)
    if retry:
        manager = DiagnosisRetryManager()
        assert await manager.start(case.config, store, run_id, 1) == 2
        job = next(iter(manager._tasks))
    else:
        case.executor = AgentExecutor(case.config, store)
        job = asyncio.create_task(diagnose(case))

    try:
        async with asyncio.timeout(10):
            while True:
                diagnosis = store.get_preflight_diagnosis(run_id)
                agent = store.get_run(diagnosis["agent_run_id"]) if diagnosis and diagnosis["agent_run_id"] else None
                if agent and agent["queue_reason"] == "global_concurrency":
                    break
                assert not job.done(), diagnosis
                await asyncio.sleep(0.02)
            assert agent["status"] == diagnosis["status"] == "queued"
            updates.assert_not_awaited()
            # 取消排队诊断或释放占位运行，分别验证两条状态转换。
            assert store.request_cancel_run(diagnosis["agent_run_id"] if cancel else "busy")
            await job
    finally:
        if not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    final = store.get_preflight_diagnosis(run_id)
    assert final["status"] == ("cancelled" if cancel else "completed"), final
    assert store.get_preflight_run(run_id)["status"] == "failure"
    case.remote.create_change_request_comment.assert_not_awaited()
    assert model.await_count == (0 if cancel else 1)
    assert updates.await_count == (1 if cancel else 2)
    assert "CI 失败诊断中" not in updates.await_args.args[2]
    assert ("CI 失败诊断已取消" if cancel else "CI 失败诊断报告") in updates.await_args.args[2]


def test_retry_claim_is_atomic_and_rejects_stale_requests(diagnosis_case):
    """两页同时点击只启动一次；旧回调、旧请求不能覆盖或再启动新一轮。"""

    case = diagnosis_case
    run_id = seed_failed_diagnosis(case, "timed_out")

    def retry(attempt):
        """使用相互独立的数据库连接模拟两个客户端。"""

        return case.store.retry_preflight_diagnosis(run_id, "new-agent", expected_attempt=attempt, ci_attempt=1)

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(retry, 1) for _ in range(2)]
    assert sum(isinstance(request.exception(), ValueError) for request in requests) == 1
    assert [request.result() for request in requests if not request.exception()] == [2]
    case.store.link_preflight_diagnosis_run(run_id, "late")
    case.store.finish_preflight_diagnosis(run_id, status="completed", report="迟到的报告")
    case.store.set_preflight_diagnosis_comment_error(run_id, "旧评论错误", attempt=1)
    current = case.store.get_preflight_diagnosis(run_id)
    assert current["status"] == "queued" and current["agent_run_id"] is None
    assert current["comment_error"] is None and not current["report"]
    # 迟到的关联和启动回调不能替换当前运行或重复发布进度。
    case.store.link_preflight_diagnosis_run(run_id, "current", attempt=2)
    case.store.link_preflight_diagnosis_run(run_id, "wrong", attempt=2)
    assert not case.store.mark_preflight_diagnosis_running(run_id, "current", attempt=1)
    assert not case.store.mark_preflight_diagnosis_running(run_id, "wrong", attempt=2)
    assert case.store.mark_preflight_diagnosis_running(run_id, "current", attempt=2)
    assert not case.store.mark_preflight_diagnosis_running(run_id, "current", attempt=2)
    case.store.finish_preflight_diagnosis(run_id, attempt=2, status="cancelled")
    with pytest.raises(ValueError):
        retry(1)
    assert retry(2) == 3
    case.store.finish_preflight_diagnosis(run_id, attempt=3, status="completed", report="有效报告")
    with pytest.raises(ValueError):
        retry(3)
    history = case.store.get_preflight_run(run_id, include_history=True)["diagnosis_history"]
    assert [item["status"] for item in history] == ["cancelled", "timed_out"]
    assert not case.store.begin_preflight_diagnosis(run_id, "other")


def test_retry_api_uses_only_saved_evidence_and_current_agent(diagnosis_case, monkeypatch):
    """走真实 API 与运行状态机，只模拟模型响应，重试期间不重放事件和 CI。"""

    case = diagnosis_case
    run_id = seed_failed_diagnosis(case)
    before = case.store.get_preflight_run(run_id)
    # 即使事件快照已经前移，工具仍须读失败提交与当时的日志。
    changed = case.event.model_copy(update={"current": case.event.new.model_copy(update={"head_sha": "f" * 40})})
    with case.store.connect() as connection:
        connection.execute("UPDATE event_inbox SET payload=?", (changed.model_dump_json(),))
    app = create_app(case.config.config_path, start_scheduler=False)
    config = app.state.config_manager.config
    config.runtime.codex.model = "gpt-5.6-terra"
    config.repositories[0].preflight.enabled = True
    entered, release = threading.Event(), threading.Event()
    prepare = AsyncMock(side_effect=AssertionError("不能重建工作区"))
    monkeypatch.setattr("teamwork_review_agents.executor.prepare_agent_workspace", prepare)

    async def model(_self, **kwargs):
        """阻塞模型返回，验证接口异步受理与待更新保护。"""

        context = kwargs["context"]
        assert context.preflight_run_id == run_id and context.event.current_snapshot.head_sha == before["head_sha"]
        assert kwargs["agent_name"] == CI_DIAGNOSIS_AGENT
        assert kwargs["agent"].sandbox == "read-only" and kwargs["agent"].max_tool_rounds == 64
        lines = execute_ci_diagnosis_tool(config, context, "read_ci_log", {}, None)["lines"]
        assert lines[0]["text"] == case.result.output.strip()
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        return AgentResult(run_id=kwargs["run_id"], root_run_id=kwargs["root_run_id"],
                           agent_name=kwargs["agent_name"], status="completed", final_message="## 重新诊断报告")

    monkeypatch.setattr("teamwork_review_agents.codex_model_runner.CodexModelRunner.run", model)
    url = f"/api/preflight-runs/{run_id}"
    retry = f"{url}/diagnosis/retry"
    with TestClient(app) as client:
        assert client.post(retry, json={}).status_code == 422
        assert client.post(retry.replace(run_id, "missing"), json={"attempt": 1}).status_code == 404
        config.repositories[0].preflight.failure_diagnosis_enabled = False
        assert client.post(retry, json={"attempt": 1}).status_code == 409
        config.repositories[0].preflight.failure_diagnosis_enabled = True
        try:
            result = client.post(retry, json={"attempt": 1})
            assert result.status_code == 202 and result.json()["attempt"] == 2
            assert entered.wait(5), case.store.get_preflight_diagnosis(run_id)
            assert app.state.pending_operations() > 0
            assert client.post(retry, json={"attempt": 1}).status_code == 409
            check = client.get(f"/api/events/{case.event.id}").json()["preflight"]
            assert check["diagnosis_attempt"] == 2 and check["diagnosis_status"] == "running"
            assert check["diagnosis_finished_at"] == before["diagnosis"]["finished_at"]
            detail = client.get(url).json()
            assert detail["diagnosis_history"][0]["agent_run_id"] == "old-run"
            assert detail["diagnosis"]["agent_run_id"] != "old-run"
        finally:
            release.set()
        # 等待模型写入终态，再验证过期请求不能导致第二次执行。
        for _ in range(100):
            after = client.get(url).json()
            if after["diagnosis"]["status"] == "completed":
                break
            time.sleep(0.02)
        assert after["diagnosis"]["report"] == "## 重新诊断报告", after["diagnosis"]
        assert client.post(retry, json={"attempt": 2}).status_code == 409
        assert case.store.get_run(after["diagnosis"]["agent_run_id"])["workspace_status"] == "not-created"
        for field in ("status", "output", "attempts", "failed_step", "started_at", "finished_at", "linked_events", "steps"):
            assert after[field] == before[field]
    prepare.assert_not_called()


async def test_retry_missing_logs_keeps_previous_failure(diagnosis_case):
    """证据清空时拒绝重试，不能创建空白诊断或回退到重新执行 CI。"""

    case = diagnosis_case
    run_id = seed_failed_diagnosis(case)
    case.config.repositories[0].preflight.enabled = True
    with case.store.connect() as connection:
        connection.execute("UPDATE preflight_runs SET output=''")
    manager = DiagnosisRetryManager()
    with pytest.raises(ValueError, match="日志"):
        await manager.start(case.config, case.store, run_id, 1)
    assert not manager.has_active_operations()
    assert case.store.get_preflight_diagnosis(run_id)["agent_run_id"] == "old-run"


@pytest.mark.parametrize("scenario", ["active", "new-ci", "removed", "missing"])
async def test_manual_retry_updates_only_existing_current_comment(diagnosis_comments, monkeypatch, scenario):
    """仅同一活动评论允许更新，重试不得删除、创建或复活旧评论。"""

    case = diagnosis_comments
    case.repo.preflight.enabled = True
    run_id = seed_failed_diagnosis(case, "cancelled")
    if scenario != "missing":
        await case.publisher._sync_failure_comment(case.repo, case.result)
    if scenario == "new-ci":
        case.create_run("new-ci", "success")
    case.remote.reset_mock()
    case.remote.update_change_request_comment.return_value = scenario != "removed"
    monkeypatch.setattr(AgentExecutor, "execute", case.executor.execute)
    manager = DiagnosisRetryManager()
    assert await manager.start(case.config, case.store, run_id, 1) == 2
    await manager.close()
    assert case.store.get_preflight_diagnosis(run_id)["status"] == "completed"
    case.remote.create_change_request_comment.assert_not_called()
    case.remote.delete_change_request_comment.assert_not_called()
    if scenario in {"active", "removed"}:
        case.remote.update_change_request_comment.assert_awaited_once()
        assert "测试断言失败" in case.remote.update_change_request_comment.call_args.args[2]
        assert case.remote.update_change_request_comment.call_args.args[2].count(COPY_HEADING) == 1
    else:
        case.remote.update_change_request_comment.assert_not_called()


def test_excerpt_limits_long_lines_without_changing_full_log(diagnosis_case, monkeypatch):
    """同一行跨越多块并在凭据中间达到上限，后面的错误行号与完整日志保持一致。"""

    from teamwork_review_agents.ci_diagnosis_tools import failure_excerpt

    case = diagnosis_case
    run_id = case.result.run_id
    prefix = "ValueError: 开头 "
    monkeypatch.setattr("teamwork_review_agents.ci_diagnosis_tools._EXCERPT_LINE_CHARS", len(prefix) + 9)
    long_line = prefix + "sensitive-value" + "大" * 100_000
    for chunk in ["准备\n" + prefix + "sens", "itive-value", "大" * 50000, "大" * 50000 + "\n", "FAILED 用例一"]:
        case.store.append_preflight_log(run_id, stream="stdout", event_type="output", payload=chunk)
    excerpt = failure_excerpt(case.store, run_id, SecretRedactor(["sensitive-value"]))
    assert "sens" not in str(excerpt)
    assert any(item["line"] == 2 and item.get("truncated") for item in excerpt)
    assert {"line": 3, "text": "FAILED 用例一"} in excerpt
    page = execute_ci_diagnosis_tool(case.config, diagnosis_context(case), "read_ci_log", {"offset": 1}, None)
    assert page["lines"] == [{"line": 2, "text": long_line}, {"line": 3, "text": "FAILED 用例一"}]


@pytest.mark.parametrize("storage", ["chunks", "legacy", "mixed", "fallback"])
def test_excerpt_keeps_tail_line_numbers_and_redacts_both_cuts(diagnosis_case, monkeypatch, storage):
    """两个边界都落在凭据中，末段残行不与前段拼接，原始行号可用于完整日志检索。"""

    from teamwork_review_agents.ci_diagnosis_tools import failure_excerpt

    case = diagnosis_case
    store, run_id = case.store, case.result.run_id
    start = "准备\nValueError: first\n第二条消息 sensitive"
    middle = "-value\nFAILED middle\n" + "中间\x00\n" * 50 + "sensitive"
    finish = "-value\nFAILED tail\n" + "末尾😀\n" * 8 + "AssertionError: last"
    finish = finish.replace("FAILED tail", "FAILED tail" + "!" * (3 * len(start) - len(finish)))
    assert len(finish) == 3 * len(start)
    monkeypatch.setattr("teamwork_review_agents.ci_diagnosis_tools._EXCERPT_SCAN_CHARS", 4 * len(start))
    if storage == "fallback":
        store.finish_preflight_run(case.result.model_copy(update={"output": start + middle + finish}))
    else:
        for chunk in [start[:8], start[8:] + middle[:8], middle[8:], finish[:3], finish[3:-10], finish[-10:]]:
            store.append_preflight_log(run_id, stream="stdout", event_type="output", payload=chunk)
        # 系统日志不能改变字符预算、原始行号或计数。
        store.append_preflight_log(run_id, stream="system", event_type="message", payload="FAILED system\n" * 80)
        if storage != "chunks":
            with store.connect() as connection:
                connection.execute(
                    """UPDATE preflight_logs SET output_chars=NULL, output_newlines=NULL
                       WHERE run_id=? AND (?='legacy' OR id % 2=0)""", (run_id, storage),
                )

    excerpt = failure_excerpt(store, run_id, SecretRedactor(["sensitive-value"]))
    assert all(term not in str(excerpt) for term in ["sensitive", "-value", "FAILED middle", "FAILED system"])
    assert {"line": 2, "text": "ValueError: first"} in excerpt
    end_line = (start + middle).count("\n") + 1
    assert any(item["line"] == end_line + 1 and item["text"].startswith("FAILED tail") for item in excerpt)
    assert {"line": end_line + 10, "text": "AssertionError: last"} in excerpt
    notice, = [item for item in excerpt if item.get("truncated")]
    assert (notice["line"], notice["end_line"]) == (3, end_line)
    assert "read_ci_log" in notice["text"]
    page = execute_ci_diagnosis_tool(case.config, diagnosis_context(case), "read_ci_log", {"search": "FAILED middle"}, None)
    assert page["lines"] == [{"line": 4, "text": "FAILED middle"}]


@pytest.mark.parametrize("extra", [0, 1, 100])
def test_excerpt_scans_short_log_once_including_exact_budget(diagnosis_case, monkeypatch, extra):
    """刚好用完预算也要连续匹配跨块错误，不重复、不错报省略。"""

    from teamwork_review_agents.ci_diagnosis_tools import failure_excerpt

    case = diagnosis_case
    data = "准备\nValueError: 中文😀\n结束\n"
    monkeypatch.setattr("teamwork_review_agents.ci_diagnosis_tools._EXCERPT_SCAN_CHARS", len(data) + extra)
    for char in data:
        case.store.append_preflight_log(case.result.run_id, stream="stdout", event_type="output", payload=char)
    assert failure_excerpt(case.store, case.result.run_id, SecretRedactor([])) == [
        {"line": i, "text": text} for i, text in enumerate(data.splitlines(), 1)
    ]


def test_excerpt_splits_on_exact_line_boundary_without_cross_gap_context(diagnosis_case, monkeypatch):
    """首段没有异常，末尾的首行报错不能带上省略区另一侧的无关上下文。"""

    from teamwork_review_agents.ci_diagnosis_tools import failure_excerpt

    case = diagnosis_case
    start = "unrelated\n"
    end = "FAILED last\n" + "x" * 18
    assert len(end) == len(start) * 3
    monkeypatch.setattr("teamwork_review_agents.ci_diagnosis_tools._EXCERPT_SCAN_CHARS", len(start) * 4)
    for chunk in [start, "省略\n", "", end[:4], end[4:]]:
        case.store.append_preflight_log(case.result.run_id, stream="stdout", event_type="output", payload=chunk)
    excerpt = failure_excerpt(case.store, case.result.run_id, SecretRedactor([]))
    assert excerpt[0] == {"line": 3, "text": "FAILED last"}
    assert "unrelated" not in str(excerpt)
    assert (excerpt[-1]["line"], excerpt[-1]["end_line"]) == (2, 2)


def test_excerpt_prioritizes_final_failures_and_keeps_first_error(diagnosis_case, monkeypatch):
    """错误很多时末尾失败汇总优先，超长中间行不会改变行号。"""

    from teamwork_review_agents.ci_diagnosis_tools import failure_excerpt

    case = diagnosis_case
    first = "".join(f"FAILED {index:02}\n" for index in range(10))
    last = "".join(f"FAILED {index:02}\n" for index in range(10, 40))
    monkeypatch.setattr("teamwork_review_agents.ci_diagnosis_tools._EXCERPT_SCAN_CHARS", len(first) + len(last))
    for chunk in [first, "长" * 100_000, "\n", last]:
        case.store.append_preflight_log(case.result.run_id, stream="stdout", event_type="output", payload=chunk)
    excerpt = failure_excerpt(case.store, case.result.run_id, SecretRedactor([]))
    assert [item["line"] for item in excerpt if not item.get("truncated")] == [*range(1, 6), *range(27, 42)]
    assert excerpt[-2]["text"] == "FAILED 39"
