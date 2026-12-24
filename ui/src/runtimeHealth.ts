import type { RuntimeStatus } from "./types.ts";
import type { OverviewReconnect } from "./overviewRefresh";

export type RuntimeAlert = {
  key: string;
  message: string;
  failedAt?: number;
  retryAt?: number | null;
  recovering?: boolean;
};

// 更新状态单独展示，预检失败时旧版本仍在继续执行审核。
function updateIndicator(update: RuntimeStatus["backend_update"]) {
  switch (update?.state) {
    case "detected": return { label: "检测到后端更新", note: "等待文件写入完成", tone: "paused" };
    // 等待本地源码就绪期间，旧版仍正常扫描和调度。
    case "dirty": return { label: "后端更新待处理", note: "有未提交的 Python 改动", tone: "paused" };
    case "unavailable": return { label: "自动更新不可用", note: "无法读取 Git 源码版本", tone: "paused" };
    case "checking": return { label: "正在检查后端更新", note: "校验代码与配置", tone: "busy" };
    case "waiting": return { label: "检测到后端更新", note: `等待 ${update.pending ?? 0} 个任务完成`, tone: "paused" };
    case "restarting": return { label: "正在自动重启", note: "稍后自动恢复连接", tone: "busy" };
    case "failed": return { label: "更新检查失败", note: "当前服务继续运行", tone: "error" };
    default: return null;
  }
}

// 后台故障优先于扫描中和暂停，避免进程在线掩盖实际任务已经停止。
export function runtimeHealth(status: RuntimeStatus, reconnect: OverviewReconnect = "idle") {
  const alerts: RuntimeAlert[] = [];
  const messages = new Set<string>();
  const labels: Record<string, string> = { scanner: "仓库扫描", dispatcher: "Agent 调度", scheduler: "定时调度", ci_logs: "CI 日志附件" };
  for (const [worker, task] of Object.entries(status.background_tasks ?? {})) {
    if (!task.error && !["retrying", "recovering", "stopped"].includes(task.state)) continue;
    const message = task.error || "后台任务已停止";
    messages.add(message);
    alerts.push({
      key: worker,
      message: `${labels[worker] || worker}异常：${message}`,
      failedAt: task.failed_at,
      retryAt: task.retry_at,
      recovering: task.state === "recovering",
    });
  }
  for (const [key, label, message] of [
    ["config", "配置错误", status.config_error],
    ["scan", "扫描失败", status.last_error],
    ["dispatch", "Agent 调度失败", status.last_dispatch_error],
    ["schedule", "定时任务失败", status.last_schedule_error],
    ["status", "后台状态读写失败", status.status_error],
  ] as const) {
    if (!message || messages.has(message)) continue;
    messages.add(message);
    alerts.push({ key, message: `${label}：${message}` });
  }
  // 断开时保留上次统计，避免同时宣称服务正常或一直处于重启中。
  const update = reconnect === "timeout"
    ? { label: "重连超时", note: "仍在自动重试", tone: "error" }
    : updateIndicator(status.backend_update) ?? (reconnect === "waiting"
      ? { label: "正在恢复连接", note: "等待概览数据更新", tone: "busy" } : null);
  const hasError = alerts.length > 0 || reconnect === "timeout";
  const title = alerts.length ? "后台运行异常" : reconnect === "timeout" ? "后台重连超时"
    : reconnect === "waiting" ? "后台正在更新"
    : status.paused ? "扫描已暂停" : status.running_cycle ? "正在扫描" : status.dispatching_events ? "Agent 调度进行中" : "服务运行正常";
  const scanner = status.background_tasks?.scanner;
  const scanFailed = Boolean(status.last_error || scanner?.error || scanner?.state === "stopped");
  return {
    alerts,
    hasError,
    title,
    sidebarLabel: update?.label ?? (hasError ? "后台异常" : status.paused ? "已暂停" : "后台在线"),
    sidebarNote: update?.note,
    sidebarTone: hasError ? "error" : update?.tone ?? (status.paused ? "paused" : status.running_cycle || status.dispatching_events ? "busy" : ""),
    scanLabel: scanFailed ? "异常" : status.running_cycle ? "进行中" : "已结束",
  };
}
