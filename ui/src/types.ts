export type EnvironmentVariable = {
  value?: string;
  from_system?: string;
  secret?: boolean;
  expose_to_prompt?: boolean;
  expose_to_process?: boolean;
};

export type EnvironmentMap = Record<string, EnvironmentVariable | string | number | boolean | null>;

export type RepositoryPreflightStep = {
  // 正式步骤未指定时等待前面全部，空数组表示准备完毕即可调度。
  depends_on?: string[] | null;
  name: string;
  command: string[];
  timeout_seconds?: number;
};

export type RepositoryPreflight = {
  parallel_enabled?: boolean;
  max_parallel_steps?: number;
  fail_fast?: boolean;
  enabled?: boolean;
  cache_enabled?: boolean;
  publish_failure_comment?: boolean;
  failure_diagnosis_enabled?: boolean;
  failure_diagnosis_agent?: string;
  status_context?: string;
  timeout_seconds?: number;
  max_output_bytes?: number;
  // 准备步骤可由快照替代，正式步骤每次都执行。
  prepare_steps?: RepositoryPreflightStep[];
  steps?: RepositoryPreflightStep[];
  snapshot_enabled?: boolean;
  snapshot_paths?: string[];
  snapshot_inputs?: string[];
  // 精确分支和只匹配开放请求目标的单层通配符规则。
  trusted_warmup_branches?: string[];
  // 仅应用于通配符规则，精确项仍然独立执行。
  warmup_latest_version_only?: boolean;
  // 运行环境在准备完成后恢复，命中仍执行全部检查。
  runtime_cache_paths?: string[];
  runtime_cache_inputs?: string[];
  cancel_superseded?: boolean;
  environment?: EnvironmentMap;
};

export type RepositoryAgentWorkspacePrepareStep = {
  name: string;
  cwd?: string;
  command: string[];
  timeout_seconds?: number;
};

export type RepositoryAgentWorkspace = {
  cache_enabled?: boolean;
  timeout_seconds?: number;
  max_output_bytes?: number;
  prepare_steps?: RepositoryAgentWorkspacePrepareStep[];
  python_venv?: string | null;
  python_check_modules?: string[];
};

// all 随注册表增长，非空数组固定范围，null 或空数组禁止所有。
export type SkillPolicy = "all" | string[] | null;
export type AgentSkillPolicies = Record<string, SkillPolicy>;

export type Repository = {
  id: string;
  display_name?: string | null;
  provider: string;
  project: string;
  workspace: string;
  clone_url?: string;
  enabled?: boolean;
  remote_ci_wait_timeout_seconds?: number | null;
  // 旧仓库未配置时仍检查远端 CI。
  review_remote_ci_policy?: "check" | "ignore";
  allowed_skills?: SkillPolicy;
  agent_skills?: AgentSkillPolicies;
  environment?: EnvironmentMap;
  // 仓库公共变量之上的按 Agent 覆盖项。
  agent_environment?: Record<string, EnvironmentMap>;
  agent_workspace?: RepositoryAgentWorkspace;
  preflight?: RepositoryPreflight;
};

export type RepositoryWorkspaceStatus = {
  repository_id: string;
  workspace: string;
  // 基础库与业务历史可能位于不同磁盘。
  last_archive?: { workspace: string | null; archive: string; updated_at: number } | null;
  enabled: boolean;
  ready: boolean;
  status: "uninitialized" | "invalid" | "ready" | "waiting" | "initializing" | "updating" | "failed" | "cancelled";
  operation?: "initialize" | "update" | null;
  phase: string;
  elapsed_seconds: number;
  started_at?: number | null;
  finished_at?: number | null;
  size_bytes?: number | null;
  error?: string | null;
  cancel_requested: boolean;
  detail_available: boolean;
  detail_source?: "manual" | "agent" | null;
  detail_run_id?: string | null;
};

