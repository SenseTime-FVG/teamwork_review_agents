import type { EventRecord } from "./types";

// 筛选和列表共享状态语义，磁盘资源等待单独展示。
export const EVENT_STATUS_OPTIONS = [
  { value: "pending", label: "待处理" },
  { value: "waiting_for_space", label: "等待磁盘空间恢复" },
  { value: "processing", label: "处理中" },
  { value: "unmatched", label: "未触发" },
  { value: "triggered", label: "已触发" },
  { value: "completed", label: "已处理" },
  { value: "failed", label: "处理失败" },
  { value: "cancelled", label: "已取消" },
];

// 快捷项只在事件筛选菜单中显示，列表状态和请求参数仍使用真实事件状态。
const EXCLUDE_UNMATCHED = "exclude_unmatched";
export const EVENT_STATUS_FILTER_OPTIONS = [
  { value: EXCLUDE_UNMATCHED, label: "排除未触发" },
  ...EVENT_STATUS_OPTIONS,
];

export function selectEventStatuses(current: string[], next: string[]): string[] {
  // 选中快捷项时替换原来的多选，改点具体状态时退出快捷筛选。
  if (next.length <= 1 || !next.includes(EXCLUDE_UNMATCHED)) return next;
  return current.includes(EXCLUDE_UNMATCHED)
    ? next.filter(status => status !== EXCLUDE_UNMATCHED)
    : [EXCLUDE_UNMATCHED];
}

export function eventQueryStatuses(statuses: string[]): string[] {
  // 在服务端分页前排除未触发，保留已执行 CI 后跳过审核的 completed 事件。
  if (!statuses.includes(EXCLUDE_UNMATCHED)) return statuses;
  return EVENT_STATUS_OPTIONS.map(option => option.value).filter(status => status !== "unmatched");
}

export function unmatchedReasonLabel(reason?: string | null): string | null {
  if (!reason) return null;
  const labels: Record<string, string> = {
    disk_wait_superseded: "等待空间期间源提交已变化、请求已关闭或 CI 已停用，已跳过",
    cross_scan_deduplicated: "排队期间已由更新的匹配事件替代，未启动本次运行",
    scan_deduplicated: "本扫描周期内已被更新事件替代",
    manual_batch_deduplicated: "本次手动批次内已被更新事件替代，未触发运行",
  };
  return labels[reason] ?? reason;
}

// CI 等待、准备及执行均显示“处理中”；终态继续保留门禁失败等真实结论。
export function eventStatusPresentation(event: EventRecord): {
  label: string;
  visualStatus: string;
  details?: string;
} {
  const labels: Record<string, string> = {
    ...Object.fromEntries(EVENT_STATUS_OPTIONS.map(({ value, label }) => [value, label])),
    completed: event.trigger_count > 0 ? "已处理" : "已结束",
  };
  let label = labels[event.status] ?? event.status;
  let visualStatus = event.status;
  // 沿用未触发筛选，列表明确显示跨轮合并的结论。
  if (event.status === "unmatched" && event.unmatched_reason === "cross_scan_deduplicated") {
    label = "已去重";
  } else if (event.status === "waiting_for_space") {
    label = "等待磁盘空间恢复";
    visualStatus = "queued";
  } else if (event.error?.includes("状态回写失败")) {
    label = "状态回写失败";
    visualStatus = "failed";
  } else if (event.status === "completed" && event.preflight_status === "failure") {
    label = "本地 CI 未通过";
    visualStatus = "failed";
  } else if (event.status === "completed" && event.preflight_status === "timed_out") {
    label = "本地 CI 超时";
    visualStatus = "failed";
  } else if (event.status === "completed" && event.preflight_status === "superseded") {
    // 手动重跑也可能因请求已关闭而跳过，具体原因保留在详情中。
    label = event.preflight_replacement_event_id ? "跨轮去重 · CI 已停止"
      : event.origin === "manual" ? "本地 CI 已跳过" : "Head 已更新，已跳过";
    visualStatus = "unmatched";
  } else if (event.status === "completed" && event.agent_deduplicated_count) {
    // 保留同一事件中其他规则实际完成的记录。
    label = event.agent_completed_count ? "部分审核已去重" : "审核已去重";
    visualStatus = "unmatched";
  } else if (event.status === "completed"
             && !event.trigger_count && event.post_ci_skipped_rules?.length) {
    // 直接运行的规则也可能在排队期间被替代，不能由去重反推 CI 通过。
    label = event.preflight_status === "success" ? "CI 通过 · 审核已去重" : "排队已去重";
  } else if (event.status === "failed" && event.preflight_status === "error") {
    label = "本地 CI 异常";
  }
  const details = event.error
    ?? event.preflight_error
    ?? unmatchedReasonLabel(event.unmatched_reason)
    ?? (event.preflight_failed_step ? `失败步骤：${event.preflight_failed_step}` : undefined);
  return { label, visualStatus, details };
}
