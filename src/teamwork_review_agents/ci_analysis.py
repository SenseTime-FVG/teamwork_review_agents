"""仅在查看详情时分析脱敏的 CI 历史，不参与门禁或结果复用。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from typing import Any

import yaml

from .config import PreflightConfig


# 只接受测试器的标准计时行，不保留用例参数、断言内容或绝对路径。
_COLOR = re.compile(r"\x1b\[[0-9;]*m")
_FILE = r"((?!/)[\w./@+-]{1,300})"
_PYTEST = re.compile(r"(\d{1,7}\.\d{1,6})s\s+(?:call|setup|teardown)\s+" + _FILE + r"(?=::|$)")
_BUN_FILE = re.compile(_FILE + r":")
_BUN_TIME = re.compile(r"\[(\d{1,7}(?:\.\d{1,6})?)\s*(ms|s)\]$")
_SHARD = re.compile(r"--shard=(\d{1,5})/(\d{1,5}): running \d+/\d+ test files?")
_TOTAL = re.compile(r"Ran \d+ tests? across (\d{1,7}) files?\. ")
_MAX_LINE = 2048
_MAX_FILES = 8192
_MAX_SHARDS = 128


def _lines(chunks: Iterable[str]) -> Iterator[str]:
    """还原跨块行，丢弃整条超长行，避免把其中的残片误判为测试结果。"""

    tail = ""
    for chunk in chunks:
        parts = chunk.split("\n")
        parts[0] = tail + parts[0]
        tail = parts.pop()[:_MAX_LINE + 1]
        for line in parts:
            if len(line) <= _MAX_LINE:
                yield _COLOR.sub("", line).strip()
    if tail and len(tail) <= _MAX_LINE:
        yield _COLOR.sub("", tail).strip()


def analyze_test_timings(chunks: Iterable[str], steps: set[str]) -> dict[str, Any]:
    """按测试器汇总行记录分片实际耗时，文件耗时只累计明确报告的样本。"""

    shards: list[dict[str, Any]] = []
    files: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    partial = False
    # 每批完整行在开头标注并行步骤，交错打印时各自保留当前分片和文件。
    step = ""
    pending: dict[str, tuple[int, int]] = {}
    paths: dict[str, str] = {}

    def add_sample(kind: str, path: str, seconds: float) -> None:
        """限制聚合表大小，详情只返回累计耗时最长的十个文件。"""

        nonlocal partial
        if path.startswith("/") or ".." in path.split("/") or seconds <= 0:
            return
        # 将慢文件关联回分片，避免不同步骤的同名文件被合计。
        current = pending.get(step) if kind == "Bun" else None
        shard = f"{current[0]}/{current[1]}" if current else ""
        key = (kind, path, step, shard)
        if len(files) >= _MAX_FILES and key not in files:
            partial = True
            return
        item = files.setdefault(key, {
            "kind": kind, "path": path, "step": step, "shard": shard, "seconds": 0.0, "samples": 0,
        })
        item["seconds"] += seconds
        item["samples"] += 1

    for line in _lines(chunks):
        if not line:
            continue
        if line.startswith("["):
            label, sep, body = line[1:].partition("] ")
            if sep and label in steps:
                step, line = label, body
        if line.startswith("bun test "):
            pending.pop(step, None)
            paths.pop(step, None)
        elif match := _SHARD.fullmatch(line):
            index, total = map(int, match.groups())
            pending.pop(step, None)
            if 1 <= index <= total:
                pending[step] = (index, total)
            paths.pop(step, None)
        elif line.startswith("Ran ") and (summary := _TOTAL.match(line)):
            shard = pending.pop(step, None)
            paths.pop(step, None)
            if shard and (timing := _BUN_TIME.search(line, summary.end())):
                if len(shards) >= _MAX_SHARDS:
                    partial = True
                    continue
                seconds = float(timing[1]) / (1000 if timing[2] == "ms" else 1)
                shards.append({"index": shard[0], "total": shard[1], "seconds": seconds,
                               "files": int(summary[1]), "step": step})
        elif line.endswith((".ts:", ".tsx:", ".js:", ".jsx:", ".cts:", ".mts:", ".cjs:", ".mjs:")):
            # 遇到无法识别的文件头时也必须清空上一文件，避免错记耗时。
            paths.pop(step, None)
            if header := _BUN_FILE.fullmatch(line):
                paths[step] = header[1].removeprefix("./")
        elif line.startswith(("(pass)", "(fail)")) and step in paths:
            if timing := _BUN_TIME.search(line):
                seconds = float(timing[1]) / (1000 if timing[2] == "ms" else 1)
                add_sample("Bun", paths[step], seconds)
        elif match := _PYTEST.match(line):
            add_sample("pytest", match[2].removeprefix("./"), float(match[1]))

    if not files and not shards:
        return {}
    slow = sorted(files.values(), key=lambda item: -item["seconds"])[:10]
    return {"shards": shards, "slow_files": slow, "partial": partial}


def config_change_reason(repository_id: str, contents: list[str]) -> str:
    """只比较历史中可确认的执行参数，历史不完整时不推测具体变更。"""

    def preflight(content: str) -> dict[str, Any]:
        """提取当前仓库的脱敏配置，不向前端发送配置值。"""

        config = yaml.safe_load(content)
        stored = next(repo["preflight"] for repo in config["repositories"] if repo["id"] == repository_id)
        # 历史配置可能省略默认值，比较规范化后的配置，避免把补齐默认值当作改动。
        return PreflightConfig.model_validate(stored).model_dump()

    try:
        before, after = map(preflight, contents)
    except (yaml.YAMLError, KeyError, TypeError, ValueError, StopIteration, RecursionError):
        return "no_match"
    if before["environment"] != after["environment"]:
        return "environment_changed"
    if any(before[key] != after[key] for key in ("steps", "prepare_steps")):
        return "steps_changed"
    if any(before[key] != after[key] for key in (
        "timeout_seconds", "cache_enabled", "snapshot_enabled", "snapshot_paths", "snapshot_inputs",
        "runtime_cache_paths", "runtime_cache_inputs", "parallel_enabled", "max_parallel_steps", "fail_fast",
        "max_output_bytes", "status_context",
    )):
        return "settings_changed"
    return "no_match"
