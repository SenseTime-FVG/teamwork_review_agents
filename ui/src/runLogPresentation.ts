import type { GitCommandDetail, RunLog } from "./types";

// 仓库、Agent 和 CI 共用安全进度文本；未知阶段不伪造完成百分比。
export function gitProgressText(command: Partial<GitCommandDetail>): string {
  const progress = command.progress;
  if (command.timeout_kind !== "idle") return "";
  const parts = [progress?.label ?? "等待 Git 报告可量化进度"];
  if (progress?.percent != null) parts.push(`当前阶段 ${progress.percent}%`);
  if (progress?.current != null) parts.push(`对象 / 文件 ${progress.current}${progress.total != null ? ` / ${progress.total}` : ""}`);
  if (progress?.received_bytes != null) parts.push(`已传输 ${gitBytesText(progress.received_bytes)}`);
  if (progress?.bytes_per_second != null) parts.push(`最近报告速度 ${gitBytesText(progress.bytes_per_second)}/s`);
  parts.push(`无有效进展 ${command.idle_seconds ?? 0} 秒`);
  return parts.join(" · ");
}

export function gitBytesText(value: number): string {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  return `${value.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
}

export type RunMessageKind = "agent" | "command" | "tool" | "file" | "system" | "warning" | "error" | "complete";

export type RunMessage = {
  id: number;
  createdAt: number;
  lastCreatedAt: number;
  eventType: string;
  kind: RunMessageKind;
  title: string;
  body: string;
  detail: string;
  raw: string;
  repeatCount: number;
  // 合并后的卡片仍保留每条原始日志的时间、类型和内容。
  sources: RunLog[];
  request?: { round?: number; model?: string; provider?: string; elapsed?: number; phase?: string; stage?: string };
  toolType?: string;
  toolCallId?: string;
  toolLabel?: string;
  exitCode?: number;
  linkedRunId?: string;
  linkedAgentName?: string;
};

// CI 进度重复表示同次等待中的相同查询结果，不代表重新执行 CI 或调用工具。
export function runMessageRepeatLabel(message: Pick<RunMessage, "eventType" | "repeatCount">): string {
  if (message.repeatCount <= 1) return "";
  return message.eventType === "ci.wait.progress"
    ? `相同状态 · 已查询 ${message.repeatCount} 次`
    : `重复 ${message.repeatCount} 次`;
}

type JsonObject = Record<string, unknown>;

const SYSTEM_TITLES: Record<string, string> = {
  "workspace.cleanup.removed": "过期工作区已清理",
  "workspace.cleanup.skipped": "工作区清理已跳过",
  "workspace.cleanup.failed": "工作区清理失败",
  "workspace.git.started": "开始 Git 工作区操作",
  "workspace.git.progress": "Git 工作区操作进行中",
  "workspace.git.completed": "Git 工作区操作完成",
  "workspace.git.failed": "Git 工作区操作失败",
  "workspace.git.timed_out": "Git 工作区操作超时",
  "workspace.git.cancelled": "Git 工作区操作已取消",
  "workspace.prepared": "工作区已准备",
  "workspace.prepare.started": "开始准备 Agent 工作区",
  "workspace.prepare.step_started": "开始执行准备步骤",
  "workspace.prepare.output": "准备步骤输出",
  "workspace.prepare.step_completed": "准备步骤已结束",
  "workspace.prepare.completed": "Agent 工作区准备完成",
  "workspace.prepare.failed": "Agent 工作区准备失败",
  "workspace.python.check_started": "校验工作区 Python 环境",
  "workspace.python.ready": "工作区 Python 环境已接入",
  "workspace.python.failed": "环境未就绪，相关测试未执行",
  "workspace.python.rebuilding": "快照环境失效，重新准备一次",
  "run.home_prepared": "临时 HOME 已准备",
  "run.home_cleaned": "临时 HOME 已清理",
  "run.home_cleanup_failed": "临时 HOME 清理失败",
  "run.started": "Agent 开始运行",
  "run.completed": "Agent 已完成",
  "run.failed": "Agent 运行失败",
  "turn.failed": "模型处理失败",
  "run.sandbox_prepared": "沙盒已准备",
  "workspace.publish.started": "开始移入工作区",
  "workspace.publish.completed": "工作区已就位",
  "workspace.snapshot.lookup": "查找依赖快照",
  "workspace.snapshot.restored": "已恢复依赖快照",
  "ci.wait.progress": "等待远端 CI",
  "run.runtime_ready": "运行环境检查通过",
  "run.runtime_unavailable": "运行环境检查失败",
  "runtime.codex_version_retry": "Codex CLI 版本探测等待重试",
  "runtime.codex_version_recovered": "Codex CLI 版本探测已恢复",
  "run.git_https_started": "检查 Windows 沙盒 Git HTTPS",
  "run.git_https_ready": "沙盒 Git HTTPS 检查通过",
  "run.git_https_skipped": "已跳过沙盒 Git HTTPS 检查",
  "run.git_https_failed": "沙盒 Git HTTPS 不可用，已阻断运行",
  "run.git_workspace_trusted": "本轮 Git 工作区信任已配置",
  "run.git_helper_cleanup_failed": "Git 临时 helper 清理失败",
  "run.curl_started": "检测 Windows 沙盒兼容 curl",
  "run.curl_ready": "Windows 沙盒 curl 已就绪",
  "run.curl_unavailable": "兼容 curl 暂不可用，任务可继续",
  "run.curl_warning": "curl 程序已就绪，HTTPS 探测未通过",
  "run.http_tls_unavailable": "HTTP 命令 TLS 失败，可换用兼容命令",
  "thread.started": "Codex 会话已创建",
  "turn.started": "开始处理任务",
  "turn.completed": "本轮处理完成",
  "model.attempt_failed": "模型请求失败",
  "model.fallback": "切换备用模型",
  "model.request_started": "新一轮请求选模",
  "model.request_stage": "模型请求进度",
  "model.request_first_event": "已收到模型响应",
  "model.request_completed": "模型请求完成",
  "model.request_timed_out": "本次模型请求超时",
  "model.request_retry": "重试当前模型请求",
  "model.quota_exhausted": "额度耗尽，本次运行跳过该模型",
  "model.reasoning_downgraded": "推理强度自动降级",
  "run.tool_round_limit_warning": "交互轮数即将耗尽",
  "run.tool_round_limit_reached": "交互轮数已耗尽，任务未完成",
  "run.ci_diagnosis_report_only": "本轮仅输出 CI 诊断报告",
  "context.compaction_started": "正在压缩执行历史",
  "context.compacted": "上下文已压缩",
  "context.compaction_failed": "上下文无法安全压缩",
  "context.compaction_usage": "历史压缩用量",
  "context.summary_rewrite": "正在进一步收短摘要",
  "context.retry_after_compaction": "上下文超限，压缩后重试",
  "context.tool_output_truncated": "工具结果已精简，完整日志保留",
  "context.tool_output_stored": "工具结果已保存，可分段读取",
  "run.tool_output_failed": "工具结果无法完整交付",
  "run.cancel_requested": "已请求取消运行",
  "run.cancelled": "运行已取消",
  "run.timed_out": "运行超时",
  "run.idle_timed_out": "运行因无进展而超时",
  "run.model_request_timed_out": "模型请求恢复耗尽，运行终止",
  "run.version_mismatch": "Codex CLI 版本不匹配",
  error: "Codex 返回错误",
};

function parsePayload(payload: string): unknown {
  try {
    return JSON.parse(payload);
  } catch {
    return payload;
  }
}

function asObject(value: unknown): JsonObject | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as JsonObject
    : null;
}

function textValue(value: unknown): string {
  if (typeof value === "string") return value;
  if (value === undefined || value === null) return "";
  return JSON.stringify(value, null, 2);
}

function prettyValue(value: unknown): string {
  if (value === undefined || value === null || value === "") return "";
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

// 工具名只做确定性翻译，未知工具保留原名，工具输出不充当 Agent 回复。
const TOOL_LABELS: Record<string, string> = {
  read_review_status: "读取审核状态", publish_comment: "发布评论", invoke_agent: "调用子 Agent",
  read_ci_log: "读取 CI 日志", read_ci_source: "读取提交源码", read_ci_tool_result: "读取工具结果",
  wait_for_ci: "等待远端 CI", read_tool_result: "读取工具结果",
};

function itemMessage(log: RunLog, item: JsonObject): RunMessage {
  const itemType = textValue(item.type);
  const status = textValue(item.status);
  const failed = ["failed", "error", "cancelled", "timed_out"].includes(status) || !!item.error;
  const tool = ["command_execution", "mcp_tool_call", "file_change", "web_search"].includes(itemType);
  const base = {
    sources: [log],
    // 模型基座使用 call_id，原生 CLI 使用 item.id。
    toolType: tool ? itemType : undefined,
    toolCallId: tool ? textValue(item.call_id || item.id) : undefined,
    id: log.id,
    createdAt: log.created_at,
    lastCreatedAt: log.created_at,
    eventType: log.event_type,
    raw: log.payload,
    repeatCount: 1,
  };
  if (itemType === "agent_message") {
    // 旧版 CLI 可能先发送空的消息占位符，不计为一条文字回复。
    const body = textValue(item.text);
    return body.trim()
      ? { ...base, kind: "agent", title: "Agent", body, detail: "" }
      : { ...base, kind: "system", title: "未包含文字的模型消息", body: "", detail: "" };
  }
  if (itemType === "command_execution") {
    const exitCode = item.exit_code;
    const output = prettyValue(item.aggregated_output ?? item.output ?? item.error);
    // 只识别收集阶段的缺模块错误；普通断言失败仍保留原有命令失败语义。
    const missingDependency = exitCode !== undefined && exitCode !== null && exitCode !== 0
      && /ModuleNotFoundError:\s*No module named/.test(output)
      && /(?:errors? during collection|ERROR collecting)/.test(output);
    const title = exitCode === undefined || exitCode === null
      ? (failed ? "命令执行失败" : "运行命令")
      : `命令已结束 · 退出码 ${textValue(exitCode)}`;
    return {
      ...base,
      kind: failed || (exitCode != null && exitCode !== 0) ? "error" : "command",
      exitCode: typeof exitCode === "number" ? exitCode : undefined,
      title: missingDependency ? "测试环境未就绪 · 收集阶段缺少依赖" : title,
      body: textValue(item.command),
      detail: missingDependency
        ? `相关测试在收集阶段被中断，未实际执行；不能据此认定代码测试失败或测试通过。\n\n${output}`
        : output,
    };
  }
  if (itemType === "mcp_tool_call") {
    const toolName = [item.server, item.tool].filter(Boolean).map(textValue).join(" / ");
    const argumentsObject = asObject(item.arguments);
    const linkedRun = asObject(item.linked_run);
    const result = asObject(item.result);
    const toolFailed = failed || result?.isError === true || result?.is_error === true;
    const invokeAgent = (
      item.server === "teamwork_runtime"
      || item.server === "teamwork_agent_gateway"
    ) && item.tool === "invoke_agent";
    const linkedRunIdValue = linkedRun?.run_id ?? result?.run_id;
    const linkedAgentNameValue = linkedRun?.agent_name ?? argumentsObject?.agent_name;
    return {
      ...base,
      kind: toolFailed ? "error" : "tool",
      toolLabel: Object.hasOwn(TOOL_LABELS, textValue(item.tool)) ? TOOL_LABELS[textValue(item.tool)] : toolName || "调用工具",
      title: toolFailed ? `工具调用失败${toolName ? ` · ${toolName}` : ""}` : `调用工具${toolName ? ` · ${toolName}` : ""}`,
      body: prettyValue(item.arguments),
      detail: prettyValue(item.error ?? item.result),
      ...(invokeAgent && typeof linkedRunIdValue === "string" && linkedRunIdValue
        ? { linkedRunId: linkedRunIdValue }
        : {}),
      ...(invokeAgent && typeof linkedAgentNameValue === "string" && linkedAgentNameValue
        ? { linkedAgentName: linkedAgentNameValue }
        : {}),
    };
  }
  if (itemType === "file_change") {
    return {
      ...base,
      kind: failed ? "error" : "file",
      title: failed ? "文件修改失败" : "文件发生修改",
      toolLabel: "修改文件",
      body: "",
      detail: prettyValue(item.error ?? item.changes),
    };
  }
  if (itemType === "reasoning") {
    return { ...base, kind: "system", title: "Agent 正在分析", body: textValue(item.text), detail: "" };
  }
  if (itemType === "web_search") {
    return { ...base, kind: failed ? "error" : "tool", title: "搜索网络", toolLabel: "搜索网络", body: textValue(item.query), detail: prettyValue(item.error) };
  }
  return {
    ...base,
    kind: status === "failed" ? "error" : "system",
    title: itemType ? `Codex 项目 · ${itemType}` : "Codex 项目已更新",
    body: "",
    detail: prettyValue(item),
  };
}

function systemMessage(log: RunLog, payload: unknown): RunMessage {
  const object = asObject(payload);
  // 历史终态统一叫 timed_out，必须依实际错误码区分超时原因。
  const timeoutTitle = log.event_type === "run.timed_out" ? ({
    agent_idle_timeout: "运行因无进展而超时",
    agent_total_timeout: "运行超过总时限",
    remote_ci_timeout: "等待远端 CI 超时",
    model_request_timeout: "模型请求恢复耗尽，运行终止",
  } as Record<string, string>)[textValue(object?.error_code)] : undefined;
  const title = object?.error_code === "sandbox_git_ownership_mismatch"
    ? "工作区所有权校验失败，已阻断运行"
    : timeoutTitle ?? SYSTEM_TITLES[log.event_type] ?? log.event_type.replaceAll(".", " · ");
  const isError = log.stream === "stderr"
    || log.event_type === "run.tool_round_limit_reached"
    || /(?:error|failed|timed_out|mismatch|cancelled|unavailable)/.test(log.event_type);
  // 能力告警及单个模型额度耗尽不等于整个任务已经终止。
  const isWarning = ["run.curl_unavailable", "run.curl_warning", "run.http_tls_unavailable", "model.quota_exhausted", "model.request_timed_out", "model.request_retry", "context.retry_after_compaction", "context.tool_output_truncated", "run.tool_round_limit_warning", "runtime.codex_version_retry"].includes(log.event_type);
  let body = "";
  let detail = "";
  if (log.event_type.startsWith("context.") && object) {
    const outputFile = asObject(object.output_file);
    // 保守预算不是精确 Token 用量，压缩摘要也不是 Agent 的最终结论。
    body = log.event_type === "context.compacted"
      ? `系统指令、Skill、工具定义和原始任务保持不变；执行历史保守估算由 ${textValue(object.before_estimated_tokens)} 降至 ${textValue(object.after_estimated_tokens)}。`
      : textValue(object.error ?? object.message);
    detail = [
      object.model ? `第 ${textValue(object.request_round)} 轮 · ${textValue(object.provider_id)} / ${textValue(object.model)}` : "",
      object.input_budget ? `输入预算：${textValue(object.input_budget)}${object.window_source ? `；来源：${textValue(object.window_source)}` : ""}` : "",
      object.summary_bytes !== undefined ? `摘要长度：${textValue(object.summary_bytes)} 字节；软目标：${textValue(object.summary_target_bytes)} 字节（非上限）` : "",
      object.after_estimated_tokens !== undefined ? `${object.summary_material_complete === false ? "当前草稿组装保守估算（历史尚未归纳完）" : "完整请求保守估算"}：${textValue(object.after_estimated_tokens)}` : "",
      object.next_summary_request_estimated_tokens != null ? `携带下一片段所需摘要请求预算（最小片段）：${textValue(object.next_summary_request_estimated_tokens)}` : "",
      object.summary_rewrites !== undefined ? `额外收短：${textValue(object.summary_rewrites)} 次` : "",
      object.summary_above_target === true ? "摘要超过软目标，但完整请求在预算内且已缩小，已接受。" : "",
      object.retained_rounds !== undefined ? `保留最近 ${textValue(object.retained_rounds)} 个完整回合；摘要请求 ${textValue(object.summary_requests)} 次` : "",
      object.estimator === "utf8_bytes_conservative" ? "估算方式：UTF-8 序列化字节数及结构余量，不是精确 Token 计数。" : "",
      object.estimator === "measured_input_prefix" ? "已按上轮实际输入 Token 校准相同历史，新增内容和压缩后候选仍按字节保守估算。" : "",
      object.summary ? `历史交接摘要（非最终结果）：\n${textValue(object.summary)}` : "",
      object.call_id ? `工具调用：${textValue(object.call_id)}；原结果：${textValue(object.original_bytes)} 字节` : "",
      outputFile ? `完整脱敏结果：${textValue(outputFile.path)}\n大小：${textValue(outputFile.bytes)} 字节\nSHA-256：${textValue(outputFile.sha256)}\n${textValue(outputFile.lifetime)}` : "",
      object.usage ? prettyValue(object.usage) : "",
      object.error_code ? `错误码：${textValue(object.error_code)}` : "",
      object.retryable === false ? "已停止整轮自动重试，避免重复执行已完成操作。" : "",
    ].filter(Boolean).join("\n");
  } else if (["run.tool_round_limit_warning", "run.tool_round_limit_reached"].includes(log.event_type) && object) {
    body = textValue(object.error ?? object.message);
    detail = [
      `第 ${textValue(object.request_round)} 轮 · 上限 ${textValue(object.max_tool_rounds)} 轮 · 剩余 ${textValue(object.remaining_rounds)} 轮`,
      object.tool_round_limit_source === "agent" ? "轮数预算来源：Agent 配置" : "轮数预算来源：全局配置",
      object.error_code ? `错误码：${textValue(object.error_code)}` : "",
      object.retryable === false ? "已停止整次任务自动重试；未完成不代表审核通过。" : "",
    ].filter(Boolean).join("\n");
  } else if (log.event_type.startsWith("runtime.codex_version_") && object) {
    body = log.event_type === "runtime.codex_version_retry"
      ? `第 ${textValue(object.attempt)} / ${textValue(object.max_attempts)} 次探测失败，${textValue(object.delay_seconds)} 秒后进行第 ${textValue(object.next_attempt)} 次。仅重试版本探测，不重跑 Agent。`
      : `第 ${textValue(object.attempt)} / ${textValue(object.max_attempts)} 次探测成功：${textValue(object.version)}。继续当前模型请求。`;
    detail = [textValue(object.reason), object.model ? `第 ${textValue(object.request_round)} 轮 · ${textValue(object.provider_id)} / ${textValue(object.model)}` : ""].filter(Boolean).join("\n");
  } else if (log.event_type === "run.tool_output_failed" && object) {
    body = textValue(object.error);
    detail = `错误码：${textValue(object.error_code)}\n已停止整轮自动重试，避免重复执行有副作用的工具。`;
  } else if (log.event_type === "model.reasoning_downgraded" && object) {
    const next = object.to ? `改用 ${textValue(object.to)}` : "去掉 effort 参数，使用上游默认";
    body = `${textValue(object.from)} 不受上游支持，正在${next}重试。`;
    detail = `${textValue(object.provider_id)} / ${textValue(object.model)}\n${textValue(object.reason)}`;
  } else if (log.event_type === "model.attempt_failed" && object) {
    body = textValue(object.reason);
    detail = `${textValue(object.provider_id)} / ${textValue(object.model)}${object.phase === "compaction" ? " · 历史压缩请求" : ""}`;
  } else if (["model.request_started", "model.quota_exhausted"].includes(log.event_type) && object) {
    body = textValue(object.message);
    detail = [
      `第 ${textValue(object.request_round)} 轮 · ${textValue(object.provider_id)} / ${textValue(object.model)}`,
      object.max_tool_rounds != null ? `交互轮数上限：${textValue(object.max_tool_rounds)} 轮；含当前请求剩余 ${textValue(object.remaining_rounds)} 轮` : "",
      textValue(object.reason),
    ].filter(Boolean).join("\n");
  } else if (log.event_type.startsWith("model.request_") && object) {
    const stage = ({
      model_queue: "等待模型请求名额", resume_queue: "等待恢复本地执行", local_resumed: "已恢复本地执行",
      provider_queue: "等待 Provider 并发名额", client_preparation: "准备模型客户端",
      version_probe: "检查 CLI 版本", authentication: "准备认证",
      awaiting_headers: "等待 HTTP 响应头", reading_response: "读取响应内容",
      receiving_response: "接收模型事件", transport_backoff: "连接重试退避",
    } as Record<string, string>)[textValue(object.stage)] ?? textValue(object.stage);
    body = textValue(object.message) || stage;
    detail = [
      `第 ${textValue(object.request_round)} 轮 · ${textValue(object.provider_id)} / ${textValue(object.model)}`,
      object.request_attempt != null ? `请求序号：${textValue(object.request_attempt)} · ${object.phase === "compaction" ? "上下文压缩" : "模型推理"}` : "",
      object.elapsed_seconds != null ? `已耗时 ${textValue(object.elapsed_seconds)} 秒；无响应 ${textValue(object.idle_seconds)} 秒` : "",
      object.idle_timeout_seconds != null ? `无响应上限 ${textValue(object.idle_timeout_seconds)} 秒；请求最长 ${textValue(object.request_timeout_seconds)} 秒` : "",
      object.timeout_kind ? `超时类型：${({ idle: "无响应", total: "请求最长耗时", transport: "HTTP 连接或读取" } as Record<string, string>)[textValue(object.timeout_kind)] ?? textValue(object.timeout_kind)}` : "",
      object.http_status != null ? `HTTP 状态：${textValue(object.http_status)}` : "",
      object.upstream_request_id ? `上游请求 ID：${textValue(object.upstream_request_id)}` : "",
      textValue(object.reason),
    ].filter(Boolean).join("\n");
  } else if ((log.event_type.startsWith("run.curl_") || log.event_type === "run.http_tls_unavailable") && object) {
    body = textValue(object.message) || "已在当前 Agent 沙盒中检查兼容 curl。";
    detail = [
      object.curl_binary ? `程序：${textValue(object.curl_binary)}` : "",
      object.ssl_backend ? `TLS 后端：${textValue(object.ssl_backend)}` : "",
      object.https_probe ? `HTTPS 探测：${textValue(object.https_probe)}` : "",
      object.reason ? `原因：${textValue(object.reason)}` : "",
      Array.isArray(object.candidates) ? prettyValue(object.candidates) : "",
    ].filter(Boolean).join("\n");
  } else if (log.event_type.startsWith("run.git_") && object) {
    body = textValue(object.error ?? object.reason);
    detail = [
      object.trusted_workspace ? `Git 信任目录：${textValue(object.trusted_workspace)}` : "",
      object.ssl_backend ? `TLS 后端：${textValue(object.ssl_backend)}` : "",
      object.git_binary ? `Git 路径：${textValue(object.git_binary)}` : "",
      object.host ? `远端主机：${textValue(object.host)}` : "",
      object.sha ? `远端 HEAD：${textValue(object.sha)}` : "",
      object.error_code ? `错误码：${textValue(object.error_code)}` : "",
      object.retryable === false ? "确定性错误已停止自动重试，修正后可手动触发。" : "",
    ].filter(Boolean).join("\n");
  } else if (log.event_type.startsWith("run.runtime_") && object) {
    body = object.error ? textValue(object.error) : "已在创建工作区前完成运行环境检查。";
    detail = [
      object.configured_command ? `配置命令：${textValue(object.configured_command)}` : "",
      object.resolved_path ? `实际路径：${textValue(object.resolved_path)}` : "",
      object.discovery_source ? `发现来源：${textValue(object.discovery_source)}` : "",
      object.error_code ? `错误码：${textValue(object.error_code)}` : "",
      object.retryable === false ? "自动重试已停止，修正后可手动触发。" : "",
    ].filter(Boolean).join("\n");
  } else if (log.event_type.startsWith("workspace.git.") && object) {
    body = textValue(object.operation);
    detail = [
      object.command ? textValue(object.command) : "",
      `总耗时：${textValue(object.elapsed_seconds)} 秒`,
      object.timeout_seconds ? `${object.timeout_kind === "idle" ? "无进展超时" : "超时"}：${textValue(object.timeout_seconds)} 秒` : "",
      gitProgressText(object as Partial<GitCommandDetail>),
      object.exit_code !== undefined && object.exit_code !== null ? `退出码：${textValue(object.exit_code)}` : "",
      object.error ? `错误：${textValue(object.error)}` : "",
    ].filter(Boolean).join("\n");
  } else if (log.event_type === "workspace.prepared" && object) {
    body = textValue(object.reason);
    detail = [object.path ? `路径：${textValue(object.path)}` : "", object.mode ? `模式：${textValue(object.mode)}` : ""]
      .filter(Boolean)
      .join("\n");
  } else if (log.event_type.startsWith("workspace.prepare.step_") && object) {
    body = [object.name, object.cwd ? `目录：${textValue(object.cwd)}` : ""]
      .filter(Boolean)
      .join(" · ");
    detail = [
      Array.isArray(object.command) ? JSON.stringify(object.command, null, 2) : "",
      object.status ? `状态：${textValue(object.status)}` : "",
      object.timeout_seconds ? `超时：${textValue(object.timeout_seconds)} 秒` : "",
      object.exit_code !== undefined && object.exit_code !== null ? `退出码：${textValue(object.exit_code)}` : "",
      object.error ? `错误：${textValue(object.error)}` : "",
    ].filter(Boolean).join("\n");
  } else if (
    (log.event_type === "workspace.prepare.started"
      || log.event_type === "workspace.prepare.completed"
      || log.event_type === "workspace.prepare.failed")
    && object
  ) {
    body = object.failed_step
      ? `失败步骤：${textValue(object.failed_step)}`
      : object.steps !== undefined
      ? `准备步骤：${textValue(object.steps)} 个`
      : "";
    detail = [
      object.cache_path ? `仓库缓存：${textValue(object.cache_path)}` : "",
      object.status ? `状态：${textValue(object.status)}` : "",
      object.exit_code !== undefined && object.exit_code !== null ? `退出码：${textValue(object.exit_code)}` : "",
      object.error ? `错误：${textValue(object.error)}` : "",
    ].filter(Boolean).join("\n");
  } else if (log.event_type.startsWith("workspace.python.") && object) {
    body = textValue(object.reason ?? object.error ?? object.venv ?? object.prefix);
    detail = [
      object.executable ? `解释器：${textValue(object.executable)}` : "",
      object.version ? `Python：${textValue(object.version)}` : "",
      object.source ? `环境来源：${({ restored: "快照恢复", inherited: "继承父工作区", created: "准备步骤生成", disabled: "当前工作区", empty: "准备步骤完成" } as Record<string, string>)[textValue(object.source)] ?? textValue(object.source)}` : "",
      Array.isArray(object.checked_modules) ? `校验模块：${object.checked_modules.map(textValue).join("、") || "仅检查解释器"}` : "",
      object.exit_code != null ? `退出码：${textValue(object.exit_code)}` : "",
      object.output ? textValue(object.output) : "",
    ].filter(Boolean).join("\n");
  } else if (log.event_type.startsWith("run.home_") && object) {
    body = object.path ? `路径：${textValue(object.path)}` : "";
    detail = [
      object.mode ? `模式：${textValue(object.mode)}` : "",
      Array.isArray(object.bridges) && object.bridges.length > 0
        ? `桥接：${object.bridges.map(textValue).join("、")}`
        : "",
      object.error ? `错误：${textValue(object.error)}` : "",
    ].filter(Boolean).join("\n");
  } else if (log.event_type === "run.started" && object) {
    body = textValue(object.agent_name);
    detail = object.config_revision ? `配置版本：${textValue(object.config_revision)}` : "";
  } else if (log.event_type === "thread.started" && object) {
    detail = object.thread_id ? `会话：${textValue(object.thread_id)}` : "";
  } else if (log.event_type === "turn.completed" && object) {
    detail = prettyValue(object.usage);
  } else if (typeof payload === "string") {
    body = payload;
  } else if (object) {
    const message = object.message ?? object.error;
    body = textValue(message);
    detail = message ? "" : prettyValue(object);
  }
  // 直接保留结构化请求元数据，时间线无需从中文文案中反推轮次。
  const carriesRound = log.event_type.startsWith("model.")
    || log.event_type === "run.tool_round_limit_warning" || log.event_type === "run.ci_diagnosis_report_only";
  const request = carriesRound && object ? {
    round: typeof object.request_round === "number" ? object.request_round : undefined,
    model: typeof object.model === "string" ? object.model : undefined,
    provider: typeof object.provider_id === "string" ? object.provider_id : undefined,
    elapsed: typeof object.elapsed_seconds === "number" ? object.elapsed_seconds : undefined,
    phase: typeof object.phase === "string" ? object.phase : undefined,
    stage: typeof object.stage === "string" ? object.stage : undefined,
  } : undefined;
  return {
    request,
    sources: [log],
    id: log.id,
    createdAt: log.created_at,
    lastCreatedAt: log.created_at,
    eventType: log.event_type,
    kind: isWarning ? "warning" : isError ? "error" : log.event_type === "turn.completed" ? "complete" : "system",
    title,
    body,
    detail,
    raw: log.payload,
    repeatCount: 1,
  };
}

function toRunMessage(log: RunLog): RunMessage {
  const payload = parsePayload(log.payload);
  const object = asObject(payload);
  if (
    (log.event_type === "item.completed"
      || log.event_type === "item.started"
      || log.event_type === "item.updated")
    && object
  ) {
    const item = asObject(object.item);
    if (item) return itemMessage(log, item);
  }
  return systemMessage(log, payload);
}

export function presentRunLogs(logs: RunLog[]): RunMessage[] {
  const messages: RunMessage[] = [];
  const pendingTools = new Map<string, RunMessage>();
  const timeoutMessageIndexes = new Map<string, number>();
  for (const log of logs) {
    // Responses SSE 属于模型基座的底层协议，用户时间线只展示统一 Agent 语义事件。
    if (log.event_type.startsWith("response.")) continue;
    // 重试可能沿用运行 ID，另一轮也可能复用调用标识，不能跨边界配对。
    if (["run.started", "turn.started", "model.request_started"].includes(log.event_type)) {
      pendingTools.clear();
      if (log.event_type === "run.started") timeoutMessageIndexes.clear();
    }
    const message = toRunMessage(log);
    // 兼容旧日志：底层停止与随后外层终态只显示一次，两条原始记录仍可查看。
    const specificTimeout = ({ "run.idle_timed_out": "agent_idle_timeout", "run.model_request_timed_out": "model_request_timeout" } as Record<string, string>)[log.event_type];
    if (log.event_type === "run.timed_out") {
      const code = textValue(asObject(parsePayload(log.payload))?.error_code);
      const index = timeoutMessageIndexes.get(`${log.run_id}:${code}`);
      if (index !== undefined) {
        const previous = messages[index];
        if (previous.body === message.body && log.created_at - previous.lastCreatedAt <= 60) {
          messages[index] = { ...message, id: previous.id, createdAt: previous.createdAt,
            sources: [...previous.sources, log],
            raw: JSON.stringify([parsePayload(previous.raw), parsePayload(message.raw)], null, 2) };
          timeoutMessageIndexes.delete(`${log.run_id}:${code}`);
          continue;
        }
      }
    }
    // 并行工具按调用标识匹配，按开始顺序排列，完成时不再额外生成一张卡片。
    if (message.toolCallId) {
      const key = JSON.stringify([log.run_id, message.toolType, message.toolCallId]);
      const pending = pendingTools.get(key);
      if (pending && log.event_type !== "item.started") {
        pending.sources.push(log);
        Object.assign(pending, message, {
          id: pending.id, createdAt: pending.createdAt, sources: pending.sources,
          body: message.body || pending.body,
          linkedRunId: message.linkedRunId ?? pending.linkedRunId,
          linkedAgentName: message.linkedAgentName ?? pending.linkedAgentName,
        });
        if (log.event_type === "item.completed") pendingTools.delete(key);
        continue;
      }
      if (log.event_type !== "item.completed") pendingTools.set(key, message);
    }
    const previous = messages.at(-1);
    // 同文回复或两次运行相同命令也可能是真实的独立操作。
    if (!message.toolType && message.kind !== "agent" && log.event_type !== "model.request_started"
        && previous && previous.sources[0].run_id === log.run_id
        && previous.eventType === message.eventType && previous.raw === message.raw) {
      previous.sources.push(log);
      previous.repeatCount += 1;
      previous.lastCreatedAt = message.createdAt;
      if (specificTimeout) timeoutMessageIndexes.set(`${log.run_id}:${specificTimeout}`, messages.length - 1);
      continue;
    }
    if (specificTimeout) timeoutMessageIndexes.set(`${log.run_id}:${specificTimeout}`, messages.length);
    messages.push(message);
  }
  return messages;
}

// 倒计时只在当前等待中展示；旧日志和已结束运行不能冒充活动重试。
export function codexVersionProbeWaitText(logs: RunLog[], running: boolean, now: number): string {
  const latest = logs.at(-1);
  if (!running || latest?.event_type !== "runtime.codex_version_retry") return "";
  const payload = asObject(parsePayload(latest.payload));
  if (!payload || typeof payload.retry_at !== "number" || !Number.isFinite(payload.retry_at)
    || typeof payload.next_attempt !== "number" || typeof payload.max_attempts !== "number") return "";
  const remaining = Math.max(0, Math.ceil(payload.retry_at - now));
  return remaining > 0
    ? `Codex CLI 版本探测：${remaining} 秒后进行第 ${payload.next_attempt} / ${payload.max_attempts} 次；可取消运行。`
    : `正在进行第 ${payload.next_attempt} / ${payload.max_attempts} 次 Codex CLI 版本探测…`;
}
