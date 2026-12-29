"""托管通用审核的运行级进度。确认位置独立于模型对话、摘要与 Provider。"""

from __future__ import annotations

import codecs
import json
import re
import secrets
import tempfile
from typing import TYPE_CHECKING, Any, BinaryIO

from .environment import SecretRedactor, StreamingRedactor
from .models import InvocationContext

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
    """每次审核独享一次固定差异、一个待确认页面和一个终态。"""

    def __init__(self, context: InvocationContext, redactor: SecretRedactor, inline_bytes: int) -> None:
        self.context = context
        self.redactor = redactor
        self.page_bytes = min(60 * 1024, inline_bytes - 512)
        self.file: BinaryIO | None = None
        self.size = self.offset = self.end = self.pages = 0
        self.page_id = ""
        self.outcome = ""
        self.published = False
        self.gate = self.skip = False
        self.status_errors = self.diff_errors = 0
        self.command_output = ""
        self.command_failed = self.platform_query = False
        self.final_rejected = False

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
            self.status_errors = 0 if result.get("target_sha") else self.status_errors + 1
            self.skip = bool(result.get("skip") or result.get("baseline_changed") or (
                result.get("target_sha") and result["target_sha"] != self.context.review_target_sha
            ))
            self.gate = bool(
                result.get("draft") or result.get("has_conflicts") or result.get("mergeable") is False
                or result.get("merge_status") in {"conflict", "dirty", "draft", "draft_status", "not_approved",
                                                   "discussions_not_resolved", "requested_changes", "locked_paths"}
                or (not self.context.ignore_review_remote_ci and (result.get("ci") or {}).get("status") == "failure")
            )
            if self.skip:
                self.outcome = "skip"
            elif not self.gate and self.outcome == "gate" and not self.published:
                self.outcome = ""

    def hint(self) -> str:
        """不把仓库内容、模型声明或未确认页标识插入系统指令。"""

        if self.outcome == "skip":
            return "版本已变化或无需审核，不评论、不合并，直接结束。"
        if self.published:
            return "本轮审核评论已发布，不要重复发布。按原任务完成后续处理。"
        if self.outcome:
            return f"审核登记结果 {self.outcome}。复核两端版本后按实际范围发布结论。"
        reminder = "提前结束已被拒绝，请调用工具继续审核。" if self.final_rejected else ""
        progress = (
            f"本轮 review_progress 已确认 {self.pages} 页，{self.offset}/"
            f"{self.size if self.file else '未知'} 字节。"
        )
        # 末页确认后遇到压缩或补交时，只提示剩余检查，不要求重新读页。
        step = (_COMPLETE_HINT if self.file is not None and self.offset == self.size
                else "用 next 继续，丢失页标识时不带 reviewed_page 重读。核对完毕后调用 complete。")
        return reminder + progress + step + "登记前不得发布或直接结束。"

    def require_ready(self, *, final: bool, managed: bool) -> None:
        """托管评论和无工具最终回答共用准入判断，防止被拒绝后直接退出。"""

        if self.outcome == "skip":
            if final:
                return
            raise ValueError("当前版本已失效或无需审核，禁止发布评论")
        if not self.outcome:
            raise ValueError(self.hint())
        if final and managed and not self.published:
            raise ValueError("尚未成功发布本轮托管评论，请先调用 publish_comment。")

    async def execute(self, args: dict[str, Any], executor: ModelToolExecutor, store: ToolResultStore) -> dict[str, Any]:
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
                    await executor.read_review_diff(sink)
                    sink.feed(b"", final=True)
                    file.flush()
                    self.size = file.tell()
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
            self.outcome = "complete"
            return {"outcome": self.outcome, "pages": self.pages}
        if self.offset == self.size:
            return {"diff_complete": True, "pages": self.pages, "next": _COMPLETE_HINT}
        return self._page()

    def _page(self) -> dict[str, Any]:
        """尽量按换行分页；超过一页的生成文件长行按 UTF-8 边界拆开，不能跳过中段。"""

        assert self.file is not None
        self.file.seek(self.offset)
        text = self.file.read(self.page_bytes - 2).decode("utf-8", errors="ignore")
        while len(json.dumps(text, ensure_ascii=False).encode("utf-8")) > self.page_bytes:
            text = text[:len(text) * 3 // 4]
        if not text:
            raise ValueError("差异临时文件读取不完整")
        if self.offset + len(text.encode("utf-8")) < self.size:
            newline = text.rfind("\n")
            if newline > len(text) // 2:
                text = text[:newline + 1]
        self.end = self.offset + len(text.encode("utf-8"))
        self.page_id = secrets.token_hex(8)
        return {"page_id": self.page_id, "page": self.pages + 1, "start": self.offset, "end": self.end,
                "total": self.size, "last": self.end == self.size, "diff": text}

    def _stop(self, args: dict[str, Any]) -> dict[str, Any]:
        """独立门禁可能来自审批、讨论或项目配置查询，要求明确提供可核验依据。"""

        reason = args.get("reason")
        evidence = args.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("提前停止必须说明具体阻断证据或不可恢复的取证错误")
        if self.published or self.outcome == "skip":
            return {"outcome": self.outcome, "published": self.published}
        quote = args.get("quote")
        verified = isinstance(quote, str) and bool(quote.strip()) and quote.strip() in self.command_output
        if reason in ("gate", "skip"):
            if not (self.gate and reason == "gate" or reason == "skip" and self.status_errors >= 2
                    or self.platform_query and verified and not self.command_failed):
                raise ValueError("请用 read_review_status 核实阻断或用 quote 摘录最近一次 gh/glab 查询的具体依据")
        elif reason == "unavailable":
            if self.diff_errors < 2:
                raise ValueError("请重试必需差异查询。无法可靠确认版本时按 skip 处理，补充测试受限不能中止审核")
        elif reason != "configuration" or not self.context.review_has_requirements or not verified:
            raise ValueError("配置错误须有显式指定的 Skill 或文档目录，用 quote 提供核对结果，其他情况请继续审核")
        self.outcome = reason
        self.skip = reason == "skip"
        return {"outcome": reason, "confirmed_pages": self.pages, "remaining_bytes": self.size - self.offset
                if self.file else None, "message": "禁止给出整体通过结论或合并，按实际范围和具体证据处理"}
