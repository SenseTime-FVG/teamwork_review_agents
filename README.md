# Teamwork Review Agents

> Vibe coding 负责快速产出代码；本项目负责让代码可靠进入主分支。

PR / MR 越来越快、越来越多，但审核、CI、合并门禁、依赖维护和文档同步仍靠人工。结果是审核缺少上下文、旧结论误用于新提交、合并后文档过期，周期性维护任务也难以稳定执行。

Teamwork Review Agents 是一个自托管的 GitHub / GitLab Agent 编排服务。它既能持续扫描 PR / MR 并把变化转换为可审计事件，也能按固定间隔或 Cron 直接在仓库默认分支上运行 Agent；模型可以来自内置 Codex CLI，也可以来自多个外部 API Provider。

## 方案

- 固定 PR / MR 的源、目标 SHA，结合完整 diff、设计、历史变更和 CI 审核。
- 每次根 Agent 使用独立 Git 工作区：可写 Agent 使用自带 `.git` 的本地 clone，只读 Agent 使用轻量 worktree，避免并发任务互相污染。
- 支持 MR / PR 事件规则、扫描周期多维去重，以及固定间隔 / Cron 定时规则。
- 支持全局和 Agent 级模型回退链，运行时固化实际 Provider、模型、推理参数与回退轨迹。
- 合并后可以编排依赖升级和增量文档更新，只处理真正受影响的内容。
- 快照、事件、Preflight、Agent 运行和日志统一写入 SQLite，并在管理界面分层追溯。

两条触发主链路：

- `扫描 PR / MR → 语义事件 → 规则匹配 → 可选 Preflight → 模型 Agent → 审计与日志`
- `固定间隔 / Cron → 仓库默认分支最新提交 → 模型 Agent → 审计与日志`

![Teamwork Review Agents 的当前架构与 Agent 流程](docs/assets/teamwork-review-agents-architecture.png)

| 能力 | 当前行为 |
| --- | --- |
| 平台接入 | 统一扫描 GitHub PR 与 GitLab MR，保留快照、Timeline 参考和变化事件 |
| 模型执行 | 内置且不可删除的 Codex CLI，以及 OpenAI Responses、Chat Completions、Anthropic Messages、Gemini GenerateContent API Provider |
| 模型容错 | Agent 回退链优先，再进入全局默认模型与全局回退链；仅 Provider 不可用类故障触发 |
| 规则调度 | MR / PR 事件规则、按 MR / PR/源分支/目标分支去重，以及固定间隔或五段 Cron 定时规则 |
| 运行隔离 | 独立 clone / worktree、跨平台外层沙盒、临时 HOME、命令联网和写操作声明分离 |
| 自动门禁 | GitHub PR 可在 Agent 前执行仓库自定义 Preflight，缓存依赖并回写 Commit Status |
| Agent 协作 | 白名单 sub-agent、可选工作区继承、受管 Skill、托管评论与模型签名 |
| 可观测性 | 服务端分页、组合筛选、多字段排序、实时日志、运行取消，以及 MR / PR → 事件 → CI / Agent 的分层详情 |

| Agent | 职责 | 触发时机 |
| --- | --- | --- |
| `general-reviewer` | 审核代码和门禁、发布结论；可按配置自动合并 | PR / MR `opened`、`reopened`、源/目标分支提交变化 |
| `dependency&incremental-doc-update-runner` | 编排依赖更新与增量文档更新；依赖业务失败在完整恢复基线后仍继续文档阶段，统一创建、门禁、合并和清理 | GitHub PR / GitLab MR `merged` |
| `dependency-reviewer` | 扫描并升级全仓依赖，提交并推送依赖变更 | 组合 Runner 通过 MCP 委托，也可由规则直接运行 |
| `incremental-doc-updater` | 增量更新受影响文档 | Runner 通过 MCP 委托，也可由规则直接运行 |

内置规则默认关闭。先验证扫描，再按需启用。

## 快速开始

运行端支持 Linux、macOS、原生 Windows 和 WSL2，需要 Python 3.11+、Git、Codex CLI，以及 GitHub / GitLab Token。默认内置 Provider 使用 Codex CLI，选择它时还需要完成 Codex 登录；使用 API Provider 时需要在管理页单独配置对应 API Key。

> [!IMPORTANT]
> 使用 GitHub 仓库前，必须为启动 Teamwork 服务的同一系统用户安装并登录 `gh`；使用 GitLab 仓库前，必须以相同方式配置 `glab`。否则 Agent 无法通过平台 CLI 读取或执行评论、审批、标签、合并等操作。具体命令见[配置 `gh` / `glab`](docs/platform-cli-auth.md)。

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

原生 Windows 支持 `run`、`start`、`stop`、`restart`、`scan-once` 等 CLI 命令。需要长期托管时，可以让 Windows 服务管理器或任务计划程序执行前台命令 `teamwork-review-agents run -c C:\path\to\config.yaml`；需要 Bash 工具链的仓库 CI 脚本可以继续使用 Git Bash 或 WSL2。

`start` / `restart` 在所有平台（含 WSL）默认最多等待 30 秒确认新服务就绪，通过后立即返回。启动较慢时可使用 `teamwork-review-agents start --startup-timeout 60` 或 `teamwork-review-agents restart --startup-timeout 60`。健康检查直接连接本机服务，不经过环境代理；超时信息会说明最后未通过的是 PID 文件、进程身份还是健康接口检查，详见[启停与排障](docs/operations.md)。

启动成功后会输出监听地址、访问 URL 和管理员认证提示。监听 `0.0.0.0` 时，同时显示本机 `127.0.0.1` 和已启用网卡的 IPv4 候选地址（含实际端口）；多个网卡分别标注名称。前台 `run` / `serve` 就绪后也会输出。候选可能包含 VPN、容器或 WSL 网卡，不保证局域网其他设备一定能连接；仍需满足防火墙和路由条件。此提示不会放宽管理员 Token 认证，也不会打印 Token 值。

后台服务按自身的 PATH 查找 `runtime.codex_binary`。Windows 使用默认 `codex` 且 PATH 中没有该命令时，会自动查找当前服务账号 `%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe`，按文件更新时间优先探测并选择可用安装；也可以配置明确的可执行文件路径。显式路径错误不会改用其他安装。需要 Codex 的任务会在创建工作区前检查程序与所需沙盒能力，并在运行日志记录配置命令、实际路径和发现来源。找不到程序、固定版本不匹配或确定缺少必需沙盒能力时会停止自动重试，修正后可手动重新触发；暂时性的探测超时仍按重试配置处理。

