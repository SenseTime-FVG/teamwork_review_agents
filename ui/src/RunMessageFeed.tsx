import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { RunLog } from "./types";
import { followsLogEnd } from "./browserNavigation";
import { codexVersionProbeWaitText, runMessageRepeatLabel } from "./runLogPresentation";
import type { RunMessage } from "./runLogPresentation";
import { filterTimeline, isIssue, roundInfo, toolSummary } from "./runTimeline";
import type { MessageFilter, RunTimeline, TimelineGroup } from "./runTimeline";
import { durationLabel } from "./agentPerformance";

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

// 原始内容可能很长，用户展开时才创建对应的文本节点。
function RawRecords({ message }: { message: RunMessage }) {
  const [open, setOpen] = useState(false);
  return <details className="run-message-raw" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>查看原始数据{message.sources.length > 1 && `（${message.sources.length} 条）`}</summary>
    {open && message.sources.map(source => <pre key={source.id}>
      {messageTime(source.created_at)} · {source.event_type} · {source.stream}{"\n"}{source.payload}
    </pre>)}
  </details>;
}

// 请求详情和工作区沿用原有事件说明，仍可分别查看每条诊断记录。
function MessageContent({ message }: { message: RunMessage }) {
  return <>
    {message.body && (message.kind === "agent"
      ? <MarkdownMessage>{message.body}</MarkdownMessage>
      : <pre className="run-message-body">{message.body}</pre>)}
    {message.detail && <pre className="run-message-detail">{message.detail}</pre>}
    <RawRecords message={message} />
  </>;
}

function MessageMeta({ message }: { message: RunMessage }) {
  return <span className="run-message-meta">
    {message.repeatCount > 1 && <em>{runMessageRepeatLabel(message)}</em>}
    <time>{messageTime(message.lastCreatedAt)}</time>
  </span>;
}

type EntryProps = {
  message: RunMessage;
  finalId?: number;
  live: boolean;
  onOpenRun?: (runId: string) => void;
};

// 合并过程中的卡片保持同一位置。失败到达时主动展开一次，后续刷新尊重手动折叠。
function ToolEntry({ message, live, onOpenRun }: EntryProps) {
  const failed = isIssue(message);
  const [open, setOpen] = useState(failed);
  useEffect(() => { if (failed) setOpen(true); }, [failed]);
  const { label, preview } = toolSummary(message);
  const finished = message.eventType === "item.completed";
  const status = failed ? (message.exitCode ? `退出码 ${message.exitCode}` : "失败")
    : finished ? "已完成" : live ? "执行中" : "未记录结果";
  return <article className={`timeline-tool${failed ? " has-error" : ""}`}>
    <button className="timeline-tool-toggle" type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
      <span className="timeline-chevron" aria-hidden="true">›</span>
      <strong>{label}</strong>
      <code>{preview}</code>
      <span className="timeline-tool-status" data-pending={!finished}>{status}</span>
    </button>
    {message.linkedRunId && onOpenRun && (
      <button type="button" className="run-message-linked-run" onClick={() => onOpenRun(message.linkedRunId!)}>
        <span>Sub-agent</span><strong>{message.linkedAgentName ?? message.linkedRunId}</strong><em>查看运行详情 ›</em>
      </button>
    )}
    {open && <div className="timeline-tool-content">
      <header><strong>{message.title}</strong><MessageMeta message={message} /></header>
      <MessageContent message={message} />
    </div>}
  </article>;
}

// 模型文字优先展示，不将推理事件、系统提示或工具摘要标记为 Agent 回复。
function Entry(props: EntryProps) {
  const { message, finalId } = props;
  if (message.toolType) return <ToolEntry {...props} />;
  const title = message.kind !== "agent" ? message.title : message.id === finalId ? "Agent · 最终回复" : "Agent 回复";
  return <article className={`run-message message-${message.kind}`}>
    <div className="run-message-card">
      <header><strong>{title}</strong><MessageMeta message={message} /></header>
      <MessageContent message={message} />
    </div>
  </article>;
}

type GroupProps = Omit<EntryProps, "message"> & {
  group: TimelineGroup;
  filter: MessageFilter;
};

// 工作区和运行收尾各留一行。筛选异常时直接定位到匹配记录。
function StageGroup({ group, children }: { group: TimelineGroup; children: React.ReactNode }) {
  const issues = group.entries.filter(isIssue).length;
  const [open, setOpen] = useState(issues > 0);
  useEffect(() => { if (issues) setOpen(true); }, [issues]);
  const last = group.entries.at(-1)!;
  const summary = group.kind === "setup" && last.eventType === "turn.started" ? "准备完成" : last.title;
  return <section className="timeline-stage">
    <button type="button" className="timeline-stage-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
      <span className="timeline-chevron" aria-hidden="true">›</span>
      <strong>{group.kind === "setup" ? "工作区准备" : "运行收尾"}</strong>
      <span>{issues ? `${issues} 条异常` : summary}</span>
      <time>{messageTime(last.lastCreatedAt)}</time>
    </button>
    {open && <div className="timeline-stage-content">{children}</div>}
  </section>;
}

