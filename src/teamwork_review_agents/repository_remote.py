"""同项目同步受管引用，跨项目从已校验的远端准备全新的基础仓库。"""

from __future__ import annotations

import base64
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from .config import AppConfig, RepositoryConfig
from .environment import resolve_provider_token
from .git_auth import git_credential_context
from .process_control import hidden_process_options
from .project_access import project_read_error, project_request
from .quick_setup import validate_repository_address
from .repository_sync import ProjectCheckError, RepositorySync
from .workspace import _run_git, repository_clone_url


def remote_changed(old: RepositoryConfig, new: RepositoryConfig) -> bool:
    """统一判断连接、项目及显式克隆地址的变更。"""

    return (old.provider, old.project, old.clone_url) != (new.provider, new.project, new.clone_url)


def _project_path(kind: str, project: str) -> str:
    """GitHub 所有者和仓库名不区分大小写，其他平台沿用完整路径。"""

    return project.lower() if kind == "github" else project


def project_identity(config: AppConfig, repo: RepositoryConfig) -> tuple[str, str, str]:
    """协议与凭证变更不影响同一平台项目的业务历史。"""

    provider = config.providers[repo.provider]
    return provider.kind, provider.base_url.rstrip("/"), _project_path(provider.kind, repo.project)


def checked_remote(config: AppConfig, repo: RepositoryConfig, old: RepositoryConfig) -> str:
    """先检查主机和项目一致性，再允许使用新连接的凭据。"""

    provider = config.providers[repo.provider]
    url = repository_clone_url(provider, repo)
    validate_repository_address(provider.base_url, url)
    path = RepositoryConfig(id=repo.id, provider=repo.provider, project=url, workspace=repo.workspace).project
    if (_project_path(provider.kind, path) != _project_path(provider.kind, repo.project)
            or any(ch in path for ch in ("?", "#", "\\"))):
        raise ValueError("克隆地址与平台项目路径不一致，请在仓库详情重新填写远端地址")
    if provider.kind == "github" and len(path.split("/")) != 2:
        raise ValueError("GitHub 项目路径必须是 owner/repository")
    # 两个实例可能都叫 GITLAB_TOKEN，脱敏占位还原后同样不能把旧凭据发送到新站。
    if project_identity(config, old)[:2] != project_identity(config, repo)[:2]:
        previous = resolve_provider_token(config, config.providers[old.provider], old)
        if previous and previous == resolve_provider_token(config, provider, repo):
            raise ValueError(f"跨实例迁移请在仓库公共环境变量中更新 {provider.token_env}，不能沿用旧实例凭据")
    return url


def _verify_api(config: AppConfig, repo: RepositoryConfig, token: str) -> None:
    """验证目标项目读取权限，不跟随重定向，也不向界面输出上游错误正文。"""

    provider = config.providers[repo.provider]
    if not token:
        raise ProjectCheckError("未解析到目标平台 Token，请检查新连接的仓库凭据")
    url, headers = project_request(provider, repo.project, token)
    try:
        response = httpx.get(url, headers=headers,
                             timeout=min(provider.request_timeout_seconds, 15), follow_redirects=False)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        error = project_read_error(provider, exc)
    else:
        error = project_read_error(provider, response)
    if error:
        raise ProjectCheckError(error)


def _refs(workspace: Path) -> dict[str, str]:
    """只备份 origin 跟踪分支和 TRA 的变更引用，不接触本地分支或标签。"""

    result = _run_git(["-C", str(workspace), "for-each-ref", "--format=%(refname)%09%(objectname)%09%(symref)",
                       "refs/remotes/origin/", "refs/teamwork/change-requests/"])
    refs = {}
    for line in result.stdout.splitlines():
        name, oid, target = line.split("\t")
        if name == "refs/remotes/origin/HEAD" and target:
            continue
        if target or "\ufffd" in name:
            raise ValueError("仓库含不支持的特殊远端引用，已停止自动切换")
        refs[name] = oid
    return refs


