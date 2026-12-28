"""验证固定指令不变、完整回合压缩、预算及失败原子性。"""

from __future__ import annotations

import asyncio
import copy
import json
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from teamwork_review_agents.config import ContextCompactionConfig, ModelProviderConfig, ModelSelectionConfig
from teamwork_review_agents.context_compaction import (
    ConversationContext, ContextCompactionError, SUMMARY_PREFIX, SUMMARY_REQUEST,
    estimate_tokens, summary_payload,
)
from teamwork_review_agents.codex_model_client import CodexResponsesClient, CodexUpstreamError
from teamwork_review_agents.codex_model_runner import CodexModelRunner, _instructions
from teamwork_review_agents.environment import SecretRedactor
from teamwork_review_agents.model_provider_client import ExternalModelClient, ModelProviderRequestError
from teamwork_review_agents.model_provider_credentials import ModelProviderCredentialStore
from teamwork_review_agents.model_provider_runtime import resolve_model_plan
from teamwork_review_agents.model_tools import ModelToolExecutor, teamwork_function_tools
from teamwork_review_agents.tool_results import ToolResultError, ToolResultStore


def _settings(**overrides):
    """小窗口让测试只使用少量数据即可触发压缩。"""

    return ContextCompactionConfig(**{
        "reserved_output_tokens": 512,
        "summary_target_bytes": 512, "tool_output_inline_bytes": 65536,
        "trigger_ratio": 0.7, "target_ratio": 0.4, "keep_recent_rounds": 1,
        **overrides,
    })


def _turn(index, size=2000):
    """完整工具回合，保留可验证的身份和输出标记。"""

    return [
        {"type": "function_call", "call_id": f"call-{index}", "name": "execute_command", "arguments": json.dumps({"index": index})},
        {"type": "function_call_output", "call_id": f"call-{index}", "output": f"记录{index}:" + "x" * size},
    ]


def _context(settings=None):
    """固定原始任务与系统边界分别存储，摘要不得替换任何一个。"""

    return ConversationContext([{"role": "user", "content": "原始任务：保留 SHA 与禁止合并约束"}], settings or _settings())


async def test_compaction_preserves_fixed_instructions_and_complete_recent_round():
    """摘要内容只能进入 assistant 历史，系统、工具及原始任务逐字保持。"""

    context = _context(_settings(target_ratio=0.5))
    fields = {"instructions": "SYSTEM 原文\n权限限制\nSKILL 全文", "tools": [{"name": "原始工具"}], "text": {"format": {"type": "json_schema"}}}
    original_fields = copy.deepcopy(fields)
    original_fixed = copy.deepcopy(context.fixed_messages)
    for index in range(4):
        context.append_round(_turn(index, 1300))
    requests = []

    async def summarize(payload):
        requests.append(payload)
        assert payload["tools"] == original_fields["tools"] and payload["tool_choice"] == "none"
        assert "text" not in payload
        assert payload["instructions"] == original_fields["instructions"]
        assert payload["input"][:-1] == context.history()
        assert payload["input"][-1]["content"][0]["text"].startswith(SUMMARY_REQUEST)
        return "进展：已完成历史操作；SHA abc123；约束：禁止合并；待办：继续检查。"

    result = await context.ensure_budget(model="test", request_fields=fields, window=8192, summarize=summarize)
    assert result["after_estimated_tokens"] < result["before_estimated_tokens"]
    assert fields == original_fields
    assert context.history()[0] == original_fixed[0]
    assert context.history()[1]["role"] == "assistant"
    assert context.history()[1]["content"][0]["text"].startswith(SUMMARY_PREFIX)
    assert context.rounds == [_turn(3, 1300)]
    assert requests


@pytest.mark.parametrize("failure", ["empty", "large", "exception", "cancel", "nonshrinking"])
async def test_failed_compaction_never_replaces_history(failure):
    """空摘要、超预算、异常或取消都保留原始活跃历史。"""

    context = _context()
    context.append_round(_turn(0, 4000 if failure != "nonshrinking" else 1))
    before = copy.deepcopy(context.history())

    async def summarize(payload):
        if failure == "exception":
            raise RuntimeError("模拟上游失败")
        if failure == "cancel":
            raise asyncio.CancelledError()
        return "" if failure == "empty" else "x" * (10000 if failure == "large" else 512)

    expected = asyncio.CancelledError if failure == "cancel" else RuntimeError
    with pytest.raises(expected):
        await context.ensure_budget(model="test", request_fields={}, window=8192, summarize=summarize, force=True)
    assert context.history() == before
    assert context.compaction_count == 0


async def test_chinese_summary_above_2048_bytes_is_accepted_when_full_request_fits():
    """回归现场问题：800 汉字摘要不再因 2400 字节超过软目标而被拒绝。"""

    context = _context(ContextCompactionConfig())
    context.append_round(_turn(0, 125000))
    fixed = copy.deepcopy(context.fixed_messages)
    fields = {"instructions": "SYSTEM 原文；Skill 和权限原样保留", "tools": [{"name": "原始工具"}]}
    summary = "摘要" * 400

    async def summarize(payload):
        assert "软目标" in payload["input"][-1]["content"][0]["text"]
        assert "不得超过" not in payload["input"][-1]["content"][0]["text"]
        return summary

    result = await context.ensure_budget(model="test", request_fields=fields, window=131072, summarize=summarize)
    assert result["summary_bytes"] == 2400
    assert result["summary_target_bytes"] == 2048
    assert result["summary_above_target"] is True
    assert result["summary_requests"] >= 1 and result["summary_rewrites"] == 0
    assert result["after_estimated_tokens"] < result["before_estimated_tokens"]
    assert result["after_estimated_tokens"] <= result["input_budget"]
    assert context.summary == summary and context.fixed_messages == fixed


async def test_summary_above_soft_goal_keeps_complete_recent_round():
    """软目标和目标压缩比例都不应拒绝已经能装下的完整替代上下文。"""

    context = _context(_settings(target_ratio=0.5))
    for index in range(4):
        context.append_round(_turn(index, 1300))

    async def summarize(payload):
        return "摘要" * 400

    result = await context.ensure_budget(model="test", request_fields={}, window=8192, summarize=summarize)
    assert result["after_estimated_tokens"] > result["input_budget"] * 0.5
    assert result["summary_above_target"] is True
    assert context.rounds == [_turn(3, 1300)]


@pytest.mark.parametrize("recover", [True, False])
async def test_full_request_overflow_uses_bounded_rewrites(recover):
    """计算固定指令与 JSON 转义的整体开销，只有真实不合预算时才收短。"""

    context = _context()
    context.append_round(_turn(0, 5000))
    original = context.history()
    requests, diagnostics = [], []

    async def summarize(payload):
        requests.append(payload)
        assert estimate_tokens(payload) + 256 <= 32256
        return "已完成验证，尚未推送" if recover and len(requests) > 1 else "\\" * 7000

    async def report(value):
        diagnostics.append(value)

    kwargs = dict(model="test", request_fields={"instructions": "x" * 20000}, window=32768,
                  summarize=summarize, force=True, diagnostic_callback=report)
    if recover:
        result = await context.ensure_budget(**kwargs)
        assert result["summary_rewrites"] == 1 and result["summary_requests"] == 2
        assert result["after_estimated_tokens"] <= 32256
    else:
        with pytest.raises(ContextCompactionError) as caught:
            await context.ensure_budget(**kwargs)
        assert caught.value.error_code == "context_summary_context_overflow"
        assert caught.value.diagnostics["summary_bytes"] == 7000
        assert caught.value.diagnostics["summary_rewrites"] == 2
        assert caught.value.diagnostics["after_estimated_tokens"] > 32256
        assert context.history() == original
        assert len(requests) == 3
    assert all(payload["input"][:-1] == requests[0]["input"][:-1] for payload in requests)
    assert diagnostics[0]["reason"] == "context_summary_context_overflow"
    assert "进一步收短" in requests[1]["input"][-1]["content"][0]["text"]


