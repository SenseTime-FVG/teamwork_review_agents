import type { Rule, RuleDeduplication } from "./types";

// 原布尔值直接往返，只有用户明确选择跨轮时才保存扩展值。
export const dedupDimensions = [
  { key: "deduplicate_per_scan", name: "MR / PR" },
  { key: "deduplicate_source_branch_per_scan", name: "源分支" },
  { key: "deduplicate_target_branch_per_scan", name: "目标分支" },
] as const;

export const dedupOptions = [
  { value: "off", label: "关闭" },
  { value: "scan", label: "单轮去重" },
  { value: "across_scans", label: "跨轮去重" },
];

export function dedupSelection(mode?: RuleDeduplication) {
  return mode === "across_scans" ? mode : mode ? "scan" : "off";
}

export function dedupSetting(selection: string): RuleDeduplication {
  return selection === "across_scans" ? selection : selection === "scan";
}

// 列表直接展示各自的范围，不必进入编辑器核对。
export function dedupLabels(rule: Rule) {
  const labels = dedupDimensions.flatMap(({ key, name }) => {
    const mode = rule[key];
    return mode ? [name + (mode === "across_scans" ? " 跨轮去重" : " 单轮去重")] : [];
  });
  return labels.length ? labels : ["逐事件触发"];
}
