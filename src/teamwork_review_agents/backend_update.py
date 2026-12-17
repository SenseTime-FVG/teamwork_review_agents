"""常驻服务的 Python 源码检测、独立预检与空闲交接。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Callable

from .process_control import hidden_process_options

if TYPE_CHECKING:
    from .runtime import BackgroundRuntime


LOGGER = logging.getLogger("uvicorn.error")
PACKAGE = Path(__file__).resolve().parent
POLL_SECONDS = 5
GIT_TIMEOUT = 5
CHECK_TIMEOUT = 60


def _raise_walk_error(error: OSError) -> None:
    """读取不完整时不能把目录误判成已删除。"""

    raise error


def python_files(root: Path) -> list[Path]:
    """限定到服务包内的 Python 源文件，忽略构建产物与缓存。"""

    files = []
    for folder, dirs, names in os.walk(root, onerror=_raise_walk_error):
        dirs[:] = [d for d in dirs if d not in {"__pycache__", "web"} and not d.startswith(".")]
        files.extend(Path(folder) / name for name in names if name.endswith(".py") and not name.startswith("."))
    return sorted(files)


class GitUnavailable(OSError):
    """无法可靠读取安装目录的 Git 状态时保留当前服务。"""


def _git(root: Path, *args: str) -> bytes:
    """只读本地安装仓库，避免继承其他工作区的 Git 定位参数和写入索引。"""

    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
        env.pop(name, None)
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=root, env=env, timeout=GIT_TIMEOUT,
            check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            **hidden_process_options(),
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitUnavailable("无法读取服务包的 Git 状态") from exc


def source_version(root: Path) -> str:
    """按 HEAD 中的 Python 路径和内容标识版本，忽略提交说明和文件权限变化。"""

    digest = hashlib.sha256()
    found = False
    for entry in _git(root, "ls-tree", "-r", "-z", "HEAD", "--", ".").split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        if not path.endswith(b".py") or any(
            part.startswith(b".") or part in {b"web", b"__pycache__"} for part in path.split(b"/")
        ):
            continue
        found = True
        digest.update(path + b"\0" + metadata.split()[-1] + b"\0")
    if not found:
        # 安装包可能恰好位于另一个 Git 仓库的虚拟环境中。
        raise GitUnavailable("服务包没有受 Git 管理的 Python 源码")
    return digest.hexdigest()


def source_is_clean(root: Path) -> bool:
    """同时检查暂存区、工作区和新增模块，含被忽略但仍可能参与导入的 Python 文件。"""

    return not _git(
        root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
        "--ignored=traditional", "--", "*.py", ":(exclude,glob)**/web/**",
        ":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/.*/**", ":(exclude,glob)**/.*.py",
    )


def fresh_python() -> list[str]:
    """更新预检与重启均避开按秒判断有效期的旧字节码，不改宿主缓存。"""

    return [sys.executable, "-B", "-X", f"pycache_prefix={PACKAGE / '__pycache__' / 'update-check'}"]


def verify_candidate() -> int:
    """仅在独立解释器执行，不启动调度、不创建数据库、不记录配置内容。"""

    root, config_path, host, port, database = sys.argv[1:]
    if PACKAGE != Path(root) or not (PACKAGE / "__main__.py").is_file():
        return 1
    # 入口导入会直接启动 CLI，只检查其语法。其余模块也覆盖延迟导入依赖。
    for path in python_files(PACKAGE):
        compile(path.read_bytes(), str(path), "exec")
        if path.stem not in {"__main__", "__init__"}:
            parts = path.relative_to(PACKAGE).with_suffix("").parts
            importlib.import_module(".".join(("teamwork_review_agents", *parts)))
    from .cli import build_parser, main
    from .config import load_config, validate_runtime_files

    # 新版必须仍能接受交接命令，避免入口被删除或启动参数不兼容。
    if not callable(main):
        return 1
    build_parser().parse_args(["run", "-c", config_path, "--host", host, "--port", port, "--after-update"])
    config = load_config(Path(config_path))
    if str(config.database.path) != database or not config.web.backend_auto_update:
        return 2
    if host not in {"127.0.0.1", "localhost", "::1"} and not config.web.admin_token_env:
        return 2
    return 0 if 1 <= int(port) <= 65535 and not validate_runtime_files(config) else 2


async def check_candidate(config: Path, host: str, port: int, database: Path) -> str | None:
    """限时运行预检，丢弃可能包含配置原文的异常输出。"""

    process = await asyncio.create_subprocess_exec(
        *fresh_python(), "-c",
        "from teamwork_review_agents.backend_update import verify_candidate; raise SystemExit(verify_candidate())",
        str(PACKAGE), str(config), host, str(port), str(database),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **hidden_process_options(),
    )
    try:
        code = await asyncio.wait_for(process.wait(), timeout=CHECK_TIMEOUT)
    except TimeoutError:
        return "新版检查超时"
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if code == 2:
        return "新版配置或运行文件检查失败"
    return "新版语法、导入或启动配置检查失败" if code else None


class BackendUpdater:
    """单一监听协程串行处理检测与重启，等待期间的连续提交合并到最新版。"""

    def __init__(
        self, runtime: BackgroundRuntime, pending_operations: Callable[[int], int],
        host: str, port: int, baseline: str,
    ) -> None:
        self.runtime = runtime
        self.pending_operations = pending_operations
        self.host = host
        self.port = port
        self.baseline = baseline
        self.validated: tuple[str, int] | None = None
        self.failed: tuple[str, int] | None = None
        self.retry_at = 0.0

    def reset(self, state: str, error: str | None = None) -> None:
        """关闭、撤回或检查失败都不应让旧服务停止领取任务。"""

        self.runtime.set_draining(False)
        self.validated = None
        if state != "failed":
            self.failed = None
        self.runtime.backend_update = {"state": state, "error": error}
        if error:
            LOGGER.warning("后端自动更新：%s，继续运行当前版本", error)

    async def fingerprint(self) -> tuple[str, int] | None:
        """仅交接已提交且工作区干净的版本，任何阻塞条件都要及时恢复旧服务。"""

        def read() -> tuple[str, int] | None:
            version = source_version(PACKAGE)
            # 没有后端提交时不必检查工作区，也不因日常编辑打扰用户。
            if self.baseline and version != self.baseline and not source_is_clean(PACKAGE):
                return None
            return version, self.runtime.manager.path.stat().st_mtime_ns

        try:
            key = await asyncio.to_thread(read)
        except GitUnavailable:
            self.reset("unavailable")
            return None
        if not self.runtime.manager.config.web.backend_auto_update:
            self.reset("disabled")
            return None
        if key is None:
            self.reset("dirty")
            return None
        if not self.baseline:
            # 启动时 Git 暂不可用，首次恢复只能建立基准，无法确认此前是否有新提交。
            self.baseline = key[0]
        if key[0] == self.baseline:
            self.reset("idle")
            return None
        return key

    async def still_current(self, key: tuple[str, int]) -> bool:
        """等待异步操作后复核源码和配置，版本变化时丢弃旧结果。"""

        current = await self.fingerprint()
        if current is None:
            return False
        if current != key:
            self.reset("idle")
            return False
        return True

    async def validate(self, key: tuple[str, int]) -> bool:
        """只接受检查前后源码和配置一致的结果，初检与切换前复检共用。"""

        runtime = self.runtime
        manager = runtime.manager
        error = await check_candidate(manager.path, self.host, self.port, manager.config.database.path)
        if not await self.still_current(key):
            return False
        if error or manager.last_error:
            self.failed = key
            self.retry_at = time.monotonic() + 60
            self.reset("failed", error or "当前配置校验失败")
            return False
        return True

    async def tick(self) -> bool:
        """每轮最多推进一次切换，返回真后调用方立即停止接受请求。"""

        runtime = self.runtime
        manager = runtime.manager
        if not manager.config.web.backend_auto_update:
            self.reset("disabled")
            return False
        key = await self.fingerprint()
        if key is None or runtime.repository_migrating:
            return False
        if self.failed == key and time.monotonic() < self.retry_at:
            return False
        if key != self.validated:
            # 后续提交需要重新检查，期间维持已有的等待状态，允许管理操作。
            runtime.restarting = False
            runtime.backend_update = {"state": "checking"}
            if not await self.validate(key):
                return False
            self.validated = key
            self.failed = None
            runtime.set_draining(True)

        # 长时间等待后再次校验外部文件与依赖，避免切换到已经不可启动的版本。
        if runtime.restarting and not await self.validate(key):
            return False
        # 先看持久化的活动运行，再在事件循环里核实在途 API 与后台任务。
        active = await asyncio.to_thread(runtime.store.update_active_count)
        # 查询活动任务期间也可能有人开始编辑，最终切换前再核对一次。
        if runtime.restarting and not await self.still_current(key):
            return False
        pending = self.pending_operations(active)
        if pending:
            runtime.restarting = False
            runtime.backend_update = {"state": "waiting", "pending": pending}
            return False
        if not runtime.restarting:
            # 留一个轮询周期让浏览器看到重启提示，同时封闭新的写入与长连接。
            runtime.restarting = True
            runtime.backend_update = {"state": "restarting"}
            return False
        runtime.save_update_state()
        LOGGER.info("后台任务已结束，正在自动更新后端至 %s", key[0][:10])
        return True

    async def watch(self) -> None:
        """检测异常时释放调度开关，手动停机的取消请求直接透传。"""

        while True:
            await asyncio.sleep(POLL_SECONDS)
            try:
                if await self.tick():
                    return
            except Exception as exc:
                self.reset("failed", f"更新检查异常（{type(exc).__name__}）")
