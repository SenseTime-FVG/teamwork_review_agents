import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { initialSetupRules, setupAgents, setupPreflight, setupProvider, setupRuleDescription, setupRules, setupVariables } from "../src/quickSetup.ts";
import { preflightDefaults, preflightError } from "../src/repositoryPreflight.ts";
import type { ConfigDocument, Repository } from "../src/types.ts";

// 数据刻意使用非内置名称和跨类别同名规则，避免向导隐式绑定模板。
const document = {
  rules: [
    { name: "future-rule", events: ["change_request.opened"], agents: ["root"] },
    { name: "limited", events: [], agents: ["child"], repositories: ["old"] },
    { name: "off", events: [], agents: [], enabled: false },
  ],
  scheduled_rules: [{ name: "future-rule", agents: ["root"], schedule: { kind: "interval", interval_value: 2, interval_unit: "days" } }],
  agents: { root: { allowed_sub_agents: ["child"] }, child: { allowed_sub_agents: ["root"] } },
} as unknown as ConfigDocument;

test("动态展示全部规则，不混淆两类同名规则", () => {
  const rules = setupRules(document);
  assert.equal(rules.length, 4);
  assert.equal(new Set(rules.map((item) => item.key)).size, 4);
  assert.equal(setupRuleDescription(rules[3]), "每 2 天");
  assert.deepEqual(initialSetupRules(rules), ["event:future-rule", "scheduled:future-rule"]);
  assert.deepEqual(initialSetupRules(rules, "old"), ["event:future-rule", "event:limited", "scheduled:future-rule"]);
});

test("Skill 分配包含 sub-agent，循环和重复引用去重", () => {
  assert.deepEqual(setupAgents(document, ["event:future-rule", "scheduled:future-rule"]), ["root", "child"]);
  assert.deepEqual(setupAgents(document, []), []);
});

