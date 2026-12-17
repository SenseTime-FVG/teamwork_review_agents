import type { ReactNode } from "react";
import type { ConfigDocument, RepositoryPreflight } from "./types";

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
    publish_failure_comment: value?.publish_failure_comment ?? false,
    failure_diagnosis_enabled: value?.failure_diagnosis_enabled ?? true,
    failure_diagnosis_agent: value?.failure_diagnosis_agent ?? "ci-failure-diagnoser",
    status_context: value?.status_context ?? "teamwork/local-ci",
    timeout_seconds: value?.timeout_seconds ?? 1800,
    max_output_bytes: value?.max_output_bytes ?? 1_000_000,
    steps: value?.steps ?? [],
  };
}

// 向导请求错误不会回显原始输入，先在当前步骤指出需要修正的具体字段。
export function preflightError(value?: Required<RepositoryPreflight>): string | undefined {
  if (!value?.enabled) return;
  const positive = (n: number) => Number.isInteger(n) && n > 0;
  if (!value.status_context.trim()) return "请填写 CI 状态名称。";
  if (!positive(value.timeout_seconds)) return "CI 总超时必须是正整数。";
  if (!positive(value.max_output_bytes)) return "最大日志字节数必须是正整数。";
  if (!value.steps.length) return "启用本地 CI 时至少需要一个命令步骤。";
  for (const [index, step] of value.steps.entries()) {
    if (!step.name.trim()) return `请填写 CI 步骤 ${index + 1} 的名称。`;
    if (!step.command[0]?.trim()) return `请填写 CI 步骤 ${index + 1} 的执行程序。`;
    if (step.timeout_seconds != null && !positive(step.timeout_seconds)) {
      return `CI 步骤 ${index + 1} 的超时必须是正整数或留空。`;
    }
  }
}
