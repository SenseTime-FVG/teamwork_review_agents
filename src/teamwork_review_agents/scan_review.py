"""跨轮审核的协作退出。只读扫描收件箱，工具写入期间不打断操作。"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

from .run_control import RunControl, RunStop
from .state import RunReservation, ScanReplacement, StateStore


SUPERSEDED = RunStop("cancelled", "cross_scan_deduplicated", "已有更新的匹配事件，本轮审核已停止")


class ReviewWatch:
    """每个自动根运行独立监视，模型请求、Git 和工作区准备共用替代事件。"""

    def __init__(self, store: StateStore, key: tuple[str, str], select: ScanReplacement) -> None:
        self.store = store
        self.key = key
        self.select = select
        self.replacement_id: str | None = None
        self._lock = asyncio.Lock()

    async def refresh(self) -> bool:
        """只用已成功扫描的后续胜者，发现后不再因新事件被领取而恢复旧任务。"""

        async with self._lock:
            if not self.replacement_id:
                try:
                    winners = await asyncio.to_thread(self.store.scan_replacements, {self.key: self.select})
                except (OSError, sqlite3.Error):
                    logging.getLogger(__name__).warning("跨轮审核复查暂不可用", exc_info=True)
                    return False
                if self.key in winners:
                    self.replacement_id = winners[self.key].id
        return self.replaced()

    async def poll(self) -> None:
        """后台只检测替代，不直接取消协程。查询暂时不可用时不误停正常任务。"""

        while not await self.refresh():
            await asyncio.sleep(0.5)

    def replaced(self) -> bool:
        """同步 Git 和依赖安装取消回调只读内存，不在这些回调里反复获取数据库锁。"""

        return self.replacement_id is not None


_active: ContextVar[ReviewWatch | None] = ContextVar("active_review_watch", default=None)


@asynccontextmanager
async def watch_review(
    store: StateStore, run: RunReservation, event_id: str | None, rule: str | None, select: ScanReplacement | None,
) -> AsyncIterator[ReviewWatch | None]:
    """只有首次自动审核获得监视器。内嵌子调用沿用父级的安全退出信号。"""

    if run.parent_run_id:
        yield _active.get()
        return
    watch = ReviewWatch(store, (event_id, rule), select) if select and event_id and rule and run.attempts == 1 else None
    token = _active.set(watch)
    poll = asyncio.create_task(watch.poll()) if watch else None
    try:
        yield watch
    finally:
        _active.reset(token)
        if poll:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)


def review_replaced() -> bool:
    """内嵌任务等待名额和 CLI 读取事件时只查询当前审核的内存信号。"""

    watch = _active.get()
    return bool(watch and watch.replaced())


async def check_latest(control: RunControl | None) -> None:
    """模型和工具的安全边界主动复查，不依赖下一次看门狗轮询。"""

    watch = _active.get()
    if watch and control and await watch.refresh():
        if control.effective_stop() is None:
            control.stop = SUPERSEDED
        control.raise_if_stopped()


def should_stop_review(control: RunControl) -> bool:
    """轮询只在无在途写操作时生效。父级等待子调用期间，由子级先自行收尾。"""

    return review_replaced() and not control.waiting_children and not control.executing_tool
