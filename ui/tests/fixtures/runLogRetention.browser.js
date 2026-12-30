async (page) => {
  // 仅在本机静态构建页模拟清理，不接入真实管理后台。
  const home = page.url();
  if (!home.startsWith("http://127.0.0.1:")) throw new Error("请使用本地静态服务");
  page.setDefaultTimeout(6000);
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const base = { repository_id: "demo", status: "running", attempts: 1, started_at: Date.now() / 1000, finished_at: null };
  const ci = { ...base, run_id: "ci", steps: [], linked_events: [], trigger_source: "manual", branch: "main" };
  const agent = { ...base, run_id: "agent", agent_name: "reviewer", children: [], resource_key: "demo:1", environment: {} };
  const empty = { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 };
  const responses = {
    "/api/events": empty, "/api/change-requests": empty,
    "/api/config": { revision: "test", document: { repositories: [], providers: {}, agents: {}, rules: [], scheduled_rules: [] } },
    "/api/status": { config_revision: "test", stats: { runs: {}, events: {}, change_requests: {} } },
    "/api/options": { events: [] },
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
    "/api/runs": [agent], "/api/preflight-runs": [ci],
  };
  let mode = "removed";
  let reads = 0;
  const mock = async route => {
    const request = route.request();
    if (request.method() !== "GET") return route.abort();
    const path = new URL(request.url()).pathname;
    if (path === "/api/runs/agent" || path === "/api/preflight-runs/ci") {
      reads++;
      if (mode === "retry" && reads === 2) return route.abort();
      if (mode === "retry" && reads === 3) return route.fulfill({ status: 404, json: { detail: "无记录" } });
      if (mode === "complete" && reads === 2) {
        return route.fulfill({ json: { ...agent, status: "completed", finished_at: Date.now() / 1000, final_message: "最终结果已刷新" } });
      }
      return route.fulfill({ json: path.endsWith("/ci") ? ci : agent });
    }
    if (path.endsWith("/stream")) {
      // 等详情加载后再发出清理通知，检查已展示的内容没有被清空。
      const isCI = path.includes("preflight");
      await page.locator(isCI ? ".preflight-live-output" : ".agent-timing-total").waitFor();
      const log = { id: 1, created_at: base.started_at, stream: "stdout", event_type: isCI ? "output" : "item.completed",
        payload: isCI ? "保留 CI 日志" : JSON.stringify({ item: { type: "agent_message", text: "保留 Agent 消息" } }) };
      const end = mode === "removed" ? { reason: "removed" } : {};
      return route.fulfill({ contentType: "text/event-stream",
        body: "event: output\ndata: " + JSON.stringify(log) + "\n\nevent: end\ndata: " + JSON.stringify(end) + "\n\n" });
    }
    return route.fulfill({ json: responses[path] ?? [] });
  };
  await page.route("**/api/**", mock);
  const closed = page.getByText(/运行记录已清理/);
  const close = () => page.locator(".run-drawer-close").click();
  const open = async (label, scenario) => {
    reads = 0;
    mode = scenario;
    await page.locator(".run-row").filter({ hasText: label }).click();
  };
  try {
    await page.reload();
    await page.locator(".sidebar nav button").filter({ hasText: "运行与日志" }).click();
    await open("本地 Preflight", "removed");
    await closed.waitFor();
    await page.getByText("保留 CI 日志", { exact: true }).waitFor();
    await page.waitForTimeout(1300);
    check(reads === 1, "CI 收到清理通知后仍在刷新");
    await close();

    // 正常结束帧不打断详情轮询。暂时断线后继续，到明确的 404 为止。
    await open("本地 Preflight", "retry");
    await closed.waitFor({ timeout: 6000 });
    await page.waitForTimeout(1300);
    check(reads === 3, "CI 断线重试或 404 停止条件错误");
    await close();

    await open("reviewer", "removed");
    await closed.waitFor();
    await page.waitForTimeout(5300);
    check(reads === 1, "Agent 清理后仍然获取最终详情或轮询耗时");
    await page.getByRole("button", { name: /^消息/ }).click();
    await page.getByText("保留 Agent 消息", { exact: true }).first().waitFor();
    await close();

    // 流结束时详情请求断线，由仍在运行的计时轮询识别 404，之后不再定时请求。
    await open("reviewer", "retry");
    await closed.waitFor({ timeout: 8000 });
    await page.waitForTimeout(5300);
    check(reads === 3, "Agent 详情轮询未在 404 后停止");
    await close();

    await open("reviewer", "complete");
    await page.getByRole("button", { name: "最终结果" }).click();
    await page.getByText("最终结果已刷新", { exact: true }).waitFor();
    check(reads === 2, "Agent 正常结束后没有按预期更新详情");
    await close();
    return "清理后停止刷新并保留日志，断线重试、404 停止和正常结束均通过";
  } finally {
    await page.unroute("**/api/**", mock);
  }
}
