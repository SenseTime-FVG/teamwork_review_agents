import type { EventDetailRecord, PreflightRunDetail } from "./types";

// 服务端只返回分类，避免把历史配置值或测试参数带到详情。
const reasons: Record<string, string> = {
  reused: "源提交与 CI 执行配置匹配",
  manual: "手动启动 CI",
  warmup: "可信分支自动预热",
  forced: "手动强制重跑，未复用历史结果",
  retry: "运行异常后重试",
  no_history: "未找到该 MR / PR 的历史检查",
  source_changed: "源分支提交已更新",
  source_switched: "源分支曾切换到其他提交",
  environment_changed: "CI 环境变量有变更",
  steps_changed: "CI 执行步骤有变更",
  settings_changed: "CI 执行配置有变更",
  previous_incomplete: "上一次检查中断或异常",
  no_match: "未找到可复用的检查结果",
};

// 复用历史结果的事件也允许请求重跑。源版本、当前规则和重复请求由服务端最终复核。
export function rerunCandidate(event: EventDetailRecord | null) {
  const ci = event?.preflight;
  if (!ci || !event || event.retry_pending || !["completed", "failed"].includes(event.status)) return null;
  if (!["success", "failure", "timed_out", "error"].includes(ci.status)) return null;
  if (ci.diagnosis_status === "queued" || ci.diagnosis_status === "running") return null;
  return ci;
}

export function ciReason(code?: string): string {
  return code ? reasons[code] ?? "" : "";
}

// 同一运行只解释一次首次执行原因，后续命中只计关联事件数。
export function ciExecutionSummary(detail: Pick<PreflightRunDetail, "reuse_reason" | "linked_events">): string {
  const reason = ciReason(detail.reuse_reason);
  const count = detail.linked_events.filter(event => event.reused).length;
  return [reason && "执行原因 · " + reason, count && "已被 " + count + " 个事件复用"].filter(Boolean).join("　·　");
}
