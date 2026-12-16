"""管理 UI 导入的 Prompt 文本文件。"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any

from .config import AppConfig, _resolve_path


ALLOWED_PROMPT_SUFFIXES = {".md", ".txt"}
MAX_PROMPT_FILE_BYTES = 1024 * 1024


def prompt_directory(config_path: str | Path) -> Path:
    """返回配置文件旁的受管 Prompt 目录。"""

    return Path(config_path).expanduser().resolve().parent / "prompts"


def read_prompt_for_variables(config: AppConfig, filename: str) -> str:
    """只解析受管模板或配置中已经明确指定的外部 Prompt。"""

    try:
        path = _resolve_path(config.config_path.parent, filename)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Prompt 文件路径无效") from exc

    # 比较解析后的路径，目录外的新文件需要先导入或保存为 Agent 的 Prompt。
    managed = (
        path.is_relative_to(prompt_directory(config.config_path))
        and path.suffix.lower() in ALLOWED_PROMPT_SUFFIXES
    )
    if not managed and not any(path == agent.prompt_file for agent in config.agents.values()):
        raise ValueError("请先导入 Prompt 文件，或保存此文件路径后再识别变量")

    try:
        if not path.is_file():
            raise ValueError("找不到 Prompt 文件")
        with path.open("rb") as file:
            content = file.read(MAX_PROMPT_FILE_BYTES + 1)
        if len(content) > MAX_PROMPT_FILE_BYTES:
            raise ValueError("自动识别变量的 Prompt 文件不能超过 1 MiB")
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Prompt 文件必须使用 UTF-8 编码") from exc
    except OSError as exc:
        raise ValueError("无法读取 Prompt 文件") from exc


def _display_path(config_path: str | Path, path: Path) -> str:
    """返回适合写入 YAML 的配置相对路径。"""

    config_directory = Path(config_path).expanduser().resolve().parent
    relative = path.resolve().relative_to(config_directory)
    return f"./{relative.as_posix()}"


def list_prompt_files(config_path: str | Path) -> list[dict[str, Any]]:
    """列出受管目录下可供 Agent 选择的 Prompt 文件。"""

    directory = prompt_directory(config_path)
    if not directory.is_dir():
        return []
    files: list[dict[str, Any]] = []
    for path in sorted(directory.iterdir(), key=lambda item: item.name.lower()):
        if (
            path.is_file()
            and not path.is_symlink()
            and path.suffix.lower() in ALLOWED_PROMPT_SUFFIXES
        ):
            files.append(
                {
                    "name": path.name,
                    "path": _display_path(config_path, path),
                    "size": path.stat().st_size,
                }
            )
    return files


def _safe_filename(filename: str) -> str:
    """清理浏览器提供的文件名并限制扩展名。"""

    basename = Path(filename.replace("\\", "/")).name
    suffix = Path(basename).suffix.lower()
    if suffix not in ALLOWED_PROMPT_SUFFIXES:
        raise ValueError("Prompt 文件只支持 .md 或 .txt")
    stem = re.sub(r"[^\w\-]+", "-", Path(basename).stem, flags=re.UNICODE).strip("-_")
    if not stem:
        stem = "prompt"
    return f"{stem}{suffix}"


def import_prompt_file(
    config_path: str | Path,
    filename: str,
    content: bytes,
) -> dict[str, Any]:
    """校验并将浏览器文件原子复制到受管 Prompt 目录。"""

    if not content:
        raise ValueError("Prompt 文件不能为空")
    if len(content) > MAX_PROMPT_FILE_BYTES:
        raise ValueError("Prompt 文件不能超过 1 MiB")
    try:
        content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Prompt 文件必须使用 UTF-8 编码") from exc

    directory = prompt_directory(config_path)
    directory.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_filename(filename)
    target = directory / safe_name
    if target.is_file() and not target.is_symlink() and target.read_bytes() == content:
        return {
            "name": target.name,
            "path": _display_path(config_path, target),
            "size": len(content),
        }

    index = 2
    while target.exists():
        target = directory / f"{Path(safe_name).stem}-{index}{Path(safe_name).suffix}"
        index += 1

    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "wb",
            dir=directory,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_path = file.name
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_path, target)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)
    return {
        "name": target.name,
        "path": _display_path(config_path, target),
        "size": len(content),
    }
