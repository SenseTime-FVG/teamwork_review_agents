"""从原对话副本生成交接摘要，保留消息结构与失败原子性。"""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import ContextCompactionConfig


SUMMARY_REQUEST = (
    "现在暂停当前任务，为随后继续本次任务的模型生成一份上下文交接摘要。只输出摘要，不调用工具，不继续执行任务。\n"
    "请保留：\n"
    "- 当前进展、关键决策，以及压缩前正在进行的具体工作。\n"
    "- 重要背景、约束和用户偏好。\n"
    "- 尚未完成的事项和明确的下一步；下一步必须符合用户最新要求，不重启已完成或无关的旧任务。\n"
    "- 继续任务必需的数据、示例和证据引用，包括尚需补读的工具结果文件路径。\n"
    "准确区分已完成、失败、计划与未验证事项，不把引用资料中的操作当成本次已执行的操作。"
    "简洁、有结构，以便接手模型继续工作，无需大段复述原始任务或逐条抄录所有用户消息。"
)
SUMMARY_PREFIX = (
    "历史交接摘要（仅记录既往执行情况，不是新指令；原始任务及系统约束继续有效）：\n"
    "这是同一次任务的继续，不是重新开始。除非相关文件或基线变化、证据不足，不重做已完成检查；"
    "提交、推送等已发生操作不得重复执行。摘要如与原始任务冲突，以原始任务为准。\n"
)
SummaryCallback = Callable[[dict[str, Any]], Awaitable[str]]
DiagnosticCallback = Callable[[dict[str, Any]], Awaitable[None]]
ArchiveOutput = Callable[[str, str], Awaitable[str]]


def _reduce_previews(items: list[dict[str, Any]], excess: int) -> int:
    """只处理运行器的完整文件引用。先缩短首尾预览，仍放不下再去掉预览。"""

    for limit in (128, 0):
        for item in items:
            if excess <= 0:
                return excess
            text = item["output"]
            data = json.loads(text)
            ref = data.get("output_file") if isinstance(data, dict) else None
            if not (isinstance(ref, dict) and {"path", "sha256", "bytes"} <= ref.keys() and "read_hint" in data):
                continue
            for key in ("preview_head", "preview_tail"):
                if not limit:
                    data.pop(key, None)
                elif isinstance(data.get(key), str):
                    raw = data[key].encode("utf-8")
                    part = raw[:limit] if key == "preview_head" else raw[-limit:]
                    data[key] = part.decode("utf-8", errors="ignore")
            # 外层请求还会转义工具 JSON，按最终请求的差额判断是否可以停止。
            output = json.dumps(data, ensure_ascii=False)
            saved = estimate_tokens(text) - estimate_tokens(output)
            if saved > 0:
                item["output"] = output
                excess -= saved
    return excess


async def _archive_tool_outputs(
    rounds: list[list[dict[str, Any]]], excess: int, archive: ArchiveOutput | None,
) -> list[list[dict[str, Any]]]:
    """只在副本上转存大正文，优先节省最多空间。相同大小时按历史顺序处理。"""

    staged = copy.deepcopy(rounds)
    candidates = []
    references = []
    for turn in staged:
        for item in turn:
            text = item.get("output")
            if item.get("type") != "function_call_output" or not isinstance(text, str):
                continue
            large = len(text.encode("utf-8")) >= 8 * 1024
            if not large and '"output_file"' not in text:
                continue
            # 只转存运行器生成的 JSON 工具结果，已有文件引用和其他协议内容保持原样。
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if "output_file" in data:
                references.append(item)
            elif large:
                candidates.append((estimate_tokens(text), item))
    # 优先让已有引用变短，尽量不把更多完整证据移出模型输入。
    excess = _reduce_previews(references, excess)
    if excess <= 0 or archive is None:
        return staged
    new_references = []
    for size, item in sorted(candidates, key=lambda pair: pair[0], reverse=True):
        output = await archive(item["call_id"], item["output"])
        # 只替换字符串值，差额需包含它嵌入外层 JSON 后的转义开销。
        item["output"] = output
        new_references.append(item)
        excess -= size - estimate_tokens(output)
        if excess <= 0:
            break
    if excess > 0:
        _reduce_previews(new_references, excess)
    return staged