def _write_refs(workspace: Path, changes: list[str]) -> None:
    """通过 Git 的批量事务还原直接引用，禁止解引用到本地分支。"""

    if not changes:
        return
    result = subprocess.run(
        ["git", "-C", str(workspace), "update-ref", "--no-deref", "--stdin"],
        input=("\n".join(changes) + "\n").encode(), capture_output=True, timeout=60,
        **hidden_process_options(),
    )
    if result.returncode:
        raise ValueError("无法更新受管 Git 引用，请检查引用锁和目录权限")


def snapshot_remote(workspace: Path) -> dict[str, Any]:
    """恢复记录不保存凭据环境，配置文件原文只进入受限的迁移日志。"""

    git_dir = workspace / ".git"
    settings = git_dir / "config"
    if not git_dir.is_dir() or git_dir.is_symlink() or settings.is_symlink() or not settings.is_file():
        raise ValueError("基础目录必须是独立 Git 仓库，不能通过符号链接修改 Git 配置")
    for name in ("refs", "refs/remotes", "refs/remotes/origin", "refs/teamwork", "refs/teamwork/change-requests"):
        if (git_dir / name).is_symlink():
            raise ValueError("受管 Git 引用目录不能是符号链接")
    git = ["-C", str(workspace)]
    if Path(_run_git([*git, "rev-parse", "--show-toplevel"]).stdout.strip()).resolve() != workspace:
        raise ValueError("基础仓库的 Git 工作目录与配置不一致")
    urls = _run_git([*git, "config", "--get-all", "remote.origin.url"], check=False).stdout.splitlines()
    push = _run_git([*git, "config", "--get-all", "remote.origin.pushurl"], check=False).stdout.splitlines()
    if len(urls) > 1 or (push and push != urls):
        raise ValueError("origin 有多个地址或独立推送地址，请先核对 Git 配置")
    head = _run_git([*git, "symbolic-ref", "-q", "refs/remotes/origin/HEAD"], check=False)
    return {
        "workspace": str(workspace), "identity": [git_dir.stat().st_dev, git_dir.stat().st_ino],
        "config": base64.b64encode(settings.read_bytes()).decode(), "mode": settings.stat().st_mode & 0o777,
        "head": head.stdout.strip(), "refs": _refs(workspace), "push": bool(push),
    }


def restore_remote(before: dict[str, Any], write_file: Callable[[Path, bytes, int], None]) -> None:
    """只还原迁移可能写入的 Git 配置和引用，支持启动时重复恢复。"""

    workspace = Path(before["workspace"])
    git_dir = workspace / ".git"
    if git_dir.is_symlink() or [git_dir.stat().st_dev, git_dir.stat().st_ino] != before["identity"]:
        raise ValueError("基础 Git 仓库已被替换，保留迁移记录以免覆盖其他目录")
    original = base64.b64decode(before["config"])
    if (git_dir / "config").read_bytes() != original:
        write_file(git_dir / "config", original, before["mode"])
    # 先去掉默认指针，避免删掉指向的真实分支。两批处理可兼容分支名从 a 变为 a/b。
    head = "refs/remotes/origin/HEAD"
    git = ["-C", str(workspace)]
    current = _refs(workspace)
    current_head = _run_git([*git, "symbolic-ref", "-q", head], check=False).stdout.strip()
    if current == before["refs"] and current_head == before["head"]:
        return
    _run_git([*git, "update-ref", "--no-deref", "-d", head])
    current.pop(head, None)
    _write_refs(workspace, [f"delete {key}" for key in current.keys() - before["refs"].keys()])
    _write_refs(workspace, [f"update {key} {oid}" for key, oid in before["refs"].items()
                            if current.get(key) != oid])
    if before["head"]:
        _run_git([*git, "symbolic-ref", head, before["head"]])