@pytest.mark.parametrize("kind", ["large_round", "large_summary"])
async def test_oversized_fork_is_rejected_without_splitting_or_truncating(kind):
    """完整副本放不下时保留源历史，不再把消息或旧摘要切成 JSON 片段。"""

    context = _context()
    if kind == "large_round":
        context.append_round(_turn(0, 18000))
    else:
        context.summary = "旧摘要" * 2000
    original = context.history()

    async def summarize(payload):
        pytest.fail("不得向模型发送超限的 fork 请求")

    with pytest.raises(ContextCompactionError) as caught:
        await context.ensure_budget(model="smaller", request_fields={}, window=8192, summarize=summarize)
    assert caught.value.error_code == "context_summary_request_too_large"
    assert caught.value.diagnostics["summary_context_mode"] == "fork"
    assert caught.value.diagnostics["summary_requests"] == 0
    assert context.history() == original and context.compaction_count == 0


@pytest.mark.parametrize("limit", ["rewrites", "requests", "cancel"])
async def test_rewrite_limits_and_cancellation_preserve_active_history(limit):
    """收短同时受次数及总请求限制，取消或耗尽后不提交草稿。"""

    settings = _settings(**({"max_summary_rewrites": 0} if limit == "rewrites" else {"max_compaction_requests": 1} if limit == "requests" else {}))
    context = _context(settings)
    context.append_round(_turn(0, 1600))
    original = context.history()
    requests = []

    async def summarize(payload):
        requests.append(payload)
        if len(requests) > 1:
            raise asyncio.CancelledError()
        return "\\" * 2000

    with pytest.raises(asyncio.CancelledError if limit == "cancel" else ContextCompactionError) as caught:
        await context.ensure_budget(model="test", request_fields={"instructions": "x" * 3500}, window=8192, summarize=summarize, force=True)
    if limit == "requests":
        assert caught.value.error_code == "context_compaction_request_limit"
    assert len(requests) == (2 if limit == "cancel" else 1)
    assert context.history() == original


def test_legacy_summary_setting_is_a_soft_goal_and_serializes_new_name():
    """旧键仍可读取，大软目标不再让有效模型窗口配置被拒绝。"""

    settings = ContextCompactionConfig(max_summary_tokens=1000000)
    assert settings.summary_target_bytes == 1000000
    assert "max_summary_tokens" not in settings.model_dump()
    assert settings.model_dump()["summary_target_bytes"] == 1000000
    assert ContextCompactionConfig(max_summary_tokens=500, summary_target_bytes=1000).summary_target_bytes == 1000


async def test_safe_short_history_is_kept_when_summary_is_larger():
    """固定指令接近阈值但请求仍安全时，不因短历史摘要膨胀而终止。"""

    context = _context()
    context.append_round(_turn(0, 1))
    before = context.history()

    async def summarize(payload):
        return "x" * 400

    result = await context.ensure_budget(
        model="test", request_fields={"instructions": "x" * 5300},
        window=8192, summarize=summarize,
    )
    assert result is None and context.history() == before
    assert context.compaction_count == 0


async def test_summary_call_limit_and_fixed_content_failure():
    """不能为了压缩继续运行而删掉系统约束，也不能无限调用摘要模型。"""

    context = _context(_settings(max_compaction_requests=1))
    context.append_round(_turn(0, 4000))
    calls = []

    async def summarize(payload):
        calls.append(payload)
        return "x" * 12000

    with pytest.raises(ContextCompactionError, match="系统指令"):
        await context.ensure_budget(model="test", request_fields={"instructions": "x" * 10000}, window=8192, summarize=summarize)
    assert calls == []
    with pytest.raises(ContextCompactionError, match="本次上限"):
        await context.ensure_budget(model="test", request_fields={}, window=8192, summarize=summarize, force=True)
    assert len(calls) == 1
    assert len(context.rounds) == 1


def test_tool_pairing():
    """不拆散工具调用与结果的配对。"""

    context = _context()
    with pytest.raises(ContextCompactionError, match="配对"):
        context.append_round(_turn(0)[:1])
    context.append_round(_turn(0))
    assert context.rounds == [_turn(0)]


@pytest.mark.parametrize("overrides", [
    {"target_ratio": 0.8},
])
def test_invalid_compaction_budgets_rejected(overrides):
    """预算配置错误必须在保存时拒绝。"""

    with pytest.raises(ValidationError):
        _settings(**overrides)


async def test_builtin_prompts_fit_default_fixed_budget(configured_app_factory):
    """默认预算不能误拦截项目已有的长任务 Prompt。"""

    config = configured_app_factory()
    agent = config.agents["code-reviewer"]
    fields = {
        "instructions": _instructions(repository=config.repositories[0], agent=agent, personality=None, skill_files={}),
        "tools": teamwork_function_tools(allowed_sub_agents=agent.allowed_sub_agents, allow_publish_comment=True),
    }

    async def summarize(payload):
        pytest.fail("只有原始任务而没有历史时，不应生成摘要")

    root = Path(__file__).resolve().parents[1]
    for name in ("general-review.md", "依赖review&增量文档更新 入口.md", "依赖review.md", "增量文档更新.md"):
        prompt = (root / "prompts" / name).read_text(encoding="utf-8")
        context = ConversationContext([{"role": "user", "content": prompt}], ContextCompactionConfig())
        assert await context.ensure_budget(model="test", request_fields=fields, window=131072, summarize=summarize) is None
        assert context.history()[0]["content"] == prompt


@pytest.mark.parametrize("name", ["general-review.md", "依赖review&增量文档更新 入口.md", "依赖review.md", "增量文档更新.md"])
async def test_builtin_prompts_remain_complete_summary_reference(configured_app_factory, name):
    """已有长 Prompt 进入交接请求时也完整保留，不因增加参考资料而误拦截默认窗口。"""

    config = configured_app_factory()
    fields = {
        "instructions": _instructions(repository=config.repositories[0], agent=config.agents["code-reviewer"], personality=None, skill_files={}),
        "tools": teamwork_function_tools(allowed_sub_agents=config.agents["code-reviewer"].allowed_sub_agents, allow_publish_comment=True),
    }
    prompt = (Path(__file__).resolve().parents[1] / "prompts" / name).read_text(encoding="utf-8")
    fixed = [{"role": "user", "content": prompt}]
    context = ConversationContext(fixed, ContextCompactionConfig())
    context.append_round(_turn(0, 30000))

    async def summarize(payload):
        assert estimate_tokens(payload) + 256 <= 131072 - 4096
        assert payload["input"][:-1] == context.history()
        assert payload["instructions"] == fields["instructions"]
        assert payload["tools"] == fields["tools"]
        return "已读取本轮证据，原任务继续有效，尚未提交或推送。"

    result = await context.ensure_budget(model="test", request_fields=fields, window=131072, summarize=summarize, force=True)
    assert result["summary_reference_preserved"] is True
    assert context.fixed_messages == fixed


