import type { EnvironmentMap, EnvironmentVariable } from "./types";

// 模板识别结果、全局默认值和已保存的配置独立于本次编辑草稿。
export type PromptEnvironment = {
  names: readonly string[];
  globals: EnvironmentMap;
  saved?: EnvironmentMap;
  error?: string;
};

// 自动补出的行只用于展示，显式配置（包括空字符串和布尔值）始终优先。
export function promptEnvironmentEntries(
  configured: EnvironmentMap,
  { names, globals }: PromptEnvironment,
  protectedNames: ReadonlySet<string>,
  pending: Record<string, EnvironmentVariable>,
): [string, EnvironmentMap[string]][] {
  const ordered = new Set([...names, ...Object.keys(configured)]);
  return Array.from(ordered, (name) => {
    if (Object.hasOwn(configured, name)) return [name, configured[name]];
    if (Object.hasOwn(pending, name)) return [name, pending[name]];
    // 不复制全局值或宿主机引用，避免保存其他配置时改变继承关系。
    const inherited = globals[name];
    const secret = protectedNames.has(name)
      || (typeof inherited === "object" && inherited?.secret === true);
    return [name, {
      value: "",
      secret,
      expose_to_prompt: !secret,
      expose_to_process: false,
    }];
  });
}

// 新增的提示行在填写前可以调整开关，清空新值时也恢复为占位。
// 已经明确保存的变量仍允许用户将值设为空字符串。
export function isUnfilledPromptVariable(
  name: string,
  variable: EnvironmentVariable,
  { names, saved }: PromptEnvironment,
  configured: EnvironmentMap,
): boolean {
  const existing = Object.hasOwn(saved ?? {}, name) && Object.hasOwn(configured, name);
  return names.includes(name) && !existing && !variable.from_system && !variable.value;
}

// 填写后又清空最后一项时，保留原配置中未设置 environment 的状态。
export function agentEnvironmentDraft(value: EnvironmentMap, saved?: EnvironmentMap): EnvironmentMap | undefined {
  return saved === undefined && Object.keys(value).length === 0 ? undefined : value;
}
