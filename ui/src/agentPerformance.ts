import type { AgentPerformance, RunSummary } from "./types";

type Attempt = Pick<RunSummary, "started_at" | "finished_at" | "status">;
// 事件可能只有调度记录，关联的运行尚未创建。
export type EventTiming = { status: string; started_at?: number | null; finished_at?: number | null };

// 先转换成百分之一秒再进位，避免在分钟边界显示 60.00 秒。
function durationLabel(seconds: number) {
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
export function agentTimingLive(run: Attempt) {
  return run.finished_at == null && ["queued", "preparing", "running"].includes(run.status);
}

// 两个页签都使用本次尝试的时间戳，避免累加已四舍五入的阶段用时。
export function agentTotalDuration(run: Attempt, now: number) {
  if (run.started_at == null) return "—";
  if (run.finished_at != null) return durationLabel(run.finished_at - run.started_at);
  return agentTimingLive(run) ? durationLabel(Math.floor(now - run.started_at)) : "—";
}

// Agent 入队时就写入开始时间，事件卡片等到实际准备或执行时才显示计时。
export function eventTimingLive(run: EventTiming) {
  return run.started_at != null && run.finished_at == null && (run.status === "preparing" || run.status === "running");
}

// 列表按整秒显示，复用 CI 也只读取原运行的起止时间。
export function eventDuration(run: EventTiming, now: number) {
  const end = run.finished_at ?? (eventTimingLive(run) ? now : null);
  if (run.started_at == null || end == null) return "—";
  const seconds = end - run.started_at;
  if (run.finished_at != null && seconds > 0 && seconds < 1) return "< 1 秒";
  return durationLabel(Math.floor(seconds));
}

// 只显示实际记录到的阶段，按执行顺序排列。模型排队时间不重复计入推理。
export function agentPhases(report: AgentPerformance) {
  const labels = [
    ["startup", "排队与初始化"], ["workspace", "工作区准备"], ["dependencies", "依赖与快照"],
    ["provider_queue", "模型排队"], ["inference", "模型推理"], ["compaction", "上下文压缩"],
    ["tools", "工具与子 Agent"], ["other", "其他耗时"],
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
