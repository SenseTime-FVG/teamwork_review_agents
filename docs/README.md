# 文档索引

本索引用于导航仓库中由维护者阅读的文档，并为增量文档更新提供路由。内置 Agent Prompt、前端构建产物和图片资源不属于本索引。

## 入门、运行与维护

| 文档 | 用途 | 关联代码/模块 | 更新触发条件 |
| --- | --- | --- | --- |
| [后端自动更新](design-backend-auto-update.md) | Git 提交检测、源码检查、空闲交接与队列恢复 | 常驻服务、调度、执行和侧栏 | 后端更新策略变化，见[实施计划](implementation-plan-backend-auto-update.md) |
| [浏览器自动更新](design-browser-updates.md) | 页面更新、跨浏览器同步与草稿保护 | 构建、管理 API 与前端 | 版本或冲突处理变化，见[实施方案](implementation-plan-browser-updates.md) |
| [`README.md`](../README.md) | 项目入口、安装、核心能力和常用配置 | CLI、运行时、管理界面 | 首次使用流程、公开命令、主要能力或安全边界变化 |
| [`CONTRIBUTING.md`](../CONTRIBUTING.md) | 本地开发、验证和贡献约定 | 开发依赖、测试、前端构建 | 开发命令、验证要求或目录职责变化 |
| [`first-time-setup.md`](first-time-setup.md) | 管理界面首次配置图文流程 | 平台连接、仓库、Agent 与规则配置 | 首次配置界面、步骤或截图变化 |
| [`platform-cli-auth.md`](platform-cli-auth.md) | `gh` / `glab` 本机登录配置 | 平台 CLI 集成 | 登录前提、命令或所需权限变化 |
| [`operations.md`](operations.md) | 部署、权限、启停与排障 | 服务进程、运行数据、认证和隔离 | 部署方式、运行生命周期、凭据边界或故障处理变化 |
| [`preflight-ci.md`](preflight-ci.md) | GitHub / GitLab Preflight CI 门禁语义 | Preflight 执行器、事件和状态回写 | CI 配置、执行、幂等或安全边界变化 |
| [`architecture.md`](architecture.md) | 当前系统分层、主链路与边界 | Provider、事件、执行器、SQLite 与内置 Agent | 架构、数据流、Agent 职责或平台支持变化 |

## 当前设计

