async (page) => {
  // 在静态构建页运行，所有接口均由本地模拟，刷新期间不触碰任何真实仓库。
  const config = {
    providers: { test: { kind: "gitlab", base_url: "https://git.example/api/v4", token_env: "TEST_TOKEN" } },
    repositories: [{ id: "demo", provider: "test", workspace: "./demo", project: "old/demo" }],
    agents: {}, rules: [], scheduled_rules: [],
  };
  const empty = { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 };
  const replies = {
    "/api/config": { revision: "test", document: config },
    "/api/options": { events: [] },
    "/api/status": { stats: { runs: {}, events: {}, change_requests: {} } },
    "/api/events": empty, "/api/change-requests": empty,
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
  };
  const snapshot = {
    repository_id: "demo", status: "running", stage: "api", elapsed_seconds: 72,
    steps: Object.entries({ check: "检查仓库与配置", api: "校验目标项目权限", remote: "检查远端与默认分支",
      clone: "克隆新仓库", archive: "归档旧仓库与历史记录", publish: "保存配置并重新加载" })
      .map(([key, label]) => ({ key, label })),
    idle_seconds: 3, last_progress_at: 1798502400, progress: null,
  };
  let writes = 0, conflicts = 0, release, interrupt = false;
  const gate = new Promise(resolve => { release = resolve; });
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  await page.route("**/api/**", async route => {
    const request = route.request();
    const { pathname: path, searchParams } = new URL(request.url());
    if (path === "/api/config/repositories/demo" && request.method() === "PUT") {
      writes++;
      snapshot.operation_id = request.postDataJSON().sync_id;
      if (writes === 1) {
        // 第一次模拟首轮查询前就已经失败的保存操作。
        Object.assign(snapshot, { status: "failed", error: "GitLab HTTP 403" });
        return route.fulfill({ status: 422, json: { detail: snapshot.error } });
      }
      Object.assign(snapshot, { status: "running", error: null });
      // 第三次只让长连接断开，后端继续运行，不应迫使用户重试。
      if (writes === 3) return route.abort();
      await gate;
      return route.fulfill({ json: replies["/api/config"] }).catch(() => {});
    }
    if (request.method() !== "GET") return route.abort();
    if (path === "/api/repository-sync") {
      if (interrupt) {
        interrupt = false;
        return route.abort();
      }
      if (searchParams.get("operation_id") === snapshot.operation_id && searchParams.get("repository_id") === "demo") {
        return route.fulfill({ json: snapshot });
      }
      return route.fulfill({ body: "null", contentType: "application/json" });
    }
    if (path === "/api/config" && writes > 1 && snapshot.status === "running") {
      conflicts++;
      return route.fulfill({ status: 409, json: { detail: "仓库正在迁移" } });
    }
    if (path === "/api/prompts/variables") return route.fulfill({ json: { names: [] } });
    if (path.endsWith("/workspace/warmup")) return route.fulfill({ json: { status: "unconfigured", logs: [] } });
    return route.fulfill({ json: replies[path] ?? [] });
  });
  page.setDefaultTimeout(6000);
  await page.reload();
  const top = name => page.locator(".topbar").getByRole("button", { name, exact: true });
  const panel = page.getByRole("region", { name: "仓库同步进度" });
  const bar = panel.getByRole("progressbar", { name: "接收对象" });
  await page.locator(".sidebar nav button").filter({ hasText: "仓库" }).click();
  await page.getByRole("button", { name: "查看仓库 demo" }).click();
  await top("编辑仓库").click();
  await page.getByLabel("远端仓库地址 / 项目路径").fill("new/demo");
  await top("保存并同步远端").click();
  await page.getByRole("alert").filter({ hasText: "校验目标项目权限失败，GitLab HTTP 403" }).waitFor();
  await top("保存并同步远端").click();
  await panel.getByRole("status").filter({ hasText: "校验目标项目权限" }).waitFor();
  check(await panel.locator("progress").count() === 0, "校验时显示了虚构的百分比");
  check(/^[a-f0-9]{32}$/.test(snapshot.operation_id), "操作标识有误");
  Object.assign(snapshot, { stage: "clone", progress: { label: "接收对象", percent: 68, current: 68, total: 100,
    received_bytes: 2097152, bytes_per_second: 524288 } });
  await bar.waitFor();
  const text = await panel.innerText();
  for (const part of ["68%", "2.0 MiB", "512.0 KiB/s", "1 分 12 秒", "3 秒"]) check(text.includes(part), "缺少 " + part);
  interrupt = true;
  await panel.getByText(/正在重连/).waitFor();
  check(await bar.isVisible(), "临时断网丢失上次进度");
  await panel.getByText(/正在重连/).waitFor({ state: "hidden" });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await bar.waitFor();
  check(await panel.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth), "窄屏进度超出视口");
  Object.assign(snapshot, { stage: "archive", progress: null });
  await panel.getByRole("status").filter({ hasText: "归档旧仓库" }).waitFor();
  check(!await bar.isVisible(), "归档仍显示克隆进度");
  config.repositories[0].project = "new/demo";
  Object.assign(snapshot, { stage: "publish", status: "completed" });
  release();
  await page.getByText("仓库 demo 的远端同步已完成").waitFor();
  await page.getByRole("button", { name: "查看仓库 demo" }).waitFor();
  check(writes === 2 && conflicts === 0, "刷新重复保存或过早加载完整配置");
  check(await page.evaluate(() => !history.state?.teamworkRepositorySync), "完成后仍记录操作");
  await page.setViewportSize({ width: 1360, height: 880 });
  await page.getByRole("button", { name: "查看仓库 demo" }).click();
  await top("编辑仓库").click();
  await page.getByLabel("远端仓库地址 / 项目路径").fill("next/demo");
  snapshot.stage = "remote";
  await top("保存并同步远端").click();
  await panel.getByRole("status").filter({ hasText: "检查远端与默认分支" }).waitFor();
  check(await top("同步中…").isDisabled(), "断开保存连接后过早解锁");
  config.repositories[0].project = "next/demo";
  Object.assign(snapshot, { stage: "publish", status: "completed" });
  await top("编辑仓库").waitFor();
  check(await page.getByLabel("远端仓库地址 / 项目路径").inputValue() === "next/demo", "断线后未读取同步结果");
  check(writes === 3 && conflicts === 0, "断线后重复提交或过早读取配置");
  return "快速失败、重试、传输、重连、窄屏刷新、归档与保存中断恢复通过";
}
