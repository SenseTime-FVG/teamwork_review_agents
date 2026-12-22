import type { AgentPerformance } from "./types";

// 只显示实际记录到的阶段，按执行顺序排列。模型排队时间不重复计入推理。
export function agentPhases(report: AgentPerformance) {
  const labels = [
    ["startup", "排队与初始化"], ["workspace", "工作区准备"], ["dependencies", "依赖与快照"],
    ["provider_queue", "模型排队"], ["inference", "模型推理"], ["compaction", "上下文压缩"],
    ["tools", "工具与子 Agent"], ["other", "其他耗时"],
  ] as const;
  return labels.flatMap(([key, label]) => {
    const seconds = report.seconds[key];
    if (seconds == null) return [];
    return [{ key, label, duration: (seconds < 0.01 ? "< 0.01" : seconds.toFixed(2)) + " 秒" }];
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
