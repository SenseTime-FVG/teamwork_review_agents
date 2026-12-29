"""托管模型的并行取证边界和有序调度。"""

from __future__ import annotations

import asyncio
import codecs
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from .models import InvocationContext

# 只允许已知的结构化读取，绝不按 Shell 命令的首个单词猜测副作用。
PARALLEL_READS = frozenset({
    "read_repository", "read_review_status", "read_ci_log", "read_ci_source", "read_ci_tool_result",
})
READ_LIMIT = 4
READ_PAGE_BYTES = 256 * 1024
_READ_FIELDS = {"action", "path", "query", "offset", "limit"}
# 保持原 str.splitlines() 的换行规则，包括跨读取块的 CRLF。
_LINE_END = re.compile(r"\r\n?|[\n\v\f\x1c-\x1e\x85\u2028\u2029]")


class RepositoryPage:
    """只保存请求范围内的完整行，前缀、超长行与后续页面都不随总输出累积。"""

    def __init__(self, offset: int, limit: int) -> None:
        self.offset = self.skip = offset
        self.limit = limit
        self.remaining = READ_PAGE_BYTES
        self.lines: list[str] = []
        self.parts: list[str] = []
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.after_cr = False
        self.more = False
        self.binary = False

    def _consume(self, text: str, *, complete: bool) -> None:
        """先确认有下一行再设置续读位置，不能把末尾换行算成新的空行。"""

        if self.skip:
            if complete:
                self.skip -= 1
            return
        size = len(text.encode("utf-8"))
        if len(self.lines) >= self.limit or size > self.remaining:
            # 当前行不完整时，下一页仍从它的开头读取。
            self.more = True
            self.parts.clear()
            return
        self.remaining -= size
        if text:
            self.parts.append(text)
        if complete:
            self.lines.append("".join(self.parts))
            self.parts.clear()

    def feed(self, chunk: bytes, *, final: bool = False) -> None:
        """只读工具仍排空管道，保留后半段二进制校验和 Git 的真实退出状态。"""

        if b"\0" in chunk:
            self.binary = True
        if self.more or self.binary:
            return
        text = self.decoder.decode(chunk, final=final)
        if self.after_cr and text.startswith("\n"):
            text = text[1:]
        self.after_cr = text.endswith("\r")
        start = 0
        for end in _LINE_END.finditer(text):
            self._consume(text[start:end.start()], complete=True)
            if self.more:
                return
            start = end.end()
        if start < len(text) or (final and self.parts):
            self._consume(text[start:], complete=final)

    def result(self) -> dict[str, Any]:
        """一整行都放不下时返回单项错误，避免返回相同偏移导致无限翻页。"""

        self.feed(b"", final=True)
        if self.binary:
            raise ValueError("不读取二进制文件")
        if self.more and not self.lines:
            return {"error": (
                f"第 {self.offset + 1} 行超过单页 {READ_PAGE_BYTES} 字节，无法完整返回。"
                f"请缩小路径或搜索范围，或用 offset={self.offset + 1} 跳过该行。"
            )}
        return {"lines": self.lines, "first_line": self.offset + 1,
                "next_offset": self.offset + len(self.lines) if self.more else None}


def batch_requests(arguments: dict[str, Any]) -> list[dict[str, Any]]:
    """部分模型会自动补齐顶层单项字段。批量模式只读子项，不把占位值当成默认参数。"""

    items = arguments.get("requests")
    if (arguments.keys() - (_READ_FIELDS | {"requests"}) or not isinstance(items, list)
            or not 1 <= len(items) <= READ_LIMIT
            or any(not isinstance(item, dict) or item.keys() - _READ_FIELDS for item in items)):
        raise ValueError("批量读取需要一至四个独立的 file、search 或 diff 请求")
    return items


