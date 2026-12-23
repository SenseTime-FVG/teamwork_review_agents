"""同一服务进程中的 Git 拉取合并与独立对象包复用，调用方持有仓库管理租约。"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path


def _clone_file(source: Path, target: Path) -> None:
    """仅尝试原生写时复制，不使用硬链接或隐式全量文件拷贝。"""

    if not source.is_file() or source.is_symlink():
        raise OSError("对象包必须是普通文件")
    if sys.platform == "darwin":
        import ctypes

        clone = ctypes.CDLL(None, use_errno=True).clonefile
        clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        if clone(os.fsencode(source), os.fsencode(target), 0) != 0:
            raise OSError(ctypes.get_errno(), "文件系统不支持独立克隆")
    elif sys.platform.startswith("linux"):
        import fcntl

        with source.open("rb") as original, target.open("xb") as destination:
            # Linux FICLONE 从源描述符克隆到新建的目标文件。
            fcntl.ioctl(destination.fileno(), getattr(fcntl, "FICLONE", 0x40049409), original.fileno())
    else:
        raise OSError("当前平台沿用独立打包")
    if source.samefile(target):
        raise OSError("对象包不能共享硬链接")


def _digest(path: Path) -> bytes:
    """从刚克隆的私有文件计算摘要，校验期间不依赖原路径保持不变。"""

    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


@dataclass
class GitAcceleration:
    """每仓库最多保存一套基础包。信任凭据仅在内存，跨进程和重启不采信旧文件。"""

    cache_root: Path | None = None
    refreshed_at: float = 0
    refreshed_target: tuple[str, str] | None = None
    _directory: tempfile.TemporaryDirectory | None = None
    _key: str = ""
    _checksums: dict[str, bytes] = field(default_factory=dict)
    _unsupported: bool = False

    def supported(self, workspace: Path) -> bool:
        """在实际目标卷上探测一次，失败回退，不改变原有仓库配置。"""

        if not self.cache_root or self._unsupported:
            return False
        if self._directory:
            return True
        try:
            root = self.cache_root
            if root.is_symlink() or root.resolve() != root:
                return False
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root) as temp:
                _clone_file(workspace / ".git/HEAD", Path(temp) / "probe")
            return True
        except (OSError, AttributeError):
            self._unsupported = True
            return False

    def remember(self, key: str, objects: Path) -> None:
        """仅缓存从干净的基础引用打出的 pack 和索引，不包含凭据、工作区、配置和 PR 专属引用。"""

        self.clear()
        try:
            files = [p for p in (objects / "pack").iterdir() if re.fullmatch(
                r"pack-(?:[0-9a-f]{40}|[0-9a-f]{64})\.(?:pack|idx)", p.name)]
            if not files or sum(p.stat().st_size for p in files) > 512 * 1024 * 1024:
                return
            self._directory = tempfile.TemporaryDirectory(prefix=".git-base-", dir=self.cache_root, ignore_cleanup_errors=True)
            for path in files:
                dest = Path(self._directory.name) / path.name
                _clone_file(path, dest)
                self._checksums[path.name] = _digest(dest)
            self._key = key
        except OSError:
            self.clear()

    def restore(self, key: str, objects: Path) -> bool:
        """先在私有临时目录校验整套文件，再移入空对象库；失败时不污染旧路径。"""

        if not self._directory or self._key != key:
            return False
        try:
            target = objects / "pack"
            if any(target.iterdir()):
                return False
            with tempfile.TemporaryDirectory(dir=objects) as temp:
                staged = Path(temp) / "pack"
                staged.mkdir()
                for name, digest in self._checksums.items():
                    dest = staged / name
                    _clone_file(Path(self._directory.name) / name, dest)
                    if _digest(dest) != digest:
                        raise OSError("基础包内容已变化")
                staged.replace(target)
            return True
        except OSError:
            self.clear()
            return False

    def clear(self) -> None:
        """版本变化或缓存被回收时丢弃进程内的复用资格。"""

        if self._directory:
            # 缓存已经由日常清理移除或暂时不可写时，不影响当前任务和服务退出。
            with suppress(OSError):
                self._directory.cleanup()
        self._directory = None
        self._checksums.clear()
        self._key = ""