export type RepositoryWorkspaceWarmupStatus = {
  repository_id: string;
  status: "disabled" | "unconfigured" | "uninitialized" | "outdated" | "waiting" | "preparing" | "ready" | "failed" | "cancelled";
  phase: string;
  started_at?: number | null;
  finished_at?: number | null;
  elapsed_seconds: number;
  error?: string | null;
  cancel_requested: boolean;
  branch?: string | null;
  head_sha?: string | null;
  snapshot_count: number;
  total_size_bytes: number;
  latest?: {
    fingerprint?: string;
    created_at?: number;
    last_used_at?: number;
    size_bytes?: number;
    artifact_count?: number;
    source_head?: string | null;
  } | null;
  logs: Array<{
    id: string;
    stream: string;
    event_type: string;
    payload: unknown;
    created_at: number;
  }>;
};

export type GitCommandDetail = {
  command_id: string;
  operation: string;
  command: string;
  state: "waiting" | "started" | "progress" | "completed" | "failed" | "timed_out" | "cancelled";
  elapsed_seconds: number;
  timeout_seconds: number;
  started_at: number;
  finished_at?: number | null;
  exit_code?: number | null;
  error?: string | null;
  timeout_kind?: "idle";
  idle_seconds?: number;
  last_progress_at?: number | null;
  progress?: {
    stage: string;
    label: string;
    percent: number | null;
    current: number;
    total: number | null;
    received_bytes: number | null;
    bytes_per_second: number | null;
  } | null;
};

export type RepositoryGitDetail = {
  repository_id: string;
  source?: "manual" | "agent" | null;
  run_id?: string | null;
  status: string;
  phase: string;
  started_at?: number | null;
  finished_at?: number | null;
  commands: GitCommandDetail[];
};

export type Agent = {
  builtin_kind?: "ci_failure_diagnosis" | null;
  context_window_tokens?: number | null;
  prompt_file?: string;
  prompt?: string;
  model_provider?: string;
  model?: string;
  model_fallbacks?: ModelSelection[] | null;
  model_reasoning_effort?: string;
  fast_mode?: "inherit" | "standard" | "fast";
  model_verbosity?: "low" | "medium" | "high";
  personality?: "none" | "friendly" | "pragmatic";
  web_search?: "disabled" | "cached" | "live";
  sandbox?: "read-only" | "workspace-write" | "danger-full-access";
  home_mode?: "inherit" | "temporary";
  network_access?: boolean;
  network_domains?: string[];
  timeout_seconds?: number;
  idle_timeout_seconds?: number;
  max_tool_rounds?: number | null;
  max_concurrent_runs?: number;
  write_scopes?: Array<"change_request" | "workspace">;
  managed_comment?: boolean;
  managed_comment_model_signature?: boolean;
  managed_comment_model_signature_language?: "zh" | "en" | "bilingual";
  managed_comment_slot?: string;
  allowed_sub_agents?: string[];
  skills?: SkillPolicy;
  output_schema?: string;
  skip_git_repo_check?: boolean;
  extra_codex_args?: string[];
  environment?: EnvironmentMap;
};

export type ModelSelection = {
  context_window_tokens?: number | null;
  provider: string;
  model?: string | null;
  reasoning_effort?: string | null;
};

export type CodexConfigValue = string | number | boolean | Array<string | number | boolean>;

export type CodexRuntimeConfig = {
  execution_mode?: "cli" | "model";
  model?: string;
  model_reasoning_effort?: string;
  fast_mode?: "inherit" | "standard" | "fast";
  model_verbosity?: "low" | "medium" | "high";
  personality?: "none" | "friendly" | "pragmatic";
  web_search?: "disabled" | "cached" | "live";
  extra_config?: Record<string, CodexConfigValue>;
};

export type ManagedSandboxConfig = {
  python_binary?: string | null;
  curl_binary?: string | null;
  curl_auto_prepare?: boolean;
  enabled?: boolean;
  fail_closed?: boolean;
};

export type CodexInheritedSetting = {
  value?: string | null;
  source: "codex" | "user" | "model" | "builtin" | "runtime" | "provider" | "unknown";
  known: boolean;
};

