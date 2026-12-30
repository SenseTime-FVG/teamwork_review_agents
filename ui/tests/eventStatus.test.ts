import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  EVENT_STATUS_FILTER_OPTIONS, EVENT_STATUS_OPTIONS, eventQueryStatuses, eventStatusPresentation, selectEventStatuses,
} from "../src/eventStatusPresentation.ts";
import { overviewQuery } from "../src/overviewScope.ts";
import type { EventRecord } from "../src/types.ts";

// 只提供本展示函数读取的字段，不构造与状态无关的网络响应数据。
const record = (values: Partial<EventRecord>): EventRecord => ({ status: "processing", trigger_count: 0, ...values } as EventRecord);

test("排除未触发与普通多选互斥，可以清空，其他筛选变化时保留快捷项", () => {
  // 全部状态由多选控件自动插在第一位，快捷项紧跟其后。
  const shortcut = EVENT_STATUS_FILTER_OPTIONS[0];
  assert.equal(shortcut.label, "排除未触发");
  assert.deepEqual(EVENT_STATUS_FILTER_OPTIONS.slice(1), EVENT_STATUS_OPTIONS);
  const prior = ["unmatched", "failed"];
  const selected = selectEventStatuses(prior, [...prior, shortcut.value]);
  assert.deepEqual(selected, [shortcut.value]);
  assert.deepEqual(selectEventStatuses(selected, selected), selected);
  assert.deepEqual(selectEventStatuses(selected, []), []);
  assert.deepEqual(selectEventStatuses(selected, [...selected, "unmatched"]), ["unmatched"]);
  assert.deepEqual(selectEventStatuses(["unmatched"], prior), prior);
  assert.deepEqual(eventQueryStatuses(prior), prior);
  assert.deepEqual(eventQueryStatuses([]), []);
});

test("排除未触发按真实状态请求整页，排队去重隐藏，CI 通过后去重保留", () => {
  // 同一批查询条件须同时用于列表和总数，不能在取回一页后再隐藏记录。
  const statuses = eventQueryStatuses([EVENT_STATUS_FILTER_OPTIONS[0].value]);
  const query = new URLSearchParams(overviewQuery({
    repositoryId: "demo", number: "547", status: "", statuses, limit: 10, page: 2,
    sortBy: "occurred_at", sortDirection: "desc",
  }, "", true));
  assert.deepEqual(query.getAll("status"), [
    "pending", "waiting_for_space", "processing", "triggered", "completed", "failed", "cancelled",
  ]);
  assert.equal(query.get("repository_id"), "demo");
  assert.equal(query.get("number"), "547");
  assert.equal(query.get("page"), "2");
  assert.equal(query.get("limit"), "10");
});

test("磁盘不足显示等待而不是失败，并可单独筛选", () => {
  const result = eventStatusPresentation(record({ status: "waiting_for_space", preflight_status: "waiting_for_space", error: "磁盘空间不足" }));
  assert.equal(result.label, "等待磁盘空间恢复");
  assert.equal(result.visualStatus, "queued");
  assert.equal(result.details, "磁盘空间不足");
  assert.ok(EVENT_STATUS_OPTIONS.some(option => option.value === "waiting_for_space"));
});

test("处理中与是否开始本地 CI 无关，筛选保持同名", () => {
  for (const preflight_status of [null, "running", "success", "failure"] as const) {
    const result = eventStatusPresentation(record({ preflight_status }));
    assert.equal(result.label, "处理中");
    assert.equal(result.visualStatus, "processing");
  }
  assert.equal(EVENT_STATUS_OPTIONS.find(item => item.value === "processing")?.label, "处理中");
  const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
  assert.match(app, /statuses=\{EVENT_STATUS_FILTER_OPTIONS\}/);
  assert.doesNotMatch(app, /规则匹配中|本地 CI 中/);
});

