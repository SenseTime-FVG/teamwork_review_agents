import type { AgentCapacity, AgentPerformance, EventDetailRecord, QueueTiming, RunSummary } from "./types";

export type TotalTiming = Pick<RunSummary, "started_at" | "finished_at" | "status">;
// 事件可能只有调度记录，关联的运行尚未创建。
export type EventTiming = QueueTiming & { status: string; started_at?: number | null; finished_at?: number | null };

// 先转换成百分之一秒再进位，避免在分钟边界显示 60.00 秒。
export function durationLabel(seconds: number) {
  if (seconds <= 0) return "0 秒";
  if (seconds < 0.01) return "< 0.01 秒";
  const ticks = Math.round(seconds * 100);
  const hours = Math.floor(ticks / 360000);
  const minutes = Math.floor(ticks / 6000) % 60;
  const remainder = (ticks % 6000) / 100;
  const tail = `${Number.isInteger(remainder) ? remainder : remainder.toFixed(2)} 秒`;
  if (hours) return `${hours} 小时 ${minutes} 分 ${tail}`;
  return minutes ? `${minutes} 分 ${tail}` : tail;
}

// 有结束时间就立即停表，历史终态记录缺少结束时间时也不继续计时。
export function agentTimingLive(run: TotalTiming) {
  return run.finished_at == null && ["queued", "preparing", "running"].includes(run.status);
}

// 事件与单次运行的总耗时都按时间戳计算，避免累加已四舍五入的阶段用时。
export function totalDuration(run: TotalTiming, now: number) {
  if (run.started_at == null) return "—";
  if (run.finished_at != null) return durationLabel(run.finished_at - run.started_at);
  return agentTimingLive(run) ? durationLabel(Math.floor(now - run.started_at)) : "—";
}

// 调度占位和旧队列没有准确的排队起点，不能按运行中计时。
export function eventTimingLive(run: EventTiming) {
  return run.started_at != null && run.finished_at == null && (
    run.status === "preparing" || run.status === "running"
    || (run.status === "queued" && run.queue_started_at != null && run.queue_only_seconds != null)
  );
}

// CI 只扣除没有并行命令执行的等待区间。旧记录的命令累计等待不能替代纯排队。
export function splitDuration(run: EventTiming, now: number) {
  const { started_at: start, queue_only_seconds: settled, queue_started_at: waiting } = run;
  const end = run.finished_at ?? (eventTimingLive(run) ? now : null);
  if (start == null || end == null || settled == null || !Number.isFinite(settled) || settled < 0) return null;

  // 排队时用等待起点固定执行耗时，取消时两项均截止到结束时间。
  const total = Math.max(0, end - start);
  const execution = Math.max(0, Math.min(waiting ?? end, end) - start - settled);
  const queue = Math.min(total, settled + (waiting == null ? 0 : Math.max(0, end - waiting)));
  // 已结算的阶段按最近的整秒展示，正在走的时钟只显示走完的秒数。
  const label = (seconds: number, ticking: boolean) => {
    if (seconds > 0 && seconds < 1) return "< 1 秒";
    return durationLabel(ticking ? Math.floor(seconds) : Math.round(seconds));
  };
  return {
    execution: label(execution, run.finished_at == null && waiting == null),
    queue: label(queue, run.finished_at == null && waiting != null),
  };
}

// 列表按整秒显示，复用 CI 也只读取原运行的起止时间。
export function eventDuration(run: EventTiming, now: number) {
  const end = run.finished_at ?? (eventTimingLive(run) ? now : null);
  if (run.started_at == null || end == null) return "—";
  const seconds = end - run.started_at;
  if (run.finished_at != null && seconds > 0 && seconds < 1) return "< 1 秒";
  return durationLabel(Math.floor(seconds));
}

// 从首次入库计时。并行任务以及重复出现在调度表和运行树中的根任务只取最晚结束时间。
export function eventTimeline(event: EventDetailRecord): TotalTiming {
  const start = event.created_at;
  const unsettled = ["pending", "processing", "triggered", "waiting_for_space"].includes(event.status)
    || event.retry_pending === true;
  let running = unsettled;
  let last: number | null = null;
  function include(status?: string | null, end?: number | null) {
    if (end != null && end >= start) {
      last = Math.max(last ?? start, end);
    } else if (end == null && ["queued", "preparing", "running"].includes(status ?? "")) {
      running = true;
    }
  }

  // 终态事件可能留下没有创建运行的调度占位，不能因此一直计时。
  for (const dispatch of event.dispatches) {
    if (dispatch.run_id) include(dispatch.run_status, dispatch.finished_at);
  }
  for (const agent of event.agent_runs ?? []) include(agent.run_status, agent.finished_at);
  for (const ci of event.preflights ?? (event.preflight ? [event.preflight] : [])) {
    if (!ci.reused) include(ci.status, ci.finished_at);
    // 同一 CI 可能在复用时首次触发诊断，只归入当时仍在处理的事件。
    const diagnosisStart = ci.diagnosis_created_at;
    if (diagnosisStart != null && diagnosisStart >= start && (unsettled || diagnosisStart <= event.updated_at)
        && ci.diagnosis_status !== "skipped") {
      include(ci.diagnosis_status, ci.diagnosis_finished_at);
    }
  }

  // 无匹配任务或仅复用历史结果时，按事件本身的结算时间收尾。
  const settledAt = event.updated_at >= start ? event.updated_at : null;
  return { status: running ? "running" : "completed", started_at: start, finished_at: running ? null : last ?? settledAt };
}

