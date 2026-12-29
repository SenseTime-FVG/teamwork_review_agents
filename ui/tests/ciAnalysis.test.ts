import assert from "node:assert/strict";
import test from "node:test";
import { ciExecutionSummary, ciReason, rerunCandidate } from "../src/ciAnalysis.ts";
import type { EventDetailRecord, PreflightRunDetail } from "../src/types.ts";

// 多事件共用一条 CI 时，卡片解释各自的决策，详情保留首次执行的原因。
test("原始执行和后续复用分开显示", () => {
  const linked_events = [0, true, 1].map(reused => ({ reused })) as PreflightRunDetail["linked_events"];
  assert.equal(ciReason("reused"), "源提交与 CI 执行配置匹配");
  assert.equal(ciExecutionSummary({ reuse_reason: "environment_changed", linked_events }),
    "执行原因 · CI 环境变量有变更　·　已被 2 个事件复用");
  assert.equal(ciExecutionSummary({ linked_events: [] }), "");
  assert.equal(ciReason("unknown"), "");
});

test("当前事件复用失败记录也能重跑，执行中、等待诊断或自动重试时不重复提交", () => {
  const event = { status: "completed", preflight: { run_id: "old", status: "failure", reused: true } } as EventDetailRecord;
  assert.equal(rerunCandidate(event)?.run_id, "old");
  assert.equal(ciReason("forced"), "手动强制重跑，未复用历史结果");
  assert.equal(rerunCandidate({ ...event, status: "processing" }), null);
  assert.equal(rerunCandidate({ ...event, status: "failed", retry_pending: true }), null);
  assert.equal(rerunCandidate({ ...event, preflight: null }), null);
  for (const status of ["running", "waiting_for_space", "superseded"] as const) {
    assert.equal(rerunCandidate({ ...event, preflight: { ...event.preflight!, status } }), null);
  }
  for (const diagnosis_status of ["queued", "running"] as const) {
    assert.equal(rerunCandidate({ ...event, preflight: { ...event.preflight!, diagnosis_status } }), null);
  }
});
