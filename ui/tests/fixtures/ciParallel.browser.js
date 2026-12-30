async (page) => {
  // 用本机静态构建页和虚构接口验证两个入口，保存和预览都只检查请求内容。
  if (!page.url().startsWith("http://127.0.0.1:")) throw new Error("请使用本地静态服务");
  page.setDefaultTimeout(6000);
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const button = (root, name) => root.getByRole("button", { name, exact: true });
  const document = {
    providers: { demo: { kind: "github", base_url: "https://api.github.com", token_env: "GITHUB_TOKEN" } },
    agents: {}, skills: {}, rules: [], scheduled_rules: [],
    repositories: [{ id: "demo", provider: "demo", project: "example/demo", workspace: "./demo",
      preflight: { enabled: true, parallel_enabled: true, steps: [
        { name: "检查", command: ["make", "check"], depends_on: [] },
        { name: "报告", command: ["make", "report"], depends_on: [] },
      ] } }],
  };
  const empty = { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 };
  const replies = {
    "/api/config": { document, revision: "test" }, "/api/options": { events: [] },
    "/api/events": empty, "/api/change-requests": empty,
    "/api/status": { config_revision: "test", stats: { runs: {}, events: {}, change_requests: {} } },
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
    "/api/prompts/agent-variables": { names: {}, errors: {}, reserved: [] },
    "/api/repositories/demo/workspace/warmup": { status: "unconfigured", logs: [] },
  };
  const mock = async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "GET") return route.fulfill({ json: replies[path] ?? [] });
    if (path === "/api/config/repositories/demo") return route.fulfill({ json: { document, revision: "saved" } });
    if (path === "/api/setup/preview") return route.fulfill({ json: {
      preflight: { enabled: true, step_count: 2, rules: [] }, rules: [], allowed_skills: null,
      agent_skills: {}, environment_names: [], agent_environment_names: {},
    } });
    return route.abort();
  };

  // 重排前显式勾选检查，移到首位后仍要能反复切换同一个选项。
  async function exercise(root, submit, path) {
    const editor = root.locator(".repository-preflight-section");
    const steps = editor.locator(".repository-preflight-step");
    const first = steps.first();
    const second = steps.last();
    const dependency = step => step.getByRole("checkbox", { name: "检查", exact: true });
    await dependency(second).check();
    await second.getByTitle("上移").click();
    check(await dependency(first).isChecked(), "上移报告后应保留对检查的依赖");
    await dependency(first).click();
    check(await dependency(first).count() === 1, "取消后，排在后面的检查应继续可选");
    check(!await dependency(first).isChecked(), "取消勾选应清空前置步骤");
    check(await first.getByRole("checkbox").count() === 1, "报告不能依赖自身");
    await dependency(first).check();

    // 排在后面的检查改为隐式等待时会形成环，恢复独立执行后应能提交。
    await button(second, "等待前面全部").click();
    const cycle = editor.getByRole("alert").filter({ hasText: "循环依赖" });
    await cycle.waitFor();
    await button(second, "准备完成即可运行").click();
    await cycle.waitFor({ state: "detached" });
    const [request] = await Promise.all([page.waitForRequest("**" + path), submit.click()]);
    const payload = request.postDataJSON();
    const [report, inspect] = (payload.repository ?? payload).preflight.steps;
    check(report.name === "报告" && report.depends_on.join() === "检查", "重新勾选的前置步骤应随报告提交");
    check(inspect.name === "检查" && inspect.depends_on.length === 0, "独立检查应保留显式空依赖");
  }

  await page.route("**/api/**", mock);
  try {
    await page.reload();
    await page.locator(".sidebar nav button").filter({ hasText: "仓库" }).click();
    await button(page, "查看仓库 demo").click();
    const top = page.locator(".topbar");
    await button(top, "编辑仓库").click();
    await exercise(page, button(top, "保存仓库"), "/api/config/repositories/demo");
    await button(top, "编辑仓库").waitFor();

    await page.reload();
    await button(page, "一键配置").first().click();
    const wizard = page.getByRole("dialog", { name: "一键配置" });
    const next = button(wizard, "下一步");
    await next.click();
    await wizard.getByLabel("配置目标").selectOption("demo");
    for (let step = 2; step < 6; step++) await next.click();
    await exercise(wizard, button(wizard, "检查配置"), "/api/setup/preview");
    await button(wizard, "完成配置").waitFor();
    return "仓库保存和向导预览均通过重排、取消、重新勾选与循环校验";
  } finally {
    await page.unroute("**/api/**", mock);
  }
}
