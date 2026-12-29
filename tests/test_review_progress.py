"""审核进度只使用临时仓库、模拟模型和替身评论，不访问真实平台。"""

import asyncio
import json
from functools import partial
from pathlib import Path

import httpx
import pytest

from teamwork_review_agents.codex_model_runner import CodexModelRunner
from teamwork_review_agents.config import ModelProviderConfig, ModelSelectionConfig
from teamwork_review_agents.environment import SecretRedactor
from teamwork_review_agents.model_provider_client import ExternalModelClient
from teamwork_review_agents.model_provider_credentials import ModelProviderCredentialStore
from teamwork_review_agents.model_provider_runtime import resolve_model_plan
from teamwork_review_agents.model_tools import ModelToolExecutor
from teamwork_review_agents.review_progress import ReviewProgress, review_progress_tool
from teamwork_review_agents.tool_results import ToolResultStore
from test_agent_acceleration import _reader, git, remote
from test_context_compaction import _is_summary, _response, _settings


@pytest.fixture
def reader(configured_app_factory, snapshot_factory, remote):
    """工作目录位于目标提交，实际差异必须从固定源对象取得。"""

    root, heads = remote
    return _reader(configured_app_factory(), snapshot_factory, root, heads[0], git(root, "rev-parse", "HEAD"))


@pytest.fixture
def store(tmp_path):
    """使用真实工具文件预算。"""

    return ToolResultStore(tmp_path, SecretRedactor(()))


@pytest.fixture
def progress(reader):
    """每次使用单独进度，不能沿用上一条 MR 的确认。"""

    state = ReviewProgress(reader.context, SecretRedactor(["私密口令"]), 4096)
    try:
        yield state
    finally:
        state.close()


async def test_file_budget_rejects_incomplete_diff(reader, progress, store):
    """预算不足时不保留半页，也不占用后续重试空间。"""

    root = reader.repository.workspace
    (root / "large.txt").write_text("x" * (2 * 1024 * 1024))
    git(root, "add", "large.txt")
    git(root, "commit", "-m", "超过管道容量的差异")
    reader.context.event.current_snapshot.head_sha = git(root, "rev-parse", "HEAD")
    store.stored_bytes = store.remaining_file_bytes - 1
    with pytest.raises(ValueError, match="剩余空间"):
        await asyncio.wait_for(progress.execute({"action": "next"}, reader, store), timeout=15)
    assert progress.file is None and store.remaining_file_bytes == 1


async def test_all_diff_pages_required(reader, progress, store):
    """工作目录未提交改动不进入差异，不能跳页，也不能仅凭到达末页发通过评论。"""

    (reader.repository.workspace / "feature").write_text("工作目录修改")
    complete = {"action": "complete", "standards_checked": True, "consistency_checked": True,
                "related_paths": "no_confirmed_defect"}
    with pytest.raises(ValueError):
        await progress.execute(complete, reader, store)
    page = await progress.execute({"action": "next"}, reader, store)
    assert "feature 7" in page["diff"] and "工作目录修改" not in page["diff"]
    assert page["last"]
    with pytest.raises(ValueError):
        progress.require_ready(final=False, managed=True)
    with pytest.raises(ValueError):
        await progress.execute({"action": "next", "reviewed_page": "错误标识"}, reader, store)
    assert progress.offset == 0
    done = await progress.execute({"action": "next", "reviewed_page": page["page_id"]}, reader, store)
    assert done["diff_complete"] and "no_confirmed_defect" in done["next"]
    for field in ("standards_checked", "consistency_checked"):
        with pytest.raises(ValueError):
            await progress.execute({**complete, field: False}, reader, store)
    # 没有确认缺陷可在原有完成调用中直接登记，不要求额外取证。
    await progress.execute(complete, reader, store)
    progress.require_ready(final=False, managed=True)
    with pytest.raises(ValueError):
        progress.require_ready(final=True, managed=True)
    progress.observe("publish_comment", {"comment_id": "1"})
    progress.require_ready(final=True, managed=True)


