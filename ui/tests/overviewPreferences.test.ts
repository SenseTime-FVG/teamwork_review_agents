import assert from "node:assert/strict";
import test from "node:test";
import { EVENT_STATUS_FILTER_OPTIONS, eventQueryStatuses } from "../src/eventStatusPresentation.ts";
import {
  readOverviewFilter, readOverviewScope, saveOverviewFilter, saveOverviewScope,
} from "../src/overviewPreferences.ts";
import { overviewQuery, type OverviewFilter } from "../src/overviewScope.ts";

const events: OverviewFilter = {
  repositoryId: "", number: "", status: "", statuses: [],
  limit: 10, page: 1, sortBy: "occurred_at", sortDirection: "desc",
};
const changes: OverviewFilter = { ...events, sortBy: "updated_at" };
const changeOptions = [{ value: "opened" }, { value: "merged" }];
const readEvents = () => readOverviewFilter("events", events, EVENT_STATUS_FILTER_OPTIONS);
const readChanges = () => readOverviewFilter("change-requests", changes, changeOptions);

// 只模拟浏览器存储，保证每个用例从空站点开始。
const storage = new Map<string, string>();
test.beforeEach(() => {
  storage.clear();
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: { localStorage: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
    } },
  });
});

test("顶部范围和两张表独立保存，主动恢复全部状态后不再沿用旧选择", () => {
  assert.equal(readOverviewScope(), "");
  assert.deepEqual(readChanges(), changes);
  assert.deepEqual(readEvents(), events);
  saveOverviewScope("A");
  assert.equal(readOverviewScope(), "A");
  saveOverviewScope("");
  const first = {
    ...changes, repositoryId: "A", statuses: ["opened", "merged"],
    limit: 37, page: 3, sortBy: "scanned_at", sortDirection: "asc",
  } satisfies OverviewFilter;
  const second = {
    ...events, repositoryId: "B", number: "561", statuses: ["pending", "failed"],
    limit: 50, page: 2, sortBy: "number",
  } satisfies OverviewFilter;
  saveOverviewFilter("change-requests", first);
  saveOverviewFilter("events", second);
  assert.equal(readOverviewScope(), "");
  assert.deepEqual(readChanges(), first);
  assert.deepEqual(readEvents(), second);
  saveOverviewFilter("events", { ...events, limit: null, page: 2 });
  assert.deepEqual(readEvents(), { ...events, limit: null });
  assert.deepEqual(readChanges(), first);
});

test("排除未触发保留快捷项，重新查询时才展开，存储中只包含查询条件", () => {
  const filter = { ...events, number: "561", statuses: ["exclude_unmatched"], page: 4 };
  const extended = { ...filter, selectedIds: ["行标识"], token: "凭据" };
  saveOverviewFilter("events", extended);
  const restored = readEvents();
  assert.deepEqual(restored, filter);
  const raw = JSON.parse([...storage.values()][0]);
  assert.deepEqual(raw.statuses, ["exclude_unmatched"]);
  assert.equal("selectedIds" in raw || "token" in raw, false);
  const request = new URLSearchParams(overviewQuery({
    ...restored, statuses: eventQueryStatuses(restored.statuses),
  }, "", true));
  assert.equal(request.get("number"), "561");
  assert.equal(request.get("page"), "4");
  assert.deepEqual(request.getAll("status"), [
    "pending", "waiting_for_space", "processing", "triggered", "completed", "failed", "cancelled",
  ]);
});

test("失效字段独立回退，损坏记录不影响另一张表", () => {
  saveOverviewFilter("events", events);
  const [key] = storage.keys();
  saveOverviewFilter("change-requests", { ...changes, limit: 20 });
  storage.set(key, JSON.stringify({
    repositoryId: "demo", statuses: ["failed", "opened", "failed", null],
    number: "-5", limit: -1, page: 3.2, sortBy: "updated_at", sortDirection: "invalid",
  }));
  assert.deepEqual(readEvents(), { ...events, repositoryId: "demo", statuses: ["failed"] });
  for (const invalid of ["{", "null", "false", "[]"]) {
    storage.set(key, invalid);
    assert.deepEqual(readEvents(), events);
  }
  assert.deepEqual(readChanges(), { ...changes, limit: 20 });
});

test("浏览器拒绝读写时筛选记忆回退默认值，不抛出异常", () => {
  Object.defineProperty(window, "localStorage", {
    get() { throw new Error("禁止访问"); },
  });
  saveOverviewScope("demo");
  saveOverviewFilter("events", { ...events, limit: 50 });
  assert.equal(readOverviewScope(), "");
  assert.deepEqual(readEvents(), events);
});
