import type { RunMessage } from "./runLogPresentation";

// 分组只改变阅读方式，原始事件仍按原顺序保存在日志流中。
export type MessageFilter = "all" | "agent" | "tool" | "issue";
export type TimelineGroup = {
  id: number;
  kind: "setup" | "round" | "cleanup" | "other";
  round?: number;
  requests: RunMessage[];
  entries: RunMessage[];
};

export function isIssue(message: RunMessage) {
  return message.kind === "warning" || message.kind === "error";
}

function matches(message: RunMessage, filter: MessageFilter) {
  if (filter === "agent") return message.kind === "agent";
  if (filter === "tool") return !!message.toolType;
  if (filter === "issue") return isIssue(message);
  return true;
}

// 成功压缩的过程和摘要随请求收起，异常及需要用户关注的重试留在外层。
const requestDetails = new Set([
  "thread.started", "context.compaction_started", "context.compaction_usage", "context.compacted", "context.summary_rewrite",
]);

// 运行日志会用八个星号脱敏。只核对仍可见的片段，绝不拿最终结果替换日志中的正文。
function matchesMaskedReply(body: string, finalMessage: string) {
  const parts = body.split("********");
  if (parts.length < 2 || !parts.some(part => part.trim())) return false;
  if (!finalMessage.startsWith(parts[0]) || !finalMessage.endsWith(parts.at(-1)!)) return false;
  let offset = parts[0].length;
  for (const part of parts.slice(1, -1)) {
    const next = finalMessage.indexOf(part, offset);
    if (next < 0) return false;
    offset = next + part.length;
  }
  return offset <= finalMessage.length - parts.at(-1)!.length;
}

// 只按真实的模型请求分轮，工具本身、上下文压缩和同轮重试都不增加轮数。
export function buildRunTimeline(messages: RunMessage[], finalMessage?: string | null) {
  const groups: TimelineGroup[] = [];
  let current: TimelineGroup | undefined;
  let lastReply: RunMessage | undefined;
  let turnEnded = false;
  const counts = { agent: 0, tool: 0, issue: 0, rounds: 0 };

  function start(kind: TimelineGroup["kind"], message: RunMessage) {
    const group: TimelineGroup = {
      id: message.id, kind, round: message.request?.round, requests: [], entries: [],
    };
    groups.push(group);
    return group;
  }

  for (const message of messages) {
    const type = message.eventType;
    // 工具之前的说明、上一次尝试的回复都不能充当本次结论。
    if (message.toolType || type === "turn.started" || type === "run.started" || type === "model.request_started") {
      lastReply = undefined;
      turnEnded = false;
    }
    if (type === "turn.completed") turnEnded = true;
    if (message.kind === "agent") {
      lastReply = message;
      turnEnded = false;
      counts.agent++;
    }
    if (message.toolType) counts.tool++;
    if (isIssue(message)) counts.issue++;

    // 同一运行重试时可能再次从第 1 轮开始。旧日志缺少选模事件时以实际请求编号为准。
    const round = message.request?.round;
    // 轮数提醒与诊断收尾提示会先于本轮选模到达。
    const sameRound = current?.kind === "round" && current.round === round ? current : undefined;
    if ((type === "model.request_started" && (!sameRound || sameRound.requests.length > 0))
        || (round != null && !sameRound)) {
      current = start("round", message);
      counts.rounds++;
    }
    if (current?.kind === "round" && !isIssue(message)
        && (requestDetails.has(type) || type.startsWith("model.request_"))) {
      current.requests.push(message);
      continue;
    }

    if (/^(turn\.completed|run\.(home_cleaned|home_cleanup_failed|git_helper_cleanup_failed|completed)|workspace\.cleanup\.)/.test(type)) {
      if (current?.kind !== "cleanup") current = start("cleanup", message);
    } else if (/^(workspace\.|run\.(runtime_|started|home_prepared|sandbox_|git_https_|git_workspace_|curl_started|curl_ready)|turn\.started)/.test(type)) {
      if (current?.kind !== "setup") current = start("setup", message);
    } else if (current?.kind !== "round") {
      // 没有模型轮次标记的 CLI 消息仍逐条显示。
      if (current?.kind !== "other") current = start("other", message);
    }
    current.entries.push(message);
  }

  const finalId = finalMessage && lastReply && (lastReply.body === finalMessage
    || (turnEnded && matchesMaskedReply(lastReply.body, finalMessage))) ? lastReply.id : undefined;
  return { groups, counts, finalId };
}

export type RunTimeline = ReturnType<typeof buildRunTimeline>;

// 筛选后保留命中项的轮次标题，正常请求细节只在“全部”中展开查看。
export function filterTimeline(groups: TimelineGroup[], filter: MessageFilter) {
  if (filter === "all") return groups;
  return groups.flatMap(group => {
    const entries = group.entries.filter(message => matches(message, filter));
    return entries.length ? [{ ...group, entries }] : [];
  });
}

// 使用最后一次实际推理的模型与耗时，压缩请求及各次回退的耗时仍可在详情中核对。
export function roundInfo(group: TimelineGroup) {
  // 恢复排队发生在模型请求完成后，保留模型自身耗时并单独展示调度进度。
  const last = group.requests.findLast(m => m.request && m.request.phase !== "compaction"
    && m.request.stage !== "resume_queue" && m.request.stage !== "local_resumed");
  const done = last?.eventType === "model.request_completed";
  const elapsed = done ? last.request?.elapsed : undefined;
  // 重试后仍可跟进最新阶段，超时或失败之后不再展示过时的进度。
  const latest = group.requests.at(-1);
  const pending = latest && latest.id > (group.entries.at(-1)?.id ?? -1);
  const scheduling = pending && ["model_queue", "resume_queue", "local_resumed"].includes(latest.request?.stage ?? "");
  const compacting = pending && !scheduling && (latest.request?.phase === "compaction" || latest.eventType === "context.compaction_started");
  return {
    model: last?.request?.model,
    provider: last?.request?.provider,
    elapsed,
    progress: compacting ? "正在压缩上下文" : pending && latest.eventType === "model.request_stage" ? latest.body : undefined,
    compacted: group.requests.some(message => message.eventType === "context.compacted"),
    tools: group.entries.filter(m => m.toolType).length,
  };
}

// 识别常见命令的首个动作。预览只截短页面文字，展开后可查完整命令与输出。
export function toolSummary(message: RunMessage) {
  if (message.toolType !== "command_execution") {
    return {
      label: message.toolLabel || message.title,
      preview: message.linkedAgentName || (message.toolType === "web_search" ? message.body : ""),
    };
  }
  const command = message.body.trim().replace(/^(?:set -o pipefail;\s*|\w+=[\w./-]+;\s*)+/, "");
  const actions: [RegExp, string][] = [
    [/^(?:rg|grep|git grep)\s/, "搜索代码"],
    [/^git diff\b/, "检查差异"],
    [/^git (?:ls-tree|ls-files)\b/, "查看文件列表"],
    [/^git (?:log|show|rev-parse|ls-remote|status)\b/, "查看 Git 信息"],
    [/^(?:cat|nl|sed|head|tail)\s/, "读取文件"],
    [/^(?:(?:bun|npm|pnpm|yarn|go|cargo) test|pytest|python3? -m pytest|node --test)\b/, "运行测试"],
    [/^(?:gh|glab)\s/, "调用代码平台"],
  ];
  const label = actions.find(([pattern]) => pattern.test(command))?.[1] ?? "运行命令";
  return { label, preview: command.split("\n", 1)[0].slice(0, 160) };
}
