"""托管通用审核的运行级进度。确认位置独立于模型对话、摘要与 Provider。"""

from __future__ import annotations

import codecs
import json
import re
import secrets
import tempfile
from typing import TYPE_CHECKING, Any, BinaryIO

from .context_compaction import estimate_tokens
from .environment import SecretRedactor, StreamingRedactor
from .models import InvocationContext
from .review_materials import review_sha

if TYPE_CHECKING:
    from .model_tools import ModelToolExecutor
    from .tool_results import ToolResultStore


# 复核结果随原有完成调用提交，未确认缺陷时无需额外取证或列举检查项。
_RELATED_PATHS = ("checked", "no_confirmed_defect")
_COMPLETE_HINT = (
    "完成适用标准、Skill 和一致性审核后调用 complete，standards_checked 和 consistency_checked 均设为 true。"
    "related_paths 必填。有已确认缺陷时，按根因复核同类入口和调用链的正常、异常、重试及恢复路径后填 checked，"
    "未确认缺陷直接填 no_confirmed_defect。"
)


def review_progress_tool() -> dict[str, Any]:
    """位置只能由服务端递进；不给模型指定路径、提交、偏移或声明任意完成比例的入口。"""

    return {
        "type": "function", "name": "review_progress",
        "description": (
            "通用审核必用。next 读取当前完整 diff 的下一页；核对后以 reviewed_page 回传该页 page_id 并取下一页。"
            "省略标识重读未确认页。全部核对后调用 complete 确认标准、关联路径及一致性审核。"
            "仅遇明确提前结束条件才可 stop，须提供 reason、evidence；引用命令证据时用 quote 摘录最近一次命令的原始结果。"
        ),
        "parameters": {"type": "object", "additionalProperties": False, "required": ["action"], "properties": {
            "action": {"type": "string", "enum": ["next", "complete", "stop"]},
            "reviewed_page": {"type": "string"},
            "standards_checked": {"type": "boolean"}, "consistency_checked": {"type": "boolean"},
            "related_paths": {
                "type": "string", "enum": list(_RELATED_PATHS),
                "description": "仅 complete 必填。checked 表示已逐个根因复核关联路径，no_confirmed_defect 表示未确认缺陷。",
            },
            "reason": {"type": "string", "enum": ["gate", "skip", "configuration", "unavailable"]},
            "evidence": {"type": "string"}, "quote": {"type": "string"},
        }},
    }


class ReviewDiff:
    """只在本轮临时文件里存放脱敏后的差异；流式处理跨块凭据和多字节字符。"""

    def __init__(self, file: BinaryIO, redactor: SecretRedactor, remaining: int) -> None:
        self.file = file
        self.remaining = remaining
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.redactor = StreamingRedactor(redactor)

    def feed(self, chunk: bytes, *, final: bool = False) -> None:
        """磁盘写入错误交给命令运行器中止子进程，不能认可不完整的输出。"""

        text = self.redactor.feed(self.decoder.decode(chunk, final=final), final=final)
        data = text.encode("utf-8")
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ValueError("完整审核差异超过本轮工具文件剩余空间，未采用截断结果")
        try:
            self.file.write(data)
        except OSError as exc:
            raise ValueError("无法暂存完整审核差异") from exc