@pytest.fixture
def run_context(configured_app_factory, monkeypatch):
    """通过真实 HTTP 协议适配器验证运行器，禁止网络和真实工具执行。"""

    async def run(handler, *, settings=None, output_size=2400, fallback=False, window=None, windows=None, idle=None,
                  task_padding=0):
        config = configured_app_factory()
        config.runtime.context_compaction = settings or _settings()
        # 窗口归属 Provider，与压缩算法参数独立；默认测试使用小窗口。
        window = window or (8192 if settings is None or settings.reserved_output_tokens == 512 else 272000)
        for name in ("a", "b"):
            config.model_providers[name] = ModelProviderConfig(display_name=name, driver="openai_responses", base_url=f"https://{name}.example.test", default_model=f"gpt-{name}", context_window_tokens=(windows or {}).get(name, window))
        config.runtime.default_model = ModelSelectionConfig(provider="a", model="gpt-a")
        config.runtime.default_model_fallbacks = [ModelSelectionConfig(provider="b", model="gpt-b")] if fallback else []
        credentials = ModelProviderCredentialStore(config.database.path.parent / "model-provider-credentials")
        for name in ("a", "b"):
            credentials.replace(name, "test-secret")
        monkeypatch.setattr("teamwork_review_agents.codex_model_runner.ExternalModelClient", partial(ExternalModelClient, transport=httpx.MockTransport(handler)))
        monkeypatch.setattr("teamwork_review_agents.codex_model_runner._instructions", lambda **kwargs: "SYSTEM-ORIGINAL：权限约束\nSKILL-ORIGINAL：审核指令")
        tools = [{"type": "function", "name": "execute_command", "parameters": {"type": "object"}}]
        monkeypatch.setattr("teamwork_review_agents.codex_model_runner.teamwork_function_tools", lambda **kwargs: tools)
        calls, logs, snapshots = [], [], []

        async def execute(self, name, arguments, **kwargs):
            """可按调用编号模拟不同大小的结果，避免误触重复结果去重。"""

            calls.append(arguments["index"])
            size = output_size[arguments["index"]] if isinstance(output_size, list) else output_size
            return {"exit_code": 0, "stdout": "结果" + "x" * size}

        async def log(stream, event_type, payload):
            logs.append((event_type, payload))

        async def snapshot(value):
            snapshots.append(value)

        monkeypatch.setattr(ModelToolExecutor, "execute", execute)
        agent = config.agents["code-reviewer"].model_copy(update={"sandbox": "danger-full-access"})
        if idle is not None:
            agent = agent.model_copy(update={"idle_timeout_seconds": idle})
        result = await CodexModelRunner(config, provider_id="a").run(
            run_id="context-run", root_run_id="context-run", parent_run_id=None,
            agent_name="code-reviewer", agent=agent, repository=config.repositories[0], context=None,
            prompt="TASK-ORIGINAL：审核完成之前不得合并" + "p" * task_padding,
            process_environment={}, redactor=SecretRedactor(()),
            model_plan=resolve_model_plan(config, agent).selections, log_callback=log,
            model_snapshot_callback=snapshot,
        )
        return SimpleNamespace(result=result, calls=calls, logs=logs, snapshots=snapshots, tools=tools)

    return run


def _is_summary(payload):
    """通过副本末尾交接请求识别摘要，原系统指令仍与正常请求相同。"""

    last = payload["input"][-1]
    return last.get("role") == "user" and any(
        part.get("text", "").startswith(SUMMARY_REQUEST)
        for part in last.get("content", []) if isinstance(part, dict)
    )


