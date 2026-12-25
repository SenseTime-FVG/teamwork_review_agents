import assert from "node:assert/strict";
import test from "node:test";
import { runtimeHealth } from "../src/runtimeHealth.ts";
import type { RuntimeStatus } from "../src/types.ts";

const healthy: RuntimeStatus = {
  paused: false,
  running_cycle: false,
  dispatching_events: false,
  config_revision: "test",
  stats: { runs: {}, events: {}, change_requests: {} },
};

test("扫描退出优先于残留扫描中标记，主状态和侧栏都显示异常", () => {
  const result = runtimeHealth({
    ...healthy,
    running_cycle: true,
    background_tasks: { scanner: { state: "stopped", error: "SQLITE_CANTOPEN", failed_at: 123 } },
  });
  assert.equal(result.title, "后台运行异常");
  assert.equal(result.sidebarLabel, "后台异常");
  assert.equal(result.scanLabel, "异常");
  assert.match(result.alerts[0]!.message, /仓库扫描异常：SQLITE_CANTOPEN/);
  assert.equal(result.alerts[0]!.failedAt, 123);
});

test("重试及恢复期间保留故障和重试时间，实际成功后才恢复正常", () => {
  const retry = runtimeHealth({
    ...healthy,
    last_error: "数据库无法打开",
    background_tasks: { scanner: { state: "retrying", error: "数据库无法打开", retry_at: 456 } },
  });
  assert.equal(retry.alerts.length, 1);
  assert.equal(retry.alerts[0]!.retryAt, 456);
  const recovering = runtimeHealth({
    ...healthy,
    running_cycle: true,
    background_tasks: { scanner: { state: "recovering", error: "数据库无法打开" } },
  });
  assert.equal(recovering.hasError, true);
  assert.equal(recovering.alerts[0]!.recovering, true);
  assert.equal(runtimeHealth({ ...healthy, background_tasks: { scanner: { state: "running" } } }).title, "服务运行正常");
});

test("数据库、配置、扫描和独立定时任务错误同时可见", () => {
  const result = runtimeHealth({
    ...healthy,
    config_error: "配置无效",
    last_error: "请求超时",
    last_dispatch_error: "调度失败",
    last_schedule_error: "定时执行失败",
    status_error: "数据库不可用",
  });
  assert.equal(result.alerts.length, 5);
  assert.equal(result.hasError, true);
  assert.match(result.alerts.at(-1)!.message, /后台状态读写失败/);
});

test("旧版状态兼容正常、暂停及扫描中的展示", () => {
  assert.equal(runtimeHealth(healthy).title, "服务运行正常");
  assert.equal(runtimeHealth({ ...healthy, paused: true }).title, "扫描已暂停");
  assert.equal(runtimeHealth({ ...healthy, running_cycle: true }).title, "正在扫描");
});

test("后端更新与普通扫描状态分离，预检失败仍显示当前服务可用", () => {
  // 全局等待数量不使用仓库筛选后的 Agent 个数。
  const waiting = runtimeHealth({ ...healthy, backend_update: { state: "waiting", pending: 3 } });
  assert.equal(waiting.sidebarTone, "paused");
  assert.equal(waiting.sidebarNote, "等待 3 个任务完成");
  const restarting = runtimeHealth({ ...healthy, backend_update: { state: "restarting" } });
  assert.equal(restarting.sidebarLabel, "正在自动重启");
  assert.equal(restarting.sidebarTone, "busy");
  const failed = runtimeHealth({ ...healthy, backend_update: { state: "failed" } });
  assert.equal(failed.hasError, false);
  assert.equal(failed.sidebarTone, "error");
  assert.equal(failed.sidebarNote, "当前服务继续运行");
  assert.equal(runtimeHealth({ ...healthy, backend_update: { state: "disabled" } }).sidebarLabel, "后台在线");
});

