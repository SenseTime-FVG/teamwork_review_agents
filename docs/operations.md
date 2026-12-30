# 运维与排障

本文面向部署和维护 Teamwork Review Agents 的人员。完整字段见 [`config_example.yaml`](../config_example.yaml)，内部实现见 [`design.md`](design.md)。

## 1. 运行前提

- Linux、macOS、原生 Windows 或 WSL2；
- Python 3.11+、Git、Codex CLI；
- 目标仓库的 SSH Key 或 HTTPS 凭据；
- GitHub / GitLab Provider Token；
- Agent 需要平台写操作时，同一系统用户需完成 `gh` / `glab` 登录。

运行端、Git 凭据、Codex 登录和 CLI 登录都应属于同一系统用户。

### 升级前备份和清理预览

**首次启动新版服务就可能清理已有历史，单独回退程序不能恢复这些数据。** 默认保留普通事件 60 天、未触发事件 30 天，所有仓库合计最多 10,000 条，超过数量上限时未到期的终态事件也可能删除。已结束的关联运行随最后一个事件清理。独立 CI 和 Agent 分别保留 60 天或 5,000 条，日志另有 30 天期限。详见[保留配置与保护范围](../README.md#事件历史保留)。

1. 用旧版 `teamwork-review-agents stop -c config.yaml` 停止后台服务，确认没有其他进程写同一数据库。使用进程管理器的部署应先暂停自动拉起。确认 `database.path` 的实际位置，相对路径以配置文件所在目录为准。
2. 在受限目录中新建一份备份，保留旧版程序版本号和 `config.yaml`。下面以默认路径和 SQLite 命令行为例，使用未占用的备份文件名。备份可能包含历史配置、凭据与日志，请限制访问。

   ```sh
   sqlite3 -readonly data/teamwork-review-agents.db ".backup 'before-upgrade.db'"
   sqlite3 -readonly before-upgrade.db "PRAGMA integrity_check;"
   ```

3. 确认检查返回 `ok` 后，安装新版但暂不启动服务。运行 `teamwork-review-agents retention-preview -c config.yaml`。命令以只读方式打开原库，用 SQLite 备份在系统临时目录生成完整副本，只在副本中升级表结构并模拟一轮清理。请为整库和清理期间的临时写入预留磁盘空间。预览不访问平台，结束后移除副本。
4. 查看各项的 `before`、`would_remove` 和 `remaining`。事件、运行、日志分块、含输出的 CI 记录及含消息副本的 Agent 记录分开计数，包含级联删除，不能相加当作运行总数。需要保留更多历史时先调整配置并再次预览，然后启动服务。实际清理以运行时的时间和活动任务为准。
5. 如需恢复，停服并把当前数据库连同其 `-wal`、`-shm` 文件移到独立目录。还原旧版程序与配置，把校验过的备份复制到原数据库路径，检查文件权限后启动。备份后的新增历史不会自动合入。

GitHub 失败日志已从分段评论迁移到 PR Artifacts。升级前按[完整日志与访问方式](preflight-ci.md#完整日志与访问方式)确认实例支持该接口，并核对 Provider Token 是否具备上传与删除报告所需的 Pull requests 写权限；仅有原来的评论写权限不足。该权限与本地清理预览和保留策略无关。

## 2. 凭据边界

Agent 运行环境按“仓库 > Agent > 全局”解析。同名变量整项覆盖（值、来源、Secret 和暴露开关），不是逐字段合并；仓库配置为空或引用不到宿主机值时不会自动回退。系统运行变量始终由服务注入。子 Agent 使用自己的 Agent 配置与当前仓库配置，不继承父 Agent 的变量。

| 凭据 | 用途 | 是否传给 Codex |
| --- | --- | --- |
| Provider Token | 扫描 GitHub / GitLab API，并为 Agent、工具命令和仓库 CI 提供平台身份 | 默认进入进程，不进入 Prompt |
| Codex 登录 | 运行 `codex exec` | 由 Codex Home 管理 |
| `gh` / `glab` 登录 | 评论、推送、创建或合并 PR / MR | CLI 自行读取 |
| 管理员 Token | 保护管理 API | 否 |

后台扫描和平台 API 使用的 Provider Token 按仓库环境、全局环境、服务进程宿主机环境的顺序读取同名变量，不读取 Agent 配置。仓库层和全局层推荐使用 `from_system`，避免把真实值写入 `config.yaml`；某层已经配置但解析为空时不会向更宽权限层静默降级。

Provider Token 始终按 Secret 脱敏，Prompt 暴露默认关闭，进程暴露默认开启。Agent、工具命令和仓库 CI 因而可以读取当前仓库解析出的变量，`gh` / `glab` 会优先使用该身份；不需要时可关闭“进程”。开启 Prompt 暴露仍会让模型读取明文并要求额外确认。建议为每个仓库使用满足任务所需权限的独立 Token，并保留最小权限的本机 CLI 登录态作为后备。

## 3. Codex 运行时

`runtime.codex_home` 留空时，服务使用当前 `CODEX_HOME` 或 `~/.codex`。配置独立目录后，可在管理界面完成登录，并与桌面或终端 Codex 隔离。

常用检查：

- `runtime.codex_binary` 指向预期 CLI；
- `runtime.expected_codex_version` 与实际版本一致；
- 独立 Codex Home 已登录；
- 模型和推理参数已保存，而不是只停留在编辑状态。

## 4. 启停方式

| 命令 | 行为 |
| --- | --- |
| `teamwork-review-agents start` | 后台启动；健康接口确认新 PID 后才返回成功 |
| `teamwork-review-agents run` | 前台运行；适合调试和进程管理器 |
| `teamwork-review-agents stop` | POSIX 先请求优雅停止，Windows 终止受管进程树；等待 30 秒后仍未退出则强制结束 |
| `teamwork-review-agents restart` | 停止旧实例，确认退出后启动新实例 |
| `teamwork-review-agents scan-once` | 扫描、生成事件并等待 Agent 执行完成 |
| `teamwork-review-agents scan-once --dry-run` | 保存快照和事件，但不启动 Agent |
| `teamwork-review-agents runs --limit 20` | 查看最近运行 |

`start` / `restart` 在所有平台默认最多等待 30 秒完成启动确认，检查成功后立即返回。WSL 或较慢磁盘上的首次启动可加长等待：

```bash
teamwork-review-agents start --startup-timeout 60
teamwork-review-agents restart --startup-timeout 60
```

`--startup-timeout` 接受有限正数（单位秒，可带小数），只影响本次启动确认，不改变停止、Git 或 Agent 超时。健康检查绕过环境代理直连服务，不修改其他网络请求的代理设置。

启动和重启成功后会输出访问地址，例如监听 `0.0.0.0` 且配置管理员 Token 时：

```text
监听地址：0.0.0.0:8080
本机访问：http://127.0.0.1:8080
局域网访问候选（以实际网卡名称为准）：http://192.168.1.20:8080
认证方式：需要管理员 Token（本机与局域网相同）
```

上面的网卡和 IP 仅为示例；实际输出取自已启用网卡，不通过外网探测。多网卡分别列出，停用、回环和链路本地地址不作为局域网候选；检测失败时提示检查网卡，不影响启动。监听 `127.0.0.1` / `localhost` 时只显示本机地址，指定具体 IP 时只显示该地址；监听 `::` 时显示 IPv6 地址，不假设已同时开放 IPv4。前台 `run` / `serve` 就绪后同样输出，后台子进程的输出也写入后台日志。

这些地址只是候选，VPN、容器、WSL 网络隔离及防火墙可能影响访问；无需为了打印地址修改网络设置或开放额外端口。配置管理员 Token 后，本机和远程仍执行相同认证。

所有命令默认读取当前目录的 `config.yaml`。自定义配置必须始终传入同一路径：

```bash
teamwork-review-agents start -c /path/to/config.yaml
teamwork-review-agents restart -c /path/to/config.yaml
teamwork-review-agents stop -c /path/to/config.yaml
```

Windows PowerShell 使用 Windows 路径：

```powershell
teamwork-review-agents start -c C:\path\to\config.yaml
teamwork-review-agents restart -c C:\path\to\config.yaml
teamwork-review-agents stop -c C:\path\to\config.yaml
```

### 后端自动更新

`run`、`serve` 和 `start` 启动的服务默认检测服务包所在 Git 仓库的本地提交。首次启用需要在任务结束后重启旧服务一次。关闭「全局配置与环境」中的「后端自动更新」或将 `web.backend_auto_update` 设为 `false` 后保存即可停止监听。再次开启时会比较当前进程启动时的代码。

- 每 5 秒比较本地 `HEAD` 与启动版本中服务包内的 Python 路径和内容。提交、拉取或切换到不同的后端源码即可触发，无需推送。服务不会自动拉取。只改管理页、配置、文档或包外测试不会重启。
- 有待更新的提交时，包内 Python 源码需与提交一致。已暂存、未暂存和新增的 Python 文件都会阻止交接。等待期间再次编辑源码会恢复旧版调度，提交或撤回改动后重新检查。若要分多次提交尚未完成的后端代码，请先关闭自动更新。
- 无法读取 Git 或使用非 Git 安装时，服务继续运行，侧栏提示自动更新不可用。启动时无法获取版本的进程会以首次可读的提交为基准。
- 服务另起解释器检查语法、导入、配置及运行文件。校验失败会继续使用旧服务，修正并提交代码后重新检测。同一失败版本约一分钟后再试。
- 通过校验后暂停领取新批次。已开始的任务树、CI、登录及仓库操作可以继续，等待期间不会因更新超时被强制结束。排队的根任务保留到更新后执行。撤回改动或关闭开关会恢复调度。
- 空闲后短暂关闭写入口，随后重新启动解释器，继承当前配置路径、监听地址、端口和手动暂停状态。管理页自动重连，POSIX 上 PID 可保持不变。手动 `stop` 和 `restart` 仍按原有停止流程取消在途运行。
- 收到自动重启通知后，运行概览保留上次的统计和列表，统一提示正在等待恢复连接。30 秒内未恢复会显示重连超时并继续自动刷新。正常运行中的网络错误、认证失败和接口错误仍即时提示。
- 更新只检查已部署的代码。请限制安装目录的写权限，并在部署含依赖变更的版本前准备好环境。预检无法保证数据库迁移或端口重新绑定一定成功，启动失败时检查服务日志并修复后启动。

## 5. 运行文件

默认配置的运行文件位于 `config.yaml` 同目录的 `data/`：

- `teamwork-review-agents.pid`：进程身份；
- `teamwork-review-agents.lock`：单实例锁；
- `teamwork-review-agents.log`：后台标准输出和错误；
- SQLite 数据库：快照、事件、运行和 Agent 日志；
- `worktrees/`：每次 Agent 的临时工作区。

自定义配置文件会使用带配置名和短哈希的文件名前缀，避免相互覆盖。

服务运行时不要移动或删除 SQLite 数据库及其 `-wal`、`-shm` 文件。

## 6. 生产部署

生产环境建议让进程管理器执行前台命令：

```bash
teamwork-review-agents run -c /path/to/config.yaml
```

模板：

- [systemd](../deploy/teamwork-review-agents.service)
- [launchd](../deploy/com.teamwork.review-agents.plist)

systemd 与 launchd 模板不适用于 Windows。Windows 可让服务管理器或任务计划程序执行：

```powershell
teamwork-review-agents run -c C:\path\to\config.yaml
```

确保服务用户拥有配置、数据库、基础仓库和临时 Git 工作区目录权限，并能读取所需的 Codex、Git、SSH、`gh` 或 `glab` 凭据。

## 7. 扫描语义

- 服务启动后立即扫描，之后按 `scanner.interval_seconds` 运行。
- 首次扫描只回看一个扫描周期；更早的 PR / MR 只建立快照。
- `scanner.emit_initial_events` 只控制是否额外产生 `change_request.discovered`。
- dry-run 生成的待处理事件会在后续普通运行中继续处理。
- GitHub Timeline 可恢复部分扫描间隔内的离散动作；GitLab 主要依赖快照差异。
- `deduplicate_per_scan: true` 只合并同轮 Agent 调度，不删除原始事件。
- `deduplicate_per_scan: across_scans` 会合并同一 MR / PR 的排队事件，并在 CI 通过后复查。若显示“CI 通过 · 审核已去重”，可在事件详情查看跳过的规则及保留的 CI 记录。

管理界面中的“已扫描 PR / MR”来自快照，“变化事件”来自状态变化，两者不是同一个计数。

## 8. Agent 隔离与清理

每次根 Agent 默认使用独立 Git 工作区：声明 `workspace` 写操作的 Agent 使用本地 clone，只读 Agent 使用 detached worktree。声明 `workspace` 写操作后，同一源分支串行；声明 `change_request` 写操作后，同一 PR / MR 串行。

成功、失败、超时或取消的任务都会在整棵父子任务树结束后清理 clone/worktree，未提交文件和未推送提交也会删除。所需成果必须在结束前推送；运行记录、日志、最终消息及已发布的远端分支和 PR 保持不变。共享父目录与独立子目录都由最后结束的任务再次检查，不会删除活动子 Agent 的工作区。

崩溃、删除失败、锁占用或归属无法确认时保留标记并记录原因，作为异常残留处理。异常残留及旧工作区的兜底期限由 `runtime.worktree_retention_days` 控制，默认 7 天。`runtime.workspace_cleanup` 默认每天 06:00 独立检查，关闭定时清理不关闭任务结束清理。使用后台电脑本地时间；服务启动不立即清理历史目录，停机错过的计划不补跑。

在“全局配置与环境”的“配置历史”上方，可通过“工作区与依赖缓存清理”卡片配置固定间隔（每 N 小时/天）、每小时指定分钟、每天或每周指定时刻，以及两类保留天数。沿用页面“编辑配置/保存/取消”，保存不会立即删除。卡片展示最近与下次检查、已清理数量、释放空间估算和跳过/失败详情。缩短保留期会影响已有目录，超过保留期的未提交修改也可能被删除，请提前保存成果。

工作区清理只处理数据库目录旁 `worktrees/<仓库标识>/<run_id>` 中已核验归属的目录。活动父子任务及共享目录、锁占用、归属不明、目录链接和迁移中的目录会跳过；权限或文件占用失败会保留原因。停用或删除配置的仓库仍可回收可信旧 clone；无法确认基础仓库的 linked worktree 保留供人工处理。清理后同步更新运行工作区状态及日志。

同一计划独立处理 `preflight-cache/<仓库身份>` 的闲置下载缓存与依赖快照。`runtime.dependency_cache_retention_days` 默认 7 天，按任务最后实际使用时间计算，不按包文件创建时间判断。Agent、两种 CI 和工作区预热持共享使用锁，清理只尝试独占锁，活动任务保护与删除前复核同时生效；无标记旧缓存首次检查只登记并给予完整保护期。清理卡片可配置独立保留期，分别查看两类目录的数量、回收空间和失败/跳过原因。基础仓库、凭据、数据库和运行历史不会清除；缓存删除后可重新下载，但下一次准备可能变慢。详情见[缓存清理设计](design-dependency-cache-cleanup.md)。

`timeout_seconds` 控制总时长，`agent_idle_timeout_seconds` 控制连续无 JSONL 进展时长。管理界面可以取消排队中或执行中的任务。

模型基座和外部 Provider 的单次请求独立监督无响应时限，沿用 Agent 的 idle 配置；请求固定最长耗时对 Codex 使用 Agent 的 `timeout_seconds`，对外部 Provider 取 Agent 与 Provider `request_timeout_seconds` 的较小值。真实响应事件只刷新无响应计时，不延长固定期限。CLI 版本升级探测沿用自身有界等待，不按上游无响应处理。请求超时优先切换已有备用候选；后续候选不可用时，同一轮最多额外重试一次，耗尽后终止且不从头重跑工具。原有轮数、子 Agent/诊断总时限和取消约束继续生效。

运行消息记录 Provider 排队、CLI/认证准备、等待 HTTP 响应头、读取响应、首个模型事件及请求完成/超时，并附实际耗时、HTTP 状态及可用的上游请求 ID。阶段诊断不包含请求正文或凭据，也不计作模型进展。界面按错误码区分运行无进展、模型请求、远端 CI 等待和总时限超时；单次请求超时提示不代表整轮已经终止，应结合后续回退或最终状态查看。

## 9. 文件权限与联网

`sandbox` 控制本地文件权限，`network_access` 控制 `workspace-write` 命令联网，二者独立。

```yaml
agents:
  reviewer:
    sandbox: workspace-write
    network_access: true
    network_domains:
      - api.github.com
      - "*.github.com"
```

- `network_domains` 为空：允许访问公开网络；
- 非空：只允许精确域名或受支持的通配域名；
- `read-only` 不能通过该开关开放命令联网；
- `danger-full-access` 不受域名白名单可靠隔离。

Teamwork 默认关闭用户 Codex 配置中的 MCP Server，只保留应用托管的 `invoke_agent` 网关。确有需要时使用 `runtime.allowed_user_mcp_servers` 显式放行。

## 10. 管理界面认证

监听 `127.0.0.1` 时可不配置 Token。对外监听必须设置：

```yaml
web:
  host: 0.0.0.0
  port: 8080
  admin_token_env: TEAMWORK_ADMIN_TOKEN
```

```bash
export TEAMWORK_ADMIN_TOKEN='高强度随机值'
teamwork-review-agents run
```

在管理界面输入同一 Token。除 `/api/health` 外，管理 API 都会校验它。

## 11. 排障

| 现象 | 检查 |
| --- | --- |
| `start` 失败 | 查看 `data/teamwork-review-agents.log`；检查端口和配置校验输出 |
| 启动确认超时 | 查看“最后启动检查”：PID 文件未就绪时检查启动耗时和目录权限；健康接口无法连接时检查监听地址与端口；确认只是启动慢时用 `--startup-timeout 60` |
| 健康接口不是当前 PID | 执行 `stop` 或 `restart`；不要按端口直接杀进程 |
| PID 或锁文件丢失 | `stop` / `restart` 会按配置路径发现托管进程 |
| 仓库没有被扫描 | 检查 Provider Token、仓库 `enabled`、远端项目和 API 地址 |
| 一键配置 API 通过、Git 失败 | 查看 Git 检查的脱敏错误：`cannot exec` 检查临时凭据程序，`Authentication failed` 检查仓库代码读取权限，TLS/超时检查服务账号网络；API 能读仓库信息不等于 Git 能拉代码 |
| 有事件但没有 Agent | 检查规则 `enabled`、事件名、仓库和条件 |
| Agent 无法访问平台 | 用服务用户执行 `gh auth status` / `glab auth status`，再检查 `network_access` |
| Codex 立即失败 | 检查 CLI 路径、Codex Home 登录和期望版本 |
| Agent 超时 | 查看运行消息，区分总超时和无进展超时 |
| 临时 Git 工作区未删除 | 查看工作区状态和保留原因，不要直接删除仍在使用的目录 |

无法判断时，先保留数据库和临时 Git 工作区，再从管理界面的运行详情、后台日志和健康接口定位问题。

日志先显示 `Uvicorn running`，随后在启动确认超时后显示 `Shutting down`，可能是后台启动器未确认健康接口属于新 PID 而主动收尾。监听成功不等于启动确认成功；应结合“最后启动检查”判断原因。`teamwork-review-agents run` 可用于前台诊断，不经过后台启动确认窗口。