| 文档 | 用途 | 关联代码/模块 | 更新触发条件 |
| --- | --- | --- | --- |
| [仓库与 Agent 的 Skill 策略](design-skill-policies.md) | 三态策略、独立配置与迁移 | 配置、运行器、仓库和一键配置 | 生效范围或默认值变化，见[实施方案](implementation-plan-skill-policies.md) |
| [仓库与 Agent 环境变量](design-repository-agent-environment.md) | 公共变量候选与独立覆盖 | 仓库、配置、运行器与 Prompt | 继承或变量候选变化，见[实施方案](implementation-plan-repository-agent-environment.md) |
| [Agent 的 Prompt 变量](design-agent-prompt-variables.md) | 自动识别变量并展示空行 | 模板解析、管理 API 与 Agent 详情页 | 变量识别或保存行为变化，实施见[实施方案](implementation-plan-agent-prompt-variables.md) |
| [`design-dependency-cache-cleanup.md`](design-dependency-cache-cleanup.md) | 依赖缓存闲置回收、共享使用保护与独立保留期 | 缓存、Agent / CI / 预热、清理计划与 UI | 缓存使用、保留期、删除或结果展示变化；实施见 [`implementation-plan-dependency-cache-cleanup.md`](implementation-plan-dependency-cache-cleanup.md) |
| [`design-codex-model-catalog-refresh.md`](design-codex-model-catalog-refresh.md) | 当前 CLI 的模型目录刷新与缓存回退 | App Server、运行时接口、Provider UI | 目录来源、刷新与降级语义变化；实施见 [`implementation-plan-codex-model-catalog-refresh.md`](implementation-plan-codex-model-catalog-refresh.md) |
| [`design-effort-inheritance-display.md`](design-effort-inheritance-display.md) | effort 继承值和来源展示 | Codex 诊断、全局默认与两级回退链 UI | 默认值、模式和展示语义变化；实施见 [`implementation-plan-effort-inheritance-display.md`](implementation-plan-effort-inheritance-display.md) |
| [`design-gitlab-activities.md`](design-gitlab-activities.md) | GitLab 结构化活动、游标与手动重放来源 | Provider、事件、SQLite、Web 与概览 | 活动读取、降级、去重和手动触发行为变化；实施见 [`implementation-plan-gitlab-activities.md`](implementation-plan-gitlab-activities.md) |
| [`design-gitlab-cli-host.md`](design-gitlab-cli-host.md) | 自建 GitLab CLI 默认主机与临时 HOME 认证路由 | `environment.py`、Agent 与仓库进程 | CLI 主机默认值、分层覆盖或凭据传递变化；实施见 [`implementation-plan-gitlab-cli-host.md`](implementation-plan-gitlab-cli-host.md) |
| [`design-gitlab-optional-approvals.md`](design-gitlab-optional-approvals.md) | GitLab 社区版可选审批与企业版强制门禁的区别 | GitLab Provider、根 Agent 输入与通用审核 Prompt | 平台版本探测、审批语义或未知能力处理变化；实施见 [`implementation-plan-gitlab-optional-approvals.md`](implementation-plan-gitlab-optional-approvals.md) |
| [`design.md`](design.md) | 当前系统实现语义的权威设计记录 | `src/teamwork_review_agents/`、`ui/src/` | 已实现的配置、事件、运行时、API 或 UI 语义变化 |
| [`design-detail-navigation.md`](design-detail-navigation.md) | 配置详情页固定导航 | 仓库、Agent、事件和定时规则详情页 | 导航和编辑操作变化，实施见 [`implementation-plan-detail-navigation.md`](implementation-plan-detail-navigation.md) |
| [`design-skill-save.md`](design-skill-save.md) | SKILL 页面保存反馈 | 配置 ID 和顶部保存按钮 | 改名和保存状态变化，实施见 [`implementation-plan-skill-save.md`](implementation-plan-skill-save.md) |
| [`design-quick-setup.md`](design-quick-setup.md) | 一键配置、规则范围、仓库级 Skill、环境变量和本地 CI 门禁 | `quick_setup.py`、`QuickSetupWizard.tsx` | 向导步骤、规则适用性、凭据或保存语义变化 |
| [一键配置添加 Skill](design-quick-setup-skills.md) | 第 4 步新建、导入和引用目录 | 一键配置、Skill 文件与配置注册 | 添加方式或注册时机变化，见[实施方案](implementation-plan-quick-setup-skills.md) |
| [`design-git-provider-credential-context.md`](design-git-provider-credential-context.md) | 原生 Git 临时凭据程序与错误脱敏 | `git_auth.py`、`workspace.py`、`sandbox_git.py` | Git 凭据传递、跨平台入口或故障展示变化 |
| [`design-background-startup-confirmation.md`](design-background-startup-confirmation.md) | 后台启动等待与健康检查诊断 | `process_manager.py`、`cli.py` | 启动时限、健康探测或启动确认语义变化 |
| [`design-model-runtime-log-normalization.md`](design-model-runtime-log-normalization.md) | 模型基座运行日志语义设计 | 模型基座运行时与日志 | 模型基座日志事件或展示语义变化 |
| [`design-agent-workspace-preparation.md`](design-agent-workspace-preparation.md) | Agent 工作区准备与仓库级依赖缓存设计 | `agent_workspace.py`、缓存与仓库配置 | `agent_workspace`、准备步骤、缓存、沙盒或相关 UI 变化 |
| [`design-workspace-python-environment.md`](design-workspace-python-environment.md) | 通用工作区 Python 环境接入与有界恢复 | 准备器、执行器、仓库配置与日志 | 虚拟环境、模块校验或快照恢复语义变化 |
| [`design-agent-workspace-snapshot-warmup.md`](design-agent-workspace-snapshot-warmup.md) | 工作区依赖快照与手动预热设计 | `workspace_snapshot.py`、工作区预热 API 与 UI | 快照指纹、归档恢复、容量策略、预热流程或状态变化 |
| [`design-managed-comment-model-signature.md`](design-managed-comment-model-signature.md) | 托管评论模型签名设计 | `managed_comments.py`、Agent 配置与评论 UI | 签名开关、模型快照来源、评论格式或生命周期变化 |
| [`design-managed-skill-authoring.md`](design-managed-skill-authoring.md) | 受管 Skill 在线新建与编辑设计 | `skill_files.py`、Skill 管理 API 与 UI | Skill 在线创建、编辑、元数据或受管目录边界变化 |
| [`design-repository-skill-policy.md`](design-repository-skill-policy.md) | 仓库级 Skill 白名单设计 | 仓库配置、Agent Skill 交集与仓库详情 UI | `allowed_skills` 或运行时 Skill 选择语义变化 |
| [Agent 按需读取 Skill](design-skill-discovery.md) | 可用清单与审核必用项 | 模型运行器与通用审核 Prompt | 清单字段或读取时机变化，实施见[实施方案](implementation-plan-skill-discovery.md) |
| [`design-combined-update-dependency-failure-continuation.md`](design-combined-update-dependency-failure-continuation.md) | 组合更新中依赖失败后的文档续跑设计 | 组合更新 Runner Prompt 与两个子 Agent 的阶段契约 | 依赖失败恢复、文档续跑或部分完成语义变化 |
| [`design-context-fork-compaction.md`](design-context-fork-compaction.md) | 原对话副本摘要与 90% 默认阈值设计 | 上下文管理、模型运行器与协议适配 | 压缩请求结构、预算或隔离语义变化 |
| [`design-review-comment-isolation.md`](design-review-comment-isolation.md) | 通用审核的评论读取隔离设计 | 通用审核 Prompt | 描述、评论正文和平台门禁的读取边界变化 |
| [远端 CI 审核策略](design-review-remote-ci-policy.md) · [实施](implementation-plan-review-remote-ci-policy.md) | 仓库级通用审核的远端取证范围 | 仓库配置、审核模板、运行器及审核工具 | 策略可见性、审核材料、等待工具或自动合并门禁变化 |
| [审核 CI 的源提交校验](design-review-ci-head-only.md) · [实施](implementation-plan-review-ci-head-only.md) | 识别当前源提交的检查与合并结果 | `github_review_ci.py`、`remote_ci.py`、Provider | 来源关联、测试合并、队列检查或等待结果变化 |
| [仅审核不等待 CI](design-review-publish-without-ci-wait.md) | 区分审核结论与远端 CI、合并门禁 | 通用审核 Prompt、工具可见性 | 仅审核发布时机、复核条件或等待工具变化 |
| [通用审核完成条件](design-review-progress.md) · [实施](implementation-plan-review-progress.md) | 完整差异、审核进度和提前结束 | 通用审核模板、托管模型与评论工具 | 分页确认、压缩后续审或部分结论的准入条件变化 |

