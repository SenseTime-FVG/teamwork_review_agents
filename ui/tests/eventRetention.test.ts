import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

test("旧配置呈现独立的事件保留默认值，输入只修改对应的正整数字段", () => {
  // 与后端配置验证配套，检查界面默认值及保存键。
  const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
  const defaults = app.slice(app.indexOf("function normalizeDocument"), app.indexOf("...(value.web ?? {})"));
  for (const [key, value] of [
    ["event_retention_days", 60],
    ["unmatched_event_retention_days", 30],
    ["event_retention_limit", 10000],
    ["standalone_ci_retention_days", 60],
    ["standalone_ci_retention_limit", 5000],
    ["standalone_agent_retention_days", 60],
    ["standalone_agent_retention_limit", 5000],
  ]) {
    assert.ok(defaults.includes(`${key}: ${value}`));
    assert.ok(app.includes(`min={1} value={Number(props.document.web.${key})} onChange={(value) => patchSection("web", "${key}", Number(value))}`));
  }
});
