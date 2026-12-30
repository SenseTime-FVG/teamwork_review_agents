import assert from "node:assert/strict";
import test from "node:test";
import { presentRunLogs } from "../src/runLogPresentation.ts";
import { buildRunTimeline, filterTimeline, roundInfo, toolSummary } from "../src/runTimeline.ts";
import type { RunLog } from "../src/types.ts";

// 使用简化的真实事件顺序，特别保留响应和工具结果交错的情况。
function log(id: number, type: string, data: object = {}): RunLog {
  return { id, created_at: id + 100, event_type: type, payload: JSON.stringify(data), run_id: "run", stream: "stdout" };
}

function command(id: number, state: string, call_id: string, extra: object = {}) {
  return log(id, "item." + state, { item: { type: "command_execution", command: "git diff --check", call_id, ...extra } });
}

function reply(id: number, text: string) {
  return log(id, "item.completed", { item: { type: "agent_message", text } });
}

test("同一轮折叠请求进度，保留真实回复、独立完成的并行工具及全部原始记录", () => {
  const req = { request_round: 19, model: "model-A", provider_id: "provider" };
  const logs = [
    log(1, "run.runtime_ready"), log(2, "workspace.git.started"), log(3, "workspace.prepared"),
    log(4, "run.started"), log(5, "turn.started"), log(6, "model.request_started", req),
    log(7, "model.request_stage", { ...req, stage: "awaiting_headers" }),
    log(8, "model.request_first_event", req), log(9, "thread.started"),
    reply(10, "正在检查差异"), log(11, "model.request_completed", { ...req, elapsed_seconds: 30.708 }),
    command(12, "started", "a"), command(13, "started", "b"),
    command(14, "completed", "b", { exit_code: 1, aggregated_output: "失败详情" }),
    command(15, "completed", "a", { exit_code: 0 }),
    log(16, "model.request_started", { request_round: 20 }), reply(17, "最终结论"),
    log(18, "turn.completed"), log(19, "run.completed"), log(20, "workspace.cleanup.removed"),
  ];
  const timeline = buildRunTimeline(presentRunLogs(logs), "最终结论");
  assert.deepEqual(timeline.counts, { rounds: 2, agent: 2, tool: 2, issue: 1 });
  assert.equal(timeline.finalId, 17);
  assert.deepEqual(timeline.groups.map(g => g.kind), ["setup", "round", "round", "cleanup"]);
  const round = timeline.groups[1];
  assert.deepEqual(roundInfo(round), { model: "model-A", provider: "provider", elapsed: 30.708, progress: undefined, compacted: false, tools: 2 });
  assert.equal(round.requests.length, 5);
  assert.deepEqual(round.entries.map(m => m.id), [10, 12, 13]);
  assert.deepEqual(round.entries[1].sources.map(l => l.id), [12, 15]);
  assert.equal(round.entries[2].detail, "失败详情");
  assert.equal(round.entries[2].lastCreatedAt, 114);
  assert.equal(toolSummary(round.entries[1]).label, "检查差异");
  const all = filterTimeline(timeline.groups, "all");
  const retained = all.flatMap(g => [...g.requests, ...g.entries].flatMap(m => m.sources)).sort((a, b) => a.id - b.id);
  assert.deepEqual(retained, logs);
  assert.deepEqual(filterTimeline(all, "agent").map(g => [g.round, g.entries[0].body]), [[19, "正在检查差异"], [20, "最终结论"]]);
  assert.deepEqual(filterTimeline(all, "tool").flatMap(g => g.entries.map(m => m.id)), [12, 13]);
  assert.deepEqual(filterTimeline(all, "issue").flatMap(g => g.entries.map(m => m.id)), [13]);
});

test("轮前提醒属于下一轮，压缩细节随请求收起，重试时进度继续更新", () => {
  const req = { request_round: 2, model: "模型" };
  const logs = [
    log(1, "model.request_started", { request_round: 1 }), reply(2, "   "),
    log(3, "run.tool_round_limit_warning", req), log(4, "run.ci_diagnosis_report_only", req),
    log(5, "model.request_started", req), log(6, "context.compaction_started", req),
    log(7, "model.request_completed", { ...req, phase: "compaction", elapsed_seconds: 4 }),
    log(8, "context.compaction_usage"), log(9, "context.compacted", { ...req, summary: "已有进度" }),
    log(10, "model.request_stage", { ...req, stage: "awaiting_headers" }),
    log(11, "model.request_timed_out", req), log(12, "model.request_stage", { ...req, stage: "reading_response" }),
  ];
  const at = (end: number) => roundInfo(buildRunTimeline(presentRunLogs(logs.slice(0, end))).groups[1]);
  assert.equal(at(6).progress, "正在压缩上下文");
  assert.equal(at(9).elapsed, undefined);
  assert.equal(at(10).progress, "等待 HTTP 响应头");
  assert.equal(at(11).progress, undefined);
  assert.equal(at(12).progress, "读取响应内容");
  const { groups, counts } = buildRunTimeline(presentRunLogs(logs));
  assert.deepEqual(counts, { rounds: 2, agent: 0, tool: 0, issue: 2 });
  assert.equal(roundInfo(groups[1]).compacted, true);
  assert.deepEqual(groups[1].entries.map(m => m.id), [3, 4, 11]);
  assert.deepEqual(groups[1].requests.map(m => m.id), [5, 6, 7, 8, 9, 10, 12]);
});