### 仓库扫描与事件历史

| 文档 | 用途 | 关联代码/模块 | 更新触发条件 |
| --- | --- | --- | --- |
| [平台读取与扫描水位](design-provider-read-retry.md) · [实施](implementation-plan-provider-read-retry.md) | 恢复中断的 GitHub / GitLab 读取 | Provider、扫描器 | 重试条件、分页策略或增量时间窗口变化 |
| [远端仓库同步与项目迁移](design-repository-remote.md) · [实施](implementation-plan-repository-remote.md) | 区分同项目同步与跨项目归档 | `repository_remote.py`、`repository_migration.py`、`repository_archive.py` | 远端身份、Git 同步、归档或恢复语义变化 |
| [仓库维护并发](design-repository-maintenance.md) · [实施](implementation-plan-repository-maintenance.md) | 按仓库核对迁移冲突，保护其他仓库的在途工作 | `repository_activity.py`、`repository_migration.py`、运行时 | 迁移范围、活动登记或互斥条件变化 |
| [远端同步进度](design-repository-sync-progress.md) · [实施](implementation-plan-repository-sync-progress.md) | 跟踪 Git 传输、归档与配置发布 | `repository_sync.py`、`RepositorySync.tsx` | 阶段、进度接口或刷新恢复变化 |
| [仓库操作失败提示](design-repository-error-feedback.md) · [实施](implementation-plan-repository-error-feedback.md) | 解释远端校验失败并避免提示跨页残留 | `project_access.py`、`useOperationError.ts`、一键配置 | 校验错误分类、脱敏或提示生命周期变化 |
| [跨轮扫描去重](design-cross-scan-deduplication.md) · [实施](implementation-plan-cross-scan-deduplication.md) | 决定哪些事件可替代旧审核 | 编排器、事件收件箱、Agent 准入 | 扫描完成边界、分支身份、复查规则或旧 CI 取消条件变化 |
| [手动批次去重](design-manual-batch-deduplication.md) · [实施](implementation-plan-manual-batch-deduplication.md) | 限制同一次批量触发的调用次数 | 手动重放接口、规则调度 | 批次范围、重放来源或选取顺序变化 |
| [事件历史保留](design-event-retention.md) · [实施](implementation-plan-event-retention.md) | 清理到期事件并保留重放依据 | `event_retention.py`、SQLite、Web 配置 | 期限、数量上限、活动保护或归档字段变化 |
| [CI 和 Agent 运行历史](design-run-retention.md) · [实施](implementation-plan-run-retention.md) | 回收失去事件引用的运行和独立运行 | `run_retention.py`、运行凭据、日志 | 引用关系、保留上限、重试额度或补发凭据变化 |
| [概览仓库范围](design-overview-repository-scope.md) · [实施](implementation-plan-overview-repository-scope.md) | 统一概览统计与列表的仓库范围 | 运行概览、统计接口 | 仓库切换、筛选联动或持久化范围变化 |
| [多状态筛选](design-overview-change-request-multi-status-filter.md) · [实施](implementation-plan-overview-change-request-multi-status-filter.md) | 组合查询事件和运行状态 | 概览、运行与日志、列表查询 | 状态组合、排除条件或筛选记忆变化 |

