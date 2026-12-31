# 首次配置指南

本文按管理界面的实际顺序，说明第一次启动 Teamwork Review Agents 后如何完成最小可用配置。完成后，服务应能扫描 GitHub PR 或 GitLab MR，并在启用规则后启动对应 Agent。

> 截图来自一个已经运行的示例实例，仓库名称、规则状态、版本号和统计数字仅用于说明界面位置，请不要照抄。新安装的内置触发规则默认关闭，应先验证扫描，再按需启用。

## 推荐：一键配置

服务启动后，进入“运行概览”或“仓库”，点击“一键配置”。没有仓库时会显示首次使用提示。

1. **选择平台**：GitHub、GitLab，或自定义 GitHub Enterprise / 自建 GitLab 的 API 地址。自定义并不代表支持任意代码托管平台。
2. **仓库与凭证**：填写 HTTPS 或 SSH 地址、Token（可用小眼睛查看），也可引用服务进程的宿主机环境变量。工作目录和 ID 自动生成。已有项目应明确选择“更新”，不会重复创建或迁移原目录。
3. **选择规则**：从当前所有事件规则、定时规则中勾选此仓库需要的规则。以后添加的规则会自动出现，不限定为两个内置规则；名称、触发时机、关联 Agent 和原有范围都会展示。
4. **配置 Skill**。新仓库默认禁止所有 Skill。点击“＋ 添加 Skill”可在线新建、从电脑导入完整文件夹或引用包含 `SKILL.md` 的服务端目录。添加后可在仓库策略中选择，也可以只为某个 Agent 或子 Agent 添加独立配置。新建或导入的文件会立即保留在服务端，取消向导后可在 SKILL 页的“已导入但未配置”中找回。点击“完成配置”才会注册待注册列表中的 Skill，所有选用“全部”的策略都会包含它们。
5. **配置环境变量（可选）**。在仓库公共环境变量中输入或搜索变量名，例如 `REVIEW_SKILLS`。点击“+ 添加 Agent”可单独配置所选规则的 Agent 和子 Agent。Prompt 提示行留空时沿用原配置。平台凭证在第 2 步修改。无需更改时直接点“下一步”。
6. **本地 CI 门禁（可选）**。新仓库默认关闭，已有仓库会显示已保存的设置。启用后可设置状态名称、超时、日志上限、依赖缓存、失败评论和诊断 Agent。按执行顺序添加命令，参数每行一个。请将默认的 `bash ci/preflight.sh` 换成仓库实际支持的命令。如果没有匹配的事件规则，可点“返回选择规则”调整第 3 步的选择，或保存后在“触发规则”页设置“执行仓库 CI”。定时规则不会触发门禁。点击“检查配置”进入最后一步。
7. **检查与完成**。核对仓库、凭据变量、公共和各 Agent 的变量名、CI 门禁摘要及最终规则范围。可执行只读连接检查，检查时不会运行 CI 命令。最后点击“完成配置”一次保存所有配置，按所选规则正常调度，不额外立即执行 Agent。模型始终沿用 Agent 配置，未指定时继承全局默认。

规则仓库选择为空表示“全部（包括未来新仓库）”。原来是全部且本次勾选，保持全部；本次不勾选，则改成旧仓库白名单，暂时停用的旧仓库也保留原适用关系。已有白名单只加入或移除当前仓库。原关闭规则本次勾选时只为当前仓库启用；没有任何适用仓库时关闭规则，不能用空名单表示“没有”。

连接检查只验证平台仓库读取与 `git ls-remote`，不验证推送/合并权限，也不启动模型。SSH 地址需要服务账号已有的 SSH 密钥和可信主机记录；不支持通过明文 HTTP 传 Token。固定 Token 会写入本地 `config.yaml`，请保护该文件；API 展示与配置历史脱敏。避免明文落盘可选择宿主机变量引用。新填凭据自动配置 Secret 开、Prompt 关、进程开，不覆盖其他仓库凭据。

向导途中取消不保存。若其他管理员已修改配置，保存会拒绝覆盖并提示重新打开向导。要逐项配置或调整高级选项，继续阅读下方原有配置流程。

## 1. 准备本机登录和 Token

启动 Teamwork 服务的系统用户必须具备以下登录态：

- 已安装 Codex CLI；使用默认内置 Provider 时还需要完成 Codex 登录。
- 建议为 GitHub 仓库准备已登录的 `gh`、为 GitLab 仓库准备已登录的 `glab`，作为仓库 Token 被关闭或失效时的后备登录态。
- 扫描器使用的 `GITHUB_TOKEN` 或 `GITLAB_TOKEN` 已存在于启动服务的宿主机环境中。

