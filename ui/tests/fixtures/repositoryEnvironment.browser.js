async (page) => {
  // 在本地构建页运行，拦截全部接口，验证仓库草稿与提交内容。
  const document = {
    providers: { demo: { kind: "gitlab", token_env: "DEMO_TOKEN" } },
    agents: { reviewer: { prompt: "{{ COMMON }} {{ BASE }}" }, child: { prompt: "{{ CHILD }}" },
      ...Object.fromEntries(Array.from({ length: 12 }, (_, i) => ["extra-" + i, {}])),
      "dependency-and-incremental-document-update-runner-for-long-repository-names": {} },
    repositories: [{ id: "example", provider: "demo", project: "demo/example", workspace: "./example",
      environment: { BASE: "default" } }],
    rules: [], scheduled_rules: [],
  };
  const replies = {
    "/api/config": { document, revision: "original" },
    "/api/options": { events: [] },
    "/api/status": { stats: { runs: {}, events: {}, change_requests: {} } },
    "/api/events": { items: [], total: 0, page: 1, page_size: 10, total_pages: 1 },
    "/api/codex/runtime-options": { models: [], inherited_model: {}, inherited_settings: {} },
    "/api/prompts/agent-variables": { names: { reviewer: ["COMMON", "BASE"], child: ["CHILD"] },
      errors: {}, reserved: ["RUN_ID"] },
  };
  replies["/api/change-requests"] = replies["/api/events"];
  await page.route("**/api/**", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/config/repositories/example" && request.method() === "PUT") {
      document.repositories[0] = request.postDataJSON().repository;
      return route.fulfill({ json: { document, revision: "updated" } });
    }
    if (request.method() !== "GET") return route.abort();
    if (path.endsWith("/workspace/warmup")) return route.fulfill({ json: { status: "unconfigured", logs: [] } });
    return route.fulfill({ json: replies[path] ?? [] });
  });
  page.setDefaultTimeout(4000);
  await page.reload();
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const button = (at, name) => at.getByRole("button", { name, exact: true });
  const top = page.locator(".topbar");
  const shared = page.locator(".repository-environment section").first();
  const group = page.locator(".repository-agent-environments");
  const field = shared.getByRole("combobox", { name: "新变量名" });
  const value = (at, name) => at.getByLabel(name + " 的变量值", { exact: true });
  const add = () => button(shared, "+ 添加变量").click();
  // 检查实际渲染尺寸，避免字号或字体基线使同一行的控件和箭头错位。
  const checkRow = async at => {
    const aligned = await value(at, "COMMON").evaluate(input => {
      const row = input.closest(".env-row");
      const controls = [row.querySelector(".env-name-cell input"), row.querySelector(".select-combobox-trigger"), input];
      const arrows = row.querySelectorAll(".environment-name-toggle svg, .select-combobox-chevron svg");
      const center = element => {
        const rect = element.getBoundingClientRect();
        return rect.top + rect.height / 2;
      };
      return input.offsetHeight > 0 && controls.every(control => control.offsetHeight === input.offsetHeight)
        && arrows.length === 2 && [...arrows].every((arrow, i) => Math.abs(center(arrow) - center(controls[i])) < 1);
    });
    check(aligned, "变量名、来源和变量值应等高，两个下拉箭头应居中");
  };
  await page.locator(".sidebar nav button").filter({ hasText: "仓库" }).click();
  // 窄屏时整行的中心可能落在启用开关上，直接点击详情按钮。
  await button(page, "查看仓库 example").click();
  await button(top, "编辑仓库").click();
  // 独立 Skill 使用相同的搜索器，选择后沿用默认禁止策略。
  const skills = page.locator(".skill-overrides");
  await button(skills, "+ 添加 Agent").click();
  const skillPicker = skills.getByRole("combobox", { name: "选择独立配置的 Agent" });
  await skillPicker.fill("REVIEW");
  await skills.getByRole("option", { name: "reviewer" }).click();
  await button(skills, "+ 添加 Agent").click();
  check(!await skills.getByRole("option", { name: "reviewer" }).count(), "已配置 Skill 的 Agent 不应重复出现");
  await button(skills, "取消").click();
  await add();
  const common = shared.getByRole("option", { name: "COMMON" });
  await common.waitFor();
  // 透明按钮仍可独立收起和展开候选，并保留输入焦点。
  const toggle = shared.locator(".env-add-row .environment-name-toggle");
  check(await toggle.evaluate(el => {
    const style = getComputedStyle(el);
    return style.borderLeftWidth === "0px" && style.backgroundColor === "rgba(0, 0, 0, 0)";
  }), "变量名箭头不应带独立背景或分隔线");
  await toggle.click();
  check(!(await common.count()) && await field.evaluate(el => el.matches(":focus")), "收起后应保留输入焦点");
  await toggle.click();
  await common.waitFor();
  check(!(await shared.getByRole("option", { name: "BASE" }).count()), "已配置的公共变量应排除");
  await field.fill("comm");
  await field.press("ArrowDown");
  await field.press("Enter");
  check(await value(shared, "COMMON").evaluate(el => el.matches(":focus")), "下拉选中后应聚焦值输入框");
  await checkRow(shared);
  await value(shared, "COMMON").fill("public");
  await add();
  check(!(await common.count()), "已选名称应即时隐藏");
  await field.fill("CANCELLED");
  await button(shared, "取消添加").click();
  await button(shared, "删除 COMMON").click();
  await add();
  await common.click();
  await value(shared, "COMMON").fill("public");
  await add();
  await field.fill("CUSTOM");
  await field.press("Enter");
  await value(shared, "CUSTOM").fill("manual");

  // 只填写一个独立项，其他提示行保持继承。
  await button(group, "+ 添加 Agent").click();
  const picker = group.getByRole("combobox", { name: "选择独立环境变量的 Agent" });
  const list = group.getByRole("listbox", { name: "可选 Agent" });
  check(await picker.evaluate(el => el.matches(":focus")), "添加时应自动聚焦搜索框");
  await picker.press("ArrowUp");
  check(await list.evaluate(el => el.scrollTop > 0 && el.scrollWidth <= el.clientWidth),
    "向上循环到长名称时应在列表内滚动，且不能横向溢出");
  await picker.fill("missing-name");
  await group.getByText("没有匹配的 Agent").waitFor();
  await picker.press("Enter");
  check(await picker.isVisible(), "无匹配时不能创建 Agent");
  await picker.fill("ReViEw");
  await picker.press("ArrowDown");
  await picker.press("Enter");
  await button(group, "+ 添加 Agent").click();
  check(!await list.getByRole("option", { name: "reviewer" }).count(), "已配置变量的 Agent 不应重复出现");
  await button(group, "取消").click();
  check(!(await value(group, "CHILD").count()), "不能混入其他 Agent 的模板变量");
  await value(group, "COMMON").fill("local");
  await checkRow(group);
  await button(top, "保存仓库").click();
  await button(top, "编辑仓库").waitFor();
  const repo = document.repositories[0];
  check(repo.agent_skills.reviewer === null, "独立 Skill 的默认策略错误");
  check(repo.environment.COMMON.value === "public" && repo.environment.CUSTOM.value === "manual", "公共配置丢失");
  check(!repo.environment.CANCELLED && !repo.environment.NEW_VARIABLE, "临时行不应提交");
  const overrides = repo.agent_environment.reviewer;
  check(overrides.COMMON.value === "local" && !Object.hasOwn(overrides, "BASE"), "独立配置或空行处理错误");
  await button(top, "编辑仓库").click();
  await button(group, "删除 COMMON").click();
  check(await value(group, "COMMON").getAttribute("placeholder") === "留空沿用已有配置", "删除后应恢复继承");
}