### 本地 CI 与报告

| 文档 | 用途 | 关联代码/模块 | 更新触发条件 |
| --- | --- | --- | --- |
| [步骤并行与依赖](design-ci-parallel.md) · [实施](implementation-plan-ci-parallel.md) | 调度相互独立的检查 | `preflight.py`、全局名额、进程管理 | 步骤依赖、并发上限、快速失败或退出确认变化 |
| [事件本地 CI 强制重跑](implementation-plan-force-preflight.md) | 为仍开放且源提交未变的请求重跑本地门禁 | `preflight.py`、`preflight_manager.py`、事件详情 | 重跑准入、源提交复核或结果复用规则变化 |
| [排队与执行超时](design-ci-execution-timeout.md) · [实施](implementation-plan-ci-execution-timeout.md) | 区分等待与实际执行耗时 | CI 时钟、运行详情 | 超时预算、排队计时或取消语义变化 |
| [磁盘空间等待](design-ci-disk-space-wait.md) · [实施](implementation-plan-ci-disk-space-wait.md) | 暂停并恢复空间不足的检查 | 磁盘探测、CI 调度、状态库 | 磁盘错误识别、名额释放或恢复条件变化 |
| [CI 内存峰值](design-ci-memory-peak.md) · [实施](implementation-plan-ci-memory-peak.md) | 记录并发命令及后代进程的内存峰值 | `ci_performance.py`、运行详情 | 采样范围、汇总方式或展示口径变化 |
| [自动失败诊断](design-ci-failure-diagnosis.md) · [实施](implementation-plan-ci-failure-diagnosis.md) | 从完整日志取证并发布诊断 | 诊断 Agent、日志工具、评论与事件详情 | 摘要预算、省略区间检索、重新诊断或发布条件变化 |
| [GitHub 失败报告](design-github-ci-log-comments.md) · [实施](implementation-plan-github-ci-log-comments.md) | 分卷发布脱敏日志并清理历史报告 | `github_ci_logs.py`、GitHub Provider、投递队列 | 上传与清理权限、补链、卷归属核验或清理时机变化 |
| [CI 依赖准备](design-ci-performance.md) · [实施](implementation-plan-ci-performance.md) | 复用准备产物，保留正式检查 | `ci_snapshot.py`、预热与门禁 | 准备命令、快照指纹、隔离范围或冷跑条件变化 |
| [CI 提速第三期](design-ci-performance-phase3.md) · [实施](implementation-plan-ci-performance-phase3.md) | 控制共享主机负载并复用工具环境 | 运行环境缓存、CI 并发与耗时统计 | 容量估算、工具恢复或阶段计时变化 |
| [CI 提速第四期](design-ci-performance-phase4.md) · [实施](implementation-plan-ci-performance-phase4.md) | 缩短分仓扫描等待并解释慢测试 | 编排器、`ci_analysis.py`、运行详情 | 仓库并发、事件唤醒、结果解释或慢测试提取变化 |
| [通用提速第五期](design-performance-phase5.md) · [实施](implementation-plan-performance-phase5.md) | 改进缓存保留、只读取证与排队 | CI 快照、模型工具、Agent 队列 | 缓存容量、分页续读、批量读取或排队优先级变化 |

