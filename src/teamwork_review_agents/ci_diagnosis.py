"""自动 CI 失败后的独立诊断，不改变 CI 门禁结论。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from .agent_capacity import AgentCapacity
from .ci_diagnosis_tools import failure_excerpt
from .config import AppConfig
from .environment import SecretRedactor, resolve_environment, resolve_provider_token
from .executor import AgentExecutor
from .models import ChangeEvent, PreflightResult, stable_hash
from .preflight import PreflightExecutor
from .state import RunReservation, StateStore

LOGGER = logging.getLogger(__name__)


async def _retry_diagnosis_comment(store: StateStore, run_id: str) -> None:
    """终态评论同步失败后复用双平台日志队列，已上传的日志无需重传。"""

    try:
        await asyncio.to_thread(store.enqueue_preflight_log_delivery, run_id, refresh=True)
    except Exception as exc:
        await asyncio.to_thread(
            store.set_preflight_diagnosis_comment_error, run_id,
            f"日志合并任务入队失败：{type(exc).__name__}", attempt=1,
        )


async def diagnose_ci_failure(
    config: AppConfig, store: StateStore, executor: AgentExecutor,
    event: ChangeEvent, result: PreflightResult,
) -> bool:
    """每条 CI 最多自动诊断一次，缺失 Agent 作为可见的跳过记录保存。"""

    repository = config.repository_map()[event.repository_id]
    settings = repository.preflight
    if not settings.failure_diagnosis_enabled or result.history_expired:
        return False
    run = await asyncio.to_thread(store.get_preflight_run, result.run_id)
    if run is None or run["trigger_source"] != "event":
        return False
    if run["status"] not in {"failure", "timed_out", "error"}:
        return False
    if run["status"] == "error" and run["attempts"] < config.runtime.event_retry_count + 1:
        return False
    agent_name = settings.failure_diagnosis_agent
    missing = agent_name not in config.agents
    reason = f"指定的诊断 Agent 不存在或已删除：{agent_name or '未指定'}；已跳过失败诊断" if missing else None
    claimed = await asyncio.to_thread(store.begin_preflight_diagnosis, result.run_id, agent_name, skip_reason=reason)
    if not claimed or missing:
        return False

    # 复用 CI 时仍按原始记录绑定源码，不受后续 MR 分支移动影响。
    original = await asyncio.to_thread(store.load_event_context, run["event_id"]) if run["event_id"] else None
    await _run_diagnosis(config, store, executor, original or event, run, attempt=1)
    return True


async def _run_diagnosis(
    config: AppConfig, store: StateStore, executor: AgentExecutor,
    selected_event: ChangeEvent, run: dict[str, Any], *, attempt: int,
) -> None:
    """只读取原 CI 证据；首次诊断和人工重试使用相同的只读执行通道。"""

    run_id = run["run_id"]
    repository = config.repository_map()[run["repository_id"]]
    settings = repository.preflight
    agent_name = settings.failure_diagnosis_agent
    # 首次诊断沿用原幂等键，手动重试每轮单独留存 Agent 审计记录。
    key = stable_hash("ci-diagnosis", run_id) if attempt == 1 else stable_hash("ci-diagnosis", run_id, attempt)
    selected_event = selected_event.model_copy(update={
        "current": selected_event.current_snapshot.model_copy(update={"head_sha": run["head_sha"]}),
    })
    environment = resolve_environment(
        config, repository, config.agents[agent_name], selected_event, run_id, agent_name=agent_name,
    )
    token = resolve_provider_token(config, config.providers[repository.provider], repository)
    redactor = SecretRedactor((*environment.secret_values, token))
    context: dict[str, Any] = {
        "preflight_run_id": run_id, "repository": repository.id,
        "number": run["number"], "url": selected_event.current_snapshot.web_url,
        "head_sha": run["head_sha"], "status": run["status"],
        "failed_step": run["failed_step"], "exit_code": run["exit_code"], "error": run["error"],
        "steps": run["steps"],
        "started_at": datetime.fromtimestamp(run["started_at"]).astimezone().isoformat(),
        "finished_at": datetime.fromtimestamp(run["finished_at"]).astimezone().isoformat() if run["finished_at"] else None,
    }
    agent_run_id: str | None = None

    async def sync_comment(*, terminal: bool) -> None:
        """复用补链时的评论锁和正文重建，进度写回失败不能中断模型执行。"""

        if not settings.publish_failure_comment or run["number"] is None:
            return
        try:
            await PreflightExecutor(config, store)._sync_failure_comment(
                repository, PreflightResult.model_validate(run),
                replace_existing=False, update_existing=True, ci_attempt=run["attempts"],
            )
        except Exception as exc:
            # 进度提示是短暂状态，终态会主动覆盖它，无需另行排队重发进度。
            if terminal:
                await asyncio.to_thread(
                    store.set_preflight_diagnosis_comment_error, run_id,
                    redactor.text(str(exc) or type(exc).__name__), attempt=attempt,
                )
                if attempt == 1:
                    await _retry_diagnosis_comment(store, run_id)

    async def reserved(reservation: RunReservation) -> None:
        """登记后即可查看和取消排队运行，暂不显示诊断进度。"""

        nonlocal agent_run_id
        agent_run_id = reservation.run_id
        await asyncio.to_thread(store.link_preflight_diagnosis_run, run_id, reservation.run_id, attempt=attempt)

    async def running(reservation: RunReservation) -> None:
        """仅在本轮关联的 Agent 进入执行阶段时同步进度。"""

        changed = await asyncio.to_thread(
            store.mark_preflight_diagnosis_running, run_id, reservation.run_id, attempt=attempt,
        )
        if changed:
            await sync_comment(terminal=False)

    try:
        # 日志扫描在线程中进行，旧记录缺少可识别错误时仍沿用原有诊断路径。
        excerpt = await asyncio.to_thread(failure_excerpt, store, run_id, redactor)
        if excerpt:
            context["failure_excerpt"] = excerpt
        # 只有首尾窗口之间的省略区间有结束行，单行截短提示不触发全文检索。
        gap = next(((item["line"], item["end_line"]) for item in excerpt if "end_line" in item), None)
        answer = await executor.execute(
            agent_name=agent_name, event=selected_event,
            idempotency_key=key,
            rule_name="CI 失败诊断", task="根据本次 CI 日志与固定提交源码生成 Markdown 失败报告",
            extra_context=redactor.data(context), preflight_run_id=run_id, ci_log_gap=gap,
            run_started_callback=reserved, run_execution_callback=running,
        )
        if answer is None or not answer.final_message.strip():
            raise RuntimeError("诊断 Agent 未返回有效报告")
        report = redactor.text(answer.final_message.strip())
        await asyncio.to_thread(store.finish_preflight_diagnosis, run_id, attempt=attempt, status="completed", report=report)
    except asyncio.CancelledError:
        await asyncio.to_thread(store.finish_preflight_diagnosis, run_id, attempt=attempt, status="cancelled", error="CI 诊断已中断")
        raise
    except Exception as exc:
        agent_run = await asyncio.to_thread(store.get_run, agent_run_id) if agent_run_id else None
        status = agent_run.get("status") if agent_run else "failed"
        await asyncio.to_thread(
            store.finish_preflight_diagnosis, run_id, attempt=attempt,
            status=status if status in {"cancelled", "timed_out"} else "failed",
            error=redactor.text(str(exc)),
        )
    finally:
        # 取消也要撤掉诊断中提示；保留原有的取消传播和 CI 终态。
        await sync_comment(terminal=True)


class DiagnosisRetryManager:
    """管理显式发起的诊断，不重新入队原事件或启动 Preflight。"""

    def __init__(self, capacity: AgentCapacity | None = None) -> None:
        self.capacity = capacity
        self._tasks: dict[asyncio.Task[None], tuple[str, AgentExecutor]] = {}

    def has_active_operations(self, repository_id: str | None = None) -> bool:
        """后台更新和仓库迁移须等待诊断及评论收尾。"""

        return any(repository_id is None or repo == repository_id for repo, _ in self._tasks.values())

    async def close(self) -> None:
        """停止新的模型请求，等待已有诊断写入终态。"""

        for _, executor in self._tasks.values():
            executor.begin_shutdown()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def start(self, config: AppConfig, store: StateStore, run_id: str, expected_attempt: int) -> int:
        """先校验当前配置和历史事件，再原子领取下一轮诊断。"""

        run = await asyncio.to_thread(store.get_preflight_run, run_id)
        if run is None:
            raise LookupError("本地 CI 运行记录不存在")
        repository = config.repository_map().get(run["repository_id"])
        if not repository or not repository.enabled or not repository.preflight.enabled:
            raise ValueError("仓库或本地 CI 未启用，无法重新诊断")
        settings = repository.preflight
        if not settings.failure_diagnosis_enabled:
            raise ValueError("仓库已关闭 CI 失败诊断")
        if settings.failure_diagnosis_agent not in config.agents:
            raise ValueError("当前指定的诊断 Agent 不存在，请先更新仓库配置")
        event = await asyncio.to_thread(store.load_event_context, run["event_id"]) if run["event_id"] else None
        if not event or event.repository_id != repository.id or event.number != run["number"]:
            raise ValueError("缺少匹配的原始 CI 事件，无法重新诊断")
        # 手动重试与普通审核使用同一组动态名额。
        executor = AgentExecutor(config, store, capacity=self.capacity)
        attempt = await asyncio.to_thread(
            store.retry_preflight_diagnosis, run_id, settings.failure_diagnosis_agent,
            expected_attempt=expected_attempt, ci_attempt=run["attempts"],
        )

        async def execute() -> None:
            """环境配置等启动阶段也可能失败，不能让诊断一直停在排队状态。"""

            try:
                await _run_diagnosis(config, store, executor, event, run, attempt=attempt)
            except Exception:
                LOGGER.exception("重新诊断调度异常，CI 运行 %s，第 %s 次", run_id, attempt)
                await asyncio.to_thread(
                    store.finish_preflight_diagnosis, run_id, attempt=attempt,
                    status="failed", error="CI 诊断调度异常，请查看后台错误日志",
                )

        task = asyncio.create_task(execute(), name=f"ci-diagnosis:{run_id}:{attempt}")
        self._tasks[task] = (repository.id, executor)
        task.add_done_callback(self._tasks.pop)
        return attempt