export type RuntimeConfig = Record<string, unknown> & {
  workspace_cleanup?: Partial<import("./workspaceCleanup").WorkspaceCleanupSchedule>;
  worktree_retention_days?: number;
  dependency_cache_retention_days?: number;
  remote_ci_wait_timeout_seconds?: number;
  max_concurrent_agents?: number;
  agent_concurrency_limit?: number;
  // 本地执行、在途根任务和模型请求分别限制。
  agent_active_limit?: number;
  model_request_limit?: number;
  agent_dynamic_concurrency?: boolean;
  agent_min_concurrency?: number;
  agent_sample_interval_seconds?: number;
  ci_step_concurrency_limit?: number | null;
  ci_shared_host?: boolean;
  codex_binary?: string;
  codex_home?: string;
  expected_codex_version?: string;
  inherit_user_mcp_servers?: boolean;
  allowed_user_mcp_servers?: string[];
  repository_initialization_timeout_seconds?: number;
  git_timeout_seconds?: number;
  agent_idle_timeout_seconds?: number;
  max_tool_rounds?: number;
  managed_sandbox?: ManagedSandboxConfig;
  default_model?: {
    context_window_tokens?: number | null;
    provider: string;
    model?: string | null;
    reasoning_effort?: string | null;
    reasoning_effort_source?: string;
  };
  default_model_fallbacks?: ModelSelection[];
  // 临时模型独立于常驻节点，到期后保留原链。
  temporary_model?: ModelSelection & { expires_at: string } | null;
  codex?: CodexRuntimeConfig;
};

export type ModelProviderDriver =
  | "codex_cli"
  | "openai_responses"
  | "openai_chat_completions"
  | "anthropic_messages"
  | "gemini_generate_content";

export type ModelProviderConfig = {
  context_window_tokens?: number | null;
  display_name: string;
  driver: ModelProviderDriver;
  enabled?: boolean;
  base_url?: string;
  default_model?: string;
  models?: string[];
  request_timeout_seconds?: number;
  max_concurrency?: number | null;
  model_reasoning_effort?: string;
  model_verbosity?: "low" | "medium" | "high";
  personality?: "none" | "friendly" | "pragmatic";
};

export type ModelProviderItem = ModelProviderConfig & {
  id: string;
  builtin: boolean;
  deletable: boolean;
  api_key_configured: boolean;
  masked_key?: string | null;
  referenced_agents: string[];
  is_global_default: boolean;
  is_global_fallback: boolean;
  is_temporary_model?: boolean;
};

export type ModelProviderSnapshot = {
  providers: ModelProviderItem[];
  default_model: { provider: string; model?: string | null; reasoning_effort?: string | null };
};

export type CodexRuntimeOptions = {
  models: Array<{
    slug: string;
    display_name: string;
    default_reasoning_level?: string | null;
    supported_reasoning_levels: string[];
    supports_fast_mode: boolean;
  }>;
  catalog_source: "app_server" | "account_cache" | "bundled" | "unavailable";
  catalog_checked_at?: string | null;
  catalog_warning?: string | null;
  inherited_model: {
    value?: string | null;
    source: "runtime" | "codex" | "user" | "builtin";
    label: string;
  };
  codex_model?: string | null;
  codex_model_source: "codex" | "user" | "builtin";
  inherited_settings: {
    model_reasoning_effort: CodexInheritedSetting;
    fast_mode: CodexInheritedSetting;
    model_verbosity: CodexInheritedSetting;
    personality: CodexInheritedSetting;
    web_search: CodexInheritedSetting;
  };
  inherited_settings_error?: string | null;
  model_base_reasoning_effort?: CodexInheritedSetting;
  effective_config_error?: string | null;
  user_model?: string | null;
  user_config_path: string;
  catalog_error?: string | null;
  user_config_error?: string | null;
  codex_home: string;
  binary: {
    resolved_path?: string | null;
    version?: string | null;
    version_output?: string | null;
    error?: string | null;
  };
  model_cache: {
    path: string;
    client_version?: string | null;
    fetched_at?: string | null;
    error?: string | null;
  };
  expected_version?: string | null;
  version_warning?: string | null;
  user_mcp_servers: string[];
  user_mcp_error?: string | null;
  managed_sandbox: {
    enabled: boolean;
    fail_closed: boolean;
    available: boolean;
    platform: string;
    backend?: string | null;
    error?: string | null;
  };
};