### Agent、工作区与进程

| 文档 | 用途 | 关联代码/模块 | 更新触发条件 |
| --- | --- | --- | --- |
| [Agent 提速第一期](design-agent-performance.md) · [实施](implementation-plan-agent-performance.md) | 减少重复工具结果与依赖准备 | 模型循环、诊断工具、工作区快照 | 历史估算、结果复用或虚拟环境恢复变化 |
| [Agent 提速第二期](design-agent-performance-phase2.md) · [实施](implementation-plan-agent-performance-phase2.md) | 并行读取并提供审核启动材料 | `model_tools.py`、`review_materials.py`、Git 准备 | 工具并发边界、审核材料或检出方式变化 |
| [模型请求恢复](design-agent-provider-recovery.md) · [实施](implementation-plan-agent-provider-recovery.md) | 处理短暂故障并隔离服务专属推理记录 | 模型客户端、模型循环 | 同服务重试、回退或历史过滤变化 |
| [模型回退预算](design-agent-fallback-budget.md) · [实施](implementation-plan-agent-fallback-budget.md) | 按候选窗口调整批量取证结果 | 上下文压缩、工具结果存储 | 批量参数、文件预览或交接预算变化 |
| [输入用量校准](design-agent-input-calibration.md) · [实施](implementation-plan-agent-input-calibration.md) | 切换模型后估算首次请求用量 | 模型循环、上下文预算 | 历史前缀、用量复用范围或失效条件变化 |
| [Agent 耗时展示](design-agent-timing.md) · [实施](implementation-plan-agent-timing.md) | 呈现当前尝试的总耗时和阶段占比 | `agent_performance.py`、运行详情 | 计时边界、重试统计或阶段展示变化 |
| [Agent 动态并发与资源统计](design-agent-dynamic-concurrency.md) · [实施](implementation-plan-agent-dynamic-concurrency.md) | 按主机负载调节根任务额度，记录单次尝试的资源开销 | `agent_capacity.py`、`agent_resources.py`、调度与概览 | 采样、准入、并发额度或资源统计口径变化 |
| [工作区回收](design-workspace-recovery.md) · [实施](implementation-plan-workspace-recovery.md) | 恢复待清理目录并统计存储占用 | 工作区管理、CI 检出、清理任务 | 使用锁、回收条件、重启恢复或容量统计变化 |
| [重试时的工作区归属](design-workspace-retry-ownership.md) · [实施](implementation-plan-workspace-retry-ownership.md) | 保留上次尝试创建的目录信息 | 执行器、运行状态、工作区清理 | 创建时间、目录归属、继承或重试清理变化 |
| [Windows 后台子进程](design-windows-hidden-subprocess.md) · [实施](implementation-plan-windows-hidden-subprocess.md) | 控制命令窗口和进程生命周期 | `process_control.py`、子进程启动工具 | 隐藏窗口、进程树筛选或终止策略变化 |

