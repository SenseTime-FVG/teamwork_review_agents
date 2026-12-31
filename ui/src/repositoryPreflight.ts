import type { ReactNode } from "react";
import type { ConfigDocument, RepositoryPreflight, RepositoryPreflightStep } from "./types";

// 与事件调度共用仓库范围语义，空范围匹配全部仓库。按模板识别，避免误选依赖审核等任务。
export function hasGeneralReview(document: Pick<ConfigDocument, "rules" | "agents">, repositoryId: string) {
  return document.rules.some((rule) => rule.enabled !== false
    && (!rule.repositories?.length || rule.repositories.includes(repositoryId))
    && rule.agents.some((id) => document.agents[id]?.prompt_file?.split(/[\\/]/).pop() === "general-review.md"));
}

// 详情页可手动运行已保存的 CI，向导只编辑草稿并展示所选规则。
export type RepositoryPreflightProps = {
  platform: "GitHub" | "GitLab";
  agents: ConfigDocument["agents"];
  value?: RepositoryPreflight;
  disabled?: boolean;
  action?: ReactNode;
  ruleHint?: ReactNode;
  onChange: (value: Required<RepositoryPreflight>) => void;
};

// 与服务端默认值一致，显式关闭诊断、缓存等设置时保留原选择。
export function preflightDefaults(value?: RepositoryPreflight): Required<RepositoryPreflight> {
  return {
    enabled: value?.enabled ?? false,
    cache_enabled: value?.cache_enabled ?? true,
    parallel_enabled: value?.parallel_enabled ?? false,
    max_parallel_steps: value?.max_parallel_steps ?? 2,
    fail_fast: value?.fail_fast ?? true,
    publish_failure_comment: value?.publish_failure_comment ?? false,
    failure_diagnosis_enabled: value?.failure_diagnosis_enabled ?? true,
    failure_diagnosis_agent: value?.failure_diagnosis_agent ?? "ci-failure-diagnoser",
    status_context: value?.status_context ?? "teamwork/local-ci",
    timeout_seconds: value?.timeout_seconds ?? 1800,
    max_output_bytes: value?.max_output_bytes ?? 1_000_000,
    prepare_steps: value?.prepare_steps ?? [],
    steps: value?.steps ?? [],
    snapshot_enabled: value?.snapshot_enabled ?? false,
    snapshot_paths: value?.snapshot_paths ?? [],
    snapshot_inputs: value?.snapshot_inputs ?? [],
    trusted_warmup_branches: value?.trusted_warmup_branches ?? [],
    warmup_latest_version_only: value?.warmup_latest_version_only ?? false,
    runtime_cache_paths: value?.runtime_cache_paths ?? [],
    runtime_cache_inputs: value?.runtime_cache_inputs ?? [],
    cancel_superseded: value?.cancel_superseded ?? true,
    environment: value?.environment ?? {},
  };
}

// 向导请求错误不会回显原始输入，先在当前步骤指出需要修正的具体字段。
export function preflightError(value?: Required<RepositoryPreflight>): string | undefined {
  if (!value?.enabled) return;
  const positive = (n: number) => Number.isInteger(n) && n > 0;
  if (!value.status_context.trim()) return "请填写 CI 状态名称。";
  if (!positive(value.timeout_seconds)) return "CI 总超时必须是正整数。";
  if (!positive(value.max_output_bytes)) return "最大日志字节数必须是正整数。";
  if (!positive(value.max_parallel_steps)) return "单次 CI 并发上限必须是正整数。";
  // 仅允许单层星号，规则在后台按开放请求的目标分支展开。
  const branches = value.trusted_warmup_branches;
  if (branches.some(name => !name || name === "HEAD" || name === "@" || /^(-|refs\/)/.test(name)
    || name.endsWith(".") || name.includes("..") || name.includes("@{") || name.includes("**")
    || /[\x00-\x20\x7f~^:?\[\\]/.test(name)
    || name.split("/").some(part => !part || part.startsWith(".") || part.endsWith(".lock")))) {
    return "可信预热分支只支持分支名和单层 * 通配符，不支持 ** 或 Git 引用。";
  }
  if (new Set(branches).size !== branches.length) return "可信预热分支规则不能重复。";
  if (!value.steps.length) return "启用本地 CI 时至少需要一个命令步骤。";
  if (value.snapshot_enabled && !(value.cache_enabled && value.prepare_steps.length && value.snapshot_paths.length)) {
    return "启用依赖快照需要开启仓库缓存，添加准备步骤并填写产物目录。";
  }
  for (const [label, steps] of [["准备步骤", value.prepare_steps], ["步骤", value.steps]] as const) {
    for (const [index, step] of steps.entries()) {
      if (!step.name.trim()) return `请填写 CI ${label} ${index + 1} 的名称。`;
      if (!step.command[0]?.trim()) return `请填写 CI ${label} ${index + 1} 的执行程序。`;
      if (step.timeout_seconds != null && !positive(step.timeout_seconds)) {
        return `CI ${label} ${index + 1} 的超时必须是正整数或留空。`;
      }
    }
  }
  if (value.parallel_enabled) return dependencyError(value.steps);
}

// 依赖为空时保留显式空列表，不能与默认串行语义混淆。
export function stepDependencies(steps: RepositoryPreflightStep[], index: number): string[] {
  return steps[index].depends_on ?? steps.slice(0, index).map(step => step.name);
}

// 用与服务端一致的前置关系检查向导草稿、改名和调整顺序后的循环。
export function inspectDependencies(steps: RepositoryPreflightStep[]): {error?: string; parallel?: string[]} {
  let parallel: string[] | undefined;
  const graph = new Map(steps.map((step, i) => [step.name, new Set(stepDependencies(steps, i))]));
  if (graph.size !== steps.length || steps.some(step => !step.name.trim())) return { error: "并行检查的步骤名称必须非空且唯一。" };
  for (const [name, deps] of graph) {
    if (deps.has(name)) return { error: `步骤「${name}」不能依赖自身。` };
    for (const dep of deps) if (!graph.has(dep)) return { error: `步骤「${name}」找不到前置步骤「${dep}」。` };
  }
  while (graph.size) {
    const ready = [...graph].filter(([, deps]) => deps.size === 0);
    if (!ready.length) return { error: `存在循环依赖，请调整前置步骤或顺序（${[...graph.keys()].join("、")}）。` };
    // 只展示第一次可并行的分支，后续调度由实际完成时间决定。
    if (!parallel && ready.length > 1) parallel = ready.map(([name]) => name);
    for (const [name] of ready) {
      graph.delete(name);
      for (const deps of graph.values()) deps.delete(name);
    }
  }
  return { parallel };
}

export function dependencyError(steps: RepositoryPreflightStep[]): string | undefined {
  return inspectDependencies(steps).error;
}

// 同时更新其他步骤的显式引用，隐式顺序依赖由当前列表计算。
export function renameCheck(steps: RepositoryPreflightStep[], index: number, name: string): RepositoryPreflightStep[] {
  const old = steps[index].name;
  return steps.map((step, i) => {
    if (i === index) return { ...step, name };
    if (!step.depends_on?.includes(old)) return step;
    return { ...step, depends_on: step.depends_on.map(dep => dep === old ? name : dep) };
  });
}
