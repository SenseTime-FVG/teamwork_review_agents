import type { OverviewFilter, OverviewSortField } from "./overviewScope";

// 顶部范围和两张表独立保存，修改一张表不会把另一张表的旧值写回。
export type OverviewList = "change-requests" | "events";
const prefix = "teamwork-review-agents-overview-v1:";
const sortFields: Record<OverviewList, OverviewSortField[]> = {
  "change-requests": ["number", "updated_at", "scanned_at", "latest_event_at"],
  events: ["number", "occurred_at"],
};

function read(key: OverviewList | "scope"): unknown {
  try {
    return JSON.parse(window.localStorage.getItem(prefix + key) ?? "null");
  } catch {
    // 浏览器限制存储或记录损坏时，当前页面仍可正常筛选。
    return null;
  }
}

function write(key: OverviewList | "scope", value: unknown) {
  try {
    window.localStorage.setItem(prefix + key, JSON.stringify(value));
  } catch {
    // 配额耗尽时保留组件内的选择，不影响列表查询。
  }
}

export function readOverviewScope(): string {
  const value = read("scope");
  return typeof value === "string" ? value : "";
}

export function saveOverviewScope(repositoryId: string) {
  write("scope", repositoryId);
}

// 只存菜单选择，不存请求里展开的状态、批量勾选和行数据。
export function saveOverviewFilter(list: OverviewList, filter: OverviewFilter) {
  const { repositoryId, statuses, limit, page, sortBy, sortDirection } = filter;
  write(list, {
    repositoryId, statuses, limit, page, sortBy, sortDirection,
    ...(list === "events" ? { number: filter.number } : {}),
  });
}

function positiveInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

export function readOverviewFilter(
  list: OverviewList,
  defaults: OverviewFilter,
  options: readonly { value: string }[],
): OverviewFilter {
  const stored = read(list);
  if (!stored || typeof stored !== "object" || Array.isArray(stored)) return defaults;
  const value = stored as Partial<OverviewFilter>;
  // 只接受当前表支持的状态和排序，避免旧选项让接口持续返回参数错误。
  const allowed = new Set(options.map(option => option.value));
  const statuses = Array.isArray(value.statuses)
    ? [...new Set(value.statuses.filter(status => allowed.has(status)))]
    : defaults.statuses;
  const limit = value.limit === null || positiveInteger(value.limit) ? value.limit : defaults.limit;
  return {
    ...defaults,
    repositoryId: typeof value.repositoryId === "string" ? value.repositoryId : defaults.repositoryId,
    number: list === "events" && typeof value.number === "string" && /^\d+$/.test(value.number)
      && positiveInteger(Number(value.number)) ? value.number : defaults.number,
    statuses,
    limit,
    page: limit !== null && positiveInteger(value.page) ? value.page : 1,
    sortBy: value.sortBy && sortFields[list].includes(value.sortBy) ? value.sortBy : defaults.sortBy,
    sortDirection: value.sortDirection === "asc" || value.sortDirection === "desc"
      ? value.sortDirection : defaults.sortDirection,
  };
}