打开 [http://127.0.0.1:8080](http://127.0.0.1:8080)，推荐先在“运行概览”或“仓库”页点击 **一键配置**，依次选择平台 → 填写仓库和 Token → 选择规则 → 配置 Skill（可跳过）→ 配置环境变量（可跳过）→ 本地 CI 门禁（可跳过）→ 检查并完成。第 5 步可配置仓库公共变量，也可为所选规则的 Agent 和子 Agent 单独设置变量。第 6 步可设置本地 CI 命令、超时、缓存及失败处理。只有第 3 步所选事件规则中开启了「执行仓库 CI」的规则才使用门禁。向导沿用共享 Agent 的模型配置。

规则原本适用于全部仓库时，勾选保持全部；若不为新仓库启用，就自动改成只包含旧仓库的白名单。原本关闭的规则只为本次选中的仓库启用。新仓库默认禁止所有 Skill。第 4 步可选择已有 Skill，或点击“＋ 添加 Skill”新建、导入文件夹或引用服务端目录，再按仓库或 Agent 分配。完成前可只读检查平台 API 和 Git，完成后按所选规则正常调度，不额外立即执行 Agent。

Token 默认存为仓库级环境变量，Secret 开启、进程开启、Prompt 关闭。直接填写的固定值会保存到本地 `config.yaml`；也可引用宿主机变量以避免明文落盘。SSH 仍需服务账号的 SSH 密钥，Token 不替代 SSH 认证。详细步骤见[首次配置指南](docs/first-time-setup.md#推荐一键配置)。

需要逐项配置时，使用原有配置页面：

> 第一次使用建议直接按[首次配置图文指南](docs/first-time-setup.md)操作；下面只保留最短配置路径。

1. 添加 GitHub / GitLab 连接，填写 API 地址和 Token 变量名。
2. 添加目标仓库，填写远端地址和本地基础仓库目录并启用；目录不存在时会自动克隆。新仓库的 Skill 策略默认“禁止所有”，也可选“全部”或“仅允许所选”。GitHub、GitLab 仓库均可按需启用“本地 CI 门禁”，配置要顺序执行的程序、参数和超时。
3. 在“全局配置与环境”中引用宿主机的 `GITHUB_TOKEN` 或 `GITLAB_TOKEN`，并确认全局默认模型。
4. 在“Provider”页检查不可删除的内置 Codex CLI；新增 API Provider 时填写 Base URL 和 API Key，点击“检测模型”后选择默认模型，也可以跳过检测手工维护模型目录。
5. 如需项目专属能力，在“SKILL”页直接新建 `SKILL.md`、导入完整 Skill 文件夹或配置服务端已有目录，再配置仓库与 Agent 允许使用的范围，或在仓库详情单独为某个 Agent 分配。`description` 会供 Codex 发现和匹配，Markdown 正文会在 Skill 被使用时作为完整指令读取。
6. 检查 Agent 的模型继承、权限和 Prompt，保存后执行“立即扫描”。
7. 确认仓库、事件和日志正常，再启用 MR / PR 事件规则或新建定时规则；需要在 Agent 前执行本地 CI 的事件规则，同时选择“执行仓库 CI（如已启用）”。

平台连接与仓库配置：

![仓库页中的平台连接与仓库入口](docs/assets/first-time-setup/01-repositories.png)

Agent 权限与能力摘要：

![Agent 列表及主要权限摘要](docs/assets/first-time-setup/03-agents.png)

首次扫描结果检查：

![运行概览中的服务状态、扫描快照和变化事件](docs/assets/first-time-setup/05-overview.png)

Provider Token 按“仓库环境变量 → 全局环境变量 → 服务进程宿主机环境变量”解析。不同仓库即使绑定同一个 Provider，也可以在仓库环境中用相同的 `token_env` 名称引用各自独立的宿主机 Token；仓库未配置时继续使用全局或宿主机默认值。Provider Token 始终按 Secret 脱敏，默认供扫描、Commit Status、托管评论以及 Agent、工具命令和仓库 CI 使用，但不进入 Prompt。基础仓库的原生 Git clone/fetch 会自动使用当前 Provider Token，不受环境变量“进程”选项影响；HTTPS Git 通过本轮临时 askpass 凭证认证，SSH 继续使用 SSH Agent。`gh` / `glab` 仍使用本机安装的 CLI，认证会优先采用当前仓库解析出的 Token；管理员可以单独关闭“进入进程”，关闭后 CLI 才回退到本机登录态。已有配置中明确关闭该开关的选择保持不变。

GitLab 仓库会自动从 Provider 的 API 地址补齐进程变量 `GITLAB_HOST`（主机及端口），避免临时 HOME 中的 `glab api` 因缺少主机配置而访问 `gitlab.com`。已有显式环境配置优先，不修改 Token 暴露开关或本机登录态；说明与验收见 [平台 CLI 认证](docs/platform-cli-auth.md#gitlabglab)。

本地 CI 支持 GitHub 与 GitLab。仓库未启用或未配置 CI 时，即使规则选择执行 CI，也会跳过门禁并直接启动 Agent，不会报错；完整配置和执行语义见[GitHub / GitLab 本地 CI 门禁](#github--gitlab-本地-ci-门禁)。

### 后端自动更新

「全局配置与环境 → 后台与扫描设置 → 后端自动更新」默认开启，对应 `web.backend_auto_update`。首次从不支持此功能的版本升级，需在空闲时重启一次。之后在服务所在的 Git 仓库提交或拉取后端代码，即可触发自动更新。

后台每 5 秒比较一次本地 Git 提交中的后端 Python 源码。保存文件、暂存或长时间停笔都不会触发重启。检测到新版且服务包内没有未提交的 Python 改动时，才用独立解释器校验。通过后暂停扫描和新任务分发，等待正在准备或执行的 Agent、子任务及 CI 正常结束。排队任务交给新版本接续，保留运行 ID 和重试次数。切换时管理页会短暂断开，随后自动重连。左下角显示等待数量或检查失败提示。失败时旧服务继续运行。

只有前端、文档、测试或配置变化时，后端不会重启。服务不会自动拉取远端代码或安装依赖。非 Git 安装需手动重启。详见[运维说明](docs/operations.md#后端自动更新)。

### 浏览器自动更新

管理页每 3 秒通过运行状态检查已保存的配置版本，切回标签页时也会检查。其他浏览器保存配置后，只读页面会自动同步。编辑时保留当前草稿，退出编辑后再同步。点击「加载最新配置」需要先确认放弃未保存的修改。

新版界面就绪时，浏览器会自动重新加载并恢复当前菜单、配置详情和滚动位置。编辑、保存或一键配置期间暂缓更新。首次从旧版升级需要手动刷新一次。部署相同的前端产物或单独重启后台不会触发页面重载。

调用 `PUT /api/config` 保存完整配置时，请同时提交 `GET /api/config` 返回的 `revision` 和编辑后的 `document`。版本过期会返回 HTTP 409，需读取最新配置并核对改动后再提交。`POST /api/config/validate` 仍可只传 `document`。

### 仓库名称、ID 与目录

在“仓库 → 仓库详情 → 编辑仓库”中分别配置：

- **仓库名称**（`display_name`）：用于列表、选择器和运行详情展示。留空显示 ID；修改名称不改变 ID、规则或本地目录。
- **仓库 ID**（`id`）：内部唯一标识。修改后同步迁移规则引用、PR / MR 快照、事件和运行等历史关联，以及按 ID 管理的运行工作区与缓存。未另选目录时，基础仓库迁往原目录同级的新 ID 目录。
- **基础 Git 仓库目录**（`workspace`）：即使 ID 不变，修改此目录并保存也会搬移已有仓库，修复关联 worktree 的 Git 路径；同时改 ID 和目录时，以界面显示的最终目录为准。

涉及 ID 或目录变化时，按钮显示“保存并迁移”，并预览新旧路径。请在该仓库的扫描、CI、Agent 和工作区操作结束后保存。迁移期间，其他仓库的扫描、事件和运行可以继续。全局存储清理、并发配置写入及归属不明的资源占用仍会阻止迁移。目标目录已存在或与其他仓库目录重叠时拒绝覆盖。成功后**不保留旧目录或软链接**，已有提交、暂存区和未提交文件继续保留；原始运行日志与历史 Prompt 不改写。

同盘通过目录重命名迁移，跨盘会临时复制后清理来源，需要额外磁盘空间。迁移异常会恢复旧配置与目录；若进程中断或恢复/清理失败，重启服务会先根据持久记录恢复或完成清理，再启动任务。不要手动删除迁移恢复记录。含绝对路径的依赖准备快照会失效并在后续准备时重建。

需要自动搬迁和保留历史时，请使用上述单仓库编辑入口；直接手改 YAML 不会执行目录迁移。自动迁移支持独立 Git 基础仓库及尚未初始化的空目录，不接管非空普通目录、外部 Git worktree 或关联了项目管理范围之外 worktree 的仓库。ID / 目录与平台连接、远端项目的变更应分开保存。

### 切换 Git 远端及跨 GitLab 实例迁移

在「仓库 → 仓库详情」中同时选择目标平台连接、填写远端地址或项目路径，核对变更提示后点击「保存并同步远端」。跨实例时须在「仓库公共环境变量」中提供目标实例的 Token，即使两边的变量同名也不能沿用旧值。平台连接正在使用时，先新建目标连接，再逐一切换仓库。变更 ID 或目录请另行保存。

同步期间，变更提示下方每秒更新当前步骤、耗时和最近进展。Git 报告的百分比仅对应接收对象等当前步骤，后续还可能需要归档、保存配置和重新加载。同一标签页刷新后可继续查看进度，不会重复提交。后台只在内存中保留最近一次同步进度，服务重启或记录被替换后请核对仓库配置。

- 本仓库空闲时校验平台项目和 Git 读取权限，其他仓库的审核和 CI 不影响保存。同一项目切换 SSH 和 HTTPS，或仅改变同一 GitHub 实例内的项目名大小写时，只同步远端并保留现有检出、历史和缓存。尚未创建的目录仍在首次初始化时克隆。停用且没有工作区的仓库允许离线保存。
- 切换实例或项目时，后台从目标远端独立克隆并校验新库，沿用原目录名、仓库 ID 和规则。旧运行目录、缓存及业务历史归档到数据库同级的 `repository-archives/<仓库标识摘要>-<迁移编号>/`，分别存放在 `worktrees/`、`cache/` 和 `history.sqlite3`。新项目按首次扫描配置运行。迁移前请为新克隆和可能的跨盘复制预留空间。
- 旧基础仓库连同分支、标签、暂存区及未提交文件在原磁盘整体改名保留。同盘时存放在上述归档目录的 `workspace/`，跨盘时存放在原仓库旁的 `.teamwork-archive-<仓库标识摘要>-<迁移编号>/workspace/`。仓库详情显示最近一次归档的实际路径，备份时请同时保留旧基础仓库和历史目录。
- 多个 origin 地址、独立推送地址、非独立克隆或共享目录需要先核对归属。权限检查、抓取或保存失败会保留旧配置和受管引用。若进程中断，服务启动时根据数据库提交记录恢复。直接编辑 YAML 不会执行上述迁移。

## 目标仓库准备

扫描本身不要求目标仓库新增文件。为提高审核质量并避免文档 Agent 首次全量扫描，建议提交：

```text
your-project/
├── AGENTS.md
└── docs/
    ├── README.md
    ├── design/
    │   └── README.md
    └── changes/
        └── README.md
```

其中 `docs/design/` 和 `docs/changes/` 可选；没有对应文档时不要创建空目录。

### `AGENTS.md`

记录项目常用命令和边界，供维护者和自动化在明确需要时作为仓库资料读取：

```markdown
# Project rules

- 安装：`<实际命令>`
- 测试：`<实际命令>`
- 静态检查：`<实际命令>`
- 主要代码：`<路径>`
- 禁止修改：`<生成目录或受保护路径>`
- 公开接口、配置或行为变化时，同步更新 `docs/`。
```

提交前替换全部占位符。

Teamwork 启动的后台 Codex 会关闭原生项目指令发现，因此源分支和目标分支中的
`AGENTS.md`、`AGENTS.override.md`、其他 Prompt、审核规范以及 PR / MR 模板不会
自动成为可信指令。审核 Agent 仍可按外部 Prompt 的需要读取这些文件，但只能把它们
作为被审核材料；真正可信的流程、权限和门禁来自 Teamwork 配置、内置 Prompt 与显式
分配的 Skill。

### `docs/README.md`

这是文档 Agent 默认使用的索引：

```markdown
# 文档索引

| 文档 | 用途 | 关联模块 | 更新条件 |
| --- | --- | --- | --- |
| `README.md` | 项目入口 | CLI、启动配置 | 命令或首次使用流程变化 |
| `docs/api.md` | API 说明 | `src/api/` | 路由、鉴权或请求响应变化 |
```

若该文件不存在，第一次文档任务会扫描全部非排除文档并自动创建索引，耗时和 Token 消耗更高。

### 设计与变更历史

- `docs/design/`：保存仍有效的架构、ADR 和 Spec。
- `docs/changes/`：保存重要变更、迁移、回滚和兼容性决策。

配置固定目录后，路径必须已存在且可读；否则留空，让审核 Agent 自动发现。

在目标仓库环境中配置：

| 变量 | 示例值 |
| --- | --- |
| `REVIEW_SKILLS` | `security-review, style-review` |
| `REVIEW_DESIGN_DOC_DIR` | `docs/design` |
| `REVIEW_CHANGE_HISTORY_DIR` | `docs/changes` |
| `REVIEW_AUTO_MERGE` | `false` |
| `DEPENDENCY_REVIEWER_AGENT_NAME` | `dependency-reviewer` |
| `INCREMENTAL_DOC_UPDATER_AGENT_NAME` | `incremental-doc-updater` |
| `DOC_UPDATE_REPOSITORY_ROOT` | `/workspace/project` |
| `DOC_UPDATE_INDEX_PATH` | `docs/README.md` |
| `DOC_UPDATE_EXCLUDE_DIRECTORIES` | `vendor,generated` |

以上配置变量只需在对应 Agent 的环境变量中开启“传给 Prompt”；它们会在模型启动前直接渲染到内置 Prompt，不需要模型通过 Bash、`env` 或 `printenv` 再次读取。“传给进程”仅在确实需要让 Agent 启动的命令读取变量时开启。`REVIEW_AUTO_MERGE` 只有去除空白且不区分大小写等于 `true` 时，通用审核 Agent 才会在全部门禁通过后自动合并，缺失或其他值均只审核和评论。

通用审核模板用 `REVIEW_SKILLS` 指定必用的审核 Skill。请先确认当前仓库的 Agent 可以使用该 Skill，再填写其 `SKILL.md` 头部的 `name`。留空表示没有专属审核 Skill，直接使用通用审核标准。勾选 Skill 不会自动填写这个变量。

已有部署升级时，请将组合更新入口使用的 `DEPENDENCY_AUTO_UPDATE_AGENT_NAME` 改名为 `DEPENDENCY_REVIEWER_AGENT_NAME`，将 `INCREMENTAL_DOC_UPDATE_AGENT_NAME` 改名为 `INCREMENTAL_DOC_UPDATER_AGENT_NAME`。请检查配置这些变量的全局、Agent 和仓库环境，保留原值并开启“Prompt”；无需开启“进程”，但若原来有命令依赖它，也应同步检查命令中的变量引用。新入口不再读取旧名称，也不会自动改写已有配置；未迁移时子 Agent 名称会为空，入口将按既有校验规则停止。

Prompt 使用沙盒化 Jinja2 渲染，支持 `{{ VARIABLE }}` 和 `{% if %}` 等标准语法。布尔环境变量可以使用 `{% if REVIEW_AUTO_MERGE | as_bool %}`；已有 `${{ENV_NAME}}` 写法继续兼容，缺失变量仍渲染为空字符串。只有开启“Prompt”的非 Provider 变量才进入模板上下文，变量值不会作为 Jinja 模板再次执行。

打开「Agent」详情页时，「Agent 环境变量」会按 Prompt 中首次引用的顺序列出变量，包括条件判断和过滤器参数。选择文件、导入文件或修改内联模板后，列表自动更新。如果在外部修改了文件，可以切回页面或点击「刷新列表」重新识别。系统运行变量和模板局部变量无需填写。

自动补出的空行不会保存，也不会覆盖全局配置。普通变量默认只勾选「Prompt」。填写固定值或选择宿主机引用后，点击「保存 Agent」即可生效。切换模板会保留已配置的变量。若要恢复同名变量的全局配置，请删除该 Agent 的覆盖项。如果模板仍引用它，变量名会继续显示，值恢复留空。

### Prompt 输出语言

在「全局配置与环境」添加 `LANGUAGE` 可统一设置回复、报告和评论的语言；在对应 Agent 的环境变量中添加下表的专用变量可单独覆盖。变量需开启「Prompt」，不需要开启「进程」。

语言选择顺序是 **Agent 专用变量 → `LANGUAGE` → 中文**。未配置、空字符串或只有空白时继续回退。语言不限于中英文：`中文` / `英文`、`zh` / `en`、`zh-CN` / `en-US`、`Chinese` / `English` 忽略首尾空白和英文大小写后统一显示为「中文」或「英文」；其他非空文本（如 `日语`、`日本語`、`French`）去除首尾空白后原样输出，保留大小写，不报错、不回退其他语言。

| Prompt | Agent 专用变量 |
| --- | --- |
| `general-review.md` | `GENERAL_REVIEWER_LANGUAGE` |
| `依赖review.md` | `DEPENDENCY_REVIEWER_LANGUAGE` |
| `依赖review 入口.md`（本地独立入口） | `DEPENDENCY_REVIEW_RUNNER_LANGUAGE` |
| `增量文档更新.md` | `INCREMENTAL_DOC_UPDATER_LANGUAGE` |
| `增量文档更新入口.md`（本地独立入口） | `INCREMENTAL_DOC_UPDATE_RUNNER_LANGUAGE` |
| `依赖review&增量文档更新 入口.md` | `DEPENDENCY_AND_INCREMENTAL_DOC_UPDATE_RUNNER_LANGUAGE` |

例如全局 `LANGUAGE=英文`，依赖 Agent 设置 `DEPENDENCY_REVIEWER_LANGUAGE=中文`，则依赖 Agent 用中文，其他未单独配置的 Agent 用英文。主 Agent 与子 Agent 各自选择语言，不会把主 Agent 的专用语言当成子 Agent 的默认语言。

模板通过 `{{ AGENT_LANGUAGE | prompt_language(LANGUAGE) }}` 渲染语言，`AGENT_LANGUAGE` 需换成该模板对应的专用变量。每份 Prompt 都有统一的「使用语言」章节；两级变量都为空时章节填入中文。固定状态值、命令及已有文档保留原语言等原有约束不变。两个本地独立入口不随示例配置分发。

语言优先级在同名变量按「全局 → Agent 自身 → 仓库公共 → 仓库内 Agent 独立配置」合并后生效。未开启「Prompt」的值不参与选择。使用宿主机上的 `LANGUAGE` 需要显式配置 `from_system`。

## 首次启用

1. 保持规则关闭，执行一次“立即扫描”。
2. 启用 `general-review`，用新的 PR / MR 验证审核链。
3. 准备好 `docs/README.md` 后，再启用“依赖更新&增量文档更新”。

当前内置组合更新 Runner、依赖更新 Agent、文档更新 Agent 与通用审核 Agent 都支持 GitHub PR 和 GitLab MR。Runner 根据运行上下文中的平台类型选择 `gh` / GitHub API 或 `glab` / GitLab API；不会根据 URL 或 Git remote 猜测平台。

## Agent、权限与 Skill

一个 Agent 配置同时定义 Prompt、模型选择与回退链、超时和并发、环境变量、文件与联网权限、写操作声明、可调用的 sub-agent、可装载 Skill，以及托管评论策略。管理界面按 Agent 列表展示摘要，点击后只编辑和保存当前 Agent，不需要整体覆盖其他配置。

环境变量优先级从高到低为 **仓库内 Agent 独立配置 > 仓库公共 > Agent 自身 > 全局**。同名变量整项覆盖，包括值、来源、Secret 和 Prompt、进程开关。显式空值或宿主机引用缺失不会自动回退。`RUN_ID`、`REPOSITORY_WORKSPACE` 等系统运行变量仍不可覆盖，Provider Token 始终脱敏。后台扫描和平台 API 的 Token 单独按“仓库公共 > 全局 > 宿主机”解析。

在仓库详情的「仓库公共环境变量」中，可以直接输入变量名或从下拉列表搜索。候选来自当前平台、全局配置、可选 Agent 的配置与 Prompt，以及当前仓库的独立变量。列表只显示名称，排除已配置的公共变量和系统运行变量。

要为单个 Agent 配置例外，在「Agent 独立环境变量」中点击「添加 Agent」。自动列出的 Prompt 变量留空时沿用已有配置，删除已保存的覆盖项也会恢复继承。独立配置保存在仓库的 `agent_environment` 下，按 Agent 名分组。子 Agent 使用自己的配置，仓库公共 CI 不读取这些独立项。

通过管理界面“添加 Agent”创建的新草稿默认使用“工作区可写”、允许命令联网，并勾选“MR / PR 写操作”和“本地仓库写操作”，适合直接创建能修改代码、提交、推送和写回平台的 Agent。这个默认只作用于前端新建草稿；直接编写 YAML 时，未填写的后端默认值仍是 `read-only`、关闭命令联网且不声明写操作，已有 Agent 也不会被自动提权。

| 配置 | 控制范围 |
| --- | --- |
| `sandbox` | `read-only`、`workspace-write` 或显式高风险的 `danger-full-access` 本地文件权限 |
| `network_access` / `network_domains` | 命令是否联网，以及可选的精确域名或通配域名白名单 |
| `write_scopes: [workspace]` | 声明代码、提交和推送写操作，并为相关工作区申请串行锁 |
| `write_scopes: [change_request]` | 声明评论、标签、审批或合并等平台写操作，并为对应 PR / MR 申请串行锁 |
| `allowed_sub_agents` | 限定 `invoke_agent` 可以调用的 Agent 名称；sub-agent 仍使用自己的模型、权限和 Skill |
| Agent `skills` | 当前 Agent 的全局 Skill 策略，子 Agent 独立计算 |
| 仓库 `allowed_skills` | 与当前 Agent 的全局策略取交集 |
| 仓库 `agent_skills` | 按 Agent 名称设置独立策略，优先于上述两项 |

“SKILL”页支持三种来源：直接新建受管 `SKILL.md`、从电脑导入完整 Skill 文件夹，以及注册服务端已有目录。受管 Skill 可以在线编辑名称、用于发现和匹配的 `description` 及 Markdown 操作说明；更新根 `SKILL.md` 时会保留扩展 frontmatter 和同目录的 `scripts/`、`references/`、`assets/` 等资源。外部目录保持只读，移除配置引用也不会删除磁盘上的 Skill 文件。

仓库、Agent 和独立配置都可选择“全部”“仅允许所选”或“禁止所有”，新建时默认禁止所有。“全部”自动包含以后注册的 Skill。仓库详情的“查看各 Agent 生效的 Skill”可预览结果。

例如，要在仓库 A 只给 Agent2 使用 C，保持仓库“禁止所有”，在“Agent 独立 Skill 配置”下点“添加 Agent”，选择 Agent2，再选“仅允许所选”并勾选 C。该配置只影响 A 的 Agent2。删除独立配置后恢复交集。

新版 YAML 使用 `skill_policy_version: 2`。策略写 `all` 表示全部，非空数组表示仅允许所选，空数组或 `null` 表示禁止所有。旧版未标版本的文件按原生效范围迁移，见[升级说明](docs/design-skill-policies.md#升级)。

模型基座和外部 API Provider 启动时只收到可用 Skill 的 `name`、`description` 和工作区内的 `SKILL.md` 路径。Agent 按任务描述选择 Skill，使用前通过 `execute_command` 读取完整说明。Prompt 明确要求使用的 Skill 须逐个读取并执行。完整 Codex CLI 模式沿用原生发现机制。

## 触发规则与定时调度

“触发规则”页同时管理两类独立入口：

| 规则类型 | 输入 | 适用场景 |
| --- | --- | --- |
| MR / PR 事件规则 | Provider 扫描得到的变更请求快照和语义事件 | 代码审核、合并门禁、合并后更新 |
| 定时规则 | 仓库远端默认分支在计划时间的最新提交 | 定期依赖检查、文档巡检、仓库维护 |

MR / PR 规则可以组合事件类型、Agent、仓库范围、JSON 条件、Preflight 和工作区继承。事件覆盖发现、打开、重开、关闭、合并、源分支提交变化、目标分支提交变化、草稿、标签、审批、流水线、合并状态与普通更新。`change_request.commits_changed` 表示源分支 Head 变化，`change_request.target_commits_changed` 表示打开状态变更请求的目标分支 Head 变化。

每条 MR / PR 规则可分别按 MR / PR、源分支、目标分支去重。三个字段都支持以下设置。

| 设置 | 生效范围 |
| --- | --- |
| `false`（关闭） | 每个匹配事件独立触发。 |
| `true`（单轮） | 同一次扫描或一次批量手动触发中，保留原始发生时间最新的事件。 |
| `across_scans`（跨轮） | 自动扫描中只保留最新一轮尚未开始的匹配任务，同轮继续按原始时间去重。手动触发只在本次批量操作内去重。 |

分支去重限定在同一 Provider 和受监控仓库内。按源分支去重要求源项目和完整分支名都相同，来源不明时只合并同一个 MR / PR 的事件。按目标分支去重仍可合并来自不同 Fork 的请求。多个维度按“或”组合。配置模板中，`general-review` 默认按 MR / PR 跨轮去重，`依赖更新&增量文档更新` 默认按目标分支跨轮去重。两条规则仍需自行启用。被替代的事件保留在历史中，其他规则仍可触发。全部匹配规则都被跨轮去重时，列表显示“已去重”，可在“未触发”中筛选。

CI 通过后，跨轮规则在登记 Agent 调度前会再检查排队事件。若有更新一轮的匹配事件，旧事件保留 CI 结果，跳过被替代的审核。所有审核均跳过时，列表显示“CI 通过 · 审核已去重”，详情列出跳过的规则。同一 MR / PR 的源版本及执行配置不变时，最新事件会复用 CI 结果。

跨轮规则在 Agent 等待并发名额或资源锁期间继续复查，开始准备工作区后不再去重。同一规则已登记多个 Agent 时保留整组。跨轮去重不停止已经开始的 CI 或 Agent。源提交变化时是否停止旧版自动 CI 由仓库的 `preflight.cancel_superseded` 独立控制。

定时规则支持正整数分钟、小时、天的固定间隔，也支持带 IANA 时区的标准五段 Cron。仓库不选表示每个周期动态执行当前全部已启用仓库；显式选择后只执行指定仓库。每次到期都会为每个“仓库 × Agent”组合创建独立根运行，即使上一个周期尚未结束也不会跳过，只会按全局并发、Agent 并发或写锁排队。暂停或停机期间错过的周期不会恢复后补跑。

定时运行基于远端默认分支的真实 Head SHA，不创建虚构的 MR / PR 事件，不执行 MR 专属 Preflight，也不发布 MR / PR 评论。运行详情会记录规则、计划时间、周期 ID、仓库、默认分支和 Head SHA。MR / PR 规则和定时规则都可以开启“sub-agent 继承当前工作区”；开启后，sub-agent 复用父 Agent 本轮临时 clone 或 worktree，看到相同分支、暂存区和未提交文件，但不会自动继承父 Agent 对话。

```yaml
rules:
  - name: review-latest-change
    events:
      - change_request.opened
      - change_request.commits_changed
      - change_request.target_commits_changed
    agents: [general-reviewer]
    repositories: [example-github]
    conditions:
      state: opened
      draft: false
    deduplicate_per_scan: across_scans
    deduplicate_source_branch_per_scan: false
    deduplicate_target_branch_per_scan: false
    inherit_workspace: false
    run_preflight: true
    enabled: true

scheduled_rules:
  - name: weekday-maintenance
    agents: [dependency-reviewer]
    # 留空表示每次到期动态选择全部已启用仓库。
    repositories: []
    inherit_workspace: false
    schedule:
      kind: cron
      cron: "0 9 * * 1-5"
      timezone: Asia/Shanghai
    enabled: true
```

完整字段、固定间隔示例和默认值见 [`config_example.yaml`](config_example.yaml)。

## 运行概览与手动事件

同一浏览器再次访问同一站点时，运行概览会恢复顶部仓库范围和两个列表各自的筛选、展示条数、排序及页码，包括最近变化事件的编号和「排除未触发」。手动刷新和前端自动更新也会保留这些设置。批量勾选和未确认的操作不会恢复。清除站点数据后恢复默认值。

两个列表和顶部统计独立轮询。筛选、排序或翻页只立即刷新操作的列表，浏览器会取消旧条件下未完成的请求。事件列表先确定当前页，再读取这一页的 CI 和 Agent 进度。选择展示“全部”时仍会加载全部匹配记录。

标题旁的仓库选择器统一控制运行概览，默认“全部仓库”。选择具体仓库后，MR / PR、变化事件、Agent 运行统计及下方两个列表一起切换；最近扫描卡片改为该仓库的最近成功扫描时间，没有记录时显示“暂无记录”。选项只显示仓库名称（未配置名称时回退为 ID），仅同名仓库追加 ID 区分；菜单自动加宽且保持单行，超出屏幕可用宽度才省略，悬停可查看完整名称。停用但仍在配置中的仓库也可查看历史。后台调度器仍是全局能力，“立即扫描／暂停／恢复”按钮悬停约 2 秒后显示作用范围说明，不因筛选而改变实际行为。

顶部为“全部仓库”时，两个列表各自显示独立的仓库筛选，只影响对应列表，不影响统计或另一个列表。顶部选择具体仓库时隐藏局部仓库筛选；再次切换顶部范围会清空局部仓库条件、分页和勾选，但保留列表状态、编号、展示条数和排序。

“已扫描 MR / PR”和“最近变化事件”都使用服务端分页，共用顶部仓库范围，各自保留多状态和展示数量筛选，后者还可以按编号筛选。点击对应表头即可排序：MR / PR 列表支持编号、远端更新、最近扫描或最新平台事件，默认按远端更新时间从新到旧；事件列表支持编号或时间，默认按事件时间从新到旧。点击其他列默认降序，再次点击当前列切换升降序，当前方向以表头箭头显示。统计卡片不受这些列表条件限制。切换仓库、筛选或排序时清空对应批量勾选并回到第一页。每张列表默认显示 10 条，也可选择 20、50、全部或输入自定义正整数。

“最新平台事件”是可手动重放的 Provider 活动参考，不等同于已经写入规则队列的关联事件。GitHub 采用 Timeline 原始顺序中最后一条可转换活动，不按时间重新排序（`committed` 的时间可能来自提交作者或提交者）。GitLab 从 MR 创建/关闭/合并时间、状态事件、标签事件和 diff versions 归并结构化活动，不读取评论正文；diff 初始版本和仅基线变化不算提交更新，审批、流水线等仍由快照差异检测。已有 MR 升级时只建立历史基线，新发现 MR 沿用首次回看窗口；重复扫描不重放已处理事件。活动接口失败或分页不完整时显示“平台活动读取失败”，保留快照检测，恢复后重建活动基线，避免重复触发；降级期间发生后又撤销的瞬时变化不保证补回。

行内“手动触发”优先重放已缓存的平台活动；没有可靠平台活动时，可重放该 MR 当前源版本已记录的系统检测事件，保留原事件上下文。两者均不存在时按钮禁用，不从当前状态猜测提交或合并。确认框明确标出“平台活动”或“系统检测”，每次创建独立手动事件并经现有规则调度；“选择”支持批量触发、逐项报告结果。手动触发本身不重新请求平台、不直接修改远端 PR/MR，但后续匹配的 Agent 仍可执行规则授权的操作。

“最近变化事件”支持单条和批量手动触发。每次操作都会复制来源事件保存的快照上下文并创建新的独立手动事件，来源事件及其状态保持不变；相同 Head 与配置版本通常复用已有 Preflight / CI 结果，但已耗尽重试次数的基础设施异常会创建新的 CI 运行重新验证。MR / PR 详情会展示最新平台事件参考和触发按钮；关联事件按时间倒序，状态和事件类型均支持多选筛选，选择“全部”会清除同组其他选项。关联事件保持左键查看详情，并可通过右键或键盘上下文菜单手动触发。

两个列表的批量手动触发都以一次“确认触发”为一个手动批次，复用每条规则的三个去重开关；先匹配规则，再按来源事件原始时间选最新事件，不按勾选顺序或重放创建时间。合法项整体入队，无效项单独报错。被全部去重的手动事件标记为“未触发”，不关联获胜事件的运行，原有历史事件不变。不同次点击仍独立处理，不跨批次合并、不取消已有运行；事件始终记为手动来源，不创建扫描记录、不更新快照或扫描时间。

事件、Preflight / CI 和 Agent 详情中的 `#编号` 都会链接到对应平台的 PR / MR；历史记录缺少平台地址时才降级为普通文本。事件详情继续分层展示本地 CI 与根 Agent / sub-agent 运行，Agent 详情把消息、最终结果和运行上下文分开，并显示本轮固化的模型、推理强度、回退链、Token 用量、环境审计和工作区状态。

GitHub 合并 PR 时 Timeline 可能同时返回 `merged` 和由合并自动产生的 `closed`；系统将其归并为一次 `change_request.merged`，不会把自动关闭另算为普通关闭，也不会重复触发合并规则。

`change_request.commits_changed` 表示 PR / MR 源分支 Head 变化；`change_request.target_commits_changed` 表示打开状态 PR / MR 的目标分支真实 Head 变化。目标分支按仓库和分支每轮只查询一次，首次读取只建立基线。目标分支变化事件在入队时去掉平台原始响应，与其他类型的事件一起清理。

### 事件历史保留

**首次升级前请先备份。** 新版默认清理已有历史，回退代码无法恢复已删除的数据。启动新版服务前可用 `teamwork-review-agents retention-preview -c config.yaml` 在临时副本上预览清理数量。详见[升级前备份和清理预览](docs/operations.md#升级前备份和清理预览)。

在「全局配置与环境 → 后台与扫描设置」修改以下正整数。保存后由常驻进程热加载，调小保留值可能导致下次检查时清理已有历史。

| 配置项 | 默认值 | 作用范围 |
| --- | ---: | --- |
| `web.event_retention_days` | 60 天 | 已完成、已取消、不可重试或耗尽重试的失败事件 |
| `web.unmatched_event_retention_days` | 30 天 | 未触发事件，包括标为已去重的未触发事件 |
| `web.event_retention_limit` | 10,000 条 | 所有仓库、所有事件合计，包括未触发事件 |

每轮调度结束后检查一次。如果调度一直在处理任务，下一轮扫描开始时也会检查。先按最后更新时间清理到期记录。剩余总数仍超限时，从最旧的可清理事件开始删除，未到期也可能清理。排队、运行、等待磁盘空间、仍可重试的事件及有活动成员的手动批次受保护，必要时可暂时超限。

清理过的事件不能再从历史列表重放。首次发现标记和幂等依据保留，当前版本的系统重放候选、失败 CI 重新诊断及审批重放链使用去掉原始响应的精简上下文。SQLite 可复用释放的页面，文件大小可能不会立即减小。

### CI 和 Agent 运行历史

**关联事件的运行跟随最后一个事件清理。** 一次 CI 可以被多个事件复用。只要原始事件或任一复用事件还在，CI 详情就保留。Agent 按整棵任务树检查事件和调度关系，诊断 Agent 还会检查 CI 引用。最后一个关联事件清理后，同轮回收已结束的运行、步骤、等待记录、诊断和日志。升级前失去关联的旧运行也会补清。

**没有关联事件的独立运行** 使用以下全局设置，按结束时间先清到期记录，再清理最早结束的超额部分。子 Agent 计入总条数，按任务树最后结束时间整树清理，可能少于上限。可在「全局配置与环境 → 后台与扫描设置」调整。

| 配置项 | 默认值 | 用途 |
| --- | ---: | --- |
| `web.standalone_ci_retention_days` | 60 天 | 手动 CI 等独立运行 |
| `web.standalone_ci_retention_limit` | 5,000 条 | 所有仓库合计的独立 CI |
| `web.standalone_agent_retention_days` | 60 天 | 定时 Agent 等独立运行 |
| `web.standalone_agent_retention_limit` | 5,000 条 | 所有仓库合计的独立 Agent |

活动、可重试、仍有工作区待回收或诊断、日志投递和远端附件管理依赖的运行暂缓清理。清理本身不删除远端内容。保留精简的 CI 复用凭据及工作区归属依据。后续同一提交命中同一 CI 幂等键时可以复用结论，已删除的输出与详情不会恢复。

`web.log_retention_days` 默认 30 天。实时日志按分块创建时间计算，Agent 消息副本和 CI 输出按运行结束时间计算。首次检查、保留期调整后和距上次日志清理满一小时后的下一次检查会分批处理。运行先过期时，关联日志提前一起清理。

查看 CI 或 Agent 详情时，如果运行记录被清理，页面会提示并停止刷新该运行。已经加载的内容仍可阅读，关闭详情后无法再次从后台取回。

## Agent 运行状态与 Git 超时

Agent 先显示“排队中”，表示等待并发额度或资源锁；开始克隆、fetch 和创建隔离 Git 工作区后显示“准备工作区”，所选模型 Provider 真正启动后才显示“执行中”。可写 Agent 的运行目录是自带独立 `.git` 的本地 clone，Teamwork 外层沙盒会允许该 clone 及其独立 `.git` 写入，因此 Agent 可以执行 fetch、建分支和提交；Codex 的工作区权限档案还允许系统临时目录写入，用于每轮临时 HOME 和工具缓存，但基础仓库不在可写范围内。只读 Agent 使用轻量 linked worktree。工作区准备日志会定期记录当前 Git 操作和已耗时秒数，但不会记录完整远端 URL。

同一 Agent 的自动扫描任务争用最后一个名额或同一仓库时，新提交、打开或重新打开的请求优先于仅目标分支更新的请求。目标更新等待满 120 秒后不再让行，优先于后来排队的新提交。已在等待资源锁、仓库锁或后端更新的任务不会阻挡其他任务。运行详情会按原因列出已记录的等待时间，这些时间已计入「排队与初始化」。

### Agent 并行取证与工作区加速

`read_repository` 使用零基行号 `offset`，单页默认 250 行，最多 1,000 行或 256 KiB 行内容，先达到哪项就在哪项停止。下一页用返回的 `next_offset` 继续，值为 `null` 表示已读完。单行过大时，对应项会提示行号和缩小范围的方法，同批其他项照常返回。每页仍检查 Git 退出状态和二进制标记，普通 Shell 命令的 16 MiB 捕获上限保持不变。

托管模型循环允许同一轮最多并行执行四个结构化只读工具。固定源提交上的文件、字面搜索与三点差异可用 `read_repository`。其 `action=batch` 支持一次混合读取最多四项，与同轮单项读取共享并发上限。平台状态用 `read_review_status`，CI 诊断仍只开放原有专用工具。任意 Shell、改文件、调用子 Agent、发布和等待均按序执行。模型选择请求哪些材料，TRA 判定能否并行，不需要逐仓库配置。独立 CLI 模式的工具调度由 CLI 自行管理。

通用审核模板 `general-review.md` 在平台网络和仓库令牌可用、未设置域名限制、模型窗口至少 65536 时，尝试在依赖准备期间获取当前描述、状态、CI 概况以及固定提交上的合并基点、文件增删和提交概览。跳过标题或已关闭时不读取提交材料。平台状态查询同时读取目标分支实时引用。若有本轮已通过的本地 CI，还会提供脱敏的检查名称与脚本阶段提示，不凭阶段名断定具体用例已覆盖。数据不全时继续按原流程取证，完整差异和最终门禁仍须核验。

托管通用审核根据模型窗口、已有历史、摘要及同轮其他工具的预算动态分页。每页默认最多 120 KiB。显式设置 `runtime.context_compaction.tool_output_inline_bytes` 时，审核页还受该值限制。重读时可按新的窗口缩小或扩大页面，只有最新页标识可以推进已审位置。普通工具的默认阈值仍是 64 KiB。

对于 GitHub 上的 `SenseTime-FVG/teamwork_review_agents`，macOS 和 Linux 上的托管可写沙盒可以验证前端构建产物。服务使用安装目录已有的 Node、Vite 和依赖，在临时断网沙盒分别构建合并基点和固定源提交。只有两端配方匹配、产物路径及正文逐字节一致时，`review_progress` 才在首页附上 `verified_build` 校验清单，替代这些生成文件的差异正文。审核仍覆盖源码、构建关系和交付影响。仅修改产物、缺少依赖、构建失败和其他仓库都沿用完整差异。详见[动态分页与产物校验](docs/design-review-pages-and-artifacts.md)。

同仓库重叠排队的任务可复用排队后、最近一分钟内完成且目标版本匹配的分支刷新。每次仍固定本次 PR/MR 的事件提交。启用仓库依赖缓存时，支持写时复制的文件系统可复用当前服务生成的同一套基础 Git 对象包，每仓库最多一套、上限 512 MiB。每个可写工作区独立补齐当前提交，保留独立 Git 元数据。无法使用写时复制时仍完整打包。并发额度与写锁、Git 管理锁一起申请，等锁期间不占 Agent 额度。

仓库详情“Agent 工作区准备”可配置安装步骤、可选的 Python 虚拟环境路径（如 `.venv`）和启动前校验模块（如 `pytest`）。安装与校验都在本次隔离工作区及原有沙盒中执行，不向宿主 Python 安装依赖；校验成功后为全部 Agent 和运行器接入对应 `PATH`、`VIRTUAL_ENV`，并提供明确的 `python -m pytest` 入口。快照恢复后仍校验环境，失效时最多重新执行一次已配置的准备命令；继承父工作区的子 Agent 不重复安装。缺依赖导致的收集中断属于环境未就绪，相关测试未执行，不能当成已确认的代码测试失败或通过。配置和边界见 [Python 测试环境设计](docs/design-workspace-python-environment.md)。

不同 PR / MR 的事件批次和不同定时周期可以并发调度，同一 PR / MR 的后续批次仍按时间顺序等待。扫描期间新产生的其他 PR / MR 事件会及时填补空闲额度，不需要等待某个长时间 Agent 结束。

在“全局配置与环境 → Agent 并发”中分别设置三类上限。所有仓库共享这些名额。

| 名额 | 默认设置 | 计数范围 |
| --- | --- | --- |
| 活跃 Agent | `runtime.agent_active_limit` 为 12 | 已获准的根任务，包含等待模型、模型响应和等待恢复的任务 |
| 本地执行 | 动态 1～8 | 准备工作区、运行工具等本地工作，子 Agent 复用父任务名额 |
| 模型请求 | `runtime.model_request_limit` 为 8 | 受管的推理、上下文压缩和子 Agent 请求，另受各 Provider 的 `max_concurrency` 限制 |

根任务申请模型名额时让出本地执行名额，保留会话、工作区、同一 PR/MR 的互斥锁和同名 Agent 额度。收到完整响应或请求失败后交还模型名额，按进入恢复队列的顺序优先恢复，再执行工具或重试。等待名额不占用模型请求超时和无进展时限，取消和已有的总时限仍有效。完整 CLI 的内部请求不可见，整个 CLI 运行期间保留本地名额。运行概览区分等待启动、等待模型名额、等待模型响应和等待恢复，详见[异步调度设计](docs/design-agent-async-scheduling.md)。

本地执行默认启用动态并发（`runtime.agent_dynamic_concurrency`），最少 1 个名额（`agent_min_concurrency`），每 5 秒采样整机负载（`agent_sample_interval_seconds`，范围 1 至 30 秒）。`runtime.max_concurrent_agents` 和 `runtime.agent_concurrency_limit` 默认均为 8，已有配置仍取两者中的较小值作为上限。编辑动态最大值会同步这两个设置。关闭动态并发后，固定使用两个上限的较小值。

| 建议本地执行名额 | 整机 CPU 使用率 | 可用内存 |
| --- | --- | --- |
| 8 | 低于 40% | 至少 8 GiB |
| 6 | 40% 至不足 60% | 5 至不足 8 GiB |
| 4 | 60% 至不足 75% | 3 至不足 5 GiB |
| 2 | 75% 至不足 90% | 2 至不足 3 GiB |
| 1 | 至少 90% | 1 至不足 2 GiB |

CPU 与内存分别查表，取较小的名额数，再限制在配置区间内。首次采样直接采用目标值。负载持续偏高 10 秒后降档，持续有余量时每 30 秒增加一个名额。可用内存不足 1 GiB 或 macOS 报告严重内存压力时立即暂停新根任务，已启动的任务仍可逐个恢复。负载恢复稳定 30 秒后再开放。主机采样失败时保守限制为 1，已暂停时继续暂停。降档不会中断已启动的任务，本地 CI 沿用独立并发策略。

“运行概览”展示全局名额与整机负载，筛选仓库不改变统计范围。Agent 详情按本次尝试展示本地命令及其子进程的 RSS 峰值、CPU 时间和平均 CPU。单核满载为 100%，平均值的分母是获准后至采样时的执行时长，包含等待模型的时间。采样不分摊共享后台和远端模型的用量，短命进程可能漏采，共享内存可能在多个进程中重复计入。历史记录或无有效样本时显示“未采样”。

每个 Agent 还可以填写 `max_concurrent_runs`；留空表示不增加同名 Agent 限制，填写后同时约束该名称的根 Agent 与 sub-agent。sub-agent 复用父根任务的全局额度，避免父任务等待子任务时产生额度死锁。

排队记录会说明当前是在等待全局/运行时额度、此 Agent 额度、同一 PR / MR 前序批次、前序事件重试、业务资源锁还是基础仓库锁。前序事件发生可重试失败时只短暂延迟当前 PR / MR，其他变更请求继续使用空闲额度；达到重试上限后，该失败事件保留终态并立即继续同一 PR / MR 的后续批次。修改并发配置只影响尚未取得额度的新运行，不会强制终止已经开始准备或执行的任务。

`runtime.repository_initialization_timeout_seconds` 控制基础仓库首次克隆的**连续无有效进展超时**，默认 `1800` 秒；基础仓库就绪后，`runtime.git_timeout_seconds` 控制 fetch、引用获取、运行 clone 和 worktree 等单次 Git 操作的无进展超时，默认 `600` 秒。沿用原配置键，但不再限制总耗时：持续下载、对象处理或文件检出有可量化进展时会重新计时；重复输出、速度变化和心跳不算新进展。无法报告可量化进度的命令从启动开始计时。等待仓库锁不计入这两个超时。排队、准备工作区和执行中的运行均可取消；准备阶段取消或 Git 超时时会终止整个 Git 进程组，避免遗留 ssh、index-pack 等子进程。

这两个超时可以在管理界面左侧“全局配置与环境”中修改，分别显示为“基础仓库初始化无进展超时（秒）”和“Git 无进展超时（秒）”。仓库 Git 详情展示当前阶段百分比、对象/文件数、传输大小、最近报告速度、总耗时、无进展时长及最近有效进展时间；阶段百分比不代表整个仓库的完成比例。没有可量化进度时不显示虚构百分比。只传递解析后的安全字段，不展示原始输出或 Token。升级后需要重启服务，新启动的 Git 操作才使用新的超时逻辑；已经运行的旧操作不会热切换。

Agent 使用 `runtime.agent_idle_timeout_seconds`（默认 `300` 秒，可由 Agent 的 `idle_timeout_seconds` 覆盖）判断模型或工具是否长时间没有进展。所有根 Agent（事件、手动、定时触发）不再使用固定总时限；`Agent.timeout_seconds` 仅在该 Agent 作为子任务运行时生效。等待 `invoke_agent` 期间暂停父运行的无进展判断，由子 Agent 自己判断是否卡住；返回后重新计时。内嵌模型和完整 CLI 均适用，人工取消与服务停止始终有效。运行阶段超时不再自动从头重试，保留已发布的远端分支和 PR 待处理，临时工作区在任务树结束后清理；准备阶段重试和模型 API 回退独立。本次尚不支持从阶段断点续跑，手动重新触发仍是新任务，操作前需核对已有远端成果。

远端 CI 等待使用 `wait_for_ci(number, expected_head_sha)` 工具，仅查询当前仓库的 GitHub/GitLab CI，不执行合并、删除或取消远端任务。全局 `runtime.remote_ci_wait_timeout_seconds` 默认 `1800` 秒，全局页面以分钟显示。仍可在仓库 YAML 中用同名字段覆盖等待时限。首次进入等待时开始计时，包含排队和执行，轮询不刷新期限，期间不触发普通无进展超时。空检查、权限错误或未知状态不能当作通过；工具成功返回后仍须核验审批、分支保护、当前源与目标 SHA 等合并条件。到期标记“等待远端 CI 超时，待处理”，保留 PR 和分支，不自动合并或重跑。该等待与本地 Preflight CI 执行超时独立。自定义 Prompt 也收到统一工具说明，但既有 shell 轮询无法被可靠识别为 CI 等待，需改用该工具。升级后新启动的运行生效，不热切换已运行的任务。

通用审核的本地 CI 门禁由后台编排器负责；需执行门禁时，只有本地 CI 成功后才启动受约束的 Agent。模型按 `local_preflight` 摘要说明已通过或已跳过及原因，不重复查询、补跑或判断本地门禁。

在「仓库 → 仓库详情 → 远端 CI 审核策略」选择通用审核的行为。已启用的事件规则覆盖该仓库并使用 `general-review.md` 模板时显示此选项。

- **检查远端 CI**（`review_remote_ci_policy: check`，默认）保留远端 CI 失败立即终止审核的行为。仅审核模式无需等到检查结束。
- **忽略远端 CI**（`review_remote_ci_policy: ignore`）在审核全程不查询、不等待、不判断也不报告远端 CI。仍执行本地门禁和两端 SHA 校验。开启自动合并时，平台未明确允许合并就保留审核结论并结束。详见[仓库级远端 CI 审核策略](docs/design-review-remote-ci-policy.md)。

默认检查模式下，远端 CI 成功只校验当前源提交。合并结果类 CI 不追查执行时的目标 SHA，不因目标分支更新把成功结果判为过期，也不要求为最新组合补跑 CI；其他源提交的成功不能复用。模型补充验证的环境限制单独报告，不改写后台本地门禁或自动终止其余审核，真实代码缺陷仍按证据处理。CI 通过不代表最新源、目标组合已运行测试，仍须完成代码、设计与目标分支语义一致性审核，并遵守平台实际合并门禁。审核期间源或目标 SHA 漂移的保护不变，详情见 [审核 CI 源提交校验设计](docs/design-review-ci-head-only.md) 和 [本地门禁上下文设计](docs/design-review-local-ci-context.md)。

GitLab 审批按实例实际版本解释：平台版本 API 明确确认社区版且无强制审批证据时，无人点击可选批准（`approved: false`）不会阻断审核；企业版仍核验实际必需审批，未知版本或规则接口 404 不能默认视为无需审批。冲突、Draft、讨论解决和分支保护等真实门禁不变，详见 [GitLab 可选审批兼容设计](docs/design-gitlab-optional-approvals.md)。

Codex 的当前目录仍是本次 PR / MR 的临时 Git clone 或 linked worktree，所以 Git、测试
和平台 CLI 都会作用于正确仓库。Teamwork 会在每次 `codex exec` 最后强制设置
`project_doc_max_bytes=0`，只关闭仓库 `AGENTS.md` 的自动指令注入，不改变工作目录、
Git 仓库识别、显式 Prompt 或 Skill 装载。

仓库页的“基础仓库状态”可以提前初始化尚不存在的基础 Git 仓库，也可以对已就绪仓库执行增量更新。初始化完成后，Agent 不会再次完整下载仓库，而是复用基础仓库中的 Git 对象并执行增量 fetch；可写 Agent 创建拥有独立 `.git` 的运行 clone，只读 Agent 创建 linked worktree。这样既减少网络传输，也不会让 Agent 修改基础仓库工作文件或共享 Git 元数据。初始化与 Agent 准备过程使用同一仓库锁，支持查看阶段、耗时、磁盘占用、失败原因以及取消操作。点击仓库状态或仓库行可以查看每条脱敏 Git 命令的实时状态；若操作来自 Agent，可继续进入对应运行记录。

### 运行工作区清理

成功、失败、超时或取消的任务，在整棵父子 Agent 任务树结束后统一清理临时 clone / worktree，不再因失败保留现场。未提交文件和未推送提交也会删除，所需成果应在任务结束前推送；运行记录、日志和已发布的远端 PR / 分支不会删除。活动父子任务与共享目录受保护，最后结束的任务负责再次尝试回收。

“全局配置与环境”的“工作区与依赖缓存清理”卡片负责崩溃、删除失败等异常残留及旧工作区的兜底回收，默认每天 06:00 检查、保留 7 天；不影响正常任务结束清理。支持每 N 小时/天、每小时指定分钟、每天指定时刻或每周指定星期和时刻；使用后台电脑本地时间。卡片展示最近与下次检查、清理数量、释放空间估算和跳过/失败原因。配置沿用页面保存流程，启动不立即清理历史目录，停机错过的周期不补跑。

独立 clone 回收只申请自身的使用锁，其他 PR 准备基础仓库时仍可删除。共享 Git 登记的工作树继续申请仓库锁。任务正常结束后因占用而跳过的目录，每 10 分钟重试，重启后仍可补偿。定时清理开启时，同时检查已超过工作区保留期的 CI 临时检出。仅回收 Git 双向登记匹配、有对应结束记录且同仓库没有活动 CI 的目录。

在卡片底部点击“统计占用”可查看 Agent 工作区、CI 临时目录、基础仓库、依赖缓存与数据库的逻辑大小。点击“安全清理”并确认，可立即重试终态工作区和过期 CI 临时目录，使用已保存的配置。手动操作不清空缓存和运行历史，不改变下次定时检查时间。日历计划还会分批清理超过 `web.log_retention_days` 的已结束 Agent 事件副本，保留任务结论。旧数据库优先复用空页，新库支持增量回收。

同一计划还会回收 `data/preflight-cache` 下闲置依赖缓存（包含其中的安装快照），独立配置 `runtime.dependency_cache_retention_days`，默认 7 天。Agent、自动/手动 CI 和工作区预热通过共享锁保护使用过程，结束时更新最近使用时间；清理取得独占锁后再次核验，活动任务、未知目录、损坏标记及链接均不会删除。无使用记录的旧缓存首次检查仅登记并给予完整保留期，停用或变更身份的旧缓存也按此规则回收；清理后后续任务可重新下载或预热。卡片分别显示两类数量与总回收空间，不删除基础仓库、凭据或数据库。保留期缩短后，下次检查可能删除更多已有目录，请提前保存工作区成果。完整边界见[运维指南](docs/operations.md#8-agent-隔离与清理)与[依赖缓存清理设计](docs/design-dependency-cache-cleanup.md)。

## 模型 Provider 与全局默认模型

Codex 基座模式每次新请求会重新执行 `codex --version`，吸收同一路径上的 CLI 升级。运行中遇到短暂版本探测失败时，仅重试当前探测，最多 6 次（含首次），间隔为 10、20、40、80、120 秒；恢复后继续当前请求，不重放已经执行的工具或重跑整个 Agent。等待期间可取消，消息页显示次数与倒计时；有界等待暂不计入普通无进展超时，子 Agent 总时限仍有效。明确权限拒绝、版本不匹配或配置命令不存在不会等待重试。探测及退避恢复窗口最多 300 秒，耗尽后保留 `codex_version_probe_failed` 并停止整轮自动重试，不发送旧版本或 `unknown` 请求头；网络和 OAuth 重试继续复用本次成功探测的版本。

“Provider”页管理 Agent 的模型执行后端。页面使用整列列表直接展示每个 Provider 的协议或模式、具体默认模型和状态，点击一行后在详情抽屉中单独查看、编辑、保存或测试该 Provider。`codex-cli` 是系统自动补齐的内置 Provider：可以停用，但不能删除，初始全局默认模型也指向它。API Provider 支持 OpenAI Responses、OpenAI Chat Completions、Anthropic Messages 和 Gemini GenerateContent 协议，可分别配置 Base URL、默认模型、模型目录、超时和并发上限。API Key 与 `config.yaml`、配置历史分开保存；列表只显示掩码，管理员主动点击小眼睛时才通过受管理 API 临时读取明文，Key 不进入 Prompt、工具子进程、运行快照或日志。

新建或编辑 API Provider 时，不需要先填写占位模型。填写 Base URL 和 API Key 后点击“检测模型”，Teamwork 会按所选协议读取模型目录，用户可在表单内选择默认模型；检测失败不会保存半成品，也可以改用手工模型目录。已保存 Provider 在未输入新 Key 时会复用受管凭据。检测和保存之外，详情抽屉还提供“连接测试”，只发送不带固定推理等级和工具声明的最小请求，用于验证凭据、地址和模型是否可用。

Codex CLI 的模型目录通过后台当前 CLI 与已保存的 `CODEX_HOME` 调用 App Server `model/list` 获取；进入 Provider 页面或打开 Codex 详情会自动刷新，也可点击“刷新模型”。刷新不更改已选模型、不保存编辑草稿、不执行模型推理。查询失败才回退账号缓存或 CLI 内置参考目录，并明确显示来源、查询时间和错误；回退目录不保证账号当前可用，仍支持手工填写模型。

连接测试或模型目录请求失败时，详情抽屉会显示上游返回的 HTTP 状态和具体原因，例如不支持的参数、认证失败、限流、模型不存在或服务端错误；可用的错误类型、代码、参数和请求 ID 会一并展示。错误正文经过长度限制和凭据脱敏，不会把完整响应、API Key 或 Token 写入配置、运行记录或日志。

Agent 可以显式选择 Provider 和模型，也可以继承“全局配置与环境”页的全局默认模型。选择框会把继承结果显示为具体值，例如 `继承全局默认（Codex CLI / gpt-5.6-sol）` 或 `Codex CLI / 基座默认模型（gpt-5.6-sol）`；无法从 Codex 配置和账号可靠解析时会明确显示原因。运行开始后会把实际 Provider、驱动和模型固化到运行快照，后续修改或删除 Provider 不会改写历史记录。

全局默认模型和 Agent 都可以配置有序回退链。Agent 显式主模型的顺序是“Agent 主模型 → Agent 回退链 → 全局默认模型 → 全局回退链”；未显式指定主模型时从全局默认模型开始。回退链中相同 Provider 和模型只保留一个候选，运行快照会记录每次实际尝试及脱敏原因。只有认证/额度拒绝、限流、模型不可用、连接超时和临时 5xx 等 Provider 不可用类故障会切换模型；Prompt、工具协议、Git/工作区、取消、总超时和输出校验错误不会误触发模型回退。

Teamwork 托管的模型循环每轮新请求都会重新从主模型开始尝试，上一轮回退到 B 不会让下一轮固定从 B 开始。只有上游通过明确错误标识报告额度或余额耗尽时，才在**本次 Agent 运行内**跳过对应的 Provider / 模型；普通 429 限流、超时和临时 5xx 不会加入跳过名单。新运行重新检查全部候选，不修改主模型配置，也不重放已经执行的工具。消息和运行快照会记录请求轮次、实际模型及额度跳过原因；完整 Codex CLI 子进程内部选模不受此机制控制。

每轮首选服务在返回任何响应事件前遇到临时 HTTP 500 时，TRA 会短暂等待，在原服务上原样重发当前请求一次。重试仍失败时沿用现有回退策略。明确的额度、上下文和推理强度错误按各自策略处理。切换 Provider 时，TRA 保留普通消息、工具调用及结果，只向原服务发送它自己的推理项、推理引用和专属压缩记录。切回主服务和关闭自动摘要时也遵守这一规则。

托管模型循环的交互轮数上限通过 `runtime.max_tool_rounds` 配置，默认 **256**。Agent 的 `max_tool_rounds` 可单独覆盖，省略或 `null` 表示继承全局；表单显示当前有效轮数及来源。根 Agent 与子 Agent 各自计数，一次正常模型请求及其返回工具的执行算一轮，同轮多个工具仍算一轮，摘要请求及同轮回退不额外计数；预算在运行开始时确定，压缩与热更新不重置。含当前请求剩余 32 轮时提示梳理待办，提醒不能代替必要验证。最后一轮返回最终答复仍可完成，否则明确记录“轮次耗尽、任务未完成”，保留用量和日志，错误码为 `agent_tool_round_limit`，不再自动从头重试。原有取消及超时机制保留，未新增主 Agent 总时限；完整 Codex CLI 模式不套用此上限。

托管模型循环默认开启历史压缩：系统指令、权限约束、Skill 清单、工具定义、输出 Schema 和原始任务 Prompt 原样保留，仅将较早的完整执行回合归纳为文本交接摘要。按需读取的 Skill 正文随对应工具结果参与压缩。摘要从当前完整对话深拷贝出独立副本，保留原 system prompt、消息角色、模型回复及工具调用/结果结构，再在末尾追加简短交接请求；沿用当前 Provider、模型、推理参数和工具定义，但禁止工具调用、解除原任务输出 Schema。完整副本装不下时明确报错并保留原历史，不再转为 JSON 文本分片。摘要以 assistant 历史材料回传，不变成新的系统指令；近期调用与结果成组保留，专用压缩消息不进入正常历史。交接记录已完成检查及重查条件、修改/提交/推送状态、失败操作、待办和证据位置，恢复后继续同一次任务。普通工具结果完整脱敏后送给模型，不再默认按 4KB 截掉中间内容。大结果提供可补读的完整文件，和历史摘要是两种不同机制。文本摘要有损，不能替代原始证据；关键事实不确定时应重新定向读取文件或查询状态，而不是重复执行提交、推送等已完成操作。

上下文窗口通过 `context_window_tokens` 分层配置，完整示例见 `config_example.yaml`。Provider 留空统一使用 **272000**；全局默认模型和每个全局回退项留空时跟随各自 Provider。Agent 继承全局模型时跟随全局默认模型的有效窗口；Agent 显式选择 Provider 时改为跟随该 Provider（即使与全局 Provider 相同），不继承全局窗口覆盖。每个 Agent 回退项同样独立跟随自己的 Provider。各节点显式值优先，省略或 `null` 表示继承；UI 在编辑和只读状态均展示具体数值与来源，保存不会将继承值固化。运行快照记录每个候选的窗口，模型切换时重新预算；不再读取 Codex 模型缓存中的窗口。配置值不代表模型实际容量，请按上游能力填写；也不会向外部 API 注入非标准参数。旧 `runtime.context_compaction.default_context_window_tokens` 和 `model_context_windows` 会迁移到可见字段，新字段优先；未使用的旧模型覆盖以 `legacy_model_context_windows` 归档保留、不参与运行，启用时需重新配置。

压缩算法通过 `runtime.context_compaction` 配置。开启历史压缩时，同一运行中未改变的历史前缀按上轮实测输入 Token 加 10% 余量校准，最低按原字节数的四分之一计。新增内容、系统指令和工具定义按 UTF-8 序列化字节保守估算。运行初次请求、缺少有效用量或摘要替换后采用字节估算。

切换 Provider 或模型时，即使模型名称不同，首次推理也可以参考上一轮成功推理的实测用量。仅对两边相同的历史前缀应用校准，按目标模型的窗口检查预算。复用时运行日志记录 `context.input_estimate_reused`。后续采用新模型自己的实测值。若首次请求失败、再次回退、上游报告超限或需要生成摘要，不再沿用这个临时估算。该机制不改变计费用量，跨服务的推理记录继续隔离。

默认预留 4096 输出 token，自动阈值为完整上下文窗口的 90%（`trigger_ratio: 0.90`）；若输出预留及追加交接/收短提示所需的安全输入上限更低，则提前触发。目标仍降至输入预算的 50%，尽量保留最近 2 个完整回合。已有显式比例配置继续生效，统一以完整窗口为基数。日志记录窗口来源、实际触发阈值、交接提示预留量和 `fork` 摘要模式。`summary_target_bytes` 默认 2048，只是摘要软目标，不是失败上限；超过目标但完整请求能装下且已缩小时照常接受。旧键 `max_summary_tokens` 仍可读取，保存后使用新名称。每次压缩最多请求 16 次，包含最多额外 2 次收短（`max_summary_rewrites`）。压缩调用会消耗模型额度并计入运行用量，`enabled: false` 只关闭历史摘要，不关闭结果文件与资源保护；完整 Codex CLI 模式仍使用 CLI 自己的压缩机制。

在「运行与日志」打开单个 Agent 的「运行详情」，可以查看本次尝试的排队与初始化、工作区、依赖与快照、模型排队、推理、上下文压缩和工具耗时。等待子 Agent 的时间计入工具。最近一次推理输入和占用峰值按对应模型窗口计算，有逐轮输入记录时才展示。已清理日志的旧运行无法还原阶段耗时。

「消息」按轮次展示模型、请求耗时、Agent 文字回复和工具调用。选择「仅 Agent 回复」可以连续阅读模型实际输出的文字。部分运行只在最后给出回复，中途可通过「仅工具调用」查看进展。点击工具行查看命令、输出和原始记录，失败的工具默认展开。「异常」包含警告和失败，单次命令退出码非零时，整个任务仍可能完成。选模、网络和压缩记录可在每轮的「请求详情」中查看。

同一运行中，完全相同且至少 8 KiB 的重复脱敏结果可通过文件补读。工具仍实际执行，文件复用前会重新核对内容。只读 CI 诊断通过 `read_ci_tool_result` 补读，首轮会提供带行号的错误片段，`read_ci_log` 可用 `searches` 和 `context_lines` 同时检索最多 8 个关键词及前后各 8 行，`read_ci_source` 可用 `ranges` 一次读取固定提交的最多 6 个文件区间。

`tool_output_inline_bytes` 默认 65536（64KiB），只决定工具结果直接返回正文还是完整文件引用，不是丢弃内容的上限；旧 `tool_output_tokens` 已忽略，旧的 4096 值不会沿用。结果超过阈值，或当前模型窗口扣除已有历史、本轮工具结构及交接提示预留后容纳不了时，服务将完整脱敏 JSON 存入本轮已授权运行目录的 `tool-results`，返回路径、字节数、SHA-256、退出码等元数据及可选预览。模型通过现有 `execute_command` 按字段/行/字符范围分段补读，不新增工具，不必重新执行原命令。文件仅本次运行期间有效，结束后随临时目录清理；UI 执行日志仍可追溯。底层命令也不再静默丢弃 1MB 后的输出：单次捕获达到 16MiB 资源保护上限时明确终止，结果文件总量超过运行级 256MiB 预算或写入失败时明确失败且不自动重跑，不能冒充已完整保存。

切换 Provider、模型或窗口后会重新估算输入。开启历史压缩时，若普通请求或完整交接请求放不下，运行器先将已有工具结果文件的首尾预览分别缩短至最多 128 字节，必要时移除预览。空间仍不足时，从最大的内联工具结果开始，将至少 8 KiB 的正文按需转存到本次运行的可补读文件，对新增引用也可缩减预览。文件内容、补读路径、调用编号、顺序和原始执行日志保持不变。可在「消息」里查看转存记录。转存后仍无法发送完整交接请求时，运行器保留原历史并报告 `context_summary_request_too_large`。

上游明确报告上下文超限时，压缩后只重试当前请求一次，不重跑已执行工具。摘要形成的完整请求仍超限时，有限次数重新归纳相同素材并收短，不裁切系统指令、原始任务或草稿。固定 Prompt 自身过大、摘要为空/未完整生成、收短后仍超限时明确停止整轮自动重试，不靠切换模型或清空工作区掩盖问题；原请求仍安全但主动摘要没有产生可用替代时继续保留原历史。压缩过程中遇到额度/临时上游故障仍按现有回退策略处理。摘要完整生成并验证有效后才替换活跃历史，失败或取消不会提交半份摘要；运行消息与快照提供前后估算量、模型、请求轮次、摘要实际字节数、软目标、收短次数及独立错误码，原始执行日志不改写。

推理 effort 是具体模型能力，不是通用 Provider 参数。OpenAI Responses 和 Chat Completions 的 GPT 系列模型才会显示并发送 effort；Anthropic、Gemini、DeepSeek 等非 GPT 模型会省略该参数。节点配置优先于 Agent 配置，再回退到 Provider 默认值；切换到不支持的模型后，历史 effort 会安全忽略。

全局默认模型和两级回退链的 effort 继承选项会显示具体值，并在下方注明当前解析来源；切换 Provider、模型或修改草稿会即时更新。Codex 基座模式与完整 CLI 模式按各自的默认来源展示，外部 Provider 未声明默认值时显示“上游默认（未知）”。保存时留空仍表示继承，不会将展示值固化；全局页面展示未被 Agent 覆盖时的值，仓库 CLI 配置或运行时兼容降级后的实际值以运行记录为准。

外部 Provider 的 effort 候选包括 `low`、`medium`、`high`、`xhigh`、`max`，不再提供 `minimal`，候选不代表上游一定支持。Teamwork 托管的模型循环遇到明确的 effort 参数拒绝时，会在同一个模型内按 `max → xhigh → high → medium → low → 不传 effort` 逐级尝试；已有 `ultra` 从 `max` 开始降级，历史 `minimal` 或未知值被拒绝后直接省略。成功档位在本次候选的后续回合继续使用，不修改配置、不重建工作区、不重跑已执行工具。消息和运行详情会展示真实脱敏错误、配置/实际请求档位及降级轨迹；不传参数表示采用未知的上游默认值。无参数请求仍失败时，继续按原有错误分类决定是否切换模型。完整 Codex CLI 子进程模式不参与此自动降级。

删除 API Provider 时，如果全局默认模型引用它，全局默认会先回退到 `codex-cli`；所有显式引用它的 Agent 会清除自己的 Provider 与模型并改为继承新的全局默认。停用与删除不同：停用会保留全部引用，新运行直接明确失败，不会悄悄改用其他模型。如果回退后的 Codex CLI 本身处于停用状态，配置迁移仍会完成，但需要重新启用或更换全局默认后才能运行。

Codex CLI 内置 Provider 默认使用基座模式，也可以在详情中切换为完整 CLI 模式。基座模式和外部 API Provider 由 Teamwork 提供 `execute_command`、`apply_patch`、白名单 `invoke_agent`，以及按 Agent 配置开放的 `publish_comment`，负责函数调用回传、Skill 清单、日志、取消、超时和 Token 用量；它们不继承完整 Codex CLI 的内置工具、用户 MCP 或仓库 `.codex/config.toml`。Codex OAuth token 和外部 API Key 都只用于宿主模型请求。

## Teamwork 跨平台外层沙盒

受限 Agent 在模型基座驱动下没有 Codex 内层沙盒可回退，因此 `read-only` 和 `workspace-write` 的每个命令、补丁进程都必须成功进入 Teamwork 外层沙盒；即使 `fail_closed` 配成 `false`，该驱动仍失败关闭。`danger-full-access` 继续表示管理员明确允许工具直接访问宿主环境。

受限 Agent 默认不再直接依赖 `codex exec --sandbox` 保护本地文件。Teamwork 先根据 Agent 的文件与网络权限生成本轮权限档案，再调用当前 `runtime.codex_binary` 提供的 `codex sandbox` 建立操作系统级外层沙盒：macOS 使用 Seatbelt，Linux 和 WSL 使用 Linux sandbox，原生 Windows 使用 Windows sandbox。外层沙盒建立成功后，内层 `codex exec` 才关闭自己的重复沙盒，避免 Codex 对 `.git` 的额外保护阻止本次独立 clone 执行正常 Git 写操作。

```yaml
runtime:
  managed_sandbox:
    enabled: true
    fail_closed: true

agents:
  general-reviewer:
    # 允许写本次运行 clone、它自己的 .git 和系统临时目录。
    sandbox: workspace-write
    # 文件权限与命令联网分别控制。
    network_access: true
    # 留空表示允许普通网络；也可以只允许指定域名。
    network_domains: [api.github.com, github.com]
```

`read-only` 使用只读外层档案；`workspace-write` 允许写当前独立运行 clone（含它自己的 `.git`）和 Codex 权限档案定义的系统临时目录，后者承载每轮临时 HOME 与工具缓存；基础仓库和真实 HOME 不会因此变成可写。`danger-full-access` 会绕过受限外层沙盒，属于明确的高风险配置。网络关闭和普通联网由外层档案执行；域名白名单非空时，Teamwork 还会显式启用 Codex 网络代理，确保规则不只是配置声明。Provider Token 默认进入 Codex 与工具环境，管理员明确关闭“进入进程”时移除。

sub-agent 和托管评论都不需要为此获得配置文件或数据库权限。Teamwork 会在外层沙盒内启动一个只暴露 `invoke_agent` 与 `publish_comment` 的最小 MCP 代理，并通过每次运行独有的临时文件通道把请求交给沙盒外 Broker；Broker 继续执行白名单、写作用域、源版本代次、幂等和并发校验。`publish_comment` 只接收完整正文，仓库、PR/MR、Agent 槽位和源版本代次全部来自服务签发的可信上下文。沙盒只获准访问该次通道，不能读取 `config.yaml`、SQLite、基础仓库或其他 Agent 工作区；Provider Token 默认作为脱敏环境变量进入 Agent 和 sub-agent 进程，但不会进入 Prompt，管理员可以关闭进程暴露。通道及其随机令牌会在本轮结束后删除。取消、超时、`stop` 和 `restart` 会同时收尾 Codex、Broker 及仍在运行的 sub-agent。

Agent 详情页可以开启“按源版本托管顶层评论”。开启后必须同时声明 `change_request` 写作用域，并保存一个不会随 Agent 重命名变化的 `managed_comment_slot`。通常，同一 Agent、同一 PR/MR、同一源版本代次维护一条顶层评论：目标分支变化但源分支未变时更新原评论；源分支新增提交或 force-push 时创建下一代评论。GitLab 的审批或撤销审批触发审核时，为该事件追加一条评论；重试或手动重放同一事件只更新它自己的评论。人工删除评论不会被后台立即补回，只有该 Agent 下一次实际调用 `publish_comment` 时才会重新创建。关闭开关也不会删除历史评论。

可同时开启“附加模型签名”。Teamwork 会读取本轮 Agent 启动时固化的模型快照，在 `publish_comment` 正文末尾自动追加模型名称和推理强度。GitHub 和 GitLab 评论只展示模型 ID 中第一个 `/` 前的部分，例如 `gpt-6.2-sol/vendor-a/channel-1` 显示为 `gpt-6.2-sol (high)`。配置、请求和运行日志保留完整 ID。无法解析具体模型时，签名会提示使用账号默认模型且未记录型号。签名不依赖 Prompt，也不会附加到没有模型运行的 Preflight / CI 评论。

签名开关旁可选择「中文 / English / 双语」，默认中文，对应 Agent 配置 `managed_comment_model_signature_language: zh / en / bilingual`。前缀分别为 `模型：`、`Model: `、`模型 / Model: `，未知模型提示也按所选语言显示，模型名称和推理强度不翻译、不重复。此配置与 Prompt 语言独立，只影响下一次实际发布或更新的签名，不会自动修改历史评论；关闭签名或托管评论时保留语言选项。

`fail_closed: true` 是默认值。若当前平台不受支持、Codex CLI 版本没有 `codex sandbox --permission-profile`，或能力检查失败，运行会在模型启动前失败并写入诊断日志。只有显式改成 `false` 时，Codex CLI 驱动才回退到自己的同级内层沙盒；受限 Agent 永远不会自动回退为完全访问。权限档案目前是 Codex Beta 能力，可以在“全局配置与环境”页面查看当前平台、后端和能力状态，升级 Codex CLI 后应重新检查该诊断。

### Windows 沙盒内 Git HTTPS

Windows 沙盒账户不一定能执行服务进程的 Python。Teamwork 在创建工作区前检测当前服务账户已有的 `.cache/codex-runtimes/*/dependencies/python/python.exe`（优先主运行时），再尝试服务 Python；只有真实沙盒内的隔离标准库探针通过才会选用。也可在 UI「全局配置与环境 → Teamwork 外层沙盒」或 `runtime.managed_sandbox.python_binary` 指定解释器路径，显式路径不可用时不会悄悄换用其他安装。不自动下载、安装或修改系统 ACL。

选定 Python 供本轮启动桥、askpass 与标准库独立 MCP proxy 使用，代理无需安装本项目或 `mcp`；宿主服务及沙盒外 Broker 仍使用原解释器。就绪日志记录选定路径、来源和依赖目录。若所有候选均不可执行，返回 `sandbox_python_unavailable`，不创建运行工作区，也不重复克隆；探针超时仍允许重试。服务 Python 出现 `CreateProcessAsUserW failed: 5` 不代表 GitHub Token 失效。

Windows 外层 `codex sandbox` 使用服务宿主目录环境；`CODEX_HOME` 按 `runtime.codex_home`、服务进程原始 `CODEX_HOME`、宿主 `.codex` 选择。内层通过沙盒内启动桥恢复 Agent 的临时目录，避免临时 `CODEX_HOME` 干扰外层沙盒 ACL。预检、准备步骤、工具和完整 CLI 共用此机制；准备步骤和模型工具使用空临时 Codex home，完整 CLI 保留原有临时登录快照。启动桥只传递目录字段，不复制凭据到脚本或命令参数，不覆盖沙盒注入的网络代理，也不为内层额外授权宿主 `.codex`。

Windows 托管沙盒运行会追加本轮 Git 配置 `http.sslBackend=openssl`、`http.sslVerify=true`，避开受限账户下可能无法初始化的 Schannel TLS 上下文；不修改宿主 Git 配置，不关闭证书校验，不取消网络代理或域名白名单。需要 Git for Windows 提供 OpenSSL 后端；使用企业自签证书时，需配置可被沙盒读取的可信 CA，例如 `GIT_SSL_CAINFO`。

工作区创建者与沙盒用户不一致时，Git 可能拒绝访问并报告 `detected dubious ownership`。Teamwork 在工作区创建或继承校验完成后，通过本轮进程环境先重置 `safe.directory` 列表，再只信任当前运行目录的规范化绝对路径。准备步骤和后续 Git 命令统一继承，不依赖临时 HOME，不写全局配置，也不修改 owner 或 ACL；不会添加 `*` 或整个工作区根目录的信任。子 Agent 按自己的实际工作区重新生成配置。运行日志记录精确信任目录；仍有所有权错误时显示 `sandbox_git_ownership_mismatch` 并停止确定性重试，不误报为 HTTPS 或 Token 失败。

仓库 Token 只有在原有“进入进程”权限允许时才交给工具；执行器在准备步骤前创建本轮独立 Git 运行目录，仅将其中 `git-askpass/` helper 目录作为精确可写根，兼容 Windows 新建目录的沙盒 ACL；Python 运行依赖保持只读。沙盒外 MCP Broker 使用独立宿主环境和凭据文件，不能执行这份可写 helper。成功、失败或取消后均清理本轮目录。不会把 Token 写入 URL、命令参数或 helper 文件，也不会借此放开整个宿主临时目录。

模型启动前使用相同沙盒、实际工具环境执行无密钥 helper 自检及 `git ls-remote origin HEAD`，时间线显示配置的 TLS 后端、Git 路径、远端主机、HEAD SHA 和脱敏错误。禁网、SSH 或无 origin 的运行跳过联网探测。探测通过仅说明远端读取可用，不保证 push 权限或之后的网络始终可用。

有明确 Git 来源的 Schannel、OpenSSL、证书、helper 和认证错误使用 `sandbox_git_*` 错误码阻断运行，停止确定性错误的整体重试，修正后可手动触发；临时探测超时仍保留重试资格。模型工具与完整 CLI 都检查已完成 Git 命令的错误；内嵌子 Agent 向父 Agent 传播此类故障。普通冲突、分支不存在等结果仍交给 Agent 处理。curl 等非 Git 命令的 TLS/HTTP 错误不能仅因关键字相同而触发 Git 专用终止逻辑；来源含混的复合命令保留普通失败语义。

### Windows 沙盒内 curl HTTPS

通常不需要用户安装 OpenSSL 或填写 curl 路径，也不新增 HTTP 工具。Windows 后台服务启动后自动检查已有兼容 curl；缺少程序或只有不兼容的 TLS 后端时，从 curl 官方下载项目固定版本，校验 SHA-256 后放入数据库目录旁的 `runtimes/curl` 缓存。默认 SQLite 位于 `data/` 时，缓存即 `data/runtimes/curl/`。后续启动复用并验证缓存，不在每轮 Agent 运行时下载。安装目录继承缓存根目录权限；旧版本缓存若因私有目录权限被沙盒拒绝执行，服务会从已校验的本地安装包自动重建一次并重新验证，无需用户手动修改目录权限。当前固定分发为官方 `8.22.0_1` x64 / ARM64 构建，包含静态 LibreSSL 和 CA 文件；版本与摘要随项目代码审核更新，不自动追踪 latest。

初始化异步执行，管理页面和仓库扫描不等待下载；首次事件分发和定时任务最多等待本次 90 秒准备结束。下载或执行验证失败后，管理服务仍可使用，也不阻断无需 curl 的 Agent。可在「全局配置与环境 → Windows HTTPS 运行环境」查看状态、路径及具体原因，点击“重新检查并准备”重试；配置尚未保存的改动不会用于准备。手动路径和 `runtime.managed_sandbox.curl_auto_prepare: false` 位于高级配置；指定 `curl_binary` 后只验证该路径，不会悄悄下载或替换。自动化 CLI 单次运行不负责部署准备。

离线部署在可联网电脑下载状态页链接对应的官方 ZIP，原样复制到页面显示的 `downloads` 路径，再点击“重新检查并准备”或重启服务。无需解压、修改 PATH 或单独安装 OpenSSL；离线包使用相同的固定摘要校验。损坏归档或缓存被隔离为 `.invalid-*` 副本保留，不静默执行。在线下载继续验证服务器证书、使用服务进程代理，不附带 GitHub/模型 Token；企业代理与自签 CA 仍需按企业网络要求配置。

启动阶段只在禁网的真实沙盒中验证 curl 程序能执行、启用的 TLS 后端兼容且支持 HTTPS，不把“程序就绪”当成“仓库网络可达”。Windows 托管 Agent 优先发现经过完整性验证的项目缓存，其次发现服务账户 Git for Windows / 绝对 PATH 目录中的 curl；启用联网且平台地址是 HTTPS 时，再在当前 Agent 网络策略下探测平台根地址。探针不附带业务 Token，不扩大域名白名单，也不在宿主补发请求。HTTP 401/403 等响应仍能证明 TLS 连接完成，但不代表业务接口认证通过。

选定后仅在本轮 Agent PATH 中优先使用该版本，并设置 `CURL_SSL_BACKEND=openssl`；这个变量只对编译时包含 OpenSSL 系列后端的版本有效，不能修复 Schannel-only curl。保留现有代理、`CURL_CA_BUNDLE`、`SSL_CERT_FILE`、`SSL_CERT_DIR`；没有显式 CA 时使用选定分发或 Git 随附的 CA 文件。企业 CA 需要自行配置为沙盒可读取的路径，不能使用 `-k` 绕过校验。不修改系统 curl、全局 PATH、系统 ACL，macOS/Linux 和完全访问 Agent 不变。

日志 `run.curl_ready` 记录程序、来源、后端及 HTTPS 探测状态；`run.curl_unavailable` 用告警样式提供诊断，不冒充 Git 致命失败。程序已通过版本检查但本轮 HTTPS 请求失败时，保留选定程序并记录 `run.curl_warning`，提示检查网络、代理、CA 或域名权限，不再误导用户重装 OpenSSL。兼容程序不可用时，Agent 仍可通过现有命令工具使用已验证的 Python 和 `urllib.request`，但仍需遵守 CA、代理与网络权限。

内嵌工具只在本次 PowerShell 进程中将 `curl` 别名指向选定程序；完整 CLI 的运行提示要求使用 `curl.exe` 或选定绝对路径，避开 Windows PowerShell 的 `Invoke-WebRequest` 别名。写死 `System32\\curl.exe` 的命令不会被改写或重放。普通 curl Schannel 失败附带恢复提示或记录 `run.http_tls_unavailable`，不再伪装成 Git HTTPS 失败。

真实 Windows curl 验收需要显式联网授权：设置 `$env:TEAMWORK_TEST_WINDOWS_CURL = "1"`，执行 `python -m pytest -v tests/test_sandbox_curl.py::test_real_windows_sandbox_curl_https`，结束后执行 `Remove-Item Env:TEAMWORK_TEST_WINDOWS_CURL`。可选用 `TEAMWORK_TEST_SANDBOX_CURL` 指定 curl 路径，Codex/Python 路径使用下文同名验收变量。该用例不调用模型、不传业务 Token，只访问 `https://api.github.com/`；自动 CI 默认跳过，启用后缺少兼容运行时必须失败。

自动下载安装的独立 Windows 验收：设置 `$env:TEAMWORK_TEST_WINDOWS_CURL_PREPARE = "1"`，执行 `python -m pytest -v tests/test_curl_runtime.py::test_real_windows_managed_curl_prepare`，结束后移除该环境变量。该用例会从官方地址下载固定包到测试临时缓存，并在真实沙盒中验证程序可执行，不调用模型、不传业务 Token。日常部署无需运行这些测试；它们用于验收真实沙盒 ACL，不能由普通 CI 的模拟探针替代。

普通 CI 覆盖环境传递、真实启动桥与进程树回收，不代表真实 Windows 沙盒 ACL 验收。在已安装并初始化 Codex 沙盒的 Windows 部署机，可显式执行以下独立验收；使用虚拟 Token，不调用模型或 GitHub。启用后缺少 Codex、沙盒能力或可执行 Python 会失败，不会跳过。它验证 Python、helper、虚拟凭据链路和独立 MCP 握手，实际远端 HTTPS 仍以运行日志 `run.git_https_ready` 为准。

```powershell
$env:TEAMWORK_TEST_WINDOWS_SANDBOX = "1"
# 可选：指定部署使用的 Codex CLI 绝对路径。
# $env:TEAMWORK_TEST_CODEX_BINARY = "C:\path\to\codex.exe"
# 可选：验证指定的沙盒 Python；留空使用自动发现。
# $env:TEAMWORK_TEST_SANDBOX_PYTHON = "C:\path\to\python.exe"
try {
    python -m pytest -v tests/test_sandbox_environment.py::test_real_windows_sandbox_askpass_and_credential_fill
} finally {
    Remove-Item Env:TEAMWORK_TEST_WINDOWS_SANDBOX
}
```

## GitHub / GitLab 本地 CI 门禁

通用引擎负责轮询 MR / PR、隔离检出、顺序执行、结果持久化、Commit Status 回写和 Agent 编排；接入仓库负责 CI 脚本、具体审核规则和平台合并门禁。仓库启用 CI 只是声明具备该能力，只有同时设置 `run_preflight: true` 的触发规则才会等待 Preflight 成功后启动 Review Agent。平台合并门禁只负责阻止不合格合并，不负责触发 CI；真正的触发器是持续运行的 `teamwork-review-agents` 服务。

事件 Agent 的上下文包含本轮 `local_preflight` 摘要：`passed` 附带源 SHA、运行 ID 和复用标记；`skipped` 说明规则未要求、仓库未启用或变更请求已关闭/合并。摘要不包含 CI 原始日志，子 Agent 继承同一可信状态。跳过不等于通过，旧调用没有摘要时也不能仅凭 Agent 启动推测 CI 成功；两者都不要求审核模型自行补跑本地门禁。

事件列表中 `processing` 统一显示为“处理中”，不只表示规则匹配，也可能正在准备工作区、执行本地 CI 或回写结果。同批次真正等待 CI 的事件在 CI 创建或复用时立即建立关联，具体阶段、步骤和输出可在事件详情中查看；未匹配规则或仅直接运行 Agent 的事件不会被额外挂到 CI。CI 失败、超时等终态仍单独显示，门禁未通过不会启动受该 CI 约束的 Agent。

开启 `publish_failure_comment` 后，Preflight 以 `status_context` 作为独立槽位，并且同一 PR 只保留一条活动失败评论：每次真实 CI 再次失败或超时时先删除旧评论，再在时间线底部创建本轮评论；相同 CI 结果被多个事件复用时不反复刷新，映射缺失时才补建；当前最新源版本成功后会删除该槽位全部历史失败评论。Agent 托管评论仍按源版本代次保留审核历史，不受该策略影响。

![本地 CI 的配置、触发与状态回写流程](docs/assets/local-ci-review-agent-flow.png)

GitHub 本地 CI 通过时回写状态，清理活动失败评论和该 PR 已登记的 CI 日志分卷。失败或超时后，后台将脱敏的完整日志上传到 PR 的 Artifacts 页。每卷 HTML 最多 7 MiB，先计算卷数再均分，新报告发布完成后自动清理旧卷。开启失败评论时，同一条评论直接显示末尾输出，随后补充各卷链接、折叠的开启说明和可选诊断。GitLab 仍使用项目日志附件。详见[日志与访问方式](docs/preflight-ci.md#完整日志与访问方式)。

配置分为以下三部分：

| 位置 | 必需内容 | 作用 |
| --- | --- | --- |
| 接入仓库 | CI 脚本，例如 `ci/preflight.sh` | 安装依赖、编译、测试和构建；脚本随 PR Head 一起检出并执行 |
| Teamwork 配置 | `repositories[].preflight`、Review Agent 和触发规则 | 指定扫描仓库、CI 命令、超时、状态名称以及成功后启动的 Agent |
| 平台仓库设置 | GitHub Ruleset 或 GitLab 合并请求的流水线门禁 | 将本地 CI 结果纳入平台合并条件 |

下面是完整的最小配置。Prompt 可以继续放在本仓库，通过 `TEAMWORK_REVIEW_AGENTS_ROOT` 引用，不需要复制到接入仓库；启动服务前必须把该环境变量设置为本仓库的绝对路径：

```yaml
scanner:
  interval_seconds: 300
  # 即使为 false，启用 Preflight 的仓库也会自动产生首次 discovered 事件。
  emit_initial_events: false

repositories:
  - id: example-github
    provider: github-main
    project: owner/repository
    workspace: ./workspaces/example-github
    preflight:
      enabled: true
      # 按仓库共享多语言依赖下载缓存，不按分支重复下载。
      cache_enabled: true
      # 可选：失败时维护一条 MR / PR 评论，后续通过后自动删除；默认关闭。
      publish_failure_comment: false
      status_context: teamwork/local-ci
      timeout_seconds: 1800
      max_output_bytes: 1000000
      steps:
        - name: repository-ci
          command: [bash, ci/preflight.sh]

agents:
  general-reviewer:
    prompt_file: "${TEAMWORK_REVIEW_AGENTS_ROOT}/prompts/general-review.md"
    sandbox: read-only
    timeout_seconds: 1800
    write_scopes: []
    allowed_sub_agents: []

rules:
  - name: example-general-review
    events:
      - change_request.discovered
      - change_request.commits_changed
      - change_request.reopened
      - change_request.draft_changed
    agents: [general-reviewer]
    repositories: [example-github]
    conditions:
      state: opened
      draft: false
    # 仓库未启用或未配置 CI 时不报错，直接运行 Agent。
    run_preflight: true
    enabled: true
```

可写 Agent 建议启用每次运行独立的临时 HOME，避免仓库程序把缓存、工具配置或测试产物写进服务账号真实的 `~/`：

```yaml
agents:
  general-reviewer:
    sandbox: workspace-write
    home_mode: temporary
```

`home_mode: temporary` 是通用运行隔离，不需要随仓库配置 `BOX_AGENT_HOME`、`UV_HOME` 等项目专用变量。根 Agent 和 sub-agent 每次运行各自创建临时 HOME，并在成功、失败、取消或超时后清理；服务异常退出遗留的目录会在后续启动执行器时回收。真实 `CODEX_HOME` 继续显式传入，已有的 `gh`、`glab`、Git 全局配置和 SSH Agent 只桥接必要入口，不会复制整个用户目录、私钥或其他凭据。macOS 会额外把临时 HOME 的 `Library/Keychains` 链接到当前系统用户的钥匙串目录，使 `gh` 在 HOME 隔离后仍能使用原有 Keychain 登录态；任务清理只删除链接，不会删除真实钥匙串。该过程不会生成 `GH_TOKEN`；Provider Token 默认按当前仓库解析并注入 Agent 进程，优先于桥接的 CLI 登录态，关闭“进入进程”时才不注入。只读 Agent 不能选择临时 HOME；`danger-full-access` 仅改变默认 HOME，并不形成文件系统安全边界。

接入仓库中的 `ci/preflight.sh` 应当是可独立运行、首个错误即退出的确定性脚本，例如：

```bash
#!/usr/bin/env bash
set -euo pipefail

uv sync --frozen --all-extras
uv run python -m compileall -q your_package
uv run pytest tests/ -q --tb=short
uv build
```

GitHub 可在 Ruleset 中添加与 `status_context` 同名的 Required Status Check。GitLab 优先将[同名外部作业](https://docs.gitlab.com/ci/ci_cd_for_external_repos/external_commit_statuses/)写入 MR 当前展示、且 SHA 与本次源提交一致的 MR 流水线；不存在匹配项时才回退到源项目的分支流水线，不会把旧结果写到新提交或拟合并提交上。每次本地 CI 固定并持久化所选流水线的项目、引用和 ID，依次回写 `pending → running → success/failed`，取消时回写 `canceled`；终态补发也不会切换流水线或重跑已完成的命令。GitHub 继续把运行阶段映射为原生 `pending`。

GitHub 的状态入口先指向 PR，日志发布完成后优先指向包含日志入口的失败评论。关闭失败评论时，状态直接指向 PR Artifact。GitLab 的附件上传成功后会补充原生附件链接。平台链接无需 Teamwork 管理员权限。

GitLab 若要用它阻止合并，请按项目需求启用[“Pipelines must succeed”](https://docs.gitlab.com/user/project/merge_requests/auto_merge/#require-a-successful-pipeline-for-merge)；同一提交存在分支、MR 双流水线时，本地 CI 只影响固定选中的那条。升级后新运行生效，不改写已完成历史运行的归属。然后校验配置并启动服务：

```bash
# 指向包含 prompts/general-review.md 的 Teamwork Review Agents 仓库。
export TEAMWORK_REVIEW_AGENTS_ROOT=/path/to/teamwork_review_agents

teamwork-review-agents validate -c /path/to/review.config.yaml
teamwork-review-agents start -c /path/to/review.config.yaml

# 调试时可以立即执行一轮，不等待扫描间隔。
teamwork-review-agents scan-once -c /path/to/review.config.yaml
```

Preflight 在临时 detached worktree 中校验准确的 MR / PR Head SHA，不修改基础仓库或 Agent 运行工作区。启用的仓库会在首次发现 MR / PR 时自动产生 `change_request.discovered` 事件，不受全局开关影响。同一仓库、MR / PR、Head SHA 和配置版本只运行一次。规则要求 CI、仓库启用 CI 且变更请求当前打开时，代码失败或超时只阻断该类规则；未选择 CI 的规则不等待门禁。仓库没有配置 CI，或变更请求已关闭、合并时，规则会跳过 CI 并直接启动 Agent。Git、进程启动或首次状态发布等基础设施错误沿用要求 CI 的事件重试；本地命令已有终态后，平台回写失败只补发状态，不会重新执行命令。

默认启用的 `cache_enabled` 会为每个仓库建立稳定缓存根目录，并把 uv、pip、Poetry、PDM、npm/pnpm/Yarn、Bun、Cargo、Go、Maven、Gradle、NuGet、Composer、Playwright、Puppeteer 和 Deno 等常见缓存定向到该目录。同一仓库跨分支、跨 PR 共享下载缓存，但临时 worktree、HOME 和安装产物仍按运行隔离。仓库详情中的“执行 CI / 预热缓存”会针对远端默认分支最新提交启动不限时、可取消的手动 CI；它不创建 MR / PR 事件、不触发 Agent，也不回写 Commit Status。运行概览、事件详情和运行与日志页使用同一个 CI 详情抽屉持续显示 Git 阶段、当前步骤与命令输出。

仓库详情和一键配置第 6 步支持 CI 独立环境变量、依赖快照预热和新提交自动取消旧 CI。快照默认关闭。源分支提交变化时默认取消旧版自动 CI，可在仓库中显式关闭。依赖安装可放在 `prepare_steps` 中，命中时只跳过安装，原有 `steps` 仍完整执行。CI 详情会显示各阶段耗时和快照命中情况。详见[依赖快照与通用提速](docs/preflight-ci.md#依赖快照与通用提速)。

共享电脑模式默认开启。至少 8 个逻辑核、整机 CPU 使用率低于 75% 且可用内存至少 3 GiB 时最多并行 2 条 CI 命令，否则限 1 条。仓库脚本内部的测试进程数保持原设置。执行记录、事件详情和 CI 详情会显示每次 CI 命令及其子进程的驻留内存峰值。单脚本仓库可选配运行环境缓存，CI 详情会按日志标题展示脚本内部耗时。详见[共享电脑与运行环境缓存](docs/preflight-ci.md#共享电脑与运行环境缓存)。

本地 CI 默认串行执行。在仓库详情或一键配置第 6 步打开「并行执行检查」后，为可独立运行的步骤选择「准备完成即可运行」，其他步骤可指定必须先通过的检查。支持快速失败、单次和全局并发上限。配置示例见[并行检查与前置步骤](docs/preflight-ci.md#并行检查与前置步骤)。

可选的 `publish_failure_comment` 默认关闭。开启后，自动 MR / PR CI 首次失败会创建一条包含 Head SHA、失败步骤、退出码和有界末尾输出的评论；新的真实失败先删除旧评论，再在时间线底部创建最新评论，同时始终只保留一条活动失败评论。缓存复用失败不会反复刷新评论，当前最新源版本通过时删除全部历史代次失败评论且不发布成功评论。手动仓库 CI 没有关联 PR，因此始终不评论。评论回写异常只记录在 CI 日志中，不会改变真实 CI 结论。

每个 CI 步骤本质上是一条“执行程序 + 参数数组”，不是隐式拼接的一整段 Bash。简单检查可直接配置为 `python -m pytest`、`npm test` 等参数数组；复杂流程建议由目标仓库维护 `ci/preflight.sh`，再配置 `bash ci/preflight.sh`。仓库页提供相同的结构化步骤编辑器。

上传 GitHub PR Artifact 需要 [Pull requests 写权限](https://docs.github.com/en/rest/pulls/artifacts)。Provider Token 需要读取 MR / PR 和写 Commit Status 的权限；开启失败评论时，还需要创建、更新和删除 GitHub PR Issue Comment 或 GitLab MR Note 的权限。CI 子进程只隐式继承工具所需的基础环境，`HOME` 会替换成一次性空目录；Provider Token 默认加入 CI 环境，管理员关闭对应变量的“进入进程”后才移除。CI 中的原生 Git 也会使用本轮临时 askpass 凭证。Codex/OpenAI 模型凭据始终不会通过该开关进入 CI。具体步骤、工具安装和目标仓库脚本由接入仓库维护。

Preflight 的临时 worktree 和环境过滤不是容器或操作系统级安全边界。本方案的威胁模型是可信内部成员提交的 PR，建议使用专门的 WSL 用户运行服务，不在该账号下保存无关凭据。若未来需要检查 fork 或其他不可信代码，应先把执行器迁移到独立容器或虚拟机，并限制文件系统、进程和网络访问。

## 常用命令

```bash
teamwork-review-agents validate
teamwork-review-agents start
teamwork-review-agents restart
teamwork-review-agents stop
teamwork-review-agents run
teamwork-review-agents scan-once
teamwork-review-agents scan-once --dry-run
teamwork-review-agents runs --limit 20
```

默认读取当前目录的 `config.yaml`。其他配置文件使用 `-c /path/to/config.yaml`。

`stop` 会先持久化取消所有排队中、准备中和执行中的 Agent，并等待 Codex CLI
及其子命令退出；超过收尾时限后会按进程身份快照强制清理残留后代进程。
`restart` 复用同一停止流程，确认旧 Agent/Codex 已退出后才启动新服务，避免重启后
旧 Codex 继续消耗 Token。管理界面的“取消运行”也会递归取消该根 Agent 的
sub-agent，并终止对应 Codex 进程树。两类取消的业务语义不同：管理界面主动取消
属于终态，不会自动重试；`stop` / `restart` 引起的服务中断会把关联事件重新入队，
抵消本轮事件领取次数，并在新服务中复用同一幂等运行记录继续执行，不占用业务失败
重试额度。旧版本因重启取消而形成的特征化失败记录会在首次升级数据库时一次性恢复。

## 文档导航

| 文档 | 用途 |
| --- | --- |
| [`docs/README.md`](docs/README.md) | 完整文档导航与更新路由 |
| [`config_example.yaml`](config_example.yaml) | 完整配置字段和默认值 |
| [`docs/first-time-setup.md`](docs/first-time-setup.md) | 首次启动后的管理界面图文配置流程 |
| [`docs/platform-cli-auth.md`](docs/platform-cli-auth.md) | 配置并验证本机 `gh` / `glab` 登录 |
| [`docs/preflight-ci.md`](docs/preflight-ci.md) | GitHub / GitLab Preflight 的执行、幂等与安全边界 |
| [`docs/operations.md`](docs/operations.md) | 部署、权限、启停和排障 |
| [`docs/architecture.md`](docs/architecture.md) | 架构、Agent 边界和数据流 |
| [`docs/design.md`](docs/design.md) | 精确实现语义 |
| [`docs/design-overview-change-request-multi-status-filter.md`](docs/design-overview-change-request-multi-status-filter.md) | 运行概览筛选与手动事件交互设计 |
| [`docs/design-managed-comment-model-signature.md`](docs/design-managed-comment-model-signature.md) | 托管评论模型签名设计 |
| [`docs/design-model-runtime-log-normalization.md`](docs/design-model-runtime-log-normalization.md) | 模型运行消息与日志归一化设计 |
| [`docs/design-managed-skill-authoring.md`](docs/design-managed-skill-authoring.md) | 受管 Skill 在线新建与编辑设计 |
| [`docs/design-skill-policies.md`](docs/design-skill-policies.md) | Skill 三态策略、独立配置与旧版本迁移 |
| [`docs/design-skill-discovery.md`](docs/design-skill-discovery.md) | Skill 清单、按需读取与审核必用项 |
| [`docs/design-combined-update-dependency-failure-continuation.md`](docs/design-combined-update-dependency-failure-continuation.md) | 组合更新中依赖失败后的文档续跑设计 |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | 本地开发、测试和前端联调 |
| [`docs/implementation-plan.md`](docs/implementation-plan.md) | 历史实施阶段和验收记录 |
| [`deploy/`](deploy/) | systemd / launchd 模板 |

管理界面默认只监听 `127.0.0.1`。对外监听时必须配置 `web.admin_token_env`。
