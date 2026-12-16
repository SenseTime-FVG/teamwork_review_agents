# 仓库级 Skill 策略

## 生效范围

仓库内指定 Agent 的独立策略优先，删除后恢复仓库和 Agent 全局策略的交集。三处策略的选择、默认值和升级行为见[仓库与 Agent 的 Skill 策略](design-skill-policies.md)。

例如 Agent 配置 `skills: [dependency-review, incremental-doc-update]`，仓库配置 `allowed_skills: [incremental-doc-update, security-review]`，默认只装载 `incremental-doc-update`。若该仓库为这个 Agent 单独指定 `[security-review]`，就只装载 `security-review`。其他仓库继续沿用各自的策略。

## 运行时边界

完整 CLI 模式把生效的 Skill 标记为启用。模型基座和外部 API Provider 只列出这些 Skill 的名称、描述及工作区文件路径，正文由 Agent 按需读取。运行日志中的 `skill_count` 统计可用数量。

Skill 投影继续覆盖应用配置中的 Skill，以兼容 sub-agent 继承父工作区但使用不同 Agent 白名单的现有机制。仓库策略与 Agent 策略控制运行时装载，不把 Skill 文件本身作为机密隔离边界。

## 非目标

- 不改变全局 Skill 的创建、导入和存储方式。
- 不让触发规则覆盖仓库 Skill 策略。
- 不让 sub-agent 继承父 Agent 的 Skill 列表。
