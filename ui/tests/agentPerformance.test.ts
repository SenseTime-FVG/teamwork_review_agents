import assert from "node:assert/strict";
import test from "node:test";
import { capacityLabel, agentPhases, executionPhaseLabel, agentTimingLive, totalDuration, contextUsage, eventDuration, eventTimeline, eventTimingLive, shouldRefreshEventDetail, splitDuration, queueReasonLabel } from "../src/agentPerformance.ts";
import type { AgentPerformance, EventDetailRecord, EventPreflightSummary } from "../src/types.ts";

// 用两个不同窗口的比例验证最近一次和峰值不会混用。
const report: AgentPerformance = {
  seconds: { inference: 2.12, startup: 0.004, tools: 12 },
  requests: { inference: 3, compaction: 0 }, tool_calls: 2,
  latest_context: { input_tokens: 70000, window_tokens: 350000 }, peak_utilization: 0.624,
};

test("模型排队、推理和等待恢复分别计时，终态隐藏执行阶段", () => {
  // 等待名额不计入推理时间。
  const phases = agentPhases({ ...report, seconds: { model_queue: 1, inference: 2, resume_queue: 1 } });
  assert.deepEqual(phases.map(item => item.share), ["25.0%", "50.0%", "25.0%"]);
  assert.equal(executionPhaseLabel({ status: "running", execution_phase: "resuming" }), "等待恢复本地执行");
  assert.equal(executionPhaseLabel({ status: "completed", execution_phase: "local" }), null);
  assert.match(queueReasonLabel("active_concurrency")!, /活跃/);
});

test("耗时按运行顺序展示并跳过缺失阶段", () => {
  const phases = agentPhases(report);
  assert.deepEqual(phases.map(item => item.key), ["startup", "inference", "tools"]);
  assert.equal(phases[0].duration, "< 0.01 秒");
});

test("队列让行说明与历史等待明细共用文案，不重复累计启动时间", () => {
  // 排队原因属于初始化内部的耗时。
  assert.match(queueReasonLabel("source_priority")!, /新提交/);
  assert.match(queueReasonLabel("aged_priority")!, /等待较久/);
  assert.deepEqual(agentPhases({ ...report, queue_breakdown: { global_concurrency: 0.002 } }), agentPhases(report));
});

// 使用同一批运行明细，检查横条宽度不受文字占比四舍五入影响。
test("长阶段显示分秒，极短阶段保留占比提示", () => {
  const phases = agentPhases({ ...report, seconds: {
    startup: 0.21, workspace: 36.74, dependencies: 5.79, provider_queue: 0.06,
    inference: 533.91, tools: 156.41, other: 1.19,
  } });
  assert.deepEqual(phases.map(item => item.share), ["< 0.1%", "5.0%", "0.8%", "< 0.1%", "72.7%", "21.3%", "0.2%"]);
  assert.equal(phases[4].duration, "8 分 53.91 秒");
  assert.equal(phases[5].duration, "2 分 36.41 秒");
  assert.ok(Math.abs(phases.reduce((sum, item) => sum + item.percent, 0) - 100) < 1e-8);
});

test("没有记录或总采样为零时不虚构占比", () => {
  assert.deepEqual(agentPhases({ ...report, seconds: {} }), []);
  const [phase] = agentPhases({ ...report, seconds: { startup: 0 } });
  assert.equal(phase.duration, "0 秒");
  assert.equal(phase.percent, 0);
  assert.equal(phase.share, "—");
});

// 总计时与阶段数据是否已到达无关，结束时间优先于尚未刷新的状态。
test("排队到运行按当前时间计时，结束后固定为本次起止时间差", () => {
  const run = { status: "running", started_at: 10 };
  for (const status of ["queued", "preparing", "running"]) {
    assert.equal(agentTimingLive({ ...run, status }), true);
  }
  assert.equal(totalDuration(run, 9), "0 秒");
  assert.equal(totalDuration(run, 69.9), "59 秒");
  assert.equal(totalDuration(run, 70.9), "1 分 0 秒");
  const ended = { ...run, finished_at: 744.31 };
  assert.equal(agentTimingLive(ended), false);
  assert.equal(totalDuration(ended, 750), "12 分 14.31 秒");
  assert.equal(totalDuration({ ...ended, status: "completed" }, 1000), "12 分 14.31 秒");
  assert.equal(totalDuration({ ...run, status: "failed" }, 1000), "—");
});

test("分钟和小时边界按百分之一秒进位", () => {
  const run = { status: "completed", started_at: 0 };
  assert.equal(totalDuration({ ...run, finished_at: 59.999 }, 100), "1 分 0 秒");
  assert.equal(totalDuration({ ...run, finished_at: 3599.999 }, 4000), "1 小时 0 分 0 秒");
  assert.equal(totalDuration({ ...run, finished_at: 3661.25 }, 4000), "1 小时 1 分 1.25 秒");
});