export type CodexConnectionTestResult = {
  success: true;
  mode: "cli" | "model";
  model?: string | null;
  reply: string;
  elapsed_seconds: number;
};

export type CodexRateLimitWindow = {
  usedPercent?: number;
  windowDurationMins?: number;
  resetsAt?: number;
};

export type CodexRateLimit = {
  limitId?: string;
  limitName?: string;
  planType?: string;
  rateLimitReachedType?: string;
  primary?: CodexRateLimitWindow;
  secondary?: CodexRateLimitWindow;
};

export type CodexAccountStatus = {
  managed: boolean;
  status: "inherited" | "signed_out" | "signed_in";
  codex_home?: string;
  requires_openai_auth?: boolean | null;
  account?: {
    type?: string;
    email?: string;
    planType?: string;
    credentialSource?: string;
  } | null;
  rate_limits?: {
    rateLimits?: CodexRateLimit;
    rateLimitsByLimitId?: CodexRateLimit[];
    rateLimitResetCredits?: { availableCount: number };
  } | null;
  usage?: {
    summary?: {
      lifetimeTokens?: number;
      peakDailyTokens?: number;
      longestRunningTurnSec?: number;
      currentStreakDays?: number;
      longestStreakDays?: number;
    };
  } | null;
  rate_limits_error?: string;
  usage_error?: string;
};

export type CodexLoginSession = {
  session_id: string;
  codex_home: string;
  auth_url: string;
  status: "pending" | "completed" | "failed" | "cancelled";
  error?: string | null;
  started_at: number;
  finished_at?: number | null;
};

export type Skill = {
  path: string;
};

// 保留历史的关闭和单轮布尔配置。
export type RuleDeduplication = boolean | "across_scans";

export type Rule = {
  name: string;
  events: string[];
  agents: string[];
  repositories?: string[];
  conditions?: Record<string, unknown>;
  deduplicate_per_scan?: RuleDeduplication;
  deduplicate_source_branch_per_scan?: RuleDeduplication;
  deduplicate_target_branch_per_scan?: RuleDeduplication;
  inherit_workspace?: boolean;
  run_preflight?: boolean;
  enabled?: boolean;
};

export type ScheduledRule = {
  name: string;
  agents: string[];
  repositories: string[];
  inherit_workspace?: boolean;
  schedule: {
    kind: "interval" | "cron";
    interval_value?: number;
    interval_unit?: "minutes" | "hours" | "days";
    cron?: string;
    timezone?: string;
  };
  enabled?: boolean;
};

export type ConfigDocument = {
  builtin_agents_version?: number;
  skill_policy_version?: 2;
  database: { path: string };
  scanner: Record<string, unknown>;
  runtime: RuntimeConfig;
  web: Record<string, unknown>;
  environment: { global: EnvironmentMap };
  providers: Record<string, Record<string, unknown>>;
  model_providers: Record<string, ModelProviderConfig>;
  repositories: Repository[];
  skills: Record<string, Skill>;
  agents: Record<string, Agent>;
  rules: Rule[];
  scheduled_rules: ScheduledRule[];
};

// 额度由整台主机共享，不随概览的仓库筛选改变。
export type AgentCapacity = {
  dynamic: boolean;
  limit: number;
  maximum: number;
  reason: string;
  target: number;
  target_reason: string;
  cpu_percent: number | null;
  available_bytes: number | null;
  ci_limit: number | null;
  ci_reason: string;
  agents: number;
  active_limit?: number;
  local_agents?: number;
  model_requests?: number;
  model_limit?: number;
  model_waiting?: number;
  resuming?: number;
  waiting: number;
  ci_commands: number;
};

