// 验证超时配置与状态文案，避免把远端等待、本地执行和子任务总时限混为一谈。
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { hasGeneralReview } from "../src/repositoryPreflight.ts";
import type { Rule } from "../src/types.ts";

const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");

test("保留全局等待超时，仓库页改为远端 CI 审核策略", () => {
  assert.ok(app.includes("作为子 Agent 的总超时（秒）"));
  assert.ok(app.includes("作为普通主 Agent 运行时无固定总时限"));
  assert.ok(app.includes("用于 CI 失败诊断或作为子 Agent 时，此值是总时限"));
  assert.ok(app.includes("remote_ci_wait_timeout_seconds ?? 1800"));
  assert.ok(!app.includes("远端 CI 等待超时（分钟，可选）"));
  assert.ok(app.includes('label="远端 CI 审核策略"'));
  assert.ok(app.includes('repository.review_remote_ci_policy ?? "check"'));
  assert.ok(app.includes("hasGeneralReview(props.document, repository.id)"));
  assert.ok(app.includes("CI 总超时（秒）"));
});

test("通用审核按已启用的事件规则、仓库范围和模板识别，不依赖 Agent 名称", () => {
  const agents = {
    renamed: { prompt_file: "prompts/general-review.md" },
    windows: { prompt_file: "prompts\\general-review.md" },
    "general-reviewer": { prompt_file: "prompts/依赖review.md" },
  };
  const rule: Rule = { name: "检查", agents: ["renamed"], events: ["change_request.opened"] };
  const visible = (...rules: Rule[]) => hasGeneralReview({ rules, agents }, "demo");
  assert.equal(visible(), false);
  assert.equal(visible(rule), true);
  assert.equal(visible({ ...rule, repositories: [] }), true);
  assert.equal(visible({ ...rule, enabled: false }), false);
  assert.equal(visible({ ...rule, repositories: ["other"] }), false);
  assert.equal(visible({ ...rule, agents: ["missing", "general-reviewer"] }), false);
  assert.equal(visible({ ...rule, agents: ["windows"], repositories: ["demo"] }), true);
});

test("CI 到期显示待处理和固定截止时间，不承诺自动恢复或合并", () => {
  assert.ok(app.includes("等待超时，待处理"));
  assert.ok(app.includes("轮询不重置期限"));
  assert.ok(app.includes("不会自动从头重跑或合并"));
});
