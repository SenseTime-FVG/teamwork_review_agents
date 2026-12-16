async (page) => {
  // 在本地构建页运行，拦截全部接口，验证仓库草稿与提交内容。
  const document = {
    providers: { demo: { kind: "gitlab", token_env: "DEMO_TOKEN" } },
    agents: { reviewer: { prompt: "{{ COMMON }} {{ BASE }}" }, child: { prompt: "{{ CHILD }}" } },
    repositories: [{ id: "example", provider: "demo", project: "demo/example", workspace: "./example",
      environment: { BASE: "default" } }],
    rules: [], scheduled_rules: [],
  };
  const replies = {
    "/api/config": { document, revision: "original" },
    "/api/options": { events: [] },
    "/api/status": { stats: { runs: {}, events: {}, change_requests: {} } },
    "/api/events": { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 },
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
    "/api/prompts/agent-variables": { names: { reviewer: ["COMMON", "BASE"], child: ["CHILD"] },
      errors: {}, reserved: ["RUN_ID"] },
  };
  replies["/api/change-requests"] = replies["/api/events"];
  await page.route("**/api/**", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/config/repositories/example" && request.method() === "PUT") {
      document.repositories[0] = request.postDataJSON().repository;
      return route.fulfill({ json: { document, revision: "updated" } });
    }
    if (request.method() !== "GET") return route.abort();
    if (path.endsWith("/workspace/warmup")) return route.fulfill({ json: { status: "unconfigured", logs: [] } });
    return route.fulfill({ json: replies[path] ?? [] });
  });
  page.setDefaultTimeout(4000);
  await page.reload();
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const button = (at, name) => at.getByRole("button", { name, exact: true });
  const top = page.locator(".topbar");
  const shared = page.locator(".repository-environment section").first();
  const group = page.locator(".repository-agent-environments");
  const field = shared.getByRole("combobox", { name: "新变量名" });
  const value = (at, name) => at.getByLabel(name + " 的变量值", { exact: true });
  const add = () => button(shared, "+ 添加变量").click();
  await page.locator(".sidebar nav button").filter({ hasText: "仓库" }).click();
  await page.locator(".repository-config-row").first().click();
  await button(top, "编辑仓库").click();
  await add();
  const common = shared.getByRole("option", { name: "COMMON" });
  await common.waitFor();
  check(!(await shared.getByRole("option", { name: "BASE" }).count()), "已配置的公共变量应排除");
  await field.fill("comm");
  await field.press("ArrowDown");
  await field.press("Enter");
  check(await value(shared, "COMMON").evaluate(el => el.matches(":focus")), "下拉选中后应聚焦值输入框");
  await value(shared, "COMMON").fill("public");
  await add();
  check(!(await common.count()), "已选名称应即时隐藏");
  await field.fill("CANCELLED");
  await button(shared, "取消添加").click();
  await button(shared, "删除 COMMON").click();
  await add();
  await common.click();
  await value(shared, "COMMON").fill("public");
  await add();
  await field.fill("CUSTOM");
  await field.press("Enter");
  await value(shared, "CUSTOM").fill("manual");

  // 只填写一个独立项，其他提示行保持继承。
  await button(group, "+ 添加 Agent").click();
  await group.getByLabel("选择独立环境变量的 Agent").selectOption("reviewer");
  check(!(await value(group, "CHILD").count()), "不能混入其他 Agent 的模板变量");
  await value(group, "COMMON").fill("local");
  await button(top, "保存仓库").click();
  await button(top, "编辑仓库").waitFor();
  const repo = document.repositories[0];
  check(repo.environment.COMMON.value === "public" && repo.environment.CUSTOM.value === "manual", "公共配置丢失");
  check(!repo.environment.CANCELLED && !repo.environment.NEW_VARIABLE, "临时行不应提交");
  const overrides = repo.agent_environment.reviewer;
  check(overrides.COMMON.value === "local" && !Object.hasOwn(overrides, "BASE"), "独立配置或空行处理错误");
  await button(top, "编辑仓库").click();
  await button(group, "删除 COMMON").click();
  check(await value(group, "COMMON").getAttribute("placeholder") === "留空沿用已有配置", "删除后应恢复继承");
}