Provider Token 始终按 Secret 脱敏，默认供后台扫描器、Agent 命令和仓库 CI 使用，但不会进入 Prompt。`gh` / `glab` 仍是本机程序，运行时会优先使用当前仓库 Token；管理员关闭“进程”后才使用本机保存的 CLI 登录态。具体登录与验证命令见[配置 `gh` / `glab`](platform-cli-auth.md)。

首次启动前，从示例生成本地配置。

Linux、macOS 或 WSL2：

```bash
python -m pip install -e .
cp config_example.yaml config.yaml
teamwork-review-agents validate
teamwork-review-agents start
```

Windows PowerShell：

```powershell
python -m pip install -e .
Copy-Item config_example.yaml config.yaml
teamwork-review-agents validate
teamwork-review-agents start
```

原生 Windows 可以直接使用 `run`、`start`、`stop`、`restart` 和 `scan-once`。`codex`、`gh`、`glab` 的登录与状态检查命令也可以直接在 PowerShell 中执行；必须使用启动 Teamwork 服务的同一系统用户完成登录。

`config.yaml` 已被 Git 忽略，不要把真实 Token 或部署环境配置提交到仓库。

## 2. 配置平台连接和仓库

打开 [http://127.0.0.1:8080](http://127.0.0.1:8080)，进入“仓库”。平台连接在各自卡片内独立编辑和保存，仓库则在列表或详情页独立管理。

![仓库页中的平台连接与仓库入口](assets/first-time-setup/01-repositories.png)

先添加 GitHub / GitLab 连接：

1. 为连接填写一个唯一名称。
2. 选择 GitHub 或 GitLab。
3. 公有 GitHub 使用 `https://api.github.com`；自建 GitHub Enterprise 或 GitLab 使用实际 API 地址。
4. Provider Token 变量名填写 `GITHUB_TOKEN`、`GITLAB_TOKEN` 或部署环境约定的其他名称。

然后添加仓库：

1. 仓库 ID 用于管理界面、事件、规则和 Agent 输入，必须唯一。
2. 选择刚才创建的平台连接。
3. 填写平台项目路径、SSH 地址或 HTTPS Git 地址。
4. 填写本地基础仓库目录。新建仓库默认启用，也可在仓库列表中直接切换启停状态。目录不存在时，服务会在需要时自动克隆。

平台连接负责扫描 API；仓库配置负责远端项目定位和本地 Git 基础目录，两者不能互相替代。Agent 不会直接在基础仓库中运行；可写 Agent 创建独立临时 clone，只读 Agent 创建轻量 linked worktree。

## 3. 配置全局设置并引用宿主机 Provider Token

进入“全局配置与环境”，先确认全局默认模型。初始值使用不可删除的内置 Codex CLI；所有没有显式指定模型的 Agent 都会继承这里的 Provider 与模型。

需要短期换模型时，在“全局默认模型”右上角点“设置临时全局模型”。可直接选择已有备用项，或选择 Provider 并输入模型名。按小时、天数或本地截止时间设置有效期，然后点“保存并生效”。临时设置独立保存，正在编辑其他选项时请先保存或取消。生效期间可修改、延长或立即结束。按天设置时一天为 24 小时，延长从原截止时间开始计算。

例如原全局链是 A → B → C，临时选用 C 后，继承全局设置且没有单独回退项的 Agent 使用 C → A → B。到期后新运行恢复 A → B → C，已启动的运行继续使用原计划。显式指定模型的 Agent 仍先尝试自己的主模型和回退项。详见[临时全局模型](design-temporary-global-model.md)。

然后为平台连接使用的 Token 变量添加同名配置。推荐选择“宿主机环境”，避免把 Token 明文写入 `config.yaml`。

![全局配置与环境中的 Provider Token 引用](assets/first-time-setup/02-global-environment.png)

以 GitHub 为例：

- 变量名：`GITHUB_TOKEN`
- 来源：宿主机环境
- 宿主机变量名：`GITHUB_TOKEN`
- Secret：开启
- Prompt：关闭
- 进程：开启

Provider 凭据会被系统强制视为 Secret，默认不进入 Prompt，但会传给 Agent、工具命令和仓库 CI。如果是在服务启动后才设置宿主机环境变量，需要由你手动重启服务，让新进程继承该变量。

在 Windows 中，`$env:GITHUB_TOKEN` 或 `$env:GITLAB_TOKEN` 只属于当前 PowerShell 会话及其后代进程。使用这种方式时，必须从同一个 PowerShell 会话启动 Teamwork；如果改为用户级环境变量或由 Windows 服务管理器、任务计划程序注入，也只有之后创建的服务进程能够读取。不要在文档、截图或 Git 仓库中填写真实 Token。

## 4. 检查或新增模型 Provider

进入“Provider”。系统内置的 Codex CLI Provider 可以停用，但不能删除；页面同时显示实际 CLI 路径、版本、`CODEX_HOME`、默认模型、MCP 和高级 Codex 配置。

如果需要使用其他模型服务，可以新增 API Provider：

1. 选择与上游一致的 OpenAI Responses、OpenAI Chat Completions、Anthropic Messages 或 Gemini GenerateContent 协议。
2. 配置 Base URL、默认模型、超时和可选并发上限。
3. 保存 Provider 后单独填写 API Key；列表默认只显示掩码，小眼睛仅在当前详情临时查看明文。
4. 可手工维护模型 ID，也可使用已保存的 Key 检测并刷新模型目录。
5. 执行连接测试，确认模型能够返回最小文本响应。

API Key 与 YAML 配置历史分开保存，不会进入 Prompt、Agent 工具环境、运行快照或日志。停用 Provider 会保留引用并阻止新运行；删除 API Provider 会让引用它的 Agent 改为继承全局默认，如果全局默认也引用它，则全局默认先回退到 Codex CLI。

## 5. 检查 Agent

进入“Agent”。项目内置审核和文档更新 Agent，可以点击任意一行查看完整配置，并在详情页独立编辑和保存。

![Agent 列表及主要权限摘要](assets/first-time-setup/03-agents.png)

首次配置至少检查：

- Prompt 文件路径或内联 Prompt 是否存在。
- 模型 Provider 与模型是否正确；选择“继承全局默认”或“CLI / Provider 默认模型”时，括号内应显示当前解析到的具体值或无法解析的原因。
- 本地文件权限是否符合任务需要。
- 需要调用 `gh`、`glab` 或其他联网命令时，是否开启“允许命令联网”。
- 如配置域名白名单，是否包含任务需要访问的域名。
- Skill 和允许调用的 sub-agent 是否符合最小权限原则。
- 总超时和无进展超时是否适合任务时长。

命令联网权限与 Codex 的联网搜索是两项独立配置。Provider Token 默认进入 Agent 进程，`gh` / `glab` 会优先使用当前仓库解析出的 Token；管理员可以关闭“进程”，使 CLI 回退到本机钥匙串或各自配置目录中的登录态。

Codex CLI 的命令、账号环境与驱动专属参数在“Provider”页配置；后台并发、Git 超时、无进展超时和外层沙盒在“全局配置与环境”页配置。

首次配置还应确认：

- 实际 Codex CLI 路径和版本符合预期。
- 如配置独立 `CODEX_HOME`，该目录已经单独完成 Codex 登录。
- “全局配置与环境”中的默认无进展超时不会误杀正常的长任务。
- 后台默认隔离用户 MCP；确实需要的 MCP 已显式加入白名单。

如果页面提示 CLI 版本与模型缓存客户端不一致，应先统一 Codex 版本或改用独立 `CODEX_HOME`，再执行真实 Agent 任务。

## 6. 配置并启用触发规则

进入“触发规则”，点击一行查看详情。规则把一个或多个语义事件映射到一个或多个 Agent，也可以限制仓库和附加条件。

![触发规则列表及事件、Agent 和仓库摘要](assets/first-time-setup/04-trigger-rules.png)

重点检查：

- 触发事件是否符合预期，例如 `change_request.opened`、`change_request.reopened` 或 `change_request.merged`。
- 触发 Agent 是否正确。
- 仓库留空表示匹配全部已启用仓库；限制仓库时只会匹配选中的仓库。
- 是否需要按 MR / PR、源分支或目标分支单轮或跨轮去重，是否启用仓库 Preflight CI 或 sub-agent 继承当前工作区。

截图展示的是已经启用规则的运行实例。新安装应先保持内置规则关闭，完成一次只读扫描并确认事件正确后，再逐条启用需要的规则。

## 7. 保存并执行首次扫描

保存配置后返回“运行概览”，点击“立即扫描”。

![运行概览中的服务状态、扫描快照和变化事件](assets/first-time-setup/05-overview.png)

确认以下结果：

1. 顶部显示“服务运行正常”。
2. “已扫描 MR / PR”出现目标仓库的最新快照。
3. “最近变化事件”出现本轮检测到的语义事件。
4. 启用规则后，“Agent 运行”与“运行与日志”出现对应任务和最终状态。

如果扫描正常但 Agent 无法操作平台，优先使用启动服务的同一系统用户执行 `gh auth status` 或 `glab auth status`。如果仓库未出现，检查平台连接、Provider Token、项目路径和仓库启用状态。

## 完成检查

- `teamwork-review-agents validate` 通过。
- Codex、`gh` / `glab` 使用启动服务的同一系统用户登录。
- Provider Token 来自宿主机环境，未进入 Prompt，但默认进入 Codex、工具命令和仓库 CI 进程。
- 仓库基础目录已就绪，扫描结果中能看到目标 PR / MR。
- 事件符合预期后才启用触发规则。
- 能在“运行与日志”查看 Agent 的消息、最终结果和运行详情。
