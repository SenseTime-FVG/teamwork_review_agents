async (page) => {
  // 在本地构建页通过 Playwright CLI 的 run-code 执行，所有接口都使用隔离数据。
  const names = Array.from({ length: 32 }, (_, i) => "demo-" + String(i).padStart(2, "0"));
  const config = {
    providers: { demo: { kind: "github", base_url: "https://example.invalid", token_env: "TEST_TOKEN" } },
    repositories: names.map(id => ({ id, provider: "demo", workspace: "./" + id, project: "demo/" + id })),
    agents: Object.fromEntries(names.map(name => [name, { prompt: "测试", sandbox: "read-only" }])),
    rules: names.map(name => ({ name, events: ["change_request.opened"], agents: [names[0]] })),
    // 省略仓库范围和调度周期，覆盖读取精简配置时的仓库引用检查和定时详情。
    scheduled_rules: names.map(name => ({ name, agents: [names[0]] })),
  };
  const replies = {
    "/api/config": { revision: "navigation", document: config },
    "/api/options": { events: ["change_request.opened"] },
    "/api/status": { stats: { runs: {}, events: {}, change_requests: {} } },
    "/api/events": { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 },
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
  };
  replies["/api/change-requests"] = replies["/api/events"];
  await page.route("**/api/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/prompts/variables") return route.fulfill({ json: { names: [] } });
    if (path.endsWith("/workspace/warmup")) return route.fulfill({ json: { status: "unconfigured", logs: [] } });
    if (route.request().method() !== "GET") return route.abort();
    return route.fulfill({ json: replies[path] ?? [] });
  });
  page.setDefaultTimeout(4000);
  await page.setViewportSize({ width: 1440, height: 600 });
  await page.reload();
  const top = page.locator(".topbar");
  const back = top.locator(".agent-detail-back");
  const dialog = page.getByRole("dialog");
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const cases = [
    ["Agent", "Agent", ".agent-config-row", "Agent 名称"],
    ["仓库", "仓库", ".repository-config-row", "仓库名称"],
    ["触发规则", "规则", ".rule-config-row", "规则名称"],
    ["触发规则", "定时规则", ".rule-config-row", "规则名称"],
  ];
  for (const [section, kind, row, field] of cases) {
    const menu = page.locator(".sidebar nav button").filter({ hasText: section });
    await menu.click();
    if (kind === "定时规则") {
      // 从事件详情直接切换到定时列表时，不能跳到事件列表上次滚动的位置。
      await page.locator(row).filter({ hasText: "demo-24" }).click();
      await page.getByRole("button", { name: "定时触发规则", exact: true }).click();
      check(await page.evaluate(() => scrollY === 0), "规则类型切换错误地恢复了上一列表的位置");
    }
    const search = page.locator(".agent-list-toolbar input");
    await search.fill("demo");
    const target = page.locator(row).filter({ hasText: "demo-24" });
    const before = await target.evaluate(el => { el.scrollIntoView({ block: "center" }); return scrollY; });
    await target.click();
    await back.waitFor();
    check(before > 0 && await page.evaluate(() => scrollY === 0), kind + " 详情未从页首打开");
    check((await top.locator("h1").innerText()) === "demo-24", kind + " 名称错误");
    check(await page.locator(".agent-detail-header .danger").count() === 1, kind + " 删除按钮应保留在正文");
    // 长表单滚至底部后检查按钮实际位置，避免自动滚动掩盖未吸顶的问题。
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    check(await page.evaluate(() => scrollY > 0) && (await back.boundingBox()).y >= 0, kind + " 返回按钮未吸顶");
    await top.getByRole("button", { name: /^编辑/ }).click();
    const input = page.getByLabel(field, { exact: false }).first();
    await input.fill("renamed-" + "long-".repeat(15));
    await input.press("Tab");
    const save = top.getByRole("button", { name: /^保存/ });
    check(await save.isEnabled(), kind + " 修改后无法保存");
    await page.setViewportSize({ width: 375, height: 700 });
    check(await top.evaluate(el => {
      const boxes = [...el.querySelectorAll("button, h1, .agent-detail-mode")].map(node => node.getBoundingClientRect());
      return el.offsetHeight <= 78 && boxes.every(box => box.left >= 0 && box.right <= innerWidth && box.width > 0);
    }), kind + " 窄屏顶部栏溢出");
    await page.setViewportSize({ width: 1440, height: 600 });
    // 两个返回入口都必须确认未保存的修改，取消后仍能继续操作。
    await menu.click();
    await dialog.getByRole("button", { name: "取消", exact: true }).click();
    check(await save.isEnabled(), kind + " 取消返回时丢失草稿");
    await back.click();
    await dialog.locator("footer .danger").click();
    await search.waitFor();
    check(await search.inputValue() === "demo" && await page.evaluate(() => scrollY) === before, kind + " 列表未复原");
    await target.click();
    await back.waitFor();
    await menu.click();
    await search.waitFor();
    check(await page.evaluate(() => scrollY) === before, kind + " 侧栏返回未复原");
  }
  return cases.map(([, kind]) => kind + " 通过");
}
