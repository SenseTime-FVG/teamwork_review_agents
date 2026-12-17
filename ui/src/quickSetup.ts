import type { ConfigDocument, Repository, RepositoryPreflight, Rule, ScheduledRule } from "./types";
import type { RepositoryVariables } from "./repositoryEnvironment";

export type SetupRule = { key: string; kind: "event" | "scheduled"; rule: Rule | ScheduledRule };

// 两类规则使用各自稳定名称，不依赖内置规则数量或数组下标。
export function setupRules(document: ConfigDocument): SetupRule[] {
  return [
    ...document.rules.map((rule) => ({ key: `event:${rule.name}`, kind: "event" as const, rule })),
    ...document.scheduled_rules.map((rule) => ({ key: `scheduled:${rule.name}`, kind: "scheduled" as const, rule })),
  ];
}

// 新仓库默认只继承已启用的“全部”；已有仓库按实际范围回填。
export function initialSetupRules(rules: SetupRule[], repositoryId?: string): string[] {
  return rules.filter(({ rule }) => rule.enabled !== false && (
    !rule.repositories?.length || Boolean(repositoryId && rule.repositories.includes(repositoryId))
  )).map(({ key }) => key);
}

// 展开实际允许委托的 Agent，循环和多个根规则引用同一 Agent 时均去重。
export function setupAgents(document: ConfigDocument, selected: string[]): string[] {
  const pending = setupRules(document).filter(({ key }) => selected.includes(key)).flatMap(({ rule }) => rule.agents);
  const seen = new Set<string>();
  while (pending.length) {
    const name = pending.shift()!;
    if (seen.has(name)) continue;
    seen.add(name);
    pending.push(...(document.agents[name]?.allowed_sub_agents ?? []));
  }
  return [...seen];
}

// 与后台的连接复用顺序一致，已有仓库优先沿用自己的连接和自定义凭证名。
export function setupProvider(document: ConfigDocument, repository: Repository | undefined, kind: string, baseUrl: string) {
  const endpoint = baseUrl.trim().replace(/\/+$/, "");
  const id = repository?.provider ?? Object.keys(document.providers).find(key => {
    const provider = document.providers[key];
    return provider.kind === kind && String(provider.base_url).replace(/\/+$/, "") === endpoint;
  });
  const tokenName = String((id && document.providers[id]?.token_env) || (kind === "github" ? "GITHUB_TOKEN" : "GITLAB_TOKEN"));
  // 尚未注册的平台只在编辑器的内存视图中占位，最终 ID 由后台生成。
  return { id: id ?? "", tokenName };
}

// 规则改变时只展示和提交仍在范围内的 Agent，隐藏的草稿可在重新勾选时恢复。
export function setupAgentEntries<T>(entries: Record<string, T>, agents: string[]): Record<string, T> {
  return Object.fromEntries(Object.entries(entries).filter(([name]) => agents.includes(name)));
}

export function setupVariables(
  repository: Repository | undefined, draft: RepositoryVariables, agents: string[], tokenName: string,
) {
  const all = draft.agent_environment ?? repository?.agent_environment ?? {};
  const visible = {
    environment: Object.fromEntries(Object.entries(draft.environment ?? repository?.environment ?? {})
      .filter(([name]) => name !== tokenName)),
    agent_environment: setupAgentEntries(all, agents),
  };
  // 跳过时不提交该层，显式删除最后一项时则提交空对象。
  const request: RepositoryVariables = {};
  if (draft.environment !== undefined) request.environment = visible.environment;
  if (draft.agent_environment !== undefined) {
    request.agent_environment = Object.fromEntries(Object.entries(visible.agent_environment)
      .filter(([, values]) => Object.keys(values).length));
  }
  function update(patch: RepositoryVariables): RepositoryVariables {
    if (!("agent_environment" in patch)) return { ...draft, ...patch };
    const hidden = Object.entries(all).filter(([name]) => !agents.includes(name));
    return { ...draft, agent_environment: { ...Object.fromEntries(hidden), ...patch.agent_environment } };
  }
  return { visible, request, update };
}

// 只看选中的事件规则。原本关闭的规则在第 3 步勾选后将对当前仓库开启。
export function setupPreflight(document: ConfigDocument, selected: string[], draft?: Required<RepositoryPreflight>) {
  const rules = document.rules.filter(rule => rule.run_preflight && selected.includes(`event:${rule.name}`));
  // 未编辑时不提交，关闭时仅保存开关，避免隐藏的草稿覆盖已保存的命令。
  const request = draft === undefined ? undefined : draft.enabled ? draft : { enabled: false };
  return { rules: rules.map(rule => rule.name), request };
}

// 保留完整触发信息，定时规则无需用户重新输入周期。
export function setupRuleDescription(item: SetupRule): string {
  if (item.kind === "event") {
    const rule = item.rule as Rule;
    return rule.events.join("、") + (rule.run_preflight ? " · 执行仓库 CI" : "");
  }
  const schedule = (item.rule as ScheduledRule).schedule;
  if (schedule.kind === "cron") return `${schedule.cron} · ${schedule.timezone ?? "Asia/Shanghai"}`;
  return `每 ${schedule.interval_value ?? 1} ${{ minutes: "分钟", hours: "小时", days: "天" }[schedule.interval_unit ?? "hours"]}`;
}
