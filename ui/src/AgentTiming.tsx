import { useEffect, useState } from "react";
import { durationLabel, queueReasonLabel, agentPhases, agentTimingLive, contextUsage, eventDuration, eventTimingLive, splitDuration, totalDuration } from "./agentPerformance";
import type { EventTiming, TotalTiming } from "./agentPerformance";
import type { RunDetail } from "./types";

type TimingProps = { run: RunDetail; active: boolean };

// 仅在可见且尚未结束时刷新耗时文字，避免每秒重绘整个抽屉或请求后台。
function useElapsedClock(ticking: boolean) {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!ticking) return;
    const tick = () => setNow(Date.now() / 1000);
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [ticking]);
  return now;
}

// 事件详情与运行列表共用每行独立的计时，不把子 Agent 的用时叠加到父运行。
export function EventElapsed({ run, active, reused }: { run: EventTiming; active: boolean; reused?: boolean }) {
  const now = useElapsedClock(active && eventTimingLive(run));
  const split = splitDuration(run, now);
  if (split) return <span className="event-elapsed" title={reused ? "显示原 CI 运行的耗时" : undefined}>
    <span>执行耗时</span><strong>{split.execution}</strong>
    <span>排队耗时</span><strong>{split.queue}</strong>
  </span>;
  return <span className="event-elapsed">
    <span>{reused ? "原始耗时" : "总耗时"}</span>
    <strong>{eventDuration(run, now)}</strong>
  </span>;
}

// 汇总时间在完成后显示到百分之一秒，卡片列表仍使用整秒。
export function TotalElapsed({ run, active }: { run: TotalTiming; active: boolean }) {
  const now = useElapsedClock(active && agentTimingLive(run));
  return <strong>{totalDuration(run, now)}</strong>;
}

const snapshots: Record<string, string> = {
  restored: "已命中", created: "已创建", create_failed: "创建失败", inherited: "继承工作区",
  cancelled: "已取消", empty: "无产物", disabled: "未开启", not_created: "未创建",
};

// 阶段条和文字图例使用相同的阶段标识，缺失某个阶段时其余颜色保持稳定。
export function AgentTiming({ run, active }: TimingProps) {
  const report = run.performance;
  const phases = report ? agentPhases(report) : [];
  const snapshot = snapshots[report?.snapshot_status ?? ""];
  const usage = report && contextUsage(report);
  // 记录被清理后只展示最后一次采样，停止提示阶段数据正在刷新。
  const live = active && agentTimingLive(run);
  return <section className="event-detail-section agent-timing">
    <div className="agent-timing-header">
      <div className="agent-timing-total">
        <h3>本次尝试总耗时</h3>
        <TotalElapsed run={run} active={active} />
      </div>
      {snapshot && <span className={report?.snapshot_status === "restored" ? "status-pill status-completed" : "event-detail-count"}>
        依赖快照 · {snapshot}
      </span>}
    </div>
    {phases.some(phase => phase.percent > 0) && <div className="agent-phase-bar" aria-hidden="true">
      {phases.map(({ key, label, duration, percent, share }) =>
        <span key={key} data-phase={key} style={{ width: `${percent}%` }} title={`${label} · ${duration} · ${share}`} />)}
    </div>}
    {phases.length > 0 ? <dl className="agent-phases">
      {phases.map(({ key, label, duration, share }) =>
        <div key={key} data-phase={key}>
          <dt>{label}</dt>
          <dd>{duration} <span>{share}</span></dd>
        </div>)}
    </dl> : <div className="agent-timing-note">{live ? "等待阶段数据…" : "暂无阶段耗时记录"}</div>}
    {/* 分原因列出有时间记录的等待，已计入上面的排队与初始化。 */}
    {!!report?.queue_breakdown && Object.keys(report.queue_breakdown).length > 0 && <div className="agent-timing-note">
      排队明细 · {Object.entries(report.queue_breakdown).map(([reason, seconds]) =>
        `${queueReasonLabel(reason)} ${durationLabel(seconds)}`).join(" · ")}
    </div>}
    {report && <div className="agent-timing-note">
      已完成推理 {report.requests.inference} 次 · 摘要 {report.requests.compaction} 次 · 工具调用 {report.tool_calls} 次
      {live && " · 阶段数据约每 5 秒更新"}
    </div>}
    {usage && <div className="agent-context-usage">
      <div><span>最近一次推理输入 · {usage.tokens}</span><strong>{usage.latest} · 峰值 {usage.peak}</strong></div>
      <progress max={1} value={usage.ratio} aria-label="最近一次推理上下文占用" />
    </div>}
  </section>;
}
