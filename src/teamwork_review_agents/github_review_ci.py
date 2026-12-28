"""GitHub 审核专用的只读 CI 快照，独立于等待器的源提交轮询。"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import quote

from .config import RepositoryConfig
from .providers import ProviderError
from .providers.github import GitHubProvider


def _sha(value: object) -> str | None:
    """只允许完整提交标识进入当前仓库的固定 API 路径。"""

    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value):
        return value.lower()
    return None


def _oid(commit: object) -> str | None:
    """读取平台返回的提交引用，不使用分支名推测版本。"""

    return _sha(commit.get("oid")) if isinstance(commit, dict) else None


def _check_state(check: dict) -> str:
    """运行中与未识别的状态分开表示，平台分支保护仍需单独核对。"""

    if check.get("status") in ("queued", "in_progress", "pending", "requested", "waiting"):
        return "pending"
    if check.get("status") == "completed":
        if check.get("conclusion") in ("failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"):
            return "failure"
        if check.get("conclusion") in ("success", "neutral", "skipped"):
            return "success"
    return "unknown"


async def _checks(provider: GitHubProvider, root: str, sha: str, field: str, deadline: float) -> tuple[int, set[str]]:
    """逐页保留状态和重跑标识。后续分页失败时，已确认的失败仍有效。"""

    states: set[str] = set()
    latest: dict[tuple[int, str], tuple[int, str]] = {}
    count = replaced = 0
    total = None
    endpoint = field.replace("_", "-")
    try:
        async with asyncio.timeout_at(deadline):
            for page in range(1, 101):
                params = {"per_page": 100, "page": page}
                if field == "check_runs":
                    params["filter"] = "latest"
                data = await provider.get_json(f"{root}/{sha}/{endpoint}", params=params)
                items = data.get(field) if isinstance(data, dict) else None
                if not isinstance(items, list):
                    states.add("unknown")
                    break
                if total is None:
                    total = data.get("total_count")
                if type(total) is not int or total != data.get("total_count"):
                    states.add("unknown")
                for item in items:
                    count += 1
                    if not isinstance(item, dict) or _sha(item.get("head_sha")) != sha:
                        states.add("unknown")
                        continue
                    state = _check_state(item)
                    suite = item.get("check_suite")
                    suite_id = suite.get("id") if isinstance(suite, dict) else None
                    name, run = item.get("name"), item.get("id")
                    # 同一套件重跑只认最新记录，不按名称合并不同工作流或不同提交的检查。
                    if field == "check_runs" and type(suite_id) is int and isinstance(name, str) and type(run) is int:
                        key = (suite_id, name)
                        if key in latest:
                            replaced += 1
                        if key not in latest or run > latest[key][0]:
                            latest[key] = (run, state)
                    else:
                        states.add(state)
                if len(items) < 100 or count == total:
                    if count != total:
                        states.add("unknown")
                    break
            else:
                states.add("unknown")
    except (TimeoutError, ProviderError):
        states.add("unknown")
    states.update(state for _, state in latest.values())
    return count - replaced, states


async def _statuses(provider: GitHubProvider, root: str, sha: str, deadline: float) -> tuple[int, set[str]]:
    """汇总接口已按各 context 的最新状态计算，零条时其默认 pending 不代表有任务。"""

    async with asyncio.timeout_at(deadline):
        data = await provider.get_json(f"{root}/{sha}/status")
    count = data.get("total_count") if isinstance(data, dict) else None
    if type(count) is not int or count < 0:
        return 0, {"unknown"}
    if (count or "sha" in data) and _sha(data.get("sha")) != sha:
        return 0, {"unknown"}
    if not count:
        return 0, set()
    state = data.get("state")
    if state in ("failure", "error"):
        return count, {"failure"}
    return count, {state if state in ("pending", "success") else "unknown"}


async def github_review_ci(
    provider: GitHubProvider, repository: RepositoryConfig, number: int, head: str, detail: dict, deadline: float,
) -> dict:
    """按当前 PR 和源提交关联测试合并与队列检查，不绑定目标提交，也不轮询。"""

    source = _sha(head)
    if not source or detail.get("number", number) != number:
        return {"status": "unknown"}
    refs = {source}
    states: set[str] = set()
    # 开放 PR 的 REST 详情与源 SHA 同次取得。即使队列接口失效也能核验这些检查。
    merge = _sha(detail.get("merge_commit_sha"))
    if merge:
        refs.add(merge)
    try:
        # 为已知提交的检查留出时间。只读 GraphQL 缺权限时不能推断没有队列。
        async with asyncio.timeout_at(min(deadline, asyncio.get_running_loop().time() + 3)):
            pr = await provider.review_merge_refs(repository, number)
    except (TimeoutError, ProviderError):
        states.add("unknown")
    else:
        current = _sha(pr.get("headRefOid"))
        if current and current != source:
            return {"status": "head_changed"}
        if not current:
            states.add("unknown")
        else:
            potential = _oid(pr.get("potentialMergeCommit"))
            if potential:
                # 两次读之间平台可能已重新生成测试合并引用，以同源的最新引用为准。
                if merge and merge != source:
                    refs.discard(merge)
                refs.add(potential)
            elif not merge and detail.get("mergeable") is not False:
                # 合并提交仍在生成，暂时无法确认查询范围。
                states.add("unknown")
            entry = pr.get("mergeQueueEntry")
            queued = _oid(entry.get("headCommit")) if isinstance(entry, dict) else None
            if pr.get("isInMergeQueue") is True and queued:
                refs.add(queued)
            elif pr.get("isInMergeQueue") is not False or entry is not None:
                states.add("unknown")

    root = f"repos/{quote(repository.project, safe='/')}/commits"
    counts = {"check_count": 0, "suite_count": 0, "status_count": 0}
    queries = {}
    for sha in sorted(refs):
        queries[sha, "check_count"] = _checks(provider, root, sha, "check_runs", deadline)
        queries[sha, "suite_count"] = _checks(provider, root, sha, "check_suites", deadline)
        queries[sha, "status_count"] = _statuses(provider, root, sha, deadline)
    results = await asyncio.gather(*queries.values(), return_exceptions=True)
    for (_, field), result in zip(queries, results, strict=True):
        if isinstance(result, BaseException):
            states.add("unknown")
            continue
        count, observed = result
        counts[field] += count
        states.update(observed)
    # 有效失败不能被源提交成功或其他接口的缺失掩盖。
    status = next((state for state in ("failure", "unknown", "pending", "success") if state in states), "none")
    return {"status": status, **counts}
