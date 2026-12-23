async (page) => {
  // 在本地构建页模拟另一位管理员保存和发布新版，全部 API 请求均在浏览器内拦截。
  const original = await page.evaluate(() => document.querySelector('meta[name="teamwork-ui-version"]').content);
  let build = original;
  let published = original;
  let revision = "first";
  let reads = 0;
  let writes = 0;
  let delayRead;
  const replies = {
    "/api/options": { events: [] },
    "/api/events": { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 },
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
  };
  replies["/api/change-requests"] = replies["/api/events"];
  await page.route("**/api/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/status") return route.fulfill({ json: {
      stats: { runs: {}, events: {}, change_requests: {} },
      config_revision: "running", saved_config_revision: revision, ui_version: published,
    } });
    if (path === "/api/config" && request.method() === "GET") {
      reads++;
      const snapshot = { revision, document: {
        environment: { global: { LEVEL: revision } },
        agents: { reviewer: { prompt: "检查 {{ LEVEL }}" } },
        providers: {}, repositories: [], rules: [], scheduled_rules: [],
      } };
      if (delayRead) await delayRead;
      return route.fulfill({ json: snapshot });
    }
    if (path === "/api/config" && request.method() === "PUT") {
      writes++;
      const body = request.postDataJSON();
      return route.fulfill({ status: 409, json: { detail: "保存冲突 " + body.revision } });
    }
    if (path === "/api/prompts/variables") return route.fulfill({ json: { names: ["LEVEL"] } });
    if (request.method() !== "GET") return route.abort();
    return route.fulfill({ json: replies[path] ?? [] });
  });
  await page.route(page.url(), async route => {
    const response = await route.fetch();
    const body = (await response.text()).replace(original, build);
    await route.fulfill({ response, body });
  });
  page.setDefaultTimeout(5000);
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const top = page.locator(".topbar");
  const button = name => top.getByRole("button", { name, exact: true });
  const menu = name => page.locator(".sidebar nav button").filter({ hasText: name }).click();
  const resume = () => page.evaluate(() => window.dispatchEvent(new Event("focus")));
  const level = page.getByLabel("LEVEL 的变量值", { exact: true });
  const waitLevel = value => page.waitForFunction(value =>
    document.querySelector('[aria-label="LEVEL 的变量值"]')?.value === value, value);
  const position = () => page.evaluate(() => ({ time: performance.timeOrigin, y: scrollY }));
  try {
    await page.setViewportSize({ width: 1280, height: 680 });
    await page.reload();
    await menu("全局配置");
    await waitLevel("first");
    const initial = await position();
    const initialReads = reads;
    revision = "second";
    await resume();
    await waitLevel("second");
    check(reads === initialReads + 1 && (await position()).time === initial.time, "配置改变只需读取一次配置");

    // 配置请求飞行期间进入编辑，晚到的响应不能替换输入或推进编辑基准版本。
    let release;
    delayRead = new Promise(resolve => { release = resolve; });
    revision = "third";
    const pending = page.waitForRequest(req => new URL(req.url()).pathname === "/api/config");
    await resume();
    await pending;
    await button("编辑配置").click();
    await level.fill("draft");
    release();
    await page.getByRole("button", { name: "加载最新配置" }).waitFor();
    await button("保存配置").click();
    await page.getByText("保存冲突 second").waitFor();
    check(writes === 1 && await level.inputValue() === "draft", "冲突时必须保留草稿");
    await button("取消").click();
    await waitLevel("third");

    // 单项编辑时即使尚未修改，也应延后刷新并恢复页面位置。
    await menu("Agent");
    await page.locator(".agent-config-row").first().click();
    await button("编辑 Agent").click();
    await page.evaluate(() => window.scrollTo(0, 610));
    const before = await position();
    published = build = "111122223333444455556666";
    await resume();
    await page.getByText(/发现新版界面/).waitFor();
    check((await position()).time === before.time, "编辑期间不能自动刷新");
    const navigation = page.waitForEvent("load");
    await button("取消").click();
    await navigation;
    await button("编辑 Agent").waitFor();
    await page.waitForFunction(y => Math.abs(scrollY - y) <= 1, before.y, { timeout: 2000 }).catch(async () => {
      throw new Error("详情滚动位置未恢复 " + before.y + " → " + (await position()).y);
    });
    check((await position()).time !== before.time && await top.locator("h1").innerText() === "reviewer", "新版未恢复详情");

    // 一键配置期间延后新版，放弃草稿后再更新。
    await menu("运行概览");
    await page.getByRole("button", { name: "一键配置", exact: true }).click();
    const wizard = page.getByRole("dialog", { name: "一键配置" });
    const setupStart = await position();
    published = build = "55556666777788889999aaaa";
    await resume();
    await wizard.getByText(/发现新版界面/).waitFor();
    check((await position()).time === setupStart.time, "一键配置期间不能重载");
    await wizard.getByRole("button", { name: "取消" }).click();
    const afterSetup = page.waitForEvent("load");
    await page.getByRole("button", { name: "放弃并退出" }).click();
    await afterSetup;
    await page.getByRole("button", { name: "一键配置", exact: true }).waitFor();

    // 短时间连续发布允许再次更新。若缓存仍给出旧入口，停止自动重载。
    published = "777788889999aaaabbbbcccc";
    const stale = page.waitForEvent("load");
    await resume();
    await stale;
    await page.getByText(/已暂停自动刷新/).waitFor();
    const stopped = await position();
    await resume();
    await page.waitForResponse(res => new URL(res.url()).pathname === "/api/status");
    check((await position()).time === stopped.time, "旧缓存导致重复重载");
  } finally {
    await page.unrouteAll({ behavior: "wait" });
  }
}
