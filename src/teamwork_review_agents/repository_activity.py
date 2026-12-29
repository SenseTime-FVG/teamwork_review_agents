"""在同一事件循环内协调仓库维护与任务领取，不跨网络等待持有全局互斥锁。"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager


class RepositoryActivity:
    """多个编排器共享计数，涵盖异步任务从领取前到写回结束的空隙。"""

    def __init__(self) -> None:
        self.blocked: set[str] = set()
        self.active: Counter[tuple[str, str]] = Counter()
        self.scheduled: dict[asyncio.Task, set[str]] = {}
        # 已在等待扫描名额的旧任务，用版本号判断目录或远端是否已切换。
        self.generation = 0
        self.changed: dict[str, int] = {}

    def conflict(self, repository_id: str) -> str | None:
        """返回该仓库正在执行的工作，忽略其他仓库。"""

        if any(repository_id in scope and not task.done() for task, scope in self.scheduled.items()):
            return "执行定时任务"
        return next((reason for repo, reason in self.active if repo == repository_id), None)

    def track_schedule(self, task: asyncio.Task, repositories: Iterable[str]) -> None:
        """创建时同步登记，覆盖等待运行环境、预约周期以及创建运行记录之前的窗口。"""

        self.scheduled[task] = set(repositories)
        task.add_done_callback(lambda done: self.scheduled.pop(done, None))

    @contextmanager
    def using(self, repositories: Iterable[str], reason: str) -> Iterator[None]:
        """登记并发的同类工作，只有最后一个任务收尾后才释放。"""

        keys = {(repo, reason) for repo in repositories}
        if any(repo in self.blocked for repo, _ in keys):
            raise ValueError("仓库正在迁移，暂不能启动任务")
        self.active.update(keys)
        try:
            yield
        finally:
            for key in keys:
                self.active[key] -= 1
                if not self.active[key]:
                    del self.active[key]

    def changed_since(self, repository_id: str, generation: int) -> bool:
        """处于维护期或刚换过身份的仓库都不能继续使用旧配置。"""

        return repository_id in self.blocked or self.changed.get(repository_id, 0) > generation
