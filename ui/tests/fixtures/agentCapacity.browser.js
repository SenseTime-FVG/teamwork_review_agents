async (page) => {
  // 静态构建上模拟全局负载和一次运行，所有写请求均拦截。
  if (!page.url().startsWith("http://127.0.0.1:")) throw new Error("请使用本机静态构建");
  page.setDefaultTimeout(4000);
  const sample = {
    agents: 9, active_limit: 12, local_agents: 2, resuming: 1, model_requests: 5, model_waiting: 1,
    model_limit: 8, waiting: 3, limit: 0, maximum: 8, dynamic: true, reason: "host_critical",
    target: 0, target_reason: "host_critical", cpu_percent: 28.3, available_bytes: 805306368, ci_commands: 1, ci_limit: 1,
  };
  const agent = {
    repository_id: "demo", run_id: "agent", agent_name: "reviewer", status: "completed", attempts: 1,
    started_at: 100, finished_at: 110, children: [], resource_key: "demo:1", environment: {},
    resource_usage: { samples: 4, cpu_seconds: 1.25, cpu_percent: 12.5, peak_rss_bytes: 134217728 },
  };
  const empty = { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 };
  const responses = {
    "/api/events": empty, "/api/change-requests": empty,
    "/api/config": { revision: "test", document: { repositories: [], providers: {}, agents: {}, rules: [], scheduled_rules: [] } },
    "/api/status": { config_revision: "test", stats: { runs: {}, events: {}, change_requests: {} }, agent_capacity: sample },
    "/api/options": { events: [] },
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
    "/api/runs": [agent], "/api/runs/agent": agent,
  };
  const mock = route => route.request().method() === "GET"
    ? route.fulfill({ json: responses[new URL(route.request().url()).pathname] ?? [] }) : route.abort();
  const menu = name => page.locator(".sidebar nav button").filter({ hasText: name });
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  await page.route("**/api/**", mock);
  try {
    await page.reload();
    const panel = page.locator(".host-capacity");
    const text = await panel.innerText();
    for (const part of ["9 / 12", "2 / 0", "5 / 8", "等待启动 3", "等待恢复 1", "排队 1", "暂停新任务", "继续运行", "768.0 MiB", "28.3%", "1 / 1"]) {
      check(text.includes(part), "概览缺失 " + part);
    }
    await page.setViewportSize({ width: 390, height: 820 });
    check(await panel.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= 390), "窄屏额度溢出");
    await page.setViewportSize({ width: 1440, height: 960 });
    await menu("运行与日志").click();
    await page.locator(".run-row").filter({ hasText: "reviewer" }).click();
    const usage = await page.locator(".agent-resources").innerText();
    check(usage.includes("128.0 MiB") && usage.includes("12.5%") && usage.includes("1.25 秒"), "资源详情错误");
    await page.locator(".run-drawer-close").click();
    await menu("全局配置与环境").click();
    await page.locator(".topbar").getByRole("button", { name: "编辑配置" }).click();
    const field = name => page.locator(".field").filter({ hasText: name }).locator("input").first();
    check(await field("活跃 Agent 上限").inputValue() === "12", "活跃上限默认应为 12");
    check(await field("模型请求并发上限").inputValue() === "8", "模型上限默认应为 8");
    check(await field("最大并发").inputValue() === "8", "动态上限默认应为 8");
    check(await field("主机采样间隔").inputValue() === "5", "默认采样周期应为 5 秒");
    await field("最大并发").fill("6");
    await page.locator(".toggle-row").filter({ hasText: "启用动态并发" }).getByRole("switch").click();
    check(await field("全局并发上限").inputValue() === "6" && await field("Agent 运行并发数").inputValue() === "6", "两个上限应同步");
    return "通过概览、窄屏、运行资源详情和配置切换检查";
  } finally {
    await page.unroute("**/api/**", mock);
  }
}
