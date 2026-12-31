"""扫描、事件规则和 Agent 执行的顶层编排。"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Callable

from .agent_capacity import AgentCapacity
from .config import AppConfig, RepositoryConfig, RuleConfig, ScheduledRuleConfig
from .environment import resolve_provider_token
from .events import (
    detect_activity_events,
    detect_events,
    detect_first_seen_events,
    detect_target_branch_event,
)
from .executor import AgentExecutor, RunDeferredForUpdate
from .disk_space import is_disk_full_error, preflight_disk_paths, probe_disk_space
from .models import (
    AgentResult,
    ChangeEvent,
    ChangeRequestActivityBatch,
    ChangeRequestSnapshot,
    LocalPreflightContext,
    PreflightResult,
    ScheduledRunContext,
    stable_hash,
)
from .preflight import PreflightExecutor, preflight_idempotency_key
from .providers import BaseProvider, ProviderError, create_provider
from .repository_activity import RepositoryActivity
from .rules import rule_matches
from .state import (
    CANCEL_SOURCE_ADMINISTRATOR,
    CANCEL_SOURCE_SERVICE_SHUTDOWN,
    InboxTip,
    PreflightRerunConflict,
    ScanReplacement,
    StateStore,
)


EVENT_RETRY_BACKOFF_SECONDS = 1.0
LOGGER = logging.getLogger(__name__)


@dataclass
class CycleSummary:
    """一次扫描和处理周期的统计结果。"""

    repositories: int = 0
    snapshots: int = 0
    new_events: int = 0
    processed_events: int = 0
    preflight_runs: int = 0
    preflight_failures: int = 0
    preflight_errors: int = 0
    agent_runs: int = 0
    scheduled_occurrences: int = 0
    # 单仓异常同时保留在命令行的完整错误列表，管理后台按仓库单独提示。
    repository_failures: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RuleInvocation:
    """一条规则在一个扫描或手动批次中计划出的 Agent 调用。"""

    rule: RuleConfig
    agent_name: str
    events: tuple[ChangeEvent, ...]

    @property
    def actions(self) -> tuple[str, ...]:
        """按事件产生顺序返回去重后的动作列表。"""

        return tuple(dict.fromkeys(event.type for event in self.events))

    @property
    def idempotency_key(self) -> str:
        """返回当前规则、Agent 与匹配事件组合的稳定调度键。"""

        event_ids = tuple(event.id for event in self.events)
        return stable_hash(
            event_ids[0] if len(event_ids) == 1 else event_ids,
            self.rule.name,
            self.agent_name,
        )


def _event_batch_key(event: ChangeEvent) -> str:
    """返回事件所属批次；缺少批次时禁止跨事件猜测合并。"""

    return event.batch_id or f"event:{event.id}"


def _event_dedup_keys(
    rule: RuleConfig, event: ChangeEvent, *, across_only: bool = False,
) -> list[tuple[str, ...]]:
    """每个维度独立选择范围。手动重放即使选择跨轮也只合并本次点击。"""

    snapshot = event.current_snapshot
    keys = []
    for mode, kind, value in (
        (rule.deduplicate_per_scan, "change_request", str(event.number)),
        (rule.deduplicate_source_branch_per_scan, "source_branch", snapshot.source_branch),
        (rule.deduplicate_target_branch_per_scan, "target_branch", snapshot.target_branch),
    ):
        if mode and value:
            across = mode == "across_scans" and event.origin == "scanner"
            if across_only and not across:
                continue
            scope = "" if across else _event_batch_key(event)
            # 只有源分支维度需要区分 Fork。目标分支及 MR / PR 仍使用原有合并范围。
            project = event.source_project_key if kind == "source_branch" else ()
            keys.append((event.origin, scope, event.provider, event.repository_id, kind, *project, value))
    return keys


def _complete_scan_events(
    events: list[ChangeEvent], scanning: dict[tuple[str, str], asyncio.Event] | None,
) -> list[ChangeEvent]:
    """按仓库排除未写完的批次，避免暂时的分组结果永久抑制其他事件。"""

    if not scanning:
        return events
    return [event for event in events if (event.repository_id, event.batch_id) not in scanning]


def _post_ci_check(
    rule: RuleConfig, event: ChangeEvent, scan_barriers: dict[tuple[str, str], asyncio.Event] | None = None,
) -> ScanReplacement | None:
    """门禁后和 Agent 准入前复用调度选胜，只有跨轮维度直接匹配才能替代旧审核。"""

    keys = set(_event_dedup_keys(rule, event, across_only=True))
    if not keys:
        return None

    def select(events: list[ChangeEvent], suppressed: dict[str, set[str]]) -> ChangeEvent | None:
        """排队期间可能开始新的扫描，在写事务内读取实时边界。"""

        complete = _complete_scan_events(events, scan_barriers.copy() if scan_barriers is not None else None)
        _, winners = _rule_selection(rule, complete, suppressed)
        for candidate in reversed(winners):
            if (_event_batch_key(candidate) != _event_batch_key(event)
                    and not keys.isdisjoint(_event_dedup_keys(rule, candidate, across_only=True))):
                return candidate
        return None

    return select


def _deduplicated_matches(
    rule: RuleConfig,
    events: list[ChangeEvent],
) -> list[ChangeEvent]:
    """候选按收件箱顺序传入，保留每个连通组中最新批次的最新事件。"""

    if len(events) < 2 or not (
        rule.deduplicate_per_scan
        or rule.deduplicate_source_branch_per_scan
        or rule.deduplicate_target_branch_per_scan
    ):
        return events

    parent = list(range(len(events)))

    def find(index: int) -> int:
        """查找并压缩并查集根节点。"""

        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    owners: dict[tuple[str, ...], int] = {}
    batches: dict[str, int] = {}
    for index, event in enumerate(events):
        batches.setdefault(_event_batch_key(event), index)
        for key in _event_dedup_keys(rule, event):
            owner = owners.setdefault(key, index)
            parent[find(index)] = find(owner)

    def order(event: ChangeEvent) -> tuple[int, datetime, str]:
        """强推或补采的提交原始时间可能更早，跨轮须先看扫描先后。"""

        return batches[_event_batch_key(event)], event.deduplication_time, event.id

    winners: dict[int, ChangeEvent] = {}
    for index, event in enumerate(events):
        root = find(index)
        if root not in winners or order(event) > order(winners[root]):
            winners[root] = event
    selected = {event.id for event in winners.values()}
    return [event for event in events if event.id in selected]


def _rule_selection(
    rule: RuleConfig, events: list[ChangeEvent], suppressed: dict[str, set[str]] | None,
) -> tuple[list[ChangeEvent], list[ChangeEvent]]:
    """同一事件可能保留其他规则。分组前先排除本规则已跳过和不匹配的事件。"""

    matched = [
        event for event in events
        if not (suppressed and rule.name in suppressed.get(event.id, ())) and rule_matches(rule, event)
    ]
    return matched, _deduplicated_matches(rule, matched)


def plan_rule_invocations(
    rules: list[RuleConfig],
    events: list[ChangeEvent],
    suppressed: dict[str, set[str]] | None = None,
) -> list[RuleInvocation]:
    """按规则配置将匹配事件规划为一次或多次 Agent 调用。"""

    invocations: list[RuleInvocation] = []
    for rule in rules:
        _, selected = _rule_selection(rule, events, suppressed)
        for agent_name in dict.fromkeys(rule.agents):
            invocations.extend(
                RuleInvocation(rule, agent_name, (event,)) for event in selected
            )
    return invocations


class Orchestrator:
    """单服务编排器；跨进程一致性由 SQLite 负责。"""

    def __init__(
        self, config: AppConfig, *, recover_interrupted: bool = True,
        update_pending: Callable[[], bool] | None = None,
        scan_barriers: dict[tuple[str, str], asyncio.Event] | None = None,
        startup_scans: set[str] | None = None,
        notify_events: Callable[[], None] | None = None,
        activity: RepositoryActivity | None = None,
        current_orchestrator: Callable[[], Orchestrator] | None = None,
        capacity: AgentCapacity | None = None,
    ) -> None:
        self.activity = activity or RepositoryActivity()
        self._generation = self.activity.generation
        self._current_orchestrator = current_orchestrator or (lambda: self)
        self.config = config
        self.store = StateStore(config.database.path)
        self.store.initialize()
        if recover_interrupted:
            self.store.recover_interrupted_work()
        # 定时批次与事件批次共用运行时传入的主机采样和升降档计时。
        self.executor = AgentExecutor(config, self.store, capacity=capacity)
        # 旧配置的编排器也必须看到同一服务的更新状态。
        self.update_pending = update_pending or (lambda: False)
        # 配置热加载后，新扫描与旧调度器仍需识别同一批尚未写完的事件。
        self._scan_barriers = scan_barriers if scan_barriers is not None else {}
        self._startup_scans = startup_scans if startup_scans is not None else set()
        self._notify_events = notify_events
        self.executor.update_pending = self.update_pending
        self.preflight = PreflightExecutor(config, self.store)
        self._shutdown_requested = False
        self._disk_errors_migrated = False
        self._next_disk_check = 0.0

    async def request_shutdown(self) -> list[str]:
        """停止创建新 Agent，并持久化取消当前服务的全部活动运行。"""

        self._shutdown_requested = True
        self.preflight.shutdown.set()
        self.executor.begin_shutdown()
        run_ids = await asyncio.to_thread(self.store.request_cancel_active_runs)
        for run_id in run_ids:
            await asyncio.to_thread(
                self.store.append_run_log,
                run_id,
                stream="system",
                event_type="run.cancel_requested",
                payload={
                    "run_id": run_id,
                    "reason": "服务正在停止",
                    "source": "service_shutdown",
                },
            )
        return run_ids

    @staticmethod
    def _scan_state_key(repository_id: str) -> str:
        """返回仓库扫描时间水位的持久化键。"""

        return f"repository_scan:{repository_id}"

    @staticmethod
    def _activity_cursor(batch: ChangeRequestActivityBatch) -> dict[str, Any]:
        """把最新 Provider 活动与增量位置一起写入持久化游标。"""

        cursor = dict(batch.cursor)
        cursor["latest_activity_checked"] = True
        if batch.latest_activity is not None:
            cursor["latest_activity"] = batch.latest_activity.model_dump(mode="json")
        return cursor

    def _last_scan_completed_at(self, repository_id: str) -> datetime | None:
        """读取仓库上一次成功完成扫描的精确时间。"""

        state = self.store.get_service_state(self._scan_state_key(repository_id))
        if not state or not state.get("completed_at"):
            return None
        try:
            completed_at = datetime.fromisoformat(str(state["completed_at"]))
        except ValueError:
            return None
        if completed_at.tzinfo is None:
            completed_at = completed_at.replace(tzinfo=UTC)
        return completed_at

    def _updated_since(self, repository_id: str) -> datetime | None:
        """从上次成功扫描的开始时间回看，覆盖长扫描和退避期间的变化。"""

        started_at = self._last_successful_scan_started_at(repository_id)
        if started_at is None:
            return None
        overlap_seconds = max(60, self.config.scanner.interval_seconds * 2)
        return started_at - timedelta(seconds=overlap_seconds)

    def _last_successful_scan_started_at(self, repository_id: str) -> datetime | None:
        """读取上一次成功轮次的开始时间，旧数据回退到完成时间。"""

        state = self.store.get_service_state(self._scan_state_key(repository_id))
        if not state:
            return None
        value = state.get("started_at") or state.get("completed_at")
        if not value:
            return None
        try:
            started_at = datetime.fromisoformat(str(value))
        except ValueError:
            return None
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)
        return started_at

    async def _initialize_activity_cursors(
        self,
        provider: BaseProvider,
        repository: RepositoryConfig,
    ) -> None:
        """在候选筛选前为已有快照补齐活动基线，避免首次变化被吞掉。"""

        while True:
            snapshots = await asyncio.to_thread(
                self.store.snapshots_without_activity_cursor,
                provider.name,
                repository.id,
                limit=self.config.scanner.max_items_per_repository,
            )
            if not snapshots:
                return
            activity_failed = False
            for snapshot in snapshots:
                previous_cursor = await asyncio.to_thread(
                    self.store.load_activity_cursor, snapshot.provider,
                    snapshot.repository_id, snapshot.number,
                )
                activity_batch = await provider.list_change_request_activities(
                    repository,
                    snapshot.number,
                    cursor=previous_cursor if (previous_cursor or {}).get("activity_error") else None,
                )
                if activity_batch is None:
                    return
                await asyncio.to_thread(
                    self.store.save_activity_cursor,
                    snapshot.provider,
                    snapshot.repository_id,
                    snapshot.number,
                    self._activity_cursor(activity_batch),
                )
                activity_failed = activity_failed or bool(activity_batch.cursor.get("activity_error"))
            # 失败项下轮再试，不能在同一扫描中无限重取；同批其他 MR 仍继续处理。
            if activity_failed or len(snapshots) < self.config.scanner.max_items_per_repository:
                return

    @staticmethod
    async def _target_branch_heads(
        provider: BaseProvider,
        repository: RepositoryConfig,
        snapshots: list[ChangeRequestSnapshot],
    ) -> dict[str, str]:
        """一次扫描只读取每个打开目标分支的一份真实 Head。"""

        resolver = getattr(provider, "get_branch_head", None)
        if not callable(resolver):
            # 兼容不实现新接口的测试替身与外部 Provider。
            return {}
        branches = sorted(
            {
                snapshot.target_branch
                for snapshot in snapshots
                if snapshot.state == "opened" and snapshot.target_branch
            }
        )
        heads = await asyncio.gather(
            *(resolver(repository, branch) for branch in branches)
        )
        return dict(zip(branches, heads, strict=True))

    async def _scan_repository(
        self,
        provider: BaseProvider,
        repository: RepositoryConfig,
        scan_batch_id: str,
        summary: CycleSummary,
    ) -> datetime:
        """逐请求保存扫描结果，返回开始时间供整仓成功后推进水位。"""

        scan_started_at = datetime.now(UTC)
        last_scan_started_at = await asyncio.to_thread(
            self._last_successful_scan_started_at,
            repository.id,
        )
        event_window_start = last_scan_started_at or (
            scan_started_at
            - timedelta(seconds=self.config.scanner.interval_seconds)
        )
        await self._initialize_activity_cursors(provider, repository)
        updated_since = await asyncio.to_thread(
            self._updated_since,
            repository.id,
        )
        snapshots = await provider.list_change_requests(
            repository,
            updated_since=updated_since,
        )
        stored_snapshots = await asyncio.to_thread(
            self.store.repository_snapshots,
            provider.name,
            repository.id,
        )
        stored_by_key = {item.key: item for item in stored_snapshots}
        target_heads = await self._target_branch_heads(
            provider,
            repository,
            [*stored_snapshots, *snapshots],
        )
        normalized_snapshots: list[ChangeRequestSnapshot] = []
        for snapshot in snapshots:
            old = stored_by_key.get(snapshot.key)
            target_head_sha = target_heads.get(snapshot.target_branch)
            if target_head_sha:
                snapshot = snapshot.model_copy(
                    update={"target_head_sha": target_head_sha}
                )
            elif old is not None and old.target_head_sha:
                snapshot = snapshot.model_copy(
                    update={"target_head_sha": old.target_head_sha}
                )
            normalized_snapshots.append(snapshot)
        snapshots = normalized_snapshots
        candidate_keys = {item.key for item in snapshots}
        for snapshot in snapshots:
            old = stored_by_key.get(snapshot.key)
            activity_cursor = await asyncio.to_thread(
                self.store.load_activity_cursor,
                snapshot.provider,
                snapshot.repository_id,
                snapshot.number,
            )
            if old is None:
                activity_batch = await provider.list_change_request_activities(
                    repository,
                    snapshot.number,
                    cursor=activity_cursor,
                    since=event_window_start,
                )
            else:
                activity_batch = await provider.list_change_request_activities(
                    repository,
                    snapshot.number,
                    cursor=activity_cursor,
                )
            if activity_batch is not None and (
                (activity_batch.observed_head_sha is not None and activity_batch.observed_head_sha != snapshot.head_sha)
                or (activity_batch.observed_state is not None and activity_batch.observed_state != snapshot.state)
            ):
                # 快照与活动并非同一版本时保留原事务，下一轮读取一致视图后再生成事件。
                raise ProviderError(f"MR !{snapshot.number} 在读取活动期间发生变化，等待下次扫描重试")
            if old is None:
                events = detect_first_seen_events(
                    snapshot,
                    (
                        activity_batch.activities
                        if activity_batch is not None and not activity_batch.baseline
                        else ()
                    ),
                    event_window_start=event_window_start,
                    emit_discovered=(
                        self.config.scanner.emit_initial_events
                        or repository.preflight.enabled
                    ),
                    batch_id=scan_batch_id,
                )
            elif activity_batch is not None and not activity_batch.baseline:
                events = detect_activity_events(
                    old,
                    snapshot,
                    activity_batch.activities,
                    batch_id=scan_batch_id,
                )
            else:
                events = detect_events(
                    old,
                    snapshot,
                    emit_initial=self.config.scanner.emit_initial_events,
                    batch_id=scan_batch_id,
                )
            events.extend(
                detect_target_branch_event(
                    old,
                    snapshot,
                    batch_id=scan_batch_id,
                    occurred_at=scan_started_at,
                )
            )
            inserted = await asyncio.to_thread(
                self.store.save_snapshot_and_events,
                snapshot,
                events,
                scanning=True,
                warmup_policy=repository.preflight,
                activity_cursor=(
                    self._activity_cursor(activity_batch)
                    if activity_batch is not None
                    else None
                ),
            )
            summary.snapshots += 1
            summary.new_events += inserted
        for old in stored_snapshots:
            if old.state != "opened" or old.key in candidate_keys:
                continue
            target_head_sha = target_heads.get(old.target_branch)
            if not target_head_sha or target_head_sha == old.target_head_sha:
                continue
            current = old.model_copy(update={"target_head_sha": target_head_sha})
            events = detect_target_branch_event(
                old,
                current,
                batch_id=scan_batch_id,
                occurred_at=scan_started_at,
            )
            inserted = await asyncio.to_thread(
                self.store.save_snapshot_and_events,
                current,
                events,
                scanning=True,
                warmup_policy=repository.preflight,
            )
            summary.snapshots += 1
            summary.new_events += inserted
        return scan_started_at

    async def scan(self, summary: CycleSummary) -> None:
        """仓库之间限并发，单仓库内仍按原顺序提交快照、活动游标与扫描水位。"""

        scan_batch_id = uuid.uuid4().hex
        slots = asyncio.Semaphore(self.config.scanner.max_concurrent_repositories)

        async def scan_one(repository: RepositoryConfig) -> CycleSummary:
            """每个仓库独立创建客户端和统计，单仓失败不取消其他仓库。"""

            local = CycleSummary(repositories=1)
            async with slots:
                # 取得并发名额前可能已经迁移，跳过旧地址，交给配置更新唤醒的新扫描。
                if self.activity.changed_since(repository.id, self._generation):
                    return CycleSummary()
                key = (repository.id, scan_batch_id)
                self._scan_barriers[key] = asyncio.Event()
                completed = False
                try:
                    provider_config = self.config.providers[repository.provider]
                    token = resolve_provider_token(self.config, provider_config, repository)
                    async with create_provider(
                        repository.provider, provider_config, self.config.scanner, token=token,
                    ) as provider:
                        started = await self._scan_repository(provider, repository, scan_batch_id, local)
                    # 平台查询和客户端退出都成功，才允许本批事件作为跨轮替代依据。
                    if started is not None:
                        await asyncio.to_thread(self.store.finish_scan_batch, *key, watermark={
                            "started_at": started.isoformat(), "completed_at": datetime.now(UTC).isoformat(),
                        })
                        completed = True
                except Exception as exc:
                    message = f"扫描仓库 {repository.id} 失败：{exc}"
                    local.errors.append(message)
                    # 数据库和本机存储故障可能影响其他仓库，不能降为仓库告警。
                    if not isinstance(exc, (sqlite3.Error, OSError)):
                        local.repository_failures[repository.id] = message
                finally:
                    try:
                        if not completed and local.new_events:
                            await asyncio.to_thread(self.store.finish_scan_batch, *key)
                    except (sqlite3.Error, OSError) as exc:
                        # 结算失败也要保留原扫描错误，不能让单仓的清理异常取消其他仓库。
                        local.errors.append(f"记录仓库 {repository.id} 扫描失败状态时出错：{exc}")
                    finally:
                        # 数据库不可写时仍释放屏障，未确认的事件不会参与跨轮去重。
                        self._scan_barriers.pop(key).set()
                        # 每个仓库完成自己的首轮即可恢复，慢仓库不会拖住已就绪的仓库。
                        recovering = repository.id in self._startup_scans
                        self._startup_scans.discard(repository.id)
                        if (local.new_events or recovering) and self._notify_events:
                            self._notify_events()
            return local

        # 沿用 Provider 分组顺序，汇总顺序不受网络响应先后影响。
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(scan_one(repo))
                for provider in self.config.providers
                for repo in self.config.repositories if repo.enabled and repo.provider == provider
            ]
        for task in tasks:
            local = task.result()
            summary.repositories += local.repositories
            summary.snapshots += local.snapshots
            summary.new_events += local.new_events
            summary.repository_failures.update(local.repository_failures)
            summary.errors.extend(local.errors)

    async def _run_agent(
        self,
        invocation: RuleInvocation,
        *,
        preflight_result: PreflightResult | None = None,
    ) -> AgentResult | None:
        """执行一条规则产生的 Agent 任务，额度由执行器持久化申请。"""

        event = invocation.events[0]
        repository = self.config.repository_map()[event.repository_id]
        snapshot = event.current_snapshot
        # 跳过原因按本条规则判定，不能借用同批次其他规则的成功门禁。
        if not invocation.rule.run_preflight:
            reason = "本轮触发规则未要求本地 CI"
        elif not repository.preflight.enabled:
            reason = "仓库未启用本地 CI"
        elif snapshot.state != "opened":
            reason = "变更请求已关闭或合并，不执行本地 CI"
        else:
            reason = None
        if reason is not None:
            local_preflight = LocalPreflightContext(
                repository_id=event.repository_id,
                number=event.number,
                head_sha=snapshot.head_sha,
                status="skipped",
                reason=reason,
            )
        else:
            # 成功证据只认本次编排取得的同仓库、同编号及同源版本结果。
            if (
                preflight_result is None
                or preflight_result.status != "success"
                or preflight_result.repository_id != event.repository_id
                or preflight_result.number != event.number
                or preflight_result.head_sha != snapshot.head_sha
            ):
                raise RuntimeError("本地 CI 门禁缺少匹配当前源提交的成功结果")
            local_preflight = LocalPreflightContext(
                repository_id=event.repository_id,
                number=event.number,
                head_sha=snapshot.head_sha,
                status="passed",
                reason="后台本地 CI 门禁已通过",
                run_id=preflight_result.run_id,
                reused=preflight_result.reused,
            )
        return await self.executor.execute(
            agent_name=invocation.agent_name,
            event=event,
            actions=invocation.actions,
            rule_name=invocation.rule.name,
            inherit_workspace=invocation.rule.inherit_workspace,
            idempotency_key=invocation.idempotency_key,
            local_preflight=local_preflight,
            # 只有规则授予跨轮去重权限时才会得到复查函数，手动重放不参与。
            queue_check=_post_ci_check(invocation.rule, event, self._scan_barriers),
        )

    def _review_checks(self, invocations: list[RuleInvocation]) -> dict[tuple[str, str], ScanReplacement]:
        """同一事件、规则的多个 Agent 共享一份跨轮匹配条件。"""

        checks = {}
        for invocation in invocations:
            for event in invocation.events:
                select = _post_ci_check(invocation.rule, event, self._scan_barriers)
                if select is not None:
                    checks[event.id, invocation.rule.name] = select
        return checks

    def _ci_replacement_check(
        self, invocations: list[RuleInvocation],
    ) -> Callable[[], ChangeEvent | None] | None:
        """仅当所有门禁使用者都被替代且无法复用时，停止当前批次的自动 CI。"""

        checks = self._review_checks(invocations)
        if not checks or any((item.events[0].id, item.rule.name) not in checks for item in invocations):
            return None
        key = preflight_idempotency_key(self.config, invocations[0].events[0])

        def replacement() -> ChangeEvent | None:
            """目标分支变化也会触发审核，须比较真正的 CI 执行键，不能只看事件类型。"""

            winners = self.store.scan_replacements(checks)
            if len(winners) != len(checks):
                return None
            current = self._current_orchestrator().config
            for winner in winners.values():
                repo = current.repository_map().get(winner.repository_id)
                if not repo or not repo.enabled:
                    return None
                if (repo.preflight.enabled and winner.current_snapshot.state == "opened"
                        and preflight_idempotency_key(current, winner) == key):
                    return None
            return next(iter(winners.values()))

        return replacement

    async def _diagnose_preflight(self, event: ChangeEvent, result: Any, summary: CycleSummary) -> None:
        """诊断错误单独记录，不使已失败的 CI 重新执行或放行审核。"""

        if self._shutdown_requested:
            return
        from .ci_diagnosis import diagnose_ci_failure

        try:
            if await diagnose_ci_failure(self.config, self.store, self.executor, event, result):
                summary.agent_runs += 1
        except Exception:
            LOGGER.exception("CI 失败诊断调度异常，CI 运行 %s", result.run_id)
            # 持久化不可用时保留底层日志；告警不能反过来改变 CI 的真实结果。
            try:
                await asyncio.to_thread(self.store.finish_preflight_diagnosis, result.run_id, status="failed", error="CI 诊断调度异常，请查看后台错误日志")
            except Exception:
                LOGGER.exception("无法保存 CI 诊断异常，CI 运行 %s", result.run_id)

    async def run_scheduled_rule(
        self,
        rule: ScheduledRuleConfig,
        *,
        scheduled_at: float,
        schedule_signature: str,
    ) -> CycleSummary:
        """持久化一次到期周期并并行创建所有仓库与 Agent 根运行。"""

        summary = CycleSummary()
        occurrence_id = stable_hash(
            "scheduled-occurrence",
            rule.name,
            schedule_signature,
            scheduled_at,
        )
        reserved = await asyncio.to_thread(
            self.store.reserve_scheduled_occurrence,
            occurrence_id=occurrence_id,
            rule_name=rule.name,
            schedule_signature=schedule_signature,
            scheduled_at=scheduled_at,
            config_revision=self.config.revision,
        )
        if not reserved:
            return summary
        summary.scheduled_occurrences = 1
        created_at = datetime.now(UTC)
        repository_map = self.config.repository_map()
        repository_ids = rule.repositories or [
            repository.id
            for repository in self.config.repositories
            if repository.enabled
        ]
        tasks: list[tuple[str, str, asyncio.Task[AgentResult | None]]] = []
        for repository_id in dict.fromkeys(repository_ids):
            repository = repository_map.get(repository_id)
            if repository is None or not repository.enabled:
                summary.errors.append(
                    f"定时规则 {rule.name} 的仓库 {repository_id} 不存在或已停用"
                )
                continue
            for agent_name in dict.fromkeys(rule.agents):
                schedule = ScheduledRunContext(
                    rule_name=rule.name,
                    occurrence_id=occurrence_id,
                    scheduled_at=datetime.fromtimestamp(scheduled_at, tz=UTC),
                    created_at=created_at,
                    repository_id=repository_id,
                )
                task = asyncio.create_task(
                    self.executor.execute(
                        agent_name=agent_name,
                        schedule=schedule,
                        rule_name=rule.name,
                        inherit_workspace=rule.inherit_workspace,
                        idempotency_key=stable_hash(
                            "scheduled-run",
                            occurrence_id,
                            repository_id,
                            agent_name,
                        ),
                    ),
                    name=(
                        f"scheduled-run-{rule.name}-{repository_id}-{agent_name}"
                    ),
                )
                self.activity.track_schedule(task, [repository_id])
                tasks.append((repository_id, agent_name, task))
        # 子任务已逐仓登记，先完成的仓库无需等待同周期其他仓库退出。
        self.activity.scheduled.pop(asyncio.current_task(), None)
        if not tasks:
            return summary
        results = await asyncio.gather(
            *(task for _, _, task in tasks),
            return_exceptions=True,
        )
        summary.agent_runs = sum(
            isinstance(result, AgentResult) for result in results
        )
        for (repository_id, agent_name, _), result in zip(
            tasks,
            results,
            strict=True,
        ):
            if isinstance(result, RunDeferredForUpdate):
                continue
            if isinstance(result, BaseException):
                summary.errors.append(
                    f"定时规则 {rule.name} 执行 {repository_id} / "
                    f"{agent_name} 失败：{result}"
                )
        return summary

    async def _settle_unmatched_waiting_events(
        self,
        summary: CycleSummary,
        events: list[ChangeEvent],
    ) -> list[ChangeEvent]:
        """提前收敛资源队列中确定无匹配规则的待处理事件。"""

        if not events or self._shutdown_requested:
            return events
        repository = self.config.repository_map().get(events[0].repository_id)
        if repository is None or not repository.enabled:
            return events
        try:
            unmatched_event_ids = [
                event.id
                for event in events
                if not any(rule_matches(rule, event) for rule in self.config.rules)
            ]
        except Exception:
            # 规则条件异常仍交给既有批次处理路径记录失败，不能中断调度循环。
            return events
        settled_event_ids = await asyncio.to_thread(
            self.store.settle_pending_events_as_unmatched,
            unmatched_event_ids,
        )
        for event_id in settled_event_ids:
            await asyncio.to_thread(
                self.store.finalize_terminal_target_event_context,
                event_id,
            )
        summary.processed_events += len(settled_event_ids)
        settled = set(settled_event_ids)
        return [event for event in events if event.id not in settled]

    async def _settle_scan_deduplicated_events(
        self,
        summary: CycleSummary,
        expected_tip: InboxTip | None = None,
    ) -> bool:
        """在资源调度前合并等待事件。返回 False 时须丢弃整轮规划，不能继续领取。"""

        if expected_tip is None:
            expected_tip = await asyncio.to_thread(self.store.inbox_tip)
        snapshot = await asyncio.to_thread(self.store.pending_scan_candidates, expected_tip)
        if snapshot is None:
            return False
        events, previous = snapshot
        # 候选已在同一读事务中限定为成功批次。尚未撤销的内存屏障只延后领取，
        # 不能从分组中删掉已确认的候选，否则会提前拆散跨分支的连通组。
        events = [event for event in events if not self.activity.changed_since(event.repository_id, self._generation)]
        if not events:
            return True
        winners: set[str] = set()
        dropped: dict[str, set[str]] = {}
        across: set[str] = set()
        try:
            for rule in self.config.rules:
                if not rule.enabled or not rule.agents:
                    continue
                candidates, chosen = _rule_selection(rule, events, previous)
                selected = {event.id for event in chosen}
                winners.update(selected)
                for event in candidates:
                    if event.id not in selected:
                        dropped.setdefault(event.id, set()).add(rule.name)
                        if "across_scans" in (
                            rule.deduplicate_per_scan, rule.deduplicate_source_branch_per_scan,
                            rule.deduplicate_target_branch_per_scan,
                        ):
                            across.add(event.id)
        except Exception:
            # 条件解析失败交给原有单资源流程报告，不提前吞掉任何调用。
            return True

        # 只对实际有待写回结果的仓库登记，空队列不阻止保存。
        if not dropped:
            return True
        affected = {event.repository_id for event in events if event.id in dropped}
        candidates = {event.id: previous.get(event.id, set()) for event in events if event.repository_id in affected}
        suppressions = [(event_id, name) for event_id in dropped.keys() & winners for name in dropped[event_id]]
        terminal = {
            event_id: "cross_scan_deduplicated" if event_id in across else "scan_deduplicated"
            for event_id in dropped.keys() - winners
        }
        with self.activity.using(affected, "合并待处理事件"):
            committed = await asyncio.to_thread(
                self.store.apply_scan_deduplication, expected_tip, candidates, suppressions, terminal,
            )
            if not committed:
                return False
            # 只有提交成功的整条事件才计入处理数，部分跳过的事件仍要执行其他规则。
            summary.processed_events += len(terminal)
            for event_id in terminal:
                await asyncio.to_thread(self.store.finalize_terminal_target_event_context, event_id)
        return True

    async def _process_resource_events(
        self,
        summary: CycleSummary,
        resource: tuple[str, int],
        expected_tip: InboxTip | None = None,
        scanning: dict[tuple[str, str], asyncio.Event] | None = None,
    ) -> str | None:
        """按批次顺序处理单个 PR / MR 当前已经入队的事件。"""

        events = await asyncio.to_thread(
            self.store.pending_events_for_resource,
            resource[0],
            resource[1],
            max_attempts=self.config.runtime.event_retry_count + 1,
        )
        max_attempts = self.config.runtime.event_retry_count + 1
        batches: dict[tuple[str, int, str], list[ChangeEvent]] = {}
        for event in events:
            batch_key = (
                event.repository_id,
                event.number,
                event.batch_id or event.current_snapshot.updated_at.isoformat(),
            )
            batches.setdefault(batch_key, []).append(event)

        ordered_batches = list(batches.values())
        if len(ordered_batches) > 1:
            await asyncio.to_thread(
                self.store.set_event_queue_reason,
                (
                    event.id
                    for batch_events in ordered_batches[1:]
                    for event in batch_events
                ),
                "change_request_order",
            )

        for batch_events in ordered_batches:
            # 其他仓库可能已经唤醒调度。等同仓本轮写完后重新读取并去重，不能抢跑半批事件。
            first = batch_events[0]
            key = (first.repository_id, first.batch_id)
            barrier = (scanning or {}).get(key) or self._scan_barriers.get(key)
            if first.origin == "scanner" and barrier is not None:
                await barrier.wait()
                return None
            # 未领取的批次留在收件箱，已领取的批次继续结算各自的运行。
            if self.update_pending():
                return None
            deferred_event_ids: set[str] = set()
            service_interrupted = False
            retry_deferred = False
            claimed = await asyncio.to_thread(
                self.store.claim_event_batch, [event.id for event in batch_events], max_attempts,
                expected_tip=expected_tip,
            )
            if claimed is None:
                # 前一批 CI / Agent 执行时又有扫描入队，交还调度循环重新规划。
                return None
            claimed_events = [event for event in batch_events if event.id in claimed]
            if not claimed_events:
                continue

            repository = self.config.repository_map().get(claimed_events[0].repository_id)
            if repository is None or not repository.enabled:
                for event in claimed_events:
                    await asyncio.to_thread(
                        self.store.finish_event,
                        event.id,
                        status="unmatched",
                    )
                    await asyncio.to_thread(
                        self.store.finalize_terminal_target_event_context,
                        event.id,
                    )
                    summary.processed_events += 1
                continue

            errors_by_event: dict[str, list[str]] = {
                event.id: [] for event in claimed_events
            }
            # None 表示尚未收到可分类的错误；普通异常沿用可重试语义。
            retryable_by_event: dict[str, bool | None] = {
                event.id: None for event in claimed_events
            }
            error_codes_by_event: dict[str, list[str]] = {
                event.id: [] for event in claimed_events
            }
            service_interrupted_event_ids: set[str] = set()
            administrator_cancelled_event_ids: set[str] = set()
            matched_event_ids: set[str] = set()
            settled_unmatched_event_ids: set[str] = set()
            disk_wait_event_ids: set[str] = set()
            task_items: list[
                tuple[RuleInvocation, asyncio.Task[AgentResult | None]]
            ] = []
            try:
                candidates = claimed_events
                if claimed_events[0].origin == "manual" and claimed_events[0].batch_id:
                    # 分支去重可跨 PR；已完成候选也必须保留，避免分页和重试复活旧事件。
                    candidates = await asyncio.to_thread(
                        self.store.manual_events_for_batch,
                        claimed_events[0].batch_id,
                    )
                claimed_ids = {event.id for event in claimed_events}
                invocations = [
                    invocation
                    for invocation in plan_rule_invocations(self.config.rules, candidates, suppressed=claimed)
                    if invocation.events[0].id in claimed_ids
                    # 重跑只恢复门禁关联的审核，不能重复触发同事件下的其他操作。
                    and (
                        not invocation.events[0].preflight_rerun_of
                        or (
                            invocation.rule.run_preflight and repository.preflight.enabled
                            and invocation.events[0].current_snapshot.state == "opened"
                        )
                    )
                ]
                planned_matched_event_ids = {
                    event.id
                    for invocation in invocations
                    for event in invocation.events
                }
                # 后台更新会交还已有调度关系的任务。先处理过期排队项，避免重新检查旧版门禁。
                checks = self._review_checks(invocations)
                if checks:
                    skipped = await asyncio.to_thread(self.store.supersede_deferred_reviews, checks)
                    matched_event_ids.update(event_id for event_id, _ in skipped)
                    invocations = [
                        item for item in invocations if (item.events[0].id, item.rule.name) not in skipped
                    ]
                for event in claimed_events:
                    if event.id in planned_matched_event_ids:
                        continue
                    # 同批次其他事件的 Agent 或 CI 不应延迟本事件的未匹配结论。
                    manually_deduplicated = event.origin == "manual" and any(
                        rule.enabled and rule.agents and rule_matches(rule, event)
                        for rule in self.config.rules
                    )
                    await asyncio.to_thread(
                        self.store.finish_event,
                        event.id,
                        status="unmatched",
                        unmatched_reason=(
                            "manual_batch_deduplicated" if manually_deduplicated else None
                        ),
                    )
                    settled_unmatched_event_ids.add(event.id)
                    await asyncio.to_thread(
                        self.store.finalize_terminal_target_event_context,
                        event.id,
                    )
                    summary.processed_events += 1
                direct_invocations = [
                    invocation
                    for invocation in invocations
                    if not invocation.rule.run_preflight
                ]
                preflight_invocations = [
                    invocation
                    for invocation in invocations
                    if invocation.rule.run_preflight
                ]
                preflight_matched_event_ids = tuple(
                    dict.fromkeys(
                        event.id
                        for invocation in preflight_invocations
                        for event in invocation.events
                    )
                )
                # CI 代表必须实际命中门禁规则，不能把未匹配的批次首事件挂到 CI 上。
                representative = (
                    preflight_invocations[0].events[0]
                    if preflight_invocations else claimed_events[0]
                )
                direct_dispatches = [
                    (
                        event.id,
                        invocation.idempotency_key,
                        invocation.rule.name,
                        invocation.agent_name,
                    )
                    for invocation in direct_invocations
                    for event in invocation.events
                ]
                direct_event_ids = tuple(
                    dict.fromkeys(item[0] for item in direct_dispatches)
                )
                if direct_event_ids:
                    matched_event_ids.update(direct_event_ids)
                    await asyncio.to_thread(
                        self.store.record_event_dispatches,
                        direct_event_ids,
                        direct_dispatches,
                    )
                task_items.extend(
                    (invocation, asyncio.create_task(self._run_agent(invocation)))
                    for invocation in direct_invocations
                )

                ready_preflight_invocations = preflight_invocations
                # 每批清空结果，不能把上一批的成功摘要带入当前源版本。
                preflight_result = None
                if (
                    preflight_invocations
                    and repository.preflight.enabled
                    and representative.current_snapshot.state == "opened"
                ):
                    summary.preflight_runs += 1
                    try:
                        replacement = self._ci_replacement_check(preflight_invocations)
                        preflight_result = await self.preflight.ensure_passed(
                            representative, event_ids=preflight_matched_event_ids,
                            **({"replacement_check": replacement} if replacement else {}),
                        )
                    except Exception as exc:
                        summary.preflight_errors += 1
                        ready_preflight_invocations = []
                        for invocation in preflight_invocations:
                            for event in invocation.events:
                                matched_event_ids.add(event.id)
                                errors_by_event[event.id].append(str(exc))
                                retryable_by_event[event.id] = not isinstance(exc, PreflightRerunConflict)
                    else:
                        if preflight_result.status != "waiting_for_space":
                            await asyncio.to_thread(
                                self.store.link_events_to_preflight,
                                preflight_matched_event_ids,
                                preflight_result.run_id,
                                reused=preflight_result.reused,
                            )
                            await self._diagnose_preflight(representative, preflight_result, summary)
                        if preflight_result.status == "waiting_for_space":
                            ready_preflight_invocations = []
                            disk_wait_event_ids.update(preflight_matched_event_ids)
                        elif preflight_result.status in {"failure", "timed_out"}:
                            summary.preflight_failures += 1
                            ready_preflight_invocations = []
                            for invocation in preflight_invocations:
                                matched_event_ids.update(
                                    event.id for event in invocation.events
                                )
                        elif preflight_result.status == "superseded":
                            ready_preflight_invocations = []
                            for invocation in preflight_invocations:
                                matched_event_ids.update(
                                    event.id for event in invocation.events
                                )
                        elif preflight_result.status != "success":
                            summary.preflight_errors += 1
                            ready_preflight_invocations = []
                            error = (
                                preflight_result.error
                                or f"Preflight 当前状态为 {preflight_result.status}"
                            )
                            for invocation in preflight_invocations:
                                for event in invocation.events:
                                    matched_event_ids.add(event.id)
                                    errors_by_event[event.id].append(error)
                                    retryable_by_event[event.id] = True

                if ready_preflight_invocations:
                    preflight_dispatches = [
                        (
                            event.id,
                            invocation.idempotency_key,
                            invocation.rule.name,
                            invocation.agent_name,
                        )
                        for invocation in ready_preflight_invocations
                        for event in invocation.events
                    ]
                    preflight_event_ids = tuple(
                        dict.fromkeys(item[0] for item in preflight_dispatches)
                    )
                    # 只有实际通过或复用成功门禁后才复查。未配置 CI 的规则仍直接调度。
                    checks = {}
                    if preflight_result is not None and preflight_result.status == "success":
                        checks = self._review_checks(ready_preflight_invocations)
                    try:
                        skipped = await asyncio.to_thread(
                            self.store.record_event_dispatches,
                            preflight_event_ids,
                            preflight_dispatches,
                            post_ci_checks=checks,
                        )
                    except Exception as exc:
                        for invocation in ready_preflight_invocations:
                            for event in invocation.events:
                                matched_event_ids.add(event.id)
                                errors_by_event[event.id].append(str(exc))
                                retryable_by_event[event.id] = True
                    else:
                        # 跳过的规则已经执行过 CI，仍属于已处理事件，不创建虚假的 Agent 关联。
                        matched_event_ids.update(item[0] for item in preflight_dispatches)
                        task_items.extend(
                            (invocation, asyncio.create_task(self._run_agent(
                                invocation, preflight_result=preflight_result,
                            )))
                            for invocation in ready_preflight_invocations
                            if (invocation.events[0].id, invocation.rule.name) not in skipped
                        )
            except Exception as exc:
                for event in claimed_events:
                    errors_by_event[event.id].append(str(exc))
                    retryable_by_event[event.id] = True

            if task_items:
                results = await asyncio.gather(
                    *(task for _, task in task_items),
                    return_exceptions=True,
                )
                summary.agent_runs += sum(
                    isinstance(result, AgentResult) for result in results
                )
                for (invocation, _), result in zip(task_items, results, strict=True):
                    run_id = result.run_id if isinstance(result, AgentResult) else None
                    if run_id is not None:
                        cancel_source = await asyncio.to_thread(
                            self.store.agent_run_cancel_source,
                            run_id,
                        )
                    else:
                        cancel_source = await asyncio.to_thread(
                            self.store.agent_run_cancel_source_by_idempotency,
                            invocation.idempotency_key,
                        )
                    if cancel_source is None and self._shutdown_requested:
                        cancel_source = CANCEL_SOURCE_SERVICE_SHUTDOWN
                    if cancel_source == CANCEL_SOURCE_SERVICE_SHUTDOWN:
                        service_interrupted_event_ids.update(
                            event.id for event in invocation.events
                        )
                        continue
                    if cancel_source == CANCEL_SOURCE_ADMINISTRATOR:
                        administrator_cancelled_event_ids.update(
                            event.id for event in invocation.events
                        )
                        continue
                    if isinstance(result, RunDeferredForUpdate):
                        deferred_event_ids.update(event.id for event in invocation.events)
                        continue
                    if isinstance(result, BaseException):
                        error = str(result)
                        failure_retryable = bool(getattr(result, "retryable", True))
                        failure_error_code = getattr(result, "error_code", None)
                    elif isinstance(result, AgentResult) and result.status != "completed":
                        error = result.error or f"Agent 运行状态为 {result.status}"
                        failure_retryable = result.retryable
                        failure_error_code = result.error_code
                    else:
                        continue
                    for event in invocation.events:
                        errors_by_event[event.id].append(error)
                        previous_retryable = retryable_by_event[event.id]
                        retryable_by_event[event.id] = (
                            failure_retryable
                            if previous_retryable is None
                            else previous_retryable or failure_retryable
                        )
                        if failure_error_code:
                            error_codes_by_event[event.id].append(
                                str(failure_error_code)
                            )

            for event in claimed_events:
                if event.id in settled_unmatched_event_ids:
                    continue
                if event.id in disk_wait_event_ids:
                    # CI 执行器已挂起事件或登记待补交，不能再覆盖为成功或普通失败。
                    continue
                if event.id in deferred_event_ids and event.id not in administrator_cancelled_event_ids:
                    await asyncio.to_thread(
                        self.store.release_event_after_service_shutdown, event.id, updating=True,
                    )
                    continue
                if event.id in service_interrupted_event_ids:
                    await asyncio.to_thread(
                        self.store.release_event_after_service_shutdown,
                        event.id,
                    )
                    service_interrupted = True
                    continue
                if event.id in administrator_cancelled_event_ids:
                    await asyncio.to_thread(
                        self.store.finish_event,
                        event.id,
                        status="cancelled",
                        error="关联 Agent 运行已由管理员取消",
                    )
                    await asyncio.to_thread(
                        self.store.finalize_terminal_target_event_context,
                        event.id,
                    )
                    summary.processed_events += 1
                    continue
                error = "; ".join(errors_by_event[event.id]) or None
                if event.id not in matched_event_ids and error is None:
                    await asyncio.to_thread(
                        self.store.finish_event,
                        event.id,
                        status="unmatched",
                    )
                    await asyncio.to_thread(
                        self.store.finalize_terminal_target_event_context,
                        event.id,
                    )
                    summary.processed_events += 1
                    continue
                if error:
                    summary.errors.append(f"处理事件 {event.id} 失败：{error}")
                    retryable = (
                        True
                        if retryable_by_event[event.id] is None
                        else bool(retryable_by_event[event.id])
                    )
                    retry_deferred = retry_deferred or retryable
                else:
                    retryable = True
                error_code = (
                    "; ".join(dict.fromkeys(error_codes_by_event[event.id]))
                    or None
                )
                await asyncio.to_thread(
                    self.store.finish_event,
                    event.id,
                    error=error,
                    retryable=retryable,
                    error_code=error_code,
                )
                await asyncio.to_thread(
                    self.store.finalize_terminal_target_event_context,
                    event.id,
                )
                summary.processed_events += 1
            if service_interrupted:
                return "service_shutdown"
            if retry_deferred:
                return "retry"
        return None

    async def _check_disk_waits(self) -> None:
        """恢复到期的资源等待；旧版明确的空间错误仅按当前快照迁移一次。"""

        if time.monotonic() < self._next_disk_check:
            return
        self._next_disk_check = time.monotonic() + 1
        # 同一实例恢复可写后接管已退出的 CI，无须等到下次服务启动。
        await asyncio.to_thread(self.store.recover_deferred_preflights)
        repositories = self.config.repository_map()
        if not self._disk_errors_migrated:
            candidates = await asyncio.to_thread(self.store.legacy_disk_error_candidates)
            for run in candidates:
                if self.activity.changed_since(run["repository_id"], self._generation):
                    continue
                with self.activity.using([run["repository_id"]], "恢复磁盘等待任务"):
                    repository = repositories.get(run["repository_id"])
                    snapshot = await asyncio.to_thread(
                        self.store.load_snapshot, f"{run['repository_id']}:{run['number']}",
                    )
                    if (repository and repository.enabled and repository.preflight.enabled
                        and snapshot and snapshot.state == "opened" and snapshot.head_sha == run["head_sha"]
                        and is_disk_full_error(run["error"] or "")):
                        wait = await asyncio.to_thread(probe_disk_space, preflight_disk_paths(self.config, repository))
                        await asyncio.to_thread(self.store.park_preflight_for_disk, run["run_id"], wait.model_dump())
            self._disk_errors_migrated = True

        for run in await asyncio.to_thread(self.store.due_disk_waits):
            if self.activity.changed_since(run["repository_id"], self._generation):
                continue
            with self.activity.using([run["repository_id"]], "恢复磁盘等待任务"):
                repository = repositories.get(run["repository_id"])
                snapshot = await asyncio.to_thread(
                    self.store.load_snapshot, f"{run['repository_id']}:{run['number']}",
                )
                obsolete = (repository is None or not repository.enabled or not repository.preflight.enabled
                            or (snapshot is not None and
                                (snapshot.state != "opened" or snapshot.head_sha != run["head_sha"])))
                if obsolete:
                    await asyncio.to_thread(self.store.release_disk_wait, run["run_id"], obsolete=True)
                    continue
                # 缺少快照时继续等待；不能凭磁盘恢复重放无法确认的历史任务。
                paths = preflight_disk_paths(self.config, repository)
                paths.extend(volume["path"] for volume in run["disk_wait"]["volumes"])
                wait = await asyncio.to_thread(probe_disk_space, paths)
                if snapshot is not None and wait.recovered:
                    await asyncio.to_thread(self.store.release_disk_wait, run["run_id"])
                else:
                    await asyncio.to_thread(self.store.update_disk_wait, run["run_id"], wait.model_dump())

    async def process_events(self, summary: CycleSummary) -> None:
        """并发处理不同 PR / MR，并在活动期间持续补充新事件。"""

        def deduplicates(config: AppConfig) -> bool:
            """热加载时同步刷新扫描去重开关。"""

            return any(rule.enabled and (
                rule.deduplicate_per_scan or rule.deduplicate_source_branch_per_scan
                or rule.deduplicate_target_branch_per_scan
            ) for rule in config.rules)

        deduplicate = deduplicates(self.config)
        planned_tip: InboxTip | None = None
        active: dict[tuple[str, int], asyncio.Task[str | None]] = {}
        max_attempts = self.config.runtime.event_retry_count + 1
        stop_scheduling = False
        retry_after: dict[tuple[str, int], float] = {}
        loop = asyncio.get_running_loop()

        async def process(worker: Orchestrator, resource: tuple[str, int], tip: InboxTip | None,
                          barriers: dict[tuple[str, str], asyncio.Event]) -> str | None:
            """任务创建和协程真正启动之间也可能发生迁移，领取前再核对一次。"""

            if worker.activity.changed_since(resource[0], worker._generation):
                return None
            with worker.activity.using([resource[0]], f"处理 #{resource[1]} 的事件、CI 或审核"):
                return await worker._process_resource_events(summary, resource, tip, barriers)

        worker = self
        planned_blocked: set[str] = set()
        while not self._shutdown_requested:
            # 已经领取的批次保留原配置，新事件必须用与 CI 复用判断相同的最新配置。
            current = self._current_orchestrator()
            if worker.config is not current.config or worker._generation != self.activity.generation:
                # 只清理换过身份的仓库的退避时间，其他仓库不能提前重试。
                for resource in tuple(retry_after):
                    if self.activity.changed_since(resource[0], worker._generation):
                        retry_after.pop(resource, None)
                worker = current
                max_attempts = worker.config.runtime.event_retry_count + 1
                deduplicate = deduplicates(worker.config)
                planned_tip = None
            # 等待在途批次正常结束，不能调用会取消整棵任务树的 request_shutdown。
            if self.update_pending():
                stop_scheduling = True
            await worker._check_disk_waits()
            resources = []
            if not stop_scheduling:
                if deduplicate:
                    # 候选读取、结果提交和领取都复核同一个队列版本。
                    tip = await asyncio.to_thread(self.store.inbox_tip)
                    if tip != planned_tip or planned_blocked != self.activity.blocked:
                        planned_blocked = self.activity.blocked.copy()
                        if not await worker._settle_scan_deduplicated_events(summary, tip):
                            # 同一队尾的候选也可能已被其他任务领取，不能沿用上轮规划缓存。
                            planned_tip = None
                            continue
                        planned_tip = tip
                # 分组期间扫描协程可能已撤销屏障，领取前取最新状态，避免错过刚放行的胜者。
                scanning = self._scan_barriers.copy()
                resources = await asyncio.to_thread(
                    self.store.pending_event_resources,
                    max_attempts,
                    scanning=tuple(scanning), excluded_repositories=tuple(self.activity.blocked | self._startup_scans),
                )
            resource_set = set(resources)
            for resource in tuple(retry_after):
                if resource not in resource_set and resource not in active:
                    retry_after.pop(resource, None)
            now = loop.time()
            for resource in resources:
                if self.update_pending():
                    stop_scheduling = True
                    break
                if self.activity.changed_since(resource[0], worker._generation):
                    continue
                if resource in active or now < retry_after.get(resource, 0):
                    with self.activity.using([resource[0]], "更新待处理事件"):
                        waiting_events = await asyncio.to_thread(
                            self.store.pending_events_for_resource, *resource, max_attempts=max_attempts,
                        )
                        waiting_events = await worker._settle_unmatched_waiting_events(summary, waiting_events)
                        await asyncio.to_thread(
                            self.store.set_event_queue_reason,
                            (event.id for event in waiting_events),
                            "change_request_order" if resource in active else "event_retry_backoff",
                        )
                    continue
                retry_after.pop(resource, None)
                active[resource] = asyncio.create_task(
                    process(worker, resource, planned_tip, scanning),
                    name=f"event-dispatch-{resource[0]}-{resource[1]}",
                )

            if not active:
                if stop_scheduling:
                    return
                if retry_after:
                    nearest_retry = min(retry_after.values())
                    await asyncio.sleep(
                        min(0.25, max(0.0, nearest_retry - loop.time()))
                    )
                    continue
                return
            done, _ = await asyncio.wait(
                tuple(active.values()),
                timeout=0.25,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for resource, task in tuple(active.items()):
                if task not in done:
                    continue
                active.pop(resource, None)
                try:
                    outcome = await task
                    if outcome == "service_shutdown":
                        stop_scheduling = True
                    elif outcome == "retry" and not self.activity.changed_since(resource[0], worker._generation):
                        with self.activity.using([resource[0]], "更新重试队列"):
                            retryable = await asyncio.to_thread(
                                self.store.has_retryable_failed_events_for_resource,
                                resource[0],
                                resource[1],
                                max_attempts=max_attempts,
                            )
                            if retryable:
                                retry_after[resource] = (
                                    loop.time() + EVENT_RETRY_BACKOFF_SECONDS
                                )
                                waiting_events = await asyncio.to_thread(
                                    self.store.pending_events_for_resource,
                                    resource[0],
                                    resource[1],
                                    max_attempts=max_attempts,
                                )
                                await asyncio.to_thread(
                                    self.store.set_event_queue_reason,
                                    (event.id for event in waiting_events),
                                    "event_retry_backoff",
                                )
                            else:
                                retry_after.pop(resource, None)
                except Exception as exc:
                    retry_after[resource] = (
                        loop.time() + EVENT_RETRY_BACKOFF_SECONDS
                    )
                    summary.errors.append(
                        f"处理 {resource[0]} #{resource[1]} 的事件队列失败：{exc}"
                    )
            if stop_scheduling and not active:
                return

        if active:
            await asyncio.gather(*active.values(), return_exceptions=True)

    async def run_once(self, *, dry_run: bool = False) -> CycleSummary:
        """执行一次完整扫描；dry-run 时保留事件但不启动 Agent。"""

        summary = CycleSummary()
        await self.scan(summary)
        if not dry_run:
            await self.process_events(summary)
            # CLI 单次运行没有常驻上传循环，门禁完成后再消费附件队列。
            from .preflight_log_worker import PreflightLogWorker

            await PreflightLogWorker(lambda: self.config, self.store).drain()
        return summary

    async def serve(self, stop_event: asyncio.Event) -> None:
        """持续运行扫描周期，收到停止信号后退出。"""

        while not stop_event.is_set():
            summary = await self.run_once()
            print(json.dumps(summary.to_dict(), ensure_ascii=False), flush=True)
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self.config.scanner.interval_seconds,
                )
            except TimeoutError:
                continue
