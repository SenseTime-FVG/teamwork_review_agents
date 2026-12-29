import assert from "node:assert/strict";
import test from "node:test";
import { remoteChange } from "../src/repositoryRemote.ts";

// 两个实例可以有完全相同的项目路径和 MR 编号。
const providers = {
  sh: { kind: "gitlab", base_url: "https://sh.example/api/v4" },
  another: { kind: "gitlab", base_url: "https://sh.example/api/v4/" },
  bj: { kind: "gitlab", base_url: "https://bj.example/api/v4", token_env: "GITLAB_TOKEN" },
};
const repo = { id: "demo", workspace: "./demo", provider: "sh", project: "team/demo", clone_url: "git@sh.example:team/demo.git" };

test("显示名称和目录不改变远端，同实例协议与凭据切换保留历史", () => {
  assert.equal(remoteChange(repo, { ...repo, display_name: "新名称", workspace: "./new" }, providers), null);
  for (const project of ["https://sh.example/team/demo.git", "ssh://git@sh.example/team/demo", "team/demo"]) {
    assert.equal(remoteChange(repo, { ...repo, project, clone_url: undefined }, providers)?.isolate, false);
  }
  assert.equal(remoteChange(repo, { ...repo, provider: "another" }, providers)?.isolate, false);
});

test("跨实例同名项目或者同实例不同项目均提示归档", () => {
  assert.equal(remoteChange(repo, { ...repo, provider: "bj", clone_url: "git@bj.example:team/demo.git" }, providers)?.isolate, true);
  assert.equal(remoteChange(repo, { ...repo, provider: "bj" }, providers)?.tokenName, "GITLAB_TOKEN");
  assert.equal(remoteChange(repo, { ...repo, provider: "another" }, providers)?.tokenName, "");
  assert.equal(remoteChange(repo, { ...repo, project: "group/sub/demo", clone_url: undefined }, providers)?.isolate, true);
});

test("仅同一 GitHub 实例内的路径大小写变化保留历史", () => {
  const changed = { ...repo, project: "Team/Demo", clone_url: undefined };
  const github = { ...providers, sh: { kind: "github", base_url: "https://sh.example/api/v3" },
    bj: { kind: "github", base_url: "https://bj.example/api/v3" } };
  assert.equal(remoteChange(repo, changed, github)?.isolate, false);
  assert.equal(remoteChange(repo, { ...changed, provider: "bj" }, github)?.isolate, true);
  assert.equal(remoteChange(repo, changed, providers)?.isolate, true);
});
