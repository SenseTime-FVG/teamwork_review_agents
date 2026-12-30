"""根据本次尝试的运行事件划分互斥阶段，不在任务执行路径上增加计时写入。"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
from typing import Any


def agent_performance(connection: sqlite3.Connection, run: sqlite3.Row) -> dict[str, Any] | None:
    """按运行索引读取时间点，仅取模型和快照的元数据，不加载工具正文。"""

    start = run["started_at"]
    if start is None:
        return None
    end = max(start, run["finished_at"] or time.time())
    rows = connection.execute(
        """
        SELECT created_at, event_type,
               CASE WHEN event_type IN ('model.request_stage', 'model.request_completed', 'workspace.prepared', 'run.queue')
                    THEN payload END
        FROM run_logs WHERE run_id = ? AND created_at BETWEEN ? AND ?
            AND event_type IN (
                'run.runtime_ready', 'workspace.git.started', 'workspace.snapshot.lookup',
                'workspace.prepare.started', 'workspace.python.check_started', 'workspace.prepared',
                'run.started', 'run.queue', 'model.request_stage', 'model.request_completed',
                'model.request_timed_out', 'model.attempt_failed', 'item.started', 'item.completed'
            )
        ORDER BY id
        """, (run["run_id"], start, end),
    )
    seconds: dict[str, float] = defaultdict(float)
    # 等待原因是启动阶段的明细，不额外累加进总用时。
    waits: dict[str, float] = defaultdict(float)
    waiting = None
    queued_at = start
    current = "startup"
    since = start
    snapshot = None
    latest = None
    peak = None
    tool_calls = 0
    active_tools = 0
    requests = {"inference": 0, "compaction": 0}

    def switch(phase: str, at: float) -> None:
        """按时间线切分，子 Agent 等待归属调用它的工具，避免重复累加。"""

        nonlocal current, since
        at = max(since, at)
        seconds[current] += at - since
        current, since = phase, at

    for at, kind, raw in rows:
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            # 缺少结构化诊断的旧记录仍可展示其他阶段。
            data = {}
        if not isinstance(data, dict):
            data = {}
        if kind == "run.queue":
            if waiting:
                waits[waiting] += max(0, at - queued_at)
            waiting = data.get("reason") if isinstance(data.get("reason"), str) else None
            queued_at = at
        elif kind in {"run.runtime_ready", "workspace.git.started"}:
            switch("workspace", at)
        elif kind in {"workspace.snapshot.lookup", "workspace.prepare.started", "workspace.python.check_started"}:
            switch("dependencies", at)
        elif kind == "workspace.prepared":
            snapshot = data.get("snapshot_status")
            switch("other", at)
        elif kind == "run.started":
            switch("other", at)
        elif kind == "model.request_stage":
            # 提供方并发排队单列，扣除后才是实际模型请求耗时。
            if data.get("stage") in {"model_queue", "provider_queue", "resume_queue"}:
                switch(data["stage"], at)
            elif data.get("stage") == "local_resumed":
                switch("other", at)
            elif data.get("stage") == "client_preparation":
                switch("compaction" if data.get("phase") == "compaction" else "inference", at)
        elif kind in {"model.request_completed", "model.request_timed_out", "model.attempt_failed"}:
            switch("other", at)
            if kind != "model.request_completed":
                continue
            phase = "compaction" if data.get("phase") == "compaction" else "inference"
            requests[phase] += 1
            tokens, window = data.get("input_tokens"), data.get("context_window_tokens")
            if phase == "inference" and type(tokens) is int and type(window) is int and tokens > 0 and window > 0:
                latest = {"input_tokens": tokens, "window_tokens": window}
                peak = max(peak or 0, tokens / window)
        elif kind == "item.started":
            tool_calls += 1
            active_tools += 1
            switch("tools", at)
        elif kind == "item.completed" and current == "tools":
            # 同一批的重叠时间只计算一次，最后一个工具返回后才结束该阶段。
            active_tools -= 1
            if not active_tools:
                switch("other", at)
    if waiting:
        waits[waiting] += max(0, end - queued_at)
    if not seconds and not waits:
        # 日志过期时不把整段耗时误报为排队。
        return None
    switch("other", end)
    return {
        "seconds": {key: round(value, 3) for key, value in seconds.items()},
        "queue_breakdown": {key: round(value, 3) for key, value in waits.items() if value > 0},
        "snapshot_status": snapshot, "requests": requests, "tool_calls": tool_calls,
        "latest_context": latest, "peak_utilization": peak,
    }