def _clone_project(config: AppConfig, url: str, branch: str, staging: Path, sync: RepositorySync | None = None) -> None:
    """只从目标远端克隆，不复制旧库的配置、硬链接或共享对象引用。"""

    _run_git(
        ["clone", "--origin", "origin", "--no-local", "--no-recurse-submodules", "--", url, str(staging)],
        timeout_seconds=config.runtime.repository_initialization_timeout_seconds,
        operation="克隆新项目基础仓库",
        progress_callback=sync.git if sync else None,
    )
    git = ["-C", str(staging)]
    alternates = staging / ".git" / "objects" / "info" / "alternates"
    if alternates.is_symlink() or alternates.exists():
        raise ValueError("新项目的 Git 对象库不独立，已停止切换")
    # 默认分支在验证和克隆之间可能发生变化，不能发布无有效检出的目录。
    head = _run_git([*git, "symbolic-ref", "HEAD"]).stdout.strip()
    tracking = _run_git([*git, "symbolic-ref", "refs/remotes/origin/HEAD"]).stdout.strip()
    if head != f"refs/heads/{branch}" or tracking != f"refs/remotes/origin/{branch}":
        raise ValueError("新项目默认分支已变化，已停止切换，请重新保存")
    _run_git([*git, "rev-parse", "--verify", "HEAD^{commit}"])


def sync_remote(config: AppConfig, repo: RepositoryConfig, url: str,
                before: dict[str, Any] | None, *, prepare_write: Callable[[], None],
                prepare_clone: Callable[[], Path] | None = None, sync: RepositorySync | None = None) -> None:
    """跨项目时只在独立目录准备新库，同项目才修改现有配置和远端跟踪分支。"""

    provider = config.providers[repo.provider]
    token = resolve_provider_token(config, provider, repo)
    if sync:
        sync.enter("api")
    _verify_api(config, repo, token)
    if sync:
        sync.enter("remote")
    with git_credential_context(token, provider_kind=provider.kind) as credentials:
        credentials.environment["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=8"
        git = ["-C", str(repo.workspace)] if before and not prepare_clone else []
        lookup = _run_git([*git, "ls-remote", "--symref", "--", url, "HEAD"], timeout_seconds=20,
                          progress_callback=sync.git if sync else None)
        if not before:
            return
        branch = next((line.split("\t")[0].removeprefix("ref: refs/heads/")
                       for line in lookup.stdout.splitlines() if line.startswith("ref: refs/heads/")), None)
        if not branch:
            raise ValueError("远端没有可用的默认分支，保留原有仓库")
        if sync:
            sync.enter("clone" if prepare_clone else "fetch")
        if prepare_clone:
            _clone_project(config, url, branch, prepare_clone(), sync)
            return
        # 网络验证期间外部工具可能更新了本地仓库。未改动之前不创建恢复日志。
        if snapshot_remote(repo.workspace) != before:
            raise ValueError("校验期间本地远端配置或分支发生变化，请重新保存")
        prepare_write()
        # 只获取远端分支，不写 FETCH_HEAD、不递归拉取子模块，也不隐式覆盖本地标签。
        _run_git([*git, "fetch", "--atomic", "--prune", "--no-tags", "--no-write-fetch-head",
                  "--no-recurse-submodules", "--no-auto-maintenance", "--refmap=", "--", url,
                  "+refs/heads/*:refs/remotes/origin/*"], timeout_seconds=config.runtime.git_timeout_seconds,
                 progress_callback=sync.git if sync else None)
        _run_git([*git, "rev-parse", "--verify", "--end-of-options", f"refs/remotes/origin/{branch}^{{commit}}"])
        _run_git([*git, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}"])
        _run_git([*git, "config", "--local", "--replace-all", "remote.origin.url", url])
        if before["push"]:
            _run_git([*git, "config", "--local", "--replace-all", "remote.origin.pushurl", url])
        # 已有用户配置的抓取规则原样保留，缺少 origin 时补齐默认规则。
        if _run_git([*git, "config", "--get-all", "remote.origin.fetch"], check=False).returncode:
            _run_git([*git, "config", "--local", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"])