export type RuntimeStatus = {
  agent_capacity?: AgentCapacity | null;
  // 保存版本可能比调度器已应用的 config_revision 领先一个周期。
  saved_config_revision?: string;
  ui_version?: string | null;
  // 空闲交接从全局状态读取，不跟随仓库筛选。
  backend_update?: {
    state: "idle" | "disabled" | "detected" | "dirty" | "unavailable" | "checking" | "waiting" | "restarting" | "failed";
    pending?: number;
    error?: string | null;
  };
  repository_id?: string | null;
  repository_last_scan_completed_at?: string | null;
  paused: boolean;
  running_cycle: boolean;
  dispatching_events: boolean;
  config_revision: string;
  config_error?: string | null;
  last_started_at?: number | null;
  last_finished_at?: number | null;
  // 旧后台没有仓库级失败明细，仍按 last_error 展示。
  last_summary?: (Record<string, unknown> & {
    repositories?: number;
    repository_failures?: Record<string, string>;
  }) | null;
  last_error?: string | null;
  last_dispatch_started_at?: number | null;
  last_dispatch_finished_at?: number | null;
  last_dispatch_summary?: Record<string, unknown> | null;
  last_dispatch_error?: string | null;
  last_schedule_started_at?: number | null;
  last_schedule_finished_at?: number | null;
  last_schedule_summary?: Record<string, unknown> | null;
  last_schedule_error?: string | null;
  status_error?: string | null;
  stats_available?: boolean;
  background_tasks?: Record<string, {
    state: "not_started" | "running" | "retrying" | "recovering" | "stopped";
    error?: string;
    failed_at?: number;
    retry_at?: number | null;
    consecutive_failures?: number;
  }>;
  scheduled_rules?: Array<{
    name: string;
    enabled: boolean;
    summary: string;
    timezone: string;
    next_scheduled_at?: number | null;
  }>;
  stats: {
    runs: Record<string, number>;
    events: Record<string, number>;
    change_requests: Record<string, number>;
  };
};

export type ChangeRequestRecord = {
  snapshot_key: string;
  provider: string;
  repository_id: string;
  number: number;
  title: string;
  state: "opened" | "closed" | "merged";
  draft: boolean;
  source_branch: string;
  target_branch: string;
  head_sha: string;
  labels: string[];
  approvals: number;
  pipeline_status: string;
  merge_status: string;
  updated_at: string;
  web_url: string;
  scanned_at: number;
  discovered_event_emitted: boolean;
  latest_event_checked?: boolean;
  latest_event_supported?: boolean;
  latest_event_error?: string | null;
  manual_event?: {
    event_type: string;
    source: "platform" | "system";
    source_event_id?: string;
    occurred_at?: string | null;
  } | null;
  latest_event?: {
    event_type: string;
    provider_event_type: string;
    provider_event_id: string;
    occurred_at?: string | null;
  } | null;
};

export type ChangeRequestDetailRecord = ChangeRequestRecord & {
  events: EventRecord[];
};

export type ManualLatestEventBatchResult = {
  repository_id: string;
  number: number;
  created: boolean;
  status_code: number;
  event_id?: string;
  event_type?: string;
  source_activity_id?: string;
  source_occurred_at?: string | null;
  reason: string;
};

export type ManualLatestEventBatchResponse = {
  requested: number;
  created: number;
  failed: number;
  results: ManualLatestEventBatchResult[];
  reason: string;
};

export type ManualEventReplayBatchResult = {
  source_event_id: string;
  created: boolean;
  status_code: number;
  event_id?: string;
  event_type?: string;
  reason: string;
};

export type ManualEventReplayBatchResponse = {
  requested: number;
  created: number;
  failed: number;
  results: ManualEventReplayBatchResult[];
  reason: string;
};

// 已结算的纯排队秒数不含正在等待的区间，缺失表示旧记录无法拆分。
export type QueueTiming = {
  queue_only_seconds?: number | null;
  queue_started_at?: number | null;
};

