import type { ConfigDocument, Repository } from "./types";

// 每个 Agent 的模板单独解析，返回名称与可展示的失败原因，不传递变量值。
export type AgentPromptCatalog = {
  names: Record<string, string[]>;
  errors: Record<string, string>;
  reserved: string[];
};

export function repositoryVariableNames(
  document: ConfigDocument, repository: Repository, catalog: AgentPromptCatalog,
): string[] {
  const provider = document.providers[repository.provider];
  const names = new Set<string>();
  const hidden = new Set([...catalog.reserved, ...Object.keys(repository.environment ?? {})]);
  // 仓库切换平台时仅提示当前连接的凭据名，其他连接的凭据仍可手工配置。
  for (const item of Object.values(document.providers)) {
    if (item.token_env && item.token_env !== provider?.token_env) hidden.add(String(item.token_env));
  }
  if (provider?.token_env) names.add(String(provider.token_env));
  if (provider?.kind === "gitlab") names.add("GITLAB_HOST");
  for (const name of Object.keys(document.environment.global)) names.add(name);
  for (const [id, agent] of Object.entries(document.agents)) {
    for (const name of Object.keys(agent.environment ?? {})) names.add(name);
    for (const name of catalog.names[id] ?? []) names.add(name);
  }
  // 独立项可以提升为公共配置，其他仓库的独立变量不出现在当前列表。
  for (const overrides of Object.values(repository.agent_environment ?? {})) {
    for (const name of Object.keys(overrides)) names.add(name);
  }
  return [...names].filter((name) => !hidden.has(name) && /^[A-Za-z][A-Za-z0-9_]*$/.test(name));
}
