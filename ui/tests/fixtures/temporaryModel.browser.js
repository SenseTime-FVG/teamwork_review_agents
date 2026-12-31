async (page) => {
  // 只在本机静态页面拦截全部 API，不读写部署配置。
  if (!page.url().startsWith("http://127.0.0.1:")) throw new Error("需要本地静态服务");
  page.setDefaultTimeout(4500);
  const check = (value, message) => { if (!value) throw new Error(message); };
  const button = name => page.getByRole("button", { name, exact: true });
  const permanent = { provider: "hub", model: "gpt-a/azure_L/qwi" };
  const fallback = { provider: "demo", model: "gpt-b", reasoning_effort: "high", context_window_tokens: 200000 };
  const config = {
    runtime: { default_model: permanent, default_model_fallbacks: [fallback] },
    model_providers: {
      demo: { driver: "openai_responses", display_name: "Demo", models: ["gpt-b"] },
      hub: { driver: "openai_responses", display_name: "TokenHub", models: [permanent.model] },
    },
    repositories: [], providers: {}, agents: {}, rules: [], skills: {}, scheduled_rules: [],
  };
  const requests = [];
  const empty = { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 };
  const mock = async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/config/temporary-model" && request.method() === "PUT") {
      const payload = request.postDataJSON();
      requests.push(payload);
      if (payload.action === "end") delete config.runtime.temporary_model;
      else {
        const prior = config.runtime.temporary_model;
        const start = payload.action === "extend" ? Date.parse(prior.expires_at) : Date.now();
        config.runtime.temporary_model = { ...(payload.selection ?? prior),
          expires_at: payload.expires_at ?? new Date(start + payload.duration_hours * 3600000).toISOString() };
      }
      return route.fulfill({ json: { document: config, revision: String(requests.length) } });
    }
    if (request.method() !== "GET") return route.abort();
    const replies = {
      "/api/config": { document: config, revision: String(requests.length) },
      "/api/options": { events: [] }, "/api/events": empty, "/api/change-requests": empty,
      "/api/status": { config_revision: String(requests.length), stats: { runs: {}, events: {}, change_requests: {} } },
      "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
      "/api/prompts/agent-variables": { names: {}, errors: {}, reserved: [] },
    };
    return route.fulfill({ json: replies[path] ?? [] });
  };
  await page.route("**/api/**", mock);
  try {
    await page.reload();
    await page.locator(".sidebar nav button").filter({ hasText: "全局配置与环境" }).click();
    const dialog = page.getByRole("dialog");
    const duration = dialog.locator(".temporary-model-validity");
    const status = page.locator(".temporary-model-status");
    await button("设置临时全局模型").click();
    await dialog.getByLabel("模型来源").selectOption("0");
    check(await dialog.locator("#temporary-model-0").inputValue() === "gpt-b", "未复制备用节点");
    await duration.locator("select").selectOption("days");
    await duration.locator("input").fill("2");
    await button("保存并生效").click();
    await status.waitFor();
    check(requests[0].duration_hours === 48 && requests[0].selection.context_window_tokens === 200000, "有效期或窗口未保存");
    // 分别核对两个标签和相邻模型名，分隔斜杠应消失，模型路径中的斜杠应保留。
    const badges = await status.locator(".temporary-provider-badge").allTextContents();
    check(badges.length === 2 && badges[0] === "Demo" && badges[1] === "TokenHub", "Provider 标签不正确");
    check(await status.locator("b").textContent() === "Demo gpt-b", "当前模型分隔不正确");
    check((await status.locator("small").textContent()).endsWith(`第一回退为 TokenHub ${permanent.model}`), "第一回退模型名不完整");
    await button("延长有效期").click();
    await duration.locator("input").fill("4");
    await button("确认延长").click();
    await dialog.waitFor({ state: "hidden" });
    check(requests[1].duration_hours === 4 && requests[1].revision === "1", "未按最新版本延长");
    await button("修改临时模型").click();
    await dialog.locator("#temporary-model-0").fill("gpt-handwritten");
    await duration.locator("input").fill("2099-02-03T12:30");
    await button("保存并生效").click();
    await dialog.waitFor({ state: "hidden" });
    check(requests[2].selection.model === "gpt-handwritten" && requests[2].expires_at.endsWith("Z"), "手填模型或绝对时间无效");
    await button("立即结束").click();
    await button("确认结束").click();
    await button("设置临时全局模型").waitFor();
    check(requests.length === 4 && requests[3].action === "end", "没有正确结束");
    check(await page.locator("#global-default-model").inputValue() === permanent.model, "常驻模型被修改");
    check(await page.locator("#global-model-fallback-0").inputValue() === "gpt-b", "备用链被修改");
    // 模拟另一台设备已设置的临时项，只靠当前页计时恢复，不发送自动保存请求。
    config.runtime.temporary_model = { ...fallback, expires_at: new Date(Date.now() + 2600).toISOString() };
    await page.reload();
    await page.locator(".sidebar nav button").filter({ hasText: "全局配置与环境" }).click();
    await status.waitFor();
    await status.waitFor({ state: "hidden" });
    await button("设置临时全局模型").waitFor();
    check(requests.length === 4, "到期不应改写全局配置");
    return "临时模型交互与到期恢复通过";
  } finally {
    await page.unroute("**/api/**", mock);
  }
}