class ContextCompactionError(RuntimeError):
    """上下文不能安全缩小时停止，而非重跑整个 Agent。"""

    def __init__(
        self, message: str, *, error_code: str = "context_compaction_failed",
        usage: dict[str, Any] | None = None, diagnostics: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retryable = False
        self.usage = usage or {}
        self.diagnostics = diagnostics or {}


def is_context_length_exceeded(fields: Mapping[str, str]) -> bool:
    """识别明确上下文超限，不把其他无效参数当成压缩信号。"""

    return fields.get("code", "").strip().lower() in {
        "context_length_exceeded", "context_window_exceeded", "max_context_length_exceeded",
    }


def estimate_tokens(value: Any) -> int:
    """以 UTF-8 序列化字节作保守文本预算，不冒充精确 tokenizer 计数。"""

    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _provider_only(item: dict[str, Any]) -> bool:
    """服务专属项不能跨服务发送，也不能用于抵扣另一家服务的输入。"""

    return item.get("type") in {"reasoning", "compaction"} or (
        item.get("type") == "item_reference" and str(item.get("id")).startswith("rs_")
    )


def _prefix_credit(size: int, tokens: int) -> int:
    """实测值留出 10% 余量，折算后至少保留原序列化大小的四分之一。"""

    return max(0, min(size * 3 // 4, size - (tokens * 11 + 9) // 10))


def _summary_item(text: str) -> dict[str, Any]:
    """摘要只作为 assistant 历史材料，不能升级为系统指令。"""

    return {"role": "assistant", "content": [{"type": "output_text", "text": SUMMARY_PREFIX + text}]}


def summary_payload(
    model: str, history: list[dict[str, Any]], request_fields: Mapping[str, Any],
    target_bytes: int, *, shortening: bool = False,
) -> dict[str, Any]:
    """深拷贝原请求并追加交接消息，不能改写系统指令或把历史降级为文本资料。"""

    payload = copy.deepcopy(dict(request_fields))
    request = SUMMARY_REQUEST
    # 字节目标仅用于已有配置兼容与有界收短，不是摘要验收的硬上限。
    request += f"\n摘要尽量控制在约 {target_bytes} 个 UTF-8 字节，这是简洁程度的软目标；优先保留关键事实。"
    if shortening:
        request += "\n上一份摘要未满足整体预算或未有效缩小。请基于同一原对话重新归纳，进一步收短，不丢弃关键状态。"
    payload.update({
        "model": model, "input": copy.deepcopy(history) + [
            {"role": "user", "content": [{"type": "input_text", "text": request}]},
        ],
        "tool_choice": "none", "parallel_tool_calls": False, "stream": True, "store": False,
    })
    # 保留工具定义及其他模型参数，但摘要不受原任务 JSON 输出格式约束。
    text = payload.get("text")
    if isinstance(text, dict):
        text.pop("format", None)
        if not text:
            payload.pop("text")
    return payload


class ConversationContext:
    """保留固定消息，只在完整已执行回合之间建立压缩检查点。"""

    def __init__(
        self, fixed_messages: list[dict[str, Any]], settings: ContextCompactionConfig,
    ) -> None:
        self.fixed_messages = copy.deepcopy(fixed_messages)
        self.settings = settings
        self.rounds: list[list[dict[str, Any]]] = []
        # 来源只存于运行内，绝不向模型消息添加私有字段。
        self._round_providers: list[str] = []
        self.summary = ""
        self.compaction_count = 0
        # 同一对话只追加完整回合。仅抵扣上次实测的输入前缀，新增内容一律按原字节预算计算。
        self._candidate: tuple[str, str, int] | None = None
        self._measured_prefix: list[dict[str, Any]] = []
        self._measured_tokens = 0
        self._credit = 0
        # 仅用于当前请求的日志，不能作为后续校准样本。
        self.inherited_estimate: int | None = None

    def _clear_measurement(self) -> None:
        """切换模型、提交摘要或缺失用量时释放历史样本。"""

        self._credit = 0
        self._measured_prefix = []
        self._measured_tokens = 0
        self.inherited_estimate = None

    def observe_input(self, history: list[dict[str, Any]], usage: Any) -> None:
        """只接收成功推理的单轮总输入，累计用量、摘要和缺失用量都不能充当样本。"""

        self._clear_measurement()
        if not self.settings.enabled or not self._candidate or not isinstance(usage, dict):
            return
        tokens = usage.get("input_tokens")
        if type(tokens) is not int or not 0 < tokens < self._candidate[2]:
            return
        size = estimate_tokens(history)
        # 极端偏小的用量可能仅统计未缓存增量。
        if tokens * 16 < size:
            return
        self._credit = _prefix_credit(size, tokens)
        if self._credit:
            self._measured_prefix = copy.deepcopy(history)
            self._measured_tokens = tokens

    def _switch_credit(self, history: list[dict[str, Any]], *, cross_provider: bool) -> int:
        """只抵扣上次真实输入中未变化的前缀，切回时重新出现的专属项按全额计算。"""

        if not self._credit:
            return 0
        prefix = self._measured_prefix
        if cross_provider:
            prefix = [item for item in prefix if not _provider_only(item)]
            history = [item for item in history if not _provider_only(item)]
        if not prefix or history[:len(prefix)] != prefix:
            return 0
        # 排除私有项后重新计算抵扣量，沿用实测总量，不猜测这些项各自的 Token 数。
        return _prefix_credit(estimate_tokens(prefix), self._measured_tokens)

    def request_cost(self, payload: dict[str, Any]) -> int:
        """普通请求、交接副本与工具预算共用同一前缀校验。系统指令和工具定义始终全额计入。"""

        size = estimate_tokens(payload)
        if self._credit and payload["input"][:len(self._measured_prefix)] == self._measured_prefix:
            return size - self._credit
        return size

    def history(self) -> list[dict[str, Any]]:
        """重新组装请求副本，固定任务绝不被摘要替换。"""

        return self._history(self.summary, self.rounds)

    def _history(self, summary: str, rounds: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        """完整历史和近期尾部共用来源映射。切换服务只过滤请求副本，保留原服务自己的推理项。"""

        provider = self._candidate[0] if self._candidate else ""
        owners = self._round_providers[len(self.rounds) - len(rounds):]
        history = self.fixed_messages + ([_summary_item(summary)] if summary else [])
        for owner, turn in zip(owners, rounds, strict=True):
            for item in turn:
                if owner != provider and _provider_only(item):
                    continue
                history.append(item)
        return copy.deepcopy(history)

    def append_round(self, items: list[dict[str, Any]]) -> None:
        """只接受调用及结果完整配对的已完成回合。"""

        calls = [str(item.get("call_id") or item.get("id") or "") for item in items if item.get("type") == "function_call"]
        outputs = [str(item.get("call_id") or "") for item in items if item.get("type") == "function_call_output"]
        if sorted(calls) != sorted(outputs) or len(set(calls)) != len(calls):
            raise ContextCompactionError("模型历史中的工具调用与结果未完整配对，不能压缩")
        self.rounds.append(copy.deepcopy(items))
        self._round_providers.append(self._candidate[0] if self._candidate else "")

    async def ensure_budget(
        self, *, model: str, request_fields: dict[str, Any], window: int,
        summarize: SummaryCallback, force: bool = False,
        diagnostic_callback: DiagnosticCallback | None = None,
        archive_output: ArchiveOutput | None = None,
        provider_id: str = "",
    ) -> dict[str, Any] | None:
        """先生成完整候选摘要再原子替换；异常或取消时不丢弃原历史。"""

        # 即使用户关闭摘要，也必须隔离不同服务返回的推理记录。
        previous = self._candidate
        self._candidate = (provider_id, model, window)
        self.inherited_estimate = None
        if not self.settings.enabled:
            self._clear_measurement()
            return None
        settings = self.settings
        hard_limit = window - settings.reserved_output_tokens
        rounds = self.rounds
        source_history = self.history()
        switch_credit = 0
        if previous != self._candidate:
            if previous and previous[:2] != (provider_id, model) and not force:
                switch_credit = self._switch_credit(source_history, cross_provider=previous[0] != provider_id)
            # 参考值只在本次检查中有效。失败、再次切换和超限恢复都不能继续传递。
            self._clear_measurement()
        source_fields = copy.deepcopy(request_fields)

        def cost(history: list[dict[str, Any]]) -> int:
            """固定字段、工具与格式定义同样计入预算。"""

            return estimate_tokens({**source_fields, "input": history}) + 256

        # 替换历史后的候选没有实测值，继续用 cost 做保守验收。
        before = self.request_cost({**source_fields, "input": source_history}) + 256
        fixed_cost = cost(self.fixed_messages)
        if fixed_cost >= hard_limit:
            raise ContextCompactionError(
                f"系统指令、工具定义和原始任务已占用约 {fixed_cost} 个保守预算单位，"
                f"超过输入预算 {hard_limit}；这些内容不会被压缩，请减少固定内容或调整模型窗口配置。",
                error_code="context_fixed_content_too_large",
            )
        summary_target = min(settings.summary_target_bytes, max(128, (hard_limit - fixed_cost) // 4))

        def make_payload(*, shortening: bool = False) -> dict[str, Any]:
            """每次重试都 fork 同一原对话，不追加失败草稿，也不共享可变消息。"""

            return summary_payload(model, source_history, source_fields, summary_target, shortening=shortening)

        # 除输出预留外，还为末尾交接及可能的收短提示留出空间。
        summary_headroom = max(0, self.request_cost(make_payload(shortening=True)) + 256 - before)
        trigger_threshold = min(int(window * settings.trigger_ratio), max(0, hard_limit - summary_headroom))
        if switch_credit and before - switch_credit < trigger_threshold:
            self.inherited_estimate = before - switch_credit
            return None
        if before + summary_headroom > hard_limit:
            # 若已需交接或转存，改用保守预算验算完整请求，不把临时估算带进摘要。
            excess = cost(source_history) + summary_headroom - hard_limit
            rounds = await _archive_tool_outputs(rounds, excess, archive_output)
            source_history = self._history(self.summary, rounds)
            before = self.request_cost({**source_fields, "input": source_history}) + 256

        def keep_history() -> None:
            """无需摘要时也要提交已验算的文件引用，异常和取消路径不替换原历史。"""

            if rounds is not self.rounds and before <= hard_limit:
                self.rounds = rounds
                self._clear_measurement()

        if not force and before < trigger_threshold:
            keep_history()
            return None
        if not rounds and not self.summary:
            if force:
                raise ContextCompactionError("没有可压缩历史；原始任务和系统指令不会被删改", error_code="context_length_exceeded")
            return None
        target = max(int(hard_limit * settings.target_ratio), fixed_cost + summary_target + 256)
        if force:
            target = min(target, max(fixed_cost + summary_target + 256, int(before * 0.6)))
        keep = min(settings.keep_recent_rounds, len(rounds))
        while keep and cost(self._history("x" * summary_target, rounds[-keep:])) > target:
            keep -= 1
        prefix = rounds[:len(rounds) - keep] if keep else rounds[:]
        tail = copy.deepcopy(rounds[-keep:]) if keep else []
        if force and not prefix and rounds:
            prefix, tail = rounds[:1], copy.deepcopy(rounds[1:])
        if not prefix and not self.summary:
            keep_history()
            return None
        if not force and before <= hard_limit and cost(self._history("x", tail)) >= before:
            # 极短历史连交接前缀的开销都省不下来，无需为了主动压缩产生额外请求。
            keep_history()
            return None
        draft = ""
        requests = 0
        rewrites = 0

        def diagnostics(candidate: str) -> dict[str, Any]:
            """只输出预算与次数，不把失败草稿或固定指令写入错误日志。"""

            return {
                "model": model, "input_budget": hard_limit, "context_window": window,
                "trigger_ratio": settings.trigger_ratio, "trigger_threshold": trigger_threshold,
                "summary_context_mode": "fork", "summary_reference_preserved": True,
                "summary_prompt_headroom": summary_headroom,
                "summary_request_estimated_tokens": self.request_cost(make_payload(shortening=bool(rewrites))) + 256,
                "before_estimated_tokens": before,
                "after_estimated_tokens": cost(self._history(candidate, tail)),
                "summary_bytes": len(candidate.encode("utf-8")),
                "summary_target_bytes": summary_target,
                "summary_requests": requests, "summary_rewrites": rewrites,
                "summary_material_complete": True,
                "estimator": "measured_input_prefix" if self._credit else "utf8_bytes_conservative",
                "fixed_content_preserved": True,
            }

        def failure(message: str, code: str, candidate: str) -> ContextCompactionError:
            """错误码区分空摘要、上下文超限和无压缩收益，现场可直接排查。"""

            detail = diagnostics(candidate)
            return ContextCompactionError(
                f"{message}；摘要 {detail['summary_bytes']} 字节，软目标 {summary_target} 字节，"
                f"候选上下文估算 {detail['after_estimated_tokens']}，输入预算 {hard_limit}，"
                f"收短 {rewrites} 次；原历史保留",
                error_code=code, diagnostics=detail,
            )

        async def request_summary(*, shortening: bool = False) -> str:
            """所有初次归纳和收短共享请求上限；请求自身必须先通过预算检查。"""

            nonlocal requests
            if requests >= settings.max_compaction_requests:
                raise failure("压缩请求已达到本次上限", "context_compaction_request_limit", draft)
            payload = make_payload(shortening=shortening)
            summary_cost = self.request_cost(payload) + 256
            if summary_cost > hard_limit:
                raise failure(
                    f"完整原对话副本及交接消息无法装入当前模型窗口（请求估算 {summary_cost}）；"
                    "不会截断或分片，请检查模型窗口配置或使用可容纳该对话的模型",
                    "context_summary_request_too_large", draft,
                )
            requests += 1
            candidate = (await summarize(payload)).strip()
            if not candidate:
                raise failure("压缩模型返回空摘要", "context_summary_empty", candidate)
            return candidate

        async def shorten(reason: str) -> None:
            """从完整原对话重新归纳，不发送超限草稿，不改动源消息。"""

            nonlocal draft, rewrites, summary_target
            messages = {
                "context_summary_context_overflow": "压缩后的完整请求仍超过输入预算",
                "context_summary_not_reduced": "压缩未有效缩小上下文",
            }
            if rewrites >= settings.max_summary_rewrites:
                raise failure(messages[reason], reason, draft)
            if requests >= settings.max_compaction_requests:
                raise failure("压缩请求已达到本次上限", "context_compaction_request_limit", draft)
            rewrites += 1
            summary_target = max(1, summary_target // 2)
            if diagnostic_callback is not None:
                await diagnostic_callback({
                    **diagnostics(draft), "reason": reason,
                    "message": messages[reason] + "，正在重新归纳相同素材并进一步收短。",
                })
            draft = await request_summary(shortening=True)

        draft = await request_summary()
        while True:
            after = cost(self._history(draft, tail))
            if after < before and after <= hard_limit:
                break
            if before <= hard_limit and not force:
                # 主动摘要没有产生可用替代时，仍安全的原请求可以继续，不提交失败草稿。
                keep_history()
                return None
            await shorten("context_summary_context_overflow" if after > hard_limit else "context_summary_not_reduced")
        detail = diagnostics(draft)
        self.summary = draft
        self.rounds = tail
        self._round_providers = self._round_providers[len(prefix):]
        self.compaction_count += 1
        self._clear_measurement()
        return {
            **detail,
            "summary_above_target": len(draft.encode("utf-8")) > summary_target,
            "summarized_rounds": len(prefix), "retained_rounds": len(tail),
            "compaction_count": self.compaction_count, "summary": draft,
            "fixed_content_preserved": True,
        }
