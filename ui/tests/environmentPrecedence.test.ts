import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { repositoryVariableNames } from "../src/repositoryEnvironment.ts";
import type { ConfigDocument, Repository } from "../src/types.ts";

// 四层配置对优先级的表述须一致，候选只使用本地模拟名称。
const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");

test("全局环境展示独立配置、仓库公共、Agent 自身和全局的优先级", () => {
  assert.match(app, /title="全局环境变量"\s+description="仓库内 Agent 独立配置优先，其次是仓库公共、Agent 自身和全局配置/);
  assert.match(app, /props.description \?\? "仓库内 Agent 独立配置优先/);
});

test("仓库公共、独立环境和 Agent 页面明确覆盖和继承范围", () => {
  assert.match(app, /title="仓库公共环境变量"[\s\S]*?同名变量覆盖 Agent 自身和全局配置/);
  assert.match(app, /Agent 独立环境变量[\s\S]*?子 Agent 使用自己的配置/);
  assert.match(app, /title="Agent 环境变量"\s+description="Agent 环境变量覆盖全局默认，仓库公共变量和仓库内 Agent 独立变量可依次覆盖同名项/);
});

test("公共候选合并当前平台、全局、Agent、模板与本仓库独立名称，排除公共已配项", () => {
  const repo = {
    provider: "gitlab", environment: { CONFIGURED: "", GITLAB_TOKEN: "mock" },
    agent_environment: { reviewer: { INDEPENDENT: "mock" } },
  } as unknown as Repository;
  const document = {
    environment: { global: { GLOBAL: "x", GITHUB_TOKEN: "mock", CONFIGURED: true } },
    providers: { gitlab: { kind: "gitlab", token_env: "GITLAB_TOKEN" }, github: { token_env: "GITHUB_TOKEN" } },
    agents: { reviewer: { environment: { AGENT: "x", RUN_ID: "x" } }, child: {} },
    repositories: [repo, { environment: { OTHER_REPO: "x" } }],
  } as unknown as ConfigDocument;
  const catalog = { names: { reviewer: ["AGENT", "PROMPT", "CONFIGURED"], child: ["CHILD", "PROMPT"] },
    errors: {}, reserved: ["RUN_ID"] };
  assert.deepEqual(repositoryVariableNames(document, repo, catalog),
    ["GITLAB_HOST", "GLOBAL", "AGENT", "PROMPT", "CHILD", "INDEPENDENT"]);
  const restored = repositoryVariableNames(document, { ...repo, environment: {} }, catalog);
  assert.ok(restored.includes("GITLAB_TOKEN") && restored.includes("CONFIGURED"));
});
