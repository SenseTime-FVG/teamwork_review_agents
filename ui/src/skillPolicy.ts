import type { AgentSkillPolicies, ConfigDocument, SkillPolicy } from "./types";

// SKILL 页和一键配置共用 ID 生成规则，保留导入文件中的原始 Skill 名称。
export function uniqueSkillId(skills: ConfigDocument["skills"], name = `skill-${Object.keys(skills).length + 1}`): string {
  const base = name.toLowerCase().replace(/[^a-z0-9._-]+/g, "-").replace(/^[-._]+|[-._]+$/g, "") || "skill";
  let id = base;
  let index = 2;
  while (Object.hasOwn(skills, id)) id = `${base}-${index++}`;
  return id;
}

// 先检查键是否存在，独立项显式禁用时不能回退到交集。
export function effectiveSkills(
  registered: string[], repository: SkillPolicy, agent: SkillPolicy,
  overrides: AgentSkillPolicies, name: string,
): string[] {
  const expand = (policy: SkillPolicy) => policy === "all" ? registered : policy ?? [];
  if (Object.hasOwn(overrides, name)) return expand(overrides[name]);
  if (agent === "all") return expand(repository);
  if (repository === "all") return expand(agent);
  const allowed = new Set(repository);
  return expand(agent).filter((key) => allowed.has(key));
}

// 仅处理固定列表。删除最后一个 Skill 后保留显式禁止，不能恢复继承或放开全部。
export function editSkillList(policy: SkillPolicy, id: string, replacement?: string): SkillPolicy {
  if (!Array.isArray(policy)) return policy;
  return replacement === undefined
    ? policy.filter((key) => key !== id)
    : policy.map((key) => key === id ? replacement : key);
}

export function editSkillOverrides(overrides: AgentSkillPolicies, id: string, replacement?: string): AgentSkillPolicies {
  return Object.fromEntries(Object.entries(overrides).map(([name, policy]) =>
    [name, editSkillList(policy, id, replacement)],
  ));
}

// 全局 Skill 改名或删除时同步维护三处引用，保留未配置的字段。
export function updateSkillReferences(document: ConfigDocument, id: string, replacement?: string): ConfigDocument {
  const edit = (policy?: SkillPolicy) => policy === undefined ? undefined : editSkillList(policy, id, replacement);
  return {
    ...document,
    agents: Object.fromEntries(Object.entries(document.agents).map(([name, agent]) =>
      [name, { ...agent, skills: edit(agent.skills) }],
    )),
    repositories: document.repositories.map((repo) => ({
      ...repo,
      allowed_skills: edit(repo.allowed_skills),
      agent_skills: repo.agent_skills && editSkillOverrides(repo.agent_skills, id, replacement),
    })),
  };
}

// 输入时保留原 ID 作为卡片的键，防止逐字改名导致输入框失焦和重复检查目录。
export type SkillIdDraft = { id: string; value: string };

export function previewSkillId(document: ConfigDocument, { id, value }: SkillIdDraft) {
  const nextId = value.trim();
  if (!nextId) return { document, error: "配置 ID 不能为空" };
  if (nextId === id) return { document, error: "" };
  if (Object.hasOwn(document.skills, nextId)) return { document, error: "配置 ID 已存在" };

  // 失焦和直接保存使用同一份结果，配置键与三处策略引用一起替换。
  const skills = Object.fromEntries(Object.entries(document.skills).map(([key, skill]) =>
    [key === id ? nextId : key, skill],
  ));
  return { document: { ...updateSkillReferences(document, id, nextId), skills }, error: "" };
}

// 预览区保留动态全部和固定列表的区别。
export function policyLabel(policy: SkillPolicy): string {
  if (policy === "all") return "全部";
  return policy?.length ? policy.join("、") : "禁止所有";
}