function MessageGroup({ group, filter, ...props }: GroupProps) {
  const [details, setDetails] = useState(false);
  const entries = group.entries.map(message => <Entry {...props} key={message.id} message={message} />);
  if (group.kind !== "round") {
    return group.kind === "other" || filter !== "all" ? <>{entries}</> : <StageGroup group={group}>{entries}</StageGroup>;
  }
  const info = roundInfo(group);
  const first = group.requests[0] ?? group.entries[0];
  return <section className="timeline-round">
    <div className="timeline-round-head">
      <strong>{group.round != null ? `第 ${group.round} 轮` : "模型请求"}</strong>
      {info.model && <span className="timeline-model" title={info.provider}>{info.model}</span>}
      {info.elapsed != null && <span>请求 {durationLabel(info.elapsed)}</span>}
      {info.compacted && <span>已压缩上下文</span>}
      {props.live && info.progress && <span className="timeline-progress">{info.progress}</span>}
      {info.tools > 0 && <span>{info.tools} 次工具调用</span>}
      <time>{messageTime(first.createdAt)}</time>
      {filter === "all" && group.requests.length > 0 && (
        <button type="button" aria-expanded={details} onClick={() => setDetails(!details)}>
          {details ? "收起请求详情" : "请求详情"} <span className="timeline-chevron" aria-hidden="true">›</span>
        </button>
      )}
    </div>
    {details && filter === "all" && <div className="timeline-requests">
      {group.requests.map(message => <details key={message.id} className="timeline-request">
        <summary>
          {message.eventType === "model.request_stage" && message.body ? message.body : message.title}
          {message.request?.phase === "compaction" && " · 上下文压缩"}
          {message.request?.elapsed != null && ` · ${durationLabel(message.request.elapsed)}`}
          <time>{messageTime(message.lastCreatedAt)}</time>
        </summary>
        <MessageContent message={message} />
      </details>)}
    </div>}
    {entries}
  </section>;
}

const filters = [
  ["all", "全部"], ["agent", "仅 Agent 回复"], ["tool", "仅工具调用"], ["issue", "异常"],
] as const;

// 切换筛选后仅跟随符合条件的新记录，模型心跳和请求阶段不打断阅读。
export function RunMessageFeed(props: {
  logs: RunLog[];
  timeline: RunTimeline;
  filter: MessageFilter;
  onFilter: (filter: MessageFilter) => void;
  live: boolean;
  initialScrollTop?: number;
  active?: boolean;
  running?: boolean;
  onOpenRun?: (runId: string) => void;
}) {
  const { filter, timeline, live } = props;
  const { counts, finalId } = timeline;
  const groups = useMemo(() => filterTimeline(timeline.groups, filter), [timeline, filter]);
  const viewportRef = useRef<HTMLDivElement>(null);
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

  // 同一条并行工具更新时卡片数不变，按匹配的最后一条来源记录判断是否有新消息。
  const latest = useMemo(() => groups.reduce((id, group) => {
    for (const message of group.entries) id = Math.max(id, message.sources.at(-1)!.id);
    if (filter === "all" && group.requests.length) id = Math.max(id, group.requests.at(-1)!.sources.at(-1)!.id);
    return id;
  }, -1), [groups, filter]);
  const previous = useRef<{ filter: MessageFilter; latest: number } | null>(null);
  const following = useRef(props.initialScrollTop == null);

  function scrollToLatest(behavior: ScrollBehavior = "smooth") {
    const viewport = viewportRef.current;
    if (!viewport) return;
    viewport.scrollTo({ top: viewport.scrollHeight, behavior });
    following.current = true;
    setHasNewMessages(false);
  }

  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const before = previous.current;
    previous.current = { filter, latest };
    if (!before && props.initialScrollTop != null) {
      viewport.scrollTop = props.initialScrollTop;
    } else if (!before || before.filter !== filter) {
      scrollToLatest("auto");
    } else if (latest > before.latest) {
      if (following.current && props.active !== false) scrollToLatest("auto");
      else setHasNewMessages(true);
    }
  }, [latest, filter, props.initialScrollTop, props.active]);

  const noReply = live ? "暂未收到 Agent 文字回复" : "未记录 Agent 文字回复";
  const empty = filter === "agent" ? noReply
    : filter === "tool" ? "暂无工具调用" : filter === "issue" ? "暂无异常或警告"
    : live ? "等待 Agent 输出消息…" : "暂无运行消息";
  return (
    <div className="run-message-feed">
      <div className="timeline-filters" role="group" aria-label="筛选消息">
        {filters.map(([key, title]) => (
          <button key={key} type="button" aria-pressed={filter === key} onClick={() => props.onFilter(key)}
            title={key === "issue" ? "包含失败和警告，单次工具异常不代表整个任务失败" : undefined}>
            {title}{key !== "all" && <span>{counts[key]}</span>}
          </button>
        ))}
      </div>
      {filter === "all" && counts.agent === 0 && counts.tool > 0 &&
        <div className="timeline-note">{noReply}，下方展示实际工具操作。</div>}
      {(filter === "all" || filter === "agent") && counts.agent === 1 && finalId != null &&
        <div className="timeline-note">本次仅有最终回复，没有中间文字回复。</div>}
      <div
        ref={viewportRef}
        className="run-message-viewport"
        onScroll={() => {
          const viewport = viewportRef.current;
          if (!viewport) return;
          following.current = followsLogEnd(viewport);
          if (following.current) setHasNewMessages(false);
        }}
      >
        {versionWaitText && filter === "all" && <div className="alert run-version-wait-note" role="status">{versionWaitText}</div>}
        {groups.map(group => <MessageGroup key={group.id} group={group} filter={filter}
          finalId={finalId} live={live} onOpenRun={props.onOpenRun} />)}
        {groups.length === 0 && <div className="run-message-empty">{empty}</div>}
      </div>
      {hasNewMessages && (
        <button className="run-message-new" onClick={() => scrollToLatest()}>
          有新消息，回到底部
        </button>
      )}
    </div>
  );
}
