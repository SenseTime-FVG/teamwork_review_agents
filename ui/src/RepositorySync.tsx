import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from "react";
import { durationLabel } from "./agentPerformance";
import { api } from "./api";
import { gitBytesText } from "./runLogPresentation";
import type { GitCommandDetail } from "./types";

export type SyncTicket = { repositoryId: string; operationId: string };
type SyncSnapshot = {
  operation_id: string;
  repository_id: string;
  status: "running" | "completed" | "failed";
  steps: { key: string; label: string }[];
  stage: string;
  recovering: boolean;
  elapsed_seconds: number;
  last_progress_at: number;
  idle_seconds: number;
  progress: GitCommandDetail["progress"];
  error: string | null;
};

// 刷新只恢复本页的操作标识。草稿、凭据和远端地址不进入浏览器历史。
export function pendingSync(): SyncTicket | null {
  const ticket = history.state?.teamworkRepositorySync;
  return typeof ticket?.repositoryId === "string" && /^[0-9a-f]{32}$/.test(ticket.operationId) ? ticket : null;
}

export function beginSync(repositoryId: string): SyncTicket {
  // 内网 HTTP 页面也能使用 getRandomValues。
  const operationId = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
  const ticket = { repositoryId, operationId };
  try {
    history.replaceState({ ...history.state, teamworkRepositorySync: ticket }, "");
  } catch { /* 浏览器限制历史记录时，本页仍可查看进度。 */ }
  return ticket;
}

export function forgetSync(ticket: SyncTicket) {
  if (pendingSync()?.operationId !== ticket.operationId) return;
  const { teamworkRepositorySync: _done, ...other } = history.state;
  try {
    history.replaceState(other, "");
  } catch { /* 清除标识失败不应改变保存结果。 */ }
}

async function readSync(ticket: SyncTicket, signal: AbortSignal) {
  const query = new URLSearchParams({ repository_id: ticket.repositoryId, operation_id: ticket.operationId });
  const info = await api<SyncSnapshot | null>(`/api/repository-sync?${query}`, { cache: "no-store", signal });
  return info?.operation_id === ticket.operationId && info.repository_id === ticket.repositoryId ? info : null;
}

function stageLabel(info: SyncSnapshot) {
  return info.steps.find(step => step.key === info.stage)?.label ?? "同步仓库";
}

// 快速失败可能早于第一次轮询。保留保存接口的具体错误，由原有操作提示统一关闭。
export async function syncFailure(ticket: SyncTicket, message: string) {
  const info = await readSync(ticket, AbortSignal.timeout(1500)).catch(() => null);
  return info?.status === "failed" ? `${stageLabel(info)}失败，${message}` : message;
}

export function RepositorySyncPanel({ ticket, onResolved }: {
  ticket: SyncTicket;
  onResolved?: (failure: string | null) => void;
}) {
  const [info, setInfo] = useState<SyncSnapshot | null>(null);
  const [disconnected, setDisconnected] = useState(false);
  const panel = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    // 用户可能在长表单底部点击固定的保存按钮。仅在首次展示时定位，轮询期间不抢滚动位置。
    panel.current?.scrollIntoView({ block: "nearest" });
  }, []);
  const restoring = !!onResolved;
  const resolve = useEffectEvent((failure: string | null) => onResolved?.(failure));
  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    let missing = 0;
    // 等本次请求结束再计时，避免慢响应叠加。刷新后的页面只发 GET，绝不重放保存请求。
    async function poll() {
      try {
        const next = await readSync(ticket, AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]));
        if (controller.signal.aborted) return;
        setDisconnected(false);
        if (next) {
          setInfo(next);
          missing = 0;
          if (next.status !== "running") {
            resolve(next.status === "failed" ? `${stageLabel(next)}失败，${next.error}` : null);
            return;
          }
        } else if (restoring && ++missing >= 3) {
          // 刷新可能早于服务端登记，也可能发生在服务重启之后。
          resolve("未找到本次同步进度，请核对当前仓库配置");
          return;
        }
      } catch {
        if (controller.signal.aborted) return;
        setDisconnected(true);
      }
      timer = window.setTimeout(poll, 1000);
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [ticket, restoring]);

  const active = info?.steps.findIndex(step => step.key === info.stage) ?? -1;
  const git = info?.progress;
  const running = !info || info.status === "running";
  const title = !info ? "正在获取同步进度" : info.recovering ? "正在恢复原仓库"
    : info.status === "completed" ? "同步完成" : stageLabel(info) + (running ? "" : "失败");
  return (
    <section ref={panel} className="repository-sync" aria-label="仓库同步进度" data-status={info?.status ?? "running"}>
      <header>
        <strong role="status">{running && <span className="spinner" />}{ticket.repositoryId} · {title}</strong>
        {info && <span>已用时 {durationLabel(info.elapsed_seconds)}</span>}
      </header>
      {info && <>
        <ol>
          {info.steps.map((step, index) => {
            const done = index < active || info.status === "completed";
            const current = !done && index === active;
            return <li key={step.key} className={done ? "done" : ""} aria-current={current ? "step" : undefined}>
              <b>{done ? "✓" : current && !running ? "×" : index + 1}</b>{step.label}
            </li>;
          })}
        </ol>
        {git && !info.recovering && <div className="repository-sync-transfer">
          <strong>{git.label}{git.percent != null && ` ${git.percent}%`}</strong>
          <span>{git.current.toLocaleString()}{git.total != null && ` / ${git.total.toLocaleString()}`}</span>
          {git.received_bytes != null && <span>已传输 {gitBytesText(git.received_bytes)}</span>}
          {git.bytes_per_second != null && <span>最近速度 {gitBytesText(git.bytes_per_second)}/s</span>}
          {git.percent != null && <progress aria-label={git.label} value={git.percent} max={100} />}
        </div>}
        {running && <footer>最近进展 {new Date(info.last_progress_at * 1000).toLocaleTimeString("zh-CN", { hour12: false })}
          {info.idle_seconds > 0 && ` · 已有 ${durationLabel(info.idle_seconds)} 无新进展`}
        </footer>}
      </>}
      {disconnected && <div className="repository-sync-retry">
        进度暂时不可用，正在重连…
        {restoring && <button type="button" className="button secondary" onClick={() => onResolved("已停止查看进度，后台同步不会被取消")}>停止查看</button>}
      </div>}
    </section>
  );
}
