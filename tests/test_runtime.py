"""后台运行循环的手动事件调度测试。"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from teamwork_review_agents.orchestrator import CycleSummary
from teamwork_review_agents.runtime import BackgroundRuntime
from teamwork_review_agents.state import StateStore


async def test_dispatch_prunes_events_with_independent_runtime_retention(
    monkeypatch,
    configured_app_factory,
) -> None:
    """调度结束后分别读取日志、普通事件和未触发事件的保留期与全局上限。"""

    config = configured_app_factory()
    config.web.log_retention_days = 7
    config.web.event_retention_days = 55
    config.web.unmatched_event_retention_days = 18
    config.web.event_retention_limit = 4321
    config.web.standalone_ci_retention_days = 35
    config.web.standalone_agent_retention_days = 42
    config.web.standalone_ci_retention_limit = 53
    config.web.standalone_agent_retention_limit = 62
    config.runtime.event_retry_count = 4

    class FakeManager:
        """提供单轮调度测试所需的最小管理接口。"""

        def __init__(self) -> None:
            self.config = config
            self.store = StateStore(config.database.path)
            self.store.initialize()
            self.last_error = None

        def reload_if_changed(self) -> None:
            return None

    class FakeOrchestrator:
        """完成空调度以触发统一保留期清理。"""

        async def process_events(self, _summary: CycleSummary) -> None:
            return None

    runtime = BackgroundRuntime(FakeManager())
    runtime._orchestrator = FakeOrchestrator()
    calls: dict[str, float | int] = {}

    monkeypatch.setattr(
        runtime.store,
        "prune_run_logs",
        lambda older_than: calls.update(log_cutoff=older_than),
    )

    monkeypatch.setattr(runtime.store, "prune_events", lambda **kwargs: calls.update(kwargs))
    history = Mock(return_value=(0, 0))
    monkeypatch.setattr(runtime.store, "prune_run_history", history)

    started_at = time.time()
    await runtime._run_dispatch_cycle()
    finished_at = time.time()

    for key, days in [("log_cutoff", 7), ("older_than", 55), ("unmatched_older_than", 18)]:
        assert started_at - days * 86400 <= calls[key] <= finished_at - days * 86400
    assert calls["max_events"] == 4321
    assert calls["max_attempts"] == config.runtime.event_retry_count + 1
    options = history.call_args.kwargs
    assert options["ci_limit"] == 53 and options["agent_limit"] == 62
    for key, days in [("ci_cutoff", 35), ("agent_cutoff", 42)]:
        assert started_at - days * 86400 <= options[key] <= finished_at - days * 86400
    # 同一小时不重复扫描全库日志。期限变更后下一轮立即生效。
    calls.clear()
    await runtime._run_dispatch_cycle()
    assert "log_cutoff" not in calls
    config.web.log_retention_days = 1
    await runtime._run_dispatch_cycle()
    assert "log_cutoff" in calls and history.call_count == 3


async def test_busy_dispatch_checks_expiry_between_scans(monkeypatch, configured_app_factory, caplog):
    """持续有任务时也能回收历史，正在清理时不重入，偶发失败后继续扫描。"""

    config = configured_app_factory()
    store = StateStore(config.database.path)
    store.initialize()
    runtime = BackgroundRuntime(SimpleNamespace(config=config, store=store, last_error=None))
    scan = AsyncMock()
    monkeypatch.setattr(runtime._orchestrator, "scan", scan)
    cleanup = Mock(side_effect=[RuntimeError("模拟临时故障"), 1])
    monkeypatch.setattr(store, "prune_events", cleanup)
    # 空闲时仅由常规调度收尾清理，调度已在清理时扫描无需排队。
    await runtime._run_scan_cycle()
    runtime.dispatching_events = True
    async with runtime._event_cleanup_lock:
        await asyncio.wait_for(runtime._run_scan_cycle(), timeout=1)
    cleanup.assert_not_called()
    await runtime._run_scan_cycle()
    assert "模拟临时故障" in caplog.text
    assert runtime.last_error is None
    await runtime._run_scan_cycle()
    assert cleanup.call_count == 2
    assert scan.await_count == 4


async def test_manual_dispatch_runs_while_paused_without_scanning(
    configured_app_factory,
) -> None:
    """暂停扫描时，手动事件仍应只触发调度而不访问 Provider。"""

    config = configured_app_factory()

    class FakeManager:
        """提供运行循环所需的最小配置管理接口。"""

        def __init__(self) -> None:
            self.config = config
            self.store = StateStore(config.database.path)
            self.store.initialize()
            self.last_error = None

        def reload_if_changed(self) -> None:
            return None

    dispatch_finished = asyncio.Event()
    full_scan_calls = 0

    class FakeOrchestrator:
        """记录运行循环选择了完整扫描还是仅事件调度。"""

        async def request_shutdown(self) -> list[str]:
            return []

        async def process_events(self, summary: CycleSummary) -> None:
            summary.processed_events = 1
            dispatch_finished.set()

        async def run_once(self) -> CycleSummary:
            nonlocal full_scan_calls
            full_scan_calls += 1
            return CycleSummary()

    runtime = BackgroundRuntime(FakeManager())
    runtime._orchestrator = FakeOrchestrator()
    runtime.pause()
    await runtime.start()
    try:
        runtime.dispatch_events_now()
        await asyncio.wait_for(dispatch_finished.wait(), timeout=1)
    finally:
        await runtime.stop()

    assert full_scan_calls == 0
    assert runtime.last_dispatch_summary is not None
    assert runtime.last_dispatch_summary["processed_events"] == 1


async def test_agent_dispatch_does_not_block_the_next_scheduled_scan(
    configured_app_factory,
) -> None:
    """长时间 Agent 调度期间，下一次定时扫描仍应按期执行。"""

    config = configured_app_factory()
    config.scanner.interval_seconds = 1

    class FakeManager:
        """提供双循环测试所需的最小配置管理接口。"""

        def __init__(self) -> None:
            self.config = config
            self.store = StateStore(config.database.path)
            self.store.initialize()
            self.last_error = None

        def reload_if_changed(self) -> None:
            return None

    first_scan_finished = asyncio.Event()
    second_scan_finished = asyncio.Event()
    third_scan_finished = asyncio.Event()
    dispatch_started = asyncio.Event()
    shutdown_requested = asyncio.Event()
    release_dispatch = asyncio.Event()
    scan_calls = 0

    class FakeOrchestrator:
        """用阻塞调度模拟运行一小时的 Agent。"""

        async def request_shutdown(self) -> list[str]:
            shutdown_requested.set()
            release_dispatch.set()
            return []

        async def scan(self, summary: CycleSummary) -> None:
            nonlocal scan_calls
            scan_calls += 1
            summary.snapshots = scan_calls
            if scan_calls == 1:
                first_scan_finished.set()
            if scan_calls == 2:
                second_scan_finished.set()
            if scan_calls == 3:
                third_scan_finished.set()

        async def process_events(self, summary: CycleSummary) -> None:
            dispatch_started.set()
            await release_dispatch.wait()
            summary.agent_runs = 1

    runtime = BackgroundRuntime(FakeManager())
    runtime._orchestrator = FakeOrchestrator()
    await runtime.start()
    try:
        await asyncio.wait_for(first_scan_finished.wait(), timeout=1)
        await asyncio.wait_for(dispatch_started.wait(), timeout=1)
        assert runtime.dispatching_events

        await asyncio.wait_for(second_scan_finished.wait(), timeout=2)

        assert scan_calls == 2
        assert runtime.dispatching_events
        assert not runtime.running_cycle

        runtime.scan_now()
        await asyncio.wait_for(third_scan_finished.wait(), timeout=0.5)
        assert scan_calls == 3
        assert runtime.dispatching_events
    finally:
        await runtime.stop()

    assert shutdown_requested.is_set()
    assert runtime.last_dispatch_summary is not None
    assert runtime.last_dispatch_summary["agent_runs"] == 1
