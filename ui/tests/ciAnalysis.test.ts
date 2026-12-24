import assert from "node:assert/strict";
import test from "node:test";
import { ciExecutionSummary, ciReason } from "../src/ciAnalysis.ts";
import type { PreflightRunDetail } from "../src/types.ts";

// 多事件共用一条 CI 时，卡片解释各自的决策，详情保留首次执行的原因。
test("原始执行和后续复用分开显示", () => {
  const linked_events = [0, true, 1].map(reused => ({ reused })) as PreflightRunDetail["linked_events"];
  assert.equal(ciReason("reused"), "源提交与 CI 执行配置匹配");
  assert.equal(ciExecutionSummary({ reuse_reason: "environment_changed", linked_events }),
    "执行原因 · CI 环境变量有变更　·　已被 2 个事件复用");
  assert.equal(ciExecutionSummary({ linked_events: [] }), "");
  assert.equal(ciReason("unknown"), "");
});