// 复用的 CI 可能在另一个事件中诊断。仅刷新详情，不延长当前事件的总耗时。
export function shouldRefreshEventDetail(event: EventDetailRecord) {
  if (eventTimeline(event).status === "running") return true;
  const checks = event.preflights ?? (event.preflight ? [event.preflight] : []);
  return checks.some(ci => ci.diagnosis_status === "queued" || ci.diagnosis_status === "running");
}

// 只显示实际记录到的阶段，按执行顺序排列。模型排队时间不重复计入推理。
export function agentPhases(report: AgentPerformance) {
  const labels = [
    ["startup", "排队与初始化"], ["workspace", "工作区准备"], ["dependencies", "依赖与快照"],
    ["model_queue", "等待模型名额"], ["provider_queue", "Provider 排队"], ["inference", "模型推理"], ["compaction", "上下文压缩"],
    ["resume_queue", "等待恢复"], ["tools", "工具与子 Agent"], ["other", "其他耗时"],
  ] as const;
  // 运行中总计时每秒递增，阶段占比始终基于同一批采样。
  const total = labels.reduce((sum, [key]) => sum + (report.seconds[key] ?? 0), 0);
  return labels.flatMap(([key, label]) => {
    const seconds = report.seconds[key];
    if (seconds == null) return [];
    const percent = total > 0 ? (seconds / total) * 100 : 0;
    const share = !total ? "—" : percent > 0 && percent < 0.1 ? "< 0.1%" : `${percent.toFixed(1)}%`;
    return [{ key, label, duration: durationLabel(seconds), percent, share }];
  });
}

// 回退时模型窗口可能变化，峰值使用服务端逐次计算的比例。
export function contextUsage(report: AgentPerformance) {
  const latest = report.latest_context;
  if (!latest || latest.window_tokens <= 0 || report.peak_utilization == null) return null;
  const ratio = latest.input_tokens / latest.window_tokens;
  return {
    ratio,
    tokens: `${latest.input_tokens.toLocaleString("zh-CN")} / ${latest.window_tokens.toLocaleString("zh-CN")} Token`,
    latest: `${(100 * ratio).toFixed(1)}%`,
    peak: `${(100 * report.peak_utilization).toFixed(1)}%`,
  };
}

// 观察期内的目标不等于实际准入额度，明确区分等待降档、暂停和逐步恢复。
export function capacityLabel(capacity: Pick<AgentCapacity, "reason" | "limit" | "target" | "target_reason" | "maximum">): string {
  const labels: Record<string, string> = {
    fixed: "固定并发", host_idle: "负载较低", host_cpu: "CPU 限制", host_memory: "可用内存限制",
    host_both: "CPU 和内存限制", host_unavailable: "主机采样不可用",
    host_critical: "内存压力过高，暂停新任务", host_recovering: "等待负载稳定，逐步恢复",
  };
  if (capacity.target < capacity.limit) return `${labels[capacity.target_reason] ?? "负载升高"}，正在观察`;
  if (capacity.limit === 0 && capacity.reason !== "host_critical") {
    return capacity.reason === "host_unavailable" ? "采样不可用，继续暂停新任务" : "暂停新任务，等待内存稳定";
  }
  if (capacity.limit === capacity.maximum && ["host_cpu", "host_memory", "host_both"].includes(capacity.reason)) {
    return "负载允许使用全部名额";
  }
  return labels[capacity.reason] ?? "动态调度";
}

// 运行结束后不再展示调度阶段，兼容旧服务缺少阶段的记录。
export function executionPhaseLabel(run: Pick<RunSummary, "status" | "execution_phase">) {
  if (run.status !== "running" || !run.execution_phase) return null;
  return {
    local: "本地执行", model_queue: "等待模型名额", model: "等待模型响应", resuming: "等待恢复本地执行",
  }[run.execution_phase];
}

// 列表中的当前原因和详情中的历史排队明细共用文案。
export function queueReasonLabel(reason?: string | null): string | null {
  if (!reason) return null;
  const labels: Record<string, string> = {
    backend_update: "等待后端更新完成",
    source_priority: "新提交或新开启的请求优先",
    aged_priority: "等待较久的目标分支任务优先",
    active_concurrency: "等待活跃 Agent 名额",
    resume_priority: "优先恢复已收到模型响应的任务",
    global_concurrency: "等待本地执行名额",
    host_cpu: "整机 CPU 使用率较高",
    host_memory: "整机可用内存偏低",
    host_both: "整机 CPU 和内存负载较高",
    host_critical: "内存压力过高，暂停新任务",
    host_recovering: "等待主机负载稳定后恢复并发",
    host_unavailable: "主机采样不可用，限制并发",
    runtime_concurrency: "等待本地执行名额",
    agent_concurrency: "等待此 Agent 并发槽",
    change_request_order: "等待同一 PR / MR 前序批次",
    event_retry_backoff: "等待前序事件重试",
    disk_space: "等待磁盘空间恢复",
    resource_lock: "等待变更请求或分支资源锁",
    repository_lock: "等待基础仓库管理锁",
  };
  return labels[reason] ?? reason;
}