async def test_related_paths_required_before_publish_or_finish(reader, progress, store):
    """确认末页后遗漏复核结果时，保留页进度并拦截评论与直接结束。"""

    field = review_progress_tool()["parameters"]["properties"]["related_paths"]
    assert set(field["enum"]) == {"checked", "no_confirmed_defect"}
    page = await progress.execute({"action": "next"}, reader, store)
    assert page["last"]
    complete = {"action": "complete", "standards_checked": True, "consistency_checked": True}
    for extra in ({"reviewed_page": page["page_id"]}, {"related_paths": True}, {"related_paths": "pending"}):
        with pytest.raises(ValueError, match="related_paths"):
            await progress.execute({**complete, **extra}, reader, store)
        assert not progress.outcome and progress.pages == 1 and progress.offset == progress.size
        for final in (False, True):
            with pytest.raises(ValueError, match="related_paths"):
                progress.require_ready(final=final, managed=False)

    # 同轮补交只提交完成条件，不重读差异，也不要求列出检查清单。
    result = await progress.execute({**complete, "related_paths": "checked"}, reader, store)
    assert result["outcome"] == "complete" and result["pages"] == 1
    progress.require_ready(final=False, managed=True)


async def test_replay_and_long_lines_do_not_skip_bytes(progress, store, reader, monkeypatch):
    """跨读取块的凭据、超长行、UTF-8 和摘要后重读均不能引起缺口。"""

    raw = ("首行\n" + "文😀" * 1200 + "私密口令" + '\n"\\' * 2000 + "尾").encode()
    calls = []

    async def read(sink):
        """模拟任意字节边界，凭据跨块。"""

        calls.append(1)
        for i in range(0, len(raw), 4):
            sink.feed(raw[i:i + 4])

    monkeypatch.setattr(reader, "read_review_diff", read)
    page = await progress.execute({"action": "next"}, reader, store)
    pages = []
    while "page_id" in page:
        assert page["page_id"] not in progress.hint()
        again = await progress.execute({"action": "next"}, reader, store)
        assert again["diff"] == page["diff"]
        assert len(json.dumps(again, ensure_ascii=False).encode()) <= 4096
        pages.append(again["diff"])
        page = await progress.execute({"action": "next", "reviewed_page": again["page_id"]}, reader, store)
        with pytest.raises(ValueError):
            await progress.execute({"action": "next", "reviewed_page": again["page_id"]}, reader, store)
    assert page["diff_complete"] and len(pages) > 3 and calls == [1]
    assert "".join(pages) == raw.decode().replace("私密口令", "********")


async def test_archived_page_never_exposes_receipt_in_preview(reader, progress, store):
    """小窗口和切换 Provider 触发转存后，不能只读到开头就确认已审。"""

    page = await progress.execute({"action": "next"}, reader, store)
    output, ref = store.prepare(
        json.dumps(page), inline_bytes=0, available_bytes=4096, historical=True,
    )
    assert ref and page["page_id"] not in output
    assert json.loads(Path(ref["path"]).read_text(encoding="utf-8")) == page
    assert progress.offset == 0


async def test_gate_requires_matching_evidence_and_skip_is_final(reader, progress, store):
    """普通命令即使有真实摘录也不能充当平台阻断；关闭后拒绝旧版本评论。"""

    gate = {"action": "stop", "reason": "gate", "evidence": "必要审批不足", "quote": "REVIEW_REQUIRED"}
    progress.observe("execute_command", {"stdout": "REVIEW_REQUIRED"}, {"command": "git diff --stat"})
    with pytest.raises(ValueError):
        await progress.execute(gate, reader, store)
    progress.observe("execute_command", {"stdout": "REVIEW_REQUIRED"}, {"command": "gh pr view 7 --json reviewDecision"})
    with pytest.raises(ValueError):
        await progress.execute({**gate, "quote": "不存在"}, reader, store)
    assert (await progress.execute(gate, reader, store))["outcome"] == "gate"
    progress.observe("read_review_status", {"skip": True})
    progress.observe("read_review_status", {"draft": True})
    await progress.execute(gate, reader, store)
    with pytest.raises(ValueError):
        progress.require_ready(final=False, managed=True)


