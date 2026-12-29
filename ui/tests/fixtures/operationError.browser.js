async (page) => {
  // 在本地静态构建页用 Playwright CLI 运行。只模拟接口，不连接真实仓库或管理服务。
  const config = {
    providers: { test: { kind: "gitlab", base_url: "https://git.example/api/v4", token_env: "TEST_TOKEN" } },
    repositories: [{ id: "demo", provider: "test", workspace: "./demo", project: "old/demo" }],
    agents: {}, rules: [], scheduled_rules: [],
  };
  const empty = { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 };
  const replies = {
    "/api/config": { revision: "test", document: config, error: "模拟配置加载异常" },
    "/api/options": { events: [] },
    "/api/status": { stats: { runs: {}, events: {}, change_requests: {} } },
    "/api/events": empty, "/api/change-requests": empty,
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
  };
  let delay = false;
  let release;
  const waiting = new Promise(resolve => { release = resolve; });
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/config/repositories/demo" && route.request().method() === "PUT") {
      if (delay) await waiting;
      return route.fulfill({ status: 422, json: { detail: "GitLab HTTP 403，访问被拒绝" } });
    }
    if (path === "/api/prompts/variables") return route.fulfill({ json: { names: [] } });
    if (path.endsWith("/workspace/warmup")) return route.fulfill({ json: { status: "unconfigured", logs: [] } });
    if (route.request().method() !== "GET") return route.abort();
    return route.fulfill({ json: replies[path] ?? [] });
  });
  page.setDefaultTimeout(4000);
  await page.clock.install({ time: new Date("2026-01-01T00:00:00Z") });
  await page.clock.pauseAt(new Date("2026-01-01T00:01:00Z"));
  await page.reload();
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const menu = name => page.locator(".sidebar nav button").filter({ hasText: name });
  const top = name => page.locator(".topbar").getByRole("button", { name, exact: true });
  const error = page.getByRole("alert").filter({ hasText: "GitLab HTTP 403" });
  const clickSave = async () => {
    await top("保存并同步远端").click();
    await error.waitFor();
  };
  const edit = async () => {
    await top("编辑仓库").click();
    await page.getByLabel("远端仓库地址 / 项目路径").fill("new/demo");
  };
  await menu("仓库").click();
  await page.getByRole("button", { name: "查看仓库 demo" }).click();
  await edit();
  await clickSave();
  await page.clock.fastForward(5000);
  check(await error.isVisible(), "错误过早消失");
  await clickSave();
  await page.clock.fastForward(7999);
  check(await error.isVisible(), "旧计时器提前清除了重复错误");
  await page.clock.fastForward(1);
  await error.waitFor({ state: "hidden" });
  check(await page.getByText("模拟配置加载异常").isVisible(), "操作超时误清了加载异常");
  await clickSave();
  await page.getByRole("button", { name: "关闭操作错误" }).click();
  check(!await error.isVisible(), "手动关闭未生效");
  await clickSave();
  await top("取消").click();
  check(!await error.isVisible(), "取消编辑仍显示错误");
  await edit();
  await clickSave();
  await top("返回仓库列表").click();
  const dialog = page.getByRole("dialog");
  const discard = dialog.locator("footer .danger");
  // 取消放弃修改时仍处于编辑页，应继续展示当前错误并保留草稿。
  await dialog.getByRole("button", { name: "取消", exact: true }).click();
  check(await error.isVisible() && await top("保存并同步远端").isEnabled(), "取消返回后未保留草稿和提示");
  await top("返回仓库列表").click();
  await discard.click();
  await page.getByRole("button", { name: "查看仓库 demo" }).waitFor();
  check(!await error.isVisible(), "回到列表后错误残留");
  await page.getByRole("button", { name: "查看仓库 demo" }).click();
  await edit();
  await clickSave();
  await menu("Agent").click();
  await discard.click();
  check(!await error.isVisible(), "切换页面仍显示错误");
  // 请求跨越两次导航，即使回到同一个标签页也不能重新弹出前一次的提示。
  await menu("仓库").click();
  await page.getByRole("button", { name: "查看仓库 demo" }).click();
  await edit();
  delay = true;
  const pending = page.waitForRequest("**/api/config/repositories/demo");
  await top("保存并同步远端").click();
  await pending;
  await menu("Agent").click();
  await discard.click();
  await menu("仓库").click();
  const completed = page.waitForResponse("**/api/config/repositories/demo");
  release();
  await (await completed).finished();
  await page.clock.fastForward(100);
  check(!await error.isVisible(), "旧请求的错误覆盖了新页面");
  return "计时、关闭、取消、返回、切页、过期请求和加载错误隔离均通过";
}