test("无文字的请求不产生虚构回复，模型回退和压缩不增加轮数，警告可筛选", () => {
  const req = { request_round: 1, model: "old" };
  const logs = [
    log(1, "model.request_started", req),
    log(2, "model.request_stage", { ...req, stage: "awaiting_headers" }),
    log(3, "model.request_timed_out", req), log(4, "model.fallback", req),
    log(5, "model.request_completed", { ...req, phase: "compaction", elapsed_seconds: 8 }),
    log(6, "model.request_completed", { ...req, model: "new", elapsed_seconds: 5 }),
    command(7, "started", "cmd"),
  ];
  const live = buildRunTimeline(presentRunLogs(logs.slice(0, 2)));
  assert.equal(roundInfo(live.groups[0]).progress, "等待 HTTP 响应头");
  const { groups, counts, finalId } = buildRunTimeline(presentRunLogs(logs));
  assert.deepEqual(counts, { rounds: 1, agent: 0, tool: 1, issue: 1 });
  assert.equal(finalId, undefined);
  assert.equal(roundInfo(groups[0]).elapsed, 5);
  assert.equal(roundInfo(groups[0]).model, "new");
  assert.deepEqual(filterTimeline(groups, "agent"), []);
  assert.equal(filterTimeline(groups, "issue")[0].entries[0].eventType, "model.request_timed_out");
});

test("保留子 Agent 运行中的跳转入口，完成后不丢失关联与原始参数", () => {
  const item = { type: "mcp_tool_call", server: "teamwork_runtime", tool: "invoke_agent", call_id: "child" };
  const logs = [
    log(1, "item.started", { item: { ...item, arguments: { agent_name: "reviewer" } } }),
    log(2, "item.updated", { item: { ...item, linked_run: { run_id: "r1", agent_name: "reviewer" } } }),
    log(3, "item.completed", { item: { ...item, result: { ok: true } } }),
  ];
  for (const length of [2, 3]) {
    const messages = presentRunLogs(logs.slice(0, length));
    assert.equal(messages.length, 1);
    assert.equal(messages[0].linkedRunId, "r1");
    assert.equal(messages[0].linkedAgentName, "reviewer");
    assert.match(messages[0].body, /reviewer/);
    assert.equal(messages[0].sources.length, length);
  }
});

test("CLI 旧日志支持 item.id，无轮次时保留原序，命令失败没有退出码也能定位", () => {
  const req = { type: "command_execution", id: "tool_1", command: "rg -n hello" };
  const logs = [
    log(1, "response.created"), log(2, "item.started", { item: req }),
    log(3, "item.completed", { item: { ...req, status: "failed", error: "执行超时" } }),
    log(4, "item.completed", { item: { type: "reasoning", text: "分析摘要" } }),
    reply(5, "同一段说明"), reply(6, "同一段说明"),
  ];
  const { groups, counts, finalId } = buildRunTimeline(presentRunLogs(logs), "尚未出现的结论");
  assert.equal(finalId, undefined);
  assert.deepEqual(counts, { rounds: 0, agent: 2, tool: 1, issue: 1 });
  const [failed] = filterTimeline(groups, "issue")[0].entries;
  assert.equal(failed.detail, "执行超时");
  assert.equal(toolSummary(failed).label, "搜索代码");
  assert.deepEqual(filterTimeline(groups, "agent")[0].entries.map(m => m.id), [5, 6]);
});

test("同一调用 ID 在不同运行或重试中使用不会串联，独立调用和无标识日志不按同文去重", () => {
  const logs = [
    command(1, "started", "a"), { ...command(2, "completed", "a"), run_id: "other" },
    log(3, "model.request_started", { request_round: 1 }), command(4, "completed", "a"),
    log(5, "model.request_started", { request_round: 1 }), command(6, "completed", "a"),
    command(7, "completed", ""), command(8, "completed", ""),
  ];
  const messages = presentRunLogs(logs);
  assert.equal(messages.length, 8);
  assert.equal(buildRunTimeline(messages).counts.rounds, 2);
});

test("有脱敏标记时核对结束事件与可见文本，不替换日志原文，也不把工具前的说明当成最终回复", () => {
  const body = "检查 ******** 文件，结果为 ********。";
  const final = "检查 示例 文件，结果为 正常。";
  const logs = [reply(1, body), log(2, "model.request_completed", { request_round: 1 }), log(3, "turn.completed")];
  const timeline = buildRunTimeline(presentRunLogs(logs), final);
  assert.equal(timeline.finalId, 1);
  assert.equal(timeline.groups[0].entries[0].body, body);
  assert.equal(buildRunTimeline(presentRunLogs(logs.slice(0, 2)), final).finalId, undefined);
  assert.equal(buildRunTimeline(presentRunLogs(logs), "检查 其他 结果。").finalId, undefined);
  assert.equal(buildRunTimeline(presentRunLogs([reply(1, body), command(2, "completed", "a"), log(3, "turn.completed")]), final).finalId, undefined);
});

test("恢复名额排队不会覆盖已完成的推理耗时", () => {
  // 与实际持久化顺序一致，先完成请求，再恢复本地执行。
  const req = { request_round: 1, phase: "inference", model: "model-A" };
  const logs = [
    log(1, "model.request_completed", { ...req, elapsed_seconds: 12 }),
    log(2, "model.request_stage", { ...req, stage: "resume_queue" }),
    log(3, "model.request_stage", { ...req, stage: "local_resumed" }),
  ];
  const at = (end: number) => roundInfo(buildRunTimeline(presentRunLogs(logs.slice(0, end))).groups[0]);
  assert.equal(at(2).progress, "等待恢复本地执行");
  assert.equal(at(2).elapsed, 12);
  assert.equal(at(3).elapsed, 12);
});