async def test_configuration_error_requires_explicit_configuration(reader, progress, store):
    """未指定文档和 Skill 的项目不能拿配置错误结束任务。"""

    progress.observe("execute_command", {"stderr": "SKILL.md missing", "exit_code": 1})
    args = {"action": "stop", "reason": "configuration", "evidence": "指定 Skill 无法读取", "quote": "SKILL.md missing"}
    with pytest.raises(ValueError):
        await progress.execute(args, reader, store)
    reader.context.review_has_requirements = True
    assert (await progress.execute(args, reader, store))["outcome"] == "configuration"


@pytest.mark.parametrize("ignore", [True, False])
async def test_early_stop_and_stale_version(reader, progress, store, ignore):
    """按本轮固定策略认定门禁，关闭和换版本时禁止发布。"""

    reader.context.ignore_review_remote_ci = ignore
    gate = {"action": "stop", "reason": "gate", "evidence": "平台检查失败"}
    progress.observe("read_review_status", {"ci": {"status": "failure"}, "target_sha": reader.context.review_target_sha})
    if ignore:
        with pytest.raises(ValueError):
            await progress.execute(gate, reader, store)
        progress.observe("read_review_status", {"draft": True})
    await progress.execute(gate, reader, store)
    progress.require_ready(final=False, managed=True)
    progress.observe("read_review_status", {"target_sha": reader.context.review_target_sha})
    with pytest.raises(ValueError):
        progress.require_ready(final=False, managed=True)
    progress.observe("read_review_status", {"target_sha": "0" * 40})
    with pytest.raises(ValueError):
        progress.require_ready(final=False, managed=True)
    progress.require_ready(final=True, managed=True)


async def test_optional_tests_cannot_end_review(reader, progress, store, monkeypatch):
    """测试失败不同于必要材料持续不可用，错误 Git 输出不参与确认。"""

    progress.observe("execute_command", {"exit_code": 1, "stdout": "2 tests failed"})
    args = {"action": "stop", "reason": "unavailable", "evidence": "未能完成审核", "quote": "2 tests failed"}
    for reason in ("unavailable", "gate", "configuration", "skip", "too_large"):
        with pytest.raises(ValueError):
            await progress.execute({**args, "reason": reason}, reader, store)

    async def failed(sink):
        """Git 只返回部分数据后失败。"""

        sink.feed(b"incomplete")
        raise ValueError("源对象不可用")

    monkeypatch.setattr(reader, "read_review_diff", failed)
    for _ in range(2):
        with pytest.raises(ValueError):
            await progress.execute(args, reader, store)
        with pytest.raises(ValueError, match="源对象不可用"):
            await progress.execute({"action": "next"}, reader, store)
        assert progress.file is None
    result = await progress.execute(args, reader, store)
    assert result["outcome"] == "unavailable" and result["remaining_bytes"] is None


