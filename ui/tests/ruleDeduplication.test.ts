// 校验规则选择器与兼容配置的双向转换、列表摘要和事件结论。
import assert from "node:assert/strict";
import test from "node:test";
import { dedupLabels, dedupSelection, dedupSetting } from "../src/ruleDeduplication.ts";
import { eventStatusPresentation } from "../src/eventStatusPresentation.ts";
import type { EventRecord } from "../src/types.ts";

test("三个维度可混用，原布尔开关保持单轮语义", () => {
  for (const mode of [false, true, "across_scans"] as const) {
    assert.equal(dedupSetting(dedupSelection(mode)), mode);
  }
  const empty = { name: "review", agents: [], events: [] };
  assert.deepEqual(dedupLabels(empty), ["逐事件触发"]);
  assert.deepEqual(dedupLabels({ ...empty, deduplicate_per_scan: "across_scans",
    deduplicate_source_branch_per_scan: false, deduplicate_target_branch_per_scan: true }),
    ["MR / PR 跨轮去重", "目标分支 单轮去重"]);
});

test("跨轮合并可在未触发筛选中识别", () => {
  const result = eventStatusPresentation({ status: "unmatched", unmatched_reason: "cross_scan_deduplicated" } as EventRecord);
  assert.equal(result.label, "已去重");
  assert.match(result.details!, /排队期间/);
});
