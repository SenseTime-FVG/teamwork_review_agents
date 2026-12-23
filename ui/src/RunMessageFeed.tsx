import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { RunLog } from "./types";
import { followsLogEnd } from "./browserNavigation";
import { codexVersionProbeWaitText, presentRunLogs, runMessageRepeatLabel } from "./runLogPresentation";

function messageTime(value: number): string {
  return new Date(value * 1000).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function MarkdownMessage(props: { children: string }) {
  return (
    <div className="run-message-markdown">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ children, ...linkProps }) => <a {...linkProps} target="_blank" rel="noreferrer">{children}</a>,
        }}
      >
        {props.children}
      </ReactMarkdown>
    </div>
  );
}

export function RunMessageFeed(props: {
  logs: RunLog[];
  initialScrollTop?: number;
  active?: boolean;
  running?: boolean;
  onOpenRun?: (runId: string) => void;
}) {
  const messages = useMemo(() => presentRunLogs(props.logs), [props.logs]);
  const viewportRef = useRef<HTMLDivElement>(null);
  // 首批日志随详情一起挂载，恢复阅读位置时不把这批历史消息标成新消息。
  const initialTop = useRef(props.initialScrollTop);
  const previousLogCountRef = useRef(initialTop.current == null ? 0 : props.logs.length);
  const [following, setFollowing] = useState(initialTop.current == null);
  useLayoutEffect(() => {
    if (viewportRef.current && initialTop.current != null) viewportRef.current.scrollTop = initialTop.current;
  }, []);
  const [hasNewMessages, setHasNewMessages] = useState(false);
  const [now, setNow] = useState(() => Date.now() / 1000);
  const latestLog = props.logs.at(-1);
  const versionWaitText = codexVersionProbeWaitText(props.logs, props.running === true, now);

  useEffect(() => {
    if (!props.running || latestLog?.event_type !== "runtime.codex_version_retry") return;
    // 每秒只刷新界面倒计时，不轮询后台或生成心跳日志。
    setNow(Date.now() / 1000);
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [props.running, latestLog?.id, latestLog?.event_type]);

  function scrollToLatest(behavior: ScrollBehavior = "smooth") {
    const viewport = viewportRef.current;
    if (!viewport) return;
    viewport.scrollTo({ top: viewport.scrollHeight, behavior });
    setFollowing(true);
    setHasNewMessages(false);
  }

  // 在本轮布局完成时同步跟随，避免下一帧的延迟滚动覆盖用户刚选定的阅读位置。
  useLayoutEffect(() => {
    if (props.logs.length === previousLogCountRef.current) return;
    previousLogCountRef.current = props.logs.length;
    if (props.active === false) {
      setHasNewMessages(true);
      return;
    }
    if (following) {
      scrollToLatest("auto");
    } else {
      setHasNewMessages(true);
    }
  }, [props.logs.length, following, props.active]);

  return (
    <div className="run-message-feed">
      <div
        ref={viewportRef}
        className="run-message-viewport"
        onScroll={() => {
          const viewport = viewportRef.current;
          if (!viewport) return;
          const nearBottom = followsLogEnd(viewport);
          setFollowing(nearBottom);
          if (nearBottom) setHasNewMessages(false);
        }}
      >
        {versionWaitText && <div className="alert run-version-wait-note" role="status">{versionWaitText}</div>}
        {messages.map((message) => (
          <article key={message.id} className={`run-message message-${message.kind}`}>
            <div className="run-message-rail"><span /></div>
            <div className={`run-message-card${message.linkedRunId ? " has-linked-run" : ""}`}>
              <header>
                <strong>{message.title}</strong>
                <span className="run-message-meta">
                  {message.repeatCount > 1 && <em>{runMessageRepeatLabel(message)}</em>}
                  <time>{messageTime(message.lastCreatedAt)}</time>
                </span>
              </header>
              {message.linkedRunId && props.onOpenRun && (
                <button
                  type="button"
                  className="run-message-linked-run"
                  onClick={() => props.onOpenRun?.(message.linkedRunId!)}
                >
                  <span>Sub-agent</span>
                  <strong>{message.linkedAgentName ?? message.linkedRunId}</strong>
                  <em>查看运行详情 ›</em>
                </button>
              )}
              {message.body && (
                message.kind === "agent"
                  ? <MarkdownMessage>{message.body}</MarkdownMessage>
                  : <pre className="run-message-body">{message.body}</pre>
              )}
              {message.detail && <pre className="run-message-detail">{message.detail}</pre>}
              <details className="run-message-raw">
                <summary>查看原始数据</summary>
                <pre>{message.raw}</pre>
              </details>
            </div>
          </article>
        ))}
        {messages.length === 0 && <div className="run-message-empty">等待 Agent 输出消息…</div>}
      </div>
      {hasNewMessages && (
        <button className="run-message-new" onClick={() => scrollToLatest()}>
          有新消息，回到底部
        </button>
      )}
    </div>
  );
}