def _response(text):
    """规范完成响应，并记录测试用的 Token 用量。"""

    return httpx.Response(200, json={"output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}], "usage": {"input_tokens": 2, "output_tokens": 1}})


def _tool(index):
    """请求一次可计数的模拟工具。"""

    return httpx.Response(200, json={"output": [_turn(index)[0]], "usage": {"input_tokens": 2, "output_tokens": 1}})


def _overflow():
    """模拟上游明确的上下文拒绝。"""

    return httpx.Response(400, json={"error": {"code": "context_length_exceeded", "type": "invalid_request_error", "message": "上下文超限"}})


async def test_runner_compacts_without_changing_system_or_replaying_tools(run_context):
    """多轮运行中系统、Skill、工具、原始任务不变，摘要不会冒充最终回答。"""

    normal, summaries = [], []

    async def handler(request):
        body = json.loads(request.content)
        if _is_summary(body):
            summaries.append(body)
            assert body["tools"] == normal[0]["tools"] and body["tool_choice"] == "none"
            assert body["instructions"] == normal[0]["instructions"]
            assert body["input"][0] == normal[0]["input"][0]
            assert any(item.get("type") == "function_call_output" for item in body["input"])
            assert body["input"][-1]["content"][0]["text"].startswith(SUMMARY_REQUEST)
            return _response("进展：已审核部分文件，操作及 SHA abc123 已记录；待办：继续验证。")
        normal.append(body)
        return _tool(len(normal) - 1) if len(normal) <= 4 else _response("任务完成")

    outcome = await run_context(handler)
    assert outcome.result.status == "completed"
    assert outcome.result.final_message == "任务完成"
    assert outcome.calls == [0, 1, 2, 3]
    assert summaries
    assert all(body["instructions"] == normal[0]["instructions"] and body["tools"] == outcome.tools for body in normal)
    assert all(body["input"][0] == normal[0]["input"][0] for body in normal)
    assert any(SUMMARY_PREFIX.splitlines()[0] in json.dumps(body, ensure_ascii=False) for body in normal[1:])
    assert outcome.result.usage["input_tokens"] == 2 * (len(normal) + len(summaries))
    assert outcome.snapshots[-1]["context_compactions"][-1]["fixed_content_preserved"] is True


async def test_summary_timeout_falls_back_with_original_history(run_context):
    """摘要静默时向备用模型发送相同历史，已完成工具保持一次执行。"""

    import asyncio

    normal, summaries = [], []

    async def handler(request):
        body = json.loads(request.content)
        if _is_summary(body):
            summaries.append(body)
            if body["model"] == "gpt-a":
                await asyncio.Event().wait()
            return _response("已完成首轮工具。后续完成验证并返回结果。")
        normal.append(body)
        if len(normal) == 1:
            return _tool(0)
        if len(normal) == 2:
            return _overflow()
        return _response("完成")

    outcome = await run_context(handler, output_size=30000, settings=ContextCompactionConfig(), fallback=True, idle=0.1)
    assert outcome.result.status == "completed"
    assert outcome.calls == [0]
    assert [body["model"] for body in summaries] == ["gpt-a", "gpt-b"]
    assert summaries[0]["input"] == summaries[1]["input"]
    assert any(kind == "model.request_timed_out" and payload["phase"] == "compaction" for kind, payload in outcome.logs)
    assert outcome.snapshots[-1]["context_compactions"][-1]["fixed_content_preserved"] is True


async def test_runner_accepts_long_summary_and_does_not_replay_tool(run_context):
    """真实运行器收到超软目标摘要后继续当前请求，系统和已执行工具不改变。"""

    normal = []

    async def handler(request):
        body = json.loads(request.content)
        if _is_summary(body):
            return _response("摘要" * 400)
        normal.append(body)
        return _tool(0) if len(normal) == 1 else _overflow() if len(normal) == 2 else _response("完成")

    outcome = await run_context(handler, output_size=30000, settings=ContextCompactionConfig())
    assert outcome.result.status == "completed" and outcome.calls == [0]
    assert len(normal) == 3
    assert normal[0]["instructions"] == normal[-1]["instructions"]
    assert normal[0]["input"][0] == normal[-1]["input"][0]
    compacted = next(payload for event, payload in outcome.logs if event == "context.compacted")
    assert compacted["summary_bytes"] == 2400 and compacted["summary_above_target"] is True
    assert compacted["summary_rewrites"] == 0


@pytest.mark.parametrize("again", [False, True])
async def test_context_error_retries_only_current_request_once(run_context, again):
    """超限后压缩一次；仍失败时禁止整轮重跑，已执行工具只执行一次。"""

    normal, summaries = [], []

    async def handler(request):
        body = json.loads(request.content)
        if _is_summary(body):
            summaries.append(body)
            return _response("已完成工具 call-0，剩余验证未完成。")
        normal.append(body)
        if len(normal) == 1:
            return _tool(0)
        return _overflow() if len(normal) == 2 or again else _response("完成")

    outcome = await run_context(handler)
    assert len(normal) == 3 and len(summaries) == 1
    assert outcome.calls == [0]
    assert len(json.dumps(normal[-1]["input"])) < len(json.dumps(normal[-2]["input"]))
    assert outcome.result.status == ("failed" if again else "completed")
    if again:
        assert outcome.result.error_code == "context_length_exceeded"
        assert outcome.result.retryable is False


@pytest.mark.parametrize("kind", ["tool", "empty", "incomplete", "cancel"])
async def test_summary_cannot_execute_tools_or_finish_task(run_context, kind):
    """摘要返回工具或无效内容时拒绝，取消时不重试或继续执行。"""

    normal = []

    async def handler(request):
        body = json.loads(request.content)
        if _is_summary(body):
            if kind == "tool":
                return _tool(999)
            if kind == "cancel":
                raise asyncio.CancelledError()
            if kind == "incomplete":
                return httpx.Response(200, json={"status": "incomplete", "output": [], "output_text": "半份摘要"})
            return _response("")
        normal.append(body)
        return _tool(len(normal) - 1)

    outcome = await run_context(handler)
    assert outcome.result.status == ("cancelled" if kind == "cancel" else "failed")
    assert 999 not in outcome.calls
    assert not outcome.result.final_message
    assert not any(event == "context.compacted" for event, payload in outcome.logs)
    if kind != "cancel":
        assert outcome.result.retryable is False
        assert outcome.result.usage["input_tokens"] >= 4
    if kind == "empty":
        assert outcome.result.error_code == "context_summary_empty"
        failure = next(payload for event, payload in outcome.logs if event == "context.compaction_failed")
        assert failure["summary_bytes"] == 0 and failure["input_budget"] == 7680
        assert failure["provider_id"] == "a" and failure["request_round"] > 1


@pytest.mark.parametrize("smaller_window", [8192, 6000])
async def test_switch_to_smaller_model_rechecks_budget_and_keeps_plain_summary(run_context, smaller_window):
    """小窗口能容纳 fork 才压缩；装不下明确停止，不拆片或重放工具。"""

    normal, summaries = [], []

    async def handler(request):
        body = json.loads(request.content)
        if _is_summary(body):
            summaries.append(body)
            return _response("已执行 call-0、call-1；待完成最终审核。")
        normal.append(body)
        if len(normal) <= 2:
            return _tool(len(normal) - 1)
        if len(normal) == 3:
            return httpx.Response(503, json={"error": {"code": "server_error"}})
        return _tool(2) if len(normal) == 4 else _response("完成")

    outcome = await run_context(handler, settings=_settings(), fallback=True, windows={"a": 32000, "b": smaller_window})
    if smaller_window == 6000:
        assert outcome.result.status == "failed"
        assert outcome.result.error_code == "context_summary_request_too_large"
        assert outcome.result.retryable is False
        assert outcome.calls == [0, 1] and not summaries
        assert all(body["model"] == "gpt-a" for body in normal)
        return
    assert outcome.result.status == "completed", outcome.result
    assert [body["model"] for body in normal] == ["gpt-a", "gpt-a", "gpt-a", "gpt-b", "gpt-a"]
    assert summaries and all(body["model"] == "gpt-b" for body in summaries)
    assert outcome.calls == [0, 1, 2]
    fallback_snapshots = [item for item in outcome.snapshots if item.get("provider_id") == "b"]
    assert fallback_snapshots and all(item["context_window_tokens"] == 8192 for item in fallback_snapshots)
    assert outcome.snapshots[-1]["context_window_tokens"] == 32000
    assert all(item["window_source"] == "provider:b" for item in outcome.snapshots[-1]["context_compactions"])
    assert SUMMARY_PREFIX.splitlines()[0] in json.dumps(normal[-1], ensure_ascii=False)


@pytest.mark.parametrize("overflow", [False, True])
async def test_provider_fallback_reuses_usage_then_recovers_if_rejected(run_context, overflow):
    """第五轮主服务失败，异名备用模型先参考实测值；明确超限才转存历史并进行交接。"""

    sizes = [3100, 22000, 15000, 220, 150, 210, 40500, 44800, 56400, 34500, 31700, 233805, 54300]
    groups = [range(1), range(1, 5), range(5, 9), range(9, 13)]
    measured = [16748, 17522, 27352, 60674]
    primary, backup, files = [], [], []

    async def handler(request):
        """验证同一批证据可完整补读，已转存的结果不再封装，工具调用不重放。"""

        body = json.loads(request.content)
        if request.url.host == "a.example.test":
            assert not _is_summary(body)
            index = len(primary)
            primary.append(body)
            if index in (4, 5):
                assert estimate_tokens(body) > 345904
                return httpx.Response(500, json={"error": {"code": "server_error"}})
            return httpx.Response(200, json={
                "output": [_turn(i)[0] for i in groups[index]], "usage": {"input_tokens": measured[index]},
            })
        backup.append(body)
        if len(backup) == 1:
            assert not _is_summary(body) and body["input"] == primary[-1]["input"]
            assert estimate_tokens(body) > 345904
            return _overflow() if overflow else _response("审核完成")
        assert estimate_tokens(body) + 256 <= 345904
        if not _is_summary(body):
            return _response("审核完成")
        source = primary[-1]["input"]
        restored = copy.deepcopy(body["input"][:-1])
        for item in restored:
            if item.get("type") != "function_call_output":
                continue
            result = json.loads(item["output"])
            if "output_file" not in result:
                continue
            path = Path(result["output_file"]["path"])
            files.append(path)
            index = int(item["call_id"].split("-")[1])
            assert "已重新执行" not in result["note"]
            assert json.loads(path.read_text(encoding="utf-8"))["stdout"] == "结果" + "x" * sizes[index]
            if index != 11:
                item["output"] = path.read_text(encoding="utf-8")
            else:
                # 预算紧张时已有引用的预览可以缩减，原路径、校验值及补读方式必须不变。
                old = next(entry for entry in source if entry.get("type") == "function_call_output"
                           and entry["call_id"] == item["call_id"])
                assert result == {k: v for k, v in json.loads(old["output"]).items() if not k.startswith("preview_")}
                item["output"] = old["output"]
        assert restored == source
        return _response("已完成取证，继续审核。")

    outcome = await run_context(handler, settings=ContextCompactionConfig(), output_size=sizes, task_padding=66000,
                                fallback=True, window=350000)
    assert outcome.result.status == "completed", outcome.result.error
    assert outcome.calls == list(range(13)) and len(primary) == 6 and primary[-1] == primary[-2]
    reused = [data for name, data in outcome.logs if name == "context.input_estimate_reused"]
    assert len(reused) == 1 and reused[0]["provider_id"] == "b"
    assert measured[-1] < reused[0]["estimated_input_tokens"] < 315000
    stored = [data for name, data in outcome.logs if name == "context.tool_output_stored"]
    if not overflow:
        assert len(backup) == 1 and [data["call_id"] for data in stored] == ["call-11"]
        assert not any(name == "context.compacted" for name, _ in outcome.logs)
        return
    assert [_is_summary(item) for item in backup] == [False, True, False]
    assert len(files) == 2 and all(not path.exists() for path in files)
    assert [data["call_id"] for data in stored] == ["call-11", "call-8"]
    assert stored[-1]["reason"] == "context_budget" and stored[-1]["provider_id"] == "b"
    detail = next(data for name, data in outcome.logs if name == "context.compacted")
    assert detail["estimator"] == "utf8_bytes_conservative" and detail["summary_requests"] == 1
    assert detail["before_estimated_tokens"] + detail["summary_prompt_headroom"] <= 345904


async def test_archive_uses_escaped_size_and_leaves_existing_files_alone(tmp_path):
    """需要转存多项时优先旧结果，保留较新的证据和已有文件引用。"""

    context = _context()
    store = ToolResultStore(tmp_path, SecretRedactor(()), diagnosis=True)
    for index in range(4):
        turn = _turn(index)
        # 相同长度的转义正文按进入请求后的大小计算，已有引用即使很大也不能嵌套。
        data = {"output_file": {"path": "x" * 30000}} if index == 0 else {"stdout": str(index) + "\n" * 6000}
        turn[1]["output"] = json.dumps(data)
        context.append_round(turn)
    original = context.history()
    archived = []

    async def archive(call_id, text):
        """只读诊断也必须能通过专用工具补读。"""

        archived.append(call_id)
        value, _ = store.prepare(text, inline_bytes=0, available_bytes=4096, historical=True)
        assert "read_ci_tool_result" in json.loads(value)["read_hint"]
        return value

    # 转存一项后仍超限，转存两项后普通请求和交接请求都有余量。
    async def summarize(payload):
        """检查交接请求中的顺序、未转存的内容以及完整预算。"""

        assert payload["input"][:3] == original[:3] and payload["input"][-3:-1] == original[-2:]
        assert estimate_tokens(payload) + 256 <= 68000 - 512
        return "已有文件可补读"

    detail = await context.ensure_budget(model="m", request_fields={}, window=68000,
                                         summarize=summarize, archive_output=archive)
    assert archived == ["call-1", "call-2"] and detail["summary_requests"] == 1


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("mode", ["shorten", "remove", "cancel"])
async def test_reference_previews_fit_fork_without_losing_evidence(tmp_path, existing, mode):
    """模拟差 73 字节和只够放引用的窗口，保留文件内容、校验值、补读入口和失败原子性。"""

    context = _context(_settings(keep_recent_rounds=0))
    store = ToolResultStore(tmp_path, SecretRedactor(()))
    text = json.dumps({"stdout": '测"试\n' * 3000, "exit_code": 0}, ensure_ascii=False)
    output, ref = store.prepare(text, inline_bytes=0, available_bytes=4096, historical=True)
    full = json.loads(output)
    metadata = {k: v for k, v in full.items() if not k.startswith("preview_")}
    turn = _turn(0)
    turn[-1]["output"] = output if existing else text
    context.append_round(turn)
    original = context.history()
    sample = copy.deepcopy(original)
    sample[-1]["output"] = output if mode == "shorten" else json.dumps(metadata, ensure_ascii=False)
    size = estimate_tokens(summary_payload("m", sample, {}, 512, shortening=True)) + 256
    window = size + 512 - (73 if mode == "shorten" else 0)

    async def archive(call_id, body):
        """新转存文件也应支持二次缩减预览。"""

        assert not existing and call_id == "call-0" and body == text
        return output

    async def summarize(payload):
        """交接只看到能装下的预览，原始证据仍可逐字读取。"""

        assert context.history() == original
        result = json.loads(payload["input"][-2]["output"])
        assert {k: v for k, v in result.items() if not k.startswith("preview_")} == metadata
        assert Path(ref["path"]).read_text(encoding="utf-8") == text
        if mode == "shorten":
            assert full["preview_head"].startswith(result["preview_head"])
            assert full["preview_tail"].endswith(result["preview_tail"])
            assert 0 < len(result["preview_head"].encode()) <= 128
        else:
            assert result == metadata
        if mode == "cancel":
            raise asyncio.CancelledError
        return "已保留文件引用。"

    options = dict(model="m", window=window, request_fields={}, summarize=summarize, archive_output=archive,
                   force=True)
    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await context.ensure_budget(**options)
        assert context.history() == original
    else:
        detail = await context.ensure_budget(**options)
        assert detail["summary_request_estimated_tokens"] <= window - 512


async def test_foreign_reasoning_filtered_before_budget_and_after_compaction():
    """隔离发生在估算之前。交接保留的近期回合在切回后仍归属原 Provider。"""

    context = _context()
    options = dict(model="same", window=16000, request_fields={})
    await context.ensure_budget(provider_id="a", summarize=None, **options)
    private = {"type": "reasoning", "id": "rs_original", "encrypted_content": "x" * 20000}
    context.append_round(_turn(0))
    context.append_round([private, *_turn(1, 300)])

    async def summarize(payload):
        """备用服务只能接收可移植的消息，超大推理项不触发转存或拒绝。"""

        assert payload["input"][:-1] == [*context.fixed_messages, *_turn(0), *_turn(1, 300)]
        return "旧回合已完成"

    result = await context.ensure_budget(provider_id="b", summarize=summarize, force=True, **options)
    assert result["retained_rounds"] == 1 and private not in context.history()
    context.append_round([{"type": "reasoning", "id": "rs_b"}, *_turn(2, 200)])
    await context.ensure_budget(provider_id="a", model="same", window=80000, request_fields={}, summarize=None)
    assert [i for i in context.history() if i.get("type") == "reasoning"] == [private]
    assert context.history()[-4:] == [*_turn(1, 300), *_turn(2, 200)]


@pytest.mark.parametrize("mode", ["no_summary", "cancel", "empty", "storage", "too_large"])
async def test_archived_history_commits_only_after_budget_validation(mode, tmp_path):
    """同名模型的首请求可借用实测值。后续缺少用量则保守转存，失败时保留历史。"""

    context = _context()
    store = ToolResultStore(tmp_path, SecretRedactor(()))
    options = dict(model="same", request_fields={}, window=20000)
    await context.ensure_budget(**options, provider_id="a", summarize=None)
    turn = _turn(0)
    turn[1]["output"] = json.dumps({"stdout": "中" * 8000}, ensure_ascii=False)
    context.append_round(turn)
    if mode != "no_summary":
        # 不能转存的消息将触发摘要，或让请求在转存之后依然超限。
        context.append_round([{"role": "assistant", "content": "a" * (21000 if mode == "too_large" else 13000)}])
    original = context.history()
    context.observe_input(original, {"input_tokens": 4000})
    archived = []

    async def archive(call_id, text):
        """只允许转存这一个完整的结果。"""

        archived.append(call_id)
        if mode == "storage":
            raise ToolResultError("存储失败")
        return store.prepare(text, inline_bytes=0, available_bytes=4096, historical=True)[0]

    async def summarize(payload):
        """生成摘要时原历史仍完整可用。"""

        assert context.history() == original and mode in {"cancel", "empty"}
        assert estimate_tokens(payload) + 256 <= 19488
        if mode == "cancel":
            raise asyncio.CancelledError
        return ""

    options.update(provider_id="b", archive_output=archive, summarize=summarize)
    assert await context.ensure_budget(**options) is None
    assert context.inherited_estimate is not None and not archived and context.history() == original
    context.observe_input(original, None)
    if mode == "no_summary":
        assert await context.ensure_budget(**options) is None
        reference = json.loads(context.history()[-1]["output"])["output_file"]
        assert Path(reference["path"]).read_text(encoding="utf-8") == turn[1]["output"]
    else:
        error = {"cancel": asyncio.CancelledError, "storage": ToolResultError}.get(mode, ContextCompactionError)
        with pytest.raises(error) as caught:
            await context.ensure_budget(**options)
        if mode == "too_large":
            assert caught.value.error_code == "context_summary_request_too_large"
        assert context.history() == original
    assert archived == ["call-0"] and context.compaction_count == 0


async def test_accumulated_history_leaves_room_for_full_fork_and_result_files(run_context):
    """后续工具输出预算计入已有历史，保存完整文件后仍可发送原结构交接请求。"""

    normal, summaries, paths = [], [], []

    async def handler(request):
        body = json.loads(request.content)
        if _is_summary(body):
            summaries.append(body)
            assert estimate_tokens(body) + 256 <= 16000 - 512
            assert body["instructions"] == normal[0]["instructions"]
            outputs = [json.loads(item["output"]) for item in body["input"] if item.get("type") == "function_call_output"]
            assert outputs[0]["stdout"] == "结果" + "x" * 10000
            reference = next(output["output_file"] for output in outputs if "output_file" in output)
            path = Path(reference["path"])
            paths.append(path)
            assert json.loads(path.read_text(encoding="utf-8"))["stdout"] == "结果" + "x" * 10000
            return _response(f"已执行两次工具，第二次完整结果尚待补读：{path}")
        normal.append(body)
        return _tool(len(normal) - 1) if len(normal) <= 2 else _overflow() if len(normal) == 3 else _response("完成")

    outcome = await run_context(handler, settings=_settings(trigger_ratio=0.90), output_size=10000, window=16000)
    assert outcome.result.status == "completed", outcome.result
    assert outcome.calls == [0, 1] and len(summaries) == 1
    assert paths and all(not path.exists() for path in paths)
    assert any(event == "context.tool_output_stored" for event, _ in outcome.logs)


@pytest.mark.parametrize("limit", [1, 2])
async def test_summary_500_retry_obeys_request_limit(run_context, limit):
    """普通摘要的 500 可原样重发，配置限制为一次时直接转交备用。"""

    normal, summaries = [], []

    async def handler(request):
        """第一次交接失败，下一次成功。"""

        body = json.loads(request.content)
        if _is_summary(body):
            summaries.append(body)
            if len(summaries) == 1:
                return httpx.Response(500, json={"error": {"code": "server_error"}})
            return _response("交接完成")
        normal.append(body)
        return _tool(len(normal)) if len(normal) <= 2 else _response("完成")

    outcome = await run_context(handler, fallback=True, settings=_settings(max_compaction_requests=limit))
    assert outcome.result.status == "completed" and outcome.calls == [1, 2]
    assert [body["model"] for body in summaries] == ["gpt-a", "gpt-b" if limit == 1 else "gpt-a"]
    assert summaries[0]["input"] == summaries[1]["input"]


@pytest.mark.parametrize("quota", [True, False])
async def test_summary_provider_failure_uses_fallback_without_replaying_tools(run_context, quota):
    """摘要请求同样遵守额度跳过；临时错误在下一轮仍恢复主模型。"""

    normal, summaries = [], []

    async def handler(request):
        body = json.loads(request.content)
        if _is_summary(body):
            summaries.append(body)
            if body["model"] == "gpt-a":
                return httpx.Response(429 if quota else 503, json={"error": {
                    "code": "insufficient_quota" if quota else "server_error",
                }})
            return _response("已执行 call-0 和 call-1，尚未完成最终验证。")
        normal.append(body)
        return _tool(len(normal) - 1) if len(normal) <= 3 else _response("完成")

    outcome = await run_context(handler, fallback=True)
    assert outcome.result.status == "completed"
    assert outcome.calls == [0, 1, 2]
    assert [body["model"] for body in normal] == ["gpt-a", "gpt-a", "gpt-b", "gpt-b" if quota else "gpt-a"]
    assert [body["model"] for body in summaries][:2] == ["gpt-a", "gpt-b"]
    assert outcome.snapshots[-1]["quota_exhausted_models"] == ([{"provider_id": "a", "model": "gpt-a"}] if quota else [])
    failures = [payload for event, payload in outcome.logs if event == "model.attempt_failed"]
    assert failures[0]["phase"] == "compaction"


@pytest.mark.parametrize("window,output_size", [(131072, 70000), (8192, 30000)])
async def test_large_tool_output_keeps_complete_readable_file(run_context, window, output_size):
    """模型在运行时能补读完整结果，结束后临时文件清理，原始日志仍完整。"""

    normal, paths = [], []

    async def handler(request):
        body = json.loads(request.content)
        assert not _is_summary(body)
        normal.append(body)
        if len(normal) == 2:
            output = next(item["output"] for item in body["input"] if item.get("type") == "function_call_output")
            result = json.loads(output)
            path = Path(result["output_file"]["path"])
            paths.append(path)
            assert json.loads(path.read_text(encoding="utf-8")) == {"exit_code": 0, "stdout": "结果" + "x" * output_size}
            assert "execute_command" in result["read_hint"]
            assert result["exit_code"] == 0
        return _tool(0) if len(normal) == 1 else _response("完成")

    outcome = await run_context(handler, output_size=output_size, settings=_settings(), window=window)
    assert outcome.result.status == "completed" and outcome.calls == [0]
    assert paths and not paths[0].exists()
    assert any(event == "context.tool_output_stored" for event, _ in outcome.logs)
    assert any("x" * output_size in json.dumps(payload) for event, payload in outcome.logs if event == "item.completed")


@pytest.mark.parametrize("output_size", [5628, 30000])
async def test_normal_tool_output_reaches_model_in_full_with_legacy_config(run_context, output_size):
    """截图中的普通输出不再被旧配置的 4096 字节预算截短。"""

    normal = []

    async def handler(request):
        body = json.loads(request.content)
        assert not _is_summary(body)
        normal.append(body)
        return _tool(0) if len(normal) == 1 else _response("完成")

    outcome = await run_context(handler, output_size=output_size, settings=ContextCompactionConfig(tool_output_tokens=4096))
    assert outcome.result.status == "completed"
    output = next(item["output"] for item in normal[-1]["input"] if item.get("type") == "function_call_output")
    assert json.loads(output) == {"exit_code": 0, "stdout": "结果" + "x" * output_size}
    assert not any(event.startswith("context.") for event, _ in outcome.logs)


async def test_multiple_large_outputs_share_round_budget(run_context):
    """同回合多个工具都留下可读引用，不让第一个结果占满小窗口。"""

    normal, paths = [], []

    async def handler(request):
        body = json.loads(request.content)
        if _is_summary(body):
            return _response("工具都已完成，文件证据已经检查。")
        normal.append(body)
        if len(normal) == 1:
            return httpx.Response(200, json={"output": [_turn(0)[0], _turn(1)[0]]})
        outputs = [json.loads(item["output"]) for item in body["input"] if item.get("type") == "function_call_output"]
        assert len(outputs) == 2
        for output in outputs:
            path = Path(output["output_file"]["path"])
            paths.append(path)
            assert len(json.loads(path.read_text(encoding="utf-8"))["stdout"]) == 30002
        return _response("完成")

    outcome = await run_context(handler, output_size=30000, settings=_settings(trigger_ratio=0.95))
    assert outcome.result.status == "completed" and outcome.calls == [0, 1], outcome.result
    assert len(paths) == 2 and all(not path.exists() for path in paths)


async def test_tool_storage_failure_stops_run_without_replay(run_context, monkeypatch):
    """工具执行后保存失败是不可自动重试错误，不发第二个模型请求或重跑命令。"""

    normal = []

    async def handler(request):
        normal.append(json.loads(request.content))
        return _tool(0)

    def failed(self, *args, **kwargs):
        """模拟已执行工具后磁盘写入失败。"""
        raise ToolResultError("模拟磁盘已满")

    monkeypatch.setattr(ToolResultStore, "prepare", failed)
    outcome = await run_context(handler)
    assert outcome.result.status == "failed" and outcome.result.retryable is False
    assert outcome.result.error_code == "tool_output_storage_failed"
    assert outcome.calls == [0] and len(normal) == 1
    assert any(event == "run.tool_output_failed" for event, _ in outcome.logs)


async def test_cancelled_run_cleans_tool_result_files(run_context):
    """取消不会遗留临时证据文件，也不会重新执行工具。"""

    paths, normal = [], []

    async def handler(request):
        body = json.loads(request.content)
        normal.append(body)
        if len(normal) == 1:
            return _tool(0)
        output = next(item["output"] for item in body["input"] if item.get("type") == "function_call_output")
        paths.append(Path(json.loads(output)["output_file"]["path"]))
        assert paths[0].exists()
        raise asyncio.CancelledError

    outcome = await run_context(handler, output_size=70000, settings=ContextCompactionConfig())
    assert outcome.result.status == "cancelled" and outcome.calls == [0]
    assert paths and not paths[0].exists()


async def test_disabled_compaction_still_stops_deterministic_context_error(run_context):
    """关闭压缩不修改历史，但不能将确定性超限变成整轮 Agent 重试。"""

    calls = []

    async def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        return _tool(0) if len(calls) == 1 else _overflow()

    outcome = await run_context(handler, settings=_settings(enabled=False), output_size=30000)
    assert outcome.result.error_code == "context_length_exceeded"
    assert outcome.result.retryable is False
    assert outcome.calls == [0] and len(calls) == 2
    assert "output_file" in json.dumps(calls[-1])


@pytest.mark.parametrize("driver", ["openai_chat_completions", "anthropic_messages", "gemini_generate_content"])
@pytest.mark.parametrize("complete", [False, True])
async def test_summary_protocol_adapters_disable_tools_and_preserve_stop_state(driver, complete):
    """各协议保留 system、角色和工具配对，禁用新工具调用，并保留摘要结束状态。"""

    tool = {"type": "function", "name": "execute_command", "parameters": {"type": "object"}}
    history = [{"role": "user", "content": "原始任务"}, *_turn(0, 10)]

    async def handler(request):
        body = json.loads(request.content)
        assert body.get("tools") and "response_format" not in body
        if driver == "openai_chat_completions":
            assert body["messages"][0] == {"role": "system", "content": "SYSTEM"}
            assert body["messages"][-1]["content"].startswith(SUMMARY_REQUEST)
            assert body["messages"][2]["tool_calls"][0]["id"] == "call-0"
            assert body["messages"][3]["tool_call_id"] == "call-0"
            assert body["tool_choice"] == "none"
            document = {"choices": [{"message": {"content": "摘要"}, "finish_reason": "stop" if complete else "length"}]}
        elif driver == "anthropic_messages":
            assert body["system"] == "SYSTEM"
            assert body["messages"][-1]["content"][-1]["text"].startswith(SUMMARY_REQUEST)
            assert body["messages"][1]["content"][0]["id"] == "call-0"
            assert body["messages"][2]["content"][0]["tool_use_id"] == "call-0"
            assert body["tool_choice"] == {"type": "none"}
            document = {"content": [{"type": "text", "text": "摘要"}], "stop_reason": "end_turn" if complete else "max_tokens"}
        else:
            assert body["systemInstruction"]["parts"][0]["text"] == "SYSTEM"
            assert body["contents"][-1]["parts"][-1]["text"].startswith(SUMMARY_REQUEST)
            assert body["contents"][1]["parts"][0]["functionCall"]["name"] == "execute_command"
            assert body["contents"][2]["parts"][0]["functionResponse"]["name"] == "execute_command"
            assert body["toolConfig"] == {"functionCallingConfig": {"mode": "NONE"}}
            document = {"candidates": [{"content": {"parts": [{"text": "摘要"}]}, "finishReason": "STOP" if complete else "MAX_TOKENS"}]}
        return httpx.Response(200, json=document)

    provider = ModelProviderConfig(display_name="test", driver=driver, base_url="https://test.example.test", default_model="test")
    client = ExternalModelClient(provider, "key", timeout_seconds=10, idle_timeout_seconds=10, transport=httpx.MockTransport(handler))
    response = await client.create_response(summary_payload("test", history, {
        "instructions": "SYSTEM", "tools": [tool], "text": {"format": {"type": "json_object"}},
    }, 512))
    assert response["status"] == ("completed" if complete else "incomplete")


@pytest.mark.parametrize("mode", ["external", "external_json", "codex_http", "codex_sse", "codex_json"])
async def test_clients_preserve_context_length_error(mode, monkeypatch, mock_codex_client_version):
    """各错误入口统一识别明确超限，不依赖格式化中文文本反向解析。"""

    class OAuth:
        """测试不读取宿主 OAuth。"""

        async def credentials(self):
            return object()

    monkeypatch.setattr("teamwork_review_agents.codex_model_client._codex_headers", lambda *args, **kwargs: {})
    error = {"error": {"code": "context_length_exceeded", "type": "invalid_request_error"}}

    async def handler(request):
        if mode in {"external", "codex_http"}:
            return httpx.Response(400, json=error)
        if mode in {"codex_json", "external_json"}:
            return httpx.Response(200, json=error)
        event = {"type": "response.failed", "response": error}
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=f"data: {json.dumps(event)}\n\n")

    transport = httpx.MockTransport(handler)
    if mode.startswith("external"):
        client = ExternalModelClient(ModelProviderConfig(display_name="a", driver="openai_responses", base_url="https://a.example.test", default_model="gpt-a"), "key", timeout_seconds=10, idle_timeout_seconds=10, transport=transport)
    else:
        client = CodexResponsesClient(oauth=OAuth(), codex_binary="test-codex", transport=transport)
    with pytest.raises((CodexUpstreamError, ModelProviderRequestError)) as raised:
        await client.create_response({"model": "gpt-a"})
    assert raised.value.context_length_exceeded is True
    assert raised.value.quota_exhausted is False


async def test_measured_prefix_saves_compaction_and_resets_after_summary():
    """历史超过字节阈值但实际仍有余量时不归纳，后续新增内容触发时完整交接。"""

    context = _context()
    summaries = []

    async def summarize(payload):
        """整段原始历史都应包含在摘要请求中。"""

        summaries.append(payload)
        return "保留原始证据"

    options = dict(model="m", provider_id="a", request_fields={}, window=20000, summarize=summarize)
    assert await context.ensure_budget(**options) is None
    context.append_round(_turn(1, 12000))
    history = context.history()
    context.observe_input(history, {"input_tokens": 3100})
    context.append_round(_turn(2, 4000))
    payload = {"input": context.history()}
    assert estimate_tokens(payload) > 14000
    assert 7000 < context.request_cost(payload) < 9000
    assert await context.ensure_budget(**options) is None
    assert not summaries
    context.append_round(_turn(3, 6900))
    before = context.history()
    detail = await context.ensure_budget(**options)
    assert detail["estimator"] == "measured_input_prefix"
    assert summaries[0]["input"][:-1] == before
    assert context.request_cost(payload) == estimate_tokens(payload)


@pytest.mark.parametrize("invalid", [None, {}, {"input_tokens": True}, {"input_tokens": 1}, {"input_tokens": -1}, {"input_tokens": 40000}])
async def test_usage_calibration_isolated_and_conservative(invalid):
    """异常用量或前缀变更不抵扣，跨服务的首次估算不会变成实测样本。"""

    context = _context()
    options = dict(model="m", request_fields={}, window=24000, summarize=None)
    await context.ensure_budget(provider_id="a", **options)
    context.append_round(_turn(1, 8000))
    history = context.history()
    payload = {"input": history}
    context.observe_input(history, {"input_tokens": 2200})
    assert context.request_cost(payload) < estimate_tokens(payload)
    changed = {"input": _turn(2, 8000)}
    assert context.request_cost(changed) == estimate_tokens(changed)
    context.observe_input(history, invalid)
    assert context.request_cost(payload) == estimate_tokens(payload)
    await context.ensure_budget(provider_id="b", **options)
    assert context.inherited_estimate is None
    context.observe_input(history, {"input_tokens": 2200})
    await context.ensure_budget(provider_id="a", **options)
    assert context.inherited_estimate is not None
    assert context.request_cost(payload) == estimate_tokens(payload)


@pytest.mark.parametrize("provider,model", [("b", "m1"), ("a", "m2"), ("b", "m2")])
async def test_switched_input_uses_only_the_last_real_sample(provider, model):
    """同名或异名模型第一次共用历史，后续校准只认当前模型实测值，不能连续转借。"""

    context = _context()
    options = dict(request_fields={"instructions": "新服务指令" * 20}, window=60000, summarize=None)
    await context.ensure_budget(model="m1", provider_id="a", **options)
    context.append_round(_turn(0, 16000))
    shared = context.history()
    context.observe_input(shared, {"input_tokens": 5000})
    context.append_round(_turn(1, 3000))
    await context.ensure_budget(model=model, provider_id=provider, **options)
    request = {**options["request_fields"], "input": context.history()}
    # 前缀按实测量加 10% 估算，后续回合、固定字段和额外安全余量全额计入。
    assert context.inherited_estimate == estimate_tokens(request) - estimate_tokens(shared) + 5500 + 256
    await context.ensure_budget(model="m3", provider_id="c", **options)
    assert context.inherited_estimate is None
    assert context.request_cost(request) == estimate_tokens(request)
    context.observe_input(request["input"], {"input_tokens": 10000})
    await context.ensure_budget(model="m3", provider_id="c", **options)
    assert context.inherited_estimate is None
    assert context.request_cost(request) == estimate_tokens(request) - estimate_tokens(request["input"]) + 11000


async def test_switch_charges_restored_private_items_and_rejects_changed_history():
    """跨服务校准排除专属记录，切回时对重现的记录全额估算；正文变化则不再校准。"""

    context = _context()
    options = dict(model="m", request_fields={}, window=90000, summarize=None)
    await context.ensure_budget(provider_id="a", **options)
    private = {"type": "reasoning", "id": "rs_a", "encrypted_content": "x" * 8000}
    context.append_round([private, *_turn(0, 16000)])
    context.observe_input(context.history(), {"input_tokens": 5000})
    await context.ensure_budget(provider_id="b", **options)
    public = context.history()
    assert private not in public
    assert context.inherited_estimate == estimate_tokens({"input": public}) - estimate_tokens(public) + 5500 + 256
    context.observe_input(public, {"input_tokens": 6000})
    context.append_round(_turn(1, 1000))
    await context.ensure_budget(provider_id="a", **options)
    restored = context.history()
    assert private in restored
    assert context.inherited_estimate == estimate_tokens({"input": restored}) - estimate_tokens(public) + 6600 + 256
    context.observe_input(restored, {"input_tokens": 6000})
    context.rounds[0][-1]["output"] += "新证据"
    await context.ensure_budget(provider_id="b", **options)
    assert context.inherited_estimate is None


async def test_switched_input_respects_smaller_window_and_output_reserve():
    """新模型的窗口不够时先交接，不能用原模型的大窗口放行。"""

    context = _context()
    options = dict(request_fields={}, provider_id="a", summarize=None)
    await context.ensure_budget(model="large", window=80000, **options)
    context.append_round(_turn(0, 24000))
    context.observe_input(context.history(), {"input_tokens": 8000})
    with pytest.raises(ContextCompactionError) as caught:
        await context.ensure_budget(model="small", window=8000, **options)
    assert caught.value.error_code == "context_summary_request_too_large"
    assert caught.value.diagnostics["input_budget"] == 8000 - 512
    assert context.inherited_estimate is None


@pytest.mark.parametrize("usage", [{"input_tokens": 10100}, None])
async def test_backup_second_request_uses_own_usage_or_archives(run_context, usage):
    """主服务耗尽后留在备用模型。首轮未报用量时先保留新工具结果，再按字节重新验算。"""

    primary, backup = [], []

    async def handler(request):
        """前三轮产生大量不同的可复查结果，第四轮切换服务。"""

        body = json.loads(request.content)
        if body["model"] == "gpt-a":
            primary.append(body)
            if len(primary) == 4:
                return httpx.Response(429, json={"error": {"code": "insufficient_quota"}})
            return httpx.Response(200, json={
                "output": [_turn(len(primary) - 1)[0]], "usage": {"input_tokens": estimate_tokens(body) // 4},
            })
        if _is_summary(body):
            assert usage is None and estimate_tokens(body) + 256 <= 32000 - 512
            return _response("已读取四项结果。")
        backup.append(body)
        if len(backup) == 1:
            assert estimate_tokens(body) > 32000
            return httpx.Response(200, json={"output": [_turn(3)[0]], "usage": usage})
        if usage is None:
            assert estimate_tokens(body) + 256 <= 32000 - 512
        else:
            assert estimate_tokens(body) > 32000 and len(body["input"]) == len(backup[0]["input"]) + 2
        return _response("审核完成")

    outcome = await run_context(handler, fallback=True, window=32000, settings=_settings(trigger_ratio=0.9),
                                output_size=[12500, 12000, 11800, 650])
    assert outcome.result.status == "completed", outcome.result.error
    assert outcome.calls == [0, 1, 2, 3] and len(backup) == 2
    assert sum(kind == "context.input_estimate_reused" for kind, _ in outcome.logs) == 1
    assert any(kind == "context.tool_output_stored" for kind, _ in outcome.logs) == (usage is None)


async def test_runner_measures_input_per_request_without_skipping_duplicate_commands(run_context):
    """模拟真实适配器返回输入用量，确认重复执行的结果只传一次全文且计量不累加。"""

    requests = []

    async def handler(request):
        """三次相同大结果在校准后可继续推理，首份仍完整可读。"""

        body = json.loads(request.content)
        requests.append(body)
        assert not _is_summary(body)
        if len(requests) == 4:
            return _response("完成")
        return httpx.Response(200, json={
            "output": [_turn(len(requests))[0]], "usage": {"input_tokens": estimate_tokens(body) // 4},
        })

    outcome = await run_context(handler, output_size=10500, window=20000)
    assert outcome.result.status == "completed", outcome.result.error
    assert outcome.calls == [1, 2, 3]
    outputs = [json.loads(item["output"]) for item in requests[-1]["input"] if item.get("type") == "function_call_output"]
    assert len(outputs[0]["stdout"]) == 10502
    assert outputs[1]["output_file"] == outputs[2]["output_file"]
    details = [data for name, data in outcome.logs if name == "model.request_completed"]
    assert [item["input_tokens"] for item in details] == [estimate_tokens(body) // 4 for body in requests[:-1]] + [2]
    assert all(item["context_window_tokens"] == 20000 for item in details)


async def test_rejected_parallel_request_falls_back_once_before_tool_execution(run_context):
    """兼容接口拒绝并行参数时只回退当前候选，保留已有结果和调用顺序。"""

    seen = []

    async def handler(request):
        """第一轮明确拒绝，后续两轮按串行兼容策略完成。"""

        body = json.loads(request.content)
        seen.append(body["parallel_tool_calls"])
        if len(seen) == 1:
            return httpx.Response(400, json={"error": {"message": "unsupported parallel_tool_calls", "param": "parallel_tool_calls"}})
        return _tool(1) if len(seen) == 2 else _response("完成")

    outcome = await run_context(handler, window=20000)
    assert outcome.result.status == "completed", outcome.result.error
    assert seen == [True, False, False] and outcome.calls == [1]


async def test_model_multiple_reads_stay_in_order_across_barriers(run_context):
    """模拟一次包含读、写、读的 Responses 返回，检查回写时仍与原始调用配对。"""

    requests = []
    names = ["read_repository", "read_repository", "execute_command", "read_repository"]

    async def handler(request):
        """使用测试工具执行器返回不同调用标识。"""

        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            calls = [dict(_turn(i)[0], name=name) for i, name in enumerate(names)]
            return httpx.Response(200, json={"output": calls})
        return _response("已完成")

    outcome = await run_context(handler, output_size=128, window=32000)
    assert outcome.result.status == "completed", outcome.result.error
    assert requests[0]["parallel_tool_calls"] is True
    assert outcome.calls == [0, 1, 2, 3]
    outputs = [item["call_id"] for item in requests[1]["input"] if item.get("type") == "function_call_output"]
    assert outputs == [f"call-{n}" for n in range(4)]
