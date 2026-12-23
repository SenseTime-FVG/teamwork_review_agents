import assert from "node:assert/strict";
import test from "node:test";
import { agentPhases, agentTimingLive, agentTotalDuration, contextUsage, eventDuration, eventTimingLive } from "../src/agentPerformance.ts";
import type { AgentPerformance } from "../src/types.ts";

// 用两个不同窗口的比例验证最近一次和峰值不会混用。
const report: AgentPerformance = {
  seconds: { inference: 2.12, startup: 0.004, tools: 12 },
  requests: { inference: 3, compaction: 0 }, tool_calls: 2,
  latest_context: { input_tokens: 70000, window_tokens: 350000 }, peak_utilization: 0.624,
};

test("耗时按运行顺序展示并跳过缺失阶段", () => {
  const phases = agentPhases(report);
  assert.deepEqual(phases.map(item => item.key), ["startup", "inference", "tools"]);
  assert.equal(phases[0].duration, "< 0.01 秒");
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
  assert.equal(agentTotalDuration(run, 9), "0 秒");
  assert.equal(agentTotalDuration(run, 69.9), "59 秒");
  assert.equal(agentTotalDuration(run, 70.9), "1 分 0 秒");
  const ended = { ...run, finished_at: 744.31 };
  assert.equal(agentTimingLive(ended), false);
  assert.equal(agentTotalDuration(ended, 750), "12 分 14.31 秒");
  assert.equal(agentTotalDuration({ ...ended, status: "completed" }, 1000), "12 分 14.31 秒");
  assert.equal(agentTotalDuration({ ...run, status: "failed" }, 1000), "—");
});

test("分钟和小时边界按百分之一秒进位", () => {
  const run = { status: "completed", started_at: 0 };
  assert.equal(agentTotalDuration({ ...run, finished_at: 59.999 }, 100), "1 分 0 秒");
  assert.equal(agentTotalDuration({ ...run, finished_at: 3599.999 }, 4000), "1 小时 0 分 0 秒");
  assert.equal(agentTotalDuration({ ...run, finished_at: 3661.25 }, 4000), "1 小时 1 分 1.25 秒");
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

test("单轮实测和峰值分开，历史数据缺失时不显示利用率", () => {
  assert.deepEqual(contextUsage(report), {
    ratio: 0.2, tokens: "70,000 / 350,000 Token", latest: "20.0%", peak: "62.4%",
  });
  assert.equal(contextUsage({ ...report, latest_context: null }), null);
});