test("向导草稿不写本地存储，不调用即时执行 API，取消与返回不保存", () => {
  const source = readFileSync(new URL("../src/QuickSetupWizard.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(source, /localStorage|sessionStorage|\/api\/control\/scan|\/api\/runs/);
  assert.match(source, /\/api\/setup\/preview/);
  assert.match(source, /\/api\/setup\/complete/);
  assert.match(source, /aria-label=\{showToken/);
  assert.match(source, /showModal\(\)/);
  assert.match(source, /const steps = \["选择平台", "仓库与凭证", "选择规则", "配置 Skill", "配置环境变量", "本地 CI 门禁", "检查与完成"\]/);
});

test("第 2 步和第 5 步共用平台凭据名，已有仓库优先使用原连接", () => {
  const config = { ...document, providers: {
    first: { kind: "github", base_url: "https://api.github.com", token_env: "FIRST_TOKEN" },
    other: { kind: "github", base_url: "https://api.github.com", token_env: "OTHER_TOKEN" },
  } };
  const repo = { provider: "other" } as Repository;
  assert.equal(setupProvider(config, repo, "github", "https://api.github.com").tokenName, "OTHER_TOKEN");
  assert.equal(setupProvider(config, undefined, "github", "https://api.github.com/").tokenName, "FIRST_TOKEN");
  assert.equal(setupProvider(config, undefined, "gitlab", "https://example.test/api/v4").tokenName, "GITLAB_TOKEN");
});

test("回填时排除托管凭证，跳过不提交，清空时显式传空对象", () => {
  const repo = { environment: { TOKEN: { secret: true }, A: true }, agent_environment: { child: { X: 2 } } } as Repository;
  const original = setupVariables(repo, {}, ["child"], "TOKEN");
  assert.deepEqual(original.visible, { environment: { A: true }, agent_environment: { child: { X: 2 } } });
  assert.deepEqual(original.request, {});
  const empty = setupVariables(repo, { environment: {}, agent_environment: {} }, ["child"], "TOKEN");
  assert.deepEqual(empty.request, { environment: {}, agent_environment: {} });
  assert.deepEqual(repo.agent_environment, { child: { X: 2 } });
});

test("切换规则只提交可见的独立项，重新勾选可恢复刚才编辑的草稿", () => {
  const draft = { agent_environment: { child: { X: "draft" }, root: {} } };
  const scoped = setupVariables(undefined, draft, ["root"], "TOKEN");
  assert.deepEqual(scoped.visible.agent_environment, { root: {} });
  assert.deepEqual(scoped.request, { agent_environment: {} });
  const updated = scoped.update({ agent_environment: { root: { X: "manual" } } });
  const restored = setupVariables(undefined, updated, ["child", "root"], "TOKEN");
  assert.deepEqual(restored.request.agent_environment, { root: { X: "manual" }, child: { X: "draft" } });
  assert.deepEqual(scoped.update({ agent_environment: undefined }).agent_environment, { child: { X: "draft" } });
});

test("凭据候选仍可主动选用，仓库信息与密码管理器账号分属独立表单", () => {
  const source = readFileSync(new URL("../src/QuickSetupWizard.tsx", import.meta.url), "utf8");
  assert.match(source, /<form[^\n]*aria-label="仓库信息"/);
  assert.match(source, /<form[^\n]*aria-label="平台凭据"/);
  assert.match(source, /name="platform-token-account" autoComplete="username"/);
  assert.match(source, /name="platform-access-token" autoComplete="current-password"/);
  assert.doesNotMatch(source, /autoComplete="new-password"/);
  assert.match(source, /key=\{`name-\$\{connectionVersion\}`\}/);
  assert.match(source, /key=\{`token-\$\{connectionVersion\}`\}/);
});

test("初始预填不进入草稿，真实点击或按键才解锁，未使用定时清空", () => {
  const source = readFileSync(new URL("../src/SetupIntentInput.tsx", import.meta.url), "utf8");
  assert.match(source, /useRef\(false\)/);
  assert.match(source, /readOnly=\{!editable\}/);
  assert.match(source, /onPointerDown=/);
  assert.match(source, /onKeyDown=/);
  assert.match(source, /nativeEvent\.isTrusted/);
  assert.match(source, /if \(interacted.current\) onValueChange/);
  assert.match(source, /onAnimationStart=/);
  assert.doesNotMatch(source, /onFocus=|setInterval|setTimeout|localStorage|sessionStorage/);
});

test("退出使用独立深色确认框，安全焦点和 Esc 均返回配置", () => {
  const wizard = readFileSync(new URL("../src/QuickSetupWizard.tsx", import.meta.url), "utf8");
  const dialog = readFileSync(new URL("../src/SetupExitConfirmation.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(wizard, /window\.confirm/);
  assert.match(wizard, /if \(!busy\) setConfirmExit\(true\)/);
  assert.match(dialog, /role="alertdialog"/);
  assert.match(dialog, /showModal\(\)/);
  assert.match(dialog, /continueButton.current\?\.focus\(\)/);
  assert.match(dialog, /onCancel=[\s\S]*?event\.preventDefault\(\);[\s\S]*?onContinue\(\);/);
  assert.match(dialog, /previousFocus\.focus\(/);
  assert.match(dialog, /event.key !== "Tab"/);
  assert.match(dialog, /event.shiftKey/);
  assert.match(dialog, /继续配置/);
  assert.match(dialog, /放弃并退出/);
});


test("门禁只匹配勾选的事件规则，保留原本关闭但本次勾选的规则", () => {
  // 定时规则可能与事件规则同名，不得把它当作 CI 触发器。
  const config = { ...document, rules: document.rules.map(rule => ({ ...rule, run_preflight: rule.name !== "limited" })) };
  assert.deepEqual(setupPreflight(config, ["scheduled:future-rule", "event:limited"]).rules, []);
  assert.deepEqual(setupPreflight(config, ["event:future-rule", "event:off"]).rules, ["future-rule", "off"]);
  assert.match(setupRuleDescription(setupRules(config)[0]), /执行仓库 CI/);
  assert.equal(config.rules[2].enabled, false);
});

test("新仓库默认关闭，跳过不覆盖，主动关闭只提交开关，启用保留命令和显式选项", () => {
  const saved = { enabled: true, cache_enabled: false, failure_diagnosis_enabled: false,
    steps: [{ name: "checks", command: ["make", "test"] }] };
  const draft = preflightDefaults(saved);
  assert.equal(preflightDefaults().enabled, false);
  assert.equal(setupPreflight(document, []).request, undefined);
  assert.equal(preflightError(draft), undefined);
  assert.equal(draft.failure_diagnosis_enabled, false);
  assert.equal(draft.cache_enabled, false);
  assert.deepEqual(setupPreflight(document, [], draft).request, draft);
  assert.deepEqual(setupPreflight(document, [], { ...draft, enabled: false }).request, { enabled: false });
  assert.equal(saved.enabled, true);
});

test("第 6 步指出无效字段及命令序号，关闭时不校验隐藏的草稿", () => {
  const ci = preflightDefaults({ enabled: true });
  assert.match(preflightError(ci)!, /至少需要一个/);
  assert.match(preflightError({ ...ci, timeout_seconds: 0 })!, /总超时/);
  assert.match(preflightError({ ...ci, max_output_bytes: 1.5 })!, /字节数/);
  assert.match(preflightError({ ...ci, status_context: " " })!, /状态名称/);
  const step = { name: "test", command: ["npm", "test"] };
  assert.match(preflightError({ ...ci, steps: [step, { ...step, command: [" "] }] })!, /步骤 2 的执行程序/);
  assert.match(preflightError({ ...ci, steps: [{ ...step, timeout_seconds: -1 }] })!, /步骤 1 的超时/);
  assert.equal(preflightError({ ...ci, enabled: false, timeout_seconds: 0 }), undefined);
});

test("CI 准备步骤与正式检查独立，开启快照时必须指定产物", () => {
  // 原命令继续作为正式步骤，新增选项按需启用。
  const step = { name: "test", command: ["npm", "test"] };
  const draft = preflightDefaults({ enabled: true, steps: [step] });
  assert.deepEqual(draft.prepare_steps, []);
  assert.equal(draft.snapshot_enabled, false);
  assert.equal(draft.cancel_superseded, true);
  // 新建仓库和已启用的旧仓库共用默认值，同时允许显式关闭。
  assert.equal(preflightDefaults().cancel_superseded, true);
  assert.equal(preflightDefaults({ enabled: true, cancel_superseded: false }).cancel_superseded, false);
  const cached = { ...draft, snapshot_enabled: true, cancel_superseded: true, environment: { WORKERS: "4" } };
  assert.match(preflightError(cached)!, /准备步骤/);
  const ready = { ...cached, prepare_steps: [{ name: "install", command: ["npm", "ci"] }], snapshot_paths: ["node_modules"] };
  assert.equal(preflightError(ready), undefined);
  assert.match(preflightError({ ...ready, cache_enabled: false })!, /仓库缓存/);
  assert.match(preflightError({ ...ready, prepare_steps: [{ name: "install", command: [""] }] })!, /准备步骤 1/);
  assert.deepEqual(setupPreflight(document, [], ready).request, ready);
  assert.deepEqual(ready.steps, [step]);
});

test("运行环境缓存与依赖快照独立，向导和仓库编辑保留目录及版本输入", () => {
  // 单脚本仓库无需为了缓存自带的运行环境而跳过正式检查。
  const draft = preflightDefaults({ enabled: true, steps: [{ name: "门禁", command: ["bash", "ci/check.sh"] }] });
  assert.deepEqual(draft.runtime_cache_paths, []);
  const cached = preflightDefaults({ ...draft, runtime_cache_paths: [".tools/node"], runtime_cache_inputs: ["ci/version.txt"] });
  assert.equal(preflightError(cached), undefined);
  assert.equal(cached.snapshot_enabled, false);
  assert.deepEqual(setupPreflight(document, [], cached).request, cached);
});
