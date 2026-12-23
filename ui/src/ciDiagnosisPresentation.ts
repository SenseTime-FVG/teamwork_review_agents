import type { EventPreflightSummary, PreflightDiagnosis, PreflightRunDetail } from "./types";

export function diagnosisStatusLabel(status?: PreflightDiagnosis["status"]): string {
  // 诊断结果单独表达，不能把“报告已生成”显示为 CI 通过。
  return status ? {
    queued: "等待诊断", running: "正在诊断", completed: "报告已生成",
    failed: "诊断失败", timed_out: "诊断超时", cancelled: "诊断已取消", skipped: "诊断已跳过",
  }[status] : "尚未生成诊断报告";
}

// CI 结论与诊断结果独立展示，缺少诊断记录时不推测诊断状态。
export function eventDiagnosisBadge(ci: Pick<EventPreflightSummary, "status" | "diagnosis_status" | "diagnosis_error">) {
  const status = ci.diagnosis_status;
  if (!status || !["failure", "timed_out", "error"].includes(ci.status)) return null;
  return {
    label: diagnosisStatusLabel(status),
    visualStatus: status === "skipped" ? "unmatched" : status,
    reason: ci.diagnosis_error?.trim() || undefined,
  };
}

// 只有已经实际发起过诊断的失败 CI 才能重试，不给跳过或成功的记录补发任务。
export function canRetryDiagnosis(ciStatus: string, status?: PreflightDiagnosis["status"] | null): boolean {
  return ["failure", "timed_out", "error"].includes(ciStatus)
    && (status === "failed" || status === "timed_out" || status === "cancelled");
}

export function shouldRefreshPreflight(detail: PreflightRunDetail): boolean {
  // CI 结束后的附件上传、状态回写与诊断占位期间也继续刷新。
  return detail.status === "running"
    || detail.status === "waiting_for_space"
    || detail.log_delivery?.status === "queued"
    || detail.log_delivery?.status === "running"
    || (!detail.status_published && detail.linked_events.some(event => event.status === "processing"))
    || detail.diagnosis?.status === "queued"
    || detail.diagnosis?.status === "running"
    || (["failure", "timed_out", "error"].includes(detail.status)
      && detail.linked_events.some(event => event.status === "processing"));
}

export async function copyDiagnosisMarkdown(text: string): Promise<void> {
  // 局域网 HTTP 页面可能没有 Clipboard API，使用用户点击触发的兼容复制。
  if (navigator.clipboard?.writeText) {
    try { await navigator.clipboard.writeText(text); return; } catch { /* 继续兼容复制。 */ }
  }
  const focused = document.activeElement;
  const field = document.createElement("textarea");
  field.value = text;
  field.style.position = "fixed";
  field.style.opacity = "0";
  document.body.append(field);
  try {
    field.select();
    if (!document.execCommand("copy")) throw new Error("复制失败，请选中报告内容复制");
  } finally {
    field.remove();
    if (focused instanceof HTMLElement) focused.focus();
  }
}
