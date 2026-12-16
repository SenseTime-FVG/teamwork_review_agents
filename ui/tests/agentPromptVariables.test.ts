import assert from "node:assert/strict";
import test from "node:test";
import {
  agentEnvironmentDraft, isUnfilledPromptVariable, promptEnvironmentEntries,
} from "../src/agentPromptVariables.ts";

// 固定各项开关，防止把全局内容、同名凭据或整个展示列表写回 Agent。
const blank = { value: "", expose_to_prompt: true, expose_to_process: false, secret: false };
const hidden = { ...blank, secret: true, expose_to_prompt: false };

test("按模板顺序去重，保留已有配置并且不改动原始数据", () => {
  const manual = { from_system: "HOST_PATH", expose_to_process: true, expose_to_prompt: false };
  const configured = Object.freeze({ CUSTOM: manual, MERGE: false, EXISTING: "" });
  const prompt = {
    names: ["LANGUAGE", "MERGE", "LANGUAGE", "EXISTING", "SKILLS"],
    globals: { LANGUAGE: "中文" },
  };
  const entries = promptEnvironmentEntries(configured, prompt, new Set(), {});
  assert.deepEqual(entries, [
    ["LANGUAGE", blank], ["MERGE", false], ["EXISTING", ""], ["SKILLS", blank], ["CUSTOM", manual],
  ]);
  assert.deepEqual(Object.keys(configured), ["CUSTOM", "MERGE", "EXISTING"]);
});

test("模板切换只替换未设置的空行，保留用户已填项和手工添加项", () => {
  const configured = { LANGUAGE: { ...blank, value: "English" }, CUSTOM: "manual" };
  const prompt = { names: ["NEW"], globals: {} };
  const pending = { OLD: { ...blank, expose_to_process: true } };
  assert.deepEqual(promptEnvironmentEntries(configured, prompt, new Set(), pending), [
    ["NEW", blank], ...Object.entries(configured),
  ]);
  // 删除已配置项后恢复空行，不把原值从其他层复制回来。
  assert.deepEqual(promptEnvironmentEntries({}, { ...prompt, names: ["LANGUAGE"] }, new Set(), {}), [
    ["LANGUAGE", blank],
  ]);
});

test("Provider 凭据和全局 Secret 只生成受保护的空行，不改变显式配置", () => {
  const prompt = {
    names: ["PROVIDER_TOKEN", "SECRET_INPUT", "EXPLICIT"],
    globals: { SECRET_INPUT: { secret: true, from_system: "HOST_NAME" } },
  };
  const explicit = { ...hidden, from_system: "HOST_OVERRIDE", value: undefined, expose_to_process: true };
  assert.deepEqual(promptEnvironmentEntries(
    { EXPLICIT: explicit }, prompt, new Set(["PROVIDER_TOKEN", "EXPLICIT"]), {},
  ), [["PROVIDER_TOKEN", hidden], ["SECRET_INPUT", hidden], ["EXPLICIT", explicit]]);
});

test("调整空行选项不会写入，填写固定值或选择宿主机后才保存", () => {
  const prompt = { names: ["VAR"], globals: {}, saved: {} };
  const pending = { VAR: { ...blank, expose_to_process: true } };
  assert.deepEqual(promptEnvironmentEntries({}, prompt, new Set(), pending), [["VAR", pending.VAR]]);
  assert.equal(isUnfilledPromptVariable("VAR", pending.VAR, prompt, {}), true);
  assert.equal(isUnfilledPromptVariable("VAR", { value: "false" }, prompt, {}), false);
  assert.equal(isUnfilledPromptVariable("VAR", { from_system: "VAR" }, prompt, {}), false);
  assert.equal(isUnfilledPromptVariable("VAR", { from_system: "" }, prompt, {}), true);
  assert.equal(isUnfilledPromptVariable("MANUAL", blank, prompt, {}), false);
});

test("清空新输入不覆盖全局值，保留已有的显式空值和原本缺省的环境配置", () => {
  const prompt = { names: ["A"], globals: { A: "全局默认" } };
  const configured = { A: "临时值" };
  assert.equal(isUnfilledPromptVariable("A", blank, prompt, configured), true);
  assert.equal(isUnfilledPromptVariable("A", blank, { ...prompt, saved: configured }, configured), false);
  assert.equal(isUnfilledPromptVariable("A", blank, { ...prompt, saved: configured }, {}), true);
  assert.equal(agentEnvironmentDraft({}), undefined);
  assert.deepEqual(agentEnvironmentDraft({}, { A: "旧值" }), {});
  assert.deepEqual(agentEnvironmentDraft({ A: "" }), { A: "" });
});
