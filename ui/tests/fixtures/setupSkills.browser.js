async (page) => {
  // 在本地构建页用 Playwright CLI 的 run-code 执行，拦截全部接口，避免改动实际配置。
  const config = {
    skills: { existing: { path: "./skills/existing" } },
    agents: { root: { prompt: "审核", allowed_sub_agents: ["child"] }, child: { prompt: "辅助" }, outside: {} },
    rules: [{ name: "审核", events: ["change_request.opened"], agents: ["root"] }],
    providers: {}, repositories: [], scheduled_rules: [],
  };
  const replies = {
    "/api/config": { revision: "demo", document: config },
    "/api/options": { events: ["change_request.opened"] },
    "/api/prompts/agent-variables": { names: { root: ["REVIEW_SKILLS"], child: ["CHILD_ONLY", "INHERIT"] },
      errors: {}, reserved: [] },
    "/api/status": { stats: { runs: {}, events: {}, change_requests: {} } },
    "/api/events": { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 },
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
  };
  replies["/api/change-requests"] = replies["/api/events"];
  const writes = [];
  await page.route("**/api/**", route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (req.method() === "GET") return route.fulfill({ json: replies[path] ?? [] });
    if (path === "/api/skill-directories") {
      const { name } = req.postDataJSON();
      return route.fulfill({ json: { name, valid: true, path: "./skills/" + name } });
    }
    if (path === "/api/skill-directories/inspect") {
      return route.fulfill({ json: { name: "server", valid: true, path: req.postDataJSON().path } });
    }
    if (path === "/api/setup/preview" || path === "/api/setup/complete") {
      const draft = req.postDataJSON();
      writes.push(draft);
      if (path.endsWith("complete")) return route.fulfill({ json: replies["/api/config"] });
      return route.fulfill({ json: {
        preflight: { enabled: !!draft.preflight?.enabled, step_count: draft.preflight?.steps?.length ?? 0,
          timeout_seconds: draft.preflight?.timeout_seconds ?? 1800, rules: [] },
        rules: [], allowed_skills: draft.allowed_skills, agent_skills: draft.agent_skills,
        environment_names: Object.keys(draft.environment ?? {}),
        agent_environment_names: Object.fromEntries(Object.entries(draft.agent_environment ?? {})
          .map(([name, values]) => [name, Object.keys(values)])),
      } });
    }
    return route.abort();
  });
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const button = (root, name) => root.getByRole("button", { name, exact: true });
  const wizard = page.getByRole("dialog", { name: "一键配置" });
  const modal = page.getByRole("dialog", { name: "添加 Skill" });
  const add = button(wizard, "+ 添加 Skill");
  page.setDefaultTimeout(4000);
  await page.reload();
  await button(page, "一键配置").first().click();
  await button(wizard, "下一步").click();
  await wizard.locator('[name="repository-remote"]').fill("https://github.com/example/demo");
  await wizard.locator('[aria-label="平台凭据"]').waitFor();
  await wizard.locator('[name="platform-access-token"]').click();
  await wizard.locator('[name="platform-access-token"]').fill("test-only");
  await button(wizard, "下一步").click();
  await button(wizard, "下一步").click();
  await add.click();
  await page.keyboard.press("Escape");
  await modal.waitFor({ state: "detached" });
  check(await add.evaluate(el => document.activeElement === el), "Esc 应只关闭添加框并恢复焦点");
  await add.click();
  await button(modal, "从电脑导入文件夹").click();
  check(await modal.locator("input[webkitdirectory]").count() === 1, "导入应选择完整目录");
  await button(modal, "新建 Skill").click();
  await modal.getByLabel(/^配置 ID/).fill("existing");
  await button(modal, "创建并添加").click();
  await modal.getByText(/ID 已存在/).waitFor();
  await modal.getByLabel(/^配置 ID/).fill("new-id");
  await modal.getByLabel(/^Skill 名称/).fill("my-review");
  await modal.getByLabel(/^描述/).fill("测试用审核");
  await modal.getByLabel(/^操作说明/).fill("测试说明");
  await button(modal, "创建并添加").click();
  await add.click();
  await button(modal, "引用已有目录").click();
  await modal.getByLabel(/^包含 SKILL/).fill("./server");
  await button(modal, "添加到草稿").click();

  // 只给子 Agent 分配，移除目录时也要清理已选的独立项。
  await button(wizard, "+ 添加 Agent").click();
  const picker = wizard.getByRole("combobox", { name: "选择独立配置的 Agent" });
  const agents = wizard.getByRole("listbox", { name: "可选 Agent" });
  check((await agents.getByRole("option").count()) === 2, "向导只能选择已关联的 Agent");
  await picker.press("Escape");
  check(!await agents.count() && !await page.getByRole("alertdialog").count(), "Esc 应只收起候选");
  await button(wizard, "展开 Agent 列表").click();
  await picker.fill("CHILD");
  await picker.press("Enter");
  const child = wizard.locator(".skill-override");
  await child.getByText("仅允许所选", { exact: true }).click();
  for (const id of ["server", "new-id"]) await child.getByText(id, { exact: true }).click();
  await button(wizard, "移除待注册 Skill server").click();
  // 跳过可选的环境变量和 CI 步骤，保留前一步配置的 Skill。
  await button(wizard, "下一步").click();
  await button(wizard, "下一步").click();
  await button(wizard, "检查配置").click();
  await button(wizard, "完成配置").waitFor();
  check(writes.length === 1, "预览前不应提交配置");
  check(!("environment" in writes[0]) && !("agent_environment" in writes[0]), "跳过不应提交空覆盖");

  check(!("preflight" in writes[0]), "跳过门禁不应提交默认值");

  // 从第 7 步返回到环境变量，检查草稿和 CI 一并保存。
  await button(wizard, "上一步").click();
  await button(wizard, "上一步").click();
  const shared = wizard.locator(".repository-environment section").first();
  const group = wizard.locator(".repository-agent-environments");
  await button(shared, "+ 添加变量").click();
  await shared.getByRole("option", { name: "REVIEW_SKILLS" }).waitFor();
  check(!(await shared.getByRole("option", { name: "GITHUB_TOKEN" }).count()), "第 2 步凭证不能重复添加");
  await shared.getByRole("option", { name: "REVIEW_SKILLS" }).click();
  await shared.getByLabel("REVIEW_SKILLS 的变量值").fill("my-review");
  await button(group, "+ 添加 Agent").click();
  // 第 4 步配置过 Skill 的 Agent 在第 5 步仍可配置独立环境变量。
  await group.getByRole("combobox", { name: "选择独立环境变量的 Agent" }).fill("chi");
  await group.getByRole("option", { name: "child" }).click();
  await group.getByLabel("CHILD_ONLY 的变量值").fill("child-setting");
  await button(wizard, "上一步").click();
  await button(wizard, "下一步").click();
  check(await group.getByLabel("CHILD_ONLY 的变量值").inputValue() === "child-setting", "返回后应保留独立变量");
  await button(wizard, "下一步").click();
  const ci = wizard.locator(".setup-preflight");
  await ci.getByRole("switch").click();
  await ci.getByText(/所选规则均未开启/).waitFor();
  await ci.getByLabel(/^CI 总超时/).fill("480");
  await button(ci, "+ 添加步骤").click();
  await ci.getByLabel(/^步骤名称/).last().fill("unit-tests");
  // 模拟逐字键入，检查回车在下一个参数输入前不会丢失。
  const args = ci.locator(".repository-preflight-args textarea").last();
  await args.fill("ci/test.sh");
  await args.press("End");
  await args.press("Enter");
  await args.pressSequentially("--verbose");
  await ci.getByTitle("上移").last().click();
  await button(wizard, "上一步").click();
  await button(wizard, "下一步").click();
  check(await ci.getByLabel(/^步骤名称/).first().inputValue() === "unit-tests", "返回后应保留命令顺序");
  await button(wizard, "检查配置").click();
  const summary = await wizard.locator(".quick-setup-summary").innerText();
  check(summary.includes("2 个步骤") && summary.includes("480 秒") && !summary.includes("ci/preflight.sh"),
    "第 7 步应显示门禁摘要并省略命令参数");
  check(summary.includes("REVIEW_SKILLS") && summary.includes("CHILD_ONLY") && !summary.includes("child-setting"),
    "摘要只应列变量名");
  await button(wizard, "完成配置").click();
  await wizard.waitFor({ state: "detached" });
  check(writes.length === 3 && JSON.stringify(writes[1]) === JSON.stringify(writes[2]), "最后一次预览和完成的配置应一致");
  const draft = writes[2];
  check(draft.preflight.enabled && draft.preflight.steps[0].name === "unit-tests", "门禁草稿未一并提交");
  check(draft.preflight.steps[0].command.join("|") === "bash|ci/test.sh|--verbose", "每一行应单独保存为一个参数");
  check(draft.environment.REVIEW_SKILLS.value === "my-review" && draft.agent_environment.child.CHILD_ONLY.value === "child-setting"
    && !("INHERIT" in draft.agent_environment.child), "公共变量、独立项或空行继承异常");
  check(draft.register_new_skills && draft.new_skills["new-id"] === "./skills/my-review" && !draft.new_skills.server, "注册列表错误");
  check(draft.allowed_skills === null && draft.agent_skills.child.join() === "new-id" && !("root" in draft.agent_skills), "授权范围错误");
}