test("CI 未通过等终态仍展示真实门禁结论", () => {
  const failure = eventStatusPresentation(record({ status: "completed", preflight_status: "failure", preflight_failed_step: "tests" }));
  assert.equal(failure.label, "本地 CI 未通过");
  assert.equal(failure.visualStatus, "failed");
  assert.equal(failure.details, "失败步骤：tests");
  assert.equal(eventStatusPresentation(record({ status: "completed", preflight_status: "timed_out" })).label, "本地 CI 超时");
  assert.equal(eventStatusPresentation(record({ status: "failed", preflight_status: "error" })).label, "本地 CI 异常");
  assert.equal(eventStatusPresentation(record({ status: "completed", preflight_status: "success", trigger_count: 1 })).label, "已处理");
  assert.equal(eventStatusPresentation(record({ status: "unmatched" })).label, "未触发");
});

test("强制重跑因关闭而跳过时显示实际原因，扫描事件仍提示源提交变化", () => {
  const reason = "MR / PR 已关闭或合并，跳过本次强制重跑";
  const result = eventStatusPresentation(record({
    status: "completed", origin: "manual", preflight_status: "superseded", preflight_error: reason,
  }));
  assert.equal(result.label, "本地 CI 已跳过");
  assert.equal(result.details, reason);
  assert.equal(result.visualStatus, "unmatched");
  const scanned = record({ status: "completed", origin: "scanner", preflight_status: "superseded" });
  assert.equal(eventStatusPresentation(scanned).label, "Head 已更新，已跳过");
});

test("CI 通过后全部跳过时标注去重，部分规则已执行时保留已处理", () => {
  const event = record({ status: "completed", preflight_status: "success", trigger_count: 0,
    post_ci_skipped_rules: ["review"] });
  assert.equal(eventStatusPresentation(event).label, "CI 通过 · 审核已去重");
  // 直接调度的规则也可能在取得并发额度前被下一轮扫描替代。
  assert.equal(eventStatusPresentation({ ...event, preflight_status: null }).label, "排队已去重");
  assert.equal(eventStatusPresentation({ ...event, trigger_count: 1 }).label, "已处理");
  assert.equal(eventStatusPresentation({ ...event, post_ci_skipped_rules: [] }).label, "已结束");
});

test("状态回写失败和旧记录原因保持可见", () => {
  const failure = eventStatusPresentation(record({ error: "GitHub 状态回写失败" }));
  assert.equal(failure.label, "状态回写失败");
  assert.equal(failure.visualStatus, "failed");
  assert.equal(failure.details, "GitHub 状态回写失败");
  const unmatched = eventStatusPresentation(record({ status: "unmatched", unmatched_reason: "scan_deduplicated" }));
  assert.match(unmatched.details ?? "", /已被更新事件替代/);
});

test("手动批次去重显示未触发，不冒充扫描或关联运行", () => {
  const result = eventStatusPresentation(record({ status: "unmatched", unmatched_reason: "manual_batch_deduplicated" }));
  assert.equal(result.label, "未触发");
  assert.equal(result.details, "本次手动批次内已被更新事件替代，未触发运行");
  const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
  assert.match(app, /不同次点击不合并，也不会记录为扫描/);
  assert.match(app, /同一扫描周期或一次批量手动触发中/);
});

test("运行中被替代与 CI 被替代各自说明原因，不覆盖门禁失败", () => {
  const item = record({ status: "completed", trigger_count: 1, agent_cancelled_count: 1,
    agent_deduplicated_count: 1, agent_completed_count: 0, post_ci_skipped_rules: ["review"] });
  assert.equal(eventStatusPresentation(item).label, "审核已去重");
  assert.equal(eventStatusPresentation({ ...item, agent_completed_count: 1 }).label, "部分审核已去重");
  assert.equal(eventStatusPresentation({ ...item, preflight_status: "failure" }).label, "本地 CI 未通过");
  assert.equal(eventStatusPresentation({ ...item, preflight_status: "superseded",
    preflight_replacement_event_id: "event-2" }).label, "跨轮去重 · CI 已停止");
});