export type RunSummary = QueueTiming & {
  run_id: string;
  root_run_id: string;
  parent_run_id?: string | null;
  event_id?: string | null;
  rule_name?: string | null;
  agent_name: string;
  resource_key: string;
  repository_id?: string | null;
  change_request_number?: number | null;
  change_request_title?: string | null;
  change_request_url?: string | null;
  trigger_source?: "event" | "schedule" | string;
  trigger_context?: {
    rule_name?: string;
    occurrence_id?: string;
    scheduled_at?: string;
    created_at?: string;
    repository_id?: string;
    branch?: string;
    head_sha?: string;
  } | null;
  status: string;
  queue_reason?: string | null;
  execution_phase?: "local" | "model_queue" | "model" | "resuming";
  attempts: number;
  error?: string | null;
  error_code?: string | null;
  retryable?: number | boolean | null;
  workspace_path?: string | null;
  workspace_status?: "active" | "removed" | "retained" | "inherited" | "not-created" | null;
  workspace_reason?: string | null;
  started_at: number;
  finished_at?: number | null;
};

export type AgentModelSnapshot = {
  context_window_tokens?: number | null;
  context_window_source?: string | null;
  execution_mode: "cli" | "model";
  provider_id?: string;
  provider_name?: string;
  provider_driver?: ModelProviderDriver;
  provider_enabled?: boolean;
  model?: string | null;
  model_source: "agent" | "runtime" | "codex_user" | "codex_default" | string;
  reasoning_effort?: string | null;
  reasoning_effort_source: string;
  configured_reasoning_effort?: string | null;
  reasoning_downgrades?: Array<{
    provider_id: string;
    model: string;
    configured_effort: string | null;
    from: string;
    to: string | null;
    reason: string;
  }>;
  fast_mode?: string | null;
  fast_mode_source: string;
  verbosity?: string | null;
  verbosity_source: string;
  resolved_label?: string;
  unresolved_reason?: string | null;
  fallback_plan?: Array<{
    context_window_tokens?: number | null;
    context_window_source?: string | null;
    provider_id: string;
    provider_name?: string;
    provider_driver?: ModelProviderDriver;
    provider_enabled?: boolean;
    model?: string | null;
    model_source?: string;
    resolved_label?: string;
    reasoning_effort?: string | null;
    unresolved_reason?: string | null;
  }>;
  fallback_attempts?: Array<Record<string, unknown>>;
  fallback_used?: boolean;
  request_round?: number;
  max_tool_rounds?: number;
  tool_round_limit_source?: "agent" | "runtime";
  quota_exhausted_models?: Array<{ provider_id: string; model: string | null }>;
  context_compactions?: Array<Record<string, unknown>>;
};

// 耗时按单次尝试互斥统计，旧记录没有逐轮 Token 时不推算历史百分比。
export type AgentPerformance = {
  // 等待是排队与初始化的子项，旧记录没有原因时间点。
  queue_breakdown?: Record<string, number>;
  seconds: Partial<Record<"startup" | "workspace" | "dependencies" | "model_queue" | "provider_queue" | "resume_queue" | "inference" | "compaction" | "tools" | "other", number>>;
  snapshot_status?: string | null;
  requests: { inference: number; compaction: number };
  tool_calls: number;
  latest_context: { input_tokens: number; window_tokens: number } | null;
  peak_utilization: number | null;
};

export type RunDetail = RunSummary & {
  // 没有采样的历史任务不推断为零占用。
  resource_usage?: { peak_rss_bytes: number; cpu_seconds: number; cpu_percent: number; samples: number } | null;
  performance?: AgentPerformance | null;
  waits?: Array<{ kind: string; wait_key: string; started_at: number; deadline: number; status: string; detail: Record<string, unknown> }>;
  prompt: string;
  environment: Record<string, string>;
  config_revision?: string;
  final_message?: string | null;
  thread_id?: string | null;
  usage?: Record<string, unknown>;
  model_snapshot?: AgentModelSnapshot | null;
  children: RunSummary[];
};

export type RunLog = {
  id: number;
  run_id: string;
  created_at: number;
  stream: string;
  event_type: string;
  payload: string;
};

export type DiskSpaceWait = {
  volumes: { path: string; free_bytes: number | null; error?: string | null }[];
  required_bytes: number;
  next_check_at: number;
};