// 等待调度的 Agent 可能已有入队时间，不能把它当作正在执行。
test("事件卡片跳过排队、缺少起止时间和等待空间的记录", () => {
  for (const run of [
    { status: "queued", started_at: 10 }, { status: "waiting_for_space", started_at: 10 },
    { status: "running" }, { status: "completed", started_at: 10 }, { status: "failure", finished_at: 20 },
  ]) {
    assert.equal(eventTimingLive(run), false);
    assert.equal(eventDuration(run, 100), "—");
  }
});

test("事件耗时按整秒递增，结束后固定并使用原运行时间", () => {
  const run = { status: "running", started_at: 10 };
  assert.equal(eventTimingLive({ ...run, status: "preparing" }), true);
  assert.equal(eventDuration(run, 69.9), "59 秒");
  assert.equal(eventDuration(run, 70.9), "1 分 0 秒");
  const ended = { ...run, finished_at: 455.46 };
  assert.equal(eventTimingLive(ended), false);
  assert.equal(eventDuration(ended, 500), "7 分 25 秒");
  const reused = { ...ended, status: "success", reused: 1, linked_at: 900 };
  assert.equal(eventDuration(reused, 1100), "7 分 25 秒");
  assert.equal(eventDuration({ ...ended, finished_at: 10.4 }, 2000), "< 1 秒");
});

// 新 Agent 从入队开始计时，准备及模型执行期间保持已结算的排队时长。
test("Agent 排队、准备和运行计时互斥，排队取消时执行耗时为零", () => {
  const queued = { status: "queued", started_at: 10, queue_started_at: 10, queue_only_seconds: 0 };
  assert.equal(eventTimingLive(queued), true);
  assert.deepEqual(splitDuration(queued, 20.2), { execution: "0 秒", queue: "10 秒" });
  const cancelled = { ...queued, status: "cancelled", finished_at: 24 };
  assert.equal(eventTimingLive(cancelled), false);
  assert.deepEqual(splitDuration(cancelled, 800), { execution: "0 秒", queue: "14 秒" });
  const preparing = { ...queued, status: "preparing", queue_started_at: null, queue_only_seconds: 14 };
  assert.deepEqual(splitDuration(preparing, 32), { execution: "8 秒", queue: "14 秒" });
  assert.deepEqual(splitDuration({ ...preparing, status: "running" }, 84), { execution: "1 分 0 秒", queue: "14 秒" });
});

test("CI 多次排队时只累加当前区间，恢复后停止排队计时", () => {
  const waiting = { status: "running", started_at: 10, queue_only_seconds: 15, queue_started_at: 29 };
  assert.deepEqual(splitDuration(waiting, 32), { execution: "4 秒", queue: "18 秒" });
  assert.deepEqual(splitDuration(waiting, 34), { execution: "4 秒", queue: "20 秒" });
  const resumed = { ...waiting, queue_only_seconds: 20, queue_started_at: null };
  assert.deepEqual(splitDuration(resumed, 42), { execution: "12 秒", queue: "20 秒" });
  assert.deepEqual(splitDuration({ ...resumed, finished_at: 43 }, 100), { execution: "13 秒", queue: "20 秒" });
});

test("历史 CI 复用原始记录，仅有命令累计排队或无可靠时间时保留总耗时", () => {
  const original = { status: "success", started_at: 100, finished_at: 939.964194, queue_seconds: 730 };
  const reused = { ...original, queue_only_seconds: 285.230234, linked_at: 2000, reused: true };
  assert.deepEqual(splitDuration(reused, 3000), { execution: "9 分 15 秒", queue: "4 分 45 秒" });
  assert.equal(splitDuration(original, 3000), null);
  assert.equal(eventDuration(original, 3000), "13 分 59 秒");
  assert.equal(splitDuration({ ...original, queue_only_seconds: null }, 3000), null);
  assert.equal(splitDuration({ ...reused, finished_at: null }, 3000), null);
  assert.equal(splitDuration({ ...reused, started_at: null }, 3000), null);
});

test("无排队、极短等待和客户端时钟滞后都不会显示负耗时", () => {
  const run = { status: "running", started_at: 10, queue_only_seconds: 0 };
  assert.deepEqual(splitDuration(run, 9), { execution: "0 秒", queue: "0 秒" });
  assert.deepEqual(splitDuration(run, 11), { execution: "1 秒", queue: "0 秒" });
  assert.deepEqual(splitDuration({ ...run, queue_only_seconds: 0.2 }, 10.7), { execution: "< 1 秒", queue: "< 1 秒" });
});

// 用相对秒模拟平台先发生、TRA 后入库、并发任务结束后再写回事件状态。
const event = {
  status: "completed", created_at: 100, updated_at: 1200, occurred_at: "2025-01-01T00:00:00Z",
  dispatches: [], agent_runs: [], preflights: [],
} as EventDetailRecord;
const ci = { run_id: "ci", status: "success", started_at: 136, finished_at: 714, reused: false } as EventPreflightSummary;
const child = { run_id: "child", run_status: "completed", started_at: 872, finished_at: 1160 } as EventDetailRecord["agent_runs"][number];