## 实施记录

以下文档记录对应阶段的实施方案和验收范围；新增实现不应改写其中已经完成的历史结论。

| 文档 | 用途 | 关联代码/模块 | 更新触发条件 |
| --- | --- | --- | --- |
| [`implementation-plan.md`](implementation-plan.md) | 项目阶段实施与验收记录 | 全项目历史实施范围 | 新增需要记录的实施阶段或验收结论 |
| [`implementation-plan-quick-setup.md`](implementation-plan-quick-setup.md) | 一键配置实施与验收 | 向导、配置管理及测试 | 实施范围或验证结果变化 |
| [`implementation-plan-git-provider-credential-context.md`](implementation-plan-git-provider-credential-context.md) | Git 凭据上下文和启动入口修正记录 | 原生 Git、沙盒与向导检查 | 凭据实现、生命周期或实际 Git 验证结果变化 |
| [`implementation-plan-background-startup-confirmation.md`](implementation-plan-background-startup-confirmation.md) | 后台启动确认实施与验收范围 | 进程管理与 CLI 测试 | 该实施方案或验收记录更新 |
| [`implementation-plan-model-runtime-log-normalization.md`](implementation-plan-model-runtime-log-normalization.md) | 模型基座运行日志语义实施方案 | 模型基座运行时与日志 | 该实施方案本身或其验收记录更新 |
| [`implementation-plan-agent-workspace-preparation.md`](implementation-plan-agent-workspace-preparation.md) | 工作区准备与依赖缓存实施方案 | 工作区准备、缓存和管理界面 | 该实施方案或验收记录更新 |
| [`implementation-plan-workspace-python-environment.md`](implementation-plan-workspace-python-environment.md) | Python 测试环境接入实施与验收 | 准备器、执行器、配置与前端 | 该实施方案或验收记录更新 |
| [`implementation-plan-agent-workspace-snapshot-warmup.md`](implementation-plan-agent-workspace-snapshot-warmup.md) | 工作区依赖快照与预热实施方案 | 快照、预热 API 和管理界面 | 该实施方案或验收记录更新 |
| [`implementation-plan-managed-comment-model-signature.md`](implementation-plan-managed-comment-model-signature.md) | 托管评论模型签名实施方案 | 托管评论、模型快照和 Agent 配置 | 该实施方案或验收记录更新 |
| [`implementation-plan-managed-skill-authoring.md`](implementation-plan-managed-skill-authoring.md) | 受管 Skill 在线新建与编辑实施方案 | Skill 文件管理、API 和配置界面 | 该实施方案或验收记录更新 |
| [`implementation-plan-repository-skill-policy.md`](implementation-plan-repository-skill-policy.md) | 仓库级 Skill 白名单实施方案 | 配置校验、运行器和仓库详情 UI | 该实施方案或验收记录更新 |
| [`implementation-plan-combined-update-dependency-failure-continuation.md`](implementation-plan-combined-update-dependency-failure-continuation.md) | 组合更新中依赖失败后的文档续跑实施方案 | 组合更新 Runner Prompt 与协议测试 | 该实施方案或验收记录更新 |
| [`implementation-plan-context-fork-compaction.md`](implementation-plan-context-fork-compaction.md) | 原对话副本压缩实施与回归范围 | 上下文管理与模型协议测试 | 该实施方案或验收记录更新 |
| [`implementation-plan-review-comment-isolation.md`](implementation-plan-review-comment-isolation.md) | 通用审核的评论读取隔离实施方案 | 通用审核 Prompt 与渲染测试 | 该实施方案或验收记录更新 |