export type EventRecord = {
  disk_wait?: DiskSpaceWait | null;
  event_id: string;
  event_type: string;
  repository_id: string;
  number: number;
  status: string;
  attempts: number;
  error?: string | null;
  error_code?: string | null;
  retryable?: number | boolean | null;
  queue_reason?: string | null;
  unmatched_reason?: string | null;
  // 已通过 CI，但在正式调度前被更新扫描替代的规则。历史记录可缺省。
  post_ci_skipped_rules?: string[];
  trigger_count: number;
  sub_agent_count: number;
  agent_queued_count: number;
  agent_preparing_count: number;
  agent_running_count: number;
  agent_completed_count: number;
  agent_failed_count: number;
  agent_timed_out_count: number;
  agent_cancelled_count: number;
  // 自动去重属于已结束的运行，单独显示以免被计为异常。
  agent_deduplicated_count?: number;
  preflight_replacement_event_id?: string | null;
  occurred_at: string;
  origin: "scanner" | "manual";
  source_activity_id?: string | null;
  source_activity_type?: string | null;
  source_occurred_at?: string | null;
  source_event_id?: string | null;
  source_event_occurred_at?: string | null;
  preflight_status?: "running" | "success" | "failure" | "timed_out" | "error" | "waiting_for_space" | "superseded" | null;
  preflight_run_id?: string | null;
  preflight_exit_code?: number | null;
  preflight_failed_step?: string | null;
  preflight_error?: string | null;
  preflight_status_published?: number | boolean | null;
  preflight_reused?: number | boolean | null;
  created_at: number;
  updated_at: number;
};

export type EventDispatchDetail = QueueTiming & {
  idempotency_key: string;
  rule_name: string;
  agent_name: string;
  created_at: number;
  run_id?: string | null;
  root_run_id?: string | null;
  parent_run_id?: string | null;
  run_status?: string | null;
  run_error?: string | null;
  run_error_code?: string | null;
  run_retryable?: number | boolean | null;
  started_at?: number | null;
  finished_at?: number | null;
};

export type EventAgentRunSummary = QueueTiming & {
  run_id: string;
  root_run_id: string;
  parent_run_id?: string | null;
  idempotency_key: string;
  rule_name?: string | null;
  agent_name: string;
  run_status: string;
  run_error?: string | null;
  run_error_code?: string | null;
  run_retryable?: number | boolean | null;
  started_at: number;
  finished_at?: number | null;
};

export type EventPreflightSummary = QueueTiming & {
  // 后台已发现更新的提交、检查记录或关闭状态时禁用旧入口。
  rerun_blocked_reason?: string;
  // 同一运行在不同事件中可分别表示新执行和复用。
  reuse_reason?: string;
  // 历史记录可能没有本轮命令的采样峰值。
  peak_rss_bytes?: number | null;
  run_id: string;
  repository_id: string;
  number: number;
  head_sha: string;
  config_revision: string;
  status: "running" | "success" | "failure" | "timed_out" | "error" | "waiting_for_space" | "superseded";
  attempts: number;
  failed_step?: string | null;
  exit_code?: number | null;
  error?: string | null;
  status_published: number | boolean;
  started_at: number;
  finished_at?: number | null;
  reused: number | boolean;
  linked_at: number;
  // 事件卡片只展示诊断状态和脱敏原因，报告正文仍由 CI 详情按需加载。
  diagnosis_status?: PreflightDiagnosis["status"] | null;
  diagnosis_attempt?: number | null;
  diagnosis_error?: string | null;
  diagnosis_created_at?: number | null;
  diagnosis_finished_at?: number | null;
};

export type EventDetailRecord = EventRecord & {
  retry_pending?: boolean;
  change_request_url?: string | null;
  dispatches: EventDispatchDetail[];
  agent_runs: EventAgentRunSummary[];
  preflights?: EventPreflightSummary[];
  preflight?: EventPreflightSummary | null;
};