test("源码待提交或 Git 不可用时，侧栏解释更新原因并保留运行状态", () => {
  // 更新条件未满足不会导致扫描或调度失败。
  const dirty = runtimeHealth({ ...healthy, backend_update: { state: "dirty" } });
  assert.equal(dirty.sidebarLabel, "后端更新待处理");
  assert.equal(dirty.sidebarNote, "有未提交的 Python 改动");
  assert.equal(dirty.hasError, false);
  const unavailable = runtimeHealth({ ...healthy, backend_update: { state: "unavailable" } });
  assert.equal(unavailable.sidebarLabel, "自动更新不可用");
  assert.equal(unavailable.sidebarNote, "无法读取 Git 源码版本");
  assert.equal(unavailable.title, "服务运行正常");
});

test("自动重启等待与超时使用不同提示，恢复后撤掉告警，原有任务异常不会被遮挡", () => {
  const status: RuntimeStatus = { ...healthy, backend_update: { state: "restarting" } };
  const waiting = runtimeHealth(status, "waiting");
  assert.equal(waiting.hasError, false);
  assert.equal(waiting.title, "后台正在更新");
  assert.equal(waiting.sidebarLabel, "正在自动重启");
  assert.equal(runtimeHealth(healthy, "waiting").sidebarLabel, "正在恢复连接");
  const timeout = runtimeHealth(status, "timeout");
  assert.equal(timeout.hasError, true);
  assert.equal(timeout.sidebarTone, "error");
  assert.equal(timeout.sidebarLabel, "重连超时");
  assert.equal(runtimeHealth(healthy, "idle").sidebarLabel, "后台在线");
  const failure = runtimeHealth({ ...status, last_error: "扫描失败" }, "waiting");
  assert.equal(failure.hasError, true);
  assert.equal(failure.alerts.length, 1);
});

// 只用结构化的本轮仓库结果判断扫描范围，不依赖后台报错文本。
const partial: RuntimeStatus = {
  ...healthy,
  last_summary: { repositories: 6, repository_failures: { demo: "扫描仓库 demo 失败：响应体不完整" } },
};

test("单仓断流显示黄色告警和具体原因，完整重扫后自动清除", () => {
  const result = runtimeHealth(partial);
  assert.equal(result.hasError, false);
  assert.equal(result.title, "部分仓库扫描异常");
  assert.equal(result.sidebarTone, "warning");
  assert.equal(result.sidebarLabel, "扫描告警");
  assert.equal(result.scanLabel, "部分失败");
  assert.equal(result.alerts.length, 0);
  assert.match(result.scanWarning!.summary, /1 \/ 6.*下一轮自动重试/);
  assert.deepEqual(result.scanWarning!.failures, ["扫描仓库 demo 失败：响应体不完整"]);
  const retry = runtimeHealth({ ...partial, running_cycle: true });
  assert.equal(retry.scanLabel, "进行中");
  assert.match(retry.scanWarning!.summary, /正在重新扫描/);
  const paused = runtimeHealth({ ...partial, paused: true });
  assert.equal(paused.title, "扫描已暂停");
  assert.match(paused.scanWarning!.summary, /恢复扫描后重试/);
  const recovered = runtimeHealth({ ...partial, last_summary: { repositories: 6, repository_failures: {} } });
  assert.equal(recovered.title, "服务运行正常");
  assert.equal(recovered.scanWarning, null);
  assert.equal(recovered.sidebarLabel, "后台在线");
});

test("所有仓库都未扫成功时明确标明范围，真正的后台故障始终优先", () => {
  const all = runtimeHealth({ ...partial, last_summary: { ...partial.last_summary, repositories: 1 } });
  assert.equal(all.title, "全部仓库扫描失败");
  assert.equal(all.scanLabel, "全部失败");
  assert.equal(all.sidebarTone, "warning");
  const mixed = runtimeHealth({
    ...partial, background_tasks: { dispatcher: { state: "stopped", error: "调度任务退出" } },
  });
  assert.equal(mixed.title, "后台运行异常");
  assert.equal(mixed.hasError, true);
  assert.equal(mixed.sidebarTone, "error");
  assert.equal(mixed.alerts.length, 1);
  assert.match(mixed.alerts[0]!.message, /调度任务退出/);
  assert.equal(mixed.scanWarning!.failures.length, 1);
  assert.equal(runtimeHealth(partial, "timeout").title, "后台重连超时");
  assert.equal(runtimeHealth({ ...partial, last_error: "数据库不可用" }).scanLabel, "异常");
});
