// 验证仓库详情与一键配置共用的依赖语义和改名逻辑。
import test from "node:test";
import assert from "node:assert/strict";
import { dependencyError, inspectDependencies, preflightDefaults, preflightError, renameCheck, stepDependencies } from "../src/repositoryPreflight.ts";

const steps = ["lint", "unit", "report"].map(name => ({ name, command: ["make", name] }));

test("旧仓库默认串行，启用后仍等待全部前序，显式空数组才允许独立启动", () => {
  const ci = preflightDefaults({ enabled: true, steps });
  assert.equal(ci.parallel_enabled, false);
  assert.equal(ci.max_parallel_steps, 2);
  assert.equal(ci.fail_fast, true);
  assert.deepEqual(stepDependencies(steps, 2), ["lint", "unit"]);
  const parallel = [steps[0], { ...steps[1], depends_on: [] }, steps[2]];
  assert.deepEqual(stepDependencies(parallel, 1), []);
  assert.equal(preflightError({ ...ci, parallel_enabled: true, steps: parallel }), undefined);
  assert.match(preflightError({ ...ci, max_parallel_steps: 0 })!, /并发上限/);
});

test("缺失、重名、自依赖与循环不能进入预览，旧串行配置可同名", () => {
  const ci = preflightDefaults({ enabled: true, steps: [steps[0], steps[0]] });
  assert.equal(preflightError(ci), undefined);
  assert.match(preflightError({ ...ci, parallel_enabled: true })!, /唯一/);
  assert.match(dependencyError([{ ...steps[0], depends_on: ["x"] }])!, /找不到/);
  assert.match(dependencyError([{ ...steps[0], depends_on: ["lint"] }])!, /自身/);
  assert.match(dependencyError([{ ...steps[0], depends_on: ["unit"] }, steps[1]])!, /循环/);
});

test("检查改名时同步前置引用，并保留原始草稿", () => {
  const values = [steps[0], { ...steps[1], depends_on: [] }, { ...steps[2], depends_on: ["lint"] }];
  const next = renameCheck(values, 0, "style");
  assert.deepEqual(next[2].depends_on, ["style"]);
  assert.deepEqual(next[1].depends_on, []);
  assert.deepEqual(values[2].depends_on, ["lint"]);
  assert.equal(dependencyError(next), undefined);
});

test("编辑器提示第一组可并行步骤，包括有共同前置步骤的分支", () => {
  const graph = [steps[0], steps[1], { ...steps[2], depends_on: ["lint"] }];
  assert.equal(inspectDependencies(steps).parallel, undefined);
  assert.deepEqual(inspectDependencies(graph).parallel, ["unit", "report"]);
});

test("可信预热默认关闭，支持混合配置精确分支与单层通配符", () => {
  const ci = preflightDefaults({ enabled: true, steps });
  assert.deepEqual(ci.trusted_warmup_branches, []);
  assert.equal(ci.warmup_latest_version_only, false);
  const rules = ["release/v1", "release/*", "feat/agent-1.0.*", "feat/agent-*"];
  const draft = preflightDefaults({ ...ci, trusted_warmup_branches: [...rules], warmup_latest_version_only: true });
  assert.equal(preflightDefaults(draft).warmup_latest_version_only, true);
  assert.deepEqual(draft.trusted_warmup_branches, rules);
  assert.match(preflightError({ ...draft, trusted_warmup_branches: [...rules, "release/*"] }) ?? "", /重复/);
  assert.equal(preflightError(draft), undefined);
  for (const name of ["feat/**", "feat/?", "feat/[ab]", "heads/../main", "refs/heads/dev", "HEAD", "dev:main", "dev~1"]) {
    assert.match(preflightError({ ...draft, trusted_warmup_branches: [name] }) ?? "", /可信预热/);
  }
});
