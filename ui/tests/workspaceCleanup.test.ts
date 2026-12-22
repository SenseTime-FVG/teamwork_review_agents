import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { DEFAULT_WORKSPACE_CLEANUP, cleanupResultLabel, cleanupReleasedBytes, workspaceCleanupSummary } from "../src/workspaceCleanup.ts";

// 验证纯配置逻辑及组件接线，不连接真实后台、不执行清理。
const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
const panel = app.slice(app.indexOf("function WorkspaceCleanupPanel("), app.indexOf("function ConfigHistory("));
const styles = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");

test("清理默认每天六点，本地时间不提供时区字段", () => {
  assert.equal(DEFAULT_WORKSPACE_CLEANUP.enabled, true);
  assert.equal(workspaceCleanupSummary(DEFAULT_WORKSPACE_CLEANUP), "每天 06:00");
  assert.equal("timezone" in DEFAULT_WORKSPACE_CLEANUP, false);
  assert.doesNotMatch(panel, /label="[^"]*时区/);
  assert.match(panel, /worktree_retention_days \?\? 7/);
});

test("任务结束清理与异常残留保留期分别说明，不承诺保留超时现场", () => {
  assert.match(panel, /任务树结束后统一清理临时工作区/);
  assert.match(panel, /包括未提交文件和未推送提交/);
  assert.match(panel, /仅用于异常残留及旧工作区/);
  assert.match(panel, /运行记录与日志保留/);
  assert.doesNotMatch(app, /超时保留 PR 和工作区|已保留 PR、分支和工作区/);
});

test("支持固定小时或天间隔及每小时、每天、每周定点计划", () => {
  assert.equal(workspaceCleanupSummary({ ...DEFAULT_WORKSPACE_CLEANUP, kind: "interval", interval_value: 3, interval_unit: "hours" }), "每 3 小时");
  assert.equal(workspaceCleanupSummary({ ...DEFAULT_WORKSPACE_CLEANUP, kind: "interval", interval_value: 2 }), "每 2 天");
  assert.equal(workspaceCleanupSummary({ ...DEFAULT_WORKSPACE_CLEANUP, kind: "hourly", minute: 15 }), "每小时第 15 分");
  assert.equal(workspaceCleanupSummary({ ...DEFAULT_WORKSPACE_CLEANUP, kind: "weekly", weekday: 6, hour: 8, minute: 30 }), "每周日 08:30");
  assert.equal(workspaceCleanupSummary({ ...DEFAULT_WORKSPACE_CLEANUP, enabled: false }), "定时清理已停用");
});

test("卡片位于配置历史上方，唯一保留期入口沿用编辑草稿", () => {
  assert.ok(app.indexOf("<WorkspaceCleanupPanel ") < app.indexOf("<ConfigHistory key={revision} />"));
  assert.equal([...app.matchAll(/label="工作区保留期（天）"/g)].length, 1);
  assert.match(panel, /fieldset[^>]+disabled=\{!props.editing\}/);
  assert.match(panel, /props.onChange\(\{ \.\.\.props.document, runtime:/);
  assert.match(panel, /retention < savedRetention/);
  assert.match(panel, /下次清理可能删除更多已有工作区/);
  assert.match(panel, /配置尚未保存；下方时间与结果对应已保存计划/);
});

test("状态只读查询，直接展示服务端时间且保留失败详情", () => {
  assert.match(panel, /api<WorkspaceCleanupStatus>\("\/api\/runtime\/workspace-cleanup"\)/);
  assert.doesNotMatch(panel, /method:|new Date\(|timeText\(/);
  assert.match(panel, /status.next_run_text/);
  assert.match(panel, /last\?\.started_text/);
  assert.match(panel, /status\?\.scheduler_error/);
  assert.match(panel, /item.reason/);
  assert.match(panel, /释放空间（估算）/);
  assert.equal(cleanupResultLabel("partial"), "部分清理失败");
  assert.equal(cleanupResultLabel("interrupted"), "已中断");
  assert.match(styles, /\.workspace-cleanup-card input\s*\{[^}]*color-scheme: dark/);
});

test("依赖缓存使用独立保留期并区分两类清理结果", () => {
  assert.match(panel, /dependency_cache_retention_days \?\? 7/);
  assert.match(panel, /label="依赖缓存闲置保留期（天）"/);
  assert.match(panel, /cacheRetention < savedCacheRetention/);
  assert.match(panel, /cacheRetention !== savedCacheRetention/);
  assert.match(panel, /last.dependency_cache\?\.removed \?\? 0/);
  assert.match(panel, /last.dependency_cache.details.map/);
  assert.match(panel, /cleanupReleasedBytes\(last\)/);
  assert.match(panel, /无使用记录的旧缓存首次检查仅登记并给予完整保留期/);
  assert.equal(cleanupReleasedBytes(null), 0);
  const old = { status: "completed", scanned: 1, removed: 1, skipped: 0, failed: 0, reclaimed_bytes: 100, details: [] };
  assert.equal(cleanupReleasedBytes(old), 100);
  assert.equal(cleanupReleasedBytes({ ...old, dependency_cache: { ...old, reclaimed_bytes: 200 } }), 300);
});

// 存储操作必须经用户点击，避免只读页面轮询导致磁盘扫描或目录回收。
test("存储统计与手动回收独立于日历计划，清理需要确认", () => {
  const storage = app.slice(app.indexOf("function WorkspaceStorage("), app.indexOf("function WorkspaceCleanupPanel("));
  assert.match(storage, /\/api\/runtime\/storage\/\$\{action\}/);
  assert.match(storage, /onClick=\{\(\) => setConfirming\(true\)\}/);
  assert.match(storage, /确认清理/);
  assert.match(storage, /gitBytesText\(usage.worktrees\)/);
  assert.match(storage, /last.ci_removed/);
  assert.match(panel, /<WorkspaceStorage status=\{status\}/);
});
