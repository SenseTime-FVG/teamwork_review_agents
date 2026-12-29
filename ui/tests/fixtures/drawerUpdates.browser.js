async (page) => {
  // 仅在本机静态构建页模拟版本发布，不读写真实后台。
  const home = page.url();
  if (!home.startsWith("http://127.0.0.1:")) throw new Error("请使用本地静态服务");
  const original = await page.locator('meta[name="teamwork-ui-version"]').getAttribute("content");
  let version = original;
  let releases = 0;
  const writes = [];
  const retries = [];
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const change = {
    snapshot_key: "demo-42", repository_id: "demo", number: 42, state: "opened", title: "仅用于渲染的标题",
    source_branch: "feature", target_branch: "main", labels: [], head_sha: "a".repeat(40),
    updated_at: "2026-10-09T01:00:00Z", pipeline_status: "success", merge_status: "clean",
  };
  const discovered = Math.floor(Date.now() / 1000) - 1035;
  const event = {
    repository_id: "demo", number: 42, event_id: "evt", event_type: "change_request.discovered",
    occurred_at: change.updated_at, origin: "scanner", status: "completed", attempts: 1,
    created_at: discovered, updated_at: discovered + 1065,
    trigger_count: 1, agent_completed_count: 1, error: "仅用于渲染的错误",
  };
  const run = {
    repository_id: "demo", run_id: "root", agent_name: "reviewer", change_request_number: 42,
    started_at: 10, finished_at: 20, status: "completed", resource_key: "demo:42", attempts: 1,
    prompt: "仅用于渲染的提示词", environment: {}, final_message: "模拟运行结果", children: [],
  };
  const child = { ...run, run_id: "child", agent_name: "worker", parent_run_id: run.run_id };
  const ci = {
    run_id: "ci", repository_id: "demo", number: 42, status: "failure", phase: "finished", steps: [],
    started_at: 10, finished_at: 20, linked_events: [], output: "模拟 CI 输出\n".repeat(130),
    diagnosis: { status: "completed", agent_name: "reviewer", agent_run_id: "root", report: "模拟诊断" },
  };
  const logs = Array.from({length: 45}, (_, id) => ({
    id: id + 1, created_at: 100 + id, stream: "system", event_type: "ci.wait.progress",
    payload: JSON.stringify({ number: id + 1, deadline: 1900, status: "pending", check_count: id }),
  }));
  // 命令、输出和合并的两条原始记录分别滚动，末尾额外保留足够的消息供定位。
  const log = (id, event_type, data) => ({
    id, created_at: 100 + id, stream: "stdout", event_type, payload: JSON.stringify(data),
  });
  const command = { type: "command_execution", call_id: "cmd", command: "仅用于渲染的长命令\n".repeat(180) };
  logs.push(
    // 协议记录不生成卡片。前六条过期后，工具开始恰好是第 2,000 条，完成在下一页。
    ...Array.from({ length: 1959 }, (_, index) => log(46 + index, "response.created", {})),
    log(2005, "model.request_started", { request_round: 1, model: "test" }),
    log(2006, "item.started", { item: command }),
    log(2007, "item.completed", { item: { ...command, exit_code: 0, aggregated_output: "仅用于渲染的长输出\n".repeat(240) } }),
    ...Array.from({ length: 24 }, (_, index) => log(2008 + index, "item.completed", {
      item: { type: "agent_message", text: "后续消息 " + index },
    })),
    log(2032, "item.completed", { item: { type: "command_execution", command: "测试失败", exit_code: 1 } }),
    log(2033, "turn.completed", {}),
  );
  const list = items => ({ items, total: items.length, page: 1, page_size: 10, total_pages: 1 });
  const responses = {
    "/api/config": { revision: "test", document: { repositories: [], providers: {}, agents: {}, rules: [], scheduled_rules: [] } },
    "/api/options": {events: []}, "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
    "/api/change-request-detail": { ...change, events: [event] },
    // 覆盖新执行、复用、尚未开始、嵌套子任务和没有父节点的运行。
    "/api/events/evt": {
      ...event,
      preflights: [
        { ...ci, finished_at: 588, reused: 0, diagnosis_status: "completed" },
        { ...ci, run_id: "old-ci", finished_at: 85, reused: 1, linked_at: 1000, diagnosis_status: "running" },
      ],
      dispatches: [
        { ...run, rule_name: "test", run_status: "completed", finished_at: 455.46 },
        { agent_name: "pending", rule_name: "wait", run_status: "queued" },
      ],
      agent_runs: [
        { ...child, run_status: "completed", finished_at: 146 },
        { ...child, run_id: "orphan", agent_name: "orphan", parent_run_id: "missing",
          run_status: "running", started_at: Date.now() / 1000 - 120, finished_at: null },
      ],
    },
    "/api/runs": [run], "/api/runs/root": { ...run, status: "running", finished_at: null, children: [child] }, "/api/runs/child": child,
    "/api/runs/root/logs": logs, "/api/runs/child/logs": logs,
    "/api/preflight-runs": [ci], "/api/preflight-runs/ci": ci,
  };
  // 重试只允许提交老 CI 的诊断序号，两层详情都使用同一份模拟状态。
  const oldCheck = responses["/api/events/evt"].preflights[1];
  oldCheck.diagnosis_attempt = 1;
  const oldCI = { ...ci, run_id: "old-ci", diagnosis_history: [] };
  responses["/api/preflight-runs/old-ci"] = oldCI;
  const setDiagnosis = (status, error = null) => {
    oldCheck.diagnosis_status = status;
    oldCheck.diagnosis_error = error;
    oldCI.diagnosis = { status, agent_name: "reviewer", agent_run_id: "child", error,
      report: status === "completed" ? "重试报告" : "", attempt: oldCheck.diagnosis_attempt };
  };
  const cursors = [];
  await page.addInitScript(() => { window.__savedPosition = history.state?.teamworkUpdate; });
  await page.route("**/api/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "POST" && path === "/api/preflight-runs/old-ci/diagnosis/retry") {
      const { attempt } = request.postDataJSON();
      retries.push(attempt);
      if (attempt !== oldCheck.diagnosis_attempt) return route.fulfill({ status: 409, json: { detail: "重复请求" } });
      oldCI.diagnosis_history.unshift(oldCI.diagnosis);
      oldCheck.diagnosis_attempt++;
      setDiagnosis("running");
      return route.fulfill({ status: 202, json: { accepted: true, attempt: oldCheck.diagnosis_attempt } });
    }
    if (request.method() !== "GET") { writes.push(path); return route.abort(); }
    if (path === "/api/runs/root/logs" || path === "/api/runs/root/stream") {
      const query = new URL(request.url()).searchParams;
      const after = Number(query.get("after_id") ?? 0);
      const remaining = responses["/api/runs/root/logs"].filter(item => item.id > after);
      if (path.endsWith("/logs")) {
        cursors.push(after);
        return route.fulfill({ json: remaining.slice(0, Number(query.get("limit"))) });
      }
      // 普通首次打开只取第一页，其余记录和真实后台一样通过日志流送达。
      cursors.push(`stream:${after}`);
      const body = remaining.map(item => `event: log\ndata: ${JSON.stringify(item)}\n\n`).join("");
      return route.fulfill({ contentType: "text/event-stream", body: body + "event: end\ndata: {}\n\n" });
    }
    if (path.endsWith("/stream")) return route.fulfill({ contentType: "text/event-stream", body: "event: end\ndata: {}\n\n" });
    if (path === "/api/status") return route.fulfill({ json: {
      stats: { runs: {}, events: {}, change_requests: {} }, config_revision: "test", ui_version: version,
    } });
    // 更新后移走列表行，确认恢复独立于列表当前分页。
    if (path === "/api/change-requests") return route.fulfill({ json: list(releases ? [] : [change]) });
    if (path === "/api/events") return route.fulfill({ json: list(releases ? [] : [event]) });
    return route.fulfill({ json: responses[path] ?? [] });
  });
  await page.route(home, async route => {
    const response = await route.fetch();
    await route.fulfill({ response, body: (await response.text()).replace(original, version) });
  });
  page.setDefaultTimeout(7000);
  const publish = async (focus = true) => {
    const navigation = page.waitForEvent("load");
    version = String(++releases).padStart(24, "a");
    if (focus) await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await navigation;
    check((await page.locator('meta[name="teamwork-ui-version"]').getAttribute("content")) === version, "没有进入新版");
    const saved = await page.evaluate(() => JSON.stringify(window.__savedPosition));
    check(saved && !saved.includes("仅用于渲染") && !saved.includes("模拟 CI 输出"), "导航记录包含业务数据");
  };
  const top = loc => loc.evaluate(el => el.scrollTop);
  const scroll = async (loc, value) => {
    await loc.evaluate((el, y) => { el.scrollTop = y; }, value);
    check((await top(loc)) === value, "测试数据没有产生足够滚动空间");
  };
  const dialogs = page.locator("aside[data-update-drawer]");
  const agents = page.locator(".layered-detail-drawer");
  const close = async () => dialogs.last().locator(".run-drawer-close").click();
  // 主运行、子运行和诊断入口都应默认展示详情，消息角标仍在最后一项。
  const checkTabs = async agent => {
    await agent.locator(".agent-timing-total").waitFor();
    const tabs = await agent.locator(".run-drawer-tabs button").allTextContents();
    check(tabs.length === 3 && tabs[0] === "运行详情" && tabs[1] === "最终结果" && /^消息\s*[1-9]/.test(tabs[2]), "页签顺序或角标错误 " + tabs);
  };
  try {
    await page.setViewportSize({ width: 1280, height: 580 });
    await page.reload();
    await page.locator(".overview-detail-row").filter({hasText: change.title}).first().click();
    await dialogs.last().locator(".event-record-card").first().click();
    const cards = page.locator(".event-execution-card");
    await cards.nth(5).waitFor();
    const elapsed = cards.locator(".event-elapsed strong");
    const durations = await elapsed.allTextContents();
    // 运行树中子 Agent 紧跟父节点，随后才是下一条尚未调度的根任务。
    check(durations.slice(0, 5).join(",") === "9 分 38 秒,1 分 15 秒,7 分 25 秒,2 分 16 秒,—", "卡片耗时错误 " + durations);
    check(await cards.nth(1).getByText("原始耗时").isVisible(), "复用 CI 缺少标记");
    // 已生成报告仍要保留原始 CI 失败结论，复用记录应能独立刷新诊断。
    check((await cards.first().locator(".status-pill").allTextContents()).join(",") === "未通过,报告已生成", "CI 与诊断状态混淆");
    await cards.nth(1).getByText("正在诊断").waitFor();
    // 事件本身已处理，还有子运行时仍须计时。下一轮接口轮询取得结果后固定为 17 分 14.76 秒。
    const summary = page.locator(".event-timeline");
    const total = summary.locator(".event-total strong");
    await summary.getByText("进行中", { exact: true }).waitFor();
    const beforeTick = await total.innerText();
    await page.waitForFunction(([before, seconds]) =>
      document.querySelectorAll(".event-execution-card .event-elapsed strong")[5]?.textContent !== before
        && document.querySelector(".event-timeline .event-total strong")?.textContent !== seconds, [durations[5], beforeTick]);
    const last = responses["/api/events/evt"].agent_runs[1];
    last.run_status = "completed";
    last.finished_at = discovered + 1034.759;
    await page.waitForFunction(end =>
      document.querySelector(".event-timeline > span:last-child strong")?.textContent === new Date(end * 1000).toLocaleString("zh-CN"),
      last.finished_at);
    check(await total.innerText() === "17 分 14.76 秒", "未按最晚子运行结束时间停表");
    const reused = responses["/api/events/evt"].preflights[1];
    setDiagnosis("failed", "诊断达到轮数上限");
    const failed = cards.nth(1).getByText("诊断失败");
    await failed.waitFor();
    check(await failed.getAttribute("title") === reused.diagnosis_error, "缺少诊断失败原因");
    check(await total.innerText() === "17 分 14.76 秒", "刷新复用诊断影响了事件耗时");
    check(await summary.evaluate((el, start) => el.innerText.includes(new Date(start * 1000).toLocaleString("zh-CN")), discovered), "未按入库时间计算");
    const columns = await cards.locator(".event-elapsed").evaluateAll(nodes => nodes.map(el => el.getBoundingClientRect().left));
    check(Math.max(...columns) - Math.min(...columns) < 1, "耗时列未对齐");
    await page.setViewportSize({ width: 360, height: 580 });
    check(await cards.first().locator(".status-pill").evaluateAll(nodes =>
      nodes.length === 2 && nodes[0].getBoundingClientRect().top === nodes[1].getBoundingClientRect().top
    ), "窄屏 CI 和诊断标签换行");
    check(await cards.evaluateAll(nodes => nodes.every(el => el.scrollWidth <= el.clientWidth)), "窄屏卡片溢出");
    check(await summary.evaluate(el => el.scrollWidth <= el.clientWidth), "窄屏事件总耗时溢出");
    await page.setViewportSize({ width: 1280, height: 580 });
    // 从事件重试后不应误开抽屉，随后从详情再次重试，两个入口都应停止展示旧错误。
    const retry = dialogs.last().getByRole("button", { name: "重新诊断" });
    await retry.click();
    await cards.nth(1).getByText("正在诊断").waitFor();
    check(await dialogs.count() === 2 && await retry.count() === 0, "重试误开详情或仍可重复提交");
    setDiagnosis("timed_out", "本轮诊断超时");
    await cards.nth(1).getByText("诊断超时").click();
    await retry.click();
    await dialogs.last().getByText("正在诊断").waitFor();
    setDiagnosis("completed");
    await dialogs.last().getByText("重试报告").waitFor();
    const history = dialogs.last().locator(".diagnosis-history");
    await history.locator("summary").click();
    check(await history.getByRole("button", { name: "查看诊断运行" }).count() === 2, "历史运行入口丢失");
    check(await history.getByText("诊断达到轮数上限").isVisible(), "历史错误丢失");
    await close();
    await cards.nth(1).getByText("报告已生成").waitFor();
    check(retries.join(",") === "1,2" && await retry.count() === 0, "诊断序号或终态错误");
    check(await total.innerText() === "17 分 14.76 秒", "重新诊断影响原事件耗时");
    // 点击诊断标签仍进入同一次 CI 的详情。
    await cards.first().getByText("报告已生成").click();
    await dialogs.last().getByText("模拟诊断").waitFor();
    await close();
    await cards.nth(2).click();
    await checkTabs(agents.first());
    await agents.first().locator(".children-list button").click();
    await checkTabs(agents.last());
    await agents.last().getByRole("button", {name:"最终结果"}).click();
    await agents.last().getByText("模拟运行结果").waitFor();
    const bodies = dialogs.locator(".run-drawer-body");
    const offsets = await bodies.evaluateAll(nodes => nodes.map(el => el.scrollTop));
    check(offsets.length === 4 && offsets[2] > 0, "未建立嵌套详情");
    // 第一轮不发送 focus，验证后台轮询本身能切到新版。
    await publish(false);
    await agents.last().getByText("模拟运行结果").waitFor();
    await agents.first().locator(".children-list button").waitFor();
    await dialogs.first().locator(".event-record-card").waitFor();
    await dialogs.nth(1).locator(".event-record-card").first().waitFor();
    check(await total.innerText() === "17 分 14.76 秒", "重载后事件总耗时变化");
    const after = await bodies.evaluateAll(nodes => nodes.map(el => el.scrollTop));
    check(JSON.stringify(after) === JSON.stringify(offsets), "嵌套位置不一致 " + offsets + " → " + after);
    await close();
    await agents.first().getByRole("button", { name: /^消息/ }).click();
    const messages = agents.first().locator(".run-message-viewport");
    await messages.locator("article").first().waitFor();
    await scroll(messages, 150);
    await publish();
    await messages.locator("article").first().waitFor();
    check(await top(messages) === 150, "阅读中的消息被滚动到底部");
    // 阅读长工具输出时，更新后的日志窗口可能已不包含最早几条消息。
    await messages.getByRole("button", { name: "请求详情" }).click();
    await messages.locator(".timeline-request > summary").click();
    const tool = messages.locator(".timeline-tool:not(.has-error)");
    await tool.locator(".timeline-tool-toggle").click();
    await tool.locator(".run-message-raw summary").click();
    const raw = tool.locator(".run-message-raw pre");
    await raw.nth(1).waitFor();
    const parts = [tool.locator(".run-message-body"), tool.locator(".run-message-detail"), raw.first(), raw.nth(1)];
    const positions = [101, 240, 81, 173];
    for (const [i, part] of parts.entries()) await scroll(part, positions[i]);
    const relativeTop = () => tool.evaluate(el =>
      el.getBoundingClientRect().top - el.closest(".run-message-viewport").getBoundingClientRect().top);
    await scroll(messages, Math.round(await top(messages) + await relativeTop() + 330));
    const beforeTool = await relativeTop();
    const beforeList = await top(messages);
    responses["/api/runs/root/logs"] = logs.slice(6);
    cursors.length = 0;
    const resumed = page.waitForResponse(res => new URL(res.url()).pathname === "/api/runs/root/stream");
    await publish();
    await resumed;
    await tool.waitFor();
    check(cursors.join() === "0,2006,stream:2033", "未在定位前按游标补齐工具结果 " + cursors);
    check(await tool.locator(".timeline-tool-toggle").getAttribute("aria-expanded") === "true", "工具输出被折叠");
    check(await messages.locator(".timeline-request[open]").count() === 1, "请求详情被折叠");
    check(await raw.count() === 2, "未恢复工具原始数据");
    for (const [i, part] of parts.entries()) check(await top(part) === positions[i], "工具内部位置丢失 " + i);
    check(await top(messages) < beforeList && Math.abs(await relativeTop() - beforeTool) <= 1, "消息位置未跟随前文变化");
    // 连续发布时以最新的操作为准，已收起原始数据，不再复用第一次保存的展开状态。
    await tool.locator(".run-message-raw summary").click();
    await raw.first().waitFor({ state: "detached" });
    await scroll(parts[1], 130);
    await publish();
    await parts[1].waitFor();
    check(await raw.count() === 0 && await top(parts[1]) === 130, "连续更新时还原了旧的阅读状态");
    // 本条工具记录不再可用时，只回退一次，不抢占后续滚动。
    const fallback = await top(messages);
    responses["/api/runs/root/logs"] = logs.slice(6).filter(item => item.id !== 2006 && item.id !== 2007);
    await publish();
    await messages.locator("article").first().waitFor();
    check(await top(messages) === fallback, "记录缺失时未恢复列表偏移");
    responses["/api/runs/root/logs"] = logs;
    await close(); await close(); await close();
    await page.locator(".sidebar nav button").filter({hasText:"运行与日志"}).click();
    await page.locator(".run-row").filter({hasText:"本地 Preflight"}).click();
    const output = page.locator(".preflight-live-output");
    await scroll(output, 230);
    await page.getByRole("button", {name:"查看诊断运行"}).click();
    await checkTabs(agents);
    await publish();
    await agents.locator(".agent-timing-total").waitFor();
    await output.waitFor();
    check(await top(output) === 230, "CI 阅读位置丢失");
    await close(); await close();
    await page.locator(".run-row").filter({hasText:"reviewer"}).click();
    await checkTabs(agents);
    await agents.getByRole("button", { name: /^消息/ }).click();
    await messages.locator("article").first().waitFor();
    // 默认展开异常。手动收起后，即使视图跟随末尾，重载也应保留展开选择。
    const issue = messages.locator(".timeline-tool.has-error .timeline-tool-toggle");
    const stage = messages.locator(".timeline-stage-toggle");
    check(await issue.getAttribute("aria-expanded") === "true", "失败工具默认应展开");
    await issue.click();
    await stage.click();
    await messages.evaluate(el => { el.scrollTop = el.scrollHeight; });
    await publish();
    await messages.locator("article").first().waitFor();
    check(await issue.getAttribute("aria-expanded") === "false", "手动收起的失败工具再次展开");
    check(await stage.getAttribute("aria-expanded") === "true", "运行收尾重新折叠");
    await page.waitForFunction(() => {
      const el = document.querySelector(".run-message-viewport");
      return el && el.scrollHeight > el.clientHeight && el.scrollHeight - el.scrollTop - el.clientHeight < 2;
    });
    // 只读抽屉上方还有操作确认时必须等用户关闭，不能重放取消动作。
    await agents.getByRole("button", {name:"取消运行"}).click();
    const confirm = page.locator(".agent-action-confirmation");
    await confirm.waitFor();
    const before = await page.evaluate(() => performance.timeOrigin);
    version = String(++releases).padStart(24, "a");
    const nextStatus = page.waitForResponse(res => new URL(res.url()).pathname === "/api/status");
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await nextStatus;
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    check(await confirm.isVisible() && await page.evaluate(() => performance.timeOrigin) === before, "确认框被中断");
    const resume = page.waitForEvent("load");
    await confirm.getByLabel("关闭确认弹窗").click();
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await resume;
    await messages.locator("article").first().waitFor();
    check(!await confirm.isVisible(), "不应恢复操作确认");
    check(!writes.length, "恢复时触发了写请求");
    return { releases, offsets, writes };
  } finally {
    await page.unrouteAll({ behavior: "wait" });
  }
}