class ReviewProgress:
    """本轮固定差异和已审进度独立于发布前的实时版本与门禁。"""

    def __init__(self, context: InvocationContext, redactor: SecretRedactor, inline_bytes: int) -> None:
        self.context = context
        self.redactor = redactor
        self.page_bytes = min(120 * 1024, inline_bytes)
        self.file: BinaryIO | None = None
        self.size = self.offset = self.end = self.pages = 0
        self.page_id = ""
        self.verified_build: dict[str, Any] | None = None
        self._review_outcome = ""
        self._gate_registered = False
        self._versions_verified = False
        self.status_available = True
        self.published = False
        self.gate = self.skip = False
        self.status_errors = self.diff_errors = 0
        self.command_output = ""
        self.command_failed = self.platform_query = False
        self.final_rejected = False

    @property
    def outcome(self) -> str:
        """门禁临时覆盖审核结论，解除后回到已经完成或尚待继续的进度。"""

        if self.skip:
            return "skip"
        return "gate" if self._gate_registered else self._review_outcome

    def close(self) -> None:
        """成功、取消及失败均由运行器回收。"""

        if self.file is not None:
            self.file.close()

    def observe(self, name: str, result: dict[str, Any], args: dict[str, Any] | None = None) -> None:
        """更新平台证据时清除旧的阻断，忽略策略下不使用流水线信息。"""

        if name == "publish_comment":
            self.published = True
        elif name == "execute_command":
            # 命令查询只是补充证据，不授予权限。普通 diff、统计和测试输出不能替代平台查询。
            command = str((args or {}).get("command", ""))
            self.platform_query = bool(re.search(
                r"(?:^|[\s;&|])(?:gh|glab)(?:\.exe)?\s+(?:api|pr|mr)\b", command,
            ))
            self.command_output = "\n".join(str(result.get(key) or "")[:65536] for key in ("stdout", "stderr"))
            self.command_failed = bool(result.get("exit_code") or result.get("timed_out"))
        elif name == "read_review_status":
            # 新查询取代之前的 CLI 结果；已检测到的基准变化不能靠后续查询撤销。
            self.platform_query = False
            if self.skip:
                return
            # 同一次查询必须同时给出两个完整提交。缺失可重试，已确认变化则永久跳过。
            self._gate_registered = False
            event = self.context.event
            source = review_sha(event.current_snapshot.head_sha) if event else None
            target = review_sha(self.context.review_target_sha)
            head = review_sha(result.get("head_sha"))
            branch = review_sha(result.get("target_sha"))
            self.skip = bool(
                result.get("skip") or result.get("baseline_changed")
                or (head and source and head != source) or (branch and target and branch != target)
            )
            self._versions_verified = bool(head and branch and head == source and branch == target and not self.skip)
            if self.skip:
                return
            self.status_errors = 0 if self._versions_verified else self.status_errors + 1
            self.gate = bool(
                result.get("draft") or result.get("has_conflicts") or result.get("mergeable") is False
                or result.get("merge_status") in {"conflict", "dirty", "draft", "draft_status", "not_approved",
                                                   "discussions_not_resolved", "requested_changes", "locked_paths"}
                or (not self.context.ignore_review_remote_ci and (result.get("ci") or {}).get("status") == "failure")
            )

    def _publication_error(self) -> str:
        """平台复核不足时只要求补查，保留已确认页和审核结果。"""

        if not self.status_available:
            return "当前运行无权使用 read_review_status 核实两端 SHA，请说明原因并登记 stop(reason=skip)，不发布评论。"
        if not self._versions_verified:
            message = "请调用 read_review_status，在同一次复核中确认源、目标 SHA 均与本轮一致。"
            if self.status_errors >= 2:
                message += "连续无法确认版本，可说明原因并登记 stop(reason=skip)，不发布评论。"
            return message
        if self.gate and not self._gate_registered:
            return "最新复核确认门禁阻断，请用 review_progress 登记 stop(reason=gate) 和具体证据，仅报告阻断及已审范围。"
        return ""

    def hint(self) -> str:
        """不把仓库内容、模型声明或未确认页标识插入系统指令。"""

        if self.outcome == "skip":
            return "版本已变化或无需审核，不评论、不合并，直接结束。"
        if self.published:
            return "本轮审核评论已发布，不要重复发布。按原任务完成后续处理。"
        if self.outcome:
            instruction = self._publication_error() or (
                "仅报告门禁阻断和已审范围，不得声称整体通过或合并。" if self.outcome == "gate"
                else "已核实两端版本，按实际审核范围发布结论。"
            )
            return f"审核登记结果 {self.outcome}。{instruction}"
        reminder = "提前结束已被拒绝，请调用工具继续审核。" if self.final_rejected else ""
        progress = (
            f"本轮 review_progress 已确认 {self.pages} 页，{self.offset}/"
            f"{self.size if self.file else '未知'} 字节。"
        )
        if self.verified_build:
            progress += "前端产物已按两端复建清单校验，仍须核对源码和影响。"
        # 末页确认后遇到压缩或补交时，只提示剩余检查，不要求重新读页。
        step = (_COMPLETE_HINT if self.file is not None and self.offset == self.size
                else "用 next 继续，丢失页标识时不带 reviewed_page 重读。核对完毕后调用 complete。")
        return reminder + progress + step + "登记前不得发布或直接结束。"

    def require_ready(self, *, final: bool, managed: bool) -> None:
        """托管评论和无工具最终回答共用准入判断，防止被拒绝后直接退出。"""

        # 发布后的合并复核可能又遇到状态变化，允许结束，但再次写评论仍需校验。
        if final and (self.published or self.skip):
            return
        if self.skip:
            raise ValueError("当前版本已失效或无需审核，禁止发布评论")
        if not self.outcome:
            raise ValueError(self.hint())
        if final and not managed:
            return
        error = self._publication_error()
        if error:
            raise ValueError(error)
        if final:
            raise ValueError("尚未成功发布本轮托管评论，请先调用 publish_comment。")

    async def execute(
        self, args: dict[str, Any], executor: ModelToolExecutor, store: ToolResultStore, *, available: int | None = None,
    ) -> dict[str, Any]:
        """只有成功读完固定差异才能交付第一页；出错后可重新取证。"""

        action = args.get("action")
        if action == "stop":
            return self._stop(args)
        if self.outcome:
            return {"outcome": self.outcome, "published": self.published}
        if action not in ("next", "complete"):
            raise ValueError("请选择 next、complete 或 stop")
        if self.file is None and action == "next" and not args.get("reviewed_page"):
            try:
                file = tempfile.TemporaryFile(mode="w+b")
                try:
                    sink = ReviewDiff(file, self.redactor, store.remaining_file_bytes)
                    proof = await executor.read_review_diff(sink)
                    sink.feed(b"", final=True)
                    file.flush()
                    self.size = file.tell()
                    if proof and not self.size:
                        raise ValueError("校验后的源码差异为空，无法确认审核范围")
                    self.verified_build = proof
                    # 只有整份差异成功落地才占用预算；重试不重复扣减。
                    store.stored_bytes += self.size
                    self.file = file
                    self.diff_errors = 0
                except BaseException:
                    file.close()
                    raise
            except (OSError, ValueError, TimeoutError):
                self.diff_errors += 1
                raise
        receipt = args.get("reviewed_page")
        if receipt:
            if not self.page_id or receipt != self.page_id:
                raise ValueError("页标识无效或已经确认，请不带 reviewed_page 调用 next 恢复进度")
            self.offset = self.end
            self.pages += 1
            self.page_id = ""
        if action == "complete":
            if self.file is None or self.offset != self.size:
                raise ValueError("差异尚未逐页核对完毕。" + self.hint())
            if (args.get("standards_checked") is not True or args.get("consistency_checked") is not True
                    or args.get("related_paths") not in _RELATED_PATHS):
                raise ValueError("差异已核对，无需再传 reviewed_page。" + _COMPLETE_HINT)
            # 开审时的状态不能授权发布。重复提交 complete 由上方的已登记分支处理。
            self._review_outcome = "complete"
            self._versions_verified = False
            return {"outcome": self.outcome, "pages": self.pages}
        if self.offset == self.size:
            return {"diff_complete": True, "pages": self.pages, "next": _COMPLETE_HINT}
        return self._page(available)

    def _page(self, available: int | None = None) -> dict[str, Any]:
        """同时限制正文 JSON 和它作为工具字符串嵌套到请求后的大小，绝不跳过长行中段。"""

        assert self.file is not None
        # 极小窗口保留原有完整文件补读路径，避免一次只返回几个字符或暴露部分确认标识。
        budget = max(4096, available) if available is not None else self.page_bytes * 3
        self.file.seek(self.offset)
        text = self.file.read(min(self.page_bytes, budget)).decode("utf-8", errors="ignore")
        receipt = secrets.token_hex(8)

        def render(chunk: str) -> dict[str, Any]:
            """候选页在真正交付前不影响回执和确认位置。"""

            end = self.offset + len(chunk.encode("utf-8"))
            return {"page_id": receipt, "page": self.pages + 1, "start": self.offset, "end": end,
                    "total": self.size, "last": end == self.size, "diff": chunk,
                    **({"verified_build": self.verified_build} if self.verified_build and not self.offset else {})}

        # 按实际转义比例收缩，下一次若仍超限则继续收缩。字符切片不会拆开多字节编码。
        while text:
            encoded = json.dumps(render(text), ensure_ascii=False)
            ratio = min(self.page_bytes / len(encoded.encode("utf-8")), budget / estimate_tokens(encoded))
            if ratio >= 1:
                break
            text = text[:max(0, int(len(text) * ratio) - 1)]
        if not text:
            raise ValueError("差异临时文件读取不完整")
        if self.offset + len(text.encode("utf-8")) < self.size:
            newline = text.rfind("\n")
            if newline > len(text) // 2:
                text = text[:newline + 1]
        page = render(text)
        self.end, self.page_id = page["end"], receipt
        return page

    def _stop(self, args: dict[str, Any]) -> dict[str, Any]:
        """独立门禁可能来自审批、讨论或项目配置查询，要求明确提供可核验依据。"""

        reason = args.get("reason")
        evidence = args.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("提前停止必须说明具体阻断证据或不可恢复的取证错误")
        if self.skip or (self.published and not (reason == "gate" and self.gate)):
            return {"outcome": self.outcome, "published": self.published}
        quote = args.get("quote")
        verified = isinstance(quote, str) and bool(quote.strip()) and quote.strip() in self.command_output
        if reason in ("gate", "skip"):
            can_skip = self.status_errors >= 2 or not self.status_available
            if not ((self.gate and reason == "gate") or (can_skip and reason == "skip")
                    or (self.platform_query and verified and not self.command_failed)):
                raise ValueError("请用 read_review_status 核实阻断或用 quote 摘录最近一次 gh/glab 查询的具体依据")
        elif reason == "unavailable":
            if self.diff_errors < 2:
                raise ValueError("请重试必需差异查询。无法可靠确认版本时按 skip 处理，补充测试受限不能中止审核")
        elif reason != "configuration" or not self.context.review_has_requirements or not verified:
            raise ValueError("配置错误须有显式指定的 Skill 或文档目录，用 quote 提供核对结果，其他情况请继续审核")
        if reason == "skip":
            self.skip = True
        elif reason == "gate":
            self._gate_registered = True
        else:
            self._review_outcome = reason
        return {"outcome": reason, "confirmed_pages": self.pages, "remaining_bytes": self.size - self.offset
                if self.file else None, "message": "禁止给出整体通过结论或合并，按实际范围和具体证据处理"}