test("从发现事件到最晚任务结束，并行、嵌套和重复记录均不累加", () => {
  const timeline = eventTimeline({
    ...event, preflights: [ci],
    dispatches: [{ idempotency_key: "a", rule_name: "test", agent_name: "root", created_at: 714,
      run_id: "root", run_status: "completed", started_at: 714, finished_at: 1100 }],
    agent_runs: [child, { ...child, run_id: "root", finished_at: 1100 }],
  });
  assert.equal(timeline.finished_at, 1160);
  assert.equal(totalDuration(timeline, 9999), "17 分 40 秒");
  assert.equal(eventTimeline({ ...event, preflights: [ci], agent_runs: [{ ...child, finished_at: 500 }] }).finished_at, 714);
});

test("排队、磁盘等待、重试等待和仍有子任务执行时不停表", () => {
  for (const detail of [
    ...["pending", "processing", "triggered", "waiting_for_space"].map(status => ({ ...event, status })),
    { ...event, status: "failed", retry_pending: true },
    { ...event, preflights: [{ ...ci, status: "running" as const, finished_at: null }] },
    { ...event, agent_runs: [{ ...child, run_status: "running", finished_at: null }] },
  ]) {
    const timeline = eventTimeline(detail);
    assert.equal(timeline.finished_at, null);
    assert.equal(totalDuration(timeline, 161), "1 分 1 秒");
  }
  const done = eventTimeline({ ...event, status: "failed", retry_pending: false, agent_runs: [child] });
  assert.equal(totalDuration(done, 9999), "17 分 40 秒");
});

test("复用 CI 不追溯旧任务，诊断只计入它所在的事件处理时段", () => {
  const reused = { ...ci, reused: true, diagnosis_status: "running", diagnosis_created_at: 800 };
  assert.equal(eventTimeline({ ...event, preflights: [reused] }).finished_at, null);
  const diagnosis = { ...reused, diagnosis_status: "completed", diagnosis_finished_at: 850 };
  assert.equal(eventTimeline({ ...event, preflights: [diagnosis] }).finished_at, 850);
  assert.equal(eventTimeline({ ...event, created_at: 900, preflights: [diagnosis] }).finished_at, 1200);
  const original = { ...ci, diagnosis_status: "running", diagnosis_created_at: 1400 };
  assert.equal(eventTimeline({ ...event, preflights: [original] }).finished_at, 714);
  assert.equal(eventTimeline({ ...event, preflight: ci, preflights: undefined }).finished_at, 714);
});

test("复用记录的诊断独立刷新，旧事件耗时在原结束时间停表", () => {
  // 关联诊断在当前事件结束之后才开始，兼容旧版单条数据。
  const check = { ...ci, status: "failure" as const, reused: true, diagnosis_created_at: 1400 };
  for (const diagnosis_status of ["queued", "running", "completed", "failed", "timed_out", "skipped", "cancelled", null] as const) {
    const preflight = { ...check, diagnosis_status };
    const live = diagnosis_status === "queued" || diagnosis_status === "running";
    const detail = { ...event, preflights: [ci, preflight] };
    assert.equal(shouldRefreshEventDetail(detail), live);
    assert.equal(shouldRefreshEventDetail({ ...event, preflights: undefined, preflight }), live);
    assert.equal(eventTimeline(detail).finished_at, 714);
  }
  assert.equal(shouldRefreshEventDetail({ ...event, retry_pending: true }), true);
});

test("未触发、取消和缺失执行记录按结算时间收尾，时间不可信时留空", () => {
  for (const status of ["unmatched", "cancelled", "completed"]) {
    assert.equal(eventTimeline({ ...event, status }).finished_at, event.updated_at);
  }
  assert.equal(totalDuration(eventTimeline({ ...event, updated_at: 99 }), 2000), "—");
});

test("单轮实测和峰值分开，历史数据缺失时不显示利用率", () => {
  assert.deepEqual(contextUsage(report), {
    ratio: 0.2, tokens: "70,000 / 350,000 Token", latest: "20.0%", peak: "62.4%",
  });
  assert.equal(contextUsage({ ...report, latest_context: null }), null);
});

// 状态栏区分稳定期和真正降档，排队文案与历史记录兼容。
test("动态并发区分观察、内存暂停和渐进恢复", () => {
  const sample = { reason: "host_idle", limit: 8, target: 4, target_reason: "host_cpu", maximum: 8 };
  assert.equal(capacityLabel(sample), "CPU 限制，正在观察");
  assert.equal(capacityLabel({ ...sample, limit: 0, target: 0, reason: "host_critical" }), "内存压力过高，暂停新任务");
  assert.equal(capacityLabel({ ...sample, limit: 0, reason: "host_recovering" }), "暂停新任务，等待内存稳定");
  assert.equal(capacityLabel({ ...sample, limit: 2, reason: "host_recovering" }), "等待负载稳定，逐步恢复");
  assert.equal(capacityLabel({ ...sample, limit: 4, maximum: 4, reason: "host_cpu" }), "负载允许使用全部名额");
  assert.equal(queueReasonLabel("host_memory"), "整机可用内存偏低");
});
