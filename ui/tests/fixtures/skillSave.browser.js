async (page) => {
  // 在本地构建页通过 Playwright CLI 的 run-code 执行，拦截全部接口以免修改真实配置。
  const config = {
    skills: { "skill-2": { path: "./skills/sample-review" }, taken: { path: "./skills/other" } },
    agents: { a: { prompt: "审核", skills: ["skill-2"] } },
    repositories: [{
      id: "example", provider: "demo", project: "demo/example", workspace: "./example",
      allowed_skills: ["skill-2"], agent_skills: { a: ["skill-2"] },
    }],
    providers: {}, rules: [], scheduled_rules: [],
  };
  const replies = {
    "/api/config": { revision: "save-test", document: config },
    "/api/options": { events: [] },
    "/api/status": { stats: { runs: {}, events: {}, change_requests: {} } },
    "/api/events": { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 },
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
  };
  replies["/api/change-requests"] = replies["/api/events"];
  const writes = [];
  await page.route("**/api/**", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/skill-directories/inspect") {
      return route.fulfill({ json: { path: request.postDataJSON().path, name: "test", description: "审核", valid: true } });
    }
    if (path === "/api/config" && request.method() === "PUT") {
      const { document } = request.postDataJSON();
      writes.push(document);
      if (writes.length === 1) return route.fulfill({ status: 500, json: { detail: "模拟保存失败" } });
      return route.fulfill({ json: { document, revision: "saved" } });
    }
    if (request.method() !== "GET") return route.abort();
    return route.fulfill({ json: replies[path] ?? [] });
  });
  page.setDefaultTimeout(4000);
  await page.reload();
  await page.locator(".sidebar nav button").filter({ hasText: "SKILL" }).click();
  const top = page.locator(".topbar");
  const edit = top.getByRole("button", { name: "编辑配置" });
  const primary = top.locator(".button.primary");
  const field = page.locator(".skill-heading input").first();
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  await edit.click();
  await field.focus();
  await field.blur();
  check(await primary.innerText() === "暂无修改" && await primary.isDisabled(), "仅聚焦不应产生修改");
  for (const [value, message] of [[" ", "配置 ID 不能为空"], ["taken", "配置 ID 已存在"]]) {
    await field.fill(value);
    check(await primary.innerText() === "请检查 ID" && await primary.isDisabled(), "无效 ID 应阻止保存");
    check(await page.getByRole("alert").innerText() === message, "缺少字段错误提示");
  }
  await field.fill("skill-2");
  check(await primary.isDisabled(), "改回原值后应禁用保存");
  // 已失焦的改名同样支持撤销，且不应清除修改过的路径。
  await field.fill("temp");
  await field.blur();
  await field.fill("skill-2");
  await field.blur();
  check(await primary.isDisabled(), "失焦后改回原值仍然显示有修改");
  const path = page.locator(".skill-card").first().getByPlaceholder("./skills/my-skill");
  await path.fill("./skills/changed");
  await field.fill("skill-2 ");
  check(await primary.isEnabled(), "有路径修改时仍应允许保存");
  await path.fill("./skills/sample-review");
  check(await primary.isDisabled(), "恢复路径后未清除修改标记");
  await field.fill("");
  await field.pressSequentially("review");
  check(await field.evaluate(el => el === document.activeElement) && await primary.isEnabled(), "输入时应保留焦点并立即启用保存");
  await top.getByRole("button", { name: "取消" }).click();
  await edit.click();
  check(await field.inputValue() === "skill-2" && writes.length === 0, "取消应恢复原 ID");

  // 输入框仍有焦点时直接点一次保存，失败后应可原样重试。
  await field.fill("renamed");
  await primary.click();
  await page.getByText("模拟保存失败").waitFor();
  check(await field.inputValue() === "renamed" && await primary.isEnabled(), "请求失败后应保留草稿");
  await primary.click();
  await edit.waitFor();
  check(writes.length === 2 && JSON.stringify(writes[0]) === JSON.stringify(writes[1]), "两次请求的改名结果不一致");
  const saved = writes[0];
  const repo = saved.repositories[0];
  check(saved.skills.renamed.path === "./skills/sample-review" && !saved.skills["skill-2"], "提交的配置 ID 有误");
  check([saved.agents.a.skills, repo.allowed_skills, repo.agent_skills.a].every(ids => ids[0] === "renamed"), "策略引用未同步");
}
