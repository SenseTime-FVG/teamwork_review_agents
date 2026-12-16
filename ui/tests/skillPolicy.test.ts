import assert from "node:assert/strict";
import test from "node:test";
import { effectiveSkills, policyLabel, previewSkillId, uniqueSkillId, updateSkillReferences } from "../src/skillPolicy.ts";
import type { ConfigDocument, SkillPolicy } from "../src/types.ts";

const ids = ["C", "D", "E"];

test("向导新建和导入时同时避开已注册 ID 和待注册 ID", () => {
  // 同名的配置键可能来自不同目录，自动生成的 ID 不能覆盖其中任何一项。
  const registered = { review: { path: "./old" } };
  const pending = { "review-2": { path: "./draft" }, "skill-4": { path: "./another" } };
  const skills = { ...registered, ...pending };
  assert.equal(uniqueSkillId(skills, " Review "), "review-3");
  assert.equal(uniqueSkillId(skills), "skill-4-2");
  assert.equal(uniqueSkillId(skills, "新建"), "skill");
});

test("配置 ID 草稿即时区分改回原值、空白、重复和有效改名", () => {
  // 配置 ID 与 Skill 名称互相独立，改名不能改变路径或审核变量。
  const source = {
    skills: { old: { path: "./skills/review" }, taken: { path: "./skills/other" } },
    agents: { a: { skills: ["old"] } },
    repositories: [{
      allowed_skills: ["old"], agent_skills: { a: ["old"] },
      environment: { REVIEW_SKILLS: { value: "review" } },
    }],
  } as unknown as ConfigDocument;
  const preview = (value: string) => previewSkillId(source, { id: "old", value });
  assert.equal(preview(" old ").document, source);
  assert.equal(preview("old").error, "");
  assert.match(preview("  ").error, /不能为空/);
  assert.match(preview(" taken ").error, /已存在/);
  assert.equal(preview("taken").document, source);
  const renamed = preview(" new ").document;
  assert.deepEqual(Object.keys(renamed.skills), ["new", "taken"]);
  assert.equal(renamed.skills.new.path, "./skills/review");
  assert.deepEqual(renamed.agents.a.skills, ["new"]);
  assert.deepEqual(renamed.repositories[0].allowed_skills, ["new"]);
  assert.deepEqual(renamed.repositories[0].agent_skills, { a: ["new"] });
  assert.equal(renamed.repositories[0].environment?.REVIEW_SKILLS.value, "review");
  assert.equal(source.skills.old.path, "./skills/review");
  assert.deepEqual(source.agents.a.skills, ["old"]);
});

test("仓库和 Agent 三种策略两两取交集，独立配置按 Agent 单独优先", () => {
  const repositories: SkillPolicy[] = [null, ["C", "D"], "all"];
  const agents: SkillPolicy[] = [[], ["D", "E"], "all"];
  for (const repo of repositories) {
    for (const agent of agents) {
      const expected = ids.filter((id) =>
        (repo === "all" || repo?.includes(id)) && (agent === "all" || agent?.includes(id)));
      const overrides = { Agent2: ["C"] };
      assert.deepEqual(effectiveSkills(ids, repo, agent, overrides, "Agent1"), expected);
      assert.deepEqual(effectiveSkills(ids, repo, agent, overrides, "Agent2"), ["C"]);
      assert.deepEqual(effectiveSkills(ids, repo, agent, { Agent2: null }, "Agent2"), []);
      assert.deepEqual(effectiveSkills(ids, repo, agent, { Agent2: "all" }, "Agent2"), ids);
      assert.deepEqual(effectiveSkills(ids, repo, agent, {}, "Agent2"), expected);
    }
  }
});

test("预览与保存区分动态全部、固定选择和显式禁止", () => {
  assert.equal(policyLabel("all"), "全部");
  assert.equal(policyLabel([]), "禁止所有");
  assert.equal(policyLabel(null), "禁止所有");
  assert.equal(policyLabel(["C", "D"]), "C、D");
  assert.deepEqual(effectiveSkills([...ids, "F"], "all", "all", {}, "A"), [...ids, "F"]);
  assert.deepEqual(effectiveSkills([...ids, "F"], ids, "all", {}, "A"), ids);
});

test("重命名和删除 Skill 同步三处引用，删除最后一项不会退回交集", () => {
  // 从一个使用动态全部的仓库和一个固定范围的仓库检查新旧草稿互不影响。
  const source = {
    agents: { a: { skills: "all" }, b: { skills: ["C"] } },
    repositories: [
      { allowed_skills: "all", agent_skills: { a: ["C"], b: null } },
      { allowed_skills: ["C"], agent_skills: { a: "all" } },
    ],
  } as unknown as ConfigDocument;
  const changed = updateSkillReferences(source, "C", "F");
  assert.deepEqual(changed.agents.b.skills, ["F"]);
  assert.deepEqual(changed.repositories[1].allowed_skills, ["F"]);
  assert.deepEqual(changed.repositories[0].agent_skills, { a: ["F"], b: null });
  const removed = updateSkillReferences(changed, "F");
  assert.equal(removed.agents.a.skills, "all");
  assert.deepEqual(removed.agents.b.skills, []);
  assert.deepEqual(removed.repositories[1].allowed_skills, []);
  assert.equal(removed.repositories[1].agent_skills?.a, "all");
  assert.deepEqual(effectiveSkills(ids, "all", "all", removed.repositories[0].agent_skills!, "a"), []);
  assert.deepEqual(source.repositories[0].agent_skills?.a, ["C"]);
});
