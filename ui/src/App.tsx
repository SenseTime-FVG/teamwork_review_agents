import { createContext, useContext, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { createPortal } from "react-dom";
import {
  api,
  getToken,
  initialRunLogs,
  inspectSkillDirectory,
  isNotFound,
  loadManagedSkill,
  setToken as persistToken,
  streamPreflightLogs,
  streamRunLogs,
  uploadPromptFile,
  uploadSkillDirectory,
} from "./api";
import type { ManagedPromptFile, ManagedSkillDirectory } from "./api";
import { MarkdownMessage, RunMessageFeed } from "./RunMessageFeed";
import { agentTimingLive, durationLabel, eventTimeline, executionPhaseLabel, queueReasonLabel, shouldRefreshEventDetail } from "./agentPerformance";
import { AgentTiming, EventElapsed, HostCapacity, TotalElapsed } from "./AgentTiming";
import { ciExecutionSummary, ciReason, rerunCandidate } from "./ciAnalysis";
import { gitBytesText, gitProgressText, presentRunLogs } from "./runLogPresentation";
import { buildRunTimeline } from "./runTimeline";
import type { MessageFilter } from "./runTimeline";
import { CurlRuntimePanel } from "./CurlRuntimePanel";
import { createCodexCatalogRefresher, codexCatalogSourceLabel } from "./codexCatalogRefresh";
import { DEFAULT_WORKSPACE_CLEANUP, cleanupResultLabel, cleanupReleasedBytes, workspaceCleanupSummary } from "./workspaceCleanup";
import type { WorkspaceCleanupSchedule, WorkspaceCleanupStatus } from "./workspaceCleanup";
import { DetailNavigation, DetailTopbar, useDetailNavigation, useListPosition } from "./DetailTopbar";
import { remoteChange } from "./repositoryRemote";
import { beginSync, forgetSync, pendingSync, RepositorySyncPanel, syncFailure } from "./RepositorySync";
import type { SyncTicket } from "./RepositorySync";
import { useOperationError } from "./useOperationError";
import { UpdateGuard, useBrowserUpdates, useUpdateGuard } from "./browserUpdates";
import { followsLogEnd, useDrawerPosition, usePageLocation, useRestorePosition } from "./browserNavigation";
import { ChoiceCards } from "./ChoiceCards";
import { RepositorySkillEditor, SkillPolicyPicker } from "./SkillPolicyEditor";
import { Field } from "./Field";
import { AgentPicker } from "./AgentPicker";
import { DropdownChevron } from "./DropdownChevron";
import { EnvironmentNameInput } from "./EnvironmentNameInput";
import { repositoryVariableNames, type AgentPromptCatalog, type RepositoryEnvironmentProps } from "./repositoryEnvironment";
import { SkillDocumentFields, SkillDirectoryPicker, newSkillDocument, saveSkillFile, type SkillDocumentEditorState } from "./SkillAuthoring";
import { previewSkillId, uniqueSkillId, updateSkillReferences, type SkillIdDraft } from "./skillPolicy";
import { dedupDimensions, dedupLabels, dedupOptions, dedupSelection, dedupSetting } from "./ruleDeduplication";
import { hasGeneralReview, inspectDependencies, preflightDefaults, renameCheck, stepDependencies, type RepositoryPreflightProps } from "./repositoryPreflight";
import { QuickSetupWizard } from "./QuickSetupWizard";
import { agentEnvironmentDraft, isUnfilledPromptVariable, promptEnvironmentEntries, type PromptEnvironment } from "./agentPromptVariables";
import { manualTriggerEvent, activitySourceLabel, platformActivityStatus } from "./changeRequestActivity";
import { EXTERNAL_REASONING_LEVELS, reasoningEffortOptions, modelSupportsReasoningEffort, reasoningEffortPresentation } from "./reasoningEffort";
import {
  EVENT_STATUS_FILTER_OPTIONS, eventQueryStatuses, eventStatusPresentation, selectEventStatuses, unmatchedReasonLabel,
} from "./eventStatusPresentation";
import { overviewQuery, overviewRepositoryOptions, overviewStatusPath, toggleOverviewSort } from "./overviewScope";
import type { OverviewFilter, OverviewSortField } from "./overviewScope";
import { readOverviewFilter, readOverviewScope, saveOverviewFilter, saveOverviewScope, type OverviewList } from "./overviewPreferences";
import { createOverviewRefresher, reconnectState, RESTART_TIMEOUT_MS, visibleRefresh } from "./overviewRefresh";
import { createSingleFlight } from "./singleFlight";
import { runtimeHealth } from "./runtimeHealth";
import type { OverviewReconnect, OverviewRefreshState } from "./overviewRefresh";
import { preflightRunIdFromHash, withoutPreflightHash } from "./preflightDeepLink";
import { canRetryDiagnosis, copyDiagnosisMarkdown, diagnosisStatusLabel, eventDiagnosisBadge, shouldRefreshPreflight } from "./ciDiagnosisPresentation";
import { overviewSelectionRange, toggleOverviewRecords, refreshOverviewSelection, overviewSelectionScopeChanged } from "./overviewSelection";
import type { OverviewSelectionAnchor } from "./overviewSelection";
import { fitOverlayToViewport } from "./overlayPlacement";
import { DelayedTooltipButton } from "./DelayedTooltipButton";
import { TemporaryModelPanel } from "./TemporaryModelPanel";
import type { TemporaryModelActions } from "./TemporaryModelPanel";
import { activeTemporaryModel, DEFAULT_CONTEXT_WINDOW_TOKENS, formatContextWindow, providerContextWindow, inheritedProviderWindow, inheritedAgentWindow, contextWindowSourceLabel } from "./contextWindow";
import type { ContextWindow } from "./contextWindow";
import type {
  Agent,
  ChangeRequestDetailRecord,
  ChangeRequestRecord,
  CodexAccountStatus,
  CodexConnectionTestResult,
  CodexInheritedSetting,
  CodexLoginSession,
  CodexRuntimeConfig,
  CodexRuntimeOptions,
  ConfigDocument,
  EnvironmentMap,
  EnvironmentVariable,
  EventAgentRunSummary,
  EventDetailRecord,
  EventDispatchDetail,
  EventPreflightSummary,
  EventRecord,
  GitCommandDetail,
  ManualEventReplayBatchResponse,
  ManualLatestEventBatchResponse,
  ModelProviderConfig,
  ModelProviderDriver,
  ModelProviderSnapshot,
  ModelSelection,
  PreflightRunDetail,
  PreflightRunSummary,
  Repository,
  RepositoryAgentWorkspace,
  RepositoryAgentWorkspacePrepareStep,
  RepositoryGitDetail,
  RepositoryPreflight,
  RepositoryPreflightStep,
  RepositoryWorkspaceStatus,
  RepositoryWorkspaceWarmupStatus,
  Rule,
  ScheduledRule,
  RunDetail,
  RunLog,
  RunSummary,
  RuntimeStatus,
  Skill,
} from "./types";

type Tab = "overview" | "repositories" | "environment" | "model-providers" | "skills" | "agents" | "rules" | "runs";

// 展示名称独立于内部 ID，历史记录也按当前配置展示，未配置时兼容回退。
const RepositoryNamesContext = createContext<Record<string, string>>({});

function repositoryLabel(repository: Repository, includeId = false): string {
  const name = repository.display_name?.trim() || repository.id;
  return includeId && name !== repository.id ? `${name}（${repository.id}）` : name;
}

function RepositoryName({ id }: { id: string }) {
  const names = useContext(RepositoryNamesContext);
  return <span title={id}>{names[id] || id}</span>;
}

type OverviewPage = {
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
};

type PaginatedOverviewResponse<T> = OverviewPage & {
  items: T[];
};

type ExecutionTypeFilter = "all" | "agent" | "preflight";


type ExecutionStatusFilter = "waiting" | "running" | "success" | "failure" | "timed_out" | "cancelled";

type ExecutionFilter = {
  repositoryId: string;
  number: string;
  type: ExecutionTypeFilter;
  statuses: ExecutionStatusFilter[];
  limit: number | null;
};

type OverviewConfirmation = {
  kind: "discovered" | "latest" | "latest-batch" | "event-replay" | "event-replay-batch";
  changeRequests?: ChangeRequestRecord[];
  events?: EventRecord[];
  eyebrow: string;
  title: string;
  description: string;
  details: Array<{ label: string; value: string; mono?: boolean }>;
  impactTitle: string;
  impact: string;
  impactTone: "attention" | "quiet";
  safetyNote: string;
  confirmLabel: string;
};

type AgentActionConfirmation = {
  eyebrow?: string;
  title: string;
  description: string;
  details: Array<{ label: string; value: string; mono?: boolean }>;
  impactTitle: string;
  impact: string;
  cancelLabel?: string;
  confirmLabel: string;
  dangerous?: boolean;
};

type ProviderExposureConfirmation = {
  name: string;
  destination: "prompt" | "process";
  variable: EnvironmentVariable;
};

const DEFAULT_CHANGE_REQUEST_FILTER: OverviewFilter = {
  repositoryId: "",
  number: "",
  status: "",
  statuses: [],
  limit: 10,
  page: 1,
  sortBy: "updated_at",
  sortDirection: "desc",
};

const DEFAULT_EVENT_FILTER: OverviewFilter = {
  repositoryId: "",
  number: "",
  status: "",
  statuses: [],
  limit: 10,
  page: 1,
  sortBy: "occurred_at",
  sortDirection: "desc",
};

const EMPTY_OVERVIEW_PAGE: OverviewPage = {
  total: 0,
  page: 1,
  page_size: 10,
  total_pages: 1,
};

const DEFAULT_EXECUTION_FILTER: ExecutionFilter = {
  repositoryId: "",
  number: "",
  type: "all",
  statuses: [],
  limit: 20,
};

const EXECUTION_STATUS_OPTIONS: Array<{
  value: ExecutionStatusFilter;
  label: string;
}> = [
  { value: "waiting", label: "等待中" },
  { value: "running", label: "执行中" },
  { value: "success", label: "成功" },
  { value: "failure", label: "失败" },
  { value: "timed_out", label: "超时" },
  { value: "cancelled", label: "已取消" },
];

const CHANGE_REQUEST_STATUS_OPTIONS = [
  { value: "opened", label: "打开" },
  { value: "closed", label: "已关闭" },
  { value: "merged", label: "已合并" },
];

// 首次查询前恢复菜单原值，在版本更新可能触发整页重载之前保存当前筛选。
function useOverviewFilter(list: OverviewList) {
  const [filter, setFilter] = useState(() => {
    if (list === "change-requests") {
      return readOverviewFilter(list, DEFAULT_CHANGE_REQUEST_FILTER, CHANGE_REQUEST_STATUS_OPTIONS);
    }
    const saved = readOverviewFilter(list, DEFAULT_EVENT_FILTER, EVENT_STATUS_FILTER_OPTIONS);
    return { ...saved, statuses: selectEventStatuses([], saved.statuses) };
  });
  useLayoutEffect(() => saveOverviewFilter(list, filter), [list, filter]);
  return [filter, setFilter] as const;
}

// 筛选变化只立即刷新对应的数据源，其余列表和统计按自己的节奏轮询。
function useOverviewPolling(refresh: () => Promise<void>) {
  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => { void refresh(); }, 3000);
    return () => window.clearInterval(timer);
  }, [refresh]);
}

let bodyScrollLockCount = 0;
let bodyScrollOriginalOverflow: string | null = null;

function acquireBodyScrollLock(): () => void {
  if (bodyScrollLockCount === 0) {
    bodyScrollOriginalOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
  }
  bodyScrollLockCount += 1;
  let released = false;
  return () => {
    if (released) return;
    released = true;
    bodyScrollLockCount = Math.max(0, bodyScrollLockCount - 1);
    if (bodyScrollLockCount === 0) {
      document.body.style.overflow = bodyScrollOriginalOverflow ?? "";
      bodyScrollOriginalOverflow = null;
    }
  };
}

function useBodyScrollLock(active: boolean): void {
  useEffect(() => {
    if (!active) return undefined;
    return acquireBodyScrollLock();
  }, [active]);
}

const EMPTY_STATUS: RuntimeStatus = {
  paused: false,
  running_cycle: false,
  dispatching_events: false,
  config_revision: "",
  stats: { runs: {}, events: {}, change_requests: {} },
};

const EMPTY_CODEX_OPTIONS: CodexRuntimeOptions = {
  models: [],
  catalog_source: "unavailable",
  inherited_model: {
    value: null,
    source: "builtin",
    label: "继承 Codex CLI / 账号默认（UNK）",
  },
  codex_model: null,
  codex_model_source: "builtin",
  inherited_settings: {
    model_reasoning_effort: { value: null, source: "unknown", known: false },
    fast_mode: { value: null, source: "unknown", known: false },
    model_verbosity: { value: null, source: "unknown", known: false },
    personality: { value: null, source: "unknown", known: false },
    web_search: { value: null, source: "unknown", known: false },
  },
  user_model: null,
  user_config_path: "~/.codex/config.toml",
  codex_home: "~/.codex",
  binary: {},
  model_cache: { path: "~/.codex/models_cache.json" },
  user_mcp_servers: [],
  managed_sandbox: {
    enabled: true,
    fail_closed: true,
    available: false,
    platform: "未知",
    backend: null,
    error: "尚未读取运行时能力",
  },
};

const REASONING_LEVELS = ["low", "medium", "high", "xhigh", "max", "ultra"];

// 省略调度字段和新建规则共用后台默认值，让展示、校验和保存使用同一个周期。
const DEFAULT_SCHEDULE: ScheduledRule["schedule"] = {
  kind: "interval",
  interval_value: 1,
  interval_unit: "hours",
  cron: "0 * * * *",
  timezone: "Asia/Shanghai",
};

function normalizeDocument(value: Partial<ConfigDocument>): ConfigDocument {
  const scannerInput = { ...(value.scanner ?? {}) };
  const legacyPageSize = Number(scannerInput.page_size ?? 50);
  const legacyMaxPages = Number(scannerInput.max_pages ?? 2);
  const maxItems = Number(
    scannerInput.max_items_per_repository
      ?? legacyPageSize * legacyMaxPages,
  );
  delete scannerInput.max_pages;
  delete scannerInput.page_size;
  const runtimeInput = { ...(value.runtime ?? {}) };
  const codexInput = { ...(runtimeInput.codex ?? {}) };
  const modelProviders = value.model_providers ?? {
    "codex-cli": {
      display_name: "Codex CLI",
      driver: "codex_cli" as const,
      enabled: true,
    },
  };
  return {
    database: value.database ?? { path: "../data/teamwork-review-agents.db" },
    scanner: {
      interval_seconds: 300,
      max_concurrent_repositories: 2,
      max_items_per_repository: maxItems,
      emit_initial_events: false,
      ...scannerInput,
    },
    runtime: {
      max_concurrent_agents: 8,
      agent_concurrency_limit: 8,
      agent_active_limit: 12,
      model_request_limit: 8,
      agent_dynamic_concurrency: true,
      agent_min_concurrency: 1,
      agent_sample_interval_seconds: 5,
      lock_timeout_seconds: 300,
      lock_ttl_seconds: 120,
      max_sub_agent_depth: 2,
      max_agent_runs_per_root: 8,
      event_retry_count: 2,
      worktree_retention_days: 7,
      dependency_cache_retention_days: 7,
      codex_binary: "codex",
      inherit_user_mcp_servers: false,
      allowed_user_mcp_servers: [],
      repository_initialization_timeout_seconds: 1800,
      git_timeout_seconds: 600,
      agent_idle_timeout_seconds: 300,
      max_tool_rounds: 256,
      remote_ci_wait_timeout_seconds: 1800,
      ...runtimeInput,
      workspace_cleanup: { ...DEFAULT_WORKSPACE_CLEANUP, ...(runtimeInput.workspace_cleanup ?? {}) },
      managed_sandbox: {
        enabled: true,
        fail_closed: true,
        ...(runtimeInput.managed_sandbox ?? {}),
      },
      default_model: runtimeInput.default_model ?? {
        provider: "codex-cli",
      },
      default_model_fallbacks: runtimeInput.default_model_fallbacks ?? [],
      codex: {
        execution_mode: "model",
        fast_mode: "inherit",
        extra_config: {},
        ...codexInput,
      },
    },
    web: {
      host: "127.0.0.1",
      port: 8080,
      config_poll_seconds: 2,
      backend_auto_update: true,
      log_retention_days: 30,
      event_retention_days: 60,
      unmatched_event_retention_days: 30,
      event_retention_limit: 10000,
      standalone_ci_retention_days: 60,
      standalone_ci_retention_limit: 5000,
      standalone_agent_retention_days: 60,
      standalone_agent_retention_limit: 5000,
      ...(value.web ?? {}),
    },
    environment: { global: value.environment?.global ?? {} },
    providers: value.providers ?? {},
    model_providers: modelProviders,
    repositories: value.repositories ?? [],
    skills: value.skills ?? {},
    agents: value.agents ?? {},
    builtin_agents_version: value.builtin_agents_version ?? 0,
    skill_policy_version: 2,
    rules: value.rules ?? [],
    // 配置接口保留 YAML 的省略字段，仓库引用检查和规则详情沿用后台的默认范围与周期。
    scheduled_rules: (value.scheduled_rules ?? []).map(rule => ({
      ...rule,
      repositories: rule.repositories ?? [],
      schedule: { ...DEFAULT_SCHEDULE, ...rule.schedule },
    })),
  };
}

function createEmptyAgent(): Agent {
  return {
    prompt: "请处理当前 MR / PR。",
    sandbox: "workspace-write",
    home_mode: "inherit",
    network_access: true,
    network_domains: [],
    timeout_seconds: 1200,
    write_scopes: ["change_request", "workspace"],
    managed_comment: false,
    managed_comment_model_signature: false,
    managed_comment_model_signature_language: "zh",
    allowed_sub_agents: [],
    skills: [],
    environment: {},
  };
}

function timeText(timestamp?: number | null): string {
  return timestamp ? new Date(timestamp * 1000).toLocaleString("zh-CN") : "—";
}

function dateTimeText(value?: string | null): string {
  return value ? new Date(value).toLocaleString("zh-CN") : "—";
}

function executionQuery(filter: ExecutionFilter): string {
  const parameters = new URLSearchParams();
  if (filter.limit === null) {
    parameters.set("all_records", "true");
  } else {
    parameters.set("limit", String(filter.limit));
  }
  if (filter.repositoryId) parameters.set("repository_id", filter.repositoryId);
  if (/^\d+$/.test(filter.number) && Number(filter.number) > 0) {
    parameters.set("number", filter.number);
  }
  filter.statuses.forEach((status) => parameters.append("status_group", status));
  return parameters.toString();
}

function executionStatusMatches(
  kind: "agent" | "preflight",
  status: string,
  filters: ExecutionStatusFilter[],
): boolean {
  if (filters.length === 0) return true;
  const groups: Record<ExecutionStatusFilter, string[]> = kind === "agent"
    ? {
        waiting: ["queued", "preparing"],
        running: ["running"],
        success: ["completed"],
        failure: ["failed"],
        timed_out: ["timed_out"],
        cancelled: ["cancelled"],
      }
    : {
        waiting: ["waiting_for_space"],
        running: ["running"],
        success: ["success"],
        failure: ["failure", "error"],
        timed_out: ["timed_out"],
        cancelled: ["cancelled"],
      };
  return filters.some((filter) => groups[filter].includes(status));
}

function shortRevision(revision?: string): string {
  return revision ? revision.slice(0, 9) : "—";
}

function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    queued: "排队中",
    preparing: "准备工作区",
    running: "执行中",
    completed: "已完成",
    failed: "失败",
    timed_out: "超时",
    cancelled: "已取消",
    pending: "待处理",
    processing: "处理中",
    unmatched: "未触发",
    triggered: "已触发",
    opened: "打开",
    closed: "已关闭",
    merged: "已合并",
  };
  return labels[status] ?? status;
}

function workspaceStatusLabel(status?: string | null): string {
  const labels: Record<string, string> = {
    active: "使用中",
    removed: "已清理",
    retained: "待清理",
    inherited: "继承父工作区",
    "not-created": "未创建",
  };
  return status ? labels[status] ?? status : "未知";
}

type SelectOption = { value: string; label: string };

function SelectControl(props: {
  value: string;
  onChange: (value: string) => void;
  options: SelectOption[];
  // 允许同一行的不同控件共用箭头，其余选择器保留原样。
  chevron?: ReactNode;
  ariaLabel?: string;
  ariaLabelledBy?: string;
  className?: string;
  disabled?: boolean;
  fitContent?: boolean;
}) {
  const controlId = useId();
  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [openUpward, setOpenUpward] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const listboxId = `${controlId}-options`;
  const selectedIndex = props.options.findIndex((option) => option.value === props.value);
  const selectedOption = selectedIndex >= 0 ? props.options[selectedIndex] : props.options[0];

  useEffect(() => {
    if (props.disabled) setOpen(false);
  }, [props.disabled]);

  useEffect(() => {
    if (!open) return undefined;
    const closeOnOutsideClick = (event: PointerEvent) => {
      if (!containerRef.current?.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener("pointerdown", closeOnOutsideClick);
    return () => document.removeEventListener("pointerdown", closeOnOutsideClick);
  }, [open]);

  useLayoutEffect(() => {
    if (!open) return undefined;
    const updatePlacement = () => {
      const trigger = triggerRef.current;
      const menu = menuRef.current;
      if (!trigger || !menu) return;
      const bounds = trigger.getBoundingClientRect();
      if (props.fitContent) {
        // 菜单可宽于触发器，但不超出当前视口；只对仓库选择器启用。
        const viewportWidth = document.documentElement.clientWidth;
        menu.style.minWidth = `${Math.min(bounds.width, Math.max(0, viewportWidth - 16))}px`;
        menu.style.maxWidth = `${Math.max(0, viewportWidth - 16)}px`;
        const placement = fitOverlayToViewport(bounds.left, menu.offsetWidth, viewportWidth);
        menu.style.left = `${placement.left - bounds.left}px`;
      }
      // 向导的页眉和页脚固定，变量来源菜单在正文可见范围内选择展开方向。
      const body = trigger.closest(".quick-setup-body")?.getBoundingClientRect();
      const spaceAbove = bounds.top - (body?.top ?? 0);
      const spaceBelow = (body?.bottom ?? window.innerHeight) - bounds.bottom;
      setOpenUpward(spaceBelow < menu.offsetHeight + 8 && spaceAbove > spaceBelow);
    };
    updatePlacement();
    window.addEventListener("resize", updatePlacement);
    window.addEventListener("scroll", updatePlacement, true);
    return () => {
      window.removeEventListener("resize", updatePlacement);
      window.removeEventListener("scroll", updatePlacement, true);
    };
  }, [open, props.options, props.fitContent]);

  useEffect(() => {
    if (!open || activeIndex < 0) return;
    document.getElementById(`${controlId}-option-${activeIndex}`)?.scrollIntoView({ block: "nearest" });
  }, [activeIndex, controlId, open]);

  function openOptions(direction: "first" | "last" = "first") {
    if (props.disabled || !props.options.length) return;
    const fallbackIndex = direction === "last" ? props.options.length - 1 : 0;
    setActiveIndex(selectedIndex >= 0 ? selectedIndex : fallbackIndex);
    setOpen(true);
  }

  function selectOption(index: number) {
    const option = props.options[index];
    if (!option) return;
    props.onChange(option.value);
    setOpen(false);
    triggerRef.current?.focus();
  }

  return (
    <div className={`select-combobox ${open ? "open" : ""} ${props.className ?? ""}`.trim()} ref={containerRef}>
      <button
        ref={triggerRef}
        className="select-combobox-trigger"
        type="button"
        role="combobox"
        aria-label={props.ariaLabel}
        aria-labelledby={props.ariaLabelledBy}
        aria-expanded={open}
        aria-controls={listboxId}
        aria-haspopup="listbox"
        aria-activedescendant={open && activeIndex >= 0 ? `${controlId}-option-${activeIndex}` : undefined}
        disabled={props.disabled}
        title={props.fitContent ? selectedOption?.label : undefined}
        onClick={() => {
          if (open) setOpen(false);
          else openOptions();
        }}
        onKeyDown={(event) => {
          if (event.key === "Escape") {
            setOpen(false);
            return;
          }
          if (event.key === "Tab") {
            setOpen(false);
            return;
          }
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            if (!open) {
              openOptions(event.key === "ArrowUp" ? "last" : "first");
              return;
            }
            const offset = event.key === "ArrowDown" ? 1 : -1;
            setActiveIndex((current) => (
              current < 0
                ? 0
                : (current + offset + props.options.length) % props.options.length
            ));
            return;
          }
          if (open && event.key === "Home") {
            event.preventDefault();
            setActiveIndex(0);
            return;
          }
          if (open && event.key === "End") {
            event.preventDefault();
            setActiveIndex(props.options.length - 1);
            return;
          }
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            if (open) selectOption(activeIndex);
            else openOptions();
          }
        }}
      >
        <span>{selectedOption?.label ?? props.value}</span>
        <span className="select-combobox-chevron" aria-hidden="true">{props.chevron ?? "⌄"}</span>
      </button>
      {open && (
        <div
          ref={menuRef}
          id={listboxId}
          className={`select-combobox-options ${openUpward ? "open-upward" : ""} ${props.fitContent ? "fit-content" : ""}`}
          role="listbox"
          aria-label={props.ariaLabel}
          aria-labelledby={props.ariaLabelledBy}
        >
          {props.options.map((option, index) => (
            <button
              id={`${controlId}-option-${index}`}
              key={option.value}
              type="button"
              role="option"
              aria-selected={option.value === props.value}
              title={props.fitContent ? option.label : undefined}
              className={`select-combobox-option ${index === activeIndex ? "active" : ""} ${option.value === props.value ? "selected" : ""}`}
              onMouseDown={(event) => event.preventDefault()}
              onMouseEnter={() => setActiveIndex(index)}
              onClick={() => selectOption(index)}
            >
              <span className="select-combobox-check" aria-hidden="true">{option.value === props.value ? "✓" : ""}</span>
              <span>{option.label}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function MultiSelectControl(props: {
  values: string[];
  onChange: (values: string[]) => void;
  options: SelectOption[];
  allLabel: string;
  selectionSummary?: (labels: string[]) => string;
  ariaLabel?: string;
  ariaLabelledBy?: string;
  className?: string;
  disabled?: boolean;
}) {
  const controlId = useId();
  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [openUpward, setOpenUpward] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const listboxId = `${controlId}-options`;
  const menuOptions = useMemo(
    () => [{ value: "", label: props.allLabel }, ...props.options],
    [props.allLabel, props.options],
  );
  const selectedLabels = props.options
    .filter((option) => props.values.includes(option.value))
    .map((option) => option.label);
  const triggerLabel = selectedLabels.length > 0
    ? props.selectionSummary?.(selectedLabels) ?? selectedLabels.join("、")
    : props.allLabel;

  useEffect(() => {
    if (props.disabled) setOpen(false);
  }, [props.disabled]);

  useEffect(() => {
    if (!open) return undefined;
    const closeOnOutsideClick = (event: PointerEvent) => {
      if (!containerRef.current?.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener("pointerdown", closeOnOutsideClick);
    return () => document.removeEventListener("pointerdown", closeOnOutsideClick);
  }, [open]);

  useLayoutEffect(() => {
    if (!open) return undefined;
    const updatePlacement = () => {
      const trigger = triggerRef.current;
      const menu = menuRef.current;
      if (!trigger || !menu) return;
      const bounds = trigger.getBoundingClientRect();
      const spaceAbove = bounds.top;
      const spaceBelow = window.innerHeight - bounds.bottom;
      setOpenUpward(spaceBelow < menu.offsetHeight + 8 && spaceAbove > spaceBelow);
    };
    updatePlacement();
    window.addEventListener("resize", updatePlacement);
    window.addEventListener("scroll", updatePlacement, true);
    return () => {
      window.removeEventListener("resize", updatePlacement);
      window.removeEventListener("scroll", updatePlacement, true);
    };
  }, [menuOptions.length, open]);

  useEffect(() => {
    if (!open || activeIndex < 0) return;
    document.getElementById(`${controlId}-option-${activeIndex}`)?.scrollIntoView({ block: "nearest" });
  }, [activeIndex, controlId, open]);

  function isSelected(value: string): boolean {
    return value ? props.values.includes(value) : props.values.length === 0;
  }

  function openOptions(direction: "first" | "last" = "first") {
    if (props.disabled || !menuOptions.length) return;
    const selectedIndex = menuOptions.findIndex((option) => isSelected(option.value));
    const fallbackIndex = direction === "last" ? menuOptions.length - 1 : 0;
    setActiveIndex(selectedIndex >= 0 ? selectedIndex : fallbackIndex);
    setOpen(true);
  }

  function toggleOption(index: number) {
    const option = menuOptions[index];
    if (!option) return;
    if (!option.value) {
      props.onChange([]);
      return;
    }
    props.onChange(
      props.values.includes(option.value)
        ? props.values.filter((value) => value !== option.value)
        : [...props.values, option.value],
    );
  }

  return (
    <div className={`select-combobox ${open ? "open" : ""} ${props.className ?? ""}`.trim()} ref={containerRef}>
      <button
        ref={triggerRef}
        className="select-combobox-trigger"
        type="button"
        role="combobox"
        aria-label={props.ariaLabel}
        aria-labelledby={props.ariaLabelledBy}
        aria-expanded={open}
        aria-controls={listboxId}
        aria-haspopup="listbox"
        aria-activedescendant={open && activeIndex >= 0 ? `${controlId}-option-${activeIndex}` : undefined}
        disabled={props.disabled}
        onClick={() => {
          if (open) setOpen(false);
          else openOptions();
        }}
        onKeyDown={(event) => {
          if (event.key === "Escape" || event.key === "Tab") {
            setOpen(false);
            return;
          }
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            if (!open) {
              openOptions(event.key === "ArrowUp" ? "last" : "first");
              return;
            }
            const offset = event.key === "ArrowDown" ? 1 : -1;
            setActiveIndex((current) => (
              current < 0
                ? 0
                : (current + offset + menuOptions.length) % menuOptions.length
            ));
            return;
          }
          if (open && event.key === "Home") {
            event.preventDefault();
            setActiveIndex(0);
            return;
          }
          if (open && event.key === "End") {
            event.preventDefault();
            setActiveIndex(menuOptions.length - 1);
            return;
          }
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            if (open) toggleOption(activeIndex);
            else openOptions();
          }
        }}
      >
        <span>{triggerLabel}</span>
        <span className="select-combobox-chevron" aria-hidden="true">⌄</span>
      </button>
      {open && (
        <div
          ref={menuRef}
          id={listboxId}
          className={`select-combobox-options ${openUpward ? "open-upward" : ""}`}
          role="listbox"
          aria-multiselectable="true"
          aria-label={props.ariaLabel}
          aria-labelledby={props.ariaLabelledBy}
        >
          {menuOptions.map((option, index) => {
            const selected = isSelected(option.value);
            return (
              <button
                id={`${controlId}-option-${index}`}
                key={option.value || "__all__"}
                type="button"
                role="option"
                aria-selected={selected}
                className={`select-combobox-option ${index === activeIndex ? "active" : ""} ${selected ? "selected" : ""}`}
                onMouseDown={(event) => event.preventDefault()}
                onMouseEnter={() => setActiveIndex(index)}
                onClick={() => toggleOption(index)}
              >
                <span className="select-combobox-check" aria-hidden="true">{selected ? "✓" : ""}</span>
                <span>{option.label}</span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

function SelectField(props: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  options: SelectOption[];
  help?: string;
  className?: string;
  disabled?: boolean;
  fitContent?: boolean;
}) {
  const fieldId = useId();

  return (
    <div className={`field select-field ${props.className ?? ""}`.trim()}>
      <span id={`${fieldId}-label`}>{props.label}</span>
      <SelectControl
        value={props.value}
        onChange={props.onChange}
        options={props.options}
        ariaLabelledBy={`${fieldId}-label`}
        disabled={props.disabled}
        fitContent={props.fitContent}
      />
      {props.help && <small>{props.help}</small>}
    </div>
  );
}

function MultiSelectField(props: {
  label: string;
  values: string[];
  onChange: (values: string[]) => void;
  options: SelectOption[];
  allLabel: string;
  selectionSummary?: (labels: string[]) => string;
  className?: string;
  disabled?: boolean;
}) {
  const fieldId = useId();

  return (
    <div className={`field select-field ${props.className ?? ""}`.trim()}>
      <span id={`${fieldId}-label`}>{props.label}</span>
      <MultiSelectControl
        values={props.values}
        onChange={props.onChange}
        options={props.options}
        allLabel={props.allLabel}
        selectionSummary={props.selectionSummary}
        ariaLabelledBy={`${fieldId}-label`}
        disabled={props.disabled}
      />
    </div>
  );
}

function ModelField(props: {
  id: string;
  label: string;
  value: string;
  placeholder: string;
  models: CodexRuntimeOptions["models"];
  onChange: (value: string) => void;
  help?: string;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(-1);
  const listboxId = `${props.id}-options`;
  const filteredModels = useMemo(() => {
    const normalized = query.trim().toLowerCase();
    if (!normalized) return props.models;
    return props.models.filter((model) => (
      model.slug.toLowerCase().includes(normalized)
      || model.display_name.toLowerCase().includes(normalized)
    ));
  }, [props.models, query]);

  useEffect(() => {
    if (!open) return undefined;
    const closeOnOutsideClick = (event: PointerEvent) => {
      if (!containerRef.current?.contains(event.target as Node)) {
        setOpen(false);
        setQuery("");
      }
    };
    document.addEventListener("pointerdown", closeOnOutsideClick);
    return () => document.removeEventListener("pointerdown", closeOnOutsideClick);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const currentIndex = filteredModels.findIndex((model) => model.slug === props.value);
    setActiveIndex(currentIndex >= 0 ? currentIndex : filteredModels.length ? 0 : -1);
  }, [filteredModels, open, props.value]);

  useEffect(() => {
    if (!open || activeIndex < 0) return;
    document.getElementById(`${props.id}-option-${activeIndex}`)?.scrollIntoView({ block: "nearest" });
  }, [activeIndex, open, props.id]);

  function openAllModels() {
    setQuery("");
    setOpen(true);
  }

  function selectModel(model: CodexRuntimeOptions["models"][number]) {
    props.onChange(model.slug);
    setOpen(false);
    setQuery("");
  }

  return (
    <div className="field model-field" ref={containerRef}>
      <span id={`${props.id}-label`}>{props.label}</span>
      <div className={`model-combobox ${open ? "open" : ""}`}>
        <input
          ref={inputRef}
          id={props.id}
          value={props.value}
          placeholder={props.placeholder}
          role="combobox"
          aria-labelledby={`${props.id}-label`}
          aria-expanded={open}
          aria-controls={listboxId}
          aria-autocomplete="list"
          aria-activedescendant={open && activeIndex >= 0 ? `${props.id}-option-${activeIndex}` : undefined}
          autoComplete="off"
          onFocus={openAllModels}
          onClick={() => {
            if (!open) openAllModels();
          }}
          onChange={(event) => {
            props.onChange(event.target.value);
            setQuery(event.target.value);
            setOpen(true);
          }}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              setOpen(false);
              setQuery("");
              return;
            }
            if (event.key === "Tab") {
              setOpen(false);
              setQuery("");
              return;
            }
            if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              if (!open) {
                openAllModels();
                return;
              }
              if (!filteredModels.length) return;
              const offset = event.key === "ArrowDown" ? 1 : -1;
              setActiveIndex((current) => (
                current < 0
                  ? 0
                  : (current + offset + filteredModels.length) % filteredModels.length
              ));
              return;
            }
            if (event.key === "Enter" && open && activeIndex >= 0) {
              event.preventDefault();
              const model = filteredModels[activeIndex];
              if (model) selectModel(model);
            }
          }}
        />
        <button
          className="model-combobox-toggle"
          type="button"
          aria-label={open ? "关闭模型候选" : "展开全部模型候选"}
          aria-expanded={open}
          aria-controls={listboxId}
          onClick={() => {
            if (open) {
              setOpen(false);
              setQuery("");
            } else {
              openAllModels();
              inputRef.current?.focus();
            }
          }}
        ><span aria-hidden="true">⌄</span></button>
        {open && (
          <div className="model-combobox-options" id={listboxId} role="listbox" aria-labelledby={`${props.id}-label`}>
            {filteredModels.length ? filteredModels.map((model, index) => (
              <button
                id={`${props.id}-option-${index}`}
                key={model.slug}
                type="button"
                role="option"
                aria-selected={model.slug === props.value}
                className={`model-combobox-option ${index === activeIndex ? "active" : ""} ${model.slug === props.value ? "selected" : ""}`}
                onMouseDown={(event) => event.preventDefault()}
                onMouseEnter={() => setActiveIndex(index)}
                onClick={() => selectModel(model)}
              >
                <span>{model.display_name}</span>
                <small>{model.slug}</small>
              </button>
            )) : (
              <div className="model-combobox-empty">
                {props.models.length ? "没有匹配模型，可继续手工填写模型 ID" : "没有可用候选，可继续手工填写模型 ID"}
              </div>
            )}
          </div>
        )}
      </div>
      {props.help && <small>{props.help}</small>}
    </div>
  );
}

function CommitField(props: {
  label: string;
  value: string;
  onCommit: (value: string) => boolean;
  className?: string;
}) {
  const [draft, setDraft] = useState(props.value);
  useEffect(() => setDraft(props.value), [props.value]);
  return (
    <label className={`field ${props.className ?? ""}`}>
      <span>{props.label}</span>
      <input
        className="mono"
        value={draft}
        onChange={(event) => setDraft(event.target.value)}
        onBlur={() => {
          if (!props.onCommit(draft.trim())) setDraft(props.value);
        }}
      />
    </label>
  );
}

function Toggle(props: { label: string; checked: boolean; disabled?: boolean; onChange: (value: boolean) => void }) {
  return (
    <label className={`toggle-row ${props.disabled ? "disabled" : ""}`}>
      <button
        type="button"
        role="switch"
        aria-checked={props.checked}
        disabled={props.disabled}
        className={`toggle ${props.checked ? "active" : ""}`}
        onClick={() => props.onChange(!props.checked)}
      >
        <span />
      </button>
      {props.label}
    </label>
  );
}

function NetworkDomainsField(props: {
  value: string[];
  onChange: (value: string[]) => void;
}) {
  const serialized = props.value.join("\n");
  const [draft, setDraft] = useState(serialized);
  useEffect(() => setDraft(serialized), [serialized]);
  function apply() {
    const domains = Array.from(new Set(
      draft
        .split(/[\n,]/)
        .map((value) => value.trim().toLowerCase())
        .filter(Boolean),
    ));
    props.onChange(domains);
    setDraft(domains.join("\n"));
  }
  return (
    <label className="field network-domain-field">
      <span>可选域名白名单</span>
      <textarea
        className="mono"
        rows={4}
        value={draft}
        placeholder={"api.github.com\n*.github.com\n**.example.com"}
        onChange={(event) => setDraft(event.target.value)}
        onBlur={apply}
      />
      <small>每行或逗号分隔一个域名；留空表示不限制目标域名。</small>
    </label>
  );
}

function MultiSelect(props: {
  label: string;
  values: string[];
  options: string[];
  optionLabels?: Record<string, string>;
  onChange: (values: string[]) => void;
  emptySummary?: string;
  help?: string;
}) {
  function toggle(option: string) {
    props.onChange(
      props.values.includes(option)
        ? props.values.filter((value) => value !== option)
        : [...props.values, option],
    );
  }

  return (
    <div className="multi-choice-field">
      <div className="multi-choice-head">
        <span>{props.label}</span>
        <small>{props.values.length ? `已选择 ${props.values.length} 个` : props.emptySummary ?? "已选择 0 个"}</small>
      </div>
      {props.options.length === 0 ? (
        <div className="multi-choice-empty">暂无可选项</div>
      ) : (
        <div className="multi-choice-list">
          {props.options.map((option) => {
            const checked = props.values.includes(option);
            return (
              <label className={`multi-choice-option ${checked ? "selected" : ""}`} key={option}>
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={() => toggle(option)}
                />
                <span>{props.optionLabels?.[option] ?? option}</span>
              </label>
            );
          })}
        </div>
      )}
      <small className="multi-choice-help">{props.help ?? "直接点击选项即可多选或取消，不需要按 Command / Ctrl。"}</small>
    </div>
  );
}

function PromptFilePicker(props: {
  value: string;
  onChange: (value: string) => void;
  onRefresh: () => void;
}) {
  const [files, setFiles] = useState<ManagedPromptFile[]>([]);
  const [uploading, setUploading] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  const loadFiles = useCallback(async () => {
    try {
      setFiles(await api<ManagedPromptFile[]>("/api/prompt-files"));
      setError("");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "读取 Prompt 文件失败");
    }
  }, []);

  useEffect(() => { void loadFiles(); }, [loadFiles]);

  async function importFile(file?: File) {
    if (!file) return;
    setUploading(true);
    setError("");
    setMessage("");
    try {
      const imported = await uploadPromptFile(file);
      props.onChange(imported.path);
      props.onRefresh();
      setMessage(`已导入 ${imported.name}`);
      await loadFiles();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "导入 Prompt 文件失败");
    } finally {
      setUploading(false);
    }
  }

  return (
    <div className="prompt-file-picker">
      <Field
        label="Prompt 文件路径"
        value={props.value}
        onChange={props.onChange}
        placeholder="./prompts/reviewer.md"
        help="相对路径以 config.yaml 所在目录为基准"
      />
      <div className="prompt-file-actions">
        <SelectControl
          value=""
          ariaLabel="选择已有 Prompt"
          className="prompt-file-select"
          options={[
            { value: "", label: "选择已有 Prompt…" },
            ...files.map((file) => ({ value: file.path, label: file.name })),
          ]}
          onChange={(value) => {
            if (value) {
              props.onChange(value);
              if (value === props.value) props.onRefresh();
            }
          }}
        />
        <label className={`button secondary file-button ${uploading ? "disabled" : ""}`}>
          {uploading ? "正在导入…" : "从电脑选择并导入"}
          <input
            type="file"
            accept=".md,.txt,text/markdown,text/plain"
            disabled={uploading}
            onChange={(event) => {
              void importFile(event.target.files?.[0]);
              event.target.value = "";
            }}
          />
        </label>
        <button className="button secondary" type="button" onClick={() => {
          void loadFiles();
          props.onRefresh();
        }}>刷新列表</button>
      </div>
      <p className="field-help">选择的文件会复制到配置目录的 `./prompts/`，支持 UTF-8 编码的 `.md` 和 `.txt`，最大 1 MiB。</p>
      {message && <p className="inline-message success-text">{message}</p>}
      {error && <p className="inline-message error-text">{error}</p>}
    </div>
  );
}

function normalizeVariable(value: EnvironmentMap[string]): EnvironmentVariable {
  if (value && typeof value === "object") {
    return {
      value: value.value,
      from_system: value.from_system,
      secret: value.secret ?? false,
      expose_to_prompt: value.expose_to_prompt ?? !(value.secret ?? false),
      expose_to_process: value.expose_to_process ?? true,
    };
  }
  return {
    value: value == null ? "" : String(value),
    secret: false,
    expose_to_prompt: true,
    expose_to_process: true,
  };
}

function providerCredentialNames(document: ConfigDocument): Set<string> {
  return new Set(
    Object.values(document.providers)
      .map((provider) => String(provider.token_env ?? "").trim())
      .filter(Boolean),
  );
}

function protectProviderVariable(
  name: string,
  variable: EnvironmentVariable,
  protectedNames: ReadonlySet<string>,
): EnvironmentVariable {
  if (!protectedNames.has(name)) return variable;
  return {
    ...variable,
    secret: true,
  };
}

function EnvironmentEditor(props: {
  title: string;
  description?: string;
  value: EnvironmentMap;
  onChange: (value: EnvironmentMap) => void;
  compact?: boolean;
  processOnly?: boolean;
  protectedNames?: ReadonlySet<string>;
  prompt?: PromptEnvironment;
  candidates?: string[];
  secretNames?: ReadonlySet<string>;
  managedCredential?: RepositoryEnvironmentProps["managedCredential"];
  onRemoveGroup?: () => void;
}) {
  const protectedNames = props.protectedNames ?? new Set<string>();
  const [adding, setAdding] = useState(false);
  // 只在选中候选或回车确认时定位值输入框，失焦时保留用户选择的目标。
  const focusValueName = useRef<string | null>(null);
  // 未填值的临时开关不进入 Agent 草稿。
  const [pending, setPending] = useState<Record<string, EnvironmentVariable>>({});
  const entries = props.prompt
    ? promptEnvironmentEntries(props.value, props.prompt, protectedNames, pending)
    : Object.entries(props.value);
  const [exposureConfirmation, setExposureConfirmation] = useState<ProviderExposureConfirmation | null>(null);

  // 公共变量和仓库内的独立变量可以重名，但同一个编辑区不能覆盖已有条目。
  function commitName(old: string, name: string, variable: EnvironmentVariable, focusValue: boolean): boolean {
    if (Object.hasOwn(props.value, name) || props.managedCredential?.name === name) return false;
    if (focusValue) focusValueName.current = name;
    const secret = props.secretNames?.has(name);
    update(old, name, secret ? { ...variable, secret: true, expose_to_prompt: false } : variable);
    setAdding(false);
    return true;
  }

  function update(name: string, nextName: string, variable: EnvironmentVariable) {
    const next = { ...props.value };
    if (name !== nextName) delete next[name];
    if (name === nextName && props.prompt
      && isUnfilledPromptVariable(name, variable, props.prompt, props.value)) {
      setPending({ ...pending, [name]: variable });
      if (Object.hasOwn(props.value, name)) {
        delete next[name];
        props.onChange(next);
      }
      return;
    }
    if (nextName) {
      const becameProviderCredential = !protectedNames.has(name) && protectedNames.has(nextName);
      next[nextName] = props.processOnly ? { ...variable, expose_to_prompt: false } : protectProviderVariable(
        nextName,
        becameProviderCredential
          ? { ...variable, expose_to_prompt: false, expose_to_process: true }
          : variable,
        protectedNames,
      );
    }
    props.onChange(next);
  }

  function changeExposure(
    name: string,
    variable: EnvironmentVariable,
    destination: "prompt" | "process",
    checked: boolean,
  ) {
    if (protectedNames.has(name) && checked) {
      setExposureConfirmation({ name, destination, variable });
      return;
    }
    update(name, name, {
      ...variable,
      [destination === "prompt" ? "expose_to_prompt" : "expose_to_process"]: checked,
    });
  }

  const exposureConfirmationModel: AgentActionConfirmation | null = exposureConfirmation
    ? {
        eyebrow: "PROVIDER TOKEN EXPOSURE",
        title: exposureConfirmation.destination === "prompt"
          ? "允许 Provider Token 进入 Prompt？"
          : "允许 Provider Token 进入进程？",
        description: exposureConfirmation.destination === "prompt"
          ? "开启后，Token 明文会写入渲染后的 Agent Prompt。"
          : "开启后，Token 会作为环境变量传入相关执行进程。",
        details: [
          { label: "变量名", value: exposureConfirmation.name, mono: true },
          {
            label: "暴露范围",
            value: exposureConfirmation.destination === "prompt"
              ? "Agent Prompt"
              : props.prompt ? "当前 Agent 与工具命令" : "Agent、工具命令与仓库 CI",
          },
          { label: "Secret 保护", value: "保持启用，日志与配置历史继续脱敏" },
        ],
        impactTitle: "该操作会扩大凭据可见范围",
        impact: exposureConfirmation.destination === "prompt"
          ? "模型将能够读取该 Token，并可能在回复、工具参数或其他输出中泄露它。仅在确有需要且已接受风险时开启。"
          : "Agent 执行的命令、工具和仓库代码将能够读取该 Token，并可能使用或外传它。仅在确有需要且已接受风险时开启。",
        cancelLabel: "保持关闭",
        confirmLabel: "确认开启",
        dangerous: true,
      }
    : null;

  return (
    <>
      <section className={props.compact ? "nested-section" : "section-card"}>
        <div className="section-title-row">
          <div>
            <h2>{props.title}</h2>
            <p>{props.description ?? "仓库内 Agent 独立配置优先，其次是仓库公共、Agent 自身和全局配置。"}</p>
          </div>
          <div className="button-group">
            <button type="button" className="button secondary"
              // 点击取消时先保留焦点，避免变量名输入框失焦后自动提交。
              onMouseDown={(event) => { if (adding) event.preventDefault(); }}
              onClick={() => props.candidates ? setAdding(!adding) : props.onChange({ ...props.value, NEW_VARIABLE: "" })}>
              {adding ? "取消添加" : "+ 添加变量"}
            </button>
            {props.onRemoveGroup && <button type="button" className="button danger"
              aria-label={`删除 ${props.title} 的独立环境变量`} onClick={props.onRemoveGroup}>删除配置</button>}
          </div>
        </div>
        {props.prompt?.error && <p role="status" className="inline-message error-text">未能识别 Prompt 变量，{props.prompt.error}</p>}
        {/* 向导中凭证只在第 2 步编辑，这里不接收或回填凭证原值。 */}
        {props.managedCredential && <div className="setup-managed-credential">
          <strong className="mono">{props.managedCredential.name}</strong>
          <span>********</span><span>{props.managedCredential.source} · 在第 2 步修改</span>
        </div>}
        {entries.length === 0 && !adding && !props.managedCredential && <div className="empty">还没有配置环境变量</div>}
        <div className="env-list">
          {adding && props.candidates && <div className="env-row env-add-row">
            <EnvironmentNameInput name="" candidates={props.candidates}
              onCommit={(name, focus) => commitName("", name, normalizeVariable(""), focus)} />
            <small>选择已有变量名，或输入自定义名称后按回车</small>
          </div>}
          {entries.map(([name, raw]) => {
            const placeholder = !Object.hasOwn(props.value, name);
            const isProviderCredential = protectedNames.has(name);
            const variable = protectProviderVariable(
              name,
              normalizeVariable(raw),
              protectedNames,
            );
            const source = variable.from_system !== undefined ? "system" : "value";
            return (
              <div className={`env-row ${isProviderCredential ? "provider-credential" : ""}`} key={name}>
                <div className="env-name-cell">
                  {placeholder ? (
                    <input className="mono" readOnly value={name} aria-label="Prompt 变量名" title="变量名来自 Prompt" />
                  ) : props.candidates ? <EnvironmentNameInput name={name} candidates={props.candidates}
                    onCommit={(nextName, focus) => commitName(name, nextName, variable, focus)} /> : <CommitField
                    label=""
                    value={name}
                    className="env-name-field"
                    onCommit={(nextName) => {
                      if (nextName === name) return true;
                      if (!/^[A-Za-z][A-Za-z0-9_]*$/.test(nextName)) return false;
                      if (Object.hasOwn(props.value, nextName)) return false;
                      update(name, nextName, variable);
                      return true;
                    }}
                  />}
                  {isProviderCredential && <span className="credential-badge">Provider 凭据</span>}
                </div>
                <SelectControl
                  value={source}
                  ariaLabel="变量来源"
                  chevron={props.candidates ? <DropdownChevron /> : undefined}
                  options={[
                    { value: "value", label: "固定值" },
                    { value: "system", label: "宿主机环境" },
                  ]}
                  onChange={(value) => {
                    const fromSystem = value === "system";
                    update(name, name, {
                      ...variable,
                      value: fromSystem ? undefined : "",
                      from_system: fromSystem ? name : undefined,
                    });
                  }}
                />
                <input
                  ref={(element) => {
                    if (element && focusValueName.current === name) {
                      focusValueName.current = null;
                      element.focus();
                    }
                  }}
                  type={variable.secret && source === "value" ? "password" : "text"}
                  aria-label={`${name} 的${source === "system" ? "宿主机变量名" : "变量值"}`}
                  value={source === "system" ? variable.from_system ?? "" : variable.value ?? ""}
                  placeholder={source === "system" ? "宿主机变量名" : placeholder
                    ? (Object.hasOwn(props.prompt?.globals ?? {}, name) ? "留空沿用已有配置" : "来自 Prompt，留空不保存")
                    : "变量值"}
                  onChange={(event) =>
                    update(name, name, {
                      ...variable,
                      ...(source === "system"
                        ? { from_system: event.target.value, value: undefined }
                        : { value: event.target.value, from_system: undefined }),
                    })
                  }
                />
                <label className="mini-check">
                  <input
                    type="checkbox"
                    checked={variable.secret ?? false}
                    disabled={isProviderCredential}
                    onChange={(event) =>
                      update(name, name, {
                        ...variable,
                        secret: event.target.checked,
                        expose_to_prompt: event.target.checked ? false : variable.expose_to_prompt,
                      })
                    }
                  />
                  Secret
                </label>
                {!props.processOnly && <label className="mini-check">
                  <input
                    type="checkbox"
                    checked={variable.expose_to_prompt ?? false}
                    onChange={(event) => changeExposure(name, variable, "prompt", event.target.checked)}
                  />
                  Prompt
                </label>}
                <label className="mini-check">
                  <input
                    type="checkbox"
                    checked={variable.expose_to_process ?? true}
                    onChange={(event) => changeExposure(name, variable, "process", event.target.checked)}
                  />
                  进程
                </label>
                {!placeholder && <button
                  type="button"
                  className="icon-button danger"
                  aria-label={`删除 ${name}`}
                  onClick={() => {
                    // 删除显式配置后，模板仍引用的名称恢复为默认空行。
                    const rest = { ...pending };
                    delete rest[name];
                    setPending(rest);
                    const next = { ...props.value };
                    delete next[name];
                    props.onChange(next);
                  }}
                >
                  ×
                </button>}
              </div>
            );
          })}
        </div>
        <p className="section-note">{props.processOnly
          ? "只有勾选「进程」的变量才会传给 CI。仓库脚本能读取这些值，请勿向不可信代码提供密钥。"
          : "Secret 默认不会进入 Prompt，日志与配置历史中会显示为 ********。"}</p>
        {entries.some(([name]) => protectedNames.has(name)) && (
          <p className="section-note credential-note">{props.prompt
            ? "Provider Token 始终按 Secret 脱敏。自动列出的凭据默认不勾选 Prompt 和进程，已有配置保持不变。"
            : "Provider Token 始终按 Secret 脱敏，默认进入 Agent、工具命令和仓库 CI 进程，但不进入 Prompt；关闭后可按需再次确认开启。"}</p>
        )}
      </section>
      <AgentActionConfirmationDialog
        model={exposureConfirmationModel}
        onCancel={() => setExposureConfirmation(null)}
        onConfirm={() => {
          if (!exposureConfirmation) return;
          update(exposureConfirmation.name, exposureConfirmation.name, {
            ...exposureConfirmation.variable,
            [exposureConfirmation.destination === "prompt"
              ? "expose_to_prompt"
              : "expose_to_process"]: true,
          });
          setExposureConfirmation(null);
        }}
      />
    </>
  );
}

function OverviewSortHeader(props: {
  label: string;
  field: OverviewSortField;
  filter: OverviewFilter;
  onChange: (filter: OverviewFilter) => void;
}) {
  const active = props.filter.sortBy === props.field;
  const nextFilter = toggleOverviewSort(props.filter, props.field);
  const nextDirectionLabel = props.field === "number"
    ? (nextFilter.sortDirection === "desc" ? "编号从大到小" : "编号从小到大")
    : (nextFilter.sortDirection === "desc" ? "时间从新到旧" : "时间从旧到新");
  const actionLabel = `${props.label}：点击按${nextDirectionLabel}排序`;

  return (
    <th
      scope="col"
      aria-sort={active ? (props.filter.sortDirection === "asc" ? "ascending" : "descending") : undefined}
    >
      <button
        type="button"
        className={`overview-sort-header${active ? " active" : ""}`}
        title={actionLabel}
        aria-label={actionLabel}
        onClick={() => props.onChange(nextFilter)}
      >
        <span>{props.label}</span>
        <span className="overview-sort-indicator" aria-hidden="true">
          {active ? (props.filter.sortDirection === "asc" ? "↑" : "↓") : "↕"}
        </span>
      </button>
    </th>
  );
}

function OverviewListControls(props: {
  filter: OverviewFilter;
  repositoryOptions?: SelectOption[];
  statuses: Array<{ value: string; label: string }>;
  multiStatus?: boolean;
  showNumber?: boolean;
  onChange: (filter: OverviewFilter) => void;
}) {
  const predefinedLimits = [10, 20, 50];
  const limitMode = props.filter.limit === null
    ? "all"
    : predefinedLimits.includes(props.filter.limit)
      ? String(props.filter.limit)
      : "custom";
  const [customLimit, setCustomLimit] = useState(
    props.filter.limit !== null && !predefinedLimits.includes(props.filter.limit)
      ? String(props.filter.limit)
      : "100",
  );

  useEffect(() => {
    if (props.filter.limit !== null && !predefinedLimits.includes(props.filter.limit)) {
      setCustomLimit(String(props.filter.limit));
    }
  }, [props.filter.limit]);

  function applyCustomLimit() {
    const parsed = Number(customLimit);
    if (Number.isInteger(parsed) && parsed > 0) {
      props.onChange({ ...props.filter, limit: parsed });
      return;
    }
    const fallback = props.filter.limit !== null && props.filter.limit > 0
      ? props.filter.limit
      : 100;
    setCustomLimit(String(fallback));
  }

  const controlClassName = [
    "overview-list-controls",
    props.repositoryOptions ? "overview-list-controls-repository" : "",
    props.showNumber ? "overview-list-controls-numbered" : "",
    limitMode === "custom" ? "overview-list-controls-custom-limit" : "",
  ].filter(Boolean).join(" ");

  return (
    <div className={controlClassName}>
      {props.repositoryOptions && (
        <SelectField
          className="overview-repository-filter"
          label="仓库"
          value={props.filter.repositoryId}
          options={props.repositoryOptions}
          fitContent
          onChange={(repositoryId) => props.onChange({ ...props.filter, repositoryId })}
        />
      )}
      {props.showNumber && (
        <label className="overview-number-filter">
          <span>编号</span>
          <input
            type="number"
            min="1"
            step="1"
            inputMode="numeric"
            placeholder="全部"
            value={props.filter.number}
            onChange={(event) => props.onChange({ ...props.filter, number: event.target.value })}
          />
        </label>
      )}
      {props.multiStatus ? (
        <MultiSelectField
          label="状态"
          values={props.filter.statuses}
          onChange={(statuses) => props.onChange({ ...props.filter, status: "", statuses })}
          options={props.statuses}
          allLabel="全部状态"
        />
      ) : (
        <SelectField
          label="状态"
          value={props.filter.status}
          onChange={(status) => props.onChange({ ...props.filter, status, statuses: [] })}
          options={[
            { value: "", label: "全部状态" },
            ...props.statuses,
          ]}
        />
      )}
      <SelectField
        label="展示"
        value={limitMode}
        onChange={(value) => {
          if (value === "all") {
            props.onChange({ ...props.filter, limit: null });
          } else if (value === "custom") {
            const parsed = Number(customLimit);
            props.onChange({
              ...props.filter,
              limit: Number.isInteger(parsed) && parsed > 0 ? parsed : 100,
            });
          } else {
            props.onChange({ ...props.filter, limit: Number(value) });
          }
        }}
        options={[
          { value: "10", label: "10 条" },
          { value: "20", label: "20 条" },
          { value: "50", label: "50 条" },
          { value: "all", label: "全部" },
          { value: "custom", label: "自定义" },
        ]}
      />
      {limitMode === "custom" && (
        <label className="overview-custom-limit">
          <span>自定义条数</span>
          <input
            type="number"
            min="1"
            step="1"
            inputMode="numeric"
            value={customLimit}
            onChange={(event) => setCustomLimit(event.target.value)}
            onBlur={applyCustomLimit}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                applyCustomLimit();
                event.currentTarget.blur();
              }
            }}
          />
        </label>
      )}
    </div>
  );
}

function OverviewPagination(props: {
  page: OverviewPage;
  onPageChange: (page: number) => void;
}) {
  const { page, onPageChange } = props;
  return (
    <nav className="overview-pagination" aria-label="列表分页">
      <span>共 {page.total} 条</span>
      <div className="overview-pagination-actions">
        <button
          type="button"
          className="button secondary compact"
          disabled={page.page <= 1}
          onClick={() => onPageChange(page.page - 1)}
        >
          上一页
        </button>
        <span>第 {page.page} / {page.total_pages} 页</span>
        <button
          type="button"
          className="button secondary compact"
          disabled={page.page >= page.total_pages}
          onClick={() => onPageChange(page.page + 1)}
        >
          下一页
        </button>
      </div>
    </nav>
  );
}

function OverviewConfirmationDialog(props: {
  model: OverviewConfirmation | null;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const { model, busy, onCancel } = props;

  useBodyScrollLock(model !== null);

  useEffect(() => {
    if (!model) return undefined;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onCancel();
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => {
      window.removeEventListener("keydown", closeOnEscape);
    };
  }, [busy, model, onCancel]);

  if (!model) return null;
  return (
    <div className="overview-confirmation-layer">
      <button
        type="button"
        className="overview-confirmation-backdrop"
        aria-label="取消当前操作"
        disabled={busy}
        onClick={onCancel}
      />
      <section
        className="overview-confirmation"
        role="dialog"
        aria-modal="true"
        aria-labelledby="overview-confirmation-title"
        aria-describedby="overview-confirmation-description"
      >
        <header className="overview-confirmation-head">
          <div
            className={`overview-confirmation-icon ${model.kind === "discovered" ? "discovered" : "latest"}`}
            aria-hidden="true"
          >
            {model.kind === "discovered" ? "+" : "↗"}
          </div>
          <div>
            <span className="eyebrow">{model.eyebrow}</span>
            <h2 id="overview-confirmation-title">{model.title}</h2>
            <p id="overview-confirmation-description">{model.description}</p>
          </div>
          <button
            type="button"
            className="overview-confirmation-close"
            aria-label="关闭确认弹窗"
            disabled={busy}
            onClick={onCancel}
          >
            ×
          </button>
        </header>

        <dl className="overview-confirmation-details">
          {model.details.map((detail) => (
            <div key={detail.label}>
              <dt>{detail.label}</dt>
              <dd className={detail.mono ? "mono" : ""}>{detail.value}</dd>
            </div>
          ))}
        </dl>

        <div className={`overview-confirmation-impact ${model.impactTone}`}>
          <span>{model.impactTitle}</span>
          <p>{model.impact}</p>
        </div>
        <p className="overview-confirmation-safety">
          <span aria-hidden="true">✓</span>
          {model.safetyNote}
        </p>

        <footer className="overview-confirmation-actions">
          <button type="button" className="button secondary" disabled={busy} onClick={onCancel}>
            取消
          </button>
          <button
            type="button"
            className="button primary"
            disabled={busy}
            autoFocus
            onClick={props.onConfirm}
          >
            {busy ? "正在提交…" : model.confirmLabel}
          </button>
        </footer>
      </section>
    </div>
  );
}

function AgentActionConfirmationDialog(props: {
  model: AgentActionConfirmation | null;
  busy?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const { model, busy = false, onCancel } = props;

  useBodyScrollLock(model !== null);

  useEffect(() => {
    if (!model) return undefined;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onCancel();
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => {
      window.removeEventListener("keydown", closeOnEscape);
    };
  }, [busy, model, onCancel]);

  if (!model) return null;
  return (
    <div className="overview-confirmation-layer">
      <button
        type="button"
        className="overview-confirmation-backdrop"
        aria-label="取消当前操作"
        disabled={busy}
        onClick={onCancel}
      />
      <section
        className="overview-confirmation agent-action-confirmation"
        role="dialog"
        aria-modal="true"
        aria-labelledby="agent-action-confirmation-title"
        aria-describedby="agent-action-confirmation-description"
      >
        <header className="overview-confirmation-head">
          <div className={`overview-confirmation-icon ${model.dangerous ? "danger" : "latest"}`} aria-hidden="true">!</div>
          <div>
            <span className="eyebrow">{model.eyebrow ?? "AGENT CONFIGURATION"}</span>
            <h2 id="agent-action-confirmation-title">{model.title}</h2>
            <p id="agent-action-confirmation-description">{model.description}</p>
          </div>
          <button
            type="button"
            className="overview-confirmation-close"
            aria-label="关闭确认弹窗"
            disabled={busy}
            onClick={onCancel}
          >×</button>
        </header>
        <dl className="overview-confirmation-details">
          {model.details.map((detail) => (
            <div key={detail.label}>
              <dt>{detail.label}</dt>
              <dd className={detail.mono ? "mono" : ""}>{detail.value}</dd>
            </div>
          ))}
        </dl>
        <div className={`overview-confirmation-impact ${model.dangerous ? "attention" : "quiet"}`}>
          <span>{model.impactTitle}</span>
          <p>{model.impact}</p>
        </div>
        <footer className="overview-confirmation-actions">
          <button type="button" className="button secondary" disabled={busy} onClick={onCancel}>{model.cancelLabel ?? "取消"}</button>
          <button
            type="button"
            className={`button ${model.dangerous ? "danger" : "primary"}`}
            disabled={busy}
            autoFocus
            onClick={props.onConfirm}
          >
            {busy ? "正在处理…" : model.confirmLabel}
          </button>
        </footer>
      </section>
    </div>
  );
}

// 刚点击时可使用完整列表行预览。版本更新后仅凭标识重新读取详情。
type ChangeSelection = ChangeRequestRecord | Pick<ChangeRequestRecord, "repository_id" | "number" | "snapshot_key">;
type EventSelection = EventRecord | Pick<EventRecord, "event_id">;

function Overview(props: {
  status: RuntimeStatus;
  health: ReturnType<typeof runtimeHealth>;
  overviewStatus: RuntimeStatus | null;
  repositoryId: string;
  repositoryOptions: SelectOption[];
  events: EventRecord[];
  changeRequests: ChangeRequestRecord[];
  changeRequestFilter: OverviewFilter;
  eventFilter: OverviewFilter;
  changeRequestPage: OverviewPage;
  eventPage: OverviewPage;
  statusRefreshError: string;
  changeRequestRefresh: OverviewRefreshState;
  eventRefresh: OverviewRefreshState;
  onRefreshChangeRequests: () => void;
  onRefreshEvents: () => void;
  emittingKey: string;
  triggeringKeys: string[];
  replayingEventIds: string[];
  selectionMode: boolean;
  selectedChangeRequests: ChangeRequestRecord[];
  eventSelectionMode: boolean;
  selectedEvents: EventRecord[];
  detailRefreshToken: number;
  confirmationOpen: boolean;
  onAction: (action: "scan" | "pause" | "resume") => void;
  onEmitDiscovered: (item: ChangeRequestRecord) => void;
  onTriggerLatestEvent: (item: ChangeRequestRecord) => void;
  onBeginSelection: () => void;
  onCancelSelection: () => void;
  onToggleSelection: (snapshotKey: string, shiftKey: boolean) => void;
  onTriggerSelected: (items: ChangeRequestRecord[]) => void;
  onReplayEvent: (event: EventRecord) => void;
  onBeginEventSelection: () => void;
  onCancelEventSelection: () => void;
  onToggleEventSelection: (eventId: string, shiftKey: boolean) => void;
  onReplaySelectedEvents: (events: EventRecord[]) => void;
  onChangeRequestFilterChange: (filter: OverviewFilter) => void;
  onEventFilterChange: (filter: OverviewFilter) => void;
  onChangeRequestPageChange: (page: number) => void;
  onEventPageChange: (page: number) => void;
}) {
  const [selectedChangeRequest, setSelectedChangeRequest] = usePageLocation<ChangeSelection | null>("change", null);
  const [selectedEvent, setSelectedEvent] = usePageLocation<EventSelection | null>("event", null);
  const [selectedExecution, setSelectedExecution] = usePageLocation<ExecutionSelection | null>("execution", null);
  // 重新诊断时同时唤醒已停止轮询的事件抽屉，返回上层即可看到最新状态。
  const [diagnosisRefresh, setDiagnosisRefresh] = useState(0);
  const refreshEventDiagnosis = () => setDiagnosisRefresh(value => value + 1);
  const overviewStatus = props.overviewStatus;
  const health = props.health;
  const stats = overviewStatus?.stats ?? EMPTY_STATUS.stats;
  const runTotal = Object.values(stats.runs).reduce((sum, value) => sum + value, 0);
  const eventTotal = Object.values(stats.events).reduce((sum, value) => sum + value, 0);
  const changeRequestTotal = stats.change_requests.total ?? 0;
  const pendingEvents = (stats.events.pending ?? 0) + (stats.events.processing ?? 0) + (stats.events.waiting_for_space ?? 0);
  // 按完整已选集合统计和提交，当前页仅决定展示，不裁剪其他页的选择。
  const selectedItems = props.selectedChangeRequests;
  const selectedEventItems = props.selectedEvents;
  const selectedSnapshotKeys = new Set(selectedItems.map((item) => item.snapshot_key));
  const selectedEventIds = new Set(selectedEventItems.map((event) => event.event_id));
  return (
    <div className="page-stack">
      <section className={`hero-card${health.hasError ? " unhealthy" : health.scanWarning ? " scan-warning" : ""}`}>
        <div>
          <span className="eyebrow">后台调度器 · 全局</span>
          <h1>{health.title}</h1>
          <p>配置版本 {shortRevision(props.status.config_revision)} · 全局最近扫描完成 {timeText(props.status.last_finished_at)}</p>
        </div>
        <div className="button-group">
          <DelayedTooltipButton className="button primary" description="该操作作用于全部仓库，不受顶部仓库筛选影响。" onClick={() => props.onAction("scan")}>立即扫描</DelayedTooltipButton>
          <DelayedTooltipButton
            className="button secondary"
            description="该操作作用于全部仓库，不受顶部仓库筛选影响。"
            onClick={() => props.onAction(props.status.paused ? "resume" : "pause")}
          >
            {props.status.paused ? "恢复" : "暂停"}
          </DelayedTooltipButton>
        </div>
      </section>
      {props.status.agent_capacity && <HostCapacity capacity={props.status.agent_capacity} />}
      {health.alerts.map((alert) => (
        <div className="alert error runtime-health-alert" role="alert" key={alert.key}>
          <div>{alert.message}</div>
          {alert.failedAt && <div>异常时间：{timeText(alert.failedAt)}{alert.retryAt ? ` · 计划自动重试：${timeText(alert.retryAt)}` : alert.recovering ? " · 正在尝试恢复，成功后解除告警" : ""}</div>}
        </div>
      ))}
      {/* 仓库失败单独提示，与真正的后台故障同时出现时仍保留两类信息。 */}
      {health.scanWarning && <div className="alert scan-warning runtime-health-alert" role="status">
        <strong>{health.scanWarning.summary}</strong>
        {health.scanWarning.failures.map(message => <div key={message}>{message}</div>)}
      </div>}
      {props.statusRefreshError && <div className="alert error" role="alert">概览统计刷新失败：{props.statusRefreshError}</div>}
      {!overviewStatus ? (!props.statusRefreshError && <div className="empty" role="status">正在加载所选范围的统计…</div>) : overviewStatus.stats_available === false ? (
        <div className="alert error" role="alert">概览统计暂不可用：{overviewStatus.status_error}</div>
      ) : (
        <div className="metric-grid">
          <div className="metric-card"><span>已扫描 MR / PR</span><strong>{changeRequestTotal}</strong><small>{stats.change_requests.opened ?? 0} 个处于打开状态</small></div>
          <div className="metric-card"><span>变化事件</span><strong>{eventTotal}</strong><small>{pendingEvents} 个待处理</small></div>
          <div className="metric-card"><span>Agent 运行</span><strong>{runTotal}</strong><small>{stats.runs.running ?? 0} 个执行中 · {stats.runs.preparing ?? 0} 个准备中 · {stats.runs.queued ?? 0} 个排队中</small></div>
          {props.repositoryId ? (
            <div className="metric-card"><span>最近成功扫描</span><strong>{overviewStatus.repository_last_scan_completed_at ? "已完成" : "暂无记录"}</strong><small>{dateTimeText(overviewStatus.repository_last_scan_completed_at)}</small></div>
          ) : (
            <div className="metric-card"><span>最近扫描</span><strong>{health.scanLabel}</strong><small>{timeText(props.status.last_started_at)}</small></div>
          )}
        </div>
      )}
      <section className="section-card">
        <div className="section-title-row overview-list-heading">
          <div><h2>已扫描 MR / PR</h2><p>扫描器在 SQLite 中保存的最新快照；最新平台事件来自 Provider Timeline，仅作为手动触发参考，不等同于已经入队的关联事件。</p></div>
          <div className="overview-section-tools">
            <div className="overview-selection-actions">
              <button
                type="button"
                className="button secondary compact"
                aria-label="刷新已扫描 MR / PR"
                aria-busy={props.changeRequestRefresh.busy}
                disabled={props.changeRequestRefresh.busy}
                onClick={props.onRefreshChangeRequests}
              >{props.changeRequestRefresh.busy ? "刷新中…" : "刷新"}</button>
              {props.selectionMode ? (
                <>
                  <button className="button secondary compact" onClick={props.onCancelSelection}>取消</button>
                  <button
                    className="button primary compact"
                    disabled={selectedItems.length === 0 || props.triggeringKeys.length > 0}
                    onClick={() => props.onTriggerSelected(selectedItems)}
                  >
                    {props.triggeringKeys.length > 0
                      ? "触发中…"
                      : `手动触发（${selectedItems.length}）`}
                  </button>
                </>
              ) : (
                <button
                  className="button secondary compact"
                  disabled={!props.changeRequests.some((item) => manualTriggerEvent(item))}
                  title={props.changeRequests.some((item) => manualTriggerEvent(item))
                    ? "选择多个 MR / PR 批量手动触发"
                    : "当前列表没有可重放的平台或系统检测事件"}
                  onClick={props.onBeginSelection}
                >
                  选择
                </button>
              )}
            </div>
            <OverviewListControls
              filter={props.changeRequestFilter}
              repositoryOptions={props.repositoryId ? undefined : props.repositoryOptions}
              statuses={CHANGE_REQUEST_STATUS_OPTIONS}
              multiStatus
              onChange={props.onChangeRequestFilterChange}
            />
          </div>
        </div>
        {props.changeRequestRefresh.error && <div className="alert error" role="alert">已扫描 MR / PR 刷新失败：{props.changeRequestRefresh.error}；当前保留上次列表。</div>}
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                {props.selectionMode && <th className="overview-selection-column">选择</th>}
                <OverviewSortHeader label="MR / PR" field="number" filter={props.changeRequestFilter} onChange={props.onChangeRequestFilterChange} />
                <th>仓库</th><th>状态</th>
                <OverviewSortHeader label="远端更新" field="updated_at" filter={props.changeRequestFilter} onChange={props.onChangeRequestFilterChange} />
                <OverviewSortHeader label="最近扫描" field="scanned_at" filter={props.changeRequestFilter} onChange={props.onChangeRequestFilterChange} />
                <th>首次事件</th>
                <OverviewSortHeader label="最新平台事件" field="latest_event_at" filter={props.changeRequestFilter} onChange={props.onChangeRequestFilterChange} />
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {props.changeRequests.map((item) => (
                <tr
                  key={item.snapshot_key}
                  className={`overview-detail-row ${selectedSnapshotKeys.has(item.snapshot_key) ? "overview-row-selected" : ""}`}
                  tabIndex={0}
                  onClick={() => setSelectedChangeRequest(item)}
                  onKeyDown={(event) => {
                    // 复选框及名称按钮自行处理键盘，不能顺带打开行详情。
                    if (event.target !== event.currentTarget) return;
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      setSelectedChangeRequest(item);
                    }
                  }}
                >
                  {props.selectionMode && (
                    <td
                      className="overview-selection-column overview-selection-target"
                      aria-disabled={(!manualTriggerEvent(item) && !selectedSnapshotKeys.has(item.snapshot_key)) || props.triggeringKeys.length > 0}
                      onClick={(event) => {
                        event.stopPropagation();
                        props.onToggleSelection(item.snapshot_key, event.shiftKey);
                      }}
                    >
                      <input
                        type="checkbox"
                        aria-label={`选择 ${item.repository_id} #${item.number}`}
                        checked={selectedSnapshotKeys.has(item.snapshot_key)}
                        disabled={(!manualTriggerEvent(item) && !selectedSnapshotKeys.has(item.snapshot_key)) || props.triggeringKeys.length > 0}
                        title={manualTriggerEvent(item) ? "加入批量手动触发" : selectedSnapshotKeys.has(item.snapshot_key) ? "取消选择（当前无可重放的事件）" : "尚无可重放的事件"}
                        onClick={(event) => {
                          event.stopPropagation();
                          props.onToggleSelection(item.snapshot_key, event.shiftKey);
                        }}
                        onChange={() => { /* 点击统一处理 Shift，避免 change 重复切换。 */ }}
                      />
                    </td>
                  )}
                  <td
                    className={props.selectionMode ? "overview-selection-target" : undefined}
                    aria-disabled={props.selectionMode && ((!manualTriggerEvent(item) && !selectedSnapshotKeys.has(item.snapshot_key)) || props.triggeringKeys.length > 0)}
                    onClick={props.selectionMode ? (event) => {
                      event.stopPropagation();
                      props.onToggleSelection(item.snapshot_key, event.shiftKey);
                    } : undefined}
                  >
                    {props.selectionMode ? (
                      <button
                        type="button"
                        className="change-request-link overview-select-title"
                        aria-label={`选择 ${item.repository_id} #${item.number} ${item.title}`}
                        disabled={(!manualTriggerEvent(item) && !selectedSnapshotKeys.has(item.snapshot_key)) || props.triggeringKeys.length > 0}
                      >
                        <strong>#{item.number} {item.title}</strong>
                        <small>{item.source_branch} → {item.target_branch}</small>
                      </button>
                    ) : (
                      <a className="change-request-link" href={item.web_url} target="_blank" rel="noreferrer" onClick={(event) => event.stopPropagation()}>
                        <strong>#{item.number} {item.title}</strong>
                        <small>{item.source_branch} → {item.target_branch}</small>
                      </a>
                    )}
                  </td>
                  <td><RepositoryName id={item.repository_id} /></td>
                  <td><StatusPill value={item.state} /></td>
                  <td>{dateTimeText(item.updated_at)}</td>
                  <td>{timeText(item.scanned_at)}</td>
                  <td>
                    {item.discovered_event_emitted ? (
                      <span className="event-emitted">已产生</span>
                    ) : (
                      <button
                        className="button secondary compact"
                        disabled={props.emittingKey === item.snapshot_key}
                        onClick={(event) => {
                          event.stopPropagation();
                          props.onEmitDiscovered(item);
                        }}
                      >
                        {props.emittingKey === item.snapshot_key ? "补发中…" : "补发首次事件"}
                      </button>
                    )}
                  </td>
                  <td>
                    {item.latest_event && !item.latest_event_error ? (
                      <span
                        className="latest-event-reference"
                        title="平台提供的最新可识别活动；GitLab 按结构化事件时间归并"
                      >
                        <strong>{item.latest_event.event_type}</strong>
                        <small>{dateTimeText(item.latest_event.occurred_at)}</small>
                      </span>
                    ) : (
                      <span className="latest-event-empty" title={item.latest_event_error ?? undefined}>
                        {platformActivityStatus(item)}
                      </span>
                    )}
                  </td>
                  <td>
                    <button
                      className="button secondary compact"
                      disabled={!manualTriggerEvent(item) || props.triggeringKeys.includes(item.snapshot_key)}
                      title={manualTriggerEvent(item) ? `重放${activitySourceLabel(manualTriggerEvent(item)!.source)}：${manualTriggerEvent(item)!.event_type}` : "尚无可重放的事件"}
                      onClick={(event) => {
                        event.stopPropagation();
                        props.onTriggerLatestEvent(item);
                      }}
                    >
                      {props.triggeringKeys.includes(item.snapshot_key) ? "发送中…" : "手动触发"}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {props.changeRequests.length === 0 && (
            <div className="empty">
              {props.repositoryId || props.changeRequestFilter.repositoryId
                || props.changeRequestFilter.status
                || props.changeRequestFilter.statuses.length > 0
                ? "当前筛选条件下没有 MR / PR。"
                : "尚未扫描到 MR / PR，请确认仓库已启用并执行扫描。"}
            </div>
          )}
        </div>
        <OverviewPagination
          page={props.changeRequestPage}
          onPageChange={props.onChangeRequestPageChange}
        />
      </section>
      <section className="section-card">
        <div className="section-title-row overview-list-heading">
          <div><h2>最近变化事件</h2><p>新发现、提交、状态、标签等变化产生的语义事件，不代表 PR 总数。</p></div>
          <div className="overview-section-tools">
            <div className="overview-selection-actions">
              <button
                type="button"
                className="button secondary compact"
                aria-label="刷新最近变化事件"
                aria-busy={props.eventRefresh.busy}
                disabled={props.eventRefresh.busy}
                onClick={props.onRefreshEvents}
              >{props.eventRefresh.busy ? "刷新中…" : "刷新"}</button>
              {props.eventSelectionMode ? (
                <>
                  <button
                    type="button"
                    className="button secondary compact"
                    disabled={props.replayingEventIds.length > 0}
                    onClick={props.onCancelEventSelection}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    className="button primary compact"
                    disabled={selectedEventItems.length === 0 || props.replayingEventIds.length > 0}
                    onClick={() => props.onReplaySelectedEvents(selectedEventItems)}
                  >
                    {props.replayingEventIds.length > 0
                      ? "触发中…"
                      : `手动触发（${selectedEventItems.length}）`}
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  className="button secondary compact"
                  disabled={props.events.length === 0}
                  title={props.events.length > 0 ? "选择多个事件批量手动触发" : "当前列表没有可手动触发的事件"}
                  onClick={props.onBeginEventSelection}
                >
                  选择
                </button>
              )}
            </div>
            <OverviewListControls
              filter={props.eventFilter}
              repositoryOptions={props.repositoryId ? undefined : props.repositoryOptions}
              statuses={EVENT_STATUS_FILTER_OPTIONS}
              multiStatus
              showNumber
              onChange={props.onEventFilterChange}
            />
          </div>
        </div>
        {props.eventRefresh.error && <div className="alert error" role="alert">最近变化事件刷新失败：{props.eventRefresh.error}；当前保留上次列表。</div>}
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                {props.eventSelectionMode && <th className="overview-selection-column">选择</th>}
                <th>事件</th><th>仓库</th>
                <OverviewSortHeader label="编号" field="number" filter={props.eventFilter} onChange={props.onEventFilterChange} />
                <th>事件状态</th><th>Agent</th>
                <OverviewSortHeader label="时间" field="occurred_at" filter={props.eventFilter} onChange={props.onEventFilterChange} />
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {props.events.map((event) => (
                <tr
                  key={event.event_id}
                  className={`overview-detail-row ${selectedEventIds.has(event.event_id) ? "overview-row-selected" : ""}`}
                  tabIndex={0}
                  onClick={() => setSelectedEvent(event)}
                  onKeyDown={(keyboardEvent) => {
                    // 避免名称按钮和复选框的键盘操作冒泡打开详情。
                    if (keyboardEvent.target !== keyboardEvent.currentTarget) return;
                    if (keyboardEvent.key === "Enter" || keyboardEvent.key === " ") {
                      keyboardEvent.preventDefault();
                      setSelectedEvent(event);
                    }
                  }}
                >
                  {props.eventSelectionMode && (
                    <td
                      className="overview-selection-column overview-selection-target"
                      aria-disabled={props.replayingEventIds.length > 0}
                      onClick={(clickEvent) => {
                        clickEvent.stopPropagation();
                        props.onToggleEventSelection(event.event_id, clickEvent.shiftKey);
                      }}
                    >
                      <input
                        type="checkbox"
                        aria-label={`选择事件 ${event.event_type}`}
                        checked={selectedEventIds.has(event.event_id)}
                        disabled={props.replayingEventIds.length > 0}
                        title="加入批量手动触发"
                        onClick={(clickEvent) => {
                          clickEvent.stopPropagation();
                          props.onToggleEventSelection(event.event_id, clickEvent.shiftKey);
                        }}
                        onChange={() => { /* 点击统一处理 Shift，避免 change 重复切换。 */ }}
                      />
                    </td>
                  )}
                  <td
                    className={`mono ${props.eventSelectionMode ? "overview-selection-target" : ""}`}
                    aria-disabled={props.eventSelectionMode && props.replayingEventIds.length > 0}
                    onClick={props.eventSelectionMode ? (clickEvent) => {
                      clickEvent.stopPropagation();
                      props.onToggleEventSelection(event.event_id, clickEvent.shiftKey);
                    } : undefined}
                  >
                    {props.eventSelectionMode ? (
                      <button
                        type="button"
                        className="overview-select-title"
                        aria-label={`选择事件 ${event.repository_id} #${event.number} ${event.event_type}`}
                        disabled={props.replayingEventIds.length > 0}
                      >
                        <span className="event-type-with-origin">
                          {event.event_type}
                          {event.origin === "manual" && <small>手动</small>}
                        </span>
                      </button>
                    ) : (
                      <span className="event-type-with-origin">
                        {event.event_type}
                        {event.origin === "manual" && <small>手动</small>}
                      </span>
                    )}
                  </td>
                  <td><RepositoryName id={event.repository_id} /></td>
                  <td>#{event.number}</td>
                  <td>
                    <EventStatusPill event={event} />
                  </td>
                  <td><EventAgentProgress event={event} /></td>
                  <td>{dateTimeText(event.occurred_at)}</td>
                  <td>
                    <button
                      type="button"
                      className="button secondary compact"
                      disabled={props.replayingEventIds.includes(event.event_id)}
                      title={`将 ${event.event_type} 复制为新的手动事件`}
                      onClick={(clickEvent) => {
                        clickEvent.stopPropagation();
                        props.onReplayEvent(event);
                      }}
                    >
                      {props.replayingEventIds.includes(event.event_id) ? "触发中…" : "手动触发"}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {props.events.length === 0 && (
            <div className="empty">
              {props.repositoryId || props.eventFilter.repositoryId
                || props.eventFilter.number
                || props.eventFilter.status
                || props.eventFilter.statuses.length > 0
                ? "当前筛选条件下没有变化事件。"
                : "尚未产生事件"}
            </div>
          )}
        </div>
        <OverviewPagination
          page={props.eventPage}
          onPageChange={props.onEventPageChange}
        />
      </section>
      <ChangeRequestDetailDrawer
        changeRequest={selectedChangeRequest}
        active={selectedEvent === null && selectedExecution === null && !props.confirmationOpen}
        depth={0}
        refreshToken={props.detailRefreshToken}
        triggering={Boolean(
          selectedChangeRequest
          && props.triggeringKeys.includes(selectedChangeRequest.snapshot_key)
        )}
        onOpenEvent={setSelectedEvent}
        onReplayEvent={props.onReplayEvent}
        onTriggerLatestEvent={props.onTriggerLatestEvent}
        onClose={() => setSelectedChangeRequest(null)}
      />
      <EventDetailDrawer
        event={selectedEvent}
        onRerun={(event_id) => {
          setSelectedEvent({ event_id });
          props.onRefreshEvents();
        }}
        diagnosisRefresh={diagnosisRefresh}
        onDiagnosisRefresh={refreshEventDiagnosis}
        active={selectedExecution === null}
        depth={selectedChangeRequest ? 1 : 0}
        onOpenAgent={(runId) => setSelectedExecution({ kind: "agent", id: runId })}
        onOpenPreflight={(runId) => setSelectedExecution({ kind: "preflight", id: runId })}
        onClose={() => setSelectedEvent(null)}
      />
      {selectedExecution?.kind === "agent" && (
        <AgentRunDetailDrawer
          key={selectedExecution.id}
          initialRunId={selectedExecution.id}
          depth={(selectedChangeRequest ? 1 : 0) + (selectedEvent ? 1 : 0)}
          onClose={() => setSelectedExecution(null)}
          onRefresh={() => undefined}
        />
      )}
      {selectedExecution?.kind === "preflight" && (
        <PreflightRunDetailDrawer
          key={selectedExecution.id}
          runId={selectedExecution.id}
          onDiagnosisRefresh={refreshEventDiagnosis}
          depth={(selectedChangeRequest ? 1 : 0) + (selectedEvent ? 1 : 0)}
          onClose={() => setSelectedExecution(null)}
        />
      )}
    </div>
  );
}

function GlobalEnvironment(props: {
  readOnly: boolean;
  temporaryActions: TemporaryModelActions;
  document: ConfigDocument;
  codexOptions: CodexRuntimeOptions;
  onChange: (document: ConfigDocument) => void;
}) {
  const protectedNames = providerCredentialNames(props.document);
  const defaultSelection = props.document.runtime.default_model ?? { provider: "codex-cli" };
  const defaultProvider = props.document.model_providers[defaultSelection.provider]
    ?? props.document.model_providers["codex-cli"];
  const providerModels = defaultProvider?.driver === "codex_cli"
    ? props.codexOptions.models
    : (defaultProvider?.models ?? []).map((model) => ({
        slug: model,
        display_name: model,
        supported_reasoning_levels: [],
        supports_fast_mode: false,
      }));
  const defaultProviderFallbackModel = defaultProvider?.default_model
    || defaultProvider?.models?.[0]
    || (defaultProvider?.driver === "codex_cli"
      ? props.codexOptions.inherited_model.value
      : undefined);
  const resolvedDefaultModel = defaultSelection.model || defaultProviderFallbackModel;
  const defaultSupportsReasoning = modelSupportsReasoningEffort(defaultProvider, resolvedDefaultModel);
  const defaultEffortDisplay = reasoningEffortPresentation(
    props.document, props.codexOptions, defaultProvider,
    resolvedDefaultModel, defaultSelection.reasoning_effort,
  );
  const defaultModelPlaceholder = defaultProvider?.driver === "codex_cli"
    ? `${props.document.runtime.codex?.execution_mode === "cli" ? "CLI" : "基座"}默认模型（${resolvedDefaultModel ?? "暂未解析"}）`
    : `Provider 默认模型（${resolvedDefaultModel ?? "暂未解析"}）`;
  const runtime = props.document.runtime;
  const dynamicAgents = runtime.agent_dynamic_concurrency ?? true;
  // 只有主动修改动态最大值时才同步两个旧上限，其他编辑保留原配置。
  const globalLimit = runtime.max_concurrent_agents ?? 8;
  const runtimeLimit = runtime.agent_concurrency_limit ?? 8;
  function patchSection(section: "scanner" | "runtime" | "web", key: string, value: unknown) {
    props.onChange({
      ...props.document,
      [section]: { ...props.document[section], [key]: value },
    });
  }
  return (
    <div className="page-stack">
      <section className="section-card">
        <TemporaryModelPanel {...props.temporaryActions} document={props.document}
          label={item => {
            const model = resolvedProviderModel(props.document, props.codexOptions, item.provider, item.model);
            return `${model.providerName} / ${model.concrete}`;
          }}
          renderSelection={(item, change) => (
            <ModelFallbackEditor single document={props.document} codexOptions={props.codexOptions}
              value={[item]} onChange={items => change(items[0])} idPrefix="temporary-model" />
          )}
        />
        <fieldset className="config-editor-surface" disabled={props.readOnly}>
        <div className="form-grid three">
          <SelectField
            label="默认 Provider"
            value={defaultSelection.provider}
            onChange={(provider) => patchSection("runtime", "default_model", {
              ...defaultSelection,
              provider,
              model: undefined,
              reasoning_effort: undefined,
            })}
            options={Object.entries(props.document.model_providers).map(([id, provider]) => ({
              value: id,
              label: `${provider.display_name}${provider.enabled === false ? "（已停用）" : ""}`,
            }))}
            help="系统初始使用不可删除的 Codex CLI Provider"
          />
          <ModelField
            id="global-default-model"
            label="默认模型"
            value={defaultSelection.model ?? ""}
            placeholder={defaultModelPlaceholder}
            models={providerModels}
            onChange={(model) => patchSection("runtime", "default_model", {
              ...defaultSelection,
              provider: defaultSelection.provider,
              model: model || undefined,
              reasoning_effort: modelSupportsReasoningEffort(
                defaultProvider,
                model || defaultProviderFallbackModel,
              )
                ? defaultSelection.reasoning_effort
                : undefined,
            })}
            help={`常驻模型：${defaultProvider?.display_name ?? defaultSelection.provider} / ${resolvedDefaultModel ?? "暂未解析"}`}
          />
          <SelectField
            label="默认推理 effort"
            value={defaultSupportsReasoning ? defaultSelection.reasoning_effort ?? "" : ""}
            disabled={!defaultSupportsReasoning}
            onChange={(reasoning_effort) => patchSection("runtime", "default_model", {
              ...defaultSelection,
              reasoning_effort: reasoning_effort || undefined,
            })}
            options={defaultSupportsReasoning
              ? [
                  { value: "", label: defaultEffortDisplay.inheritLabel },
                  ...reasoningLevelsForProvider(
                    props.codexOptions,
                    defaultProvider,
                    resolvedDefaultModel,
                    defaultSelection.reasoning_effort,
                  ).map((value) => ({ value, label: value })),
                ]
              : [{ value: "", label: defaultEffortDisplay.inheritLabel }]}
            help={`${defaultEffortDisplay.help}；此处显示未被 Agent 覆盖时的值`}
          />
          <ContextWindowField
            value={defaultSelection.context_window_tokens}
            inherited={inheritedProviderWindow(props.document, defaultSelection.provider)}
            onChange={(context_window_tokens) => patchSection("runtime", "default_model", { ...defaultSelection, context_window_tokens })}
          />
        </div>
        <ModelFallbackEditor
          document={props.document}
          codexOptions={props.codexOptions}
          value={props.document.runtime.default_model_fallbacks ?? []}
          onChange={(default_model_fallbacks) => patchSection("runtime", "default_model_fallbacks", default_model_fallbacks)}
          idPrefix="global-model-fallback"
          title={activeTemporaryModel(props.document) ? "全局模型回退链（常驻配置）" : "全局模型回退链"}
          description="Agent 级回退优先于此列表。实际运行时按 Provider 和模型自动去重，临时选用的节点不会重复尝试。"
        />
        </fieldset>
      </section>
      <fieldset className="config-editor-surface" disabled={props.readOnly}>
      <div className="page-stack">
      <EnvironmentEditor
        title="全局环境变量"
        description="仓库内 Agent 独立配置优先，其次是仓库公共、Agent 自身和全局配置。Provider Token 默认进入运行进程但不进入 Prompt。"
        value={props.document.environment.global}
        protectedNames={protectedNames}
        onChange={(global) => props.onChange({ ...props.document, environment: { global } })}
      />
      <section className="section-card">
        <div className="section-title-row">
          <div><h2>Agent 并发</h2><p>所有仓库共享名额。根 Agent 等待受管模型时让出本地执行名额，收到响应后优先恢复。CI 单独调度。</p></div>
          <Toggle label="启用动态并发" checked={dynamicAgents} onChange={value => patchSection("runtime", "agent_dynamic_concurrency", value)} />
        </div>
        <div className="form-grid three">
          <Field label="活跃 Agent 上限" type="number" min={1} value={runtime.agent_active_limit ?? 12}
            onChange={value => patchSection("runtime", "agent_active_limit", Number(value))}
            help="包括正在本地执行、等待模型和等待恢复的根 Agent。子 Agent 复用父任务名额。" />
          <Field label="模型请求并发上限" type="number" min={1} value={runtime.model_request_limit ?? 8}
            onChange={value => patchSection("runtime", "model_request_limit", Number(value))}
            help="受管模型请求共享此上限，包含子 Agent 和上下文压缩，另受各 Provider 限制。" />
          {dynamicAgents ? <>
            <Field label="本地执行最小并发" type="number" min={1} max={8} value={runtime.agent_min_concurrency ?? 1}
              onChange={value => patchSection("runtime", "agent_min_concurrency", Number(value))}
              help="严重内存压力或可用内存不足 1 GiB 时暂停新任务，已启动的任务继续运行。" />
            <Field label="本地执行最大并发" type="number" min={1} max={8} value={Math.min(8, globalLimit, runtimeLimit)}
              onChange={value => props.onChange({ ...props.document, runtime: {
                ...runtime, max_concurrent_agents: Number(value), agent_concurrency_limit: Number(value),
              } })}
              help={`取全局上限（${globalLimit}）、运行上限（${runtimeLimit}）和 8 的最小值。编辑此项将同步两个上限。`} />
          </> : <>
            <Field label="本地执行全局并发上限" type="number" min={1} value={globalLimit}
              onChange={value => patchSection("runtime", "max_concurrent_agents", Number(value))} help="固定并发取两个上限的较小值。" />
            <Field label="本地执行 Agent 运行并发数" type="number" min={1} value={runtimeLimit}
              onChange={value => patchSection("runtime", "agent_concurrency_limit", Number(value))} />
          </>}
          <Field label="主机采样间隔（秒）" type="number" min={1} max={30} value={runtime.agent_sample_interval_seconds ?? 5}
            onChange={value => patchSection("runtime", "agent_sample_interval_seconds", Number(value))}
            help={dynamicAgents ? "每 1 至 30 秒采样。负载持续偏高 10 秒后降档，资源充足时每 30 秒增加一个名额。" : "固定并发下仅用于展示主机负载。"} />
        </div>
      </section>
      <section className="section-card">
        <div className="section-title-row"><div><h2>后台与扫描设置</h2><p>这些值保存后由常驻进程热加载。</p></div></div>
        <div className="form-grid three">
          <Field label="扫描间隔（分钟）" type="number" value={Number(props.document.scanner.interval_seconds) / 60} onChange={(value) => patchSection("scanner", "interval_seconds", Math.round(Number(value) * 60))} help="默认每 5 分钟扫描一次；服务启动后会先立即扫描" />
          <Field label="同时扫描的仓库数" type="number" min={1} value={Number(props.document.scanner.max_concurrent_repositories)} onChange={(value) => patchSection("scanner", "max_concurrent_repositories", Number(value))} help="默认 2，设为 1 可逐仓扫描。CI 命令和 Agent 的并发数单独设置。" />
          <Field label="每个仓库每轮最多扫描 MR / PR" type="number" value={Number(props.document.scanner.max_items_per_repository ?? 100)} onChange={(value) => patchSection("scanner", "max_items_per_repository", Number(value))} help="默认 100 条；后台自动分页，并在到达上次成功扫描时间后提前停止" />
          <Field label="配置检测（秒）" type="number" value={Number(props.document.web.config_poll_seconds)} onChange={(value) => patchSection("web", "config_poll_seconds", Number(value))} />
          <Field label="日志保留（天）" type="number" min={1} help="默认 30 天，适用于实时日志、Agent 消息副本和 CI 输出。运行记录先清理时，日志也会一起删除。" value={Number(props.document.web.log_retention_days)} onChange={(value) => patchSection("web", "log_retention_days", Number(value))} />
          {/* 事件保留期独立于日志，所有仓库共用条数上限。 */}
          <Field label="事件保留（天）" type="number" min={1} value={Number(props.document.web.event_retention_days)} onChange={(value) => patchSection("web", "event_retention_days", Number(value))} help="默认 60 天，从事件最后更新时间起算。到期或超过总条数上限时清理，已清理事件无法从历史列表重放。" />
          <Field label="未触发事件保留（天）" type="number" min={1} value={Number(props.document.web.unmatched_event_retention_days)} onChange={(value) => patchSection("web", "unmatched_event_retention_days", Number(value))} help="未触发和已去重事件默认保留 30 天，同样计入总条数。" />
          <Field label="事件保留上限（条）" type="number" min={1} value={Number(props.document.web.event_retention_limit)} onChange={(value) => patchSection("web", "event_retention_limit", Number(value))} help="默认全仓库合计 10,000 条。优先清理最旧的终态记录，活动任务和可重试事件受保护。" />
          {/* 事件运行随最后一个关联事件清理，独立运行各有全局上限。 */}
          <Field label="独立 CI 保留（天）" type="number" min={1} value={Number(props.document.web.standalone_ci_retention_days)} onChange={(value) => patchSection("web", "standalone_ci_retention_days", Number(value))} help="手动 CI 等无事件运行按结束时间保留。事件 CI 在最后一个关联事件清理后回收。" />
          <Field label="独立 CI 上限（条）" type="number" min={1} value={Number(props.document.web.standalone_ci_retention_limit)} onChange={(value) => patchSection("web", "standalone_ci_retention_limit", Number(value))} help="所有仓库共用。到期或超限时，优先清理最早结束的独立 CI。" />
          <Field label="独立 Agent 保留（天）" type="number" min={1} value={Number(props.document.web.standalone_agent_retention_days)} onChange={(value) => patchSection("web", "standalone_agent_retention_days", Number(value))} help="定时 Agent 等无事件运行按整棵任务树的结束时间保留。事件 Agent 随最后一个关联事件清理。" />
          <Field label="独立 Agent 上限（条）" type="number" min={1} value={Number(props.document.web.standalone_agent_retention_limit)} onChange={(value) => patchSection("web", "standalone_agent_retention_limit", Number(value))} help="所有仓库共用，子 Agent 计入条数。到期或超限时按整棵任务树清理，不拆分父子任务。" />
          {/* 主机负载只限制新命令的启动，已有任务继续执行。 */}
          <div className="field">
            <Toggle label="CI 共享电脑模式" checked={props.document.runtime.ci_shared_host ?? true}
              onChange={value => patchSection("runtime", "ci_shared_host", value)} />
            <small>至少 8 个逻辑核、可用内存至少 3 GiB 且 CPU 使用率低于 75% 时最多并行 2 条命令，否则限 1 条。脚本内部进程数不变。</small>
          </div>
          <Field label="全局 CI 命令并发上限" type="number" placeholder="留空沿用调度设置"
            value={props.document.runtime.ci_step_concurrency_limit ?? ""}
            onChange={value => patchSection("runtime", "ci_step_concurrency_limit", value ? Number(value) : null)}
            help="自动 CI 和手动预热共用名额。与共享电脑模式取较小值，设为 1 可让所有 CI 命令串行执行。" />
          <Field label="基础仓库初始化无进展超时（秒）" type="number" value={Number(props.document.runtime.repository_initialization_timeout_seconds ?? 1800)} onChange={(value) => patchSection("runtime", "repository_initialization_timeout_seconds", Number(value))} help="仅连续无有效进展才超时；持续下载不受总耗时限制。" />
          <Field label="Git 无进展超时（秒）" type="number" value={Number(props.document.runtime.git_timeout_seconds ?? 600)} onChange={(value) => patchSection("runtime", "git_timeout_seconds", Number(value))} help="用于 fetch、运行 clone 和工作区操作；仓库锁等待另行计时。" />
          <Field label="默认无进展超时（秒）" type="number" value={Number(props.document.runtime.agent_idle_timeout_seconds ?? 300)} onChange={(value) => patchSection("runtime", "agent_idle_timeout_seconds", Number(value))} />
          <Field label="默认模型与工具交互轮数上限" type="number" value={Number(props.document.runtime.max_tool_rounds ?? 256)} onChange={(value) => patchSection("runtime", "max_tool_rounds", Number(value))} help="默认 256 轮，填写正整数。仅用于自研模型模式；同轮多个工具仍算一轮，摘要与模型回退不额外计数。耗尽后任务未完成，不从头自动重试。" />
          <Field label="远端 CI 等待超时（分钟）" type="number" value={Number(props.document.runtime.remote_ci_wait_timeout_seconds ?? 1800) / 60} onChange={(value) => patchSection("runtime", "remote_ci_wait_timeout_seconds", Math.round(Number(value) * 60))} help="默认 30 分钟，含排队与执行；超时保留远端 PR，不自动重跑。临时工作区随任务树结束清理。与本地 CI 执行超时独立。" />
          <Field label="监听地址" value={String(props.document.web.host)} onChange={(value) => patchSection("web", "host", value)} />
          <Field label="端口" type="number" value={Number(props.document.web.port)} onChange={(value) => patchSection("web", "port", Number(value))} />
          <Field label="对外访问地址（可选）" value={String(props.document.web.public_url ?? "")} onChange={(value) => patchSection("web", "public_url", value.trim() || null)} placeholder="https://review.example.com" help="用于 GitHub / GitLab 本地 CI 的详情链接，不含 Token。留空按监听配置推导；通配监听仅在局域网地址唯一时生成。反向代理、多网卡或命令行覆盖端口时请填写实际访问地址。" />
          <Field label="管理员 Token 环境变量" value={String(props.document.web.admin_token_env ?? "")} onChange={(value) => patchSection("web", "admin_token_env", value || undefined)} help="非本机监听时必填" />
        </div>
        <div className="toggle-grid">
          <Toggle label="后端自动更新" checked={props.document.web.backend_auto_update !== false} onChange={(value) => patchSection("web", "backend_auto_update", value)} />
          <small>每 5 秒检查本地 Git 提交。提交或拉取新版后端代码后，确认没有未提交的 Python 改动，校验通过并等当前任务结束后自动重启。</small>
        </div>
        <div className="toggle-grid">
          <Toggle label="首次建立快照时额外记录 discovered" checked={Boolean(props.document.scanner.emit_initial_events)} onChange={(value) => patchSection("scanner", "emit_initial_events", value)} />
          <small>只控制 discovered；扫描周期内真实发生的 opened、closed、reopened 等事件始终会记录。</small>
        </div>
      </section>
      <section className="section-card">
        <div className="section-title-row"><div><h2>Teamwork 外层沙盒</h2><p>供模型基座和受限 Agent 统一使用的跨平台执行边界。</p></div></div>
        <Field
          label="Windows 沙盒 Python 路径（可选）"
          value={props.document.runtime.managed_sandbox?.python_binary ?? ""}
          onChange={(value) => patchSection("runtime", "managed_sandbox", {
            ...(props.document.runtime.managed_sandbox ?? {}), python_binary: value.trim() || null,
          })}
          help="留空自动检测当前服务账户已有的 Codex runtime / 服务 Python；创建工作区前在真实沙盒中验证。指定路径不可用时明确报错，不会自动换用其他解释器。"
        />
        <details>
          <summary>高级：curl 自动准备与手动路径</summary>
          <Toggle
            label="自动准备 Windows HTTPS 运行环境"
            checked={props.document.runtime.managed_sandbox?.curl_auto_prepare ?? true}
            onChange={(value) => patchSection("runtime", "managed_sandbox", {
              ...(props.document.runtime.managed_sandbox ?? {}), curl_auto_prepare: value,
            })}
          />
          <Field
            label="Windows 沙盒 curl 路径（可选）"
            value={props.document.runtime.managed_sandbox?.curl_binary ?? ""}
            onChange={(value) => patchSection("runtime", "managed_sandbox", {
              ...(props.document.runtime.managed_sandbox ?? {}), curl_binary: value.trim() || null,
            })}
            help="通常无需填写：服务会复用兼容程序，缺少时自动准备固定版本。填写后仅使用指定 curl.exe，不自动下载或替换；不会关闭证书校验。"
          />
        </details>
        <div className="toggle-grid">
          <Toggle
            label="启用 Teamwork 托管外层沙盒"
            checked={props.document.runtime.managed_sandbox?.enabled ?? true}
            onChange={(enabled) => patchSection("runtime", "managed_sandbox", {
              ...(props.document.runtime.managed_sandbox ?? {}),
              enabled,
            })}
          />
          <Toggle
            label="能力不可用时失败关闭"
            checked={props.document.runtime.managed_sandbox?.fail_closed ?? true}
            disabled={!(props.document.runtime.managed_sandbox?.enabled ?? true)}
            onChange={(fail_closed) => patchSection("runtime", "managed_sandbox", {
              ...(props.document.runtime.managed_sandbox ?? {}),
              fail_closed,
            })}
          />
        </div>
      </section>
      </div>
      </fieldset>
    </div>
  );
}

const MODEL_PROVIDER_DRIVER_OPTIONS: Array<{ value: ModelProviderDriver; label: string }> = [
  { value: "openai_responses", label: "OpenAI Responses" },
  { value: "openai_chat_completions", label: "OpenAI Chat Completions" },
  { value: "anthropic_messages", label: "Anthropic Messages" },
  { value: "gemini_generate_content", label: "Gemini GenerateContent" },
];

function modelProviderDriverLabel(driver: ModelProviderDriver): string {
  if (driver === "codex_cli") return "Codex CLI";
  return MODEL_PROVIDER_DRIVER_OPTIONS.find((item) => item.value === driver)?.label ?? driver;
}

type ModelProviderTransition =
  | { kind: "close" }
  | { kind: "open"; providerId: string }
  | { kind: "create" }
  | { kind: "cancel-edit" };

type ModelProviderPendingAction =
  | { kind: "discard"; transition: ModelProviderTransition }
  | { kind: "delete" };

function ModelProvidersEditor(props: {
  document: ConfigDocument;
  revision: string;
  codexOptions: CodexRuntimeOptions;
  codexRefreshing: boolean;
  codexRefreshError: string;
  onRefreshCodex: () => Promise<void>;
  onSaved: (document: ConfigDocument, revision: string) => void;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
}) {
  const providerIds = useMemo(
    () => Object.keys(props.document.model_providers).sort((left, right) => {
      if (left === "codex-cli") return -1;
      if (right === "codex-cli") return 1;
      return left.localeCompare(right);
    }),
    [props.document.model_providers],
  );
  const [selectedId, setSelectedId] = usePageLocation<string | null>("provider", null);
  const [draftId, setDraftId] = useState("");
  const [draftDocument, setDraftDocument] = useState<ConfigDocument | null>(null);
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState(false);
  const [snapshot, setSnapshot] = useState<ModelProviderSnapshot | null>(null);
  const [visibleKey, setVisibleKey] = useState("");
  const [keyInput, setKeyInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [modelDiscoveryBusy, setModelDiscoveryBusy] = useState(false);
  const [modelDiscoveryMessage, setModelDiscoveryMessage] = useState("");
  const [connectionResult, setConnectionResult] = useState("");
  const [detailError, setDetailError] = useState("");
  const [pendingAction, setPendingAction] = useState<ModelProviderPendingAction | null>(null);

  useBodyScrollLock(selectedId !== null);

  useEffect(() => {
    // 进入 Provider 页面或再次打开 Codex 详情时更新，共享正在进行的请求。
    if (selectedId === null || selectedId === "codex-cli") void props.onRefreshCodex();
  }, [selectedId, props.onRefreshCodex]);

  const reloadSnapshot = useCallback(async () => {
    try {
      setSnapshot(await api<ModelProviderSnapshot>("/api/model-providers"));
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : "Provider 状态加载失败";
      if (selectedId !== null) {
        setDetailError(message);
        props.onError("");
      } else {
        props.onError(message);
      }
    }
  }, [props.onError, selectedId]);

  useEffect(() => {
    void reloadSnapshot();
  }, [props.revision, reloadSnapshot]);

  useEffect(() => {
    setVisibleKey("");
  }, [props.revision]);

  const activeDocument = editing && draftDocument ? draftDocument : props.document;
  const activeId = editing ? draftId : selectedId ?? "";
  const selected = activeDocument.model_providers[activeId];
  const original = selectedId ? props.document.model_providers[selectedId] : undefined;
  const drawer = useDrawerPosition(`provider:${selectedId}`, !!snapshot);
  useUpdateGuard(editing || !!keyInput || !!pendingAction, busy || modelDiscoveryBusy);
  useLayoutEffect(() => {
    if (!editing && selectedId && !original) setSelectedId(null);
  }, [editing, selectedId, original, setSelectedId]);
  const selectedSnapshot = snapshot?.providers.find((item) => item.id === selectedId);
  const external = selected?.driver !== "codex_cli";

  function beginDetailAction() {
    setDetailError("");
    props.onError("");
  }

  function showDetailError(reason: unknown, fallback: string) {
    setDetailError(reason instanceof Error ? reason.message : fallback);
    props.onError("");
  }

  function codexRuntimePayload(document: ConfigDocument) {
    return {
      codex_binary: document.runtime.codex_binary ?? "codex",
      codex_home: document.runtime.codex_home ?? null,
      expected_codex_version: document.runtime.expected_codex_version ?? null,
      inherit_user_mcp_servers: document.runtime.inherit_user_mcp_servers ?? false,
      allowed_user_mcp_servers: document.runtime.allowed_user_mcp_servers ?? [],
      codex: document.runtime.codex ?? {
        execution_mode: "model",
        fast_mode: "inherit",
        extra_config: {},
      },
    };
  }

  const dirty = editing && Boolean(
    creating
    || draftId !== selectedId
    || JSON.stringify(selected) !== JSON.stringify(original)
    || (
      selected?.driver === "codex_cli"
      && JSON.stringify(codexRuntimePayload(activeDocument))
        !== JSON.stringify(codexRuntimePayload(props.document))
    ),
  );
  const idConflict = creating
    && draftId.trim() !== ""
    && Object.hasOwn(props.document.model_providers, draftId.trim());

  function clearDraft() {
    setCreating(false);
    setEditing(false);
    setDraftDocument(null);
    setDraftId("");
    setKeyInput("");
    setModelDiscoveryMessage("");
  }

  function applyTransition(transition: ModelProviderTransition) {
    setPendingAction(null);
    clearDraft();
    setDetailError("");
    props.onError("");
    setVisibleKey("");
    setConnectionResult("");
    setModelDiscoveryMessage("");
    if (transition.kind === "cancel-edit") return;
    if (transition.kind === "close") {
      setSelectedId(null);
      return;
    }
    if (transition.kind === "open") {
      setSelectedId(transition.providerId);
      return;
    }
    let index = 1;
    while (props.document.model_providers[`provider-${index}`]) index += 1;
    const providerId = `provider-${index}`;
    const nextDocument = structuredClone(props.document);
    nextDocument.model_providers[providerId] = {
      display_name: `API Provider ${index}`,
      driver: "openai_responses",
      enabled: true,
      base_url: "https://api.openai.com",
      request_timeout_seconds: 120,
      models: [],
    };
    setSelectedId(providerId);
    setDraftId(providerId);
    setDraftDocument(nextDocument);
    setCreating(true);
    setEditing(true);
  }

  function requestTransition(transition: ModelProviderTransition) {
    if (dirty) {
      setPendingAction({ kind: "discard", transition });
      return;
    }
    applyTransition(transition);
  }

  function openDetail(providerId: string) {
    requestTransition({ kind: "open", providerId });
  }

  function closeDetail() {
    requestTransition({ kind: "close" });
  }

  useEffect(() => {
    if (selectedId === null) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy && !pendingAction) closeDetail();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [selectedId, busy, dirty, pendingAction]);

  function beginCreate() {
    requestTransition({ kind: "create" });
  }

  function beginEdit() {
    if (!selectedId || !props.document.model_providers[selectedId]) return;
    beginDetailAction();
    setDraftId(selectedId);
    setDraftDocument(structuredClone(props.document));
    setCreating(false);
    setEditing(true);
    setVisibleKey("");
    setConnectionResult("");
    setModelDiscoveryMessage("");
  }

  function cancelEdit() {
    requestTransition({ kind: creating ? "close" : "cancel-edit" });
  }

  function updateProvider(patch: Partial<ModelProviderConfig>) {
    if (!draftDocument || !selected) return;
    if (Object.hasOwn(patch, "driver") || Object.hasOwn(patch, "base_url")) {
      setModelDiscoveryMessage("");
    }
    setDraftDocument({
      ...draftDocument,
      model_providers: {
        ...draftDocument.model_providers,
        [draftId]: { ...selected, ...patch },
      },
    });
  }

  function updateDraftProviderId(nextId: string) {
    if (!creating || !draftDocument || !selected) return;
    const nextProviders = { ...draftDocument.model_providers };
    delete nextProviders[draftId];
    nextProviders[nextId] = selected;
    setDraftId(nextId);
    setSelectedId(nextId);
    setDraftDocument({ ...draftDocument, model_providers: nextProviders });
  }

  async function saveProvider() {
    if (!editing || !draftDocument || !selected || !draftId.trim()) return;
    setBusy(true);
    beginDetailAction();
    try {
      const endpoint = creating
        ? "/api/model-providers"
        : `/api/model-providers/${encodeURIComponent(selectedId ?? "")}`;
      const result = await api<{
        revision: string;
        document: ConfigDocument;
        model_providers: ModelProviderSnapshot;
      }>(endpoint, {
        method: creating ? "POST" : "PUT",
        body: JSON.stringify({
          revision: props.revision,
          provider_id: draftId.trim(),
          provider: selected,
          codex_runtime: selected.driver === "codex_cli"
            ? codexRuntimePayload(draftDocument)
            : undefined,
          api_key: external && keyInput.trim() ? keyInput : undefined,
        }),
      });
      const normalized = normalizeDocument(result.document);
      props.onSaved(normalized, result.revision);
      setSnapshot(result.model_providers);
      setSelectedId(draftId.trim());
      clearDraft();
      props.onNotice(creating
        ? `Provider ${draftId.trim()} 已创建并热加载`
        : `Provider ${draftId.trim()} 已保存并热加载`);
    } catch (reason) {
      showDetailError(reason, "Provider 保存失败");
    } finally {
      setBusy(false);
    }
  }

  async function revealKey() {
    if (!selectedId) return;
    if (visibleKey) {
      setVisibleKey("");
      return;
    }
    beginDetailAction();
    try {
      const result = await api<{ api_key: string }>(
        `/api/model-providers/${encodeURIComponent(selectedId)}/key`,
      );
      setVisibleKey(result.api_key);
    } catch (reason) {
      showDetailError(reason, "API Key 查看失败");
    }
  }

  async function replaceKey() {
    if (!selectedId || !keyInput.trim()) return;
    setBusy(true);
    beginDetailAction();
    try {
      const result = await api<ModelProviderSnapshot>(
        `/api/model-providers/${encodeURIComponent(selectedId)}/key`,
        {
          method: "PUT",
          body: JSON.stringify({ api_key: keyInput }),
        },
      );
      setSnapshot(result);
      setKeyInput("");
      setVisibleKey("");
      props.onNotice("API Key 已安全保存");
    } catch (reason) {
      showDetailError(reason, "API Key 保存失败");
    } finally {
      setBusy(false);
    }
  }

  async function refreshModels() {
    if (!selectedId) return;
    setBusy(true);
    beginDetailAction();
    try {
      const result = await api<{
        revision: string;
        document: ConfigDocument;
        model_providers: ModelProviderSnapshot;
      }>(`/api/model-providers/${encodeURIComponent(selectedId)}/refresh-models`, {
        method: "POST",
        body: JSON.stringify({ revision: props.revision }),
      });
      props.onSaved(normalizeDocument(result.document), result.revision);
      setSnapshot(result.model_providers);
      props.onNotice("模型目录已刷新");
    } catch (reason) {
      showDetailError(reason, "模型目录刷新失败");
    } finally {
      setBusy(false);
    }
  }

  async function detectDraftModels() {
    if (!editing || !selected || !external) return;
    setBusy(true);
    setModelDiscoveryBusy(true);
    beginDetailAction();
    setModelDiscoveryMessage("");
    try {
      const result = await api<{ models: string[] }>(
        "/api/model-providers/discover-models",
        {
          method: "POST",
          body: JSON.stringify({
            provider_id: creating ? undefined : selectedId,
            driver: selected.driver,
            base_url: selected.base_url ?? "",
            request_timeout_seconds: Number(selected.request_timeout_seconds ?? 120),
            api_key: keyInput.trim() || undefined,
          }),
        },
      );
      if (result.models.length > 0) {
        updateProvider({ models: result.models });
        setModelDiscoveryMessage(`已检测到 ${result.models.length} 个模型，请从“Provider 默认模型”中选择。`);
      } else {
        setModelDiscoveryMessage("检测成功，但上游未返回可用模型；现有目录未改变，可手工填写模型 ID。");
      }
    } catch (reason) {
      showDetailError(reason, "模型检测失败");
    } finally {
      setBusy(false);
      setModelDiscoveryBusy(false);
    }
  }

  async function testConnection() {
    if (!selectedId) return;
    setBusy(true);
    beginDetailAction();
    setConnectionResult("");
    try {
      const result = await api<CodexConnectionTestResult & { provider_id: string }>(
        `/api/model-providers/${encodeURIComponent(selectedId)}/connection-test`,
        { method: "POST" },
      );
      setConnectionResult(
        `${result.model ?? "默认模型"} · ${result.elapsed_seconds.toFixed(2)} 秒 · ${result.reply}`,
      );
    } catch (reason) {
      showDetailError(reason, "Provider 连接测试失败");
    } finally {
      setBusy(false);
    }
  }

  async function deleteProvider() {
    if (!selectedId || !selectedSnapshot?.deletable || !selected) return;
    setBusy(true);
    beginDetailAction();
    try {
      const result = await api<{
        revision: string;
        document: ConfigDocument;
        model_providers: ModelProviderSnapshot;
      }>(`/api/model-providers/${encodeURIComponent(selectedId)}`, {
        method: "DELETE",
        body: JSON.stringify({ revision: props.revision }),
      });
      props.onSaved(normalizeDocument(result.document), result.revision);
      setSnapshot(result.model_providers);
      clearDraft();
      setSelectedId(null);
      setVisibleKey("");
      setPendingAction(null);
      props.onNotice("Provider 已删除，相关引用已回退");
    } catch (reason) {
      showDetailError(reason, "Provider 删除失败");
      setPendingAction(null);
    } finally {
      setBusy(false);
    }
  }

  const confirmation = useMemo<AgentActionConfirmation | null>(() => {
    if (!pendingAction || !selected) return null;
    if (pendingAction.kind === "discard") {
      return {
        eyebrow: "MODEL PROVIDER",
        title: "放弃未保存的 Provider 修改？",
        description: "当前详情中的修改尚未保存，继续后无法从页面恢复。",
        details: [
          { label: "Provider", value: selected.display_name },
          { label: "Provider ID", value: activeId || "新 Provider", mono: true },
          { label: "配置版本", value: shortRevision(props.revision), mono: true },
        ],
        impactTitle: "只放弃当前草稿",
        impact: "已保存配置、受管密钥、模型目录和历史运行快照不会受到影响。",
        cancelLabel: "继续编辑",
        confirmLabel: "放弃修改",
        dangerous: true,
      };
    }
    if (!selectedSnapshot?.deletable) return null;
    const impacts = [
      selectedSnapshot.is_global_default ? "全局默认模型将回退到 Codex CLI" : "",
      selectedSnapshot.is_temporary_model ? "该 Provider 的临时全局模型设置将被移除" : "",
      selectedSnapshot.is_global_fallback ? "全局模型回退链将移除该节点" : "",
      selectedSnapshot.referenced_agents.length
        ? `${selectedSnapshot.referenced_agents.length} 个 Agent 将清理该 Provider 引用，显式主模型回退到全局默认`
        : "",
    ].filter(Boolean);
    return {
      eyebrow: "MODEL PROVIDER",
      title: `删除 Provider ${selected.display_name}？`,
      description: "删除后会立即保存配置并通知后台热加载。",
      details: [
        { label: "Provider", value: selected.display_name },
        { label: "Provider ID", value: activeId, mono: true },
        { label: "全局默认", value: selectedSnapshot.is_global_default ? "是" : "否" },
        { label: "全局回退", value: selectedSnapshot.is_global_fallback ? "是" : "否" },
        { label: "临时模型设置", value: selectedSnapshot.is_temporary_model ? "是" : "否" },
        { label: "Agent 引用", value: `${selectedSnapshot.referenced_agents.length} 个` },
      ],
      impactTitle: impacts.length > 0 ? "相关引用将自动回退" : "删除 Provider 配置与凭据",
      impact: `${impacts.length > 0 ? `${impacts.join("；")}。` : ""}历史运行快照不会删除。`,
      confirmLabel: "确认删除",
      dangerous: true,
    };
  }, [activeId, pendingAction, props.revision, selected, selectedSnapshot]);

  function confirmPendingAction() {
    if (pendingAction?.kind === "delete") {
      void deleteProvider();
      return;
    }
    if (pendingAction?.kind === "discard") {
      applyTransition(pendingAction.transition);
    }
  }

  const selectedResolved = selected
    ? resolvedProviderModel(activeDocument, props.codexOptions, activeId)
    : null;
  const modelOptions = selected
    ? (selected.models ?? []).map((model) => ({
        slug: model,
        display_name: model,
        supported_reasoning_levels: [],
        supports_fast_mode: false,
      }))
    : [];
  const modelHelp = modelDiscoveryMessage || `当前解析：${selected?.display_name ?? "Provider"} / ${selectedResolved?.concrete ?? "暂未解析"}`;

  return (
    <>
      <section className="section-card provider-list-page">
        <div className="section-title-row provider-list-title">
          <div>
            <h2>Provider</h2>
            <p>点击一行查看详情；每个 Provider 独立编辑、保存和测试连接。</p>
          </div>
          <button className="button primary" type="button" onClick={beginCreate}>+ 新增 API Provider</button>
        </div>
        <div className="provider-config-table">
          <div className="provider-config-table-head" aria-hidden="true">
            <span>Provider</span><span>协议 / 模式</span><span>默认模型</span><span>状态</span><span />
          </div>
          <div className="provider-config-items">
            {providerIds.map((providerId) => {
              const provider = props.document.model_providers[providerId];
              const item = snapshot?.providers.find((candidate) => candidate.id === providerId);
              const resolved = resolvedProviderModel(
                props.document,
                props.codexOptions,
                providerId,
              );
              const mode = provider.driver === "codex_cli"
                ? props.document.runtime.codex?.execution_mode === "cli"
                  ? "完整 CLI 模式"
                  : "基座模式"
                : modelProviderDriverLabel(provider.driver);
              return (
                <button
                  key={providerId}
                  type="button"
                  className="provider-config-row"
                  onClick={() => openDetail(providerId)}
                >
                  <span className="provider-config-identity">
                    <span className="provider-config-avatar" aria-hidden="true">P</span>
                    <span>
                      <strong>{provider.display_name}</strong>
                      <small>{providerId}</small>
                    </span>
                  </span>
                  <span><strong>{provider.driver === "codex_cli" ? "Codex CLI" : modelProviderDriverLabel(provider.driver)}</strong><small>{mode}</small></span>
                  <span><strong>{resolved.concrete}</strong><small>{provider.default_model ? "Provider 默认" : "动态解析"}</small><small>窗口：{formatContextWindow(providerContextWindow(provider).tokens)}{provider.context_window_tokens == null ? "（系统默认）" : ""}</small></span>
                  <span className="provider-config-badges">
                    <em className={provider.enabled === false ? "disabled" : "enabled"}>
                      {provider.enabled === false ? "已停用" : "已启用"}
                    </em>
                    {item?.is_global_default && <em>全局默认</em>}
                    {activeTemporaryModel(props.document)?.provider === providerId && <em>临时全局</em>}
                    {item?.builtin && <em>内置</em>}
                  </span>
                  <span className="provider-config-arrow" aria-hidden="true">›</span>
                </button>
              );
            })}
          </div>
        </div>
      </section>

      {selectedId !== null && selected && (
        <div className="run-drawer-layer provider-detail-layer">
          <button
            type="button"
            className="run-drawer-backdrop"
            aria-label="关闭 Provider 详情"
            onClick={closeDetail}
          />
          <aside
            {...drawer.attributes}
            className="run-drawer provider-detail-drawer"
            role="dialog"
            aria-modal="true"
            aria-label={`${selected.display_name} Provider 详情`}
          >
            <header className="run-drawer-head provider-detail-head">
              <div>
                <span className="eyebrow">{activeId}</span>
                <h2>{selected.display_name}</h2>
                <p>{creating ? "尚未保存的新 Provider" : editing ? "当前修改仅保存在详情草稿" : "当前已保存配置"}</p>
              </div>
              <div className="run-drawer-actions provider-detail-actions">
                {editing ? (
                  <>
                    <button className="button secondary" type="button" disabled={busy} onClick={cancelEdit}>取消</button>
                    <button className="button primary" type="button" disabled={busy || !dirty || !draftId.trim() || idConflict} onClick={() => void saveProvider()}>
                      {busy ? "保存中…" : "保存 Provider"}
                    </button>
                  </>
                ) : (
                  <>
                    <button className="button secondary" type="button" disabled={busy || !selectedSnapshot} onClick={() => void testConnection()}>
                      {busy ? "测试中…" : "连接测试"}
                    </button>
                    {selectedSnapshot?.deletable && <button className="button danger" type="button" disabled={busy} onClick={() => setPendingAction({ kind: "delete" })}>删除</button>}
                    <button className="button primary" type="button" onClick={beginEdit}>编辑 Provider</button>
                  </>
                )}
                <button className="run-drawer-close" type="button" aria-label="关闭" disabled={busy} onClick={closeDetail}>×</button>
              </div>
            </header>
            {detailError && (
              <div className="alert error provider-detail-alert" role="alert">
                <span>{detailError}</span>
                <button type="button" aria-label="关闭 Provider 错误提示" onClick={() => setDetailError("")}>×</button>
              </div>
            )}
            <div className="run-drawer-body provider-detail-body">
              {connectionResult && <div className="alert success">{connectionResult}</div>}
              <section className="section-card">
                <div className="section-title-row">
                  <div><h2>基本配置</h2><p>Provider 身份稳定；保存只更新当前 Provider。</p></div>
                </div>
                <fieldset className="config-editor-surface" disabled={!editing || busy}>
                  <div className="form-grid three">
                    {creating ? (
                      <Field label="Provider ID" value={draftId} onChange={updateDraftProviderId} help={idConflict ? "该 Provider ID 已存在" : "保存后不可修改"} />
                    ) : (
                      <Field label="Provider ID" value={activeId} disabled onChange={() => undefined} />
                    )}
                    <Field label="显示名称" value={selected.display_name} onChange={(display_name) => updateProvider({ display_name })} />
                    <SelectField
                      label="驱动协议"
                      value={selected.driver}
                      disabled={activeId === "codex-cli"}
                      onChange={(driver) => updateProvider({ driver: driver as ModelProviderDriver })}
                      options={activeId === "codex-cli"
                        ? [{ value: "codex_cli", label: "Codex CLI（内置）" }]
                        : MODEL_PROVIDER_DRIVER_OPTIONS}
                    />
                    <Toggle label="启用 Provider" checked={selected.enabled !== false} onChange={(enabled) => updateProvider({ enabled })} />
                    {external && <Field label="Base URL" value={selected.base_url ?? ""} onChange={(base_url) => updateProvider({ base_url })} placeholder="https://api.example.com" />}
                    <ModelField
                      id={`provider-model-${activeId}`}
                      label="Provider 默认模型"
                      value={selected.default_model ?? ""}
                      placeholder={selectedResolved?.defaultLabel ?? "Provider 默认模型"}
                      models={selected.driver === "codex_cli" ? props.codexOptions.models : modelOptions}
                      onChange={(default_model) => updateProvider({
                        default_model: default_model || undefined,
                        model_reasoning_effort: modelSupportsReasoningEffort(
                          selected,
                          default_model || selectedResolved?.model,
                        )
                          ? selected.model_reasoning_effort
                          : undefined,
                      })}
                      help={modelHelp}
                    />
                    <ContextWindowField
                      value={selected.context_window_tokens}
                      inherited={{ tokens: DEFAULT_CONTEXT_WINDOW_TOKENS, source: "系统默认" }}
                      onChange={(context_window_tokens) => updateProvider({ context_window_tokens })}
                    />
                    {external && <Field label="请求超时（秒）" type="number" value={Number(selected.request_timeout_seconds ?? 120)} onChange={(value) => updateProvider({ request_timeout_seconds: Number(value) })} />}
                    {external && <Field label="并发上限（可选）" type="number" value={selected.max_concurrency ?? ""} onChange={(value) => updateProvider({ max_concurrency: value ? Number(value) : null })} />}
                    {external && (
                      <SelectField
                        label="默认推理强度（可选）"
                        value={modelSupportsReasoningEffort(selected, selectedResolved?.model)
                          ? selected.model_reasoning_effort ?? ""
                          : ""}
                        disabled={!modelSupportsReasoningEffort(selected, selectedResolved?.model)}
                        onChange={(model_reasoning_effort) => updateProvider({ model_reasoning_effort: model_reasoning_effort || undefined })}
                        options={modelSupportsReasoningEffort(selected, selectedResolved?.model)
                          ? [
                              { value: "", label: "不向上游显式传递" },
                              ...reasoningEffortOptions(EXTERNAL_REASONING_LEVELS, selected.model_reasoning_effort)
                                .map((value) => ({ value, label: value })),
                            ]
                          : [{ value: "", label: "不适用（非 GPT 模型）" }]}
                      />
                    )}
                    {external && (
                      <SelectField
                        label="默认输出详细度（可选）"
                        value={selected.model_verbosity ?? ""}
                        onChange={(model_verbosity) => updateProvider({ model_verbosity: model_verbosity ? model_verbosity as ModelProviderConfig["model_verbosity"] : undefined })}
                        options={[
                          { value: "", label: "使用 Provider / 模型默认" },
                          { value: "low", label: "低" },
                          { value: "medium", label: "中" },
                          { value: "high", label: "高" },
                        ]}
                      />
                    )}
                    {external && (
                      <SelectField
                        label="默认交互风格（可选）"
                        value={selected.personality ?? ""}
                        onChange={(personality) => updateProvider({ personality: personality ? personality as ModelProviderConfig["personality"] : undefined })}
                        options={[
                          { value: "", label: "无 Provider 预设" },
                          { value: "none", label: "无预设" },
                          { value: "friendly", label: "友好" },
                          { value: "pragmatic", label: "务实" },
                        ]}
                      />
                    )}
                  </div>
                  {external && (
                    <label className="field provider-model-list-field">
                      <span>手工模型目录</span>
                      <textarea
                        rows={5}
                        value={(selected.models ?? []).join("\n")}
                        onChange={(event) => updateProvider({
                          models: event.target.value.split("\n").map((item) => item.trim()).filter(Boolean),
                        })}
                        placeholder="每行一个模型 ID"
                      />
                      <small>可以点击“检测模型”读取上游目录，也可以手工维护模型 ID。</small>
                    </label>
                  )}
                </fieldset>
              </section>

              {external && (
                <section className="section-card">
                  <div className="section-title-row">
                    <div><h2>API Key</h2><p>默认脱敏；小眼睛只在当前详情临时显示明文。</p></div>
                    {!creating && (
                      <button className="button secondary" type="button" disabled={!selectedSnapshot?.api_key_configured} onClick={() => void revealKey()}>
                        {visibleKey ? "隐藏明文" : "查看明文"}
                      </button>
                    )}
                  </div>
                  {!creating && <div className="credential-value mono">{visibleKey || selectedSnapshot?.masked_key || "尚未配置"}</div>}
                  <div className="form-grid two">
                    <Field
                      label={selectedSnapshot?.api_key_configured ? "替换 API Key" : "API Key"}
                      type="password"
                      value={keyInput}
                      onChange={setKeyInput}
                      help={creating ? "将与新 Provider 一起安全保存" : undefined}
                    />
                    <div className="field-action">
                      {!creating && <button className="button secondary" type="button" disabled={busy || !keyInput.trim()} onClick={() => void replaceKey()}>安全保存</button>}
                      {editing ? (
                        <button className="button secondary" type="button" disabled={busy || !selected.base_url?.trim() || !selected.driver || (creating ? !keyInput.trim() : (!keyInput.trim() && !selectedSnapshot?.api_key_configured))} onClick={() => void detectDraftModels()}>
                          {modelDiscoveryBusy ? "检测中…" : "检测模型"}
                        </button>
                      ) : (
                        <button className="button secondary" type="button" disabled={busy || !selectedSnapshot?.api_key_configured} onClick={() => void refreshModels()}>检测并刷新模型</button>
                      )}
                    </div>
                  </div>
                  {modelDiscoveryMessage && <div className="provider-model-discovery-note" role="status">{modelDiscoveryMessage}</div>}
                </section>
              )}

              {selected.driver === "codex_cli" && (
                <>
                  <CodexRuntimeEditor
                    document={activeDocument}
                    options={props.codexOptions}
                    refreshing={props.codexRefreshing}
                    refreshError={props.codexRefreshError}
                    onRefresh={props.onRefreshCodex}
                    editable={editing && !busy}
                    onChange={setDraftDocument}
                  />
                  <CodexAccountCard
                    configuredHome={props.document.runtime.codex_home ? String(props.document.runtime.codex_home) : undefined}
                    homeHasUnsavedChange={String(activeDocument.runtime.codex_home ?? "") !== String(props.document.runtime.codex_home ?? "")}
                  />
                </>
              )}
            </div>
          </aside>
        </div>
      )}
      <AgentActionConfirmationDialog
        model={confirmation}
        busy={busy}
        onCancel={() => { if (!busy) setPendingAction(null); }}
        onConfirm={confirmPendingAction}
      />
    </>
  );
}

function ContextWindowField(props: {
  value?: number | null;
  inherited: ContextWindow;
  onChange: (value: number | null) => void;
}) {
  // 空值保留继承语义；只显示有效数值，不将 placeholder 固化到草稿。
  const effective = props.value ?? props.inherited.tokens;
  return <Field
    className="context-window-field"
    label="上下文窗口（tokens，可选）"
    type="number"
    value={props.value ?? ""}
    placeholder={`继承：${formatContextWindow(props.inherited.tokens)}`}
    onChange={(value) => props.onChange(value === "" ? null : Number(value))}
    help={`当前有效：${formatContextWindow(effective)} · ${props.value == null ? props.inherited.source : "当前显式配置"}；留空继承`}
  />;
}

function effectiveInheritedModel(
  document: ConfigDocument,
  options: CodexRuntimeOptions,
): { value?: string | null; label: string } {
  const providerModel = document.model_providers["codex-cli"]?.default_model?.trim();
  if (providerModel) {
    return {
      value: providerModel,
      label: `${document.runtime.codex?.execution_mode === "cli" ? "CLI" : "基座"}默认模型（${providerModel}）`,
    };
  }
  if (options.codex_model) {
    return {
      value: options.codex_model,
      label: options.codex_model_source === "codex"
        ? `继承 Codex 有效配置（${options.codex_model}）`
        : `继承 Codex 用户配置（${options.codex_model}）`,
    };
  }
  return {
    value: null,
    label: `${document.runtime.codex?.execution_mode === "cli" ? "CLI" : "基座"}默认模型（暂未解析）`,
  };
}

function resolvedProviderModel(
  document: ConfigDocument,
  options: CodexRuntimeOptions,
  providerId: string,
  configuredModel?: string | null,
): {
  providerName: string;
  model?: string;
  concrete: string;
  defaultLabel: string;
  models: CodexRuntimeOptions["models"];
} {
  const provider = document.model_providers[providerId];
  const codexProvider = provider?.driver === "codex_cli";
  const model = configuredModel
    || provider?.default_model
    || provider?.models?.[0]
    || (codexProvider ? options.inherited_model.value ?? undefined : undefined);
  const concrete = model ?? (codexProvider
    ? "暂未解析：Codex 配置与账号未返回具体模型"
    : "暂未解析：Provider 未配置默认模型");
  const models = codexProvider
    ? options.models
    : (provider?.models ?? []).map((item) => ({
        slug: item,
        display_name: item,
        supported_reasoning_levels: [],
        supports_fast_mode: false,
      }));
  return {
    providerName: provider?.display_name ?? providerId,
    model,
    concrete,
    defaultLabel: provider?.driver === "codex_cli"
      ? `${document.runtime.codex?.execution_mode === "cli" ? "CLI" : "基座"}默认模型（${concrete}）`
      : `Provider 默认模型（${concrete}）`,
    models,
  };
}

function reasoningLevelsForProvider(
  options: CodexRuntimeOptions,
  provider: ModelProviderConfig | undefined,
  model: string | null | undefined,
  current?: string | null,
): string[] {
  if (!modelSupportsReasoningEffort(provider, model)) return [];
  if (provider?.driver === "codex_cli") {
    return reasoningLevels(options, model, current ?? undefined);
  }
  return reasoningEffortOptions(EXTERNAL_REASONING_LEVELS, current);
}

function agentModelDisplay(
  document: ConfigDocument,
  options: CodexRuntimeOptions,
  agent: Agent,
): string {
  if (agent.model_provider) {
    const resolved = resolvedProviderModel(document, options, agent.model_provider, agent.model);
    return agent.model
      ? `${resolved.providerName} / ${agent.model}`
      : `${resolved.providerName} / ${resolved.defaultLabel}`;
  }
  const temporary = activeTemporaryModel(document);
  const globalDefault = temporary ?? document.runtime.default_model ?? { provider: "codex-cli" };
  const resolved = resolvedProviderModel(document, options, globalDefault.provider, globalDefault.model);
  return `继承${temporary ? "临时全局模型" : "全局默认"}（${resolved.providerName} / ${resolved.concrete}）`;
}

function ModelFallbackEditor(props: {
  document: ConfigDocument;
  codexOptions: CodexRuntimeOptions;
  value: ModelSelection[];
  onChange: (value: ModelSelection[]) => void;
  idPrefix: string;
  // 临时模型复用同一组模型参数控件，隐藏列表操作。
  single?: boolean;
  title?: string;
  description?: string;
  agentReasoningEffort?: string | null;
}) {
  const providerOptions = Object.entries(props.document.model_providers).map(([id, provider]) => ({
    value: id,
    label: `${provider.display_name}${provider.enabled === false ? "（已停用）" : ""}`,
  }));
  function update(index: number, patch: Partial<ModelSelection>) {
    props.onChange(props.value.map((item, itemIndex) => (
      itemIndex === index ? { ...item, ...patch } : item
    )));
  }
  return (
    <section className={props.single ? "temporary-model-fields" : "model-fallback-section"}>
      {!props.single && <div className="choice-title">
        <strong>{props.title}</strong>
        <p>{props.description}</p>
      </div>}
      <div className="model-fallback-list">
        {props.value.map((selection, index) => {
          const provider = props.document.model_providers[selection.provider]
            ?? props.document.model_providers["codex-cli"];
          const resolved = resolvedProviderModel(
            props.document,
            props.codexOptions,
            selection.provider,
            selection.model,
          );
          const providerDefaultResolved = resolvedProviderModel(
            props.document,
            props.codexOptions,
            selection.provider,
          );
          const effortDisplay = reasoningEffortPresentation(
            props.document, props.codexOptions, provider, resolved.model,
            selection.reasoning_effort, props.agentReasoningEffort,
          );
          return (
            <div className="model-fallback-row" key={`${props.idPrefix}-${index}`}>
              {!props.single && <span className="model-fallback-index">备用 {index + 1}</span>}
              <div className="field model-fallback-provider-field">
                <span id={`${props.idPrefix}-${index}-provider-label`}>Provider</span>
                <SelectControl
                  value={selection.provider}
                  onChange={(providerId) => update(index, {
                    provider: providerId,
                    model: undefined,
                    reasoning_effort: undefined,
                  })}
                  options={providerOptions}
                  ariaLabelledBy={`${props.idPrefix}-${index}-provider-label`}
                  className="model-fallback-provider-select"
                />
              </div>
              <ModelField
                id={`${props.idPrefix}-${index}`}
                label="模型"
                value={selection.model ?? ""}
                placeholder={resolved.defaultLabel}
                models={resolved.models}
                onChange={(model) => update(index, {
                  model: model || undefined,
                  reasoning_effort: modelSupportsReasoningEffort(
                    provider,
                    model || providerDefaultResolved.model,
                  )
                    ? selection.reasoning_effort
                    : undefined,
                })}
                help={`${provider?.display_name ?? selection.provider} / ${resolved.concrete}`}
              />
              <SelectField
                label="推理 effort"
                value={modelSupportsReasoningEffort(provider, resolved.model) ? selection.reasoning_effort ?? "" : ""}
                disabled={!modelSupportsReasoningEffort(provider, resolved.model)}
                onChange={(reasoning_effort) => update(index, { reasoning_effort: reasoning_effort || undefined })}
                options={modelSupportsReasoningEffort(provider, resolved.model)
                  ? [
                      { value: "", label: effortDisplay.inheritLabel },
                      ...reasoningLevelsForProvider(
                        props.codexOptions,
                        provider,
                        resolved.model,
                        selection.reasoning_effort,
                      ).map((value) => ({ value, label: value })),
                    ]
                  : [{ value: "", label: effortDisplay.inheritLabel }]}
                help={effortDisplay.help}
                className="model-fallback-reasoning-field"
              />
              <ContextWindowField
                value={selection.context_window_tokens}
                inherited={inheritedProviderWindow(props.document, selection.provider)}
                onChange={(context_window_tokens) => update(index, { context_window_tokens })}
              />
              {!props.single && <div className="model-fallback-actions">
                <button
                  type="button"
                  className="button secondary compact"
                  disabled={index === 0}
                  onClick={() => {
                    const next = [...props.value];
                    [next[index - 1], next[index]] = [next[index], next[index - 1]];
                    props.onChange(next);
                  }}
                  aria-label={`上移第 ${index + 1} 个回退模型`}
                >↑</button>
                <button
                  type="button"
                  className="button secondary compact"
                  disabled={index === props.value.length - 1}
                  onClick={() => {
                    const next = [...props.value];
                    [next[index], next[index + 1]] = [next[index + 1], next[index]];
                    props.onChange(next);
                  }}
                  aria-label={`下移第 ${index + 1} 个回退模型`}
                >↓</button>
                <button
                  type="button"
                  className="button danger compact"
                  onClick={() => props.onChange(props.value.filter((_, itemIndex) => itemIndex !== index))}
                >删除</button>
              </div>}
            </div>
          );
        })}
      </div>
      {!props.single && <button
        type="button"
        className="button secondary compact"
        onClick={() => props.onChange([
          ...props.value,
          { provider: "codex-cli" },
        ])}
      >+ 添加回退模型</button>}
    </section>
  );
}

type InheritedSettingKey = keyof CodexRuntimeOptions["inherited_settings"];

const SETTING_VALUE_LABELS: Record<InheritedSettingKey, Record<string, string>> = {
  model_reasoning_effort: {
    low: "低",
    medium: "中",
    high: "高",
    xhigh: "超高",
    max: "最大",
    ultra: "极高",
  },
  fast_mode: {
    standard: "标准模式",
    default: "标准模式",
    fast: "快速模式",
    priority: "快速模式",
  },
  model_verbosity: { low: "低", medium: "中", high: "高" },
  personality: { none: "无预设", friendly: "友好", pragmatic: "务实" },
  web_search: {
    disabled: "禁用",
    cached: "缓存搜索",
    indexed: "索引搜索",
    live: "实时搜索",
  },
};

const SETTING_SOURCE_LABELS: Record<CodexInheritedSetting["source"], string> = {
  codex: "Codex 有效配置",
  user: "Codex 用户配置",
  model: "模型默认",
  builtin: "Codex 默认",
  runtime: "运行时默认",
  provider: "Provider 默认",
  unknown: "Codex / 模型默认",
};

function settingValueLabel(key: InheritedSettingKey, setting: CodexInheritedSetting): string {
  if (!setting.known || !setting.value) return "UNK";
  return SETTING_VALUE_LABELS[key][setting.value] ?? setting.value;
}

function baseInheritedSetting(
  options: CodexRuntimeOptions,
  key: InheritedSettingKey,
  model?: string | null,
  sandbox?: Agent["sandbox"],
): CodexInheritedSetting {
  const configured = options.inherited_settings?.[key] ?? {
    value: null,
    source: "unknown",
    known: false,
  };
  if (key === "model_reasoning_effort" && !configured.known) {
    const modelEntry = options.models.find((item) => item.slug === model);
    if (modelEntry?.default_reasoning_level) {
      return {
        value: modelEntry.default_reasoning_level,
        source: "model",
        known: true,
      };
    }
  }
  if (
    key === "web_search"
    && configured.source === "builtin"
    && sandbox === "danger-full-access"
  ) {
    return { value: "live", source: "builtin", known: true };
  }
  return configured;
}

function runtimeInheritedSetting(
  document: ConfigDocument,
  options: CodexRuntimeOptions,
  key: InheritedSettingKey,
  model?: string | null,
  sandbox?: Agent["sandbox"],
  provider?: ModelProviderConfig,
): CodexInheritedSetting {
  if (provider && provider.driver !== "codex_cli") {
    if (key === "model_reasoning_effort" && !modelSupportsReasoningEffort(provider, model)) {
      return { value: null, source: "provider", known: false };
    }
    const providerValues: Partial<Record<InheritedSettingKey, string | undefined>> = {
      model_reasoning_effort: provider.model_reasoning_effort,
      fast_mode: "standard",
      model_verbosity: provider.model_verbosity,
      personality: provider.personality,
      web_search: "disabled",
    };
    const value = providerValues[key];
    return { value: value ?? null, source: "provider", known: Boolean(value) };
  }
  const codex = document.runtime.codex ?? {};
  const explicitValue = codex[key];
  const hasExplicitValue = key === "fast_mode"
    ? Boolean(explicitValue && explicitValue !== "inherit")
    : Boolean(explicitValue);
  if (hasExplicitValue) {
    return {
      value: String(explicitValue),
      source: "runtime",
      known: true,
    };
  }
  return baseInheritedSetting(options, key, model, sandbox);
}

function runtimeInheritanceLabel(
  key: InheritedSettingKey,
  setting: CodexInheritedSetting,
): string {
  return `继承 ${SETTING_SOURCE_LABELS[setting.source]}（${settingValueLabel(key, setting)}）`;
}

function agentInheritanceLabel(
  key: InheritedSettingKey,
  setting: CodexInheritedSetting,
): string {
  const value = settingValueLabel(key, setting);
  if (value === "UNK") return `继承 ${SETTING_SOURCE_LABELS[setting.source]}（UNK）`;
  return `继承运行时默认（${value} · ${SETTING_SOURCE_LABELS[setting.source]}）`;
}

function reasoningLevels(
  options: CodexRuntimeOptions,
  model?: string | null,
  current?: string,
): string[] {
  const modelEntry = options.models.find((item) => item.slug === model);
  return reasoningEffortOptions(modelEntry?.supported_reasoning_levels ?? REASONING_LEVELS, current);
}

function CodexRuntimeEditor(props: {
  document: ConfigDocument;
  options: CodexRuntimeOptions;
  editable: boolean;
  refreshing: boolean;
  refreshError: string;
  onRefresh: () => Promise<void>;
  onChange: (document: ConfigDocument) => void;
}) {
  const codex = props.document.runtime.codex ?? {};
  const inherited = effectiveInheritedModel(props.document, props.options);
  const selectedModel = props.document.model_providers["codex-cli"]?.default_model
    || props.options.codex_model;
  const inheritedReasoning = baseInheritedSetting(
    props.options,
    "model_reasoning_effort",
    selectedModel,
  );
  const inheritedFastMode = baseInheritedSetting(props.options, "fast_mode", selectedModel);
  const inheritedVerbosity = baseInheritedSetting(props.options, "model_verbosity", selectedModel);
  const inheritedPersonality = baseInheritedSetting(props.options, "personality", selectedModel);
  const inheritedWebSearch = baseInheritedSetting(props.options, "web_search", selectedModel);

  function patchRuntime(patch: Record<string, unknown>) {
    props.onChange({
      ...props.document,
      runtime: { ...props.document.runtime, ...patch },
    });
  }

  function patchCodex(patch: Partial<CodexRuntimeConfig>) {
    patchRuntime({ codex: { ...codex, ...patch } });
  }

  return (
    <div className="page-stack">
      <section className="section-card">
        <div className="section-title-row">
          <div>
            <h2>Codex CLI 配置</h2>
            <p>配置内置 Codex CLI 的命令、账号环境和驱动专属默认参数。</p>
          </div>
          <button className="button secondary" type="button" disabled={props.refreshing} onClick={() => void props.onRefresh()}>
            {props.refreshing ? "刷新中…" : "刷新模型"}
          </button>
        </div>
        <div className="agent-workspace-note" role="status" aria-live="polite">
          <strong>模型目录</strong>
          <span>
            {codexCatalogSourceLabel(props.options)}
            {props.options.catalog_checked_at ? ` · 最近查询 ${new Date(props.options.catalog_checked_at).toLocaleString()}` : ""}
            。刷新使用已保存的 CLI 与 CODEX_HOME，不包含尚未保存的修改，不改变已选模型。
          </span>
        </div>
        {(props.refreshError || props.options.catalog_error || props.options.catalog_warning) && (
          <div className="alert error" role="status">
            {[props.refreshError, props.options.catalog_error, props.options.catalog_warning].filter(Boolean).join("；")}
          </div>
        )}
        <fieldset className="config-editor-surface" disabled={!props.editable}>
        <div className="runtime-mode-stack">
          <div className="agent-workspace-note">
            <strong>当前模型来源</strong>
            <span>
              {inherited.label}。Agent 未显式选择模型时由“全局配置与环境”的默认模型决定；
              仓库中的 .codex/config.toml 仍可能参与 Codex CLI 原生合并。
            </span>
          </div>
          <div className="agent-workspace-note">
            <strong>实际后台 CLI</strong>
            <span>
              {props.options.binary.resolved_path ?? String(props.document.runtime.codex_binary ?? "codex")}
              {props.options.binary.version ? ` · ${props.options.binary.version}` : " · 版本无法识别"}
              {` · CODEX_HOME ${props.options.codex_home}`}
            </span>
          </div>
        </div>
        {props.options.version_warning && <div className="alert error">{props.options.version_warning}</div>}
        {props.options.effective_config_error && (
          <div className="alert error">
            无法通过 Codex 读取完整有效配置，当前继承值已回退到用户配置；无法确定的字段显示 UNK。
          </div>
        )}
        <div className="form-grid three runtime-config-grid">
          <SelectField
            label="Codex 执行模式"
            value={codex.execution_mode ?? "model"}
            onChange={(value) => patchCodex({ execution_mode: value as CodexRuntimeConfig["execution_mode"] })}
            options={[
              { value: "model", label: "基座模式（默认）" },
              { value: "cli", label: "完整 Codex CLI 模式" },
            ]}
            help="基座模式复用 Codex OAuth 登录态并由 Teamwork 执行工具循环"
          />
          <Field
            label="Codex CLI 命令"
            value={String(props.document.runtime.codex_binary ?? "codex")}
            onChange={(codex_binary) => patchRuntime({ codex_binary: codex_binary || "codex" })}
            help="可以填写命令名或服务端绝对路径"
          />
          <Field
            label="后台 Codex Home（可选）"
            value={String(props.document.runtime.codex_home ?? "")}
            placeholder="留空继承 CODEX_HOME 或 ~/.codex"
            onChange={(codex_home) => patchRuntime({ codex_home: codex_home || undefined })}
            help="配置独立目录可隔离模型缓存；需要在该目录下单独完成 Codex 登录"
          />
          <Field
            label="期望 CLI 版本（可选）"
            value={String(props.document.runtime.expected_codex_version ?? "")}
            placeholder={props.options.binary.version ?? "例如 0.146.0"}
            onChange={(expected_codex_version) => patchRuntime({ expected_codex_version: expected_codex_version || undefined })}
            help="填写后版本不一致会阻止 Agent 启动"
          />
          <SelectField
            label="默认推理强度"
            value={codex.model_reasoning_effort ?? ""}
            onChange={(value) => patchCodex({ model_reasoning_effort: value || undefined })}
            options={[
              {
                value: "",
                label: runtimeInheritanceLabel("model_reasoning_effort", inheritedReasoning),
              },
              ...reasoningLevels(props.options, selectedModel, codex.model_reasoning_effort).map((value) => ({ value, label: value })),
            ]}
            help="不同模型支持的强度可能不同"
          />
          <SelectField
            label="快速模式"
            value={codex.fast_mode ?? "inherit"}
            onChange={(value) => patchCodex({ fast_mode: value as CodexRuntimeConfig["fast_mode"] })}
            options={[
              {
                value: "inherit",
                label: runtimeInheritanceLabel("fast_mode", inheritedFastMode),
              },
              { value: "standard", label: "标准模式" },
              { value: "fast", label: "快速模式" },
            ]}
            help="快速模式的可用性和用量倍率由当前模型与账号决定"
          />
          <SelectField
            label="输出详细度"
            value={codex.model_verbosity ?? ""}
            onChange={(value) => patchCodex({ model_verbosity: value ? value as CodexRuntimeConfig["model_verbosity"] : undefined })}
            options={[
              {
                value: "",
                label: runtimeInheritanceLabel("model_verbosity", inheritedVerbosity),
              },
              { value: "low", label: "低" },
              { value: "medium", label: "中" },
              { value: "high", label: "高" },
            ]}
          />
          <SelectField
            label="交互风格"
            value={codex.personality ?? ""}
            onChange={(value) => patchCodex({ personality: value ? value as CodexRuntimeConfig["personality"] : undefined })}
            options={[
              {
                value: "",
                label: runtimeInheritanceLabel("personality", inheritedPersonality),
              },
              { value: "none", label: "无预设" },
              { value: "friendly", label: "友好" },
              { value: "pragmatic", label: "务实" },
            ]}
          />
          <SelectField
            label="联网搜索"
            value={codex.web_search ?? ""}
            onChange={(value) => patchCodex({ web_search: value ? value as CodexRuntimeConfig["web_search"] : undefined })}
            options={[
              {
                value: "",
                label: runtimeInheritanceLabel("web_search", inheritedWebSearch),
              },
              { value: "disabled", label: "禁用" },
              { value: "cached", label: "缓存搜索" },
              { value: "live", label: "实时搜索" },
            ]}
          />
        </div>
        </fieldset>
      </section>
      <section className="section-card">
        <div className="section-title-row">
          <div>
            <h2>后台 MCP 能力隔离</h2>
            <p>默认关闭用户 Codex 配置中的 MCP，只保留 Teamwork sub-agent 网关；平台操作优先使用 MR / PR 输入、API、gh / glab 和本地工作区。</p>
          </div>
        </div>
        <fieldset className="config-editor-surface" disabled={!props.editable}>
        <div className="toggle-grid">
          <Toggle
            label="继承全部用户 MCP（高风险）"
            checked={Boolean(props.document.runtime.inherit_user_mcp_servers)}
            onChange={(inherit_user_mcp_servers) => patchRuntime({ inherit_user_mcp_servers })}
          />
          <small>开启后，浏览器、Computer Use、REPL 等用户 MCP 也可能被后台 Agent 调用。</small>
        </div>
        {!props.document.runtime.inherit_user_mcp_servers && (
          <MultiSelect
            label="允许继承的用户 MCP"
            values={props.document.runtime.allowed_user_mcp_servers ?? []}
            options={props.options.user_mcp_servers}
            onChange={(allowed_user_mcp_servers) => patchRuntime({ allowed_user_mcp_servers })}
          />
        )}
        </fieldset>
      </section>
      <section className="section-card">
        <div className="section-title-row">
          <div>
            <h2>高级 Codex 配置</h2>
            <p>
              使用 Codex 原生点号键。值按 JSON 编写；结构化字段、安全策略、MCP 和 Skill 不能在这里覆盖。
            </p>
          </div>
        </div>
        <fieldset className="config-editor-surface" disabled={!props.editable}>
        <JsonEditor
          label="额外配置（JSON）"
          value={codex.extra_config ?? {}}
          help={'示例：{ "features.some_flag": true, "history.max_bytes": 1048576 }'}
          onChange={(extra_config) => patchCodex({
            extra_config: extra_config as CodexRuntimeConfig["extra_config"],
          })}
        />
        </fieldset>
      </section>
    </div>
  );
}

function CodexQuotaWindow(props: {
  label: string;
  value?: { usedPercent?: number; windowDurationMins?: number; resetsAt?: number };
}) {
  if (!props.value) return null;
  const usedPercent = Math.max(0, Math.min(100, Number(props.value.usedPercent ?? 0)));
  const duration = props.value.windowDurationMins
    ? `${props.value.windowDurationMins} 分钟窗口`
    : "额度窗口";
  return (
    <div className="codex-quota-window">
      <div><span>{props.label} · {duration}</span><strong>{usedPercent.toFixed(0)}% 已使用</strong></div>
      <div className="codex-quota-track"><span style={{ width: `${usedPercent}%` }} /></div>
      {props.value.resetsAt && <small>重置时间：{timeText(props.value.resetsAt)}</small>}
    </div>
  );
}

function CodexAccountCard(props: {
  configuredHome?: string;
  homeHasUnsavedChange: boolean;
}) {
  const [account, setAccount] = useState<CodexAccountStatus | null>(null);
  const [login, setLogin] = useState<CodexLoginSession | null>(null);
  const [loading, setLoading] = useState(false);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");

  const refresh = useCallback(async () => {
    if (!props.configuredHome) {
      setAccount(null);
      setError("");
      return;
    }
    setLoading(true);
    setError("");
    try {
      setAccount(await api<CodexAccountStatus>("/api/codex/account"));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "读取 Codex 账户失败");
    } finally {
      setLoading(false);
    }
  }, [props.configuredHome]);

  useEffect(() => {
    setLogin(null);
    void refresh();
  }, [refresh]);

  useEffect(() => {
    if (!login || login.status !== "pending") return undefined;
    let stopped = false;
    let timer = 0;
    const poll = async () => {
      try {
        const next = await api<CodexLoginSession>(`/api/codex/login/${login.session_id}`);
        if (stopped) return;
        setLogin(next);
        if (next.status === "pending") {
          timer = window.setTimeout(() => { void poll(); }, 1000);
        } else if (next.status === "completed") {
          await refresh();
        }
      } catch (reason) {
        if (!stopped) {
          setError(reason instanceof Error ? reason.message : "读取 Codex 登录状态失败");
        }
      }
    };
    timer = window.setTimeout(() => { void poll(); }, 700);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [login?.session_id, login?.status, refresh]);

  async function startLogin() {
    if (props.homeHasUnsavedChange) return;
    setWorking(true);
    setError("");
    const authWindow = window.open("about:blank", "codex-account-login");
    if (authWindow) authWindow.opener = null;
    try {
      const next = await api<CodexLoginSession>("/api/codex/login", { method: "POST" });
      setLogin(next);
      if (authWindow) {
        authWindow.location.replace(next.auth_url);
      } else {
        window.open(next.auth_url, "_blank", "noopener,noreferrer");
      }
    } catch (reason) {
      authWindow?.close();
      setError(reason instanceof Error ? reason.message : "启动 Codex 登录失败");
    } finally {
      setWorking(false);
    }
  }

  async function cancelLogin() {
    if (!login) return;
    setWorking(true);
    setError("");
    try {
      setLogin(await api<CodexLoginSession>(`/api/codex/login/${login.session_id}/cancel`, { method: "POST" }));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "取消 Codex 登录失败");
    } finally {
      setWorking(false);
    }
  }

  const limits = account?.rate_limits?.rateLimitsByLimitId?.length
    ? account.rate_limits.rateLimitsByLimitId
    : account?.rate_limits?.rateLimits
      ? [account.rate_limits.rateLimits]
      : [];
  const accountName = account?.account?.email ?? "已登录的 ChatGPT 账户";

  return (
    <section className="section-card codex-account-card">
      <div className="section-title-row codex-account-head">
        <div>
          <h2>独立 Codex Home 账户</h2>
          <p>登录态只写入已保存的独立目录；页面不会读取或展示认证凭据。</p>
        </div>
        {props.configuredHome && (
          <div className="button-group">
            <button className="button secondary" disabled={loading || working} onClick={() => { void refresh(); }}>刷新</button>
            {login?.status === "pending" ? (
              <>
                <button className="button secondary" onClick={() => window.open(login.auth_url, "_blank", "noopener,noreferrer")}>打开登录页</button>
                <button className="button danger" disabled={working} onClick={() => { void cancelLogin(); }}>取消登录</button>
              </>
            ) : (
              <button className="button primary" disabled={loading || working || props.homeHasUnsavedChange} onClick={() => { void startLogin(); }}>
                {working ? "启动中…" : account?.status === "signed_in" ? "重新登录" : "登录"}
              </button>
            )}
          </div>
        )}
      </div>

      {!props.configuredHome && (
        <div className="codex-account-empty">
          当前未配置独立 Codex Home，后台继续继承环境中的 <code>CODEX_HOME</code> 或 <code>~/.codex</code>；账户登录仍按原方式管理。
        </div>
      )}
      {props.configuredHome && (
        <>
          <div className="agent-workspace-note codex-home-note"><strong>已保存目录</strong><span>{props.configuredHome}</span></div>
          {props.homeHasUnsavedChange && <div className="alert error">Codex Home 有未保存修改。请先保存或取消修改，再管理该目录的登录态。</div>}
          {error && <div className="alert error">{error}</div>}
          {login?.status === "pending" && <div className="alert success">浏览器登录进行中；完成授权后，本页会自动刷新账户信息。</div>}
          {login?.status === "failed" && <div className="alert error">{login.error || "Codex 登录失败"}</div>}
          {login?.status === "cancelled" && <div className="codex-account-empty">本次登录已取消。</div>}
          {loading && <div className="codex-account-empty"><span className="spinner" />正在读取账户与额度…</div>}
          {!loading && account?.status === "signed_out" && <div className="codex-account-empty">该独立 Codex Home 尚未登录。</div>}
          {!loading && account?.status === "signed_in" && (
            <div className="codex-account-content">
              <dl className="codex-account-details">
                <div><dt>账户</dt><dd>{accountName}</dd></div>
                <div><dt>账户类型</dt><dd>{account.account?.type === "chatgpt" ? "ChatGPT" : account.account?.type ?? "—"}</dd></div>
                <div><dt>套餐</dt><dd>{account.account?.planType ?? "未提供"}</dd></div>
                <div><dt>凭据来源</dt><dd>{account.account?.credentialSource ?? "Codex Home"}</dd></div>
              </dl>
              <div className="codex-quota-list">
                <div className="codex-quota-title"><strong>额度</strong><span>{limits.length ? `${limits.length} 个额度窗口` : "当前 CLI 未返回额度信息"}</span></div>
                {limits.map((limit, index) => (
                  <div className="codex-quota-item" key={limit.limitId ?? `${limit.limitName ?? "limit"}-${index}`}>
                    <strong>{limit.limitName ?? limit.limitId ?? `额度 ${index + 1}`}</strong>
                    <CodexQuotaWindow label="主要" value={limit.primary} />
                    <CodexQuotaWindow label="次要" value={limit.secondary} />
                  </div>
                ))}
                {account.rate_limits?.rateLimitResetCredits && (
                  <small className="codex-reset-credits">可用额度重置次数：{account.rate_limits.rateLimitResetCredits.availableCount}</small>
                )}
                {account.rate_limits_error && <small className="codex-account-warning">{account.rate_limits_error}</small>}
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}

// 维护操作只使用已保存的配置，独立于上方配置编辑器和定时计划。
function WorkspaceStorage(props: {
  status: WorkspaceCleanupStatus | null;
  onStarted: (status: WorkspaceCleanupStatus) => void;
}) {
  const [starting, setStarting] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState("");
  const storage = props.status?.storage;
  const last = storage?.last_recovery;
  const usage = storage?.usage;
  const busy = starting || !!props.status?.running;
  if (!storage) return null;

  // 点击后立即进入忙碌状态，任务结束由后台轮询同步，避免重复提交。
  async function start(action: "scan" | "cleanup") {
    setStarting(true);
    setConfirming(false);
    setError("");
    try {
      props.onStarted(await api<WorkspaceCleanupStatus>(`/api/runtime/storage/${action}`, { method: "POST" }));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "存储操作启动失败");
    } finally {
      setStarting(false);
    }
  }

  return <section className="nested-section" aria-label="存储占用">
    <div className="section-title-row">
      <div><h2>存储占用</h2><p>按需统计文件大小。每 10 分钟重试已结束任务的工作区清理，定时清理开启时也检查过期 CI 目录。</p></div>
      <div className="storage-actions">
        <button type="button" className="button secondary" disabled={busy} onClick={() => void start("scan")}>
          {storage.action === "scan" ? "统计中…" : "统计占用"}
        </button>
        <button type="button" className="button secondary" disabled={busy || confirming} onClick={() => setConfirming(true)}>
          {storage.action === "cleanup" || storage.action === "retry" ? "清理中…" : "安全清理"}
        </button>
      </div>
    </div>
    {confirming && <div className="storage-confirm">
      <p>按已保存的配置清理已结束且等待回收的 Agent 工作区和过期 CI 临时目录。未提交文件和未推送提交也会删除。保留活动任务、基础仓库、依赖缓存和历史记录。</p>
      <div className="storage-actions">
        <button type="button" className="button secondary" onClick={() => setConfirming(false)}>取消</button>
        <button type="button" className="button danger" disabled={busy} onClick={() => void start("cleanup")}>确认清理</button>
      </div>
    </div>}
    <div aria-live="polite">
      {(error || storage.error) && <div className="alert error">{error || storage.error}</div>}
      {usage && <dl className="workspace-cleanup-summary">
        <div><dt>Agent 工作区</dt><dd>{gitBytesText(usage.worktrees)}</dd></div>
        <div><dt>CI 临时目录</dt><dd>{gitBytesText(usage.preflight)}</dd></div>
        <div><dt>基础仓库</dt><dd>{gitBytesText(usage.repositories)}</dd></div>
        <div><dt>依赖缓存</dt><dd>{gitBytesText(usage.dependencies)}</dd></div>
        <div><dt>数据库</dt><dd>{gitBytesText(usage.database)}</dd></div>
      </dl>}
      {last && <p className="section-note">{last.finished_text} · 已清理 {last.removed} 个 Agent 工作区和 {last.ci_removed} 个 CI 临时目录 · 跳过 {last.skipped} 个 · 失败 {last.failed} 个</p>}
      {last && last.details.length > 0 && <details className="workspace-cleanup-details"><summary>查看跳过及失败原因</summary>
        {last.details.map((item, index) => <div className="workspace-cleanup-result" key={index}><code>{item.path}</code><span>{item.reason}</span></div>)}
      </details>}
    </div>
  </section>;
}

function WorkspaceCleanupPanel(props: {
  document: ConfigDocument;
  savedDocument: ConfigDocument | null;
  editing: boolean;
  revision: string;
  onChange: (document: ConfigDocument) => void;
}) {
  const [status, setStatus] = useState<WorkspaceCleanupStatus | null>(null);
  const [error, setError] = useState("");
  const schedule = { ...DEFAULT_WORKSPACE_CLEANUP, ...props.document.runtime.workspace_cleanup };
  const retention = props.document.runtime.worktree_retention_days ?? 7;
  const savedRetention = props.savedDocument?.runtime.worktree_retention_days ?? 7;
  const cacheRetention = props.document.runtime.dependency_cache_retention_days ?? 7;
  const savedCacheRetention = props.savedDocument?.runtime.dependency_cache_retention_days ?? 7;
  const savedSchedule = { ...DEFAULT_WORKSPACE_CLEANUP, ...props.savedDocument?.runtime.workspace_cleanup };
  const unsaved = retention !== savedRetention || cacheRetention !== savedCacheRetention || JSON.stringify(schedule) !== JSON.stringify(savedSchedule);

  useEffect(() => {
    let disposed = false;
    const refresh = async () => {
      try {
        const result = await api<WorkspaceCleanupStatus>("/api/runtime/workspace-cleanup");
        if (!disposed) { setStatus(result); setError(""); }
      } catch (reason) {
        if (!disposed) setError(reason instanceof Error ? reason.message : "清理状态加载失败");
      }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), status?.running ? 2000 : 10000);
    return () => { disposed = true; window.clearInterval(timer); };
  }, [props.revision, status?.running]);

  function updateSchedule(change: Partial<WorkspaceCleanupSchedule>) {
    props.onChange({ ...props.document, runtime: { ...props.document.runtime, workspace_cleanup: { ...schedule, ...change } } });
  }

  const last = status?.last_run;
  return (
    <section className="section-card workspace-cleanup-card">
      <div className="section-title-row"><div><h2>工作区与依赖缓存清理</h2><p>任务树结束后统一清理临时工作区，包括未提交文件和未推送提交，运行记录与日志保留。以下计划兜底清理异常残留、旧工作区和闲置依赖缓存，不删除基础仓库、凭据或数据库。正在使用的目录会跳过，已清理的缓存可在后续任务中重新下载。</p></div></div>
      <fieldset className="config-editor-surface" disabled={!props.editing}>
        <Toggle label="定时清理" checked={schedule.enabled} onChange={(enabled) => updateSchedule({ enabled })} />
        <fieldset className="config-editor-surface" disabled={!schedule.enabled}>
          <div className="form-grid three">
            <SelectField label="清理方式" value={schedule.kind} onChange={(kind) => updateSchedule({ kind: kind as WorkspaceCleanupSchedule["kind"] })} options={[
              { value: "interval", label: "固定间隔" }, { value: "hourly", label: "每小时" },
              { value: "daily", label: "每天" }, { value: "weekly", label: "每周" },
            ]} />
            {schedule.kind === "interval" && <>
              <Field label="每隔" type="number" min={1} value={schedule.interval_value} onChange={(value) => updateSchedule({ interval_value: Number(value) })} />
              <SelectField label="间隔单位" value={schedule.interval_unit} onChange={(interval_unit) => updateSchedule({ interval_unit: interval_unit as "hours" | "days" })} options={[{ value: "hours", label: "小时" }, { value: "days", label: "天" }]} />
            </>}
            {schedule.kind === "hourly" && <Field label="每小时第几分" type="number" min={0} max={59} value={schedule.minute} onChange={(value) => updateSchedule({ minute: Number(value) })} />}
            {schedule.kind === "weekly" && <SelectField label="星期" value={String(schedule.weekday)} onChange={(value) => updateSchedule({ weekday: Number(value) })} options={[..."一二三四五六日"].map((day, index) => ({ value: String(index), label: `周${day}` }))} />}
            {(schedule.kind === "daily" || schedule.kind === "weekly") && <Field label="清理时间" type="time" value={`${String(schedule.hour).padStart(2, "0")}:${String(schedule.minute).padStart(2, "0")}`} onChange={(value) => {
              if (!/^\d{2}:\d{2}$/.test(value)) return;
              const [hour, minute] = value.split(":").map(Number);
              updateSchedule({ hour, minute });
            }} />}
          </div>
        </fieldset>
        <Field label="工作区保留期（天）" type="number" min={1} value={retention} onChange={(value) => props.onChange({ ...props.document, runtime: { ...props.document.runtime, worktree_retention_days: Number(value) } })} help="仅用于异常残留及旧工作区，默认 7 天，从运行结束或保留时间起算。正常任务树结束即清理，不等待此保留期。" />
        <Field label="依赖缓存闲置保留期（天）" type="number" min={1} value={cacheRetention} onChange={(value) => props.onChange({ ...props.document, runtime: { ...props.document.runtime, dependency_cache_retention_days: Number(value) } })} help="独立于工作区保留期，默认 7 天，从任务最后使用结束起算，包含缓存中的依赖快照。无使用记录的旧缓存首次检查仅登记并给予完整保留期；清理后可重新下载或预热。" />
      </fieldset>
      <p className="section-note">{workspaceCleanupSummary(schedule)} · 工作区保留 {retention} 天 · 缓存闲置保留 {cacheRetention} 天。启动不立即清理，停机期间错过的计划不补跑。</p>
      {props.editing && retention < savedRetention && <div className="alert error">保留期已缩短，保存后下次清理可能删除更多已有工作区，请确认需要保留的成果已保存。</div>}
      {props.editing && cacheRetention < savedCacheRetention && <div className="alert error">缓存闲置保留期已缩短，下次清理可能删除更多旧缓存；后续任务可能需要重新下载依赖或预热。</div>}
      {unsaved && <p className="section-note">配置尚未保存；下方时间与结果对应已保存计划。</p>}
      {error && <div className="alert error">{error}</div>}
      {status?.scheduler_error && <div className="alert error">{status.scheduler_error}</div>}
      <dl className="workspace-cleanup-summary">
        <div><dt>下次检查</dt><dd>{status ? status.next_run_text ?? "定时清理已停用" : "加载中…"}</dd></div>
        <div><dt>最近检查</dt><dd>{last?.started_text ?? "尚未执行"}</dd></div>
        <div><dt>执行结果</dt><dd>{last ? cleanupResultLabel(last.status) : "—"}</dd></div>
        <div><dt>已清理</dt><dd>{last ? `${last.removed} 个工作区` : "—"}</dd></div>
        <div><dt>已清理依赖缓存</dt><dd>{last ? `${last.dependency_cache?.removed ?? 0} 个缓存` : "—"}</dd></div>
        <div><dt>释放空间（估算）</dt><dd>{last ? gitBytesText(cleanupReleasedBytes(last)) : "—"}</dd></div>
      </dl>
      {last && <details className="workspace-cleanup-details"><summary>清理详情 · 跳过 {last.skipped} 个 · 失败 {last.failed} 个</summary>
        {last.reason && <p>{last.reason}</p>}
        {last.details.map((item, index) => <div className="workspace-cleanup-result" key={`${item.path}:${index}`}><strong>{cleanupResultLabel(item.status)}</strong><code>{item.path}</code><span>{item.reason}</span></div>)}
        {last.scanned > last.details.length && <p>仅显示前 {last.details.length} 条；有关联运行的清理结果也保存在运行日志中。</p>}
        {!last.details.length && !last.reason && <p>本次没有待检查的保留工作区。</p>}
      </details>}
      {last?.dependency_cache && <details className="workspace-cleanup-details"><summary>依赖缓存详情 · 跳过 {last.dependency_cache.skipped} 个 · 失败 {last.dependency_cache.failed} 个</summary>
        {last.dependency_cache.details.map((item, index) => <div className="workspace-cleanup-result" key={`${item.path}:${index}`}><strong>{cleanupResultLabel(item.status)}</strong><code>{item.path}</code><span>{item.reason}</span></div>)}
        {last.dependency_cache.scanned > last.dependency_cache.details.length && <p>仅显示前 {last.dependency_cache.details.length} 条缓存结果。</p>}
        {!last.dependency_cache.details.length && <p>本次没有待检查的依赖缓存。</p>}
      </details>}
      <WorkspaceStorage status={status} onStarted={setStatus} />
    </section>
  );
}

function ConfigHistory() {
  const [versions, setVersions] = useState<Array<{
    revision: string;
    source: string;
    created_at: number;
  }>>([]);
  const [content, setContent] = useState("");

  useEffect(() => {
    void api<typeof versions>("/api/config/versions?limit=20")
      .then(setVersions)
      .catch(() => undefined);
  }, []);

  return (
    <section className="section-card">
      <div className="section-title-row">
        <div><h2>配置历史</h2><p>只记录通过校验且已经脱敏的版本快照。</p></div>
      </div>
      <div className="history-layout">
        <div className="history-list">
          {versions.map((version) => (
            <button
              key={version.revision}
              onClick={() => {
                void api<{ content: string }>(`/api/config/versions/${version.revision}`)
                  .then((result) => setContent(result.content));
              }}
            >
              <code>{shortRevision(version.revision)}</code>
              <span>{version.source === "ui-quick-setup" ? "一键配置" : version.source === "ui" ? "UI 保存" : version.source === "file" ? "文件热加载" : "服务启动"}</span>
              <small>{timeText(version.created_at)}</small>
            </button>
          ))}
          {versions.length === 0 && <div className="empty">暂无配置历史</div>}
        </div>
        <pre className="detail-pre history-content">{content || "选择左侧版本查看脱敏后的 YAML"}</pre>
      </div>
    </section>
  );
}

function RepositoryConnectionsEditor(props: {
  document: ConfigDocument;
  revision: string;
  onSaved: (document: ConfigDocument, revision: string) => void;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
  onEditingChange?: (editing: boolean) => void;
}) {
  const [editingName, setEditingName] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [draftName, setDraftName] = useState("");
  const [draftProvider, setDraftProvider] = useState<Record<string, unknown> | null>(null);
  const [saving, setSaving] = useState(false);
  const providerNames = Object.keys(props.document.providers);
  const repositoryCount = props.document.repositories.length;
  useUpdateGuard(editingName !== null, saving);
  useEffect(() => { props.onEditingChange?.(editingName !== null); }, [editingName, props.onEditingChange]);

  function providerDefaults(kind: "github" | "gitlab") {
    return kind === "gitlab"
      ? { base_url: "https://gitlab.com/api/v4", token_env: "GITLAB_TOKEN" }
      : { base_url: "https://api.github.com", token_env: "GITHUB_TOKEN" };
  }

  function addProvider() {
    if (editingName !== null) return;
    let index = providerNames.length + 1;
    let name = `provider-${index}`;
    while (props.document.providers[name]) name = `provider-${++index}`;
    setCreating(true);
    setEditingName(name);
    setDraftName(name);
    setDraftProvider({ kind: "github", ...providerDefaults("github") });
  }

  function beginEdit(name: string) {
    if (editingName !== null) return;
    setCreating(false);
    setEditingName(name);
    setDraftName(name);
    setDraftProvider(structuredClone(props.document.providers[name]));
  }

  function clearDraft() {
    props.onError("");
    setEditingName(null);
    setCreating(false);
    setDraftName("");
    setDraftProvider(null);
  }

  function updateDraft(patch: Record<string, unknown>) {
    setDraftProvider((current) => ({ ...(current ?? {}), ...patch }));
  }

  async function saveProvider() {
    if (!editingName || !draftName.trim() || !draftProvider) return;
    setSaving(true);
    props.onError("");
    try {
      const endpoint = creating
        ? "/api/config/providers"
        : `/api/config/providers/${encodeURIComponent(editingName)}`;
      const result = await api<{ revision: string; document: ConfigDocument }>(endpoint, {
        method: creating ? "POST" : "PUT",
        body: JSON.stringify({
          revision: props.revision,
          name: draftName.trim(),
          provider: draftProvider,
        }),
      });
      props.onSaved(normalizeDocument(result.document), result.revision);
      props.onNotice(
        creating
          ? `平台连接 ${draftName.trim()} 已创建并热加载`
          : `平台连接 ${draftName.trim()} 已保存并热加载`,
      );
      clearDraft();
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "保存平台连接失败");
    } finally {
      setSaving(false);
    }
  }

  async function deleteProvider(name: string) {
    if (saving) return;
    setSaving(true);
    props.onError("");
    try {
      const result = await api<{ revision: string; document: ConfigDocument }>(
        `/api/config/providers/${encodeURIComponent(name)}`,
        {
          method: "DELETE",
          body: JSON.stringify({ revision: props.revision }),
        },
      );
      props.onSaved(normalizeDocument(result.document), result.revision);
      props.onNotice(`平台连接 ${name} 已删除并热加载`);
      clearDraft();
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "删除平台连接失败");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="page-stack">
      <section className="setup-flow" aria-label="仓库配置步骤">
        <div className={`setup-step ${providerNames.length > 0 ? "complete" : "current"}`}>
          <span>1</span>
          <div><strong>连接 GitHub / GitLab</strong><small>配置平台 API 和 Token 环境变量名</small></div>
        </div>
        <div className={`setup-step ${repositoryCount > 0 ? "complete" : providerNames.length > 0 ? "current" : ""}`}>
          <span>2</span>
          <div><strong>添加仓库</strong><small>关联远端项目与本地工作目录</small></div>
        </div>
        <div className={`setup-step ${props.document.repositories.some((repository) => repository.enabled) ? "complete" : repositoryCount > 0 ? "current" : ""}`}>
          <span>3</span>
          <div><strong>启用扫描</strong><small>保存配置后后台开始定时扫描</small></div>
        </div>
      </section>
      <section className="section-card">
        <div className="section-title-row">
          <div>
            <h2>GitHub / GitLab 连接</h2>
            <p>后台使用这里的平台 API 和 Token 扫描远端 MR / PR；平台连接本身不会立即克隆代码，Agent 首次运行时才按仓库配置自动准备本地工作目录。</p>
          </div>
          <button className="button secondary" disabled={editingName !== null} onClick={addProvider}>+ 添加平台连接</button>
        </div>
        <div className="card-list compact">
          {providerNames.length === 0 && (
            <div className="empty-config-state">
              <strong>还没有 GitHub / GitLab 连接</strong>
              <p>先点击“添加平台连接”，再配置平台 API 地址，以及宿主机中保存访问 Token 的环境变量名。</p>
            </div>
          )}
          {[...providerNames, ...(creating && editingName ? [editingName] : [])].map((name) => {
            const isEditing = editingName === name;
            const provider = isEditing && draftProvider
              ? draftProvider
              : props.document.providers[name];
            const tokenEnvironment = String(provider.token_env ?? "").trim();
            const hasGlobalToken = Boolean(tokenEnvironment)
              && Object.hasOwn(props.document.environment.global, tokenEnvironment);
            const tokenHelp = !tokenEnvironment
              ? "填写 Provider Token 的变量名"
              : hasGlobalToken
                ? "默认已由“全局环境”配置；仓库可用同名变量覆盖，并默认传给 Agent、工具命令和仓库 CI"
                : `仓库可配置同名变量；否则从启动服务的宿主机环境 ${tokenEnvironment} 读取`;
            const referencedRepositories = props.document.repositories.filter((repository) => repository.provider === name).length;
            return (
              <article className={`sub-card provider-card ${isEditing ? "editing" : ""}`} key={name}>
                <div className="sub-card-head provider-card-head">
                  <div>
                    <span className="eyebrow">{creating && isEditing ? "NEW PROVIDER" : "PROVIDER CONNECTION"}</span>
                    <h3>{creating && isEditing ? "新建平台连接" : name}</h3>
                  </div>
                  <div className="button-group">
                    {isEditing ? (
                      <>
                        {!creating && (
                          <button
                            type="button"
                            className="button danger compact"
                            disabled={saving || referencedRepositories > 0}
                            title={referencedRepositories > 0 ? `有 ${referencedRepositories} 个仓库正在使用此连接` : "删除连接"}
                            onClick={() => { void deleteProvider(name); }}
                          >删除连接</button>
                        )}
                        <button type="button" className="button secondary compact" disabled={saving} onClick={clearDraft}>取消</button>
                        <button
                          type="button"
                          className="button primary compact"
                          disabled={saving || !draftName.trim()}
                          onClick={() => { void saveProvider(); }}
                        >{saving ? "保存中…" : "保存连接"}</button>
                      </>
                    ) : (
                      <button
                        type="button"
                        className="button secondary compact"
                        disabled={editingName !== null}
                        onClick={() => beginEdit(name)}
                      >编辑</button>
                    )}
                  </div>
                </div>
                <fieldset className="config-editor-surface provider-editor-surface" disabled={!isEditing || saving}>
                  <div className="provider-row">
                    <Field label="连接名称" value={isEditing ? draftName : name} onChange={setDraftName} />
                    <SelectField
                      label="代码平台"
                      value={String(provider.kind)}
                      onChange={(value) => {
                        const kind = value as "github" | "gitlab";
                        updateDraft({ kind, ...providerDefaults(kind) });
                      }}
                      options={[
                        { value: "github", label: "GitHub" },
                        { value: "gitlab", label: "GitLab" },
                      ]}
                    />
                    <Field label="平台 API 地址" value={String(provider.base_url ?? "")} onChange={(value) => updateDraft({ base_url: value })} help="自建 GitHub Enterprise / GitLab 时改为实际 API 地址" />
                    <Field label="Provider Token 变量名" value={String(provider.token_env ?? "")} onChange={(value) => updateDraft({ token_env: value })} help={tokenHelp} />
                  </div>
                </fieldset>
              </article>
            );
          })}
        </div>
      </section>
    </div>
  );
}

function bytesText(value?: number | null): string {
  if (value === undefined || value === null) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let amount = value;
  let unit = 0;
  while (amount >= 1024 && unit < units.length - 1) {
    amount /= 1024;
    unit += 1;
  }
  return `${amount.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
}

function gitCommandStatusText(state: RepositoryGitDetail["commands"][number]["state"]): string {
  return {
    waiting: "等待中",
    started: "执行中",
    progress: "执行中",
    completed: "已完成",
    failed: "失败",
    timed_out: "超时",
    cancelled: "已取消",
  }[state];
}

function RepositoryGitDetailDrawer(props: {
  repositoryId: string | null;
  detail: RepositoryGitDetail | null;
  loading: boolean;
  error: string;
  onClose: () => void;
  onOpenRun: (runId: string) => void;
}) {
  const drawer = useDrawerPosition(`git:${props.repositoryId}`, !!props.detail);
  if (!props.repositoryId) return null;
  return (
    <div className="run-drawer-layer">
      <button className="run-drawer-backdrop" aria-label="关闭 Git 操作详情" onClick={props.onClose} />
      <aside {...drawer.attributes} className="run-drawer git-detail-drawer" role="dialog" aria-modal="true" aria-label="Git 操作详情">
        <header className="run-drawer-head">
          <div>
            <span className="eyebrow">REPOSITORY GIT</span>
            <h2>{props.repositoryId}</h2>
            <p>{props.detail?.source === "agent" ? "Agent 工作区准备" : props.detail?.source === "manual" ? "仓库页操作" : "Git 操作详情"}</p>
          </div>
          <div className="run-drawer-actions">
            {props.detail?.run_id && (
              <button className="button secondary" onClick={() => props.onOpenRun(props.detail?.run_id ?? "")}>查看 Agent 运行</button>
            )}
            <button className="run-drawer-close" aria-label="关闭" onClick={props.onClose}>×</button>
          </div>
        </header>
        <div className="run-drawer-body git-detail-body">
          {props.error && <div className="alert error">{props.error}</div>}
          {props.loading && !props.detail && <div className="empty tall"><span className="spinner" />正在读取 Git 操作…</div>}
          {props.detail && (
            <>
              <div className="git-detail-summary">
                <div><span>当前阶段</span><strong>{props.detail.phase}</strong></div>
                <div><span>开始时间</span><strong>{timeText(props.detail.started_at)}</strong></div>
                <div><span>总耗时</span><strong>{props.detail.started_at ? durationText(props.detail.started_at, props.detail.finished_at) : "—"}</strong></div>
              </div>
              <div className="git-command-list">
                {props.detail.commands.map((command, index) => (
                  <article className="git-command-card" key={command.command_id}>
                    <div className="git-command-index">{index + 1}</div>
                    <div className="git-command-content">
                      <header>
                        <strong>{command.operation}</strong>
                        <span className={`git-command-status status-${command.state}`}>{gitCommandStatusText(command.state)}</span>
                      </header>
                      {command.command && <pre>{command.command}</pre>}
                      {command.timeout_kind === "idle" && (
                        <div className="git-live-progress">
                          <div className="git-live-progress-heading">
                            <strong>{command.progress?.label ?? "等待 Git 报告可量化进度"}</strong>
                            {command.progress?.percent != null && <span>当前阶段 {command.progress.percent}%</span>}
                          </div>
                          {command.progress?.percent != null && <progress aria-label={`${command.progress.label}进度`} max={100} value={command.progress.percent} />}
                          {command.progress && <div className="git-live-metrics">
                            <span>对象 / 文件：{command.progress.current}{command.progress.total != null ? ` / ${command.progress.total}` : ""}</span>
                            {command.progress.received_bytes != null && <span>已传输：{gitBytesText(command.progress.received_bytes)}</span>}
                            {command.progress.bytes_per_second != null && <span>最近报告速度：{gitBytesText(command.progress.bytes_per_second)}/s</span>}
                          </div>}
                          <div className="git-live-metrics">
                            <span>无有效进展：{command.idle_seconds ?? 0} 秒</span>
                            <span>最近有效进展：{command.last_progress_at ? timeText(command.last_progress_at) : "尚未收到"}</span>
                          </div>
                          {["started", "progress"].includes(command.state) && (command.idle_seconds ?? 0) >= 60 && <p className="git-idle-warning">已有 {command.idle_seconds} 秒未收到有效进展，可能停滞；连续达到 {command.timeout_seconds} 秒才会超时。</p>}
                        </div>
                      )}
                      <dl>
                        <div><dt>总耗时</dt><dd>{command.elapsed_seconds} 秒</dd></div>
                        <div><dt>{command.timeout_kind === "idle" ? "无进展超时" : command.command_id === "repository-lock" ? "等待超时" : "总超时（旧记录）"}</dt><dd>{command.timeout_seconds} 秒</dd></div>
                        <div><dt>退出码</dt><dd>{command.exit_code ?? "—"}</dd></div>
                        <div><dt>完成时间</dt><dd>{timeText(command.finished_at)}</dd></div>
                      </dl>
                      {command.error && <p>{command.error}</p>}
                    </div>
                  </article>
                ))}
                {props.detail.commands.length === 0 && <div className="empty tall">还没有 Git 命令记录。</div>}
              </div>
              <p className="git-detail-safety">仅展示解析后的阶段进度，不代表整个仓库的完成比例。持续有效进展不会因总耗时超时；命令与错误已脱敏，不展示原始输出或 Token。</p>
            </>
          )}
        </div>
      </aside>
    </div>
  );
}

function RepositoryWorkspaceManager(props: {
  configuredRepositories: Repository[];
  draftRepositories: Repository[];
  repositoryIds?: string[];
  showHeader?: boolean;
  onOpenRun: (runId: string) => void;
}) {
  const [items, setItems] = useState<RepositoryWorkspaceStatus[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [workingId, setWorkingId] = useState("");
  const [detailRepositoryId, setDetailRepositoryId] = usePageLocation<string | null>("repositoryGit", null);
  const [gitDetail, setGitDetail] = useState<RepositoryGitDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");

  useBodyScrollLock(detailRepositoryId !== null);

  const refresh = useCallback(async () => {
    try {
      setItems(await api<RepositoryWorkspaceStatus[]>("/api/repositories/workspaces"));
      setError("");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "读取基础仓库状态失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => { void refresh(); }, 2000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  useEffect(() => {
    if (!detailRepositoryId) return;
    let cancelled = false;
    const load = async () => {
      try {
        const next = await api<RepositoryGitDetail>(
          `/api/repositories/${encodeURIComponent(detailRepositoryId)}/workspace/details`,
        );
        if (!cancelled) {
          setGitDetail(next);
          setDetailError("");
        }
      } catch (reason) {
        if (!cancelled) setDetailError(reason instanceof Error ? reason.message : "读取 Git 操作详情失败");
      } finally {
        if (!cancelled) setDetailLoading(false);
      }
    };
    setDetailLoading(true);
    void load();
    const timer = window.setInterval(() => { void load(); }, 1000);
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setDetailRepositoryId(null);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [detailRepositoryId]);

  function openDetail(repositoryId: string) {
    setGitDetail(null);
    setDetailError("");
    setDetailRepositoryId(repositoryId);
  }

  function closeDetail() {
    setDetailRepositoryId(null);
    setGitDetail(null);
    setDetailError("");
  }

  function targetChanged(repository: Repository): boolean {
    const draft = props.draftRepositories.find((item) => item.id === repository.id);
    if (!draft) return true;
    return draft.provider !== repository.provider
      || draft.project !== repository.project
      || String(draft.clone_url ?? "") !== String(repository.clone_url ?? "")
      || draft.workspace !== repository.workspace
      || (draft.enabled !== false) !== (repository.enabled !== false);
  }

  async function start(repositoryId: string) {
    setWorkingId(repositoryId);
    setError("");
    try {
      const next = await api<RepositoryWorkspaceStatus>(
        `/api/repositories/${encodeURIComponent(repositoryId)}/workspace/initialize`,
        { method: "POST" },
      );
      setItems((current) => current.map((item) => item.repository_id === repositoryId ? next : item));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "启动基础仓库操作失败");
    } finally {
      setWorkingId("");
    }
  }

  async function cancel(repositoryId: string) {
    setWorkingId(repositoryId);
    setError("");
    try {
      const next = await api<RepositoryWorkspaceStatus>(
        `/api/repositories/${encodeURIComponent(repositoryId)}/workspace/cancel`,
        { method: "POST" },
      );
      setItems((current) => current.map((item) => item.repository_id === repositoryId ? next : item));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "取消基础仓库操作失败");
    } finally {
      setWorkingId("");
    }
  }

  const repositoryIds = props.repositoryIds ? new Set(props.repositoryIds) : null;
  const configured = props.configuredRepositories.filter((repository) => (
    repository.enabled !== false
    && (!repositoryIds || repositoryIds.has(repository.id))
  ));
  const byId = new Map(items.map((item) => [item.repository_id, item]));
  const statusLabels: Record<RepositoryWorkspaceStatus["status"], string> = {
    uninitialized: "未初始化",
    invalid: "目录无效",
    ready: "已就绪",
    waiting: "等待仓库锁",
    initializing: "初始化中",
    updating: "更新中",
    failed: "失败",
    cancelled: "已取消",
  };

  return (
    <>
    <section className="section-card repository-workspace-manager">
      {props.showHeader !== false && (
        <div className="section-title-row">
          <div>
            <h2>基础仓库状态</h2>
            <p>初始化一次后，Agent 只增量 fetch；可写 Agent 创建独立 clone，只读 Agent 创建 linked worktree。</p>
          </div>
          <button className="button secondary" disabled={loading} onClick={() => { void refresh(); }}>刷新</button>
        </div>
      )}
      {error && <div className="alert error">{error}</div>}
      {loading && <div className="repository-workspace-empty"><span className="spinner" />正在检查基础仓库…</div>}
      {!loading && configured.length === 0 && <div className="repository-workspace-empty">当前没有已保存并启用的仓库。</div>}
      {!loading && configured.length > 0 && (
        <div className="repository-workspace-list">
          {configured.map((repository) => {
            const item = byId.get(repository.id);
            const changed = targetChanged(repository);
            const active = item ? ["waiting", "initializing", "updating"].includes(item.status) : false;
            const busy = workingId === repository.id;
            return (
              <article className="repository-workspace-row" key={repository.id}>
                <button
                  type="button"
                  className="repository-workspace-main repository-workspace-detail-trigger"
                  disabled={!item?.detail_available}
                  title={item?.detail_available ? "查看 Git 操作详情" : "还没有 Git 操作详情"}
                  onClick={() => openDetail(repository.id)}
                >
                  <div className="repository-workspace-title">
                    <strong>{repositoryLabel(repository)}</strong>
                    {item && <span className={`repository-workspace-status status-${item.status}`}>{statusLabels[item.status]}</span>}
                    {item?.detail_source === "agent" && <span className="repository-workspace-source">Agent</span>}
                  </div>
                  <code>{item?.workspace ?? repository.workspace}</code>
                  <small>{item?.phase ?? "正在读取状态"}{item && active ? ` · ${item.elapsed_seconds} 秒` : ""}</small>
                  {changed && <small className="repository-workspace-warning">仓库目标有未保存修改，请先保存或取消编辑。</small>}
                  {item?.error && <small className="repository-workspace-error">{item.error}</small>}
                </button>
                <dl className="repository-workspace-metrics">
                  <div><dt>磁盘占用</dt><dd>{bytesText(item?.size_bytes)}</dd></div>
                  <div><dt>最近完成</dt><dd>{timeText(item?.finished_at)}</dd></div>
                </dl>
                <div className="repository-workspace-actions">
                  {active && item?.detail_source === "agent" && item.detail_run_id ? (
                    <button className="button secondary" onClick={() => props.onOpenRun(item.detail_run_id ?? "")}>查看 Agent 运行</button>
                  ) : active ? (
                    <button className="button danger" disabled={busy || item?.cancel_requested} onClick={() => { void cancel(repository.id); }}>
                      {item?.cancel_requested ? "取消中…" : "取消操作"}
                    </button>
                  ) : (
                    <button className="button primary" disabled={busy || changed || !item} onClick={() => { void start(repository.id); }}>
                      {busy ? "启动中…" : item?.ready ? "立即更新" : item?.status === "failed" || item?.status === "cancelled" ? "重新初始化" : "初始化仓库"}
                    </button>
                  )}
                </div>
              </article>
            );
          })}
        </div>
      )}
    </section>
    <RepositoryGitDetailDrawer
      repositoryId={detailRepositoryId}
      detail={gitDetail}
      loading={detailLoading}
      error={detailError}
      onClose={closeDetail}
      onOpenRun={(runId) => {
        closeDetail();
        props.onOpenRun(runId);
      }}
    />
    </>
  );
}

function repositoryWorkspaceStatusLabel(status: RepositoryWorkspaceStatus["status"]): string {
  return {
    uninitialized: "未初始化",
    invalid: "目录无效",
    ready: "已就绪",
    waiting: "等待仓库锁",
    initializing: "初始化中",
    updating: "更新中",
    failed: "失败",
    cancelled: "已取消",
  }[status];
}

// 仓库公共变量和指定 Agent 的覆盖项共用编辑器，模板识别结果不进入保存草稿。
function RepositoryEnvironmentEditor(props: RepositoryEnvironmentProps) {
  const { document, repository } = props;
  const [catalog, setCatalog] = useState<AgentPromptCatalog>({ names: {}, errors: {}, reserved: [] });
  const [failed, setFailed] = useState(false);
  const [adding, setAdding] = useState(false);
  const overrides = repository.agent_environment ?? {};
  const available = Object.keys(document.agents).filter((name) => !Object.hasOwn(overrides, name));
  const protectedNames = providerCredentialNames(document);
  const token = document.providers[repository.provider]?.token_env;
  const candidates = repositoryVariableNames(document, repository, catalog)
    .filter(name => name !== props.managedCredential?.name);
  const promptErrors = Object.keys(catalog.errors).filter(name => Object.hasOwn(document.agents, name));
  const globals = document.environment.global;
  const secretNames = new Set<string>();
  // 手选覆盖 Secret 时继承保护标记，绝不将其他层的值带入新行。
  for (const map of [globals, repository.environment, ...Object.values(document.agents).map(agent => agent.environment), ...Object.values(overrides)]) {
    for (const [name, entry] of Object.entries(map ?? {})) {
      if (typeof entry === "object" && entry?.secret) secretNames.add(name);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void api<AgentPromptCatalog>("/api/prompts/agent-variables", { signal: controller.signal })
      .then((result) => {
        if (controller.signal.aborted) return;
        // 服务端尚未更新或目录响应不完整时，保留手工编辑和已有配置。
        if (result?.names && result.errors && Array.isArray(result.reserved)) setCatalog(result);
        else setFailed(true);
      })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, []);

  function setAgent(name: string, variables?: EnvironmentMap) {
    const next = { ...overrides };
    if (variables) next[name] = variables;
    else delete next[name];
    // 刚添加又移除最后一个分组时恢复原始缺省状态。
    props.onChange({ agent_environment: Object.keys(next).length || props.saved ? next : undefined });
  }

  return <div className="repository-environment">
    <EnvironmentEditor compact title="仓库公共环境变量"
      description={`同名变量覆盖 Agent 自身和全局配置，可输入变量名或从列表选择。${token ? `扫描和平台操作优先使用本仓库的 ${token}。` : ""}`}
      value={repository.environment ?? {}} protectedNames={protectedNames}
      candidates={candidates} secretNames={secretNames} managedCredential={props.managedCredential}
      onChange={(environment) => props.onChange({ environment })} />
    {(failed || promptErrors.length > 0) && <p role="status" className="section-note error-text">
      {failed ? "暂时无法获取 Prompt 变量" : `以下 Agent 的 Prompt 解析失败：${promptErrors.join("、")}`}，仍可手动输入变量名。
    </p>}
    <section className="nested-section repository-agent-environments">
      <div className="section-title-row">
        <div>
          <h2>Agent 独立环境变量</h2>
          <p>仅覆盖此 Agent 在本仓库的同名变量。子 Agent 使用自己的配置，仓库扫描和公共 CI 不受影响。</p>
        </div>
        {!adding && <button type="button" className="button secondary" disabled={!available.length}
          onClick={() => setAdding(true)}>+ 添加 Agent</button>}
      </div>
      {adding && <AgentPicker label="选择独立环境变量的 Agent" names={available} onCancel={() => setAdding(false)} onSelect={name => {
        // 保留空分组，供用户填写此 Agent 的 Prompt 变量。
        setAgent(name, {});
        setAdding(false);
      }} />}
      {!adding && !Object.keys(overrides).length && <div className="choice-empty">暂无独立配置，所有 Agent 沿用已有环境变量。</div>}
      {Object.entries(overrides).map(([name, values]) => {
        const inherited = { ...globals, ...document.agents[name]?.environment, ...repository.environment };
        const names = catalog.names[name] ?? [];
        const choices = Object.keys(inherited).filter(key =>
          !Object.hasOwn(values, key) && !names.includes(key) && !catalog.reserved.includes(key));
        return <div className="repository-agent-environment" key={name}>
          <EnvironmentEditor compact title={name} value={values} protectedNames={protectedNames}
            description="自动列出 Prompt 变量，提示行留空时沿用原配置。删除已保存的变量可恢复继承。"
            prompt={{ names, globals: inherited, saved: props.saved?.[name], error: catalog.errors[name] }}
            candidates={choices} secretNames={secretNames}
            onChange={(environment) => setAgent(name, environment)}
            onRemoveGroup={() => setAgent(name)} />
        </div>;
      })}
    </section>
  </div>;
}

// 输入时保留回车产生的空行，命令数组只接收非空参数，离开输入框后显示实际参数。
function PreflightArguments(props: { command: string[]; onChange: (command: string[]) => void }) {
  const [draft, setDraft] = useState<string>();
  return (
    <label className="field repository-preflight-args">
      <span>参数（每行一个）</span>
      <textarea
        className="mono"
        rows={Math.min(8, Math.max(3, props.command.length))}
        value={draft ?? props.command.slice(1).join("\n")}
        placeholder={"ci/preflight.sh\n--verbose"}
        onChange={event => {
          const text = event.target.value;
          setDraft(text);
          props.onChange([props.command[0] ?? "", ...text.split("\n").filter(Boolean)]);
        }}
        onBlur={() => setDraft(undefined)}
      />
      <small>每一行作为一个独立参数。例如执行程序填 bash，第一行填 ci/preflight.sh。</small>
    </label>
  );
}

// 编辑中保留换行和光标，只将有内容的路径写入草稿。
function SnapshotFiles(props: { help?: string; label: string; placeholder: string; value: string[]; onChange: (paths: string[]) => void }) {
  const [draft, setDraft] = useState<string>();
  return <label className="field">
    <span>{props.label}</span>
    <textarea rows={2} className="mono" value={draft ?? props.value.join("\n")} placeholder={props.placeholder}
      onChange={event => {
        const text = event.target.value;
        setDraft(text);
        props.onChange(text.split("\n").map(path => path.trim()).filter(Boolean));
      }}
      onBlur={() => setDraft(undefined)} />
    <small>{props.help ?? "每行一个仓库内相对路径"}</small>
  </label>;
}

// 每个检查只需声明它必须等待谁。清空前置条件后仍须等准备阶段完成。
function CheckDependencies(props: {
  steps: RepositoryPreflightStep[]; index: number; onChange: (names: string[] | undefined) => void;
}) {
  const { steps, index, onChange } = props;
  const selected = stepDependencies(steps, index);
  const implicit = steps[index].depends_on == null;
  // 显式依赖不受列表顺序限制，取消后仍可重新勾选排在后面的检查。
  const choices = steps.filter((_, i) => i !== index);
  return <div className="ci-dependencies">
    <div className="ci-dependency-heading">
      <strong>前置步骤</strong>
      <span>{!selected.length ? "准备完成即可运行" : implicit ? "等待前面全部通过" : `等待选中的 ${selected.length} 项通过`}</span>
      {index > 0 && <div className="button-group">
        <button type="button" className="link-button" disabled={implicit}
          onClick={() => onChange(undefined)}>等待前面全部</button>
        <button type="button" className="link-button" disabled={!selected.length}
          onClick={() => onChange([])}>准备完成即可运行</button>
      </div>}
    </div>
    {choices.length > 0 && <div className="ci-dependency-choices">
      {choices.map((step, i) => <label key={i}>
        <input type="checkbox" checked={selected.includes(step.name)}
          onChange={event => onChange(event.target.checked
            ? [...selected, step.name] : selected.filter(name => name !== step.name))} />
        {step.name}
      </label>)}
    </div>}
  </div>;
}

// 两类步骤共用参数编辑器，各自排序，避免把检查误移到可跳过的准备阶段。
function PreflightSteps(props: {
  preparing?: boolean; parallel?: boolean; limit?: number; steps: RepositoryPreflightStep[]; onChange: (steps: RepositoryPreflightStep[]) => void;
}) {
  function updatePreflightStep(index: number, patch: Partial<RepositoryPreflightStep>) {
    const steps = [...props.steps];
    steps[index] = { ...steps[index], ...patch };
    props.onChange(steps);
  }

  // 可被其他步骤引用的名称不能在删除后悄悄变成无依赖。
  const referenced = new Set(props.steps.flatMap(step => step.depends_on ?? []));
  const analysis = props.parallel ? inspectDependencies(props.steps) : undefined;

  function movePreflightStep(index: number, offset: number) {
    const target = index + offset;
    if (target < 0 || target >= props.steps.length) return;
    const steps = [...props.steps];
    [steps[index], steps[target]] = [steps[target], steps[index]];
    props.onChange(steps);
  }

  return <>
    <div className="repository-preflight-steps-head">
      <div>
        <strong>{props.preparing ? "依赖准备步骤" : "CI 命令步骤"}</strong>
        <p>{props.preparing ? "只放可重复的依赖安装命令。快照命中时跳过本组步骤。" : props.parallel ? "勾选必须先通过的检查。没有前置依赖的步骤会在有空闲名额时同时启动。" : "按顺序执行全部检查。复杂流程可调用仓库内脚本。"}</p>
      </div>
      <button
        type="button"
        className="button secondary compact"
        onClick={() => {
          const prefix = props.preparing ? "prepare" : "step";
          let id = props.steps.length + 1;
          while (props.steps.some(step => step.name === `${prefix}-${id}`)) id++;
          props.onChange([...props.steps, { name: `${prefix}-${id}`, command: props.preparing ? [""] : ["bash", "ci/preflight.sh"] }]);
        }}
      >{props.preparing ? "+ 添加准备步骤" : "+ 添加步骤"}</button>
    </div>
    {analysis && (analysis.error ? <p role="alert" className="error-text">{analysis.error}</p> :
      <p className="ci-preview" role="status">
        {props.steps.length < 2 ? "配置至少两项独立检查后才能并行。"
          : props.limit === 1 ? "当前并发上限为 1，每次只会执行一个检查。"
          : analysis.parallel ? <>最早可并行的检查有 <strong>{analysis.parallel.join("、")}</strong>。实际启动数量受空闲名额限制。</>
          : "按当前依赖关系，检查仍会逐项执行。可为独立检查取消不需要的前置步骤。"}
      </p>)}
    <div className="repository-preflight-steps">
      {props.steps.map((step, index) => (
        <article className="repository-preflight-step" key={index}>
          <div className="repository-preflight-step-title">
            <strong>步骤 {index + 1}</strong>
            <div className="button-group">
              <button type="button" className="icon-button" disabled={index === 0} title="上移" onClick={() => movePreflightStep(index, -1)}>↑</button>
              <button type="button" className="icon-button" disabled={index === props.steps.length - 1} title="下移" onClick={() => movePreflightStep(index, 1)}>↓</button>
              <button type="button" className="icon-button danger" disabled={referenced.has(step.name)}
                title={referenced.has(step.name) ? "请先在并行设置中取消其他步骤对它的依赖" : "删除步骤"}
                onClick={() => props.onChange(props.steps.filter((_, itemIndex) => itemIndex !== index))}>×</button>
            </div>
          </div>
          <div className="form-grid three">
            {props.parallel || referenced.has(step.name) ?
              <CommitField label="步骤名称" value={step.name} onCommit={name => {
                if (!name || props.steps.some((other, i) => i !== index && other.name === name)) return false;
                props.onChange(renameCheck(props.steps, index, name));
                return true;
              }} /> :
              <Field label="步骤名称" value={step.name} onChange={(name) => updatePreflightStep(index, { name })} />}
            <Field
              label="执行程序"
              value={step.command[0] ?? ""}
              placeholder="bash"
              onChange={(program) => updatePreflightStep(index, { command: [program, ...step.command.slice(1)] })}
              help="例如 bash、python、npm"
            />
            <Field
              label="单步超时（秒，可选）"
              type="number"
              value={step.timeout_seconds ?? ""}
              onChange={(value) => updatePreflightStep(index, { timeout_seconds: value ? Number(value) : undefined })}
            />
          </div>
          <PreflightArguments command={step.command}
            onChange={command => updatePreflightStep(index, { command })} />
          {props.parallel && <CheckDependencies steps={props.steps} index={index}
            onChange={depends_on => updatePreflightStep(index, { depends_on })} />}
        </article>
      ))}
      {!props.preparing && props.steps.length === 0 && <div className="choice-empty">启用本地 CI 时至少需要添加一个命令步骤。</div>}
    </div>
  </>;
}

// 仓库详情与一键配置共用同一套本地 CI 选项、命令编辑与排序逻辑。
function RepositoryPreflightEditor(props: RepositoryPreflightProps) {
  const preflight = preflightDefaults(props.value);

  function updatePreflight(patch: Partial<RepositoryPreflight>) {
    props.onChange({ ...preflight, ...patch });
  }

  function togglePreflight(enabled: boolean) {
    updatePreflight({
      enabled,
      steps: enabled && preflight.steps.length === 0
        ? [{ name: "repository-ci", command: ["bash", "ci/preflight.sh"] }]
        : preflight.steps,
    });
  }

  return (
    <section className="repository-preflight-section">
      <div className="repository-preflight-head">
        <div>
          <strong>本地 CI 门禁</strong>
          <p>声明此仓库可执行的本地 CI，支持 GitHub 和 GitLab。只有明确选择“执行仓库 CI”的触发规则才会使用；未配置时对应 Agent 仍会直接运行。</p>
        </div>
        <div className="repository-preflight-head-actions">
          {props.action}
          <fieldset className="config-editor-surface repository-detail-config-group" disabled={props.disabled}>
            <Toggle label={preflight.enabled ? "已启用" : "未启用"} checked={preflight.enabled} onChange={togglePreflight} />
          </fieldset>
        </div>
      </div>
      {preflight.enabled && props.ruleHint}
      {preflight.enabled && (
        <fieldset className="config-editor-surface repository-detail-config-group" disabled={props.disabled}>
          <div className="repository-preflight-content">
            <div className="form-grid three">
              <Field
                label={`${props.platform} 状态名称`}
                value={preflight.status_context}
                onChange={(status_context) => updatePreflight({ status_context })}
                help={props.platform === "GitLab"
                  ? "GitLab 中显示为同名外部作业；如需阻止合并，请配置合并请求的流水线门禁"
                  : "建议同时配置为仓库 Ruleset 的 required status check"}
              />
              <Field
                label="CI 总超时（秒）"
                type="number"
                value={preflight.timeout_seconds}
                onChange={(value) => updatePreflight({ timeout_seconds: Number(value) })}
                help="自动 CI 的准备、缓存和检查共用此时限。仅等待全局命令名额时暂停计时，有并行步骤执行时继续计时。"
              />
              <Field
                label="最大日志字节数"
                type="number"
                value={preflight.max_output_bytes}
                onChange={(value) => updatePreflight({ max_output_bytes: Number(value) })}
              />
            </div>
            <div className="repository-preflight-cache-option">
              <Toggle
                label={preflight.cache_enabled ? "仓库级依赖缓存已启用" : "仓库级依赖缓存已停用"}
                checked={preflight.cache_enabled}
                onChange={(cache_enabled) => updatePreflight({ cache_enabled, snapshot_enabled: cache_enabled && preflight.snapshot_enabled })}
              />
              <p>同一仓库的不同分支和 MR / PR 共享下载缓存；每次 CI 的工作区与安装结果仍保持隔离。覆盖 uv、pip、Poetry、PDM、npm/pnpm/Yarn、Bun、Cargo、Go、Maven、Gradle、NuGet、Composer 和常见浏览器缓存。</p>
            </div>
            <div className="repository-preflight-cache-option">
              <Toggle
                label={`失败时发布 ${props.platform === "GitLab" ? "MR" : "PR"} 评论`}
                checked={preflight.publish_failure_comment}
                onChange={(publish_failure_comment) => updatePreflight({ publish_failure_comment })}
              />
              <p>仅自动 MR / PR CI 失败、超时或异常时创建或更新同一条评论；后续通过后删除。成功结果和手动仓库 CI 不发布评论。</p>
            </div>
            <div className="repository-preflight-cache-option">
              <Toggle label="CI 失败时生成诊断报告" checked={preflight.failure_diagnosis_enabled}
                onChange={(failure_diagnosis_enabled) => updatePreflight({ failure_diagnosis_enabled })} />
              <p>自动 CI 失败、超时或最终异常后分析日志与对应提交，生成可复制的 Markdown 报告。开启失败评论时，会同步补充报告。</p>
              {preflight.failure_diagnosis_enabled && <>
                <SelectField label="诊断 Agent" value={preflight.failure_diagnosis_agent}
                  onChange={(failure_diagnosis_agent) => updatePreflight({ failure_diagnosis_agent })}
                  options={[
                    ...(!props.agents[preflight.failure_diagnosis_agent] ? [{ value: preflight.failure_diagnosis_agent, label: `${preflight.failure_diagnosis_agent || "未指定"}（不存在，将跳过）` }] : []),
                    ...Object.entries(props.agents).map(([name, agent]) => ({ value: name, label: agent.builtin_kind === "ci_failure_diagnosis" ? `${name}（内置 CI 诊断）` : name })),
                  ]}
                  help="模型、effort 和提示词在 Agent 页配置。诊断只读日志和源码；指定 Agent 被删除后自动跳过。" />
                {!props.agents[preflight.failure_diagnosis_agent] && <p className="error-text">指定的 Agent 不存在或已删除，当前仓库将跳过失败诊断。</p>}
              </>}
            </div>
            <div className="repository-preflight-cache-option">
              <Toggle label="新提交自动取消旧 CI" checked={preflight.cancel_superseded}
                onChange={cancel_superseded => updatePreflight({ cancel_superseded })} />
              <p>默认开启，源分支有新提交时停止旧版自动 CI。跨轮去重另行判断，仍可复用的检查会继续运行。</p>
            </div>
            <details className="ci-options">
              <summary>依赖准备与快照 <span>{preflight.prepare_steps.length} 个准备步骤 · 快照{preflight.snapshot_enabled ? "已启用" : "未启用"}</span></summary>
              <PreflightSteps preparing steps={preflight.prepare_steps}
                onChange={prepare_steps => updatePreflight({ prepare_steps })} />
              <div className="repository-preflight-cache-option">
                <Toggle label="复用依赖快照" disabled={!preflight.cache_enabled} checked={preflight.snapshot_enabled}
                  onChange={snapshot_enabled => updatePreflight({ snapshot_enabled })} />
                <p>{preflight.cache_enabled
                  ? "配置后可手动执行默认分支 CI 预热。依赖清单或准备命令变化时重新安装。"
                  : "请先开启仓库级依赖缓存。"}</p>
              </div>
              {preflight.snapshot_enabled && <>
                <div className="form-grid">
                  <SnapshotFiles label="产物目录（必填）" placeholder="node_modules" value={preflight.snapshot_paths}
                    onChange={snapshot_paths => updatePreflight({ snapshot_paths })} />
                  <SnapshotFiles label="额外输入文件（可选）" placeholder="ci/install.sh" value={preflight.snapshot_inputs}
                    onChange={snapshot_inputs => updatePreflight({ snapshot_inputs })} />
                </div>
                <p className="section-note">只保存可迁移的依赖目录，请勿包含凭据。自动识别常用依赖清单和锁文件，其他影响安装的文件请逐行补充。</p>
                {(!preflight.prepare_steps.length || !preflight.snapshot_paths.length) &&
                  <p className="error-text">请添加准备步骤并填写产物目录。</p>}
              </>}
            </details>
            {/* 与依赖快照分开，支持只配置一条脚本的仓库。 */}
            <details className="ci-options">
              <summary>运行环境缓存 <span>{!preflight.cache_enabled ? "仓库缓存已关闭" :
                preflight.runtime_cache_paths.length ? `${preflight.runtime_cache_paths.length} 个目录` : "未开启"}</span></summary>
              <p className="section-note">适合脚本自行安装的工具。检查前恢复，全部通过后首次保存，每次仍执行完整检查。只填写可迁移的工具目录，避免包含源码、凭据或测试结果。</p>
              <div className="form-grid">
                <SnapshotFiles label="工具目录（留空关闭）" placeholder=".ci-tools/node" value={preflight.runtime_cache_paths}
                  onChange={runtime_cache_paths => updatePreflight({ runtime_cache_paths })} />
                <SnapshotFiles label="影响工具版本的文件" placeholder="ci/runtime-version.txt" value={preflight.runtime_cache_inputs}
                  onChange={runtime_cache_inputs => updatePreflight({ runtime_cache_inputs })} />
              </div>
              <p className="section-note">{preflight.cache_enabled
                ? "自动识别常用依赖清单与入口脚本。工具目录应与依赖快照目录分开，已存在的目录不会被覆盖。"
                : "开启仓库级依赖缓存后生效。"}</p>
            </details>
            <details className="ci-options repository-environment">
              <summary>可信分支自动预热 <span>{preflight.trusted_warmup_branches.length && preflight.cache_enabled
                && (preflight.snapshot_enabled || preflight.runtime_cache_paths.length)
                ? `${preflight.trusted_warmup_branches.length} 条规则` : "未开启"}</span></summary>
              <p className="section-note">开启仓库级依赖缓存并配置依赖快照或运行环境缓存后生效。精确分支可直接预热，含 * 的规则只预热有开放 PR/MR 的目标分支。后台会执行匹配分支的 CI 脚本，请确保这些分支的写入权限受控。</p>
              <SnapshotFiles label="可信目标分支（留空关闭）" placeholder={"release/stable\nfeat/agent-*"} help="每行一条规则。* 区分大小写且不跨 /，例如 feat/agent-* 可匹配 feat/agent-1.0.13。"
                value={preflight.trusted_warmup_branches} onChange={trusted_warmup_branches => updatePreflight({ trusted_warmup_branches })} />
              <div className="repository-preflight-cache-option">
                <Toggle label="仅预热最新版本分支" checked={preflight.warmup_latest_version_only}
                  onChange={warmup_latest_version_only => updatePreflight({ warmup_latest_version_only })} />
                <p>每条通配符规则分别记住开放请求出现过的最高目标版本。该版本的请求全部关闭后暂停预热，不回退到旧版本。新版本预热成功并验证缓存后，自动清理同规则下的旧版本公共缓存。</p>
              </div>
              {preflight.warmup_latest_version_only && <p className="section-note">版本号按数字比较，例如 1.0.12 高于 1.0.9。关闭后再开启仍沿用历史最高版本。无版本号或需要单独预热的旧分支请填写精确名称。</p>}
            </details>
            <details className="ci-options repository-environment">
              <summary>CI 独立环境变量 <span>{Object.keys(preflight.environment).length} 个变量</span></summary>
              <EnvironmentEditor title="CI 进程变量" compact processOnly value={preflight.environment}
                description="仅供依赖准备和正式检查使用，不传给 Agent。平台凭据仍在仓库公共环境变量中管理。"
                onChange={environment => updatePreflight({ environment })} />
            </details>
            <div className="repository-preflight-cache-option">
              <Toggle label="并行执行检查" checked={preflight.parallel_enabled}
                onChange={parallel_enabled => updatePreflight({ parallel_enabled })} />
              <p>{preflight.parallel_enabled
                ? "默认保留原顺序。请在每个步骤下选择前置条件。并行步骤共享工作区，有写入冲突的命令请保持串行。"
                : "所有正式检查按列表顺序执行，首个失败会停止后续步骤。"}</p>
              {preflight.parallel_enabled && <>
                <Field label="单次 CI 并发上限" type="number" value={preflight.max_parallel_steps}
                  onChange={value => updatePreflight({ max_parallel_steps: Number(value) })} />
                <div className="ci-fast-fail">
                  <Toggle label="快速失败" checked={preflight.fail_fast}
                    onChange={fail_fast => updatePreflight({ fail_fast })} />
                  <p>{preflight.fail_fast ? "首个失败会停止其他检查。" : "失败后继续独立检查，跳过依赖失败步骤的检查。"}</p>
                </div>
              </>}
            </div>
            <PreflightSteps parallel={preflight.parallel_enabled} limit={preflight.max_parallel_steps} steps={preflight.steps}
              onChange={steps => updatePreflight({ steps })} />
          </div>
        </fieldset>
      )}
    </section>
  );
}

function RepositoryDetailEditor(props: {
  revision: string;
  document: ConfigDocument;
  repositoryIndex: number;
  creating: boolean;
  disabled: boolean;
  originalWorkspace?: string;
  savedAgentEnvironment?: Repository["agent_environment"];
  preflightAction?: ReactNode;
  agentWorkspaceAction?: ReactNode;
  agentWorkspaceWarmup?: RepositoryWorkspaceWarmupStatus | null;
  onIdChange: (repositoryId: string) => void;
  onChange: (document: ConfigDocument) => void;
}) {
  const autoWorkspace = useRef<string | undefined>(undefined);
  const directoryEdited = useRef(false);
  const repository = props.document.repositories[props.repositoryIndex];
  const providerNames = Object.keys(props.document.providers);
  if (!repository) return <div className="empty tall">仓库配置不存在</div>;
  const preflightPlatform = props.document.providers[repository.provider]?.kind === "gitlab" ? "GitLab" : "GitHub";

  const agentWorkspace: Required<Omit<RepositoryAgentWorkspace, "prepare_steps">> & {
    prepare_steps: RepositoryAgentWorkspacePrepareStep[];
  } = {
    cache_enabled: repository.agent_workspace?.cache_enabled ?? false,
    timeout_seconds: repository.agent_workspace?.timeout_seconds ?? 1800,
    max_output_bytes: repository.agent_workspace?.max_output_bytes ?? 1_000_000,
    prepare_steps: repository.agent_workspace?.prepare_steps ?? [],
    python_venv: repository.agent_workspace?.python_venv ?? null,
    python_check_modules: repository.agent_workspace?.python_check_modules ?? [],
  };

  function update(patch: Partial<Repository>) {
    const repositories = [...props.document.repositories];
    repositories[props.repositoryIndex] = { ...repository, ...patch };
    props.onChange({ ...props.document, repositories });
  }

  function updateId(repositoryId: string) {
    // 目录末段仍跟随旧 ID 时自动预览新路径，用户自定义路径优先保留。
    const path = repository.workspace.replace(/[\\/]+$/, "");
    const boundary = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
    const followId = !directoryEdited.current && (path.slice(boundary + 1) === repository.id
      || repository.workspace === props.originalWorkspace
      || repository.workspace === autoWorkspace.current);
    // 清空 ID 再输入时保持父目录，不把空 ID 当成一次目录层级变更。
    const workspace = followId && repositoryId.trim()
      ? `${path.slice(0, boundary + 1)}${repositoryId.trim()}`
      : repository.workspace;
    autoWorkspace.current = followId ? workspace : undefined;
    update({
      id: repositoryId,
      workspace,
    });
    props.onIdChange(repositoryId);
  }

  function updateAgentWorkspace(patch: Partial<RepositoryAgentWorkspace>) {
    update({ agent_workspace: { ...agentWorkspace, ...patch } });
  }

  function updateAgentWorkspaceStep(
    index: number,
    patch: Partial<RepositoryAgentWorkspacePrepareStep>,
  ) {
    const prepare_steps = [...agentWorkspace.prepare_steps];
    prepare_steps[index] = { ...prepare_steps[index], ...patch };
    updateAgentWorkspace({ prepare_steps });
  }

  function moveAgentWorkspaceStep(index: number, offset: number) {
    const target = index + offset;
    if (target < 0 || target >= agentWorkspace.prepare_steps.length) return;
    const prepare_steps = [...agentWorkspace.prepare_steps];
    [prepare_steps[index], prepare_steps[target]] = [prepare_steps[target], prepare_steps[index]];
    updateAgentWorkspace({ prepare_steps });
  }

  return (
    <section className="section-card repository-detail-form">
      <article className="sub-card repository-detail-card">
        <fieldset className="config-editor-surface repository-detail-config-group" disabled={props.disabled}>
          <div className="sub-card-head">
            <div><h3>{repositoryLabel(repository) || "未命名仓库"}</h3><p>{repository.clone_url ?? repository.project}</p></div>
            <Toggle label="启用" checked={repository.enabled ?? true} onChange={(enabled) => update({ enabled })} />
          </div>
          <div className="form-grid two">
            <Field label="仓库名称" value={repository.display_name ?? ""} onChange={(display_name) => update({ display_name })} placeholder={repository.id} help="用于界面展示；留空显示 ID，修改名称不会迁移目录" />
            <Field label="仓库 ID" value={repository.id} onChange={updateId} help="唯一标识；修改后同步迁移规则、历史关联和本地目录" />
            <SelectField
              label="所属 GitHub / GitLab 连接"
              value={repository.provider}
              onChange={(provider) => update({ provider })}
              options={providerNames.map((provider) => ({ value: provider, label: provider }))}
              help="决定使用哪个平台 API 和 Token 扫描此仓库"
            />
            <Field
              label="远端仓库地址 / 项目路径"
              value={repository.clone_url ?? repository.project}
              onChange={(project) => update({ project, clone_url: undefined })}
              placeholder="git@github.com:owner/repository.git"
              help="支持项目路径、SSH 或 HTTPS。保存时同步本地 origin 和远端分支。跨实例时请同时切换所属连接。"
            />
            <Field
              label="基础 Git 仓库目录（自动管理）"
              value={repository.workspace}
              onChange={(workspace) => { directoryEdited.current = true; update({ workspace }); }}
              help="修改目录并保存后，会搬移已有仓库并修复工作区引用；成功后不保留旧目录"
            />
            {/* 只隐藏无适用规则的控件，保留已保存的策略和旧版等待超时。 */}
            {hasGeneralReview(props.document, repository.id) && (
              <SelectField
                label="远端 CI 审核策略"
                value={repository.review_remote_ci_policy ?? "check"}
                options={[
                  { value: "check", label: "检查远端 CI" },
                  { value: "ignore", label: "忽略远端 CI" },
                ]}
                onChange={(value) => update({ review_remote_ci_policy: value === "ignore" ? "ignore" : "check" })}
                help={repository.review_remote_ci_policy === "ignore"
                  ? "审核全程不查询、等待或报告远端 CI。本地 CI 和平台强制合并条件仍然生效。"
                  : "当前源提交的远端 CI 明确失败时终止审核。仅审核模式无需等待检查结束。"}
              />
            )}
          </div>
        </fieldset>
        <section className="repository-preflight-section">
          <div className="repository-preflight-head">
            <div>
              <strong>仓库 Skill 策略</strong>
              <p>默认取仓库与 Agent 策略的交集。独立配置优先，仅影响本仓库中的指定 Agent。</p>
            </div>
          </div>
          <fieldset className="config-editor-surface repository-detail-config-group" disabled={props.disabled}>
            <div className="repository-preflight-content">
              <RepositorySkillEditor
                key={String(props.disabled)}
                agents={props.document.agents}
                skills={props.document.skills}
                policy={repository.allowed_skills ?? null}
                overrides={repository.agent_skills ?? {}}
                onPolicyChange={(allowed_skills) => update({ allowed_skills })}
                onOverridesChange={(agent_skills) => update({ agent_skills })}
              />
            </div>
          </fieldset>
        </section>
        <section className="repository-preflight-section">
          <div className="repository-preflight-head">
            <div>
              <strong>Agent 工作区准备</strong>
              <p>在模型启动前，于本次隔离工作区中执行用户定义的安装命令；不会自动猜测包管理器或向宿主 Python 安装依赖。</p>
            </div>
            <div className="repository-preflight-head-actions">
              {props.agentWorkspaceAction}
            </div>
          </div>
          <fieldset className="config-editor-surface repository-detail-config-group" disabled={props.disabled}>
            <div className="repository-preflight-content">
              <div className="form-grid two">
                <Field
                  label="准备总超时（秒）"
                  type="number"
                  value={agentWorkspace.timeout_seconds}
                  onChange={(value) => updateAgentWorkspace({ timeout_seconds: Number(value) })}
                />
                <Field
                  label="最大日志字节数"
                  type="number"
                  value={agentWorkspace.max_output_bytes}
                  onChange={(value) => updateAgentWorkspace({ max_output_bytes: Number(value) })}
                />
              </div>
              <div className="repository-preflight-cache-option">
                <Toggle
                  label={agentWorkspace.cache_enabled ? "Agent 仓库级下载缓存已启用" : "Agent 仓库级下载缓存已停用"}
                  checked={agentWorkspace.cache_enabled}
                  onChange={(cache_enabled) => updateAgentWorkspace({ cache_enabled })}
                />
                <p>同一仓库跨分支共享包管理器下载缓存；准备成功后还会按命令、依赖清单和运行平台保存最多 3 份工作区快照，总上限 5 GiB。</p>
              </div>
              <div className="form-grid two">
                <Field
                  label="Python 虚拟环境路径（可选）"
                  value={agentWorkspace.python_venv ?? ""}
                  placeholder=".venv"
                  onChange={(value) => updateAgentWorkspace({
                    python_venv: value || null,
                    ...(!value.trim() ? { python_check_modules: [] } : {}),
                  })}
                  help="只允许工作区内相对目录；准备或快照恢复后校验并接入 Agent 命令环境，留空保持原行为"
                />
                <Field
                  label="启动前校验 Python 模块（可选）"
                  value={agentWorkspace.python_check_modules.join(", ")}
                  placeholder="pytest"
                  disabled={!agentWorkspace.python_venv?.trim()}
                  onChange={(value) => updateAgentWorkspace({ python_check_modules: value.split(/[,，\s]+/).filter(Boolean) })}
                  help="模块名用逗号或空格分隔；只做导入校验，不自动安装。校验成功不代表测试已通过"
                />
              </div>
              {props.agentWorkspaceWarmup && (
                <div className={`repository-workspace-warmup status-${props.agentWorkspaceWarmup.status}`}>
                  <div className="repository-workspace-warmup-summary">
                    <strong>{props.agentWorkspaceWarmup.phase}</strong>
                    <span>
                      {props.agentWorkspaceWarmup.snapshot_count} 份快照 · {bytesText(props.agentWorkspaceWarmup.total_size_bytes)}
                      {props.agentWorkspaceWarmup.latest?.last_used_at
                        ? ` · 最近使用 ${timeText(props.agentWorkspaceWarmup.latest.last_used_at)}`
                        : ""}
                    </span>
                  </div>
                  {props.agentWorkspaceWarmup.latest?.fingerprint && (
                    <code>指纹 {props.agentWorkspaceWarmup.latest.fingerprint.slice(0, 12)} · {props.agentWorkspaceWarmup.latest.artifact_count ?? 0} 个文件</code>
                  )}
                  {props.agentWorkspaceWarmup.error && <small>{props.agentWorkspaceWarmup.error}</small>}
                  {props.agentWorkspaceWarmup.logs.length > 0 && ["waiting", "preparing", "failed", "cancelled"].includes(props.agentWorkspaceWarmup.status) && (
                    <pre>{props.agentWorkspaceWarmup.logs.slice(-8).map((log) => {
                      const payload = typeof log.payload === "string" ? log.payload : JSON.stringify(log.payload, null, 2);
                      return `[${new Date(log.created_at * 1000).toLocaleTimeString("zh-CN")}] ${log.event_type}\n${payload}`;
                    }).join("\n")}</pre>
                  )}
                </div>
              )}
              <div className="repository-preflight-steps-head">
                <div>
                  <strong>模型启动前准备步骤</strong>
                  <p>命令完全由用户定义，按参数数组顺序直接执行且不经过 Shell；复杂流程建议调用仓库脚本。</p>
                </div>
                <button
                  type="button"
                  className="button secondary compact"
                  onClick={() => updateAgentWorkspace({
                    prepare_steps: [
                      ...agentWorkspace.prepare_steps,
                      { name: `prepare-${agentWorkspace.prepare_steps.length + 1}`, cwd: ".", command: ["npm", "ci"] },
                    ],
                  })}
                >+ 添加步骤</button>
              </div>
              <div className="repository-preflight-steps">
                {agentWorkspace.prepare_steps.map((step, index) => (
                  <article className="repository-preflight-step" key={index}>
                    <div className="repository-preflight-step-title">
                      <strong>步骤 {index + 1}</strong>
                      <div className="button-group">
                        <button type="button" className="icon-button" disabled={index === 0} title="上移" onClick={() => moveAgentWorkspaceStep(index, -1)}>↑</button>
                        <button type="button" className="icon-button" disabled={index === agentWorkspace.prepare_steps.length - 1} title="下移" onClick={() => moveAgentWorkspaceStep(index, 1)}>↓</button>
                        <button type="button" className="icon-button danger" title="删除步骤" onClick={() => updateAgentWorkspace({ prepare_steps: agentWorkspace.prepare_steps.filter((_, itemIndex) => itemIndex !== index) })}>×</button>
                      </div>
                    </div>
                    <div className="form-grid two">
                      <Field label="步骤名称" value={step.name} onChange={(name) => updateAgentWorkspaceStep(index, { name })} />
                      <Field
                        label="工作目录（仓库内相对路径）"
                        value={step.cwd ?? "."}
                        placeholder="ui"
                        onChange={(cwd) => updateAgentWorkspaceStep(index, { cwd })}
                        help="例如 ui；只允许当前 Agent 工作区内的相对目录"
                      />
                      <Field
                        label="执行程序"
                        value={step.command[0] ?? ""}
                        placeholder="npm"
                        onChange={(program) => updateAgentWorkspaceStep(index, { command: [program, ...step.command.slice(1)] })}
                        help="例如 npm、uv、python、bash"
                      />
                      <Field
                        label="单步超时（秒，可选）"
                        type="number"
                        value={step.timeout_seconds ?? ""}
                        onChange={(value) => updateAgentWorkspaceStep(index, { timeout_seconds: value ? Number(value) : undefined })}
                      />
                    </div>
                    <label className="field repository-preflight-args">
                      <span>参数（每行一个）</span>
                      <textarea
                        className="mono"
                        rows={Math.min(8, Math.max(3, step.command.length))}
                        value={step.command.slice(1).join("\n")}
                        placeholder="ci"
                        onChange={(event) => updateAgentWorkspaceStep(index, {
                          command: [step.command[0] ?? "", ...event.target.value.split("\n").filter((value) => value !== "")],
                        })}
                      />
                      <small>例如工作目录 ui、执行程序 npm、参数 ci，效果等价于在 ui 目录执行 npm ci，但不会启动 Shell。</small>
                    </label>
                  </article>
                ))}
                {agentWorkspace.prepare_steps.length === 0 && (
                  <div className="choice-empty">当前未配置准备命令；Agent 将在工作区创建后直接启动模型。</div>
                )}
              </div>
            </div>
          </fieldset>
        </section>
        <RepositoryPreflightEditor platform={preflightPlatform} agents={props.document.agents}
          value={repository.preflight} disabled={props.disabled} action={props.preflightAction}
          onChange={(preflight) => update({ preflight })} />
        <fieldset className="config-editor-surface repository-detail-config-group" disabled={props.disabled}>
          <RepositoryEnvironmentEditor key={props.revision} document={props.document} repository={repository}
            saved={props.savedAgentEnvironment} onChange={update} />
        </fieldset>
      </article>
    </section>
  );
}

function RepositoriesView(props: {
  document: ConfigDocument;
  revision: string;
  onSaved: (document: ConfigDocument, revision: string) => void;
  onDirtyChange: (dirty: boolean) => void;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
  onOpenRun: (runId: string) => void;
}) {
  const rememberListPosition = useListPosition();
  const [query, setQuery] = useState("");
  const [detailId, setDetailId] = usePageLocation<string | null>("repository", null);
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draftDocument, setDraftDocument] = useState<ConfigDocument | null>(null);
  const [draftId, setDraftId] = useState("");
  const [saving, setSaving] = useState(false);
  const [syncTicket, setSyncTicket] = useState<SyncTicket | null>(null);
  const [syncDetached, setSyncDetached] = useState(false);
  const [startingPreflight, setStartingPreflight] = useState(false);
  const [checkingManualPreflight, setCheckingManualPreflight] = useState(false);
  const [activeManualPreflightRunId, setActiveManualPreflightRunId] = useState<string | null>(null);
  const [selectedPreflightRunId, setSelectedPreflightRunId] = usePageLocation<string | null>("repositoryCI", null);
  const [togglingRepositoryId, setTogglingRepositoryId] = useState<string | null>(null);
  const [workspaceItems, setWorkspaceItems] = useState<RepositoryWorkspaceStatus[]>([]);
  const [workspaceLoading, setWorkspaceLoading] = useState(true);
  const [workspaceWarmup, setWorkspaceWarmup] = useState<RepositoryWorkspaceWarmupStatus | null>(null);
  const [workspaceWarmupBusy, setWorkspaceWarmupBusy] = useState(false);
  const [pendingAction, setPendingAction] = useState<
    { kind: "discard" } | { kind: "delete" } | null
  >(null);

  const refreshWorkspaceItems = useMemo(() => createSingleFlight(async () => {
    try {
      setWorkspaceItems(await api<RepositoryWorkspaceStatus[]>("/api/repositories/workspaces"));
    } catch {
      // 列表状态读取失败不覆盖页面级配置错误，详情操作仍会给出明确反馈。
    } finally {
      setWorkspaceLoading(false);
    }
  }), []);

  useEffect(() => {
    if (saving) return;
    void refreshWorkspaceItems();
    const timer = window.setInterval(() => { void refreshWorkspaceItems(); }, 2000);
    return () => window.clearInterval(timer);
  }, [refreshWorkspaceItems, saving]);

  useEffect(() => {
    if (!detailId || creating || saving) {
      if (!detailId || creating) setWorkspaceWarmup(null);
      return;
    }
    let disposed = false;
    const refresh = createSingleFlight(async () => {
      try {
        const status = await api<RepositoryWorkspaceWarmupStatus>(
          `/api/repositories/${encodeURIComponent(detailId)}/workspace/warmup`,
        );
        if (!disposed) setWorkspaceWarmup(status);
      } catch {
        // 轮询失败不覆盖用户正在编辑的配置，主动操作仍会显示明确错误。
      }
    });
    void refresh();
    const timer = window.setInterval(() => { void refresh(); }, 1500);
    return () => {
      disposed = true;
      window.clearInterval(timer);
    };
  }, [creating, detailId, saving]);

  const findActiveManualPreflight = useCallback(async (repositoryId: string): Promise<string | null> => {
    const parameters = new URLSearchParams({
      limit: "20",
      status: "running",
      repository_id: repositoryId,
    });
    const runs = await api<PreflightRunSummary[]>(`/api/preflight-runs?${parameters.toString()}`);
    return runs.find((run) => run.trigger_source === "manual")?.run_id ?? null;
  }, []);

  useEffect(() => {
    if (!detailId || editing || creating || saving) {
      if (!detailId) setActiveManualPreflightRunId(null);
      setCheckingManualPreflight(false);
      return;
    }
    let disposed = false;
    let firstLoad = true;
    const refresh = createSingleFlight(async () => {
      if (firstLoad) setCheckingManualPreflight(true);
      try {
        const runId = await findActiveManualPreflight(detailId);
        if (!disposed) setActiveManualPreflightRunId(runId);
      } catch {
        // 后台轮询失败不覆盖页面操作错误；启动或查看时仍会返回明确反馈。
      } finally {
        if (!disposed && firstLoad) setCheckingManualPreflight(false);
        firstLoad = false;
      }
    });
    void refresh();
    const timer = window.setInterval(() => { void refresh(); }, 2000);
    return () => {
      disposed = true;
      window.clearInterval(timer);
    };
  }, [creating, detailId, editing, findActiveManualPreflight, saving]);

  const repositories = useMemo(
    () => [...props.document.repositories].sort((left, right) => left.id.localeCompare(right.id)),
    [props.document.repositories],
  );
  const visibleRepositories = useMemo(() => {
    const keyword = query.trim().toLocaleLowerCase();
    if (!keyword) return repositories;
    return repositories.filter((repository) => [
      repository.id,
      repository.display_name ?? "",
      repository.provider,
      repository.project,
      repository.clone_url ?? "",
      repository.workspace,
    ].some((value) => value.toLocaleLowerCase().includes(keyword)));
  }, [query, repositories]);
  const originalRepository = detailId
    ? props.document.repositories.find((repository) => repository.id === detailId)
    : undefined;
  const detailIndex = creating
    ? (draftDocument?.repositories.length ?? 0) - 1
    : detailId
      ? props.document.repositories.findIndex((repository) => repository.id === detailId)
      : -1;
  const draftRepository = detailIndex >= 0
    ? draftDocument?.repositories[detailIndex]
    : undefined;
  const dirty = editing && Boolean(
    creating || JSON.stringify(draftRepository) !== JSON.stringify(originalRepository),
  );
  const migratingRepository = Boolean(editing && !creating && originalRepository && draftRepository && (
    draftId.trim() !== originalRepository.id || draftRepository.workspace !== originalRepository.workspace
  ));
  const switchingRemote = editing && !creating && originalRepository && draftRepository
    ? remoteChange(originalRepository, draftRepository, props.document.providers) : null;
  const workspaceById = useMemo(
    () => new Map(workspaceItems.map((item) => [item.repository_id, item])),
    [workspaceItems],
  );
  const currentWorkspace = detailId ? workspaceById.get(detailId) : undefined;
  const gitActive = Boolean(currentWorkspace && [
    "waiting",
    "initializing",
    "updating",
  ].includes(currentWorkspace.status));
  const workspaceWarmupActive = Boolean(
    workspaceWarmup
    && ["waiting", "preparing"].includes(workspaceWarmup.status),
  );
  const referencingRules = detailId
    ? props.document.rules.filter((rule) => rule.repositories?.includes(detailId))
    : [];
  const referencingScheduledRules = detailId
    ? props.document.scheduled_rules.filter((rule) => rule.repositories.includes(detailId))
    : [];
  const referencingRuleNames = [
    ...referencingRules.map((rule) => rule.name),
    ...referencingScheduledRules.map((rule) => rule.name),
  ];

  useUpdateGuard(editing || !!pendingAction, saving || !!togglingRepositoryId);
  useLayoutEffect(() => {
    if (!editing && detailId && !originalRepository) setDetailId(null);
  }, [editing, detailId, originalRepository, setDetailId]);

  useEffect(() => {
    props.onDirtyChange(dirty);
  }, [dirty, props.onDirtyChange]);
  useEffect(() => () => props.onDirtyChange(false), [props.onDirtyChange]);

  function clearDraft() {
    props.onError("");
    setCreating(false);
    setEditing(false);
    setDraftDocument(null);
    setDraftId("");
  }

  function openDetail(repositoryId: string) {
    rememberListPosition();
    clearDraft();
    setCheckingManualPreflight(true);
    setActiveManualPreflightRunId(null);
    setDetailId(repositoryId);
  }

  function requestList() {
    if (dirty) {
      setPendingAction({ kind: "discard" });
      return;
    }
    clearDraft();
    setActiveManualPreflightRunId(null);
    setDetailId(null);
  }

  function beginCreate() {
    rememberListPosition();
    const providerNames = Object.keys(props.document.providers);
    if (providerNames.length === 0) return;
    let index = props.document.repositories.length + 1;
    let repositoryId = `repository-${index}`;
    while (props.document.repositories.some((repository) => repository.id === repositoryId)) {
      repositoryId = `repository-${++index}`;
    }
    const nextDocument = structuredClone(props.document);
    nextDocument.repositories.push({
      id: repositoryId,
      provider: providerNames[0],
      project: "owner/repository",
      workspace: `./workspaces/${repositoryId}`,
      enabled: true,
      allowed_skills: null,
      environment: {},
    });
    setDetailId(null);
    setCreating(true);
    setEditing(true);
    setActiveManualPreflightRunId(null);
    setDraftId(repositoryId);
    setDraftDocument(nextDocument);
  }

  function beginEdit() {
    if (!detailId || !originalRepository || gitActive) return;
    setCreating(false);
    setEditing(true);
    setDraftId(detailId);
    setDraftDocument(structuredClone(props.document));
  }

  function cancelEdit() {
    if (creating) {
      clearDraft();
      setDetailId(null);
      return;
    }
    clearDraft();
  }

  // 保存响应和断线后读取到的最新配置走同一套页面更新逻辑。
  function showSavedRepository(result: { revision: string; document: ConfigDocument }) {
    const normalized = normalizeDocument(result.document);
    props.onSaved(normalized, result.revision);
    setDetailId(draftId.trim());
    clearDraft();
    props.onNotice(creating ? `仓库 ${draftId} 已创建并热加载` : migratingRepository
      ? `仓库 ${draftId.trim()} 已迁移并热加载，旧目录不再保留`
      : switchingRemote
      ? `仓库 ${draftId} 的远端配置已更新${switchingRemote.isolate ? "，旧项目已归档" : ""}`
      : `仓库 ${draftId} 已保存并热加载`);
  }

  async function finishDetachedSync(failure: string | null) {
    if (!syncTicket) return;
    forgetSync(syncTicket);
    try {
      if (failure) props.onError(failure);
      else showSavedRepository(await api("/api/config", { cache: "no-store" }));
    } catch {
      props.onError("远端同步已完成，但重新读取配置失败，请刷新页面");
    } finally {
      setSyncDetached(false);
      setSyncTicket(null);
      setSaving(false);
    }
  }

  async function saveRepository() {
    if (!editing || !draftRepository || !draftId.trim()) return;
    const ticket = switchingRemote && detailId ? beginSync(detailId) : null;
    let detached = false;
    setSyncTicket(ticket);
    setSaving(true);
    props.onError("");
    try {
      const endpoint = creating
        ? "/api/config/repositories"
        : `/api/config/repositories/${encodeURIComponent(detailId ?? "")}`;
      const result = await api<{ revision: string; document: ConfigDocument }>(endpoint, {
        method: creating ? "POST" : "PUT",
        body: JSON.stringify({
          revision: props.revision,
          repository_id: draftId,
          repository: draftRepository,
          sync_id: ticket?.operationId,
        }),
      });
      if (ticket) forgetSync(ticket);
      showSavedRepository(result);
      // 配置已保存即可反馈成功，状态列表随后独立更新，慢轮询不能继续锁住保存按钮。
      void refreshWorkspaceItems();
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : "保存仓库失败";
      if (ticket && reason instanceof DOMException && reason.name === "NetworkError") {
        // 写入可能仍在进行，转交只读轮询接收结果，不重复提交或提前解锁表单。
        detached = true;
        setSyncDetached(true);
      } else if (ticket) {
        forgetSync(ticket);
        props.onError(await syncFailure(ticket, message));
      } else {
        props.onError(message);
      }
    } finally {
      if (!detached) {
        setSyncTicket(null);
        setSaving(false);
      }
    }
  }

  async function deleteRepository() {
    if (!detailId || referencingRuleNames.length > 0 || gitActive) return;
    setSaving(true);
    props.onError("");
    try {
      const result = await api<{ revision: string; document: ConfigDocument }>(
        `/api/config/repositories/${encodeURIComponent(detailId)}`,
        {
          method: "DELETE",
          body: JSON.stringify({ revision: props.revision }),
        },
      );
      props.onSaved(normalizeDocument(result.document), result.revision);
      props.onNotice(`仓库 ${detailId} 的配置已删除，本地目录和历史记录未改动`);
      setPendingAction(null);
      setDetailId(null);
      clearDraft();
      await refreshWorkspaceItems();
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "删除仓库失败");
      setPendingAction(null);
    } finally {
      setSaving(false);
    }
  }

  async function toggleRepository(repository: Repository) {
    if (togglingRepositoryId !== null) return;
    const enabled = repository.enabled === false;
    setTogglingRepositoryId(repository.id);
    props.onError("");
    try {
      const result = await api<{ revision: string; document: ConfigDocument }>(
        `/api/config/repositories/${encodeURIComponent(repository.id)}`,
        {
          method: "PUT",
          body: JSON.stringify({
            revision: props.revision,
            repository_id: repository.id,
            repository: { ...repository, enabled },
          }),
        },
      );
      props.onSaved(normalizeDocument(result.document), result.revision);
      props.onNotice(`仓库 ${repository.id} 已${enabled ? "启用" : "停用"}并热加载`);
      await refreshWorkspaceItems();
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "更新仓库启用状态失败");
    } finally {
      setTogglingRepositoryId(null);
    }
  }

  async function startManualPreflight() {
    if (!detailId || startingPreflight || dirty) return;
    if (activeManualPreflightRunId) {
      setSelectedPreflightRunId(activeManualPreflightRunId);
      return;
    }
    setStartingPreflight(true);
    props.onError("");
    try {
      const result = await api<{
        accepted: boolean;
        run_id: string;
        reason: string;
      }>(`/api/repositories/${encodeURIComponent(detailId)}/preflight/start`, {
        method: "POST",
      });
      props.onNotice(result.reason);
      setActiveManualPreflightRunId(result.run_id);
      setSelectedPreflightRunId(result.run_id);
    } catch (reason) {
      try {
        const runId = await findActiveManualPreflight(detailId);
        if (runId) {
          setActiveManualPreflightRunId(runId);
          setSelectedPreflightRunId(runId);
          props.onNotice("已打开该仓库正在运行的手动 CI");
          return;
        }
      } catch {
        // 保留原始启动错误，避免后续查询失败覆盖真正原因。
      }
      props.onError(reason instanceof Error ? reason.message : "启动手动 CI 失败");
    } finally {
      setStartingPreflight(false);
    }
  }

  async function toggleWorkspaceWarmup() {
    if (!detailId || workspaceWarmupBusy || editing || creating) return;
    const active = workspaceWarmup && ["waiting", "preparing"].includes(workspaceWarmup.status);
    setWorkspaceWarmupBusy(true);
    props.onError("");
    try {
      const action = active ? "cancel" : "start";
      const status = await api<RepositoryWorkspaceWarmupStatus>(
        `/api/repositories/${encodeURIComponent(detailId)}/workspace/warmup/${action}`,
        { method: "POST" },
      );
      setWorkspaceWarmup(status);
      props.onNotice(active ? "已请求取消 Agent 工作区预热" : "已启动默认分支 Agent 工作区预热");
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "Agent 工作区预热操作失败");
    } finally {
      setWorkspaceWarmupBusy(false);
    }
  }

  const confirmation = useMemo<AgentActionConfirmation | null>(() => {
    if (!pendingAction) return null;
    if (pendingAction.kind === "discard") {
      return {
        eyebrow: "REPOSITORY CONFIGURATION",
        title: "放弃未保存的仓库修改？",
        description: "当前详情中的修改尚未保存，继续后无法从页面恢复。",
        details: [
          { label: "仓库", value: draftId || detailId || "新仓库", mono: true },
          { label: "配置版本", value: shortRevision(props.revision), mono: true },
        ],
        impactTitle: "只放弃当前草稿",
        impact: "已保存配置、基础仓库目录、历史事件和运行记录不会受到影响。",
        confirmLabel: "放弃修改",
        dangerous: true,
      };
    }
    if (!detailId || !originalRepository) return null;
    return {
      eyebrow: "REPOSITORY CONFIGURATION",
      title: `删除仓库 ${detailId} 的配置？`,
      description: "删除后后台将不再扫描该仓库，也不能再为它创建新的 Agent 运行。",
      details: [
        { label: "仓库", value: detailId, mono: true },
        { label: "远端项目", value: originalRepository.project, mono: true },
        { label: "基础仓库目录", value: originalRepository.workspace, mono: true },
      ],
      impactTitle: "不会删除磁盘与历史数据",
      impact: "本地基础仓库、临时 Git 工作区、SQLite 快照、事件和运行记录均会保留；如需清理应另行确认具体目标。",
      confirmLabel: "确认删除配置",
      dangerous: true,
    };
  }, [detailId, draftId, originalRepository, pendingAction, props.revision]);

  function confirmPendingAction() {
    if (pendingAction?.kind === "delete") {
      void deleteRepository();
      return;
    }
    if (pendingAction?.kind === "discard") {
      setPendingAction(null);
      clearDraft();
      setDetailId(null);
    }
  }

  if (!creating && !originalRepository) {
    const hasProviders = Object.keys(props.document.providers).length > 0;
    return (
      <section className="section-card repository-list-page">
        <div className="section-title-row agent-list-title">
          <div>
            <h2>仓库</h2>
            <p>点击一行查看配置与基础仓库状态；每个仓库在详情页独立编辑和保存。</p>
          </div>
          <button
            type="button"
            className="button primary"
            disabled={!hasProviders}
            title={!hasProviders ? "请先添加 GitHub / GitLab 连接" : "添加仓库"}
            onClick={beginCreate}
          >+ 添加仓库</button>
        </div>
        <div className="agent-list-toolbar">
          <label>
            <span>搜索仓库</span>
            <input value={query} placeholder="输入仓库、平台连接或远端项目…" onChange={(event) => setQuery(event.target.value)} />
          </label>
          <span>共 {repositories.length} 个仓库</span>
        </div>
        <div className="repository-config-table">
          <div className="repository-config-table-head" aria-hidden="true">
            <span>仓库</span><span>状态</span><span>平台连接</span><span>远端项目</span><span>基础目录</span><span>仓库状态</span><span />
          </div>
          <div className="repository-config-items">
            {visibleRepositories.map((repository) => {
              const workspace = workspaceById.get(repository.id);
              const gitBusy = Boolean(workspace && ["waiting", "initializing", "updating"].includes(workspace.status));
              const enabled = repository.enabled !== false;
              const toggling = togglingRepositoryId === repository.id;
              return (
                <div
                  className="repository-config-row"
                  key={repository.id}
                  onClick={() => openDetail(repository.id)}
                >
                  <span className="agent-config-identity"><span className="repository-config-avatar" aria-hidden="true">G</span><span><strong>{repositoryLabel(repository)}</strong><small>{repository.id}</small></span></span>
                  <span className={`repository-config-status ${enabled ? "enabled" : ""}`} onClick={(event) => event.stopPropagation()}>
                    <Toggle
                      label={toggling ? "保存中…" : enabled ? "已启用" : "已停用"}
                      checked={enabled}
                      disabled={togglingRepositoryId !== null || gitBusy}
                      onChange={() => { void toggleRepository(repository); }}
                    />
                  </span>
                  <span><strong>{repository.provider}</strong></span>
                  <span className="agent-config-summary"><strong>{repository.project}</strong><small>{repository.clone_url ?? "使用平台默认克隆地址"}</small></span>
                  <span className="agent-config-summary"><strong>{repository.workspace}</strong><small>基础 Git 仓库</small></span>
                  <span className="agent-config-summary"><strong>{workspaceLoading && !workspace ? "检查中" : workspace ? repositoryWorkspaceStatusLabel(workspace.status) : "未读取"}</strong><small>{workspace?.phase ?? "等待状态检查"}</small></span>
                  <button
                    type="button"
                    className="agent-config-arrow repository-config-detail-button"
                    aria-label={`查看仓库 ${repository.id}`}
                    onClick={(event) => {
                      event.stopPropagation();
                      openDetail(repository.id);
                    }}
                  >›</button>
                </div>
              );
            })}
            {visibleRepositories.length === 0 && (
              <div className="empty tall">
                {repositories.length === 0
                  ? hasProviders ? "尚未配置仓库" : "请先添加 GitHub / GitLab 连接"
                  : "没有匹配的仓库"}
              </div>
            )}
          </div>
        </div>
      </section>
    );
  }

  const activeDocument = editing && draftDocument ? draftDocument : props.document;
  const activeRepository = detailIndex >= 0
    ? activeDocument.repositories[detailIndex]
    : undefined;
  const activeId = creating ? draftId : detailId ?? "";
  return (
    <div className="agent-detail-page repository-detail-page">
      <DetailTopbar
        kind="仓库" name={activeRepository ? repositoryLabel(activeRepository) : activeId}
        creating={creating} editing={editing} saving={saving}
        canSave={dirty && !!draftId.trim() && !gitActive && !(migratingRepository && switchingRemote)}
        syncingRemote={!!switchingRemote}
        migrating={migratingRepository} editBlockedReason={gitActive ? "仓库正在执行 Git 操作" : undefined}
        onBack={requestList} onEdit={beginEdit} onCancel={cancelEdit} onSave={saveRepository}
      />
      <header className="agent-detail-header">
        <div className="agent-detail-heading">
          <div>
            <span className="eyebrow">REPOSITORY</span>
            <h2>{activeRepository ? repositoryLabel(activeRepository) : activeId}</h2>
            <p>配置版本 {shortRevision(props.revision)} · {syncTicket ? "正在同步远端，刷新后可继续查看进度" : creating ? "尚未保存的新仓库" : editing ? "当前修改仅保存在页面草稿" : "当前已保存配置"}</p>
          </div>
        </div>
        {!editing && (
          <div className="button-group agent-detail-actions">
            <button
              type="button"
              className="button danger"
              disabled={gitActive || referencingRuleNames.length > 0}
              title={gitActive ? "仓库正在执行 Git 操作" : referencingRuleNames.length > 0 ? `仍被规则引用：${referencingRuleNames.join("、")}` : "删除仓库配置"}
              onClick={() => setPendingAction({ kind: "delete" })}
            >删除仓库</button>
          </div>
        )}
      </header>
      {switchingRemote && originalRepository && draftRepository && (
        <div className="repository-reference-warning" role="status">
          <strong>{switchingRemote.isolate ? "切换项目并归档旧仓库" : "同步仓库远端"}</strong>
          <span>{originalRepository.provider} · {switchingRemote.from} → {draftRepository.provider} · {switchingRemote.to}</span>
          {switchingRemote.tokenName && <span>跨实例迁移前，请在「仓库公共环境变量」中为 {switchingRemote.tokenName} 配置新实例的凭据。</span>}
          {migratingRepository
            ? <span>请将仓库 ID 或目录迁移与远端切换分开保存。</span>
            : switchingRemote.isolate
            ? <span>已有基础仓库将整体归档，保留分支、标签、暂存区和本地修改。跨盘时旧库留在原磁盘，保存后可查看归档路径。原目录改用新项目的独立克隆。</span>
            : <span>本仓库空闲时校验目标权限，其他仓库可继续运行。已有仓库会更新 origin 和远端分支，保留当前分支、暂存区和本地修改。</span>}
          {switchingRemote.isolate && <span>旧 MR / PR、待处理任务、CI 日志和缓存将移至本地归档。新项目沿用当前仓库 ID 和规则，重新扫描。</span>}
        </div>
      )}
      {syncTicket && <RepositorySyncPanel ticket={syncTicket} onResolved={syncDetached ? finishDetachedSync : undefined} />}
      {!editing && currentWorkspace?.last_archive && (
        <div className="repository-last-archive">
          <strong>最近一次项目归档 · {timeText(currentWorkspace.last_archive.updated_at)}</strong>
          {currentWorkspace.last_archive.workspace && <span>旧基础仓库 <code>{currentWorkspace.last_archive.workspace}</code></span>}
          <span>历史记录与缓存 <code>{currentWorkspace.last_archive.archive}</code></span>
        </div>
      )}
      {migratingRepository && !switchingRemote && originalRepository && draftRepository && (
        <div className="repository-reference-warning" role="status">
          <strong>保存时迁移仓库</strong>
          {draftId.trim() !== originalRepository.id && <span>ID：{originalRepository.id} → {draftId.trim() || "待填写"}，同步更新规则与历史关联。</span>}
          <span>目录：{originalRepository.workspace} → {draftRepository.workspace}</span>
          <span>本仓库空闲时执行，其他仓库可继续运行。保留提交和未提交文件，目标已存在时拒绝覆盖。成功后不保留旧目录。</span>
        </div>
      )}
      {referencingRuleNames.length > 0 && !creating && (
        <div className="repository-reference-warning">
          <strong>当前仓库不能删除</strong>
          <span>仍被事件或定时触发规则引用：{referencingRuleNames.join("、")}。请先修改这些规则的仓库范围。</span>
        </div>
      )}
      {activeRepository && (
        <RepositoryDetailEditor
          revision={props.revision}
          key={`${creating ? "new" : detailId}:${editing ? "edit" : "read"}`}
          document={activeDocument}
          repositoryIndex={detailIndex}
          creating={creating}
          originalWorkspace={originalRepository?.workspace}
          savedAgentEnvironment={originalRepository?.agent_environment}
          disabled={!editing || saving || gitActive}
          agentWorkspaceWarmup={!editing ? workspaceWarmup : null}
          agentWorkspaceAction={!editing ? (
            <button
              type="button"
              className={`button ${workspaceWarmupActive ? "danger" : "secondary"}`}
              disabled={
                workspaceWarmupBusy
                || Boolean(workspaceWarmup?.cancel_requested)
                || (!workspaceWarmupActive && (
                  gitActive
                  || originalRepository?.enabled === false
                  || !originalRepository?.agent_workspace?.cache_enabled
                  || !originalRepository?.agent_workspace?.prepare_steps?.length
                ))
              }
              title={
                workspaceWarmupActive
                  ? "取消当前 Agent 工作区预热"
                  : originalRepository?.enabled === false
                  ? "请先启用仓库"
                  : !originalRepository?.agent_workspace?.cache_enabled
                    ? "请先启用 Agent 仓库级下载缓存"
                    : !originalRepository?.agent_workspace?.prepare_steps?.length
                      ? "请先配置模型启动前准备步骤"
                      : "在远端默认分支执行准备步骤并创建可跨分支复用的依赖快照"
              }
              onClick={() => { void toggleWorkspaceWarmup(); }}
            >{workspaceWarmupBusy
              ? "处理中…"
              : workspaceWarmupActive
                ? workspaceWarmup?.cancel_requested ? "取消中…" : "取消预热"
                : workspaceWarmup?.status === "ready" ? "重新预热" : "预热准备"}</button>
          ) : undefined}
          preflightAction={!editing ? (
            <button
              type="button"
              className="button secondary"
              disabled={
                checkingManualPreflight
                || (!activeManualPreflightRunId && (
                  startingPreflight
                  || gitActive
                  || originalRepository?.enabled === false
                  || !originalRepository?.preflight?.enabled
                  || !originalRepository?.preflight?.steps?.length
                ))
              }
              title={
                activeManualPreflightRunId
                  ? "重新打开该仓库正在运行的手动 CI"
                  : originalRepository?.enabled === false
                  ? "请先启用仓库"
                  : !originalRepository?.preflight?.enabled
                    ? "请先配置并启用本地 CI"
                    : "不限时执行远端默认分支最新提交，用于验证 CI 并预热仓库级缓存"
              }
              onClick={() => { void startManualPreflight(); }}
            >{checkingManualPreflight
              ? "检查运行状态…"
              : activeManualPreflightRunId
                ? "查看运行中的 CI"
                : startingPreflight ? "启动中…" : "执行 CI / 预热缓存"}</button>
          ) : undefined}
          onIdChange={setDraftId}
          onChange={setDraftDocument}
        />
      )}
      {creating ? (
        <section className="section-card repository-workspace-manager">
          <div className="section-title-row"><div><h2>基础仓库状态</h2><p>保存仓库配置后才能初始化基础 Git 仓库。</p></div></div>
          <div className="repository-workspace-empty">当前仓库尚未保存。</div>
        </section>
      ) : (
        <RepositoryWorkspaceManager
          configuredRepositories={props.document.repositories}
          draftRepositories={activeDocument.repositories}
          repositoryIds={detailId ? [detailId] : []}
          onOpenRun={(runId) => {
            if (dirty) {
              props.onError("请先保存或取消当前仓库修改，再打开 Agent 运行");
              return;
            }
            props.onOpenRun(runId);
          }}
        />
      )}
      <AgentActionConfirmationDialog
        model={confirmation}
        busy={saving}
        onCancel={() => { if (!saving) setPendingAction(null); }}
        onConfirm={confirmPendingAction}
      />
      {selectedPreflightRunId && (
        <PreflightRunDetailDrawer
          key={selectedPreflightRunId}
          runId={selectedPreflightRunId}
          depth={0}
          onClose={() => {
            setSelectedPreflightRunId(null);
            if (detailId) {
              void findActiveManualPreflight(detailId)
                .then(setActiveManualPreflightRunId)
                .catch(() => undefined);
            }
          }}
        />
      )}
    </div>
  );
}

function SkillDocumentDrawer(props: {
  state: SkillDocumentEditorState;
  loading: boolean;
  saving: boolean;
  error: string;
  onChange: (state: SkillDocumentEditorState) => void;
  onClose: () => void;
  onSave: () => void;
}) {
  const editing = props.state.mode === "edit";
  return createPortal(
    <div className="run-drawer-layer">
      <button
        className="run-drawer-backdrop"
        type="button"
        aria-label="关闭 Skill 编辑器"
        disabled={props.saving}
        onClick={props.onClose}
      />
      <aside className="run-drawer skill-document-drawer" role="dialog" aria-modal="true" aria-label={editing ? "编辑 Skill" : "新建 Skill"}>
        <header className="run-drawer-head">
          <div>
            <span className="eyebrow">CODEX SKILL</span>
            <h2>{editing ? props.state.name || "编辑 Skill" : "新建 Skill"}</h2>
            <p>{editing ? `./skills/${props.state.directory ?? ""}/SKILL.md` : "创建受 Teamwork 管理的 SKILL.md"}</p>
          </div>
          <div className="run-drawer-actions">
            <button className="button secondary" type="button" disabled={props.saving} onClick={props.onClose}>取消</button>
            <button className="button primary" type="button" disabled={props.loading || props.saving} onClick={props.onSave}>
              {props.saving ? "保存中…" : editing ? "保存 Skill" : "创建 Skill"}
            </button>
            <button className="run-drawer-close" type="button" aria-label="关闭" disabled={props.saving} onClick={props.onClose}>×</button>
          </div>
        </header>
        <div className="run-drawer-body skill-document-body">
          {props.error && <div className="alert error skill-editor-alert"><span>{props.error}</span></div>}
          {props.loading ? (
            <div className="loading-screen skill-editor-loading"><span className="spinner" />正在读取 SKILL.md…</div>
          ) : (
            <section className="section-card skill-document-form">
              <div className="section-title-row">
                <div>
                  <h2>技能说明</h2>
                  <p>描述用于 Codex 发现和匹配 Skill；操作说明会在 Skill 被使用时作为完整指令读取。</p>
                </div>
              </div>
              <SkillDocumentFields state={props.state} onChange={props.onChange} />
            </section>
          )}
        </div>
      </aside>
    </div>,
    document.body,
  );
}

function SkillsEditor(props: {
  document: ConfigDocument;
  onChange: (document: ConfigDocument) => void;
  idDraft: SkillIdDraft | null;
  idError: string;
  onIdChange: (draft: SkillIdDraft) => void;
  onIdBlur: () => void;
}) {
  const [directories, setDirectories] = useState<ManagedSkillDirectory[]>([]);
  const [inspected, setInspected] = useState<Record<string, ManagedSkillDirectory>>({});
  const [uploading, setUploading] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [skillEditor, setSkillEditor] = useState<SkillDocumentEditorState | null>(null);
  const [skillEditorLoading, setSkillEditorLoading] = useState(false);
  const [skillEditorSaving, setSkillEditorSaving] = useState(false);
  const [skillEditorError, setSkillEditorError] = useState("");
  useUpdateGuard(!!skillEditor, uploading || skillEditorLoading || skillEditorSaving);
  const skillEntries = Object.entries(props.document.skills);
  const skillSignature = JSON.stringify(skillEntries.map(([id, skill]) => [id, skill.path]));

  const loadDirectories = useCallback(async () => {
    try {
      setDirectories(await api<ManagedSkillDirectory[]>("/api/skill-directories"));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "读取 Skill 目录失败");
    }
  }, []);

  useEffect(() => { void loadDirectories(); }, [loadDirectories]);
  useEffect(() => {
    let cancelled = false;
    async function inspectConfiguredSkills() {
      const results = await Promise.all(skillEntries.map(async ([id, skill]) => {
        try {
          const metadata = await inspectSkillDirectory(skill.path);
          return [id, metadata] as const;
        } catch (reason) {
          return [id, {
            path: skill.path,
            name: id,
            description: "",
            valid: false,
            managed: false,
            editable: false,
            error: reason instanceof Error ? reason.message : "Skill 路径检查失败",
          }] as const;
        }
      }));
      if (!cancelled) setInspected(Object.fromEntries(results));
    }
    void inspectConfiguredSkills();
    return () => { cancelled = true; };
  }, [skillSignature]);

  function addSkill(skill?: ManagedSkillDirectory) {
    const id = uniqueSkillId(props.document.skills, skill?.name);
    const value: Skill = { path: skill?.path ?? `./skills/${id}` };
    props.onChange({
      ...props.document,
      skills: { ...props.document.skills, [id]: value },
    });
  }

  function startCreatingSkill() {
    setSkillEditorError("");
    setSkillEditorLoading(false);
    setSkillEditor(newSkillDocument(props.document.skills));
  }

  async function startEditingSkill(configId: string, metadata: ManagedSkillDirectory) {
    if (!metadata.directory || !metadata.editable) return;
    const directory = metadata.directory;
    setSkillEditorError("");
    setSkillEditorLoading(true);
    setSkillEditor({
      mode: "edit",
      configId,
      directory,
      name: metadata.name,
      description: metadata.description,
      body: "",
    });
    try {
      const loaded = await loadManagedSkill(directory);
      setSkillEditor((current) => (
        current?.mode === "edit" && current.directory === directory
          ? {
              ...current,
              name: loaded.name,
              description: loaded.description,
              body: loaded.body,
            }
          : current
      ));
    } catch (reason) {
      setSkillEditorError(reason instanceof Error ? reason.message : "读取 SKILL.md 失败");
    } finally {
      setSkillEditorLoading(false);
    }
  }

  async function saveSkillDocument() {
    if (!skillEditor) return;
    const configId = skillEditor.configId.trim();
    setSkillEditorSaving(true);
    setSkillEditorError("");
    setMessage("");
    setError("");
    try {
      const saved = await saveSkillFile(skillEditor, props.document.skills);
      if (skillEditor.mode === "create") {
        props.onChange({
          ...props.document,
          skills: {
            ...props.document.skills,
            [configId]: { path: saved.path },
          },
        });
        setMessage(`已创建 ${saved.name} 并加入配置草稿，请点击右上角“保存配置”完成注册。`);
      } else {
        if (configId) {
          setInspected((current) => ({ ...current, [configId]: saved }));
        }
        setMessage(`已保存 Skill 内容：${saved.name}`);
      }
      setSkillEditor(null);
      await loadDirectories();
    } catch (reason) {
      setSkillEditorError(reason instanceof Error ? reason.message : "保存 SKILL.md 失败");
    } finally {
      setSkillEditorSaving(false);
    }
  }

  async function importDirectory(files: File[]) {
    if (files.length === 0) return;
    setUploading(true);
    setMessage("");
    setError("");
    try {
      const imported = await uploadSkillDirectory(files);
      addSkill(imported);
      setMessage(`已导入并加入配置：${imported.name}`);
      await loadDirectories();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "导入 Skill 文件夹失败");
    } finally {
      setUploading(false);
    }
  }

  const configuredPaths = new Set(skillEntries.map(([, skill]) => skill.path));
  const availableDirectories = directories.filter((item) => !configuredPaths.has(item.path));

  return (
    <div className="page-stack">
      <section className="section-card">
        <div className="section-title-row">
          <div>
            <h2>Codex Skill</h2>
            <p>注册包含 SKILL.md 的技能目录；每个 Agent 再独立选择允许装载的 Skill。</p>
          </div>
          <div className="button-group">
            <button className="button primary" type="button" onClick={startCreatingSkill}>+ 新建 Skill</button>
            <button className="button secondary" type="button" onClick={() => addSkill()}>配置已有目录</button>
            <SkillDirectoryPicker disabled={uploading} onSelect={importDirectory}
              label={uploading ? "正在导入…" : "从电脑导入文件夹"} />
          </div>
        </div>
        <div className="agent-workspace-note">
          <strong>原生 Skill 装载</strong>
          <span>Codex 会看见 SKILL.md 中的 name 和 description，并据此发现、匹配 Skill；命中后再读取 Markdown 正文和配套资源。scripts、references、assets 等子目录会完整保留。</span>
        </div>
        {message && <p className="inline-message success-text skill-message">{message}</p>}
        {error && <p className="inline-message error-text skill-message">{error}</p>}
        <div className="card-list compact">
          {skillEntries.map(([id, skill]) => {
            const metadata = inspected[id];
            const draft = props.idDraft?.id === id ? props.idDraft : null;
            return (
              <article className="sub-card skill-card" key={id}>
                <div className="sub-card-head">
                  <div className="skill-heading">
                    <label className="field">
                      <span>配置 ID</span>
                      <input className="mono" value={draft?.value ?? id}
                        aria-invalid={!!draft && !!props.idError}
                        onChange={(event) => props.onIdChange({ id, value: event.target.value })}
                        onBlur={props.onIdBlur} />
                      {draft && props.idError && <small className="error-text" role="alert">{props.idError}</small>}
                    </label>
                    {metadata && (
                      <div className={`skill-metadata ${metadata.valid ? "valid" : "invalid"}`}>
                        <strong>{metadata.valid ? metadata.name : "校验失败"}</strong>
                        <span>{metadata.valid ? metadata.description : metadata.error}</span>
                      </div>
                    )}
                  </div>
                  <div className="button-group skill-card-actions">
                    {metadata?.editable && metadata.directory && (
                      <button className="button secondary compact" type="button" onClick={() => { void startEditingSkill(id, metadata); }}>编辑内容</button>
                    )}
                    {metadata?.valid && !metadata.editable && (
                      <span className="skill-readonly-badge">外部目录只读</span>
                    )}
                    <button className="icon-button danger" type="button" onClick={() => {
                      const skills = { ...props.document.skills };
                      delete skills[id];
                      props.onChange({ ...updateSkillReferences(props.document, id), skills });
                    }}>×</button>
                  </div>
                </div>
                <Field
                  label="Skill 文件夹路径"
                  value={skill.path}
                  onChange={(path) => props.onChange({
                    ...props.document,
                    skills: { ...props.document.skills, [id]: { path } },
                  })}
                  placeholder="./skills/my-skill"
                  help="相对路径以 config.yaml 所在目录为基准，也可以填写服务端绝对路径"
                />
              </article>
            );
          })}
          {skillEntries.length === 0 && (
            <div className="empty-config-state">
              <strong>还没有配置 Skill</strong>
              <p>可以直接新建 SKILL.md、从电脑导入完整 Skill 文件夹，或配置服务端已有目录。只有加入配置并被 Agent 选中后才会装载。</p>
            </div>
          )}
        </div>
      </section>
      {availableDirectories.length > 0 && (
        <section className="section-card">
          <div className="section-title-row"><div><h2>已导入但未配置</h2><p>这些目录保留在 `./skills/`，可以重新加入当前配置。</p></div></div>
          <div className="managed-skill-list">
            {availableDirectories.map((skill) => (
              <div className={`managed-skill ${skill.valid ? "" : "invalid"}`} key={skill.path}>
                <div><strong>{skill.name}</strong><span>{skill.valid ? skill.description : skill.error}</span><code>{skill.path}</code></div>
                <div className="button-group">
                  {skill.valid && skill.editable && skill.directory && (
                    <button className="button secondary compact" type="button" onClick={() => { void startEditingSkill("", skill); }}>编辑内容</button>
                  )}
                  <button className="button secondary compact" type="button" disabled={!skill.valid} onClick={() => addSkill(skill)}>加入配置</button>
                </div>
              </div>
            ))}
          </div>
        </section>
      )}
      {skillEditor && (
        <SkillDocumentDrawer
          state={skillEditor}
          loading={skillEditorLoading}
          saving={skillEditorSaving}
          error={skillEditorError}
          onChange={setSkillEditor}
          onClose={() => { if (!skillEditorSaving) setSkillEditor(null); }}
          onSave={() => { void saveSkillDocument(); }}
        />
      )}
    </div>
  );
}

function AgentPromptSettings(props: {
  savedEnvironment?: EnvironmentMap;
  agent: Agent;
  globals: EnvironmentMap;
  protectedNames: ReadonlySet<string>;
  editing: boolean;
  onChange: (patch: Partial<Agent>) => void;
}) {
  const { agent } = props;
  const promptSource = agent.prompt_file != null ? "file" : "inline";
  const [names, setNames] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);
  const refresh = useCallback(() => setVersion((value) => value + 1), []);

  // 编辑器外修改同一路径的文件后，回到页面或刷新列表都能重新识别。
  useEffect(() => {
    if (promptSource !== "file") return;
    window.addEventListener("focus", refresh);
    return () => window.removeEventListener("focus", refresh);
  }, [promptSource, refresh]);

  // 同一文件刷新时保留现有输入框，避免窗口重新获得焦点时打断输入。
  useEffect(() => {
    setNames([]);
    setError("");
  }, [agent.prompt_file, agent.prompt]);

  useEffect(() => {
    if (!agent.prompt_file && !agent.prompt) return;
    // 输入停顿后才解析，切换来源时废弃前一次请求，避免旧变量覆盖新模板。
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const result = await api<{ names: string[] }>("/api/prompts/variables", {
          method: "POST",
          body: JSON.stringify(agent.prompt_file != null
            ? { prompt_file: agent.prompt_file }
            : { template: agent.prompt }),
          signal: controller.signal,
        });
        if (!controller.signal.aborted) {
          setNames(result.names);
          setError("");
        }
      } catch (reason) {
        if (!controller.signal.aborted) {
          setNames([]);
          setError(reason instanceof Error ? reason.message : "请检查模板内容");
        }
      }
    }, 200);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [agent.prompt_file, agent.prompt, version, props.editing]);

  return (
    <>
      <div className="prompt-editor">
        <div className="prompt-toolbar">
          <div className="prompt-source-picker">
            <span>Prompt 来源</span>
            <SelectControl
              value={promptSource}
              ariaLabel="Prompt 来源"
              onChange={(value) => props.onChange(value === "file"
                ? { prompt_file: "./prompts/agent.md", prompt: undefined }
                : { prompt: "请处理当前 MR / PR。", prompt_file: undefined })}
              options={[
                { value: "file", label: "文件" },
                { value: "inline", label: "内联模板" },
              ]}
            />
          </div>
          <code>{"支持 {{ NAME }}、{% if %} 和 ${{NAME}}，自动识别模板变量"}</code>
        </div>
        {promptSource === "file" ? (
          <PromptFilePicker
            value={agent.prompt_file ?? ""}
            onChange={(prompt_file) => props.onChange({ prompt_file })}
            onRefresh={refresh}
          />
        ) : (
          <textarea value={agent.prompt ?? ""} onChange={(event) => props.onChange({ prompt: event.target.value })} rows={8} />
        )}
      </div>
      <div className="toggle-grid">
        <Toggle label="跳过 Git 仓库检查" checked={agent.skip_git_repo_check ?? false} onChange={(skip_git_repo_check) => props.onChange({ skip_git_repo_check })} />
      </div>
      <EnvironmentEditor
        key={props.editing ? "draft" : "saved"}
        compact
        prompt={{ names, globals: props.globals, saved: props.savedEnvironment, error }}
        title="Agent 环境变量"
        description="Agent 环境变量覆盖全局默认，仓库公共变量和仓库内 Agent 独立变量可依次覆盖同名项。来自 Prompt 的空行仅供填写，留空不保存。"
        value={agent.environment ?? {}}
        protectedNames={props.protectedNames}
        onChange={(environment) => props.onChange({ environment: agentEnvironmentDraft(environment, props.savedEnvironment) })}
      />
    </>
  );
}

function AgentsEditor(props: {
  savedEnvironment?: EnvironmentMap;
  editing: boolean;
  document: ConfigDocument;
  codexOptions: CodexRuntimeOptions;
  onChange: (document: ConfigDocument) => void;
  visibleNames?: string[];
  showOverview?: boolean;
  allowDelete?: boolean;
  onRename?: (name: string) => void;
}) {
  const allNames = Object.keys(props.document.agents);
  const names = props.visibleNames ?? allNames;
  const protectedNames = providerCredentialNames(props.document);
  const inheritedModel = effectiveInheritedModel(props.document, props.codexOptions);
  function update(name: string, patch: Partial<Agent>) {
    props.onChange({ ...props.document, agents: { ...props.document.agents, [name]: { ...props.document.agents[name], ...patch } } });
  }
  function rename(name: string, nextName: string): boolean {
    if (!nextName || (nextName !== name && props.document.agents[nextName])) return false;
    const agents = Object.fromEntries(
      Object.entries(props.document.agents).map(([key, value]) => [
        key === name ? nextName : key,
        {
          ...value,
          allowed_sub_agents: value.allowed_sub_agents?.map((item) => item === name ? nextName : item),
        },
      ]),
    );
    const rules = props.document.rules.map((rule) => ({
      ...rule,
      agents: rule.agents.map((item) => item === name ? nextName : item),
    }));
    props.onChange({ ...props.document, agents, rules });
    props.onRename?.(nextName);
    return true;
  }
  return (
    <section className={`section-card ${props.showOverview === false ? "agent-detail-form" : ""}`}>
      {props.showOverview !== false && <div className="section-title-row">
        <div><h2>Agent</h2><p>每个 Agent 可独立选择模型 Provider，也可以继承全局默认模型。</p></div>
        <button className="button primary" onClick={() => {
          let index = allNames.length + 1;
          let name = `agent-${index}`;
          while (props.document.agents[name]) name = `agent-${++index}`;
          props.onChange({ ...props.document, agents: { ...props.document.agents, [name]: createEmptyAgent() } });
        }}>+ 添加 Agent</button>
      </div>}
      {props.showOverview !== false && <div className="agent-workspace-note">
        <strong>每次运行使用独立 Git 工作区</strong>
        <span>Agent 本身不绑定固定目录；仓库配置目录只作基础仓库。可写 Agent 使用自带 .git 的独立 clone，只读 Agent 使用轻量 linked worktree；不同分支可以并发，声明“本地仓库写操作”后同一源分支会串行。sub-agent 是否复用父 Agent 当前工作区，由触发规则中的“继承当前工作区”决定。</span>
      </div>}
      <div className="card-list">
        {names.map((name) => {
          const agent = props.document.agents[name];
          const globalDefault = activeTemporaryModel(props.document) ?? props.document.runtime.default_model ?? { provider: "codex-cli" };
          const selectedProviderId = agent.model_provider ?? globalDefault.provider;
          const selectedProvider = props.document.model_providers[selectedProviderId];
          const selectedProviderModel = resolvedProviderModel(
            props.document,
            props.codexOptions,
            selectedProviderId,
            agent.model ?? (agent.model_provider ? undefined : globalDefault.model),
          );
          const selectedProviderFallbackModel = resolvedProviderModel(
            props.document,
            props.codexOptions,
            selectedProviderId,
          ).model;
          const agentModel = selectedProviderModel.model || inheritedModel.value;
          const agentSupportsReasoning = modelSupportsReasoningEffort(selectedProvider, agentModel);
          const inheritedReasoning = runtimeInheritedSetting(
            props.document,
            props.codexOptions,
            "model_reasoning_effort",
            agentModel,
            agent.sandbox,
            selectedProvider,
          );
          const inheritedFastMode = runtimeInheritedSetting(
            props.document,
            props.codexOptions,
            "fast_mode",
            agentModel,
            agent.sandbox,
            selectedProvider,
          );
          const inheritedVerbosity = runtimeInheritedSetting(
            props.document,
            props.codexOptions,
            "model_verbosity",
            agentModel,
            agent.sandbox,
            selectedProvider,
          );
          const inheritedPersonality = runtimeInheritedSetting(
            props.document,
            props.codexOptions,
            "personality",
            agentModel,
            agent.sandbox,
            selectedProvider,
          );
          const inheritedWebSearch = runtimeInheritedSetting(
            props.document,
            props.codexOptions,
            "web_search",
            agentModel,
            agent.sandbox,
            selectedProvider,
          );
          const writeScopes = agent.write_scopes ?? [];
          const subAgentOptions = allNames
            .filter((item) => item !== name)
            .map((item) => {
              const candidate = props.document.agents[item];
              return {
                value: item,
                label: item,
                description: `${candidate.sandbox ?? "read-only"} · ${candidate.prompt_file ? "文件 Prompt" : "内联 Prompt"}`,
              };
            });
          return (
            <article className="sub-card" key={name}>
              <div className="sub-card-head">
                <div className="agent-name"><span className="eyebrow">CODEX AGENT</span><CommitField label="Agent 名称" value={name} onCommit={(nextName) => rename(name, nextName)} /></div>
                {props.allowDelete !== false && <button className="icon-button danger" onClick={() => {
                  const agents = { ...props.document.agents };
                  delete agents[name];
                  const cleanedAgents = Object.fromEntries(
                    Object.entries(agents).map(([agentName, value]) => [
                      agentName,
                      {
                        ...value,
                        allowed_sub_agents: value.allowed_sub_agents?.filter((item) => item !== name),
                      },
                    ]),
                  );
                  const rules = props.document.rules.map((rule) => ({
                    ...rule,
                    agents: rule.agents.filter((item) => item !== name),
                  }));
                  props.onChange({ ...props.document, agents: cleanedAgents, rules });
                }}>×</button>}
              </div>
              <div className="form-grid three">
                <SelectField
                  label="模型 Provider"
                  value={agent.model_provider ?? ""}
                  onChange={(model_provider) => update(name, {
                    model_provider: model_provider || undefined,
                    model: undefined,
                    model_reasoning_effort: undefined,
                  })}
                  options={[
                    {
                      value: "",
                      label: agentModelDisplay(props.document, props.codexOptions, {}),
                    },
                    ...Object.entries(props.document.model_providers).map(([id, provider]) => ({
                      value: id,
                      label: `${provider.display_name}${provider.enabled === false ? "（已停用）" : ""}`,
                    })),
                  ]}
                  help={agentModelDisplay(props.document, props.codexOptions, agent)}
                />
                {agent.model_provider ? (
                  <ModelField
                    id={`agent-models-${name.replace(/[^A-Za-z0-9_-]/g, "-")}`}
                    label="模型（可选）"
                    value={agent.model ?? ""}
                    placeholder={selectedProviderModel.defaultLabel}
                    models={selectedProviderModel.models}
                    onChange={(model) => update(name, {
                      model: model || undefined,
                      model_reasoning_effort: modelSupportsReasoningEffort(
                        selectedProvider,
                        model || selectedProviderFallbackModel,
                      )
                        ? agent.model_reasoning_effort
                        : undefined,
                    })}
                    help={agentModelDisplay(props.document, props.codexOptions, agent)}
                  />
                ) : (
                  <Field
                    label="当前有效模型"
                    value={agentModelDisplay(props.document, props.codexOptions, agent)}
                    onChange={() => undefined}
                    disabled
                    help="未指定模型时始终继承全局默认 Provider 与模型"
                  />
                )}
                <ContextWindowField
                  value={agent.context_window_tokens}
                  inherited={inheritedAgentWindow(props.document, agent)}
                  onChange={(context_window_tokens) => update(name, { context_window_tokens })}
                />
                <SelectField
                  label="本地文件权限（Sandbox）"
                  value={agent.sandbox ?? "read-only"}
                  onChange={(value) => {
                    const sandbox = value as Agent["sandbox"];
                    const nextScopes = sandbox === "read-only"
                      ? writeScopes.filter((scope) => scope !== "workspace")
                      : Array.from(new Set([...writeScopes, "workspace"]));
                    update(name, {
                      sandbox,
                      home_mode: sandbox === "read-only" ? "inherit" : agent.home_mode ?? "inherit",
                      write_scopes: nextScopes as Agent["write_scopes"],
                      network_access: sandbox === "danger-full-access"
                        ? true
                        : sandbox === "read-only" || agent.sandbox === "danger-full-access"
                          ? false
                          : agent.network_access ?? false,
                      network_domains: sandbox === "workspace-write" ? agent.network_domains ?? [] : [],
                    });
                  }}
                  options={[
                    { value: "read-only", label: "只读：不能修改本地文件" },
                    { value: "workspace-write", label: "工作区可写：可修改仓库文件和独立 .git" },
                    { value: "danger-full-access", label: "完全访问：绕过受限外层沙盒（高风险）" },
                  ]}
                  help="可写模式放行本次独立 clone（含 .git）和系统临时目录，基础仓库不在可写范围；切换时会自动启用“本地仓库写操作”"
                />
                <SelectField
                  label="HOME 目录"
                  value={agent.home_mode ?? "inherit"}
                  disabled={agent.sandbox === "read-only"}
                  onChange={(homeMode) => update(name, { home_mode: homeMode as Agent["home_mode"] })}
                  options={[
                    { value: "inherit", label: "继承系统 HOME" },
                    { value: "temporary", label: "每次运行使用临时 HOME" },
                  ]}
                  help={agent.sandbox === "read-only"
                    ? "只读沙箱不能提供可写的临时 HOME"
                    : agent.home_mode === "temporary"
                      ? "缓存与用户级配置写入本次运行目录，结束后清理"
                      : "命令继续直接使用启动服务用户的 HOME"}
                />
                <Field label={agent.builtin_kind === "ci_failure_diagnosis" ? "诊断总超时（秒）" : "作为子 Agent 的总超时（秒）"} type="number" value={agent.timeout_seconds ?? 1200} onChange={(value) => update(name, { timeout_seconds: Number(value) })} help="用于 CI 失败诊断或作为子 Agent 时，此值是总时限；作为普通主 Agent 运行时无固定总时限，仍受无进展超时约束；等待子 Agent 或受控 CI 时单独计时。" />
                <Field label="无进展超时（秒，可选）" type="number" value={agent.idle_timeout_seconds ?? ""} placeholder={`继承运行时默认 ${String(props.document.runtime.agent_idle_timeout_seconds ?? 300)}`} onChange={(value) => update(name, { idle_timeout_seconds: value ? Number(value) : undefined })} />
                <Field label="模型与工具交互轮数上限（可选）" type="number" value={agent.max_tool_rounds ?? ""} placeholder={`继承全局 ${String(props.document.runtime.max_tool_rounds ?? 256)} 轮`} onChange={(value) => update(name, { max_tool_rounds: value ? Number(value) : undefined })} help={`当前有效：${agent.max_tool_rounds ?? props.document.runtime.max_tool_rounds ?? 256} 轮 · ${agent.max_tool_rounds == null ? "继承全局" : "此 Agent 显式配置"}；根 Agent 和子 Agent 独立计数。仅用于自研模型模式，留空继承。`} />
                <Field label="此 Agent 并发数（可选）" type="number" value={agent.max_concurrent_runs ?? ""} placeholder="留空表示不额外限制" onChange={(value) => update(name, { max_concurrent_runs: value ? Number(value) : undefined })} help="根 Agent 与同名 sub-agent 共同计数，仍受全局和运行时总额度限制" />
                <Field label="输出 Schema（可选）" value={agent.output_schema ?? ""} onChange={(output_schema) => update(name, { output_schema: output_schema || undefined })} />
              </div>
              <ModelFallbackEditor
                document={props.document}
                codexOptions={props.codexOptions}
                value={agent.model_fallbacks ?? []}
                agentReasoningEffort={agent.model_reasoning_effort}
                onChange={(model_fallbacks) => update(name, { model_fallbacks })}
                idPrefix={`agent-model-fallback-${name.replace(/[^A-Za-z0-9_-]/g, "-")}`}
                title="Agent 级模型回退链"
                description="主模型不可用时先按这里的顺序尝试，全部失败后再进入全局默认模型和全局回退链。"
              />
              {props.showOverview === false && (
                <div className="agent-workspace-note">
                  <strong>当前继承值</strong>
                  <span>选择框会显示运行时默认解析到的具体值；无法可靠确定时显示 UNK。仓库 `.codex/config.toml` 仍可能让实际运行值随仓库变化。</span>
                </div>
              )}
              <div className="form-grid three agent-runtime-overrides">
                <SelectField
                  label="推理强度（可选）"
                  value={agentSupportsReasoning ? agent.model_reasoning_effort ?? "" : ""}
                  disabled={!agentSupportsReasoning}
                  onChange={(value) => update(name, { model_reasoning_effort: value || undefined })}
                  options={agentSupportsReasoning ? [
                    {
                      value: "",
                      label: agentInheritanceLabel(
                        "model_reasoning_effort",
                        inheritedReasoning,
                      ),
                    },
                    ...reasoningLevelsForProvider(
                      props.codexOptions,
                      selectedProvider,
                      agentModel,
                      agent.model_reasoning_effort,
                    ).map((value) => ({ value, label: value })),
                  ] : [{ value: "", label: "不适用（非 GPT 模型）" }]}
                />
                <SelectField
                  label="快速模式（可选）"
                  value={agent.fast_mode ?? "inherit"}
                  onChange={(value) => update(name, { fast_mode: value as Agent["fast_mode"] })}
                  options={[
                    {
                      value: "inherit",
                      label: agentInheritanceLabel("fast_mode", inheritedFastMode),
                    },
                    { value: "standard", label: "标准模式" },
                    { value: "fast", label: "快速模式" },
                  ]}
                />
                <SelectField
                  label="输出详细度（可选）"
                  value={agent.model_verbosity ?? ""}
                  onChange={(value) => update(name, { model_verbosity: value ? value as Agent["model_verbosity"] : undefined })}
                  options={[
                    {
                      value: "",
                      label: agentInheritanceLabel("model_verbosity", inheritedVerbosity),
                    },
                    { value: "low", label: "低" },
                    { value: "medium", label: "中" },
                    { value: "high", label: "高" },
                  ]}
                />
                <SelectField
                  label="交互风格（可选）"
                  value={agent.personality ?? ""}
                  onChange={(value) => update(name, { personality: value ? value as Agent["personality"] : undefined })}
                  options={[
                    {
                      value: "",
                      label: agentInheritanceLabel("personality", inheritedPersonality),
                    },
                    { value: "none", label: "无预设" },
                    { value: "friendly", label: "友好" },
                    { value: "pragmatic", label: "务实" },
                  ]}
                />
                <SelectField
                  label="联网搜索（可选）"
                  value={agent.web_search ?? ""}
                  onChange={(value) => update(name, { web_search: value ? value as Agent["web_search"] : undefined })}
                  options={[
                    {
                      value: "",
                      label: agentInheritanceLabel("web_search", inheritedWebSearch),
                    },
                    { value: "disabled", label: "禁用" },
                    { value: "cached", label: "缓存搜索" },
                    { value: "live", label: "实时搜索" },
                  ]}
                />
              </div>
              <section className="network-permission-section">
                <div className="network-permission-head">
                  <div>
                    <strong>命令联网权限</strong>
                    <p>控制 shell、gh、glab 等命令访问网络，与上面的联网搜索设置相互独立。</p>
                  </div>
                  <Toggle
                    label={agent.sandbox === "danger-full-access" ? "网络不受沙箱限制" : "允许命令联网"}
                    checked={agent.sandbox === "danger-full-access" || (agent.network_access ?? false)}
                    disabled={agent.sandbox !== "workspace-write"}
                    onChange={(network_access) => update(name, {
                      network_access,
                      network_domains: network_access ? agent.network_domains ?? [] : [],
                    })}
                  />
                </div>
                {agent.sandbox === "workspace-write" && agent.network_access ? (
                  <NetworkDomainsField
                    value={agent.network_domains ?? []}
                    onChange={(network_domains) => update(name, { network_domains })}
                  />
                ) : (
                  <p className="network-permission-state">
                    {agent.sandbox === "read-only"
                      ? "只读沙箱不支持通过本配置开放命令联网。"
                      : agent.sandbox === "danger-full-access"
                        ? "完全访问模式本身允许联网，域名白名单无法形成可靠隔离。"
                        : "命令联网已关闭。"}
                  </p>
                )}
                <p className="network-credential-note">
                  Provider Token 默认进入 Agent 进程，gh / glab 会优先使用当前仓库解析出的 Token；关闭“进程”后才回退到系统钥匙串或各自 CLI 登录态。
                </p>
              </section>
              <section className="network-permission-section">
                <div className="network-permission-head">
                  <div>
                    <strong>按源版本托管顶层评论</strong>
                    <p>目标分支变化时更新当前评论；源分支有新提交或 force-push 时追加评论。GitLab 的每次审批变化触发审核时也会追加评论。</p>
                  </div>
                  <div className="managed-comment-toggles">
                    <Toggle
                      label="启用托管顶层评论"
                      checked={agent.managed_comment ?? false}
                      onChange={(managed_comment) => update(name, {
                        managed_comment,
                        managed_comment_slot: managed_comment
                          ? agent.managed_comment_slot ?? crypto.randomUUID()
                          : agent.managed_comment_slot,
                        write_scopes: managed_comment
                          ? Array.from(new Set([...writeScopes, "change_request"])) as Agent["write_scopes"]
                          : writeScopes,
                      })}
                    />
                    <div className="managed-comment-signature-controls">
                      <Toggle
                        label="附加模型签名"
                        checked={agent.managed_comment_model_signature ?? false}
                        disabled={!(agent.managed_comment ?? false)}
                        onChange={(managed_comment_model_signature) => update(name, { managed_comment_model_signature })}
                      />
                      <SelectControl
                        ariaLabel="模型签名语言"
                        className="managed-comment-language"
                        value={agent.managed_comment_model_signature_language ?? "zh"}
                        disabled={!agent.managed_comment || !agent.managed_comment_model_signature}
                        onChange={(language) => update(name, {
                          managed_comment_model_signature_language: language as Agent["managed_comment_model_signature_language"],
                        })}
                        options={[
                          { value: "zh", label: "中文" },
                          { value: "en", label: "English" },
                          { value: "bilingual", label: "双语" },
                        ]}
                      />
                    </div>
                  </div>
                </div>
                <p className="network-permission-state">
                  开启后，最终顶层评论必须调用 <code>publish_comment</code> 工具进行发布或更新；模型签名由服务端根据本轮运行快照自动追加。关闭不会删除历史评论。人工删除远端评论后，只有下次实际发布时才会重新创建。
                </p>
              </section>
              <div className="permissions-grid">
                <ChoiceCards
                  title="写操作声明"
                  description="用于申请串行资源锁和记录权限边界，不等同于平台账号授权。"
                  values={writeScopes}
                  options={[
                    { value: "change_request", label: "MR / PR 写操作", description: "评论、标签、审批或合并时锁定当前变更请求" },
                    { value: "workspace", label: "本地仓库写操作", description: "修改、提交或推送时锁定当前仓库的 MR / PR 源分支" },
                  ]}
                  onChange={(values) => {
                    const hasWorkspace = values.includes("workspace");
                    const hasChangeRequest = values.includes("change_request");
                    update(name, {
                      write_scopes: values as Agent["write_scopes"],
                      managed_comment: hasChangeRequest
                        ? agent.managed_comment ?? false
                        : false,
                      sandbox: hasWorkspace
                        ? agent.sandbox === "danger-full-access" ? "danger-full-access" : "workspace-write"
                        : "read-only",
                      home_mode: hasWorkspace ? agent.home_mode ?? "inherit" : "inherit",
                      network_access: hasWorkspace ? agent.network_access ?? false : false,
                      network_domains: hasWorkspace ? agent.network_domains ?? [] : [],
                    });
                  }}
                />
                <ChoiceCards
                  title="允许调用的 sub-agent"
                  description="只是授予 invoke_agent 委托权限，不会自动运行；sub-agent 使用自己的 Skill 配置。"
                  values={agent.allowed_sub_agents ?? []}
                  options={subAgentOptions}
                  emptyText="暂无其他 Agent。请先创建另一个 Agent，再回来授予调用权限。"
                  onChange={(allowed_sub_agents) => update(name, { allowed_sub_agents })}
                />
              </div>
              <div className="agent-skill-section">
                <SkillPolicyPicker
                  key={String(props.editing)}
                  title="Agent Skill 策略"
                  description="默认与仓库策略取交集。仓库为本 Agent 单独配置时，以独立配置为准。子 Agent 使用自己的策略。"
                  policy={agent.skills ?? null}
                  skills={props.document.skills}
                  onChange={(skills) => update(name, { skills })}
                />
              </div>
              <AgentPromptSettings
                savedEnvironment={props.savedEnvironment}
                agent={agent}
                globals={props.document.environment.global}
                protectedNames={protectedNames}
                editing={props.editing}
                onChange={(patch) => update(name, patch)}
              />
              <p className="network-credential-note">
                临时 HOME 与独立 Git 工作区相互独立：运行工作区隔离仓库文件和 Git 元数据，临时 HOME 隔离 <code>~/.cache</code>、<code>~/.config</code> 等用户级写入。Codex Home 与已存在的 gh / glab / Git / SSH 登录入口会单独桥接；Provider Token 默认进入 Agent 进程并优先提供平台认证，也可以显式关闭。
              </p>
            </article>
          );
        })}
      </div>
    </section>
  );
}

function agentSandboxLabel(sandbox: Agent["sandbox"]): string {
  if (sandbox === "workspace-write") return "工作区可写";
  if (sandbox === "danger-full-access") return "完全访问";
  return "只读";
}

function agentNetworkLabel(agent: Agent): string {
  if (agent.sandbox === "danger-full-access") return "不受限制";
  if (!agent.network_access) return "关闭";
  const domainCount = agent.network_domains?.length ?? 0;
  return domainCount > 0 ? `${domainCount} 个域名` : "允许联网";
}

function agentHomeLabel(agent: Agent): string {
  return agent.home_mode === "temporary" ? "临时 HOME" : "系统 HOME";
}

function AgentsView(props: {
  document: ConfigDocument;
  revision: string;
  codexOptions: CodexRuntimeOptions;
  onSaved: (document: ConfigDocument, revision: string) => void;
  onDirtyChange: (dirty: boolean) => void;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
}) {
  const rememberListPosition = useListPosition();
  const [query, setQuery] = useState("");
  const [detailName, setDetailName] = usePageLocation<string | null>("agent", null);
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draftDocument, setDraftDocument] = useState<ConfigDocument | null>(null);
  const [draftName, setDraftName] = useState("");
  const [saving, setSaving] = useState(false);
  const [pendingAction, setPendingAction] = useState<
    { kind: "discard"; nextName: string | null } | { kind: "delete" } | null
  >(null);

  const names = useMemo(
    () => Object.keys(props.document.agents).sort((left, right) => left.localeCompare(right)),
    [props.document.agents],
  );
  const visibleNames = useMemo(() => {
    const keyword = query.trim().toLocaleLowerCase();
    return keyword
      ? names.filter((name) => name.toLocaleLowerCase().includes(keyword))
      : names;
  }, [names, query]);
  const originalAgent = detailName ? props.document.agents[detailName] : undefined;
  const draftAgent = draftDocument?.agents[draftName];
  const scheduledReferenceNames = detailName
    ? props.document.scheduled_rules
      .filter((rule) => rule.agents.includes(detailName))
      .map((rule) => rule.name)
    : [];
  const dirty = editing && Boolean(
    creating
    || draftName !== detailName
    || JSON.stringify(draftAgent) !== JSON.stringify(originalAgent),
  );

  useUpdateGuard(editing || !!pendingAction, saving);
  useLayoutEffect(() => {
    if (!editing && detailName && !originalAgent) setDetailName(null);
  }, [editing, detailName, originalAgent, setDetailName]);

  useEffect(() => {
    props.onDirtyChange(dirty);
  }, [dirty, props.onDirtyChange]);
  useEffect(() => () => props.onDirtyChange(false), [props.onDirtyChange]);

  function clearDraft() {
    props.onError("");
    setCreating(false);
    setEditing(false);
    setDraftDocument(null);
    setDraftName("");
  }

  function openDetail(name: string) {
    rememberListPosition();
    clearDraft();
    setDetailName(name);
  }

  function requestDetail(name: string | null) {
    if (dirty) {
      setPendingAction({ kind: "discard", nextName: name });
      return;
    }
    if (name) openDetail(name);
    else {
      clearDraft();
      setDetailName(null);
    }
  }

  function beginCreate() {
    rememberListPosition();
    let index = names.length + 1;
    let name = `agent-${index}`;
    while (props.document.agents[name]) name = `agent-${++index}`;
    const nextDocument = structuredClone(props.document);
    nextDocument.agents[name] = createEmptyAgent();
    setDetailName(null);
    setCreating(true);
    setEditing(true);
    setDraftName(name);
    setDraftDocument(nextDocument);
  }

  function beginEdit() {
    if (!detailName || !props.document.agents[detailName]) return;
    setCreating(false);
    setEditing(true);
    setDraftName(detailName);
    setDraftDocument(structuredClone(props.document));
  }

  function cancelEdit() {
    if (creating) {
      clearDraft();
      setDetailName(null);
      return;
    }
    clearDraft();
  }

  async function saveAgent() {
    if (!editing || !draftDocument || !draftAgent || !draftName.trim()) return;
    setSaving(true);
    props.onError("");
    try {
      const endpoint = creating
        ? "/api/config/agents"
        : `/api/config/agents/${encodeURIComponent(detailName ?? "")}`;
      const result = await api<{ revision: string; document: ConfigDocument }>(endpoint, {
        method: creating ? "POST" : "PUT",
        body: JSON.stringify({
          revision: props.revision,
          name: draftName,
          agent: draftAgent,
        }),
      });
      const normalized = normalizeDocument(result.document);
      props.onSaved(normalized, result.revision);
      setDetailName(draftName);
      clearDraft();
      props.onNotice(creating ? `Agent ${draftName} 已创建并热加载` : `Agent ${draftName} 已保存并热加载`);
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "保存 Agent 失败");
    } finally {
      setSaving(false);
    }
  }

  async function deleteAgent() {
    if (!detailName || scheduledReferenceNames.length > 0) return;
    setSaving(true);
    props.onError("");
    try {
      const result = await api<{ revision: string; document: ConfigDocument }>(
        `/api/config/agents/${encodeURIComponent(detailName)}`,
        {
          method: "DELETE",
          body: JSON.stringify({ revision: props.revision }),
        },
      );
      props.onSaved(normalizeDocument(result.document), result.revision);
      props.onNotice(`Agent ${detailName} 已删除，相关规则与 sub-agent 引用已清理`);
      setPendingAction(null);
      setDetailName(null);
      clearDraft();
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "删除 Agent 失败");
      setPendingAction(null);
    } finally {
      setSaving(false);
    }
  }

  const confirmation = useMemo<AgentActionConfirmation | null>(() => {
    if (!pendingAction) return null;
    if (pendingAction.kind === "discard") {
      return {
        title: "放弃未保存的 Agent 修改？",
        description: "当前详情中的修改尚未保存，继续后无法从页面恢复。",
        details: [
          { label: "Agent", value: draftName || detailName || "新 Agent", mono: true },
          { label: "配置版本", value: shortRevision(props.revision), mono: true },
        ],
        impactTitle: "只放弃当前草稿",
        impact: "已保存配置和正在运行的 Agent 不会受到影响。",
        confirmLabel: "放弃修改",
        dangerous: true,
      };
    }
    if (!detailName) return null;
    const ruleCount = props.document.rules.filter((rule) => rule.agents.includes(detailName)).length;
    const callerCount = Object.entries(props.document.agents).filter(
      ([name, agent]) => name !== detailName && agent.allowed_sub_agents?.includes(detailName),
    ).length;
    return {
      title: `删除 Agent ${detailName}？`,
      description: "删除后会立即保存配置并通知后台热加载。",
      details: [
        { label: "Agent", value: detailName, mono: true },
        { label: "触发规则引用", value: `${ruleCount} 条` },
        { label: "sub-agent 引用", value: `${callerCount} 个` },
      ],
      impactTitle: "同步清理名称引用",
      impact: "触发规则和其他 Agent 白名单会移除对应名称；仓库中的失败诊断引用会保留，并自动跳过诊断。内置 Agent 删除后不会自动恢复；历史运行记录保留。",
      confirmLabel: "确认删除",
      dangerous: true,
    };
  }, [detailName, draftName, pendingAction, props.document.agents, props.document.rules, props.revision]);

  function confirmPendingAction() {
    if (pendingAction?.kind === "delete") {
      void deleteAgent();
      return;
    }
    if (pendingAction?.kind === "discard") {
      const nextName = pendingAction.nextName;
      setPendingAction(null);
      if (nextName) openDetail(nextName);
      else {
        clearDraft();
        setDetailName(null);
      }
    }
  }

  const detailOpen = creating || !!originalAgent;
  if (!detailOpen) {
    return (
      <section className="section-card agent-list-page">
        <div className="section-title-row agent-list-title">
          <div>
            <h2>Agent</h2>
            <p>点击一行查看完整配置；每个 Agent 在详情页独立编辑和保存。</p>
          </div>
          <button type="button" className="button primary" onClick={beginCreate}>+ 添加 Agent</button>
        </div>
        <div className="agent-workspace-note">
          <strong>每次运行使用独立 Git 工作区</strong>
          <span>Agent 不绑定固定目录；文件权限、HOME 模式、命令联网、Skill 与 sub-agent 白名单均在各自详情中独立配置。</span>
        </div>
        <div className="agent-list-toolbar">
          <label>
            <span>搜索 Agent</span>
            <input value={query} placeholder="输入 Agent 名称…" onChange={(event) => setQuery(event.target.value)} />
          </label>
          <span>共 {names.length} 个 Agent</span>
        </div>
        <div className="agent-config-table">
          <div className="agent-config-table-head" aria-hidden="true">
            <span>Agent</span><span>Prompt / 模型</span><span>本地文件权限</span><span>命令联网</span><span>Skill</span><span>Sub-agent</span><span />
          </div>
          <div className="agent-config-items">
            {visibleNames.map((name) => {
              const agent = props.document.agents[name];
              return (
                <button type="button" className="agent-config-row" key={name} onClick={() => requestDetail(name)}>
                  <span className="agent-config-identity"><span className="agent-config-avatar" aria-hidden="true">A</span><span><strong>{name}</strong><small>{agent.builtin_kind === "ci_failure_diagnosis" ? "内置 · CI 失败诊断" : "Codex Agent"}</small></span></span>
                  <span className="agent-config-summary"><strong>{agent.prompt_file ? "文件 Prompt" : "内联 Prompt"}</strong><small>{agentModelDisplay(props.document, props.codexOptions, agent)}</small></span>
                  <span><strong>{agentSandboxLabel(agent.sandbox)}</strong><small>{agentHomeLabel(agent)}</small></span>
                  <span><strong className={agent.network_access || agent.sandbox === "danger-full-access" ? "success-text" : ""}>{agentNetworkLabel(agent)}</strong></span>
                  <span><strong>{agent.skills === "all" ? "全部" : agent.skills?.length ?? 0}</strong><small>{agent.skills === "all" ? "" : "项"}</small></span>
                  <span><strong>{agent.allowed_sub_agents?.length ?? 0}</strong><small>个</small></span>
                  <span className="agent-config-arrow" aria-hidden="true">›</span>
                </button>
              );
            })}
            {visibleNames.length === 0 && <div className="empty tall">{names.length === 0 ? "尚未配置 Agent" : "没有匹配的 Agent"}</div>}
          </div>
        </div>
      </section>
    );
  }

  const activeDocument = editing && draftDocument ? draftDocument : props.document;
  const activeName = editing ? draftName : detailName ?? "";
  return (
    <div className="agent-detail-page">
      <DetailTopbar
        kind="Agent" name={activeName}
        creating={creating} editing={editing} saving={saving} canSave={dirty}
        onBack={() => requestDetail(null)} onEdit={beginEdit} onCancel={cancelEdit} onSave={saveAgent}
      />
      <header className="agent-detail-header">
        <div className="agent-detail-heading">
          <div>
            <span className="eyebrow">{activeDocument.agents[activeName]?.builtin_kind === "ci_failure_diagnosis" ? "内置 · CI 失败诊断" : "CODEX AGENT"}</span>
            <h2>{activeName}</h2>
            <p>配置版本 {shortRevision(props.revision)} · {creating ? "尚未保存的新 Agent" : editing ? "当前修改仅保存在页面草稿" : "当前已保存配置"}</p>
            {activeDocument.agents[activeName]?.builtin_kind === "ci_failure_diagnosis" && <p>用于 CI 失败诊断时只读取日志和对应提交的源码，输出 Markdown 报告；不会运行命令、修改代码或调用其他 Agent。</p>}
          </div>
        </div>
        {!editing && (
          <div className="button-group agent-detail-actions">
            <button
              type="button"
              className="button danger"
              disabled={scheduledReferenceNames.length > 0}
              title={scheduledReferenceNames.length > 0 ? `仍被定时规则引用：${scheduledReferenceNames.join("、")}` : "删除 Agent"}
              onClick={() => setPendingAction({ kind: "delete" })}
            >删除 Agent</button>
          </div>
        )}
      </header>
      {scheduledReferenceNames.length > 0 && !creating && (
        <div className="repository-reference-warning">
          <strong>当前 Agent 不能删除</strong>
          <span>仍被定时触发规则引用：{scheduledReferenceNames.join("、")}。请先修改或删除这些定时规则。</span>
        </div>
      )}
      <fieldset className="config-editor-surface agent-detail-surface" disabled={!editing || saving}>
        <AgentsEditor
          savedEnvironment={originalAgent?.environment}
          editing={editing}
          document={activeDocument}
          codexOptions={props.codexOptions}
          visibleNames={[activeName]}
          showOverview={false}
          allowDelete={false}
          onRename={setDraftName}
          onChange={setDraftDocument}
        />
      </fieldset>
      <AgentActionConfirmationDialog
        model={confirmation}
        busy={saving}
        onCancel={() => { if (!saving) setPendingAction(null); }}
        onConfirm={confirmPendingAction}
      />
    </div>
  );
}

function JsonEditor(props: {
  value: Record<string, unknown>;
  onChange: (value: Record<string, unknown>) => void;
  label?: string;
  help?: string;
}) {
  const [text, setText] = useState(JSON.stringify(props.value, null, 2));
  const [error, setError] = useState("");
  useEffect(() => setText(JSON.stringify(props.value, null, 2)), [props.value]);
  function apply() {
    try {
      const parsed = JSON.parse(text) as Record<string, unknown>;
      props.onChange(parsed);
      setError("");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "JSON 格式错误");
    }
  }
  return (
    <label className="field json-field">
      <span>{props.label ?? "条件（JSON）"}</span>
      <textarea className="mono" rows={7} value={text} onChange={(event) => setText(event.target.value)} onBlur={apply} />
      {error ? <small className="error-text">{error}</small> : <small>{props.help ?? "字段名可使用 __contains、__gte、__in 等操作符后缀"}</small>}
    </label>
  );
}

function createEmptyRule(document: ConfigDocument, events: string[]): Rule {
  let index = document.rules.length + 1;
  let name = `rule-${index}`;
  const existingNames = new Set(document.rules.map((rule) => rule.name));
  while (existingNames.has(name)) name = `rule-${++index}`;
  return {
    name,
    events: [events[0] ?? "change_request.updated"],
    agents: Object.keys(document.agents).slice(0, 1),
    conditions: {},
    deduplicate_per_scan: false,
    deduplicate_source_branch_per_scan: false,
    deduplicate_target_branch_per_scan: false,
    inherit_workspace: false,
    run_preflight: false,
    enabled: true,
  };
}

function RulesEditor(props: {
  document: ConfigDocument;
  events: string[];
  visibleIndexes?: number[];
  showOverview?: boolean;
  allowDelete?: boolean;
  onRename?: (name: string) => void;
  onChange: (document: ConfigDocument) => void;
}) {
  const agentNames = Object.keys(props.document.agents);
  const repositoryNames = props.document.repositories.map((repository) => repository.id);
  const visibleIndexes = props.visibleIndexes ? new Set(props.visibleIndexes) : null;
  const entries = props.document.rules
    .map((rule, index) => ({ rule, index }))
    .filter(({ index }) => !visibleIndexes || visibleIndexes.has(index));

  function update(index: number, patch: Partial<Rule>) {
    const rules = [...props.document.rules];
    rules[index] = { ...rules[index], ...patch };
    props.onChange({ ...props.document, rules });
    if (patch.name !== undefined) props.onRename?.(patch.name);
  }

  function addRule() {
    const rule = createEmptyRule(props.document, props.events);
    props.onChange({ ...props.document, rules: [...props.document.rules, rule] });
  }

  return (
    <section className={`section-card ${props.showOverview === false ? "rule-detail-form" : ""}`}>
      {props.showOverview !== false && (
        <div className="section-title-row">
          <div><h2>MR / PR 触发规则</h2><p>状态变化生成事件，匹配规则后按顺序触发所选 Agent。</p></div>
          <button type="button" className="button primary" onClick={addRule}>+ 添加规则</button>
        </div>
      )}
      <div className="card-list">
        {entries.map(({ rule, index }) => (
          <article className="sub-card rule-card" key={index}>
            <div className="sub-card-head">
              <div><h3>{rule.name}</h3><p>{rule.events.length} 个事件 · {rule.agents.length} 个 Agent</p></div>
              <div className="button-group">
                <Toggle label="启用" checked={rule.enabled ?? true} onChange={(enabled) => update(index, { enabled })} />
                {props.allowDelete !== false && (
                  <button
                    type="button"
                    className="icon-button danger"
                    onClick={() => props.onChange({
                      ...props.document,
                      rules: props.document.rules.filter((_, itemIndex) => itemIndex !== index),
                    })}
                  >×</button>
                )}
              </div>
            </div>
            <div className="form-grid two">
              <Field label="规则名称" value={rule.name} onChange={(name) => update(index, { name })} />
              <MultiSelect label="触发事件" values={rule.events} options={props.events} onChange={(events) => update(index, { events })} />
              <MultiSelect label="触发 Agent" values={rule.agents} options={agentNames} onChange={(agents) => update(index, { agents })} />
              <MultiSelect label="限制仓库（留空为全部）" values={rule.repositories ?? []} options={repositoryNames} optionLabels={Object.fromEntries(props.document.repositories.map((item) => [item.id, repositoryLabel(item, true)]))} onChange={(repositories) => update(index, { repositories: repositories.length ? repositories : undefined })} />
            </div>
            <div className="rule-options">
              <div className="rule-option">
                <Toggle
                  label="执行仓库 CI（如已启用）"
                  checked={rule.run_preflight ?? false}
                  onChange={(run_preflight) => update(index, { run_preflight })}
                />
                <p>仓库已配置本地 CI 且 PR 仍打开时先执行门禁；仓库未配置或 PR 已关闭、合并时直接运行 Agent，不报错。</p>
              </div>
              <div className="rule-option">
                <Toggle
                  label="sub-agent 继承当前工作区"
                  checked={rule.inherit_workspace ?? false}
                  onChange={(inherit_workspace) => update(index, { inherit_workspace })}
                />
                <p>开启后，sub-agent 复用父 Agent 本次运行的临时 clone 或 worktree，共享当前分支、暂存区和未提交文件；只继承工作区，不自动继承 MR 输入或父 Agent 对话。</p>
              </div>
            </div>
            {/* 三个维度共用下拉控件，手动重放始终按点击批次隔离。 */}
            <section className="rule-dedup">
              <div className="form-grid three">
                {dedupDimensions.map(({ key, name }) => (
                  <SelectField key={key} label={`按${name}去重`} options={dedupOptions}
                    value={dedupSelection(rule[key])}
                    onChange={value => update(index, { [key]: dedupSetting(value) })} />
                ))}
              </div>
              <p>单轮只在同一扫描周期或一次批量手动触发中保留最新匹配事件。跨轮还会跳过旧排队任务，运行中的受管审核会在当前写操作结束后停止。若最新事件可复用正在执行的 CI，就等它完成后直接使用结果。手动触发按批次独立处理。</p>
              {(rule.deduplicate_source_branch_per_scan || rule.deduplicate_target_branch_per_scan) &&
                <p>分支去重会合并同仓库不同 MR / PR 的事件。启用多个维度时，任一维度相同即可合并。</p>}
            </section>
            <JsonEditor value={rule.conditions ?? {}} onChange={(conditions) => update(index, { conditions })} />
          </article>
        ))}
      </div>
    </section>
  );
}

function EventRulesView(props: {
  document: ConfigDocument;
  revision: string;
  events: string[];
  onSaved: (document: ConfigDocument, revision: string) => void;
  onDirtyChange: (dirty: boolean) => void;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
}) {
  const rememberListPosition = useListPosition();
  const [query, setQuery] = useState("");
  const [detailName, setDetailName] = usePageLocation<string | null>("eventRule", null);
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draftDocument, setDraftDocument] = useState<ConfigDocument | null>(null);
  const [draftName, setDraftName] = useState("");
  const [saving, setSaving] = useState(false);
  const [togglingRuleName, setTogglingRuleName] = useState<string | null>(null);
  const [pendingAction, setPendingAction] = useState<
    { kind: "discard"; nextName: string | null } | { kind: "delete" } | null
  >(null);

  const rules = useMemo(
    () => [...props.document.rules].sort((left, right) => left.name.localeCompare(right.name)),
    [props.document.rules],
  );
  const visibleRules = useMemo(() => {
    const keyword = query.trim().toLocaleLowerCase();
    if (!keyword) return rules;
    return rules.filter((rule) => [
      rule.name,
      ...rule.events,
      ...rule.agents,
      ...(rule.repositories ?? []),
    ].some((value) => value.toLocaleLowerCase().includes(keyword)));
  }, [query, rules]);
  const originalRule = detailName
    ? props.document.rules.find((rule) => rule.name === detailName)
    : undefined;
  const detailIndex = creating
    ? (draftDocument?.rules.length ?? 0) - 1
    : detailName
      ? props.document.rules.findIndex((rule) => rule.name === detailName)
      : -1;
  const draftRule = detailIndex >= 0 ? draftDocument?.rules[detailIndex] : undefined;
  const dirty = editing && Boolean(
    creating
    || draftName !== detailName
    || JSON.stringify(draftRule) !== JSON.stringify(originalRule),
  );

  useUpdateGuard(editing || !!pendingAction, saving || !!togglingRuleName);
  useLayoutEffect(() => {
    if (!editing && detailName && !originalRule) setDetailName(null);
  }, [editing, detailName, originalRule, setDetailName]);

  useEffect(() => {
    props.onDirtyChange(dirty);
  }, [dirty, props.onDirtyChange]);
  useEffect(() => () => props.onDirtyChange(false), [props.onDirtyChange]);

  function clearDraft() {
    props.onError("");
    setCreating(false);
    setEditing(false);
    setDraftDocument(null);
    setDraftName("");
  }

  function openDetail(name: string) {
    rememberListPosition();
    clearDraft();
    setDetailName(name);
  }

  function requestDetail(name: string | null) {
    if (dirty) {
      setPendingAction({ kind: "discard", nextName: name });
      return;
    }
    if (name) openDetail(name);
    else {
      clearDraft();
      setDetailName(null);
    }
  }

  function beginCreate() {
    rememberListPosition();
    const rule = createEmptyRule(props.document, props.events);
    const nextDocument = structuredClone(props.document);
    nextDocument.rules.push(rule);
    setDetailName(null);
    setCreating(true);
    setEditing(true);
    setDraftName(rule.name);
    setDraftDocument(nextDocument);
  }

  function beginEdit() {
    if (!detailName || !originalRule) return;
    setCreating(false);
    setEditing(true);
    setDraftName(detailName);
    setDraftDocument(structuredClone(props.document));
  }

  function cancelEdit() {
    if (creating) {
      clearDraft();
      setDetailName(null);
      return;
    }
    clearDraft();
  }

  async function saveRule() {
    if (!editing || !draftDocument || !draftRule || !draftName.trim()) return;
    setSaving(true);
    props.onError("");
    try {
      const endpoint = creating
        ? "/api/config/rules"
        : `/api/config/rules/${encodeURIComponent(detailName ?? "")}`;
      const result = await api<{ revision: string; document: ConfigDocument }>(endpoint, {
        method: creating ? "POST" : "PUT",
        body: JSON.stringify({
          revision: props.revision,
          name: draftName,
          rule: draftRule,
        }),
      });
      const normalized = normalizeDocument(result.document);
      props.onSaved(normalized, result.revision);
      setDetailName(draftName);
      clearDraft();
      props.onNotice(creating ? `规则 ${draftName} 已创建并热加载` : `规则 ${draftName} 已保存并热加载`);
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "保存规则失败");
    } finally {
      setSaving(false);
    }
  }

  async function deleteRule() {
    if (!detailName) return;
    setSaving(true);
    props.onError("");
    try {
      const result = await api<{ revision: string; document: ConfigDocument }>(
        `/api/config/rules/${encodeURIComponent(detailName)}`,
        {
          method: "DELETE",
          body: JSON.stringify({ revision: props.revision }),
        },
      );
      props.onSaved(normalizeDocument(result.document), result.revision);
      props.onNotice(`规则 ${detailName} 已删除并热加载`);
      setPendingAction(null);
      setDetailName(null);
      clearDraft();
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "删除规则失败");
      setPendingAction(null);
    } finally {
      setSaving(false);
    }
  }

  async function toggleRule(rule: Rule) {
    if (togglingRuleName !== null) return;
    const enabled = rule.enabled === false;
    setTogglingRuleName(rule.name);
    props.onError("");
    try {
      const result = await api<{ revision: string; document: ConfigDocument }>(
        `/api/config/rules/${encodeURIComponent(rule.name)}`,
        {
          method: "PUT",
          body: JSON.stringify({
            revision: props.revision,
            name: rule.name,
            rule: { ...rule, enabled },
          }),
        },
      );
      props.onSaved(normalizeDocument(result.document), result.revision);
      props.onNotice(`规则 ${rule.name} 已${enabled ? "启用" : "停用"}并热加载`);
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "更新规则启用状态失败");
    } finally {
      setTogglingRuleName(null);
    }
  }

  const confirmation = useMemo<AgentActionConfirmation | null>(() => {
    if (!pendingAction) return null;
    if (pendingAction.kind === "discard") {
      return {
        eyebrow: "TRIGGER RULE",
        title: "放弃未保存的规则修改？",
        description: "当前详情中的修改尚未保存，继续后无法从页面恢复。",
        details: [
          { label: "规则", value: draftName || detailName || "新规则", mono: true },
          { label: "配置版本", value: shortRevision(props.revision), mono: true },
        ],
        impactTitle: "只放弃当前草稿",
        impact: "已保存配置、历史事件和正在运行的 Agent 不会受到影响。",
        confirmLabel: "放弃修改",
        dangerous: true,
      };
    }
    if (!detailName || !originalRule) return null;
    return {
      eyebrow: "TRIGGER RULE",
      title: `删除规则 ${detailName}？`,
      description: "删除后会立即保存配置并通知后台热加载。",
      details: [
        { label: "规则", value: detailName, mono: true },
        { label: "触发事件", value: `${originalRule.events.length} 个` },
        { label: "Agent", value: `${originalRule.agents.length} 个` },
      ],
      impactTitle: "停止后续匹配",
      impact: "后续事件不再匹配这条规则；已经生成的事件和历史 Agent 运行记录不会删除。",
      confirmLabel: "确认删除",
      dangerous: true,
    };
  }, [detailName, draftName, originalRule, pendingAction, props.revision]);

  function confirmPendingAction() {
    if (pendingAction?.kind === "delete") {
      void deleteRule();
      return;
    }
    if (pendingAction?.kind === "discard") {
      const nextName = pendingAction.nextName;
      setPendingAction(null);
      if (nextName) openDetail(nextName);
      else {
        clearDraft();
        setDetailName(null);
      }
    }
  }

  if (!creating && !originalRule) {
    return (
      <section className="section-card rule-list-page">
        <div className="section-title-row agent-list-title">
          <div>
            <h2>MR / PR 触发规则</h2>
            <p>可直接切换启用状态；点击一行查看完整配置并独立编辑和保存。</p>
          </div>
          <button type="button" className="button primary" onClick={beginCreate}>+ 添加规则</button>
        </div>
        <div className="agent-list-toolbar">
          <label>
            <span>搜索规则</span>
            <input value={query} placeholder="输入规则、事件、Agent 或仓库…" onChange={(event) => setQuery(event.target.value)} />
          </label>
          <span>共 {rules.length} 条规则</span>
        </div>
        <div className="rule-config-table">
          <div className="rule-config-table-head" aria-hidden="true">
            <span>规则</span><span>状态</span><span>触发事件</span><span>Agent</span><span>仓库范围</span><span>匹配选项</span><span />
          </div>
          <div className="rule-config-items">
            {visibleRules.map((rule) => {
              const conditionCount = Object.keys(rule.conditions ?? {}).length;
              const optionLabels = [
                ...dedupLabels(rule),
                rule.inherit_workspace ? "继承工作区" : "独立工作区",
              ].filter(Boolean);
              const enabled = rule.enabled !== false;
              const toggling = togglingRuleName === rule.name;
              return (
                <div className="rule-config-row" key={rule.name} onClick={() => requestDetail(rule.name)}>
                  <span className="agent-config-identity"><span className="rule-config-avatar" aria-hidden="true">R</span><span><strong>{rule.name}</strong><small>{conditionCount > 0 ? `${conditionCount} 项条件` : "无附加条件"}</small></span></span>
                  <span className={`rule-config-status ${enabled ? "enabled" : ""}`} onClick={(event) => event.stopPropagation()}>
                    <Toggle
                      label={toggling ? "保存中…" : enabled ? "已启用" : "已停用"}
                      checked={enabled}
                      disabled={togglingRuleName !== null}
                      onChange={() => { void toggleRule(rule); }}
                    />
                  </span>
                  <span className="agent-config-summary"><strong>{rule.events.length} 个</strong><small>{rule.events[0] ?? "未选择事件"}</small></span>
                  <span className="agent-config-summary"><strong>{rule.agents.length} 个</strong><small>{rule.agents.join("、") || "未选择 Agent"}</small></span>
                  <span className="agent-config-summary"><strong>{rule.repositories?.length ? `${rule.repositories.length} 个` : "全部仓库"}</strong><small>{rule.repositories?.join("、") || "不限制仓库"}</small></span>
                  <span className="agent-config-summary"><strong>{rule.run_preflight ? "仓库 CI" : "跳过 CI"}</strong><small>{optionLabels.join(" · ")}</small></span>
                  <button
                    type="button"
                    className="agent-config-arrow rule-config-detail-button"
                    aria-label={`查看规则 ${rule.name}`}
                    onClick={(event) => {
                      event.stopPropagation();
                      requestDetail(rule.name);
                    }}
                  >›</button>
                </div>
              );
            })}
            {visibleRules.length === 0 && <div className="empty tall">{rules.length === 0 ? "尚未配置触发规则" : "没有匹配的触发规则"}</div>}
          </div>
        </div>
      </section>
    );
  }

  const activeDocument = editing && draftDocument ? draftDocument : props.document;
  const activeName = editing ? draftName : detailName ?? "";
  return (
    <div className="agent-detail-page rule-detail-page">
      <DetailTopbar
        kind="规则" name={activeName}
        creating={creating} editing={editing} saving={saving} canSave={dirty}
        onBack={() => requestDetail(null)} onEdit={beginEdit} onCancel={cancelEdit} onSave={saveRule}
      />
      <header className="agent-detail-header">
        <div className="agent-detail-heading">
          <div>
            <span className="eyebrow">TRIGGER RULE</span>
            <h2>{activeName}</h2>
            <p>配置版本 {shortRevision(props.revision)} · {creating ? "尚未保存的新规则" : editing ? "当前修改仅保存在页面草稿" : "当前已保存配置"}</p>
          </div>
        </div>
        {!editing && (
          <div className="button-group agent-detail-actions">
            <button type="button" className="button danger" onClick={() => setPendingAction({ kind: "delete" })}>删除规则</button>
          </div>
        )}
      </header>
      <fieldset className="config-editor-surface agent-detail-surface" disabled={!editing || saving}>
        <RulesEditor
          document={activeDocument}
          events={props.events}
          visibleIndexes={[detailIndex]}
          showOverview={false}
          allowDelete={false}
          onRename={setDraftName}
          onChange={setDraftDocument}
        />
      </fieldset>
      <AgentActionConfirmationDialog
        model={confirmation}
        busy={saving}
        onCancel={() => { if (!saving) setPendingAction(null); }}
        onConfirm={confirmPendingAction}
      />
    </div>
  );
}

function createEmptyScheduledRule(document: ConfigDocument): ScheduledRule {
  let sequence = 1;
  let name = `定时规则-${sequence}`;
  while (document.scheduled_rules.some((rule) => rule.name === name)) {
    sequence += 1;
    name = `定时规则-${sequence}`;
  }
  return {
    name,
    agents: Object.keys(document.agents).slice(0, 1),
    repositories: [],
    inherit_workspace: false,
    schedule: { ...DEFAULT_SCHEDULE },
    enabled: true,
  };
}

function scheduledRuleSummary(rule: ScheduledRule): string {
  if (rule.schedule.kind === "cron") {
    return `Cron ${rule.schedule.cron || "—"}`;
  }
  const unitLabels = { minutes: "分钟", hours: "小时", days: "天" };
  const unit = rule.schedule.interval_unit ?? "hours";
  return `每 ${rule.schedule.interval_value ?? 1} ${unitLabels[unit]}`;
}

function ScheduledRulesView(props: {
  document: ConfigDocument;
  revision: string;
  status: RuntimeStatus;
  onSaved: (document: ConfigDocument, revision: string) => void;
  onDirtyChange: (dirty: boolean) => void;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
}) {
  const rememberListPosition = useListPosition();
  const [query, setQuery] = useState("");
  const [detailName, setDetailName] = usePageLocation<string | null>("scheduledRule", null);
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draftRule, setDraftRule] = useState<ScheduledRule | null>(null);
  const [draftName, setDraftName] = useState("");
  const [saving, setSaving] = useState(false);
  const [togglingRuleName, setTogglingRuleName] = useState<string | null>(null);
  const [pendingAction, setPendingAction] = useState<
    { kind: "discard"; nextName: string | null } | { kind: "delete" } | null
  >(null);

  const rules = useMemo(
    () => [...props.document.scheduled_rules].sort((left, right) => left.name.localeCompare(right.name)),
    [props.document.scheduled_rules],
  );
  const visibleRules = useMemo(() => {
    const keyword = query.trim().toLocaleLowerCase();
    if (!keyword) return rules;
    return rules.filter((rule) => [
      rule.name,
      scheduledRuleSummary(rule),
      ...rule.agents,
      ...rule.repositories,
    ].some((value) => value.toLocaleLowerCase().includes(keyword)));
  }, [query, rules]);
  const originalRule = detailName
    ? props.document.scheduled_rules.find((rule) => rule.name === detailName)
    : undefined;
  const dirty = editing && Boolean(
    creating
    || draftName !== detailName
    || JSON.stringify(draftRule) !== JSON.stringify(originalRule),
  );
  const activeRule = editing ? draftRule : originalRule;
  const runtimeRule = props.status.scheduled_rules?.find((rule) => rule.name === (detailName ?? draftName));

  useUpdateGuard(editing || !!pendingAction, saving || !!togglingRuleName);
  useLayoutEffect(() => {
    if (!editing && detailName && !originalRule) setDetailName(null);
  }, [editing, detailName, originalRule, setDetailName]);

  useEffect(() => {
    props.onDirtyChange(dirty);
  }, [dirty, props.onDirtyChange]);
  useEffect(() => () => props.onDirtyChange(false), [props.onDirtyChange]);

  function clearDraft() {
    props.onError("");
    setCreating(false);
    setEditing(false);
    setDraftRule(null);
    setDraftName("");
  }

  function openDetail(name: string) {
    rememberListPosition();
    clearDraft();
    setDetailName(name);
  }

  function requestDetail(name: string | null) {
    if (dirty) {
      setPendingAction({ kind: "discard", nextName: name });
      return;
    }
    if (name) openDetail(name);
    else {
      clearDraft();
      setDetailName(null);
    }
  }

  function beginCreate() {
    rememberListPosition();
    const rule = createEmptyScheduledRule(props.document);
    setDetailName(null);
    setCreating(true);
    setEditing(true);
    setDraftName(rule.name);
    setDraftRule(rule);
  }

  function beginEdit() {
    if (!originalRule || !detailName) return;
    setCreating(false);
    setEditing(true);
    setDraftName(detailName);
    setDraftRule(structuredClone(originalRule));
  }

  function cancelEdit() {
    if (creating) setDetailName(null);
    clearDraft();
  }

  function updateDraft(patch: Partial<ScheduledRule>) {
    setDraftRule((current) => current ? { ...current, ...patch } : current);
  }

  function updateSchedule(patch: Partial<ScheduledRule["schedule"]>) {
    setDraftRule((current) => current ? {
      ...current,
      schedule: { ...current.schedule, ...patch },
    } : current);
  }

  async function saveRule() {
    if (!editing || !draftRule || !draftName.trim()) return;
    if (draftRule.agents.length === 0) {
      props.onError("定时规则至少需要选择一个 Agent");
      return;
    }
    setSaving(true);
    props.onError("");
    try {
      const endpoint = creating
        ? "/api/config/scheduled-rules"
        : `/api/config/scheduled-rules/${encodeURIComponent(detailName ?? "")}`;
      const result = await api<{ revision: string; document: ConfigDocument }>(endpoint, {
        method: creating ? "POST" : "PUT",
        body: JSON.stringify({
          revision: props.revision,
          name: draftName.trim(),
          rule: { ...draftRule, name: draftName.trim() },
        }),
      });
      const normalized = normalizeDocument(result.document);
      props.onSaved(normalized, result.revision);
      setDetailName(draftName.trim());
      clearDraft();
      props.onNotice(creating ? `定时规则 ${draftName.trim()} 已创建并热加载` : `定时规则 ${draftName.trim()} 已保存并热加载`);
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "保存定时规则失败");
    } finally {
      setSaving(false);
    }
  }

  async function deleteRule() {
    if (!detailName) return;
    setSaving(true);
    props.onError("");
    try {
      const result = await api<{ revision: string; document: ConfigDocument }>(
        `/api/config/scheduled-rules/${encodeURIComponent(detailName)}`,
        {
          method: "DELETE",
          body: JSON.stringify({ revision: props.revision }),
        },
      );
      props.onSaved(normalizeDocument(result.document), result.revision);
      props.onNotice(`定时规则 ${detailName} 已删除并热加载`);
      setPendingAction(null);
      setDetailName(null);
      clearDraft();
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "删除定时规则失败");
      setPendingAction(null);
    } finally {
      setSaving(false);
    }
  }

  async function toggleRule(rule: ScheduledRule) {
    if (togglingRuleName !== null) return;
    const enabled = rule.enabled === false;
    setTogglingRuleName(rule.name);
    props.onError("");
    try {
      const result = await api<{ revision: string; document: ConfigDocument }>(
        `/api/config/scheduled-rules/${encodeURIComponent(rule.name)}`,
        {
          method: "PUT",
          body: JSON.stringify({
            revision: props.revision,
            name: rule.name,
            rule: { ...rule, enabled },
          }),
        },
      );
      props.onSaved(normalizeDocument(result.document), result.revision);
      props.onNotice(`定时规则 ${rule.name} 已${enabled ? "启用" : "停用"}并热加载`);
    } catch (reason) {
      props.onError(reason instanceof Error ? reason.message : "更新定时规则启用状态失败");
    } finally {
      setTogglingRuleName(null);
    }
  }

  const confirmation = useMemo<AgentActionConfirmation | null>(() => {
    if (!pendingAction) return null;
    if (pendingAction.kind === "discard") {
      return {
        eyebrow: "SCHEDULED RULE",
        title: "放弃未保存的定时规则修改？",
        description: "当前详情中的修改尚未保存，继续后无法从页面恢复。",
        details: [
          { label: "规则", value: draftName || detailName || "新定时规则", mono: true },
          { label: "配置版本", value: shortRevision(props.revision), mono: true },
        ],
        impactTitle: "只放弃当前草稿",
        impact: "已保存配置、历史运行和正在执行的 Agent 不会受到影响。",
        confirmLabel: "放弃修改",
        dangerous: true,
      };
    }
    if (!detailName || !originalRule) return null;
    return {
      eyebrow: "SCHEDULED RULE",
      title: `删除定时规则 ${detailName}？`,
      description: "删除后会立即保存配置并通知后台热加载。",
      details: [
        { label: "规则", value: detailName, mono: true },
        { label: "周期", value: scheduledRuleSummary(originalRule) },
        { label: "运行组合", value: `${originalRule.repositories.length ? `${originalRule.repositories.length} 个仓库` : "全部已启用仓库"} × ${originalRule.agents.length} 个 Agent` },
      ],
      impactTitle: "停止后续定时运行",
      impact: "已经产生的定时运行和日志不会删除；删除时不会取消正在执行的 Agent。",
      confirmLabel: "确认删除",
      dangerous: true,
    };
  }, [detailName, draftName, originalRule, pendingAction, props.revision]);

  function confirmPendingAction() {
    if (pendingAction?.kind === "delete") {
      void deleteRule();
      return;
    }
    if (pendingAction?.kind === "discard") {
      const nextName = pendingAction.nextName;
      setPendingAction(null);
      if (nextName) openDetail(nextName);
      else {
        clearDraft();
        setDetailName(null);
      }
    }
  }

  if (!creating && !originalRule) {
    return (
      <section className="section-card rule-list-page">
        <div className="section-title-row agent-list-title">
          <div>
            <h2>定时触发规则</h2>
            <p>每个到期周期都独立创建运行；上一周期未结束时，新周期仍会并行进入调度。</p>
          </div>
          <button type="button" className="button primary" onClick={beginCreate}>+ 添加定时规则</button>
        </div>
        <div className="agent-list-toolbar">
          <label>
            <span>搜索定时规则</span>
            <input value={query} placeholder="输入规则、周期、Agent 或仓库…" onChange={(event) => setQuery(event.target.value)} />
          </label>
          <span>共 {rules.length} 条规则</span>
        </div>
        <div className="rule-config-table scheduled-rule-table">
          <div className="rule-config-table-head" aria-hidden="true">
            <span>规则</span><span>状态</span><span>触发周期</span><span>Agent</span><span>仓库</span><span>下次触发</span><span />
          </div>
          <div className="rule-config-items">
            {visibleRules.map((rule) => {
              const enabled = rule.enabled !== false;
              const toggling = togglingRuleName === rule.name;
              const runtime = props.status.scheduled_rules?.find((item) => item.name === rule.name);
              return (
                <div className="rule-config-row" key={rule.name} onClick={() => requestDetail(rule.name)}>
                  <span className="agent-config-identity"><span className="rule-config-avatar scheduled" aria-hidden="true">C</span><span><strong>{rule.name}</strong><small>{rule.schedule.timezone ?? "Asia/Shanghai"}</small></span></span>
                  <span className={`rule-config-status ${enabled ? "enabled" : ""}`} onClick={(event) => event.stopPropagation()}>
                    <Toggle
                      label={toggling ? "保存中…" : enabled ? "已启用" : "已停用"}
                      checked={enabled}
                      disabled={togglingRuleName !== null}
                      onChange={() => { void toggleRule(rule); }}
                    />
                  </span>
                  <span className="agent-config-summary"><strong>{scheduledRuleSummary(rule)}</strong><small>{rule.schedule.kind === "cron" ? "标准 5 段 Cron" : "固定间隔"}</small></span>
                  <span className="agent-config-summary"><strong>{rule.agents.length} 个</strong><small>{rule.agents.join("、") || "未选择 Agent"}</small></span>
                  <span className="agent-config-summary"><strong>{rule.repositories.length ? `${rule.repositories.length} 个` : "全部"}</strong><small>{rule.repositories.join("、") || "全部已启用仓库"}</small></span>
                  <span className="agent-config-summary"><strong>{enabled ? timeText(runtime?.next_scheduled_at) : "已停用"}</strong><small>{enabled ? "不补跑停机期间的周期" : "启用后重新计算"}</small></span>
                  <button
                    type="button"
                    className="agent-config-arrow rule-config-detail-button"
                    aria-label={`查看定时规则 ${rule.name}`}
                    onClick={(event) => {
                      event.stopPropagation();
                      requestDetail(rule.name);
                    }}
                  >›</button>
                </div>
              );
            })}
            {visibleRules.length === 0 && <div className="empty tall">{rules.length === 0 ? "尚未配置定时触发规则" : "没有匹配的定时触发规则"}</div>}
          </div>
        </div>
      </section>
    );
  }

  if (!activeRule) return null;
  const activeName = editing ? draftName : detailName ?? "";
  const schedule = activeRule.schedule;
  const valid = Boolean(
    activeName.trim()
    && activeRule.agents.length > 0
    && (schedule.kind === "cron" ? schedule.cron?.trim() : (schedule.interval_value ?? 0) > 0),
  );
  return (
    <div className="agent-detail-page rule-detail-page">
      <DetailTopbar
        kind="定时规则" name={activeName}
        creating={creating} editing={editing} saving={saving} canSave={dirty && valid}
        onBack={() => requestDetail(null)} onEdit={beginEdit} onCancel={cancelEdit} onSave={saveRule}
      />
      <header className="agent-detail-header">
        <div className="agent-detail-heading">
          <div>
            <span className="eyebrow">SCHEDULED RULE</span>
            <h2>{activeName}</h2>
            <p>配置版本 {shortRevision(props.revision)} · {creating ? "尚未保存的新规则" : editing ? "当前修改仅保存在页面草稿" : "当前已保存配置"}</p>
          </div>
        </div>
        {!editing && (
          <div className="button-group agent-detail-actions">
            <button type="button" className="button danger" onClick={() => setPendingAction({ kind: "delete" })}>删除规则</button>
          </div>
        )}
      </header>
      <fieldset className="config-editor-surface agent-detail-surface" disabled={!editing || saving}>
        <section className="section-card scheduled-rule-editor">
          <div className="section-title-row">
            <div>
              <h2>定时调度</h2>
              <p>使用仓库远端默认分支的最新提交；不虚构 MR / PR，也不执行 MR 专属 Preflight 或评论回写。</p>
            </div>
            <Toggle label={activeRule.enabled === false ? "已停用" : "已启用"} checked={activeRule.enabled !== false} onChange={(enabled) => updateDraft({ enabled })} />
          </div>
          <div className="form-grid two scheduled-rule-fields">
            <Field label="规则名称" value={activeName} onChange={setDraftName} />
            <SelectField
              label="周期类型"
              value={schedule.kind}
              onChange={(kind) => updateSchedule({ kind: kind as "interval" | "cron" })}
              options={[{ value: "interval", label: "固定间隔" }, { value: "cron", label: "Cron 表达式" }]}
            />
            {schedule.kind === "interval" ? (
              <>
                <Field
                  label="间隔数值"
                  type="number"
                  value={schedule.interval_value ?? 1}
                  onChange={(value) => updateSchedule({ interval_value: Math.max(1, Number.parseInt(value, 10) || 1) })}
                />
                <SelectField
                  label="间隔单位"
                  value={schedule.interval_unit ?? "hours"}
                  onChange={(interval_unit) => updateSchedule({ interval_unit: interval_unit as "minutes" | "hours" | "days" })}
                  options={[{ value: "minutes", label: "分钟" }, { value: "hours", label: "小时" }, { value: "days", label: "天" }]}
                />
              </>
            ) : (
              <Field
                label="Cron 表达式"
                value={schedule.cron ?? "0 * * * *"}
                placeholder="0 * * * *"
                help="使用标准 5 段格式：分钟 小时 日 月 星期。"
                onChange={(cron) => updateSchedule({ cron })}
              />
            )}
            <Field
              label="时区"
              value={schedule.timezone ?? "Asia/Shanghai"}
              placeholder="Asia/Shanghai"
              help="使用 IANA 时区名称。"
              onChange={(timezone) => updateSchedule({ timezone })}
            />
          </div>
          <div className="form-grid two scheduled-rule-targets">
            <MultiSelect label="执行 Agent" values={activeRule.agents} options={Object.keys(props.document.agents)} onChange={(agents) => updateDraft({ agents })} />
            <MultiSelect
              label="执行仓库"
              values={activeRule.repositories}
              options={props.document.repositories.map((repository) => repository.id)}
              optionLabels={Object.fromEntries(props.document.repositories.map((item) => [item.id, repositoryLabel(item, true)]))}
              emptySummary="全部已启用仓库"
              help="不选择时，每次触发动态执行全部已启用仓库；选择后只执行指定仓库。"
              onChange={(repositories) => updateDraft({ repositories })}
            />
          </div>
          <div className="rule-options scheduled-rule-options">
            <div className="rule-option">
              <Toggle
                label="sub-agent 继承当前工作区"
                checked={activeRule.inherit_workspace ?? false}
                onChange={(inherit_workspace) => updateDraft({ inherit_workspace })}
              />
              <p>开启后，sub-agent 复用父 Agent 本次运行的临时 clone 或 worktree，共享当前分支、暂存区和未提交文件；只继承工作区，不自动继承父 Agent 对话。</p>
            </div>
          </div>
          <div className="agent-workspace-note scheduled-rule-note">
            <strong>并行策略</strong>
            <span>每个周期都会为每个“仓库 × Agent”组合创建独立根运行。上一周期尚未结束时不会跳过；新运行仍会进入并发调度，必要时仅按全局、Agent 并发上限或写锁排队。</span>
          </div>
          {!editing && runtimeRule && (
            <div className="agent-workspace-note scheduled-rule-note">
              <strong>下次触发</strong>
              <span>{activeRule.enabled === false ? "规则已停用" : `${timeText(runtimeRule.next_scheduled_at)} · ${runtimeRule.timezone}`}</span>
            </div>
          )}
        </section>
      </fieldset>
      <AgentActionConfirmationDialog
        model={confirmation}
        busy={saving}
        onCancel={() => { if (!saving) setPendingAction(null); }}
        onConfirm={confirmPendingAction}
      />
    </div>
  );
}

function RulesView(props: {
  document: ConfigDocument;
  revision: string;
  events: string[];
  status: RuntimeStatus;
  onSaved: (document: ConfigDocument, revision: string) => void;
  onDirtyChange: (dirty: boolean) => void;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
}) {
  const [kind, setKind] = usePageLocation<"event" | "schedule">("ruleKind", "event");
  const [dirty, setDirty] = useState(false);
  // 事件规则与定时规则共用同一个侧栏入口，切换列表时也结束上个页面的提示。
  useLayoutEffect(() => props.onError(""), [kind, props.onError]);

  return (
    <div className="rules-page-stack">
      <nav className="rule-kind-tabs" aria-label="触发规则类型">
        <button type="button" className={kind === "event" ? "active" : ""} disabled={dirty && kind !== "event"} onClick={() => setKind("event")}>MR / PR 事件规则</button>
        <button type="button" className={kind === "schedule" ? "active" : ""} disabled={dirty && kind !== "schedule"} onClick={() => setKind("schedule")}>定时触发规则</button>
      </nav>
      {kind === "event" ? (
        <EventRulesView
          document={props.document}
          revision={props.revision}
          events={props.events}
          onSaved={props.onSaved}
          onDirtyChange={(value) => { setDirty(value); props.onDirtyChange(value); }}
          onError={props.onError}
          onNotice={props.onNotice}
        />
      ) : (
        <ScheduledRulesView
          document={props.document}
          revision={props.revision}
          status={props.status}
          onSaved={props.onSaved}
          onDirtyChange={(value) => { setDirty(value); props.onDirtyChange(value); }}
          onError={props.onError}
          onNotice={props.onNotice}
        />
      )}
    </div>
  );
}

function StatusPill({ value }: { value: string }) {
  return <span className={`status-pill status-${value}`}>{statusLabel(value)}</span>;
}

function EventStatusPill({
  event,
  onClick,
}: {
  event: EventRecord;
  onClick?: () => void;
}) {
  const presentation = eventStatusPresentation(event);
  const content = (
    <span
      className={`status-pill status-${presentation.visualStatus}`}
      title={presentation.details}
    >
      {presentation.label}
      {event.status === "pending" && queueReasonLabel(event.queue_reason)
        ? ` · ${queueReasonLabel(event.queue_reason)}`
        : ""}
    </span>
  );
  if (!onClick) return content;
  return (
    <button
      type="button"
      className="event-status-trigger"
      aria-label={`查看事件状态详情：${presentation.label}`}
      title="查看事件状态详情"
      onClick={onClick}
    >
      {content}
    </button>
  );
}

function EventAgentProgress({ event }: { event: EventRecord }) {
  const rootCount = event.trigger_count;
  const subAgentCount = event.sub_agent_count ?? 0;
  const total = rootCount + subAgentCount;
  if (total === 0) {
    return <span className="event-agent-none">—</span>;
  }
  const scope = `根 Agent ${rootCount} · sub-agent ${subAgentCount}`;
  const settled = event.agent_completed_count
    + event.agent_failed_count
    + event.agent_timed_out_count
    + event.agent_cancelled_count;
  if (event.agent_running_count > 0) {
    return (
      <span className="event-agent-progress running">
        {scope} · 执行中 {event.agent_running_count} · 已结束 {settled}/{total}
      </span>
    );
  }
  if (event.agent_preparing_count > 0) {
    return (
      <span className="event-agent-progress preparing">
        {scope} · 准备工作区 {event.agent_preparing_count} · 已结束 {settled}/{total}
      </span>
    );
  }
  if (event.agent_queued_count > 0) {
    return (
      <span className="event-agent-progress queued">
        {scope} · 排队中 {event.agent_queued_count} · 已结束 {settled}/{total}
      </span>
    );
  }
  // 自动替代计入结束数，但不显示为运行异常。
  const deduplicated = event.agent_deduplicated_count ?? 0;
  const failed = event.agent_failed_count
    + event.agent_timed_out_count
    + event.agent_cancelled_count - deduplicated;
  if (failed > 0) {
    return (
      <span className="event-agent-progress failed">
        {scope} · 异常 {failed} · 已结束 {settled}/{total}
      </span>
    );
  }
  if (deduplicated > 0) {
    return (
      <span className="event-agent-progress unmatched">
        {scope} · 已去重 {deduplicated} · 已结束 {settled}/{total}
      </span>
    );
  }
  return (
    <span className="event-agent-progress completed">
      {scope} · 已完成 {event.agent_completed_count}/{total}
    </span>
  );
}

// 将各层运行自身的时间传给卡片，包括找不到父节点的历史记录。
type EventAgentTreeRow = Pick<EventDispatchDetail, "started_at" | "finished_at" | "queue_only_seconds" | "queue_started_at"> & {
  key: string;
  agentName: string;
  description: string;
  runId?: string | null;
  status: string;
  depth: number;
};

function buildEventAgentTreeRows(
  dispatches: EventDispatchDetail[],
  agentRuns: EventAgentRunSummary[],
): EventAgentTreeRow[] {
  const rows: EventAgentTreeRow[] = [];
  const childrenByParent = new Map<string, EventAgentRunSummary[]>();
  for (const run of agentRuns) {
    if (!run.parent_run_id) continue;
    const children = childrenByParent.get(run.parent_run_id) ?? [];
    children.push(run);
    childrenByParent.set(run.parent_run_id, children);
  }

  const visited = new Set<string>();
  const appendChildren = (parentRunId: string, parentAgentName: string, depth: number) => {
    for (const child of childrenByParent.get(parentRunId) ?? []) {
      if (visited.has(child.run_id)) continue;
      visited.add(child.run_id);
      rows.push({
        key: child.run_id,
        agentName: child.agent_name,
        description: `sub-agent · 由 ${parentAgentName} 触发`,
        runId: child.run_id,
        status: child.run_status,
        started_at: child.started_at,
        finished_at: child.finished_at,
        queue_only_seconds: child.queue_only_seconds,
        queue_started_at: child.queue_started_at,
        depth: depth + 1,
      });
      appendChildren(child.run_id, child.agent_name, depth + 1);
    }
  };

  for (const dispatch of dispatches) {
    if (dispatch.run_id) visited.add(dispatch.run_id);
    rows.push({
      key: `${dispatch.idempotency_key}:${dispatch.agent_name}`,
      agentName: dispatch.agent_name,
      description: `根 Agent · 规则 ${dispatch.rule_name}`,
      runId: dispatch.run_id,
      status: dispatch.run_status ?? "queued",
      started_at: dispatch.started_at,
      finished_at: dispatch.finished_at,
      queue_only_seconds: dispatch.queue_only_seconds,
      queue_started_at: dispatch.queue_started_at,
      depth: 0,
    });
    if (dispatch.run_id) appendChildren(dispatch.run_id, dispatch.agent_name, 0);
  }

  // 历史异常数据若缺失父节点，也应保留可追溯入口，不能静默隐藏运行记录。
  for (const run of agentRuns) {
    if (visited.has(run.run_id)) continue;
    rows.push({
      key: run.run_id,
      agentName: run.agent_name,
      description: run.parent_run_id ? "sub-agent · 父运行未找到" : "根 Agent",
      runId: run.run_id,
      status: run.run_status,
      started_at: run.started_at,
      finished_at: run.finished_at,
      queue_only_seconds: run.queue_only_seconds,
      queue_started_at: run.queue_started_at,
      depth: run.parent_run_id ? 1 : 0,
    });
  }
  return rows;
}

function DiskSpaceWaitNotice({ wait }: { wait: EventRecord["disk_wait"] }) {
  // 独立展示资源原因，避免将基础设施等待误读为代码测试失败。
  if (!wait) return null;
  const gib = (bytes: number) => `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
  return <div className="alert">
    <strong>等待磁盘空间恢复</strong>
    <p>恢复条件：各相关磁盘至少剩余 {gib(wait.required_bytes)}；下次检查：{new Date(wait.next_check_at * 1000).toLocaleString()}</p>
    {wait.volumes.map(volume => <p key={volume.path}>
      {volume.path} · {volume.free_bytes == null ? "剩余空间未知" : `剩余 ${gib(volume.free_bytes)}`}
      {volume.error ? ` · 查询失败：${volume.error}` : ""}
    </p>)}
  </div>;
}

function preflightStatusLabel(status?: string | null): string {
  const labels: Record<string, string> = {
    running: "执行中",
    success: "通过",
    failure: "未通过",
    timed_out: "超时",
    error: "执行异常",
    cancelled: "已取消",
    superseded: "已过期，已跳过",
    skipped: "已跳过",
    waiting_for_space: "等待磁盘空间恢复",
  };
  return status ? labels[status] ?? status : "未执行";
}

function preflightStatusClass(status: string): string {
  if (status === "success") return "completed";
  if (status === "running") return "processing";
  if (status === "waiting_for_space") return "queued";
  if (status === "superseded" || status === "skipped") return "unmatched";
  if (status === "cancelled") return "cancelled";
  return "failed";
}

function preflightPhaseLabel(phase?: string | null): string {
  const labels: Record<string, string> = {
    queued: "等待启动",
    waiting_lock: "等待仓库锁",
    waiting_for_space: "等待磁盘空间恢复",
    preparing: "准备代码工作区",
    preparing_cache: "准备依赖缓存",
    running_steps: "执行 CI 步骤",
    cancelling: "正在取消",
    finished: "执行结束",
  };
  return phase ? labels[phase] ?? phase : "等待状态";
}

function preflightStepStatusLabel(status: string): string {
  const labels: Record<string, string> = {
    pending: "等待执行",
    running: "执行中",
    success: "通过",
    failure: "未通过",
    timed_out: "超时",
    error: "执行异常",
    cancelled: "已取消",
    skipped: "已跳过",
  };
  return labels[status] ?? status;
}

function preflightStepStatusClass(status: string): string {
  if (status === "success") return "completed";
  if (status === "running") return "processing";
  if (status === "waiting_for_space") return "queued";
  if (status === "pending") return "queued";
  if (status === "skipped") return "unmatched";
  if (status === "cancelled") return "cancelled";
  return "failed";
}

function eventStatusExplanation(event: EventDetailRecord): string {
  if (event.status === "waiting_for_space") {
    return "本地 CI 因磁盘空间不足暂停，每分钟检查一次，空间恢复后自动重跑。等待不消耗重试次数，也不会启动审核或失败诊断。";
  }
  if (event.error?.includes("状态回写失败")) {
    return "事件处理已结束，但向平台回写状态时失败。";
  }
  if (event.preflight_status === "running") {
    return "本地 Preflight / CI 正在执行，检查通过后将按规则决定是否启动 Agent。";
  }
  if (event.preflight_status === "superseded") {
    // Git 引用仍可读取时，平台关闭请求同样会使强制重跑失效。
    return event.preflight_error || "本次检查已过期，已跳过。";
  }
  if (["failure", "timed_out", "error"].includes(event.preflight_status ?? "")) {
    return event.preflight_reused
      ? "本事件复用了相同提交与配置的历史 Preflight / CI 结果，受门禁约束的审核未启动；失败诊断报告见 CI 详情。"
      : "本地 Preflight / CI 未通过，受门禁约束的审核未启动；如已开启失败诊断，可在 CI 详情查看报告或诊断状态。";
  }
  if (event.status === "pending") {
    return queueReasonLabel(event.queue_reason) ?? "事件正在等待调度。";
  }
  if (event.status === "processing") return "事件正在处理中，具体进展请查看关联的 CI、Agent 详情和日志。";
  if (event.status === "unmatched") {
    const reason = unmatchedReasonLabel(event.unmatched_reason);
    return reason ? `事件未触发：${reason}。` : "没有启用的触发规则匹配这个事件。";
  }
  if (event.status === "triggered") return "规则已匹配，Agent 正在排队或运行。";
  if (event.status === "failed") {
    return event.retryable === false || event.retryable === 0
      ? "配置或运行环境需要修正，已停止自动重试；修正后可手动重新触发。"
      : "事件处理发生异常，详情见错误信息。";
  }
  if (event.status === "cancelled") return "事件关联的运行已被取消。";
  if (event.agent_deduplicated_count) return "已发现更新的匹配事件，旧审核已停止。此前完成的操作和检查记录均已保留。";
  if (event.trigger_count > 0) return "事件已完成规则匹配，关联的 Agent 调度已经结束。";
  if (event.post_ci_skipped_rules?.length) return event.preflight_status === "success"
    ? "本地 CI 已通过。审核已跨轮去重，检查结果保留在本事件中。"
    : "排队期间已有更新事件，本轮任务已跨轮去重。";
  return "事件处理流程已结束，本次没有产生 Agent 调度或本地 CI 记录。";
}

function drawerLayerStyle(depth: number): { zIndex: number; "--drawer-width": string } {
  const width = Math.max(44, 60 - depth * 4);
  return {
    zIndex: 80 + depth * 2,
    "--drawer-width": `${width}vw`,
  };
}

function ChangeRequestDetailDrawer(props: {
  changeRequest: ChangeSelection | null;
  active: boolean;
  depth: number;
  refreshToken: number;
  triggering: boolean;
  onOpenEvent: (event: EventRecord) => void;
  onReplayEvent: (event: EventRecord) => void;
  onTriggerLatestEvent: (changeRequest: ChangeRequestRecord) => void;
  onClose: () => void;
}) {
  const {
    changeRequest,
    active,
    depth,
    refreshToken,
    triggering,
    onClose,
    onOpenEvent,
    onReplayEvent,
    onTriggerLatestEvent,
  } = props;
  const [detail, setDetail] = useState<ChangeRequestDetailRecord | null>(null);
  const [error, setError] = useState("");
  const [statusFilters, setStatusFilters] = useState<string[]>([]);
  const [eventTypeFilters, setEventTypeFilters] = useState<string[]>([]);
  const [eventContextMenu, setEventContextMenu] = useState<{
    event: EventRecord;
    left: number;
    top: number;
  } | null>(null);
  const eventContextMenuRef = useRef<HTMLDivElement | null>(null);
  const changeRequestKey = changeRequest
    ? `${changeRequest.repository_id}:${changeRequest.number}`
    : "";
  const drawer = useDrawerPosition(`change:${changeRequestKey}`, !!detail);

  useBodyScrollLock(changeRequest !== null);

  useEffect(() => {
    setStatusFilters([]);
    setEventTypeFilters([]);
    setEventContextMenu(null);
  }, [changeRequestKey]);

  useEffect(() => {
    if (!changeRequest) {
      setDetail(null);
      setError("");
      return undefined;
    }
    let disposed = false;
    const parameters = new URLSearchParams({
      repository_id: changeRequest.repository_id,
      number: String(changeRequest.number),
    });
    void api<ChangeRequestDetailRecord>(`/api/change-request-detail?${parameters.toString()}`)
      .then((next) => {
        if (!disposed) {
          setDetail(next);
          setError("");
        }
      })
      .catch((reason) => {
        if (!disposed) setError(reason instanceof Error ? reason.message : "MR/PR 详情加载失败");
      });
    return () => { disposed = true; };
  }, [changeRequest, refreshToken]);

  useEffect(() => {
    if (!changeRequest || !active) return undefined;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (eventContextMenu) {
        setEventContextMenu(null);
        return;
      }
      onClose();
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [active, changeRequest, eventContextMenu, onClose]);

  useEffect(() => {
    if (!eventContextMenu) return undefined;
    const closeMenu = () => setEventContextMenu(null);
    window.addEventListener("pointerdown", closeMenu);
    window.addEventListener("resize", closeMenu);
    window.addEventListener("scroll", closeMenu, true);
    return () => {
      window.removeEventListener("pointerdown", closeMenu);
      window.removeEventListener("resize", closeMenu);
      window.removeEventListener("scroll", closeMenu, true);
    };
  }, [eventContextMenu]);

  useLayoutEffect(() => {
    if (!eventContextMenu || !eventContextMenuRef.current) return;
    const bounds = eventContextMenuRef.current.getBoundingClientRect();
    const left = Math.max(
      8,
      Math.min(eventContextMenu.left, window.innerWidth - bounds.width - 8),
    );
    const top = Math.max(
      8,
      Math.min(eventContextMenu.top, window.innerHeight - bounds.height - 8),
    );
    if (left === eventContextMenu.left && top === eventContextMenu.top) return;
    setEventContextMenu((current) => (
      current ? { ...current, left, top } : current
    ));
  }, [eventContextMenu]);

  const statusOptions = useMemo<SelectOption[]>(() => {
    const labels = new Set(
      (detail?.events ?? []).map((event) => eventStatusPresentation(event).label),
    );
    return [...labels]
      .sort((left, right) => left.localeCompare(right, "zh-CN"))
      .map((label) => ({ value: label, label }));
  }, [detail]);
  const eventTypeOptions = useMemo<SelectOption[]>(() => {
    const eventTypes = new Set((detail?.events ?? []).map((event) => event.event_type));
    return [...eventTypes]
      .sort((left, right) => left.localeCompare(right))
      .map((eventType) => ({ value: eventType, label: eventType }));
  }, [detail]);
  const filteredEvents = useMemo(() => (detail?.events ?? []).filter((event) => (
    (statusFilters.length === 0
      || statusFilters.includes(eventStatusPresentation(event).label))
    && (eventTypeFilters.length === 0 || eventTypeFilters.includes(event.event_type))
  )), [detail, eventTypeFilters, statusFilters]);
  const filtersActive = statusFilters.length > 0 || eventTypeFilters.length > 0;
  const compactSelectionSummary = (labels: string[]) => (
    labels.length === 1 ? labels[0] : `${labels[0]}等 ${labels.length} 项`
  );

  if (!changeRequest) return null;
  const current = detail ?? ("state" in changeRequest ? changeRequest : null);
  const latestEventUnavailableReason = current && platformActivityStatus(current);
  const manualEvent = current && manualTriggerEvent(current);
  return (
    <div className="run-drawer-layer" style={drawerLayerStyle(depth)} aria-hidden={!active}>
      <button type="button" className="run-drawer-backdrop" aria-label="关闭 MR/PR 详情" disabled={!active} onClick={onClose} />
      <aside {...drawer.attributes} className="run-drawer event-detail-drawer" role="dialog" aria-modal={active} aria-label="MR/PR 详情">
        <header className="run-drawer-head">
          {current ? <div>
            <span className="eyebrow">
              <RepositoryName id={current.repository_id} /> · {current.web_url ? (
                <a
                  className="event-change-request-link"
                  href={current.web_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  aria-label={`打开 ${current.repository_id} #${current.number}`}
                >
                  #{current.number}
                </a>
              ) : `#${current.number}`}
            </span>
            <h2>{current.title}</h2>
            <p>{current.source_branch} → {current.target_branch}</p>
          </div> : <h2><RepositoryName id={changeRequest.repository_id} /> · #{changeRequest.number}</h2>}
          <div className="run-drawer-actions">
            {current && <StatusPill value={current.state} />}
            <button
              type="button"
              className="button secondary compact"
              disabled={!manualEvent || triggering}
              title={manualEvent
                ? `重放${activitySourceLabel(manualEvent.source)}：${manualEvent.event_type}`
                : "尚无可重放的事件"}
              onClick={() => current && onTriggerLatestEvent(current)}
            >
              {triggering ? "触发中…" : "手动触发"}
            </button>
            <button className="run-drawer-close" aria-label="关闭" disabled={!active} onClick={onClose}>×</button>
          </div>
        </header>
        <div className="run-drawer-body event-detail-body">
          {error && <div className="alert error">{error}</div>}
          {!detail && !error && <div className="empty tall">正在加载 MR/PR 详情…</div>}
          {detail && (
            <>
              <section className="event-detail-section">
                <div className="event-detail-section-title"><div><span className="eyebrow">CHANGE REQUEST</span><h3>当前快照</h3></div></div>
                <dl className="run-metadata">
                  <div><dt>仓库</dt><dd><RepositoryName id={detail.repository_id} /></dd></div>
                  <div><dt>编号</dt><dd>#{detail.number}</dd></div>
                  <div><dt>Head SHA</dt><dd>{detail.head_sha}</dd></div>
                  <div><dt>远端更新</dt><dd>{dateTimeText(detail.updated_at)}</dd></div>
                  <div><dt>最近扫描</dt><dd>{timeText(detail.scanned_at)}</dd></div>
                  <div><dt>平台地址</dt><dd><a href={detail.web_url} target="_blank" rel="noreferrer">打开 MR / PR</a></dd></div>
                  <div><dt>最新平台事件</dt><dd className="mono">{detail.latest_event_error ? latestEventUnavailableReason : detail.latest_event?.event_type ?? latestEventUnavailableReason}</dd></div>
                  {detail.latest_event_error && <div><dt>读取错误</dt><dd>{detail.latest_event_error}</dd></div>}
                  {manualEvent && <div><dt>手动触发候选</dt><dd>{activitySourceLabel(manualEvent.source)} · {manualEvent.event_type}</dd></div>}
                  <div><dt>平台提供时间</dt><dd>{detail.latest_event && !detail.latest_event_error ? dateTimeText(detail.latest_event.occurred_at) : "—"}</dd></div>
                </dl>
              </section>
              <section className="event-detail-section">
                <div className="event-detail-section-title event-detail-events-title">
                  <div>
                    <span className="eyebrow">EVENTS</span>
                    <div className="event-detail-heading-line">
                      <h3>关联事件</h3>
                      <span className="event-detail-sort-note">按时间倒序</span>
                    </div>
                  </div>
                  <div className="event-detail-events-controls">
                    <div className="event-detail-events-filters">
                      <MultiSelectField
                        label="状态"
                        values={statusFilters}
                        onChange={setStatusFilters}
                        options={statusOptions}
                        allLabel="全部状态"
                        selectionSummary={compactSelectionSummary}
                        className="event-detail-events-filter"
                        disabled={detail.events.length === 0}
                      />
                      <MultiSelectField
                        label="事件"
                        values={eventTypeFilters}
                        onChange={setEventTypeFilters}
                        options={eventTypeOptions}
                        allLabel="全部事件"
                        selectionSummary={compactSelectionSummary}
                        className="event-detail-events-filter event-detail-events-filter-type"
                        disabled={detail.events.length === 0}
                      />
                    </div>
                    <span className="event-detail-count">
                      {filtersActive ? `${filteredEvents.length} / ${detail.events.length}` : detail.events.length}
                    </span>
                  </div>
                </div>
                {detail.events.length === 0 ? (
                  <div className="event-detail-empty">当前 MR/PR 尚无关联事件。</div>
                ) : filteredEvents.length === 0 ? (
                  <div className="event-detail-empty">当前筛选条件下没有关联事件。</div>
                ) : (
                  <div className="event-dispatch-list">
                    {filteredEvents.map((event) => (
                      <button
                        type="button"
                        className="event-record-card"
                        key={event.event_id}
                        title="左键查看详情，右键手动触发"
                        onClick={() => {
                          setEventContextMenu(null);
                          onOpenEvent(event);
                        }}
                        onContextMenu={(contextEvent) => {
                          contextEvent.preventDefault();
                          contextEvent.stopPropagation();
                          const bounds = contextEvent.currentTarget.getBoundingClientRect();
                          const openedFromKeyboard = contextEvent.clientX === 0
                            && contextEvent.clientY === 0;
                          const requestedLeft = openedFromKeyboard
                            ? bounds.left + 8
                            : contextEvent.clientX;
                          const requestedTop = openedFromKeyboard
                            ? bounds.top + 8
                            : contextEvent.clientY;
                          setEventContextMenu({
                            event,
                            left: requestedLeft,
                            top: requestedTop,
                          });
                        }}
                      >
                        <span><strong>{event.event_type}</strong><small>{dateTimeText(event.occurred_at)}</small></span>
                        <EventStatusPill event={event} />
                        <span className="run-row-arrow" aria-hidden="true">›</span>
                      </button>
                    ))}
                  </div>
                )}
              </section>
            </>
          )}
        </div>
        {eventContextMenu && active && createPortal(
          <div
            ref={eventContextMenuRef}
            className="event-context-menu"
            role="menu"
            aria-label="关联事件操作"
            style={{ left: eventContextMenu.left, top: eventContextMenu.top }}
            onPointerDown={(pointerEvent) => pointerEvent.stopPropagation()}
          >
            <button
              type="button"
              role="menuitem"
              autoFocus
              onClick={() => {
                const sourceEvent = eventContextMenu.event;
                setEventContextMenu(null);
                onReplayEvent(sourceEvent);
              }}
            >
              手动触发
            </button>
          </div>,
          document.body,
        )}
      </aside>
    </div>
  );
}

// 两个标签共用状态列和整行点击入口，悬停原因仅属于对应的诊断记录。
function EventCheckStatuses({ check }: { check: EventPreflightSummary }) {
  const diagnosis = eventDiagnosisBadge(check);
  return <span className="event-check-statuses">
    <span className={`status-pill status-${preflightStatusClass(check.status)}`}>{preflightStatusLabel(check.status)}</span>
    {diagnosis && <span className={`status-pill status-${diagnosis.visualStatus}`} title={diagnosis.reason}>
      {diagnosis.label}
    </span>}
  </span>;
}

// 只发送所见诊断序号，固定提交和原始日志由后台根据 CI 记录解析。
function RetryDiagnosisButton({ runId, attempt, onRefresh }: {
  runId: string;
  attempt: number;
  onRefresh: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useUpdateGuard(false, busy);
  async function retry() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await api(`/api/preflight-runs/${encodeURIComponent(runId)}/diagnosis/retry`, {
        method: "POST", body: JSON.stringify({ attempt }),
      });
      // 受理后保持禁用，直到新状态或轮次替换旧按钮。
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "重新诊断失败");
      setBusy(false);
    } finally {
      // 其他页面可能已先行发起重试，冲突时也要刷新。
      onRefresh();
    }
  }
  return <>
    <button type="button" className="button secondary compact" disabled={busy} onClick={() => void retry()}
      title="使用本次 CI 的日志和原提交重新诊断，不重跑 CI">
      {busy ? "提交中…" : "重新诊断"}
    </button>
    {error && <span className="diagnosis-retry-error" role="alert">{error}</span>}
  </>;
}

function EventDetailDrawer(props: {
  event: EventSelection | null;
  onRerun: (eventId: string) => void;
  diagnosisRefresh: number;
  onDiagnosisRefresh: () => void;
  active: boolean;
  depth: number;
  onOpenAgent: (runId: string) => void;
  onOpenPreflight: (runId: string) => void;
  onClose: () => void;
}) {
  const { event, active, depth, onClose, onOpenAgent, onOpenPreflight } = props;
  const [detail, setDetail] = useState<EventDetailRecord | null>(null);
  const drawer = useDrawerPosition(`event:${event?.event_id}`, !!detail);
  const [error, setError] = useState("");
  // 确认期间固定用户看到的事件和运行，避免轮询刷新后重跑了别的提交。
  const [rerun, setRerun] = useState<{ eventId: string; ci: EventPreflightSummary } | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [rerunError, setRerunError] = useState("");
  useUpdateGuard(!!rerun, submitting);
  const candidate = rerunCandidate(detail);

  async function confirmRerun() {
    if (!rerun || submitting) return;
    setSubmitting(true);
    try {
      const result = await api<{ event_id: string }>(
        `/api/events/${encodeURIComponent(rerun.eventId)}/preflight/rerun`,
        { method: "POST", body: JSON.stringify({ run_id: rerun.ci.run_id }) },
      );
      props.onRerun(result.event_id);
    } catch (reason) {
      setRerunError(reason instanceof Error ? reason.message : "提交 CI 重跑失败");
    } finally {
      setSubmitting(false);
      setRerun(null);
    }
  }

  useBodyScrollLock(event !== null);

  useEffect(() => {
    const eventId = event?.event_id;
    setRerunError("");
    setRerun(null);
    if (!eventId) {
      setDetail(null);
      setError("");
      return undefined;
    }
    let disposed = false;
    let timer: number | undefined;
    const load = async (): Promise<void> => {
      let refreshAgain = true;
      try {
        const next = await api<EventDetailRecord>(`/api/events/${encodeURIComponent(eventId)}`);
        if (!disposed) {
          setDetail(next);
          setError("");
          refreshAgain = shouldRefreshEventDetail(next);
        }
      } catch (reason) {
        if (!disposed) setError(reason instanceof Error ? reason.message : "事件详情加载失败");
      }
      if (!disposed && refreshAgain) {
        timer = window.setTimeout(() => { void load(); }, 3000);
      }
    };
    setDetail(previous => previous?.event_id === eventId ? previous : null);
    setError("");
    void load();
    return () => {
      disposed = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [event?.event_id, props.diagnosisRefresh]);

  useEffect(() => {
    if (!event || !active || rerun) return undefined;
    const closeOnEscape = (keyboardEvent: KeyboardEvent) => {
      if (keyboardEvent.key === "Escape") onClose();
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [active, event, onClose, rerun]);

  if (!event) return null;
  const current = detail ?? ("event_type" in event ? event : null);
  const timeline = detail && eventTimeline(detail);
  const preflights = detail?.preflights ?? (detail?.preflight ? [detail.preflight] : []);
  const agentRows = detail
    ? buildEventAgentTreeRows(detail.dispatches, detail.agent_runs ?? [])
    : [];
  return (
    <div className="run-drawer-layer" style={drawerLayerStyle(depth)} aria-hidden={!active}>
      <button type="button" className="run-drawer-backdrop" aria-label="关闭事件详情" disabled={!active} onClick={onClose} />
      <aside {...drawer.attributes} className="run-drawer event-detail-drawer" role="dialog" aria-modal={active} aria-label="事件状态详情">
        <header className="run-drawer-head">
          {current ? <div>
            <span className="eyebrow">{current.event_id}</span>
            <h2>{current.event_type}</h2>
            <p>
              <RepositoryName id={current.repository_id} /> · {detail?.change_request_url ? (
                <a
                  className="event-change-request-link"
                  href={detail.change_request_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  aria-label={`打开 ${current.repository_id} #${current.number}`}
                >
                  #{current.number}
                </a>
              ) : `#${current.number}`} · 事件发生于 {dateTimeText(current.occurred_at)}
            </p>
          </div> : <h2>事件状态详情</h2>}
          <div className="run-drawer-actions">
            {current && <EventStatusPill event={current} />}
            <button className="run-drawer-close" aria-label="关闭" disabled={!active} onClick={onClose}>×</button>
          </div>
        </header>
        <div className="run-drawer-body event-detail-body">
          {error && <div className="alert error">{error}</div>}
          {!detail && !error && <div className="empty tall">正在加载事件详情…</div>}
          {detail && (
            <>
              <section className="event-detail-section">
                <div className="event-detail-section-title">
                  <div><span className="eyebrow">EVENT</span><h3>处理结论</h3></div>
                  <EventStatusPill event={detail} />
                </div>
                {timeline && <div className="event-timeline">
                  <span className="event-total"><span>事件总耗时</span><TotalElapsed run={timeline} active={active} /></span>
                  <span title="TRA 首次记录本次事件的时间"><span>发现时间</span><strong>{timeText(timeline.started_at)}</strong></span>
                  <span><span>结束时间</span><strong>{timeline.status === "running"
                    ? (detail.retry_pending ? "等待重试" : "进行中")
                    : timeText(timeline.finished_at)}</strong></span>
                </div>}
                <p className="event-detail-explanation">{eventStatusExplanation(detail)}</p>
                <DiskSpaceWaitNotice wait={detail.disk_wait} />
                <dl className="run-metadata">
                  <div><dt>来源</dt><dd>{detail.origin === "manual" ? "手动触发" : "扫描器"}</dd></div>
                  <div><dt>事件状态</dt><dd>{detail.status}</dd></div>
                  <div><dt>尝试次数</dt><dd>{detail.attempts}</dd></div>
                  {detail.error_code && <div><dt>错误码</dt><dd className="mono">{detail.error_code}</dd></div>}
                  {detail.status === "failed" && <div><dt>自动重试</dt><dd>{detail.retryable === false || detail.retryable === 0 ? "已停止，需修正后手动触发" : "按配置的重试次数执行"}</dd></div>}
                  <div><dt>排队原因</dt><dd>{queueReasonLabel(detail.queue_reason) ?? "—"}</dd></div>
                  {detail.unmatched_reason && (
                    <div><dt>未触发原因</dt><dd>{unmatchedReasonLabel(detail.unmatched_reason) ?? detail.unmatched_reason}</dd></div>
                  )}
                  <div><dt>平台活动</dt><dd>{detail.source_activity_type ?? "—"}</dd></div>
                  <div><dt>平台活动时间</dt><dd>{dateTimeText(detail.source_occurred_at)}</dd></div>
                  <div><dt>来源事件 ID</dt><dd className="mono">{detail.source_event_id ?? "—"}</dd></div>
                  <div><dt>来源事件时间</dt><dd>{dateTimeText(detail.source_event_occurred_at)}</dd></div>
                </dl>
                {detail.error && <pre className="detail-pre detail-error">{detail.error}</pre>}
              </section>
              <section className="event-detail-section">
                <div className="event-detail-section-title">
                  <div><span className="eyebrow">PREFLIGHT / CI</span><h3>本地检查记录</h3></div>
                  <div className="event-ci-actions">
                    {candidate && <button type="button" className="button secondary compact"
                      disabled={submitting || !!candidate.rerun_blocked_reason}
                      title={candidate.rerun_blocked_reason} onClick={() => {
                        setRerunError("");
                        setRerun({ eventId: detail.event_id, ci: candidate });
                      }}>强制重新运行 CI</button>}
                    <span className="event-detail-count">{preflights.length}</span>
                  </div>
                </div>
                {rerunError && <p className="diagnosis-retry-error" role="alert">{rerunError}</p>}
                {!rerunError && candidate?.rerun_blocked_reason && (
                  <p className="ci-rerun-hint">{candidate.rerun_blocked_reason}</p>
                )}
                {preflights.length === 0 ? (
                  <div className="event-detail-empty">本事件没有关联的 Preflight / CI 记录。</div>
                ) : (
                  <div className="event-dispatch-list">
                    {preflights.map((preflight) => (
                      <div className="event-ci-row" key={preflight.run_id}>
                        <button type="button" className="event-record-card event-execution-card" onClick={() => onOpenPreflight(preflight.run_id)}>
                          <span>
                            <strong>{preflight.reused ? "复用历史结果" : "本批次新执行"}</strong>
                            {ciReason(preflight.reuse_reason) && <small className="ci-reason">{ciReason(preflight.reuse_reason)}</small>}
                            <small>{preflight.failed_step ? `失败步骤：${preflight.failed_step}` : `开始于 ${timeText(preflight.started_at)}`}</small>
                            {preflight.peak_rss_bytes != null && <small>内存峰值 {gitBytesText(preflight.peak_rss_bytes)}</small>}
                          </span>
                          <EventElapsed run={preflight} active={active} reused={!!preflight.reused} />
                          <EventCheckStatuses check={preflight} />
                          <span className="run-row-arrow" aria-hidden="true">›</span>
                        </button>
                        {/* 后台仍在等待旧任务结束时，旧接口尚未返回序号，暂不显示不可用的入口。 */}
                        {preflight.diagnosis_attempt != null && canRetryDiagnosis(preflight.status, preflight.diagnosis_status) &&
                          <RetryDiagnosisButton key={preflight.diagnosis_attempt} runId={preflight.run_id}
                            attempt={preflight.diagnosis_attempt} onRefresh={props.onDiagnosisRefresh} />}
                      </div>
                    ))}
                  </div>
                )}
              </section>
              <section className="event-detail-section">
                <div className="event-detail-section-title">
                  <div><span className="eyebrow">AGENT</span><h3>规则与运行</h3></div>
                  <span className="event-detail-count">{agentRows.length}</span>
                </div>
                {/* 跳过的规则没有实际运行，单独说明，不计入 Agent 数量。 */}
                {!!detail.post_ci_skipped_rules?.length && (
                  <p className="event-detail-explanation">
                    更新事件已替代以下规则的旧审核　{detail.post_ci_skipped_rules.join("、")}
                  </p>
                )}
                {agentRows.length === 0 && !detail.post_ci_skipped_rules?.length && (
                  <div className="event-detail-empty">本事件没有产生 Agent 调度。</div>
                )}
                {agentRows.length > 0 && (
                  <div className="event-dispatch-list">
                    {agentRows.map((run) => {
                      const indent = Math.min(run.depth, 6) * 18;
                      return (
                      <button
                        type="button"
                        className={`event-record-card event-execution-card${run.depth > 0 ? " event-record-card-sub-agent" : ""}`}
                        key={run.key}
                        disabled={!run.runId}
                        onClick={() => { if (run.runId) onOpenAgent(run.runId); }}
                      >
                        <span style={{ paddingLeft: indent }}><strong>{run.depth > 0 ? "↳ " : ""}{run.agentName}</strong><small>{run.description}</small></span>
                        <EventElapsed run={run} active={active} />
                        <StatusPill value={run.status} />
                        <span className="run-row-arrow" aria-hidden="true">›</span>
                      </button>
                      );
                    })}
                  </div>
                )}
              </section>
            </>
          )}
        </div>
      </aside>
      <AgentActionConfirmationDialog
        model={rerun && {
          eyebrow: "PREFLIGHT / CI",
          title: "强制重新运行 CI",
          description: "将按当前仓库配置重新执行本地检查，保留原有结果和日志。",
          details: [
            { label: "目标", value: `${rerun.ci.repository_id} · #${rerun.ci.number}` },
            { label: "源提交", value: rerun.ci.head_sha, mono: true },
          ],
          impactTitle: "将更新平台 CI 状态",
          impact: "本次跳过历史结果。通过后按规则启动审核，失败时按仓库配置诊断和更新评论。",
          confirmLabel: "确认重跑",
        }}
        busy={submitting}
        onCancel={() => setRerun(null)}
        onConfirm={() => void confirmRerun()}
      />
    </div>
  );
}

// 并行测试按测试器报告的耗时比较，避免使用分片日志打印顺序推算耗时。
function CITestTimings({ timings }: { timings: NonNullable<PreflightRunDetail["test_timings"]> }) {
  const { shards, slow_files: files } = timings;
  const longest = Math.max(0, ...shards.map(shard => shard.seconds));
  return <>
    {!!shards.length && <details className="ci-options">
      <summary>分片耗时 <span>共 {shards.length} 条记录 · 最慢 {durationLabel(longest)}</span></summary>
      <dl className="ci-script-stages ci-shards">{shards.map((shard, index) =>
        <div key={index}>
          <dt>{shard.step && <small>{shard.step}</small>}分片 {shard.index}/{shard.total} · {shard.files} 个文件</dt>
          <dd>
            <span className="ci-shard-track" aria-hidden="true"><i style={{ width: (100 * shard.seconds / (longest || 1)) + "%" }} /></span>
            {durationLabel(shard.seconds)}
          </dd>
        </div>
      )}</dl>
      <p className="section-note">按 Bun 报告的分片用时比较，最长的分片占满横条。并行分片耗时不能相加。</p>
    </details>}
    {!!files.length && <details className="ci-options">
      <summary>慢测试 <span>按已报告样本累计耗时排序 · {files.length} 个文件</span></summary>
      <dl className="ci-script-stages">{files.map(file =>
        <div key={[file.kind, file.step, file.shard, file.path].join(":")}>
          <dt><small>{file.kind}{file.step && " · " + file.step}{file.shard && " · 分片 " + file.shard} · {file.samples} 条计时</small>{file.path}</dt>
          <dd>{durationLabel(file.seconds)}</dd>
        </div>
      )}</dl>
      <p className="section-note">仅累计日志中有耗时的测试，最多列出 10 个文件。pytest 只统计慢测试摘要，实际用时可能不同。</p>
    </details>}
    {timings.partial && <p className="section-note">记录数量超过分析上限，以上仅展示部分统计。</p>}
  </>;
}

// 历史记录不补零，未执行的阶段不占用详情空间。
function CIPerformance({ detail }: { detail: PreflightRunDetail }) {
  const value = detail.performance ?? {};
  const reason = ciExecutionSummary(detail);
  const labels = {
    disabled: "未开启", hit: "命中", miss: "未命中", fallback: "已回退", interrupted: "已中断", save_failed: "保存失败",
  };
  // 单条命令的等待通常就是纯排队，只有重叠等待或旧记录才需要另列累计值。
  const { queue_only_seconds: idle, queue_seconds: cumulative } = value;
  const showCumulative = cumulative != null && (idle == null || cumulative > idle + 0.01);
  const phases = [
    ["工作区与状态准备", value.setup_seconds], ["查找与恢复", value.restore_seconds],
    ["纯排队（不计超时）", idle || undefined],
    ["依赖安装", value.prepare_seconds], ["快照保存", value.save_seconds],
    ["运行环境恢复", value.runtime_restore_seconds], ["正式检查", value.check_seconds],
    ["运行环境保存", value.runtime_save_seconds], ["清理", value.cleanup_seconds],
  ] as const;
  // 运行刚创建时只有排队初值，等有可展示的指标后再显示面板。
  if (!reason && !detail.test_timings && !value.snapshot && !value.runtime_cache && value.peak_rss_bytes == null && value.command_limit == null
      && !value.script_stages?.length && phases.every(([, seconds]) => seconds == null)) return null;
  return <section className="event-detail-section">
    <div className="event-detail-section-title">
      <h3>CI 耗时与资源</h3>
      <div className="ci-cache-summary">
        {value.snapshot && <span className={value.snapshot === "hit" ? "status-pill status-completed" : "event-detail-count"}>
          依赖快照 · {labels[value.snapshot]}
        </span>}
        {value.runtime_cache && <span className={value.runtime_cache === "hit" ? "status-pill status-completed" : "event-detail-count"}>
          运行环境 · {value.runtime_cache === "miss" && value.runtime_save_seconds != null ? "已新建" : labels[value.runtime_cache]}
        </span>}
      </div>
    </div>
    {reason && <p className="section-note">{reason}</p>}
    {/* 命中范围与未命中依据均来自本次实际恢复时的本机元数据。 */}
    {value.snapshot_reason && <p className="section-note">依赖快照 · {value.snapshot_reason}</p>}
    {value.runtime_cache_reason && <p className="section-note">运行环境 · {value.runtime_cache_reason}</p>}
    <dl className="ci-times">
      {/* 峰值按同一时刻的进程树汇总，历史记录没有样本时不补零。 */}
      {value.peak_rss_bytes != null && <div><dt>内存峰值（RSS）</dt><dd>{gitBytesText(value.peak_rss_bytes)}</dd></div>}
      {phases.map(([name, seconds]) => seconds != null &&
        <div key={name}><dt>{name}</dt><dd>{durationLabel(seconds)}</dd></div>)}
    </dl>
    {value.peak_rss_bytes != null && <p className="section-note">
      约每 0.5 秒合计本次 CI 命令及其子进程的驻留内存，取最高值。共享内存可能重复计入，短时峰值可能漏采。
    </p>}
    {value.command_limit != null && <p className="section-note">
      最近一次调度上限 {value.command_limit} 条命令 · {value.limit_reason}
      {showCumulative && <> · 各命令累计排队 {durationLabel(cumulative)}{idle == null
        ? "（已计入阶段耗时）" : "（含并行重叠时间）"}</>}
    </p>}
    {/* 按脚本输出顺序显示，每个并行分支单独计时。 */}
    {!!value.script_stages?.length && <details className="ci-options" open>
      <summary>脚本内部耗时 <span>{value.script_stages.length} 个阶段</span></summary>
      <dl className="ci-script-stages">{value.script_stages.map((stage, index) =>
        <div key={index}><dt><small>{stage.step}</small>{stage.name}</dt><dd>{durationLabel(stage.seconds)}</dd></div>
      )}</dl>
      <p className="section-note">按日志标题之间的时间估算。并行步骤的耗时可能重叠。</p>
    </details>}
    {detail.test_timings && <CITestTimings timings={detail.test_timings} />}
  </section>;
}

// 保留本页已经收到的详情和日志，避免清理提示覆盖用户正在阅读的内容。
function RunRemovedNotice({ loaded }: { loaded: boolean }) {
  return <div className="alert" role="status">
    {loaded ? "运行记录已清理，已停止刷新。以下为清理前加载的内容。" : "运行记录不存在或已清理。"}
  </div>;
}

function PreflightRunDetailDrawer(props: {
  runId: string;
  onDiagnosisRefresh?: () => void;
  depth: number;
  onClose: () => void;
}) {
  const { runId, depth, onClose } = props;
  const [detail, setDetail] = useState<PreflightRunDetail | null>(null);
  const [error, setError] = useState("");
  const [logs, setLogs] = useState<RunLog[]>([]);
  const [streamError, setStreamError] = useState("");
  const [removed, setRemoved] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [diagnosisRunId, setDiagnosisRunId] = usePageLocation<string | null>(`diagnosis:${runId}`, null);
  const [diagnosisRefresh, setDiagnosisRefresh] = useState(0);
  const [copyNotice, setCopyNotice] = useState("");
  const liveOutputRef = useRef<HTMLPreElement | null>(null);
  const drawer = useDrawerPosition(`ci:${runId}`, !!detail);
  const savedLogTop = useRef(drawer.logTop);
  const followOutput = useRef(drawer.logTop == null);

  useBodyScrollLock(Boolean(runId));
  useUpdateGuard(false, cancelling);

  useEffect(() => {
    if (removed) return;
    const controller = new AbortController();
    let timer: number | undefined;
    const load = async (): Promise<void> => {
      let refreshAgain = true;
      try {
        const next = await api<PreflightRunDetail>(`/api/preflight-runs/${encodeURIComponent(runId)}`, {
          signal: controller.signal,
        });
        if (!controller.signal.aborted) {
          setDetail(next);
          setError("");
          refreshAgain = shouldRefreshPreflight(next);
        }
      } catch (reason) {
        if (controller.signal.aborted) return;
        if (isNotFound(reason)) {
          setRemoved(true);
          return;
        }
        setError(reason instanceof Error ? reason.message : "本地 CI 详情加载失败");
      }
      if (!controller.signal.aborted && refreshAgain) {
        timer = window.setTimeout(() => { void load(); }, 1000);
      }
    };
    // 重试只刷新诊断，不重新打开日志流或重置滚动位置。
    setDetail(previous => previous?.run_id === runId ? previous : null);
    setError("");
    setCopyNotice("");
    void load();
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [runId, diagnosisRefresh, removed]);

  useEffect(() => {
    if (removed) return;
    const controller = new AbortController();
    setLogs([]);
    setStreamError("");
    void streamPreflightLogs(
      runId,
      0,
      controller.signal,
      (log) => {
        setLogs((current) => (
          current.some((item) => item.id === log.id) ? current : [...current, log]
        ));
      },
    ).then((end) => {
      // 正常结束后，诊断和附件投递可能还需要继续刷新。
      if (!controller.signal.aborted && end === "removed") setRemoved(true);
    }).catch((reason) => {
      if (!controller.signal.aborted) {
        setStreamError(reason instanceof Error ? reason.message : "CI 实时日志连接中断");
      }
    });
    return () => controller.abort();
  }, [runId, removed]);

  // 日志流可能分批抵达，等内容足够长再结束恢复；向上阅读时不抢回滚动位置。
  const hasDetail = !!detail;
  useLayoutEffect(() => {
    const output = liveOutputRef.current;
    if (!output) return;
    if (savedLogTop.current != null) {
      output.scrollTop = savedLogTop.current;
      if (output.scrollTop >= savedLogTop.current - 1) savedLogTop.current = undefined;
    } else if (followOutput.current) {
      output.scrollTop = output.scrollHeight;
    }
  }, [logs, hasDetail]);

  useEffect(() => {
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !diagnosisRunId) onClose();
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [onClose, diagnosisRunId]);

  async function cancelManualPreflight() {
    if (!detail || detail.trigger_source === "event" || detail.status !== "running") return;
    setCancelling(true);
    setError("");
    try {
      const result = await api<{ accepted: boolean; reason: string }>(
        `/api/preflight-runs/${encodeURIComponent(runId)}/cancel`,
        { method: "POST" },
      );
      if (!result.accepted) setError(result.reason);
      setDetail((current) => current ? { ...current, cancel_requested: true, phase: "cancelling" } : current);
    } catch (reason) {
      if (isNotFound(reason)) setRemoved(true);
      else setError(reason instanceof Error ? reason.message : "取消手动 CI 失败");
    } finally {
      setCancelling(false);
    }
  }

  const liveOutput = logs.map((log) => {
    if (log.event_type === "disk_wait") return "\n[暂停] 磁盘空间不足，等待恢复后自动重跑\n";
    if (log.event_type === "git_progress") {
      try {
        const progress = JSON.parse(log.payload) as Partial<GitCommandDetail>;
        return `[Git] ${progress.operation ?? "Git 操作"} · ${progress.state ?? "运行中"} · 总耗时 ${progress.elapsed_seconds ?? 0} 秒${progress.timeout_kind === "idle" ? ` · ${gitProgressText(progress)}` : ""}\n`;
      } catch {
        return `${log.payload}\n`;
      }
    }
    if (log.event_type === "completed") {
      try {
        const result = JSON.parse(log.payload) as { status?: string };
        return `\n[完成] ${preflightStatusLabel(result.status)}\n`;
      } catch {
        return `\n[完成] ${log.payload}\n`;
      }
    }
    return log.payload;
  }).join("");
  // 总耗时包含排队，单步统计只比较同仓库、同名且命令相同的成功样本。
  const activeSteps = detail?.steps.filter(step => step.status === "running") ?? [];
  const progressLabel = activeSteps.length > 1 ? `${activeSteps.length} 个步骤并行中`
    : activeSteps.length ? `步骤 ${activeSteps[0].step_index + 1}：${activeSteps[0].name}`
    : preflightPhaseLabel(detail?.phase);
  const slowest = detail?.steps.filter(step => step.started_at && step.finished_at)
    .sort((a, b) => (b.finished_at! - b.started_at!) - (a.finished_at! - a.started_at!))[0];

  return (
    <div className="run-drawer-layer" style={drawerLayerStyle(depth)}>
      <button type="button" className="run-drawer-backdrop" aria-label="关闭本地 CI 详情" onClick={onClose} />
      <aside {...drawer.attributes} className="run-drawer event-detail-drawer" role="dialog" aria-modal="true" aria-label="本地 CI 运行详情">
        <header className="run-drawer-head">
          <div>
            <span className="eyebrow">{runId}</span>
            <h2>本地 Preflight / CI</h2>
            {detail && (
              <p>
                <RepositoryName id={detail.repository_id} /> · {detail.number ? (
                  <ChangeRequestNumberLink
                    repositoryId={detail.repository_id}
                    number={detail.number}
                    url={detail.change_request_url}
                  />
                ) : detail.branch ?? "默认分支"} · {detail.trigger_source === "warmup" ? "可信分支预热" : detail.trigger_source === "manual" ? "手动执行" : detail.event_type ?? "事件检查"}
              </p>
            )}
          </div>
          <div className="run-drawer-actions">
            {detail && <span className={`status-pill status-${preflightStatusClass(detail.status)}`}>{preflightStatusLabel(detail.status)}</span>}
            {!removed && detail && detail.trigger_source !== "event" && detail.status === "running" && (
              <button
                type="button"
                className="button danger compact"
                disabled={cancelling || Boolean(detail.cancel_requested)}
                onClick={() => { void cancelManualPreflight(); }}
              >{detail.cancel_requested || cancelling ? "取消中…" : "取消 CI"}</button>
            )}
            <button className="run-drawer-close" aria-label="关闭" onClick={onClose}>×</button>
          </div>
        </header>
        <div className="run-drawer-body event-detail-body">
          {removed ? <RunRemovedNotice loaded={!!detail || !!liveOutput} /> : error && <div className="alert error">{error}</div>}
          {!detail && removed && liveOutput && <pre className="detail-pre preflight-live-output">{liveOutput}</pre>}
          {!removed && !detail && !error && <div className="empty tall">正在加载本地 CI 详情…</div>}
          {detail && (
            <>
              <CIPerformance detail={detail} />
              <section className="event-detail-section preflight-live-section">
                <div className="event-detail-section-title">
                  <div><span className="eyebrow">LIVE</span><h3>实时执行过程</h3></div>
                  <span className="event-detail-count">{detail.status === "running" ? progressLabel : preflightStatusLabel(detail.status)}</span>
                </div>
                {activeSteps.length > 1 && <p className="muted">{activeSteps.map(step => step.name).join(" · ")}</p>}
                {!removed && streamError && <div className="alert error">{streamError}；步骤状态仍会继续刷新。</div>}
                <DiskSpaceWaitNotice wait={detail.disk_wait} />
                <pre ref={liveOutputRef} className="detail-pre preflight-live-output" onScroll={({ currentTarget }) => {
                  followOutput.current = followsLogEnd(currentTarget);
                  if (!followOutput.current) savedLogTop.current = undefined;
                }}>{liveOutput || (!removed && detail.status === "running" ? "正在等待 CI 输出…" : detail.output || "该历史记录没有实时日志")}</pre>
                {/* 通过后只清理历史报告，避免让用户误以为还在发布成功日志。 */}
                {!removed && ["queued", "running"].includes(detail.log_delivery?.status ?? "") && <p className="muted">
                  {detail.log_delivery?.cleanup_only ? "正在清理此 PR 的历史 CI 报告…" : "CI 状态已回写，正在后台发布完整日志并补充平台链接…"}
                </p>}
                {detail.log_upload?.status === "completed" && detail.log_upload.url && <p><a href={detail.log_upload.url} target="_blank" rel="noreferrer">查看平台上的完整 CI 日志</a></p>}
                {detail.log_upload?.status === "failed" && <div className="alert error">完整日志发布失败，不影响 CI 结果：{detail.log_upload.error}</div>}
                {detail.log_delivery?.status === "failed" && detail.log_upload?.status !== "failed" && <div className="alert error">
                  {detail.log_delivery.cleanup_only ? "历史 CI 报告清理失败" : "完整日志链接发布失败"}，不影响 CI 结果。{detail.log_delivery.error}
                </div>}
              </section>
              {detail.diagnosis && <section className="event-detail-section">
                <div className="event-detail-section-title">
                  <div><span className="eyebrow">DIAGNOSIS</span><h3>失败诊断报告</h3></div>
                  <span className="event-detail-count">{diagnosisStatusLabel(detail.diagnosis.status)}</span>
                </div>
                <p>诊断 Agent：{detail.diagnosis.agent_name || "未指定"}</p>
                <div className="button-group">
                  {detail.diagnosis.report && <button type="button" className="button secondary compact" onClick={() => {
                    void copyDiagnosisMarkdown(detail.diagnosis!.report).then(() => setCopyNotice("Markdown 已复制"))
                      .catch(reason => setCopyNotice(reason instanceof Error ? reason.message : "复制失败"));
                  }}>复制 Markdown</button>}
                  {detail.diagnosis.agent_run_id && <button type="button" className="button secondary compact" onClick={() => setDiagnosisRunId(detail.diagnosis!.agent_run_id!)}>查看诊断运行</button>}
                  {!removed && detail.trigger_source === "event" && detail.diagnosis.attempt != null && canRetryDiagnosis(detail.status, detail.diagnosis.status) &&
                    <RetryDiagnosisButton key={detail.diagnosis.attempt} runId={runId} attempt={detail.diagnosis.attempt}
                      onRefresh={() => {
                        setDiagnosisRefresh(value => value + 1);
                        props.onDiagnosisRefresh?.();
                      }} />}
                </div>
                {copyNotice && <p role="status">{copyNotice}</p>}
                {detail.diagnosis.error && <pre className="detail-pre detail-error">{detail.diagnosis.error}</pre>}
                {detail.diagnosis.comment_error && <div className="alert error">报告已保存在本地，评论同步失败：{detail.diagnosis.comment_error}</div>}
                {detail.diagnosis.report && <div className="run-result-message"><MarkdownMessage>{detail.diagnosis.report}</MarkdownMessage></div>}
                {!!detail.diagnosis_history?.length && <details className="diagnosis-history">
                  <summary>历史诊断（{detail.diagnosis_history.length}）</summary>
                  {detail.diagnosis_history.map(item => <div key={item.attempt} className="event-dispatch-card">
                    <div className="button-group">
                      <strong>第 {item.attempt} 次 · {diagnosisStatusLabel(item.status)}</strong>
                      <span>{item.agent_name} · {timeText(item.created_at)}</span>
                      {item.agent_run_id && <button type="button" className="button secondary compact"
                        onClick={() => setDiagnosisRunId(item.agent_run_id!)}>查看诊断运行</button>}
                    </div>
                    {item.error && <pre className="detail-pre detail-error">{item.error}</pre>}
                    {item.comment_error && <p>评论同步失败：{item.comment_error}</p>}
                  </div>)}
                </details>}
              </section>}
              <section className="event-detail-section">
                <div className="event-detail-section-title"><div><span className="eyebrow">RESULT</span><h3>执行结论</h3></div></div>
                <dl className="run-metadata">
                  <div><dt>失败步骤</dt><dd>{detail.failed_step ?? "—"}</dd></div>
                  <div><dt>退出码</dt><dd>{detail.exit_code ?? "—"}</dd></div>
                  <div><dt>触发来源</dt><dd>{detail.trigger_source === "warmup" ? "可信分支自动预热" : detail.trigger_source === "manual" ? "仓库手动执行" : "MR / PR 事件"}</dd></div>
                  <div><dt>当前阶段</dt><dd>{progressLabel}</dd></div>
                  <div><dt>分支</dt><dd>{detail.branch ?? "—"}</dd></div>
                  <div><dt>Head SHA</dt><dd>{detail.head_sha}</dd></div>
                  <div><dt>依赖缓存</dt><dd>{detail.cache_path ?? "未启用"}</dd></div>
                  <div><dt>配置版本</dt><dd>{detail.config_revision}</dd></div>
                  <div><dt>执行次数</dt><dd>{detail.attempts}</dd></div>
                  <div><dt>开始时间</dt><dd>{timeText(detail.started_at)}</dd></div>
                  <div><dt>结束时间</dt><dd>{timeText(detail.finished_at)}</dd></div>
                  <div><dt>总耗时</dt><dd>{durationText(detail.started_at, detail.finished_at)}</dd></div>
                  <div><dt>平台状态回写</dt><dd>{detail.trigger_source !== "event" ? "独立 CI 不回写" : detail.status === "superseded" ? "检查已过期" : detail.status_published ? "成功" : "未完成"}</dd></div>
                </dl>
                {detail.error && <><h4>{detail.status === "superseded" ? "跳过原因" : "错误信息"}</h4><pre className="detail-pre detail-error">{detail.error}</pre></>}
                <h4>命令步骤</h4>
                {slowest && detail.steps.length > 1 && <p className="muted">已结束步骤中用时最长的是 <strong>{slowest.name}</strong>，用时 {(slowest.finished_at! - slowest.started_at!).toFixed(2)} 秒。</p>}
                {(detail.steps ?? []).length === 0 ? (
                  <div className="event-detail-empty">该记录没有步骤级快照，可能由旧版本服务创建。</div>
                ) : (
                  <div className="preflight-step-run-list">
                    {detail.steps.map((step) => (
                      <article className="preflight-step-run-card" key={`${step.step_index}:${step.name}`}>
                        <header>
                          <span><strong>{step.step_index + 1}. {step.name}</strong><small>参数数组按本次运行配置固化</small></span>
                          <span className={`status-pill status-${preflightStepStatusClass(step.status)}`}>{preflightStepStatusLabel(step.status)}</span>
                        </header>
                        <pre className="preflight-step-command">{JSON.stringify(step.command, null, 2)}</pre>
                        <dl>
                          <div><dt>超时</dt><dd>{step.timeout_seconds === null || step.timeout_seconds === undefined ? "—" : `${step.timeout_seconds} 秒`}</dd></div>
                          <div><dt>耗时</dt><dd>{step.started_at && step.finished_at ? `${(step.finished_at - step.started_at).toFixed(2)} 秒` : step.started_at ? durationText(step.started_at) : "—"}</dd></div>
                          <div><dt>退出码</dt><dd>{step.exit_code ?? "—"}</dd></div>
                          <div><dt>开始时间</dt><dd>{timeText(step.started_at)}</dd></div>
                        </dl>
                        {step.history_average_seconds != null && <small className="ci-history">
                          近期成功均值 {step.history_average_seconds.toFixed(2)} 秒 · 最近 10 次 CI 中有 {step.history_count} 个同命令样本
                        </small>}
                        {step.error && <pre className="preflight-step-error">{step.error}</pre>}
                      </article>
                    ))}
                  </div>
                )}
                <h4>检查输出</h4>
                <pre className={`detail-pre ${["failure", "timed_out", "error"].includes(detail.status) ? "detail-error" : ""}`}>{detail.status === "running" ? "运行中，完整有界输出将在结束后固化；请查看上方实时执行过程。" : detail.output || "暂无输出"}</pre>
              </section>
              <section className="event-detail-section">
                <div className="event-detail-section-title">
                  <div><span className="eyebrow">EVENTS</span><h3>关联事件</h3></div>
                  <span className="event-detail-count">{detail.linked_events.length}</span>
                </div>
                <div className="event-linked-list">
                  {detail.linked_events.length === 0 && (
                    <div className="event-detail-empty">
                      {detail.trigger_source !== "event"
                        ? "独立 CI 不绑定 MR / PR 事件，也不会触发 Agent。"
                        : "当前 CI 记录没有可读取的关联事件。"}
                    </div>
                  )}
                  {detail.linked_events.map((event) => (
                    <div key={event.event_id}><strong>{event.event_type}</strong><span>{event.reused ? "复用历史结果" : "本批次新执行"} · {dateTimeText(event.occurred_at)}</span></div>
                  ))}
                </div>
              </section>
            </>
          )}
        </div>
      </aside>
      {diagnosisRunId && <AgentRunDetailDrawer key={diagnosisRunId} initialRunId={diagnosisRunId} depth={depth + 1}
        onClose={() => setDiagnosisRunId(null)} onRefresh={() => {}} />}
    </div>
  );
}

type RunDrawerTab = "messages" | "result" | "context";

function durationText(startedAt: number, finishedAt?: number | null): string {
  const totalSeconds = Math.max(0, Math.floor((finishedAt ?? Date.now() / 1000) - startedAt));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) return `${hours}小时 ${minutes}分钟`;
  if (minutes > 0) return `${minutes}分钟 ${seconds}秒`;
  return `${seconds}秒`;
}

function modelSettingSourceLabel(source?: string | null): string {
  const labels: Record<string, string> = {
    agent: "Agent 覆盖",
    agent_fallback: "Agent 回退",
    runtime: "运行时默认",
    global: "全局默认",
    temporary_global: "临时全局模型",
    global_fallback: "全局回退",
    model_selection: "模型节点",
    provider: "Provider 默认",
    provider_default: "Provider 默认",
    codex_user: "Codex 用户配置",
    codex_default: "Codex / 账号默认",
    unsupported: "模型不支持",
    compatibility_downgrade: "上游兼容降级",
  };
  return source ? labels[source] ?? source : "来源未记录";
}

function modelSettingText(
  value: string | null | undefined,
  source: string | null | undefined,
  fallback = "模型默认",
): string {
  return `${value || fallback} · ${modelSettingSourceLabel(source)}`;
}

function modelExecutionModeLabel(mode?: string | null): string {
  if (mode === "model") return "模型基座";
  if (mode === "cli") return "Codex CLI";
  return "历史运行未记录";
}

function modelFastModeLabel(mode?: string | null): string {
  if (mode === "fast") return "快速";
  if (mode === "standard") return "标准";
  return mode || "模型默认";
}

function modelVerbosityLabel(verbosity?: string | null): string {
  const labels: Record<string, string> = { low: "低", medium: "中", high: "高" };
  return verbosity ? labels[verbosity] ?? verbosity : "模型默认";
}

function runTargetText(run: RunSummary): string {
  if (run.repository_id && run.change_request_number !== undefined && run.change_request_number !== null) {
    return `${run.repository_id} · #${run.change_request_number}`;
  }
  if (run.trigger_source === "schedule" && run.repository_id) {
    return `${run.repository_id} · ${run.trigger_context?.branch || "默认分支"}`;
  }
  return run.resource_key;
}

function ChangeRequestNumberLink(props: {
  repositoryId?: string | null;
  number: number;
  url?: string | null;
}) {
  const { repositoryId, number, url } = props;
  if (!url) return <>#{number}</>;
  return (
    <a
      className="event-change-request-link"
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      aria-label={`打开 ${repositoryId ?? "变更请求"} #${number}`}
    >
      #{number}
    </a>
  );
}

function RunTargetLabel({ run }: { run: RunSummary }) {
  if (
    run.repository_id
    && run.change_request_number !== undefined
    && run.change_request_number !== null
  ) {
    return (
      <>
        <RepositoryName id={run.repository_id} /> · <ChangeRequestNumberLink
          repositoryId={run.repository_id}
          number={run.change_request_number}
          url={run.change_request_url}
        />
      </>
    );
  }
  if (run.trigger_source === "schedule" && run.repository_id) {
    return <><RepositoryName id={run.repository_id} /> · {run.trigger_context?.branch || "默认分支"}</>;
  }
  return <>{run.resource_key}</>;
}

function AgentRunDetailDrawer(props: {
  initialRunId: string;
  depth?: number;
  onClose: () => void;
  onRefresh: () => void;
}) {
  // 父层用运行 ID 作为组件键，切换记录时重建，版本恢复时保留各层自己的页签。
  const selectedId = props.initialRunId;
  const drawerKey = `${props.depth ?? 0}:${selectedId}`;
  const [detail, setDetail] = useState<RunDetail | null>(null);
  const [logs, setLogs] = useState<RunLog[]>([]);
  const [removed, setRemoved] = useState(false);
  const [error, setError] = useState("");
  const [cancelling, setCancelling] = useState(false);
  const [cancelConfirmationOpen, setCancelConfirmationOpen] = useState(false);
  // 新打开的运行先展示详情，自动更新时优先恢复用户正在阅读的页签。
  const [drawerTab, setDrawerTab] = usePageLocation<RunDrawerTab>(`agentTab:${drawerKey}`, "context");
  const [childRunId, setChildRunId] = usePageLocation<string | null>(`child:${drawerKey}`, null);
  const drawer = useDrawerPosition(`agent:${drawerKey}`, !!detail);
  // 页签与消息视图共用一份归一化结果，详情轮询不重复解析大段工具输出。
  const [messageFilter, setMessageFilter] = usePageLocation<MessageFilter>(`messageFilter:${drawerKey}`, "all");
  const messages = useMemo(() => presentRunLogs(logs), [logs]);
  const timeline = useMemo(() => buildRunTimeline(messages, detail?.final_message), [messages, detail?.final_message]);
  const visibleMessageCount = timeline.counts.rounds ? `${timeline.counts.rounds} 轮` : `${messages.length} 条`;

  useBodyScrollLock(true);
  useUpdateGuard(false, cancelling);

  function openRun(runId: string) {
    setCancelConfirmationOpen(false);
    setChildRunId(runId);
  }

  function closeDrawer() {
    setCancelConfirmationOpen(false);
    setDetail(null);
    setLogs([]);
    setError("");
    setChildRunId(null);
    props.onClose();
  }

  // 仅在查看进行中的运行详情时刷新计时，切换运行或关闭面板后取消在途请求。
  const watchTiming = !removed && drawerTab === "context" && !childRunId && detail?.run_id === selectedId
    && agentTimingLive(detail);
  useEffect(() => {
    if (!watchTiming) return;
    const controller = new AbortController();
    let timer: number;
    async function refreshTiming() {
      try {
        const next = await api<RunDetail>(`/api/runs/${encodeURIComponent(selectedId)}`, { signal: controller.signal });
        if (!controller.signal.aborted) setDetail(next);
      } catch (reason) {
        if (controller.signal.aborted) return;
        if (isNotFound(reason)) {
          setRemoved(true);
          return;
        }
        // 暂时断线时保留上一次数据，下次刷新继续尝试。
      }
      if (!controller.signal.aborted) timer = window.setTimeout(refreshTiming, 5000);
    }
    // 默认页签打开时已经拿到首份详情，等下个采样周期再请求。
    timer = window.setTimeout(refreshTiming, 5000);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [selectedId, watchTiming]);

  async function cancelSelectedRun() {
    if (!detail) return;
    setCancelling(true);
    setError("");
    try {
      const result = await api<{ accepted: boolean; reason: string }>(
        `/api/runs/${encodeURIComponent(selectedId)}/cancel`,
        { method: "POST" },
      );
      if (!result.accepted) setError(result.reason);
      setDetail(await api<RunDetail>(`/api/runs/${encodeURIComponent(selectedId)}`));
      props.onRefresh();
    } catch (reason) {
      if (isNotFound(reason)) setRemoved(true);
      else setError(reason instanceof Error ? reason.message : "取消运行失败");
    } finally {
      setCancelConfirmationOpen(false);
      setCancelling(false);
    }
  }

  const cancelConfirmation = useMemo<AgentActionConfirmation | null>(() => {
    if (removed || !cancelConfirmationOpen || !detail) return null;
    return {
      eyebrow: "RUN CANCELLATION",
      title: `取消 ${detail.agent_name} 的本次运行？`,
      description: "取消请求提交后，本次运行将进入终止流程。",
      details: [
        { label: "Agent", value: detail.agent_name },
        { label: "仓库 / MR / PR", value: runTargetText(detail) },
        { label: "运行 ID", value: selectedId, mono: true },
        { label: "当前状态", value: statusLabel(detail.status) },
      ],
      impactTitle: "将递归取消本次运行",
      impact: "本次运行的全部 sub-agent 也会收到取消请求；正在执行的 Codex 或 Git 进程组可能被终止。",
      confirmLabel: "确认取消运行",
      dangerous: true,
    };
  }, [removed, cancelConfirmationOpen, detail, selectedId]);

  useEffect(() => {
    // 清理通知和详情 404 均可先到，停止另一条请求时不能重置已加载的消息。
    if (removed) return;
    const controller = new AbortController();
    setDetail(null);
    setLogs([]);
    setError("");
    void (async () => {
      try {
        const [run, initialLogs] = await Promise.all([
          api<RunDetail>(`/api/runs/${encodeURIComponent(selectedId)}`, { signal: controller.signal }),
          initialRunLogs(selectedId, controller.signal, drawer.messages?.lastId),
        ]);
        if (controller.signal.aborted) return;
        setDetail(run);
        setLogs(initialLogs);
        const cursor = initialLogs.at(-1)?.id ?? 0;
        const end = await streamRunLogs(selectedId, cursor, controller.signal, (log) => {
          setLogs((current) => current.some((item) => item.id === log.id) ? current : [...current, log]);
        });
        if (controller.signal.aborted) return;
        if (end === "removed") {
          setRemoved(true);
          return;
        }
        const latest = await api<RunDetail>(`/api/runs/${encodeURIComponent(selectedId)}`, { signal: controller.signal });
        if (!controller.signal.aborted) {
          setDetail(latest);
          props.onRefresh();
        }
      } catch (reason) {
        if (controller.signal.aborted) return;
        if (isNotFound(reason)) setRemoved(true);
        else setError(reason instanceof Error ? reason.message : "日志连接失败");
      }
    })();
    return () => controller.abort();
  }, [selectedId, removed]);

  useEffect(() => {
    const closeOnEscape = (event: KeyboardEvent) => {
      if (
        event.key === "Escape"
        && childRunId === null
        && !cancelConfirmation
        && !cancelling
      ) {
        closeDrawer();
      }
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => {
      window.removeEventListener("keydown", closeOnEscape);
    };
  }, [cancelConfirmation, cancelling, selectedId, childRunId]);

  return (
    <>
      <div
        className={`run-drawer-layer${childRunId ? " run-drawer-layer-inactive" : ""}`}
        style={drawerLayerStyle(props.depth ?? 0)}
        aria-hidden={childRunId !== null}
      >
          <button className="run-drawer-backdrop" aria-label="关闭运行详情" disabled={childRunId !== null} onClick={closeDrawer} />
          <aside {...drawer.attributes} className="run-drawer layered-detail-drawer" role="dialog" aria-modal="true" aria-label="Agent 运行详情">
            <header className="run-drawer-head">
              <div>
                <span className="eyebrow">{detail?.run_id ?? selectedId}</span>
                <h2>{detail?.agent_name ?? (removed ? "Agent 运行详情" : "正在加载…")}</h2>
                {detail && <p><RunTargetLabel run={detail} /> · {detail.rule_name ?? "Sub-agent 调用"}</p>}
              </div>
              <div className="run-drawer-actions">
                {!removed && detail && (["queued", "preparing", "running"].includes(detail.status)) && (
                  <button className="button danger" disabled={cancelling} onClick={() => setCancelConfirmationOpen(true)}>
                    {cancelling ? "取消中…" : "取消运行"}
                  </button>
                )}
                {detail && <StatusPill value={detail.status} />}
                <button className="run-drawer-close" aria-label="关闭" onClick={closeDrawer}>×</button>
              </div>
            </header>
            <nav className="run-drawer-tabs" aria-label="运行详情分类">
              <button className={drawerTab === "context" ? "active" : ""} onClick={() => setDrawerTab("context")}>运行详情</button>
              <button className={drawerTab === "result" ? "active" : ""} onClick={() => setDrawerTab("result")}>最终结果</button>
              <button className={drawerTab === "messages" ? "active" : ""} onClick={() => setDrawerTab("messages")}>消息 <span>{visibleMessageCount}</span></button>
            </nav>
            <div className="run-drawer-body">
              {removed ? <RunRemovedNotice loaded={!!detail} /> : error && <div className="alert error">{error}</div>}
              {!removed && !detail && !error && <div className="empty tall">正在加载运行详情…</div>}
              {detail?.waits?.filter((wait) => wait.kind === "ci").map((wait) => (
                <div key={wait.wait_key} className={`alert ci-wait-note ${wait.status === "timed_out" ? "error" : ""}`} role="status">
                  远端 CI · PR/MR #{wait.wait_key.split(":")[0]} · {wait.status === "waiting" ? "等待中" : wait.status === "timed_out" ? "等待超时，待处理" : "等待已结束"}
                  <br />开始：{timeText(wait.started_at)} · 截止：{timeText(wait.deadline)}（轮询不重置期限）
                  {wait.status === "timed_out" && <p>保留已发布的远端 PR 和分支；临时工作区随任务树结束清理，不会自动从头重跑或合并。</p>}
                </div>
              ))}
              {detail && drawerTab === "messages" && (
                <RunMessageFeed
                  logs={logs}
                  timeline={timeline}
                  filter={messageFilter}
                  onFilter={setMessageFilter}
                  live={!removed && agentTimingLive(detail)}
                  initialScrollTop={drawer.logTop}
                  initialPosition={drawer.messages}
                  active={childRunId === null}
                  running={!removed && detail.status === "running"}
                  onOpenRun={openRun}
                />
              )}
              {detail && drawerTab === "result" && (
                <div className="run-result-panel">
                  <div className="run-result-summary">
                    <div><span>状态</span><StatusPill value={detail.status} /></div>
                    <div><span>本次尝试总耗时</span><TotalElapsed run={detail} active={!removed && !childRunId} /></div>
                    <div><span>配置版本</span><strong>{shortRevision(detail.config_revision)}</strong></div>
                  </div>
                  <h3>Agent 最终消息</h3>
                  {detail.model_snapshot?.reasoning_effort_source === "compatibility_downgrade" && (
                    <div className="alert" role="status">
                      推理参数已兼容降级：配置 {detail.model_snapshot.configured_reasoning_effort} → 实际请求 {detail.model_snapshot.reasoning_effort ?? "不传 effort（上游默认）"}。可在消息或运行详情中查看原始错误和降级轨迹。
                    </div>
                  )}
                  {detail.final_message
                    ? <div className="run-result-message"><MarkdownMessage>{detail.final_message}</MarkdownMessage></div>
                    : <pre className={`detail-pre ${detail.error ? "detail-error" : ""}`}>{detail.error ?? "暂无最终消息"}</pre>}
                  {detail.usage && <><h3>用量</h3><pre className="detail-pre">{JSON.stringify(detail.usage, null, 2)}</pre></>}
                </div>
              )}
              {detail && drawerTab === "context" && (
                <div className="detail-tabs run-context-panel">
                  <AgentTiming run={detail} active={!removed && !childRunId} />
                  <details open>
                    <summary>运行信息</summary>
                    <dl className="run-metadata">
                      <div><dt>运行 ID</dt><dd>{detail.run_id}</dd></div>
                      {detail.error_code && <div><dt>错误码</dt><dd className="mono">{detail.error_code}</dd></div>}
                      {["failed", "timed_out"].includes(detail.status) && <div><dt>自动重试</dt><dd>{detail.retryable === false || detail.retryable === 0 ? "已停止，需修正后手动触发" : "按配置的重试次数执行"}</dd></div>}
                      <div><dt>触发规则</dt><dd>{detail.rule_name ?? "Sub-agent 调用"}</dd></div>
                      <div><dt>触发来源</dt><dd>{detail.trigger_source === "schedule" ? "定时触发" : "MR / PR 事件"}</dd></div>
                      {executionPhaseLabel(detail)
                        ? <div><dt>当前阶段</dt><dd>{executionPhaseLabel(detail)}</dd></div>
                        : <div><dt>排队原因</dt><dd>{queueReasonLabel(detail.queue_reason) ?? "—"}</dd></div>}
                      <div><dt>开始时间</dt><dd>{timeText(detail.started_at)}</dd></div>
                      <div><dt>结束时间</dt><dd>{timeText(detail.finished_at)}</dd></div>
                      {detail.trigger_source === "schedule" && (
                        <>
                          <div><dt>计划时间</dt><dd>{dateTimeText(detail.trigger_context?.scheduled_at)}</dd></div>
                          <div><dt>周期实例</dt><dd className="mono">{detail.trigger_context?.occurrence_id ?? "—"}</dd></div>
                          <div><dt>默认分支</dt><dd>{detail.trigger_context?.branch || "—"}</dd></div>
                          <div><dt>Head SHA</dt><dd className="mono">{detail.trigger_context?.head_sha || "—"}</dd></div>
                        </>
                      )}
                      <div><dt>模型会话</dt><dd>{detail.thread_id ?? "—"}</dd></div>
                      <div><dt>执行模式</dt><dd>{modelExecutionModeLabel(detail.model_snapshot?.execution_mode)}</dd></div>
                      <div><dt>Provider</dt><dd>{detail.model_snapshot
                        ? `${detail.model_snapshot.provider_name ?? detail.model_snapshot.provider_id ?? "Codex"}${detail.model_snapshot.provider_enabled === false ? "（已停用）" : ""}`
                        : "历史运行未记录"}</dd></div>
                      <div><dt>模型</dt><dd>{detail.model_snapshot
                        ? detail.model_snapshot.resolved_label ?? detail.model_snapshot.model ?? "Provider 默认模型（暂未解析）"
                        : "历史运行未记录"}</dd></div>
                      <div><dt>模型来源</dt><dd>{detail.model_snapshot
                        ? modelSettingSourceLabel(detail.model_snapshot.model_source)
                        : "—"}</dd></div>
                      <div><dt>上下文窗口</dt><dd>{detail.model_snapshot?.context_window_tokens
                        ? `${formatContextWindow(detail.model_snapshot.context_window_tokens)} · ${contextWindowSourceLabel(detail.model_snapshot.context_window_source)}`
                        : "历史运行未记录"}</dd></div>
                      {detail.model_snapshot && "configured_reasoning_effort" in detail.model_snapshot && (
                        <div><dt>配置推理强度</dt><dd>{detail.model_snapshot.configured_reasoning_effort ?? "未显式配置"}</dd></div>
                      )}
                      <div><dt>实际请求推理强度</dt><dd>{detail.model_snapshot
                        ? modelSettingText(detail.model_snapshot.reasoning_effort, detail.model_snapshot.reasoning_effort_source,
                          detail.model_snapshot.reasoning_effort_source === "compatibility_downgrade" ? "不传 effort（上游默认）" : "模型默认")
                        : "—"}</dd></div>
                      <div><dt>快速模式</dt><dd>{detail.model_snapshot
                        ? modelSettingText(modelFastModeLabel(detail.model_snapshot.fast_mode), detail.model_snapshot.fast_mode_source)
                        : "—"}</dd></div>
                      <div><dt>输出详细度</dt><dd>{detail.model_snapshot
                        ? modelSettingText(modelVerbosityLabel(detail.model_snapshot.verbosity), detail.model_snapshot.verbosity_source)
                        : "—"}</dd></div>
                    </dl>
                    {!!detail.model_snapshot?.reasoning_downgrades?.length && (
                      <details className="run-fallback-attempts" open>
                        <summary>推理强度降级轨迹 <span>{detail.model_snapshot.reasoning_downgrades.length}</span></summary>
                        {detail.model_snapshot.reasoning_downgrades.map((item, index) => (
                          <div key={index}>
                            <strong>{item.provider_id} / {item.model}：{item.from} → {item.to ?? "不传 effort（上游默认）"}</strong>
                            <pre className="detail-pre">{item.reason}</pre>
                          </div>
                        ))}
                      </details>
                    )}
                    {detail.model_snapshot?.fallback_plan && detail.model_snapshot.fallback_plan.length > 0 && (
                      <div className="run-fallback-trace">
                        <strong>模型回退链</strong>
                        <span>
                          {detail.model_snapshot.fallback_plan.map((item, index) => (
                            <span key={`${item.provider_id}-${item.model ?? "default"}-${index}`}>
                              {index > 0 && " → "}
                              {item.resolved_label ?? `${item.provider_name ?? item.provider_id} / ${item.model ?? "Provider 默认模型"}`}
                              {item.reasoning_effort ? ` · effort ${item.reasoning_effort}` : ""}
                              {item.context_window_tokens ? ` · 窗口 ${formatContextWindow(item.context_window_tokens)}（${contextWindowSourceLabel(item.context_window_source)}）` : ""}
                            </span>
                          ))}
                        </span>
                      </div>
                    )}
                    {detail.model_snapshot?.fallback_used && detail.model_snapshot.fallback_attempts && (
                      <details className="run-fallback-attempts">
                        <summary>模型回退轨迹 <span>{detail.model_snapshot.fallback_attempts.length}</span></summary>
                        <pre className="detail-pre">{JSON.stringify(detail.model_snapshot.fallback_attempts, null, 2)}</pre>
                      </details>
                    )}
                  </details>
                  <details><summary>渲染后的 Prompt</summary><pre className="detail-pre">{detail.prompt}</pre></details>
                  <details><summary>环境变量审计</summary><pre className="detail-pre">{JSON.stringify(detail.environment, null, 2)}</pre></details>
                  <details>
                    <summary>运行工作区 <span className={`workspace-state workspace-${detail.workspace_status ?? "unknown"}`}>{workspaceStatusLabel(detail.workspace_status)}</span></summary>
                    <pre className="detail-pre">{[
                      detail.workspace_path ? `路径：${detail.workspace_path}` : "路径：未创建",
                      detail.workspace_reason ? `说明：${detail.workspace_reason}` : "",
                    ].filter(Boolean).join("\n")}</pre>
                  </details>
                  {detail.children.length > 0 && (
                    <details open>
                      <summary>Sub-agent <span>{detail.children.length}</span></summary>
                      <div className="children-list">{detail.children.map((child) => <button key={child.run_id} onClick={() => openRun(child.run_id)}>{child.agent_name}<StatusPill value={child.status} /></button>)}</div>
                    </details>
                  )}
                </div>
              )}
            </div>
          </aside>
        </div>
      <AgentActionConfirmationDialog
        model={cancelConfirmation}
        busy={cancelling}
        onCancel={() => { if (!cancelling) setCancelConfirmationOpen(false); }}
        onConfirm={() => { void cancelSelectedRun(); }}
      />
      {childRunId && (
        <AgentRunDetailDrawer
          key={childRunId}
          initialRunId={childRunId}
          depth={(props.depth ?? 0) + 1}
          onClose={() => setChildRunId(null)}
          onRefresh={props.onRefresh}
        />
      )}
    </>
  );
}

type ExecutionSelection = { kind: "agent" | "preflight"; id: string };

function RunsView(props: {
  runs: RunSummary[];
  preflightRuns: PreflightRunSummary[];
  repositories: Repository[];
  filter: ExecutionFilter;
  requestedRunId?: string | null;
  onRequestedRunOpened: () => void;
  onFilterChange: (filter: ExecutionFilter) => void;
  onRefresh: () => void;
}) {
  const [selected, setSelected] = usePageLocation<ExecutionSelection | null>("execution", null);
  const predefinedLimits = [10, 20, 50];
  const limitMode = props.filter.limit === null
    ? "all"
    : predefinedLimits.includes(props.filter.limit)
      ? String(props.filter.limit)
      : "custom";
  const [customLimit, setCustomLimit] = useState(
    props.filter.limit !== null && !predefinedLimits.includes(props.filter.limit)
      ? String(props.filter.limit)
      : "100",
  );

  useEffect(() => {
    if (props.filter.limit !== null && !predefinedLimits.includes(props.filter.limit)) {
      setCustomLimit(String(props.filter.limit));
    }
  }, [props.filter.limit]);

  function applyCustomLimit() {
    const parsed = Number(customLimit);
    if (Number.isInteger(parsed) && parsed > 0) {
      props.onFilterChange({ ...props.filter, limit: parsed });
      return;
    }
    const fallback = props.filter.limit !== null && props.filter.limit > 0
      ? props.filter.limit
      : 100;
    setCustomLimit(String(fallback));
  }

  const records = useMemo<Array<{
    kind: "agent" | "preflight";
    id: string;
    startedAt: number;
    agent?: RunSummary;
    preflight?: PreflightRunSummary;
  }>>(() => {
    const agentRecords = props.runs.map((agent) => ({
      kind: "agent" as const,
      id: agent.run_id,
      startedAt: agent.started_at,
      agent,
    }));
    const preflightRecords = props.preflightRuns.map((preflight) => ({
      kind: "preflight" as const,
      id: preflight.run_id,
      startedAt: preflight.started_at,
      preflight,
    }));
    return [...agentRecords, ...preflightRecords]
      .filter((record) => props.filter.type === "all" || record.kind === props.filter.type)
      .filter((record) => {
        const repositoryId = record.kind === "agent"
          ? record.agent.repository_id
          : record.preflight.repository_id;
        return !props.filter.repositoryId || repositoryId === props.filter.repositoryId;
      })
      .filter((record) => {
        if (!/^\d+$/.test(props.filter.number) || Number(props.filter.number) <= 0) {
          return true;
        }
        const number = record.kind === "agent"
          ? record.agent.change_request_number
          : record.preflight.number;
        return number === Number(props.filter.number);
      })
      .filter((record) => executionStatusMatches(
        record.kind,
        record.kind === "agent" ? record.agent.status : record.preflight.status,
        props.filter.statuses,
      ))
      .sort((left, right) => right.startedAt - left.startedAt)
      .slice(0, props.filter.limit ?? Number.MAX_SAFE_INTEGER);
  }, [props.filter, props.preflightRuns, props.runs]);

  useEffect(() => {
    if (!props.requestedRunId) return;
    setSelected({ kind: "agent", id: props.requestedRunId });
    props.onRequestedRunOpened();
  }, [props.requestedRunId, props.onRequestedRunOpened]);

  return (
    <>
      <section className="section-card runs-list">
        <div className="section-title-row">
          <div><h2>执行记录</h2><p>按开始时间统一查看 Agent 与本地 Preflight / CI；点击一行打开详情。</p></div>
          <div className="runs-list-actions">
            <SelectField
              className="runs-repository-filter"
              label="仓库"
              value={props.filter.repositoryId}
              onChange={(repositoryId) => props.onFilterChange({
                ...props.filter,
                repositoryId,
              })}
              options={[
                { value: "", label: "全部仓库" },
                ...props.repositories.map((repository) => ({
                  value: repository.id,
                  label: `${repositoryLabel(repository, true)} · ${repository.project}`,
                })),
              ]}
            />
            <label className="runs-number-filter">
              <span>编号</span>
              <input
                type="number"
                min="1"
                step="1"
                inputMode="numeric"
                placeholder="全部"
                value={props.filter.number}
                onChange={(event) => props.onFilterChange({
                  ...props.filter,
                  number: event.target.value,
                })}
              />
            </label>
            <SelectField
              label="类型"
              value={props.filter.type}
              onChange={(value) => props.onFilterChange({
                ...props.filter,
                type: value as ExecutionTypeFilter,
              })}
              options={[
                { value: "all", label: "全部" },
                { value: "agent", label: "Agent" },
                { value: "preflight", label: "本地 CI" },
              ]}
            />
            <MultiSelectField
              label="状态"
              values={props.filter.statuses}
              onChange={(statuses) => props.onFilterChange({
                ...props.filter,
                statuses: statuses as ExecutionStatusFilter[],
              })}
              options={EXECUTION_STATUS_OPTIONS}
              allLabel="全部状态"
            />
            <SelectField
              label="展示"
              value={limitMode}
              onChange={(value) => {
                if (value === "all") {
                  props.onFilterChange({ ...props.filter, limit: null });
                } else if (value === "custom") {
                  const parsed = Number(customLimit);
                  props.onFilterChange({
                    ...props.filter,
                    limit: Number.isInteger(parsed) && parsed > 0 ? parsed : 100,
                  });
                } else {
                  props.onFilterChange({
                    ...props.filter,
                    limit: Number(value),
                  });
                }
              }}
              options={[
                { value: "10", label: "10 条" },
                { value: "20", label: "20 条" },
                { value: "50", label: "50 条" },
                { value: "all", label: "全部" },
                { value: "custom", label: "自定义" },
              ]}
            />
            {limitMode === "custom" && (
              <label className="runs-custom-limit">
                <span>自定义条数</span>
                <input
                  type="number"
                  min="1"
                  step="1"
                  inputMode="numeric"
                  value={customLimit}
                  onChange={(event) => setCustomLimit(event.target.value)}
                  onBlur={applyCustomLimit}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      applyCustomLimit();
                      event.currentTarget.blur();
                    }
                  }}
                />
              </label>
            )}
            <button className="button secondary" onClick={props.onRefresh}>刷新</button>
          </div>
        </div>
        <div className="run-table">
          <div className="run-table-head" aria-hidden="true">
            <span>类型 / 名称</span><span>仓库 / MR / PR</span><span>触发来源</span><span>状态</span><span>开始时间</span><span>耗时</span><span />
          </div>
          <div className="run-items">
            {records.map((record) => {
              if (record.agent) {
                const run = record.agent;
                return (
                  <button key={`agent:${run.run_id}`} className={`run-row ${selected?.kind === "agent" && selected.id === run.run_id ? "selected" : ""}`} onClick={() => setSelected({ kind: "agent", id: run.run_id })}>
                    <span className="run-agent-cell"><span className="run-status-dot" data-status={run.status} /><span><strong>{run.agent_name}</strong><small>Agent · {run.run_id.slice(0, 8)}</small></span></span>
                    <span className="run-target-cell"><strong>{runTargetText(run)}</strong><small>{run.trigger_source === "schedule" ? run.trigger_context?.head_sha || run.resource_key : run.change_request_title ?? run.resource_key}</small></span>
                    <span className="run-source-cell"><strong>{run.rule_name ?? "Sub-agent 调用"}</strong><small>{run.trigger_source === "schedule" ? `${run.parent_run_id ? "定时触发 · Sub-agent" : "定时触发 · 根 Agent"} · ${dateTimeText(run.trigger_context?.scheduled_at)}` : run.parent_run_id ? "Sub-agent" : "根 Agent"}</small></span>
                    <span className="run-status-cell">
                      <StatusPill value={run.status} />
                      {run.status === "queued" && queueReasonLabel(run.queue_reason) && <small>{queueReasonLabel(run.queue_reason)}</small>}
                      {executionPhaseLabel(run) && <small>{executionPhaseLabel(run)}</small>}
                      {run.workspace_status === "retained" && <em className="workspace-retained">工作区待清理</em>}
                    </span>
                    <span className="run-time-cell"><strong>{timeText(run.started_at)}</strong></span>
                    <span className="run-duration-cell"><EventElapsed run={run} active={!selected} /></span>
                    <span className="run-row-arrow" aria-hidden="true">›</span>
                  </button>
                );
              }
              const preflight = record.preflight!;
              return (
                <button key={`preflight:${preflight.run_id}`} className={`run-row ${selected?.kind === "preflight" && selected.id === preflight.run_id ? "selected" : ""}`} onClick={() => setSelected({ kind: "preflight", id: preflight.run_id })}>
                  <span className="run-agent-cell"><span className="run-status-dot" data-status={preflight.status} /><span><strong>本地 Preflight / CI</strong><small>CI · {preflight.run_id.slice(0, 8)}</small></span></span>
                  <span className="run-target-cell"><strong><RepositoryName id={preflight.repository_id} /> · {preflight.number ? `#${preflight.number}` : preflight.branch ?? "默认分支"}</strong><small>{preflight.change_request_title ?? preflight.head_sha}</small></span>
                  <span className="run-source-cell"><strong>{preflight.trigger_source === "warmup" ? "可信分支自动预热" : preflight.trigger_source === "manual" ? "仓库手动执行" : preflight.event_type ?? "事件检查"}</strong><small>{preflight.trigger_source !== "event" ? "不触发 Agent、不回写 PR 状态" : preflight.reused_event_count > 0 ? `被 ${preflight.reused_event_count} 个事件复用` : "本批次新执行"}</small></span>
                  <span className="run-status-cell"><span className={`status-pill status-${preflightStatusClass(preflight.status)}`}>{preflightStatusLabel(preflight.status)}</span>{preflight.failed_step && <small>{preflight.failed_step}</small>}</span>
                  <span className="run-time-cell"><strong>{timeText(preflight.started_at)}</strong></span>
                  <span className="run-duration-cell">
                    <EventElapsed run={preflight} active={!selected} />
                    {preflight.peak_rss_bytes != null && <small>峰值 {gitBytesText(preflight.peak_rss_bytes)}</small>}
                  </span>
                  <span className="run-row-arrow" aria-hidden="true">›</span>
                </button>
              );
            })}
            {records.length === 0 && <div className="empty">当前筛选下尚无执行记录</div>}
          </div>
        </div>
      </section>
      {selected?.kind === "agent" && <AgentRunDetailDrawer key={selected.id} initialRunId={selected.id} onClose={() => setSelected(null)} onRefresh={props.onRefresh} />}
      {selected?.kind === "preflight" && <PreflightRunDetailDrawer key={selected.id} runId={selected.id} depth={0} onClose={() => setSelected(null)} />}
    </>
  );
}

export default function App() {
  const [resumingSync, setResumingSync] = useState(pendingSync);
  const [tab, setTab] = usePageLocation<Tab>("tab", preflightRunIdFromHash(window.location.hash) ? "runs" : "overview");
  const [linkedPreflightId, setLinkedPreflightId] = useState(() => preflightRunIdFromHash(window.location.hash));
  useEffect(() => {
    // 同页片段跳转只打开详情，不切换配置页或放弃正在编辑的草稿。
    const openLinkedPreflight = () => setLinkedPreflightId(preflightRunIdFromHash(window.location.hash));
    window.addEventListener("hashchange", openLinkedPreflight);
    return () => window.removeEventListener("hashchange", openLinkedPreflight);
  }, []);
  const [document, setDocument] = useState<ConfigDocument | null>(null);
  const [savedDocument, setSavedDocument] = useState<ConfigDocument | null>(null);
  const [temporaryEditing, setTemporaryEditing] = useState(false);
  // 到期时刷新 Agent 详情与列表的继承提示，不重新加载配置或覆盖编辑草稿。
  const expiration = Date.parse(document?.runtime.temporary_model?.expires_at ?? "");
  const [, refreshModelLabels] = useState(0);
  useEffect(() => {
    if (!Number.isFinite(expiration)) return;
    let timer: number;
    function refresh() {
      const remaining = expiration - Date.now();
      if (remaining <= 0) refreshModelLabels(value => value + 1);
      else timer = window.setTimeout(refresh, Math.min(remaining, 2_000_000_000));
    }
    refresh();
    return () => window.clearTimeout(timer);
  }, [expiration]);
  const [status, setStatus] = useState<RuntimeStatus>(EMPTY_STATUS);
  // 自动更新优先用当前标签页的导航位置，普通刷新和重新打开采用浏览器记住的范围。
  const [savedScope] = useState(readOverviewScope);
  const [overviewRepositoryId, setOverviewRepositoryId] = usePageLocation<string>("scope", savedScope);
  useLayoutEffect(() => saveOverviewScope(overviewRepositoryId), [overviewRepositoryId]);
  const [overviewStatus, setOverviewStatus] = useState<RuntimeStatus | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [preflightRuns, setPreflightRuns] = useState<PreflightRunSummary[]>([]);
  const [events, setEvents] = useState<EventRecord[]>([]);
  const [changeRequests, setChangeRequests] = useState<ChangeRequestRecord[]>([]);
  const [changeRequestPage, setChangeRequestPage] = useState<OverviewPage>(
    EMPTY_OVERVIEW_PAGE,
  );
  const [eventPage, setEventPage] = useState<OverviewPage>(EMPTY_OVERVIEW_PAGE);
  const [changeRequestFilter, setChangeRequestFilter] = useOverviewFilter("change-requests");
  const [eventFilter, setEventFilter] = useOverviewFilter("events");
  const [changeRequestRefresh, setChangeRequestRefresh] = useState<OverviewRefreshState>({ busy: false, error: "" });
  const [eventRefresh, setEventRefresh] = useState<OverviewRefreshState>({ busy: false, error: "" });
  const [statusRefresh, setStatusRefresh] = useState<OverviewRefreshState>({ busy: false, error: "" });
  // 两个状态接口都携带全局重启信号。任一先收到时，三个概览区域共用同一次等待。
  const restarting = status.backend_update?.state === "restarting" || overviewStatus?.backend_update?.state === "restarting";
  const [reconnect, setReconnect] = useState<OverviewReconnect>("idle");
  const nextReconnect = reconnectState(reconnect, restarting, [statusRefresh, changeRequestRefresh, eventRefresh]);
  useLayoutEffect(() => {
    if (nextReconnect !== reconnect) setReconnect(nextReconnect);
  }, [reconnect, nextReconnect]);
  useEffect(() => {
    // 重复收到重启信号不续期，恢复或卸载时取消超时提醒，不增加任何网络请求。
    if (reconnect !== "waiting") return;
    const timer = window.setTimeout(() => setReconnect(current => current === "waiting" ? "timeout" : current), RESTART_TIMEOUT_MS);
    return () => window.clearTimeout(timer);
  }, [reconnect]);
  // 三个数据源独立接收结果；只更新记录和分页，不重载配置或清空跨页选择。
  const changeRequestRefresher = useMemo(() => createOverviewRefresher(
    (path, signal) => api<PaginatedOverviewResponse<ChangeRequestRecord>>(path, { cache: "no-store", signal }),
    (result) => {
      setChangeRequests(result.items);
      setChangeRequestPage(result);
      setChangeRequestFilter((current) => current.page === result.page ? current : { ...current, page: result.page });
    },
    setChangeRequestRefresh,
  ), []);
  const eventRefresher = useMemo(() => createOverviewRefresher(
    (path, signal) => api<PaginatedOverviewResponse<EventRecord>>(path, { cache: "no-store", signal }),
    (result) => {
      setEvents(result.items);
      setEventPage(result);
      setEventFilter((current) => current.page === result.page ? current : { ...current, page: result.page });
    },
    setEventRefresh,
  ), []);
  const statusRefresher = useMemo(() => createOverviewRefresher(
    (path, signal) => api<RuntimeStatus>(path, { cache: "no-store", signal }),
    setOverviewStatus,
    setStatusRefresh,
  ), []);
  const [executionFilter, setExecutionFilter] = useState<ExecutionFilter>(
    DEFAULT_EXECUTION_FILTER,
  );
  const executionFilterRef = useRef<ExecutionFilter>(DEFAULT_EXECUTION_FILTER);
  const operationalRequestSequence = useRef(0);
  const detail = useDetailNavigation(tab);
  const [emittingKey, setEmittingKey] = useState("");
  const [triggeringKeys, setTriggeringKeys] = useState<string[]>([]);
  const [replayingEventIds, setReplayingEventIds] = useState<string[]>([]);
  const [changeRequestSelectionMode, setChangeRequestSelectionMode] = useState(false);
  const [selectedChangeRequests, setSelectedChangeRequests] = useState<ChangeRequestRecord[]>([]);
  const [eventSelectionMode, setEventSelectionMode] = useState(false);
  const [selectedEvents, setSelectedEvents] = useState<EventRecord[]>([]);
  // 两张表独立维护选择起点，不随相同顺序的三秒刷新丢失。
  const changeRequestSelectionAnchor = useRef<OverviewSelectionAnchor | null>(null);
  const eventSelectionAnchor = useRef<OverviewSelectionAnchor | null>(null);
  const [detailRefreshToken, setDetailRefreshToken] = useState(0);
  const [overviewConfirmation, setOverviewConfirmation] = useState<OverviewConfirmation | null>(null);
  const [confirmingOverviewAction, setConfirmingOverviewAction] = useState(false);
  const [eventOptions, setEventOptions] = useState<string[]>([]);
  const [codexOptions, setCodexOptions] = useState<CodexRuntimeOptions>(EMPTY_CODEX_OPTIONS);
  const [codexRefreshing, setCodexRefreshing] = useState(false);
  const [codexRefreshError, setCodexRefreshError] = useState("");
  const [revision, setRevision] = useState("");
  const codexCatalogRefresher = useMemo(() => createCodexCatalogRefresher(
    EMPTY_CODEX_OPTIONS,
    () => api<CodexRuntimeOptions>("/api/codex/runtime-options", { cache: "no-store" }),
    (state) => {
      setCodexOptions(state.options);
      setCodexRefreshing(state.busy);
      setCodexRefreshError(state.error);
    },
  ), []);
  const refreshCodexCatalog = useCallback(
    () => codexCatalogRefresher.refresh(revision),
    [codexCatalogRefresher, revision],
  );
  useEffect(() => {
    // 配置加载/保存后独立刷新，不阻塞概览，也不加入运行状态轮询。
    if (revision) void refreshCodexCatalog();
  }, [revision, refreshCodexCatalog]);
  const [editing, setEditing] = useState(false);
  const [skillIdDraft, setSkillIdDraft] = useState<SkillIdDraft | null>(null);
  // 保存按钮与请求共用待提交配置，输入框仍有焦点时也能直接保存。
  const skillPreview = useMemo(
    () => document && skillIdDraft ? previewSkillId(document, skillIdDraft) : null,
    [document, skillIdDraft],
  );
  const pendingDocument = skillPreview?.document ?? document;
  const dirty = useMemo(
    () => editing && JSON.stringify(pendingDocument) !== JSON.stringify(savedDocument),
    [editing, pendingDocument, savedDocument],
  );
  const [agentDetailDirty, setAgentDetailDirty] = useState(false);
  const [pendingAgentExitTab, setPendingAgentExitTab] = useState<Tab | null>(null);
  const [ruleDetailDirty, setRuleDetailDirty] = useState(false);
  const [pendingRuleExitTab, setPendingRuleExitTab] = useState<Tab | null>(null);
  const [repositoryDetailDirty, setRepositoryDetailDirty] = useState(false);
  const [connectionEditing, setConnectionEditing] = useState(false);
  const [pendingRepositoryExitTab, setPendingRepositoryExitTab] = useState<Tab | null>(null);
  const [requestedRunId, setRequestedRunId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [notice, setNotice] = useState("");
  const [token, setToken] = useState(getToken());
  // 正在输入管理 Token 时保留焦点和内容，离开输入框再按新凭据加载。
  const [tokenEditing, setTokenEditing] = useState(false);
  // 冻结向导打开时的配置与版本，后台变更由保存时的版本校验阻止覆盖。
  const [setupDraft, setSetupDraft] = useState<{ document: ConfigDocument; revision: string } | null>(null);
  const [error, setError] = useOperationError(tab, detail.backButton, !!setupDraft);

  const refreshOperationalData = useCallback(async () => {
    const requestSequence = operationalRequestSequence.current + 1;
    operationalRequestSequence.current = requestSequence;
    const filter = { ...executionFilterRef.current };
    const query = executionQuery(filter);
    const runsRequest = filter.type === "preflight"
      ? Promise.resolve<RunSummary[]>([])
      : api<RunSummary[]>(`/api/runs?${query}`);
    const preflightRunsRequest = filter.type === "agent"
      ? Promise.resolve<PreflightRunSummary[]>([])
      : api<PreflightRunSummary[]>(`/api/preflight-runs?${query}`);
    // 健康信息独立生效；执行列表读库失败或超时不能遮住后台故障告警。
    const [statusResult, runsResult, preflightResult] = await Promise.allSettled([
      api<RuntimeStatus>("/api/status", { cache: "no-store" }).then((nextStatus) => {
        if (requestSequence === operationalRequestSequence.current) setStatus(nextStatus);
      }),
      runsRequest,
      preflightRunsRequest,
    ]);
    if (requestSequence !== operationalRequestSequence.current) return;
    if (statusResult.status === "rejected") throw statusResult.reason;
    if (runsResult.status === "fulfilled") setRuns(runsResult.value);
    if (preflightResult.status === "fulfilled") setPreflightRuns(preflightResult.value);
  }, []);

  const refreshChangeRequests = useCallback((manual = false) => changeRequestRefresher.refresh(
    `/api/change-requests?${overviewQuery(changeRequestFilter, overviewRepositoryId)}`, manual,
  ), [changeRequestRefresher, changeRequestFilter, overviewRepositoryId]);
  const refreshEvents = useCallback((manual = false) => {
    // 快捷筛选只用于菜单展示，翻页和自动刷新都使用展开后的状态。
    const filter = { ...eventFilter, statuses: eventQueryStatuses(eventFilter.statuses) };
    return eventRefresher.refresh(`/api/events?${overviewQuery(filter, overviewRepositoryId, true)}`, manual);
  }, [eventRefresher, eventFilter, overviewRepositoryId]);
  const refreshOverviewStatus = useCallback(() => statusRefresher.refresh(
    overviewStatusPath(overviewRepositoryId),
  ), [statusRefresher, overviewRepositoryId]);
  const refreshOverviewLists = useCallback(async () => {
    // 顶部手动刷新仅刷新两张列表，不触发扫描或覆盖配置编辑草稿。
    await Promise.all([refreshChangeRequests(true), refreshEvents(true)]);
  }, [refreshChangeRequests, refreshEvents]);
  const refreshOverviewData = useCallback(async () => {
    await Promise.all([refreshOverviewStatus(), refreshChangeRequests(), refreshEvents()]);
  }, [refreshOverviewStatus, refreshChangeRequests, refreshEvents]);

  const changeOverviewRepository = useCallback((repositoryId: string) => {
    // 立即使旧请求失效，同时清理跨仓库的详情、分页、勾选及未提交确认。
    statusRefresher.invalidate();
    changeRequestRefresher.invalidate();
    eventRefresher.invalidate();
    setOverviewRepositoryId(repositoryId);
    setOverviewStatus(null);
    setChangeRequests([]);
    setEvents([]);
    setChangeRequestPage(EMPTY_OVERVIEW_PAGE);
    setEventPage(EMPTY_OVERVIEW_PAGE);
    setChangeRequestFilter((current) => ({ ...current, repositoryId: "", page: 1 }));
    setEventFilter((current) => ({ ...current, repositoryId: "", page: 1 }));
    setChangeRequestSelectionMode(false);
    setSelectedChangeRequests([]);
    setEventSelectionMode(false);
    setSelectedEvents([]);
    changeRequestSelectionAnchor.current = null;
    eventSelectionAnchor.current = null;
    setOverviewConfirmation(null);
  }, [statusRefresher, changeRequestRefresher, eventRefresher]);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError("");
    try {
      // 数据库请求可能长时间等待锁，首屏不能等待执行列表才展示健康告警。
      void refreshOperationalData().catch(() => undefined);
      const [config, options] = await Promise.all([
        api<{ revision: string; document: ConfigDocument; error?: string }>("/api/config", { cache: "no-store" }),
        api<{ events: string[] }>("/api/options"),
      ]);
      const normalized = normalizeDocument(config.document);
      setDocument(normalized);
      setSavedDocument(structuredClone(normalized));
      setRevision(config.revision);
      setEventOptions(options.events);
      setSkillIdDraft(null);
      setEditing(false);
      setAgentDetailDirty(false);
      setRuleDetailDirty(false);
      setRepositoryDetailDirty(false);
      if (config.error) setLoadError(config.error);
    } catch (reason) {
      setLoadError(reason instanceof Error ? reason.message : "加载失败");
    } finally {
      setLoading(false);
    }
  }, [refreshOperationalData]);

  // 维护窗口内配置接口暂不可用。刷新先接回进度，结束后再读取最终配置。
  useEffect(() => {
    if (!resumingSync) void load();
    else if (!preflightRunIdFromHash(window.location.hash)) setTab("repositories");
  }, [load, resumingSync, setTab]);
  useEffect(() => {
    executionFilterRef.current = executionFilter;
    void refreshOperationalData().catch(() => undefined);
  }, [executionFilter, refreshOperationalData]);
  useEffect(() => {
    const timer = window.setInterval(() => { void refreshOperationalData().catch(() => undefined); }, 3000);
    return () => window.clearInterval(timer);
  }, [refreshOperationalData]);
  useOverviewPolling(refreshOverviewStatus);
  useOverviewPolling(refreshChangeRequests);
  useOverviewPolling(refreshEvents);
  useEffect(() => {
    setSelectedChangeRequests((current) => refreshOverviewSelection(current, changeRequests, (item) => item.snapshot_key));
  }, [changeRequests]);
  useEffect(() => {
    setSelectedEvents((current) => refreshOverviewSelection(current, events, (event) => event.event_id));
  }, [events]);

  function changeDocument(next: ConfigDocument) {
    if (!editing) return;
    setDocument(next);
    setSkillIdDraft(null);
    setNotice("");
  }

  function commitSkillId() {
    // 保持失焦时回退无效 ID 的行为，未发生改名时不改动其他表单草稿。
    if (skillPreview && skillPreview.document !== document) changeDocument(skillPreview.document);
    else setSkillIdDraft(null);
  }

  function selectTab(nextTab: Tab) {
    // 重复点击当前菜单等同于点击顶部返回，未保存的修改仍走详情页确认。
    if (nextTab === tab) {
      detail.backButton?.click();
      return;
    }
    if (tab === "agents" && agentDetailDirty) {
      setPendingAgentExitTab(nextTab);
      return;
    }
    if (tab === "rules" && ruleDetailDirty) {
      setPendingRuleExitTab(nextTab);
      return;
    }
    if (tab === "repositories" && repositoryDetailDirty) {
      setPendingRepositoryExitTab(nextTab);
      return;
    }
    if (tab === "overview") {
      cancelChangeRequestSelection();
      cancelEventSelection();
    }
    setTab(nextTab);
  }

  // 本地保存后丢弃保存前发出的状态请求，避免把自己的提交误报为外部修改。
  function acknowledgeRevision(nextRevision: string) {
    operationalRequestSequence.current += 1;
    setLoadError("");
    setRevision(nextRevision);
    setStatus(current => ({ ...current, saved_config_revision: nextRevision }));
  }

  function acceptItemConfig(nextDocument: ConfigDocument, nextRevision: string) {
    setSkillIdDraft(null);
    setDocument(nextDocument);
    setSavedDocument(structuredClone(nextDocument));
    acknowledgeRevision(nextRevision);
    setAgentDetailDirty(false);
    setRuleDetailDirty(false);
    setRepositoryDetailDirty(false);
    setError("");
  }

  const updates = useBrowserUpdates({
    status, revision, loading, tokenEditing,
    reconnect: tab === "overview" ? reconnect : "idle",
    editing: editing || temporaryEditing || !!setupDraft || connectionEditing || !!skillIdDraft,
    saving: saving || confirmingOverviewAction,
    refresh: refreshOperationalData,
    receive: (next, version) => acceptItemConfig(normalizeDocument(next), version),
  });
  useRestorePosition(!loading && !!document, detail.mainRef);

  function beginEditing() {
    if (!document) return;
    setSavedDocument(structuredClone(document));
    setEditing(true);
    setSkillIdDraft(null);
    setNotice("已进入编辑模式，修改后请选择保存或取消");
  }

  function cancelEditing() {
    if (savedDocument) setDocument(structuredClone(savedDocument));
    setEditing(false);
    setSkillIdDraft(null);
    setError("");
    setNotice("已取消编辑，未保存的修改已撤销");
    window.setTimeout(() => setNotice(""), 3000);
  }

  async function save() {
    if (!pendingDocument || !dirty || saving || skillPreview?.error) return;
    setSaving(true);
    setError("");
    try {
      const result = await api<{ revision: string; document: ConfigDocument }>("/api/config", {
        method: "PUT",
        body: JSON.stringify({ revision, document: pendingDocument }),
      });
      const normalized = normalizeDocument(result.document);
      setDocument(normalized);
      setSavedDocument(structuredClone(normalized));
      acknowledgeRevision(result.revision);
      setSkillIdDraft(null);
      setEditing(false);
      setNotice("配置已校验、保存并通知后台热加载");
      window.setTimeout(() => setNotice(""), 3500);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }

  async function control(action: "scan" | "pause" | "resume") {
    try {
      await api(`/api/control/${action}`, { method: "POST" });
      await refreshOperationalData();
      setNotice(action === "scan" ? "已请求立即扫描" : action === "pause" ? "已暂停新扫描" : "已恢复扫描");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "操作失败");
    }
  }

  function cancelChangeRequestSelection() {
    changeRequestSelectionAnchor.current = null;
    setChangeRequestSelectionMode(false);
    setSelectedChangeRequests([]);
  }

  function cancelEventSelection() {
    eventSelectionAnchor.current = null;
    setEventSelectionMode(false);
    setSelectedEvents([]);
  }

  function changeOverviewChangeRequestFilter(filter: OverviewFilter) {
    changeRequestRefresher.invalidate();
    changeRequestSelectionAnchor.current = null;
    if (overviewSelectionScopeChanged(changeRequestFilter, filter)) cancelChangeRequestSelection();
    setChangeRequestFilter({ ...filter, page: 1 });
  }

  function changeOverviewEventFilter(next: OverviewFilter) {
    eventRefresher.invalidate();
    eventSelectionAnchor.current = null;
    // 先处理快捷项和具体状态的互斥关系，再判断是否需要清空跨页选择。
    const filter = { ...next, statuses: selectEventStatuses(eventFilter.statuses, next.statuses) };
    if (overviewSelectionScopeChanged(eventFilter, filter)) cancelEventSelection();
    setEventFilter({ ...filter, page: 1 });
  }

  function changeOverviewChangeRequestPage(page: number) {
    // 翻页只重置区间起点，立即隔离迟到响应，已选记录保持不变。
    changeRequestRefresher.invalidate();
    changeRequestSelectionAnchor.current = null;
    setChangeRequestFilter((current) => ({ ...current, page }));
  }

  function changeOverviewEventPage(page: number) {
    eventRefresher.invalidate();
    eventSelectionAnchor.current = null;
    setEventFilter((current) => ({ ...current, page }));
  }

  function toggleChangeRequestSelection(snapshotKey: string, shiftKey: boolean) {
    if (!changeRequestSelectionMode || triggeringKeys.length > 0) return;
    const range = overviewSelectionRange(
      changeRequests.map((item) => ({
        key: item.snapshot_key,
        // 已选目标即使暂时不可触发，也允许用户主动取消。
        selectable: Boolean(manualTriggerEvent(item)) || selectedChangeRequests.some((selected) => selected.snapshot_key === item.snapshot_key),
      })),
      snapshotKey, changeRequestSelectionAnchor.current, shiftKey,
    );
    if (!range) return;
    changeRequestSelectionAnchor.current = range.anchor;
    setSelectedChangeRequests((current) => toggleOverviewRecords(current, changeRequests, (item) => item.snapshot_key, snapshotKey, range.keys));
  }

  function toggleEventSelection(eventId: string, shiftKey: boolean) {
    if (!eventSelectionMode || replayingEventIds.length > 0) return;
    const range = overviewSelectionRange(
      events.map((event) => ({ key: event.event_id, selectable: true })),
      eventId, eventSelectionAnchor.current, shiftKey,
    );
    if (!range) return;
    eventSelectionAnchor.current = range.anchor;
    setSelectedEvents((current) => toggleOverviewRecords(current, events, (event) => event.event_id, eventId, range.keys));
  }

  function requestEmitDiscovered(item: ChangeRequestRecord) {
    const hasMatchingRule = Boolean(document?.rules.some((rule) => (
      rule.enabled !== false
      && rule.events.includes("change_request.discovered")
      && (!rule.repositories || rule.repositories.includes(item.repository_id))
    )));
    setOverviewConfirmation({
      kind: "discovered",
      changeRequests: [item],
      eyebrow: "首次事件",
      title: "确认补发首次事件",
      description: "请核对目标与规则影响。确认后会创建一条首次发现事件。",
      details: [
        { label: "目标", value: `${item.repository_id} · #${item.number} ${item.title}` },
        { label: "事件", value: "change_request.discovered", mono: true },
        { label: "当前状态", value: item.state },
      ],
      impactTitle: hasMatchingRule ? "可能触发 Agent" : "当前没有候选规则",
      impact: hasMatchingRule
        ? "存在事件和仓库范围可能匹配的启用规则；最终仍需满足规则条件，Agent 可能执行其获准操作。"
        : "本次事件预计会被记录为未触发，不会启动 Agent。",
      impactTone: hasMatchingRule ? "attention" : "quiet",
      safetyNote: "确认动作本身不会直接修改远端 PR；后续 Agent 行为受规则权限控制。",
      confirmLabel: "确认补发",
    });
  }

  function requestTriggerLatestEvent(item: ChangeRequestRecord) {
    const latestEvent = manualTriggerEvent(item);
    if (!latestEvent) return;
    const hasCandidateRule = Boolean(document?.rules.some((rule) => (
      rule.enabled !== false
      && rule.events.includes(latestEvent.event_type)
      && (!rule.repositories || rule.repositories.includes(item.repository_id))
    )));
    setOverviewConfirmation({
      kind: "latest",
      changeRequests: [item],
      eyebrow: activitySourceLabel(latestEvent.source),
      title: "确认手动触发",
      description: latestEvent.source === "platform"
        ? "将缓存的平台活动按当前快照重新发送到规则引擎。"
        : "重放当前版本已记录的系统检测事件，保留其原始上下文，不伪造新的平台动作。",
      details: [
        { label: "目标", value: `${item.repository_id} · #${item.number} ${item.title}` },
        { label: "事件来源", value: activitySourceLabel(latestEvent.source) },
        { label: "事件类型", value: latestEvent.event_type, mono: true },
        { label: "原事件时间", value: dateTimeText(latestEvent.occurred_at) },
      ],
      impactTitle: hasCandidateRule ? "可能触发 Agent" : "当前没有候选规则",
      impact: hasCandidateRule
        ? "存在事件和仓库范围可能匹配的启用规则；最终仍需满足规则条件，Agent 可能执行其获准操作。"
        : "本次事件预计会被记录为未触发，不会启动 Agent。",
      impactTone: hasCandidateRule ? "attention" : "quiet",
      safetyNote: "确认动作本身不会直接修改远端 PR；后续 Agent 行为受规则权限控制。",
      confirmLabel: "确认触发",
    });
  }

  function requestTriggerLatestEvents(items: ChangeRequestRecord[]) {
    // 提交完整已选目标，后台按当前快照校验，不能默默跳过已失效的选择。
    const targets = items;
    if (targets.length === 0) return;

    const repositoryCounts = new Map<string, number>();
    const eventCounts = new Map<string, number>();
    const sourceCounts = new Map<string, number>();
    let candidateTargetCount = 0;
    for (const item of targets) {
      repositoryCounts.set(item.repository_id, (repositoryCounts.get(item.repository_id) ?? 0) + 1);
      const candidate = manualTriggerEvent(item);
      const eventType = candidate?.event_type;
      if (!eventType) {
        eventCounts.set("当前无可重放事件", (eventCounts.get("当前无可重放事件") ?? 0) + 1);
        continue;
      }
      const sourceLabel = activitySourceLabel(candidate!.source);
      sourceCounts.set(sourceLabel, (sourceCounts.get(sourceLabel) ?? 0) + 1);
      eventCounts.set(eventType, (eventCounts.get(eventType) ?? 0) + 1);
      if (document?.rules.some((rule) => (
        rule.enabled !== false
        && rule.events.includes(eventType)
        && (!rule.repositories || rule.repositories.includes(item.repository_id))
      ))) {
        candidateTargetCount += 1;
      }
    }
    const summarize = (counts: Map<string, number>) => (
      [...counts.entries()].map(([name, count]) => `${name} × ${count}`).join("；")
    );
    setOverviewConfirmation({
      kind: "latest-batch",
      changeRequests: targets,
      eyebrow: "批量重放事件",
      title: `确认触发 ${targets.length} 个 MR / PR`,
      description: "全部页的所选目标组成一个手动批次，后台按当前快照重新校验并重放各自的事件；按规则现有开关去重，只保留原始时间最新的匹配事件。失败项保留选择，不会记录为扫描。",
      details: [
        { label: "目标数量", value: `${targets.length} 个` },
        { label: "仓库分布", value: summarize(repositoryCounts) },
        { label: "事件分布", value: summarize(eventCounts), mono: true },
        { label: "来源分布", value: summarize(sourceCounts) },
      ],
      impactTitle: candidateTargetCount > 0
        ? `${candidateTargetCount} 个目标可能触发 Agent`
        : "当前没有候选规则",
      impact: candidateTargetCount > 0
        ? "存在事件和仓库范围可能匹配的启用规则；每个目标仍需分别满足规则条件，Agent 可能执行其获准操作。"
        : "这些事件预计会被记录为未触发，不会启动 Agent。",
      impactTone: candidateTargetCount > 0 ? "attention" : "quiet",
      safetyNote: "确认动作本身不会直接修改远端 PR；后续 Agent 行为受规则权限控制。",
      confirmLabel: `触发 ${targets.length} 项`,
    });
  }

  function requestReplayEvent(event: EventRecord) {
    const hasCandidateRule = Boolean(document?.rules.some((rule) => (
      rule.enabled !== false
      && rule.events.includes(event.event_type)
      && (!rule.repositories || rule.repositories.includes(event.repository_id))
    )));
    setOverviewConfirmation({
      kind: "event-replay",
      events: [event],
      eyebrow: "历史事件",
      title: "确认手动触发",
      description: "复制来源事件保存的上下文，创建一条新的独立手动事件。",
      details: [
        { label: "目标", value: `${event.repository_id} · #${event.number}` },
        { label: "事件", value: event.event_type, mono: true },
        { label: "来源事件 ID", value: event.event_id, mono: true },
        { label: "原发生时间", value: dateTimeText(event.occurred_at) },
      ],
      impactTitle: hasCandidateRule ? "可能触发 Agent" : "当前没有候选规则",
      impact: hasCandidateRule
        ? "新事件会重新进入当前规则匹配流程；最终仍需满足规则条件，Agent 可能执行其获准操作。"
        : "新事件预计会被记录为未触发，不会启动 Agent。",
      impactTone: hasCandidateRule ? "attention" : "quiet",
      safetyNote: "来源事件及其状态不会改变；相同 Head 和配置版本通常复用已有 CI 结果，已耗尽重试的基础设施异常会重新执行 CI。",
      confirmLabel: "确认触发",
    });
  }

  function requestReplayEvents(items: EventRecord[]) {
    if (items.length === 0) return;
    const repositoryCounts = new Map<string, number>();
    const eventCounts = new Map<string, number>();
    let candidateCount = 0;
    for (const event of items) {
      repositoryCounts.set(event.repository_id, (repositoryCounts.get(event.repository_id) ?? 0) + 1);
      eventCounts.set(event.event_type, (eventCounts.get(event.event_type) ?? 0) + 1);
      if (document?.rules.some((rule) => (
        rule.enabled !== false
        && rule.events.includes(event.event_type)
        && (!rule.repositories || rule.repositories.includes(event.repository_id))
      ))) {
        candidateCount += 1;
      }
    }
    const summarize = (counts: Map<string, number>) => (
      [...counts.entries()].map(([name, count]) => `${name} × ${count}`).join("；")
    );
    setOverviewConfirmation({
      kind: "event-replay-batch",
      events: items,
      eyebrow: "批量历史事件",
      title: `确认触发 ${items.length} 条事件`,
      description: "复制所选事件的原始上下文，组成一个手动批次；按规则现有开关去重，只保留原始时间最新的匹配事件。不同次点击不合并，也不会记录为扫描。",
      details: [
        { label: "事件数量", value: `${items.length} 条` },
        { label: "仓库分布", value: summarize(repositoryCounts) },
        { label: "事件分布", value: summarize(eventCounts), mono: true },
      ],
      impactTitle: candidateCount > 0
        ? `${candidateCount} 条事件可能触发 Agent`
        : "当前没有候选规则",
      impact: candidateCount > 0
        ? "新事件会分别进入当前规则匹配流程；每条事件仍需满足规则条件，Agent 可能执行其获准操作。"
        : "这些新事件预计会被记录为未触发，不会启动 Agent。",
      impactTone: candidateCount > 0 ? "attention" : "quiet",
      safetyNote: "来源事件及其状态不会改变；相同 Head 和配置版本通常复用已有 CI 结果，已耗尽重试的基础设施异常会重新执行 CI。",
      confirmLabel: `触发 ${items.length} 项`,
    });
  }

  function closeOverviewConfirmation() {
    if (!confirmingOverviewAction) setOverviewConfirmation(null);
  }

  async function confirmOverviewAction() {
    const action = overviewConfirmation;
    if (!action || confirmingOverviewAction) return;

    setConfirmingOverviewAction(true);
    setError("");
    try {
      const changeRequestItems = action.changeRequests ?? [];
      const eventItems = action.events ?? [];
      const item = changeRequestItems[0];
      const sourceEvent = eventItems[0];
      if (action.kind === "discovered") {
        if (!item) return;
        setEmittingKey(item.snapshot_key);
      } else if (action.kind === "event-replay" || action.kind === "event-replay-batch") {
        if (!sourceEvent) return;
        setReplayingEventIds(eventItems.map((event) => event.event_id));
      } else {
        if (!item) return;
        setTriggeringKeys(changeRequestItems.map((target) => target.snapshot_key));
      }
      let result:
        | { created: boolean; reason: string }
        | ManualLatestEventBatchResponse
        | ManualEventReplayBatchResponse;
      if (action.kind === "latest-batch") {
        result = await api<ManualLatestEventBatchResponse>(
          "/api/change-requests/trigger-latest-events",
          {
            method: "POST",
            body: JSON.stringify({
              targets: changeRequestItems.map((target) => ({
                repository_id: target.repository_id,
                number: target.number,
              })),
            }),
          },
        );
      } else if (action.kind === "event-replay-batch") {
        result = await api<ManualEventReplayBatchResponse>(
          "/api/events/replay",
          {
            method: "POST",
            body: JSON.stringify({
              event_ids: eventItems.map((event) => event.event_id),
            }),
          },
        );
      } else if (action.kind === "event-replay") {
        result = await api<{ created: boolean; reason: string }>(
          `/api/events/${encodeURIComponent(sourceEvent!.event_id)}/replay`,
          { method: "POST" },
        );
      } else {
        const endpoint = action.kind === "discovered"
          ? `/api/change-requests/${encodeURIComponent(item!.repository_id)}/${item!.number}/emit-discovered`
          : `/api/change-requests/${encodeURIComponent(item!.repository_id)}/${item!.number}/trigger-latest-event`;
        result = await api<{ created: boolean; reason: string }>(endpoint, { method: "POST" });
      }
      await Promise.all([refreshOperationalData(), refreshOverviewData()]);
      setDetailRefreshToken((current) => current + 1);
      setNotice(result.reason);
      if (action.kind === "latest-batch") {
        const batchResult = result as ManualLatestEventBatchResponse;
        const failed = batchResult.results.filter((entry) => !entry.created);
        if (failed.length === 0) {
          cancelChangeRequestSelection();
        } else {
          const failedKeys = new Set(
            failed.map((entry) => `${entry.repository_id}:${entry.number}`),
          );
          setSelectedChangeRequests(
            changeRequestItems
              .filter((target) => failedKeys.has(`${target.repository_id}:${target.number}`)),
          );
          setError(
            `有 ${failed.length} 项触发失败：${failed
              .map((entry) => `${entry.repository_id} #${entry.number}（${entry.reason}）`)
              .join("；")}`,
          );
        }
      } else if (action.kind === "event-replay-batch") {
        const batchResult = result as ManualEventReplayBatchResponse;
        const failed = batchResult.results.filter((entry) => !entry.created);
        if (failed.length === 0) {
          cancelEventSelection();
        } else {
          const failedIds = new Set(failed.map((entry) => entry.source_event_id));
          setSelectedEvents(eventItems.filter((event) => failedIds.has(event.event_id)));
          setError(
            `有 ${failed.length} 项触发失败：${failed
              .map((entry) => `${entry.source_event_id.slice(0, 12)}（${entry.reason}）`)
              .join("；")}`,
          );
        }
      }
      window.setTimeout(() => setNotice(""), 3500);
    } catch (reason) {
      const fallback = action.kind === "discovered"
        ? "补发首次发现事件失败"
        : action.kind === "event-replay" || action.kind === "event-replay-batch"
          ? "手动触发历史事件失败"
          : "手动触发最新平台事件失败";
      setError(reason instanceof Error ? reason.message : fallback);
    } finally {
      setOverviewConfirmation(null);
      setConfirmingOverviewAction(false);
      setEmittingKey("");
      setTriggeringKeys([]);
      setReplayingEventIds([]);
    }
  }

  const enabledRepositories = useMemo(
    () => (savedDocument?.repositories ?? document?.repositories ?? [])
      .filter((repository) => repository.enabled !== false),
    [document?.repositories, savedDocument?.repositories],
  );

  // 停用仓库仍可查看历史数据；只使用已保存配置，不让编辑草稿改变查询范围。
  const overviewRepositories = useMemo(
    () => savedDocument?.repositories ?? document?.repositories ?? [],
    [document?.repositories, savedDocument?.repositories],
  );
  const repositoryScopeOptions = useMemo(() => overviewRepositoryOptions(overviewRepositories), [overviewRepositories]);

  useEffect(() => {
    if (savedDocument && overviewRepositoryId && !overviewRepositories.some((item) => item.id === overviewRepositoryId)) {
      changeOverviewRepository("");
    }
  }, [savedDocument, overviewRepositoryId, overviewRepositories, changeOverviewRepository]);

  useEffect(() => {
    // 首次加载前仓库选项暂为空，只有已保存配置能确认某个仓库确实被删除或改名。
    if (!savedDocument) return;
    const ids = new Set(overviewRepositories.map((item) => item.id));
    if (changeRequestFilter.repositoryId && !ids.has(changeRequestFilter.repositoryId)) {
      changeRequestRefresher.invalidate();
      cancelChangeRequestSelection();
      setChangeRequestFilter((current) => ({ ...current, repositoryId: "", page: 1 }));
    }
    if (eventFilter.repositoryId && !ids.has(eventFilter.repositoryId)) {
      eventRefresher.invalidate();
      cancelEventSelection();
      setEventFilter((current) => ({ ...current, repositoryId: "", page: 1 }));
    }
  }, [savedDocument, overviewRepositories, changeRequestFilter.repositoryId, eventFilter.repositoryId, changeRequestRefresher, eventRefresher]);

  useEffect(() => {
    const enabledIds = new Set(enabledRepositories.map((repository) => repository.id));
    setExecutionFilter((current) => (
      current.repositoryId && !enabledIds.has(current.repositoryId)
        ? { ...current, repositoryId: "" }
        : current
    ));
  }, [enabledRepositories]);

  const tabs = useMemo<Array<{ id: Tab; label: string; mark: string }>>(() => [
    { id: "overview", label: "运行概览", mark: "01" },
    { id: "repositories", label: "仓库", mark: "02" },
    { id: "environment", label: "全局配置与环境", mark: "03" },
    { id: "model-providers", label: "Provider", mark: "04" },
    { id: "skills", label: "SKILL", mark: "05" },
    { id: "agents", label: "Agent", mark: "06" },
    { id: "rules", label: "触发规则", mark: "07" },
    { id: "runs", label: "运行与日志", mark: "08" },
  ], []);
  const health = runtimeHealth(status, reconnect);
  const configurableTab = (
    tab === "environment"
    || tab === "skills"
  );

  return (
    <UpdateGuard.Provider value={updates.register}>
    <RepositoryNamesContext.Provider value={Object.fromEntries((document?.repositories ?? []).map((item) => [item.id, repositoryLabel(item)]))}>
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand"><div className="brand-mark">TR</div><div><strong>Teamwork</strong><span>Review Agents</span></div></div>
        <nav>{tabs.map((item) => <button key={item.id} className={tab === item.id ? "active" : ""} onClick={() => selectTab(item.id)}><span>{item.mark}</span>{item.label}</button>)}</nav>
        <div className="sidebar-footer" role="status" title={status.backend_update?.error || health.sidebarNote || health.title}>
          <span className={`service-dot ${health.sidebarTone}`} />
          <div>
            <strong>{health.sidebarLabel}</strong>
            {health.sidebarNote && <small>{health.sidebarNote}</small>}
            <small>rev {shortRevision(revision || status.config_revision)}</small>
          </div>
        </div>
      </aside>
      <main className="main" ref={detail.mainRef}>
        <header className={detail.backButton ? "topbar has-detail" : "topbar"}>
          <div className="detail-heading-slot" ref={detail.setHeading} />
          {!detail.backButton && (
            <div className="topbar-heading">
              <span className="eyebrow">MR / PR AUTOMATION</span>
              <div className="topbar-title-row">
                <h1>{tabs.find((item) => item.id === tab)?.label}</h1>
                {tab === "overview" && (
                  <SelectControl
                    className="overview-scope-selector"
                    ariaLabel="运行概览仓库"
                    value={overviewRepositoryId}
                    disabled={loading || confirmingOverviewAction}
                    onChange={changeOverviewRepository}
                    options={repositoryScopeOptions}
                    fitContent
                  />
                )}
              </div>
            </div>
          )}
          <div className="top-actions">
            <label className="token-field"><span>管理 Token</span><input type="password" value={token} placeholder="本机模式可留空"
              onChange={(event) => { setTokenEditing(true); setToken(event.target.value); }}
              onBlur={() => {
                if (!tokenEditing) return;
                setTokenEditing(false);
                persistToken(token);
                if (!updates.blockedByForm) {
                  setError("");
                  void load();
                }
              }} /></label>
            {tab === "overview" && (
              <button
                type="button"
                className="button secondary"
                aria-label="刷新概览列表"
                aria-busy={changeRequestRefresh.busy || eventRefresh.busy}
                disabled={loading || changeRequestRefresh.busy || eventRefresh.busy}
                onClick={() => { void refreshOverviewLists(); }}
              >{changeRequestRefresh.busy || eventRefresh.busy ? "刷新中…" : "刷新"}</button>
            )}
            <div className="detail-actions-slot" ref={detail.setActions} />
            {!detail.backButton && tab !== "model-providers" && (configurableTab || editing) && (
              editing ? (
                <div className="button-group edit-actions">
                  <button className="button secondary" disabled={saving} onClick={cancelEditing}>取消</button>
                  <button className="button primary" disabled={!dirty || saving || !!skillPreview?.error} onClick={save}>
                    {saving ? "保存中…" : skillPreview?.error ? "请检查 ID" : !dirty && tab === "skills" ? "暂无修改" : "保存配置"}
                  </button>
                </div>
              ) : (
                <button className="button primary" onClick={beginEditing}>编辑配置</button>
              )
            )}
          </div>
        </header>
        {!setupDraft && updates.banner}
        <div className="content">
          {loadError && <div role="alert" className="alert error"><span>{loadError}</span><button aria-label="关闭加载错误" onClick={() => setLoadError("")}>×</button></div>}
          {error && <div role="alert" className="alert error"><span>{error}</span><button aria-label="关闭操作错误" onClick={() => setError("")}>×</button></div>}
          {notice && <div className="alert success">{notice}</div>}
          {resumingSync && <RepositorySyncPanel ticket={resumingSync} onResolved={(failure) => {
            forgetSync(resumingSync);
            setResumingSync(null);
            if (failure) setError(`${resumingSync.repositoryId} · ${failure}`);
            else {
              setNotice(`仓库 ${resumingSync.repositoryId} 的远端同步已完成`);
              window.setTimeout(() => setNotice(""), 3500);
            }
          }} />}
          {loading && !resumingSync && <div className="loading-screen"><span className="spinner" />正在连接后台服务…</div>}
          {!loading && document && (
            <DetailNavigation.Provider value={detail.slots}>
              {(tab === "overview" || (tab === "repositories" && !detail.backButton)) && (
                <section className="section-card quick-setup-entry">
                  <div><strong>{document.repositories.length ? "快速接入仓库" : "欢迎使用，先连接第一个仓库"}</strong><p>选择平台、填写 Token、启用所需规则；模型沿用已有配置。</p></div>
                  <button type="button" className="button primary" disabled={editing || repositoryDetailDirty || connectionEditing} title={editing || repositoryDetailDirty || connectionEditing ? "请先保存或取消当前配置编辑" : undefined} onClick={() => setSetupDraft({ document: structuredClone(document), revision })}>一键配置</button>
                </section>
              )}
              {tab === "overview" && (
                <Overview
                  key={overviewRepositoryId}
                  status={status}
                  health={health}
                  overviewStatus={overviewStatus}
                  repositoryId={overviewRepositoryId}
                  repositoryOptions={repositoryScopeOptions}
                  events={events}
                  changeRequests={changeRequests}
                  changeRequestFilter={changeRequestFilter}
                  eventFilter={eventFilter}
                  changeRequestPage={changeRequestPage}
                  eventPage={eventPage}
                  statusRefreshError={visibleRefresh(statusRefresh, reconnect).error}
                  changeRequestRefresh={visibleRefresh(changeRequestRefresh, reconnect)}
                  eventRefresh={visibleRefresh(eventRefresh, reconnect)}
                  onRefreshChangeRequests={() => { void refreshChangeRequests(true); }}
                  onRefreshEvents={() => { void refreshEvents(true); }}
                  emittingKey={emittingKey}
                  triggeringKeys={triggeringKeys}
                  replayingEventIds={replayingEventIds}
                  selectionMode={changeRequestSelectionMode}
                  selectedChangeRequests={selectedChangeRequests}
                  eventSelectionMode={eventSelectionMode}
                  selectedEvents={selectedEvents}
                  detailRefreshToken={detailRefreshToken}
                  confirmationOpen={overviewConfirmation !== null}
                  onAction={control}
                  onEmitDiscovered={requestEmitDiscovered}
                  onTriggerLatestEvent={requestTriggerLatestEvent}
                  onBeginSelection={() => setChangeRequestSelectionMode(true)}
                  onCancelSelection={cancelChangeRequestSelection}
                  onToggleSelection={toggleChangeRequestSelection}
                  onTriggerSelected={requestTriggerLatestEvents}
                  onReplayEvent={requestReplayEvent}
                  onBeginEventSelection={() => setEventSelectionMode(true)}
                  onCancelEventSelection={cancelEventSelection}
                  onToggleEventSelection={toggleEventSelection}
                  onReplaySelectedEvents={requestReplayEvents}
                  onChangeRequestFilterChange={changeOverviewChangeRequestFilter}
                  onEventFilterChange={changeOverviewEventFilter}
                  onChangeRequestPageChange={changeOverviewChangeRequestPage}
                  onEventPageChange={changeOverviewEventPage}
                />
              )}
              {configurableTab && (
                <>
                  {tab === "environment" && <CurlRuntimePanel />}
                  <div className={`edit-mode-banner ${editing ? "editing" : ""}`}>
                    <span>{editing ? "编辑模式" : "只读模式"}</span>
                    <small>{editing ? "修改会暂存在页面中，请使用右上角保存或取消。"
                      : tab === "environment" ? "临时全局模型可单独设置。修改其他选项请点击右上角“编辑配置”。" : "点击右上角“编辑配置”后才能修改。"}</small>
                  </div>
                  {tab === "environment" && <GlobalEnvironment document={document} codexOptions={codexOptions}
                    onChange={changeDocument} readOnly={!editing || saving}
                    temporaryActions={{ revision, locked: dirty || saving, onEditing: setTemporaryEditing,
                      onSaved: (next, version) => acceptItemConfig(normalizeDocument(next), version) }} />}
                  {tab === "skills" && <fieldset className="config-editor-surface" disabled={!editing || saving}>
                    <SkillsEditor
                      document={document} onChange={changeDocument}
                      idDraft={skillIdDraft} idError={skillPreview?.error ?? ""}
                      onIdChange={(draft) => { setSkillIdDraft(draft); setNotice(""); }}
                      onIdBlur={commitSkillId}
                    />
                  </fieldset>}
                  {tab === "environment" && <WorkspaceCleanupPanel document={document} savedDocument={savedDocument} editing={editing} revision={revision} onChange={changeDocument} />}
                  {tab === "environment" && <ConfigHistory key={revision} />}
                </>
              )}
              {tab === "model-providers" && (
                <ModelProvidersEditor
                  document={document}
                  revision={revision}
                  codexOptions={codexOptions}
                  codexRefreshing={codexRefreshing}
                  codexRefreshError={codexRefreshError}
                  onRefreshCodex={refreshCodexCatalog}
                  onSaved={acceptItemConfig}
                  onError={setError}
                  onNotice={(message) => {
                    setNotice(message);
                    window.setTimeout(() => setNotice(""), 3500);
                  }}
                />
              )}
              <div hidden={tab !== "repositories" || detail.backButton !== null}>
                <RepositoryConnectionsEditor
                  document={document}
                  revision={revision}
                  onEditingChange={setConnectionEditing}
                  onSaved={acceptItemConfig}
                  onError={setError}
                  onNotice={(message) => {
                    setNotice(message);
                    window.setTimeout(() => setNotice(""), 3500);
                  }}
                />
              </div>
              {tab === "agents" && (
                <AgentsView
                  document={document}
                  revision={revision}
                  codexOptions={codexOptions}
                  onSaved={acceptItemConfig}
                  onDirtyChange={setAgentDetailDirty}
                  onError={setError}
                  onNotice={(message) => {
                    setNotice(message);
                    window.setTimeout(() => setNotice(""), 3500);
                  }}
                />
              )}
              {tab === "repositories" && (
                <RepositoriesView
                  document={document}
                  revision={revision}
                  onSaved={acceptItemConfig}
                  onDirtyChange={setRepositoryDetailDirty}
                  onError={setError}
                  onNotice={(message) => {
                    setNotice(message);
                    window.setTimeout(() => setNotice(""), 3500);
                  }}
                  onOpenRun={(runId) => {
                    setRequestedRunId(runId);
                    setTab("runs");
                  }}
                />
              )}
              {tab === "rules" && (
                <RulesView
                  document={document}
                  revision={revision}
                  events={eventOptions}
                  status={status}
                  onSaved={acceptItemConfig}
                  onDirtyChange={setRuleDetailDirty}
                  onError={setError}
                  onNotice={(message) => {
                    setNotice(message);
                    window.setTimeout(() => setNotice(""), 3500);
                  }}
                />
              )}
              {tab === "runs" && (
                <RunsView
                  runs={runs}
                  preflightRuns={preflightRuns}
                  repositories={enabledRepositories}
                  filter={executionFilter}
                  requestedRunId={requestedRunId}
                  onRequestedRunOpened={() => setRequestedRunId(null)}
                  onFilterChange={setExecutionFilter}
                  onRefresh={() => { void refreshOperationalData(); }}
                />
              )}
            </DetailNavigation.Provider>
          )}
        </div>
      </main>
      {!loading && document && linkedPreflightId && (
        <PreflightRunDetailDrawer
          key={linkedPreflightId}
          runId={linkedPreflightId}
          depth={0}
          onClose={() => {
            setLinkedPreflightId(null);
            window.history.replaceState(window.history.state, "", withoutPreflightHash(window.location.href));
          }}
        />
      )}
      {setupDraft && <QuickSetupWizard {...setupDraft} EnvironmentEditor={RepositoryEnvironmentEditor}
        PreflightEditor={RepositoryPreflightEditor}
        updateNotice={updates.banner} onClose={() => setSetupDraft(null)} onSaved={(nextDocument, nextRevision) => {
        acceptItemConfig(normalizeDocument(nextDocument), nextRevision);
        setSetupDraft(null);
        setNotice("仓库配置已完成，所选规则已生效；未额外立即执行 Agent。");
        void refreshOperationalData();
      }} />}
      <OverviewConfirmationDialog
        model={overviewConfirmation}
        busy={confirmingOverviewAction}
        onCancel={closeOverviewConfirmation}
        onConfirm={() => { void confirmOverviewAction(); }}
      />
      <AgentActionConfirmationDialog
        model={pendingAgentExitTab ? {
          eyebrow: "AGENT CONFIGURATION",
          title: "离开 Agent 编辑页？",
          description: "当前 Agent 仍有未保存修改，离开后页面草稿将被放弃。",
          details: [
            { label: "即将前往", value: tabs.find((item) => item.id === pendingAgentExitTab)?.label ?? pendingAgentExitTab },
            { label: "配置版本", value: shortRevision(revision), mono: true },
          ],
          impactTitle: "已保存配置不会变化",
          impact: "只会放弃当前 Agent 的页面草稿，后台运行状态不会受到影响。",
          confirmLabel: "放弃并离开",
          dangerous: true,
        } : null}
        onCancel={() => setPendingAgentExitTab(null)}
        onConfirm={() => {
          if (!pendingAgentExitTab) return;
          setAgentDetailDirty(false);
          setTab(pendingAgentExitTab);
          setPendingAgentExitTab(null);
        }}
      />
      <AgentActionConfirmationDialog
        model={pendingRuleExitTab ? {
          eyebrow: "TRIGGER RULE",
          title: "离开规则编辑页？",
          description: "当前规则仍有未保存修改，离开后页面草稿将被放弃。",
          details: [
            { label: "即将前往", value: tabs.find((item) => item.id === pendingRuleExitTab)?.label ?? pendingRuleExitTab },
            { label: "配置版本", value: shortRevision(revision), mono: true },
          ],
          impactTitle: "已保存配置不会变化",
          impact: "只会放弃当前规则的页面草稿，历史事件和后台运行状态不会受到影响。",
          confirmLabel: "放弃并离开",
          dangerous: true,
        } : null}
        onCancel={() => setPendingRuleExitTab(null)}
        onConfirm={() => {
          if (!pendingRuleExitTab) return;
          setRuleDetailDirty(false);
          setTab(pendingRuleExitTab);
          setPendingRuleExitTab(null);
        }}
      />
      <AgentActionConfirmationDialog
        model={pendingRepositoryExitTab ? {
          eyebrow: "REPOSITORY CONFIGURATION",
          title: "离开仓库编辑页？",
          description: "当前仓库仍有未保存修改，离开后页面草稿将被放弃。",
          details: [
            { label: "即将前往", value: tabs.find((item) => item.id === pendingRepositoryExitTab)?.label ?? pendingRepositoryExitTab },
            { label: "配置版本", value: shortRevision(revision), mono: true },
          ],
          impactTitle: "已保存配置和本地目录不会变化",
          impact: "只会放弃当前仓库的页面草稿，基础仓库、历史事件和后台运行状态不会受到影响。",
          confirmLabel: "放弃并离开",
          dangerous: true,
        } : null}
        onCancel={() => setPendingRepositoryExitTab(null)}
        onConfirm={() => {
          if (!pendingRepositoryExitTab) return;
          setRepositoryDetailDirty(false);
          setTab(pendingRepositoryExitTab);
          setPendingRepositoryExitTab(null);
        }}
      />
    </div>
    </RepositoryNamesContext.Provider>
    </UpdateGuard.Provider>
  );
}