export type PreflightRunSummary = QueueTiming & {
  peak_rss_bytes?: number | null;
  disk_wait?: DiskSpaceWait | null;
  run_id: string;
  event_id?: string | null;
  repository_id: string;
  number?: number | null;
  head_sha: string;
  config_revision: string;
  trigger_source: "event" | "manual" | "warmup";
  branch?: string | null;
  phase: string;
  cache_path?: string | null;
  cancel_requested: number | boolean;
  status: "running" | "success" | "failure" | "timed_out" | "error" | "cancelled" | "waiting_for_space" | "superseded";
  attempts: number;
  failed_step?: string | null;
  exit_code?: number | null;
  error?: string | null;
  status_published: number | boolean;
  started_at: number;
  finished_at?: number | null;
  event_type?: string | null;
  change_request_title?: string | null;
  change_request_url?: string | null;
  linked_event_count: number;
  reused_event_count: number;
};

export type PreflightStepRunDetail = {
  history_count?: number;
  history_average_seconds?: number;
  step_index: number;
  name: string;
  command: string[];
  status: "pending" | "running" | "success" | "failure" | "timed_out" | "error" | "cancelled" | "skipped";
  timeout_seconds?: number | null;
  started_at?: number | null;
  finished_at?: number | null;
  exit_code?: number | null;
  error?: string | null;
};

export type PreflightRunDetail = Omit<PreflightRunSummary, "linked_event_count" | "reused_event_count" | "peak_rss_bytes"> & {
  // 仅终态且日志含测试器计时的详情才有测试分析。
  reuse_reason?: string;
  test_timings?: {
    shards: { index: number; total: number; files: number; seconds: number; step: string }[];
    slow_files: { kind: "Bun" | "pytest"; path: string; step: string; shard: string; samples: number; seconds: number }[];
    partial: boolean;
  };
  // 兼容旧记录及未进入执行阶段的运行。
  performance?: {
    snapshot?: "disabled" | "miss" | "hit" | "fallback" | "save_failed" | "interrupted";
    runtime_cache?: "miss" | "hit" | "fallback" | "save_failed" | "interrupted";
    snapshot_reason?: string;
    runtime_cache_reason?: string;
    runtime_restore_seconds?: number;
    runtime_save_seconds?: number;
    command_limit?: number;
    limit_reason?: string;
    peak_rss_bytes?: number;
    // 纯排队按本次 CI 的实际等待统计，旧记录只有按命令累加的 queue_seconds。
    queue_only_seconds?: number;
    queue_seconds?: number;
    script_stages?: { step: string; name: string; seconds: number }[];
    setup_seconds?: number;
    restore_seconds?: number;
    prepare_seconds?: number;
    save_seconds?: number;
    check_seconds?: number;
    cleanup_seconds?: number;
  } | null;
  diagnosis?: PreflightDiagnosis | null;
  // 已归档的失败轮次按时间倒序排列，报告只在当前成功记录中。
  diagnosis_history?: Omit<PreflightDiagnosis, "report">[];
  // 已发布 CI 终态后，附件仍可独立排队、上传或重试补链。
  log_delivery?: {
    status: "queued" | "running" | "completed" | "failed" | "obsolete";
    // 清理阶段不再发布报告或改写 CI 状态。
    cleanup_only?: boolean;
    attempts: number;
    error?: string | null;
  } | null;
  // 附件上传与 CI 结果独立，避免把上传失败展示成测试失败。
  log_upload?: {
    status: "uploading" | "completed" | "failed" | "obsolete";
    attempts: number;
    url?: string | null;
    error?: string | null;
  } | null;
  output: string;
  steps: PreflightStepRunDetail[];
  linked_events: Array<{
    event_id: string;
    event_type: string;
    status: string;
    occurred_at: string;
    reused: number | boolean;
    linked_at: number;
  }>;
};

export type PreflightDiagnosis = {
  preflight_run_id: string;
  attempt: number;
  agent_name: string;
  status: "queued" | "running" | "completed" | "failed" | "timed_out" | "cancelled" | "skipped";
  agent_run_id?: string | null;
  report: string;
  error?: string | null;
  comment_error?: string | null;
  created_at: number;
  finished_at?: number | null;
};