@pytest.mark.parametrize("related_paths", ["checked", "no_confirmed_defect"])
async def test_model_must_resume_review_after_compaction(reader, monkeypatch, related_paths):
    """压缩后继续读页。缺陷复核允许补交，无缺陷直接完成，均只发布一次。"""

    config = reader.config
    config.runtime.context_compaction = _settings(tool_output_inline_bytes=4096, keep_recent_rounds=0)
    config.model_providers["test"] = ModelProviderConfig(
        display_name="测试", driver="openai_responses", base_url="https://model.example.test",
        default_model="test", context_window_tokens=32768,
    )
    config.runtime.default_model = ModelSelectionConfig(provider="test", model="test")
    ModelProviderCredentialStore(config.database.path.parent / "model-provider-credentials").replace("test", "test-key")
    agent = config.agents["code-reviewer"].model_copy(update={
        "sandbox": "danger-full-access", "managed_comment": True, "managed_comment_slot": "review",
        "prompt": None, "prompt_file": Path("general-review.md"), "max_tool_rounds": 24,
    })
    logs, published, summaries, requests = [], [], [], []
    source = "a" * 14000
    receipts = []
    reads = []
    comment = "同一缺陷影响两个入口，审核未通过" if related_paths == "checked" else "未发现阻塞问题，审核通过"
    corrections = []

    async def read(self, sink):
        """只有首轮读取固定差异，摘要后复用本次脱敏副本。"""

        reads.append(1)
        sink.feed(source.encode())

    async def publish(self, args):
        """记录实际外部写入次数。"""

        published.append(args["body"])
        return {"comment_id": "1"}

    async def log(stream, kind, payload):
        logs.append((kind, payload))

    async def handler(request):
        """模型依次尝试绕过进度、读页、确认、发布和完成。"""

        body = json.loads(request.content)
        if _is_summary(body):
            summaries.append(body)
            return _response("继续本轮审核，旧标识已丢失。")
        requests.append(body)
        i = len(requests)

        def tool(name="review_progress", **args):
            """按实际外部模型协议生成一次工具调用。"""

            return httpx.Response(200, json={"output": [{
                "type": "function_call", "call_id": f"call-{i}", "name": name, "arguments": json.dumps(args),
            }]})

        if i == 1:
            return tool("publish_comment", body="部分审核，未完成")
        if i == 2:
            return _response("已完成")
        if i == 3:
            return tool(action="next")
        if published:
            return _response("审核完成")
        if "登记结果 complete" in body["instructions"]:
            return tool("publish_comment", body=comment)
        if i == 5:
            # 模拟供应商要求本轮上下文压缩，压缩后仍须从已确认字节继续。
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded", "message": "上下文超限"}})
        last = body["input"][-1]
        if last.get("type") != "function_call_output":
            return tool(action="next")
        result = json.loads(last["output"])
        if result.get("diff_complete"):
            if related_paths == "checked":
                # 模拟漏填的新字段，先验证运行器确实拒绝旧格式。
                return tool(action="complete", standards_checked=True, consistency_checked=True)
            return tool(action="complete", standards_checked=True, consistency_checked=True, related_paths=related_paths)
        if "related_paths" in result.get("error", ""):
            corrections.append(i)
            return tool(action="complete", standards_checked=True, consistency_checked=True, related_paths=related_paths)
        if "page_id" in result:
            receipts.append(result["page"])
            return tool(action="next", reviewed_page=result["page_id"])
        return tool(action="next")

    monkeypatch.setattr(ModelToolExecutor, "read_review_diff", read)
    monkeypatch.setattr(ModelToolExecutor, "_publish_comment", publish)
    monkeypatch.setattr("teamwork_review_agents.codex_model_runner._instructions", lambda **kwargs: "审核")
    monkeypatch.setattr("teamwork_review_agents.codex_model_runner.ExternalModelClient",
                        partial(ExternalModelClient, transport=httpx.MockTransport(handler)))
    result = await CodexModelRunner(config, provider_id="test").run(
        run_id="r", root_run_id="r", parent_run_id=None, agent_name="code-reviewer", agent=agent,
        repository=reader.repository, context=reader.context, prompt="核对全部差异", process_environment={},
        redactor=SecretRedactor(()), model_plan=resolve_model_plan(config, agent).selections, log_callback=log,
    )
    assert result.status == "completed", result.error
    assert reads == [1] and summaries and receipts == [1, 2, 3, 4]
    assert any("压缩时的审核进度" in json.dumps(request["input"], ensure_ascii=False) for request in requests)
    assert any(kind == "review.continue" for kind, _ in logs)
    assert len(corrections) == (1 if related_paths == "checked" else 0)
    assert published == [comment]