async def ordered_tools(
    calls: list[dict[str, Any]], execute: Callable[[dict[str, Any]], Awaitable[tuple[str, str]]],
) -> AsyncIterator[tuple[int, str, str]]:
    """分组并发，按请求顺序交回结果。任何其他工具都是前后两组之间的屏障。"""

    index = 0
    while index < len(calls):
        end = index
        while end < min(len(calls), index + READ_LIMIT) and calls[end].get("name") in PARALLEL_READS:
            end += 1
        if end <= index + 1:
            call_id, text = await execute(calls[index])
            yield index, call_id, text
            index += 1
            continue
        tasks = [asyncio.create_task(execute(call)) for call in calls[index:end]]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            # 取消、沙盒故障或资源保护错误不能让兄弟工具继续使用即将清理的工作区。
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for pos, (call_id, text) in enumerate(results, index):
            yield pos, call_id, text
        index = end


def repository_reader() -> dict[str, Any]:
    """固定提交的只读工具，不接受任意 Git 子命令或 ref。"""

    fields = {
        "path": {"type": "string"}, "query": {"type": "string"},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
    }
    actions = ["file", "search", "diff"]
    # 批内只允许单项读取，不能嵌套或由调用方覆盖提交、命令和并发上限。
    item = {"type": "object", "properties": {
        "action": {"type": "string", "enum": actions}, **fields,
    }, "required": ["action"], "additionalProperties": False}
    return {
        "type": "function", "name": "read_repository",
        "description": (
            "只读固定源提交，不含工作区改动。file 按路径读文件，search 按字面搜索，"
            "diff 查看相对固定目标的三点差异。offset 为零基行号，每页另有字节限制，"
            "请按返回的 next_offset 续读，值为 null 表示已读完。"
            "优先用 action=batch，仅使用 requests 里的参数，一次至多四个独立读取，结果按原顺序返回。"
        ),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": [*actions, "batch"]}, **fields,
            "requests": {"type": "array", "minItems": 1, "maxItems": READ_LIMIT, "items": item},
        }, "required": ["action"], "additionalProperties": False},
    }


def read_command(
    context: InvocationContext, args: dict[str, Any], *, full_review: bool = False,
) -> tuple[list[str], int, int]:
    """固定参数及字面路径，禁止外部 diff、文本转换、替换对象和自动联网取回。"""

    sha = context.event.current_snapshot.head_sha if context.event else context.schedule.head_sha
    target = context.review_target_sha
    action, path = args.get("action"), args.get("path", "")
    offset, limit = args.get("offset", 0), args.get("limit", 250)
    if type(offset) is not int or not 0 <= offset <= 100_000_000 or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("offset 或 limit 超出读取范围")
    if not isinstance(path, str) or "\\" in path or "\0" in path or (path and any(
        part in ("", "..", ".", ".git") for part in path.split("/")
    )):
        raise ValueError("path 必须为仓库内相对路径")
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", sha or ""):
        raise ValueError("没有固定的源提交")
    base = ["git", "--no-pager", "--no-replace-objects", "--literal-pathspecs", "-c", "core.fsmonitor=false"]
    if action == "file" and path:
        return base + ["cat-file", "blob", f"{sha}:{path}"], offset, limit
    paths = ["--", path] if path else ["--"]
    if action == "search":
        query = args.get("query")
        if not isinstance(query, str) or not 0 < len(query) <= 500 or "\0" in query:
            raise ValueError("query 需要 1 到 500 个字符")
        return base + ["grep", "--threads=1", "-n", "-I", "-F", "-e", query, sha, *paths], offset, limit
    if action == "diff" and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", target or ""):
        # 完整审核禁用相似度折叠，显式覆盖可能隐藏子模块变化的本地选项。
        options = ["--no-renames", "--ignore-submodules=none", "--submodule=short"] if full_review else []
        return base + ["diff", "--no-ext-diff", "--no-textconv", "--no-color", *options,
                       f"{target}...{sha}", *paths], offset, limit
    raise ValueError("请指定文件路径或检查本轮是否有固定目标提交")
