import assert from "node:assert/strict";
import test from "node:test";
import { agentPhases, contextUsage } from "../src/agentPerformance.ts";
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

test("单轮实测和峰值分开，历史数据缺失时不显示利用率", () => {
  assert.deepEqual(contextUsage(report), {
    ratio: 0.2, tokens: "70,000 / 350,000 Token", latest: "20.0%", peak: "62.4%",
  });
  assert.equal(contextUsage({ ...report, latest_context: null }), null);
});
