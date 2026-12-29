"""GitHub Pull Request API 适配器。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx

from ..config import RepositoryConfig
from ..models import (
    ChangeRequestActivity,
    ChangeRequestActivityBatch,
    ChangeRequestSnapshot,
    CommitStatusTarget,
    stable_hash,
)
from ..project_access import project_path_key
from .base import BaseProvider, ProviderCommentTooLong, ProviderError, parse_datetime

logger = logging.getLogger(__name__)


class GitHubProvider(BaseProvider):
    """将 GitHub Pull Request 规范化为统一快照。"""

    supports_activities = True

    TIMELINE_EVENT_TYPES = {
        "closed",
        "reopened",
        "merged",
        "committed",
        "head_ref_force_pushed",
        "convert_to_draft",
        "ready_for_review",
        "labeled",
        "unlabeled",
    }
    TIMELINE_PAGE_SIZE = 100
    MAX_TIMELINE_PAGES_PER_SCAN = 100
    # 列表响应体连续断流时降低单次传输量，仅影响当前仓库本轮分页。
    REDUCED_PULL_PAGE_SIZE = 20

    async def review_merge_refs(self, repository: RepositoryConfig, number: int) -> dict:
        """只读查询同一个 PR 的源、测试合并及队列引用，不枚举其他 PR 或工作流。"""

        owner, name = repository.project.split("/", 1)
        # GitHub Enterprise 的 REST /api/v3 与 GraphQL /api/graphql 共用配置的服务地址。
        base = self.config.base_url.rstrip("/")
        path = base.removesuffix("/v3") + "/graphql" if base.endswith("/api/v3") else "graphql"
        response = await self.post_json(path, {
            "query": """
                query ReviewRefs($owner: String!, $name: String!, $number: Int!) {
                  repository(owner: $owner, name: $name) {
                    pullRequest(number: $number) {
                      number headRefOid potentialMergeCommit { oid }
                      isInMergeQueue mergeQueueEntry { headCommit { oid } }
                    }
                  }
                }
            """,
            "variables": {"owner": owner, "name": name, "number": number},
        })
        if not isinstance(response, dict) or response.get("errors"):
            raise ProviderError("GitHub 未完整返回 PR 的合并引用")
        data = response.get("data")
        project = data.get("repository") if isinstance(data, dict) else None
        pr = project.get("pullRequest") if isinstance(project, dict) else None
        if not isinstance(pr, dict) or pr.get("number") != number:
            raise ProviderError("GitHub 未返回当前 PR 的合并引用")
        return pr

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "teamwork-review-agents",
        }

    async def set_commit_status(
        self,
        repository: RepositoryConfig,
        sha: str,
        *,
        state: Literal["pending", "running", "success", "failure", "error", "cancelled"],
        context: str,
        description: str,
        target_url: str | None = None,
        ref: str | None = None,
        source_project: str | None = None,
        number: int | None = None,
        target: CommitStatusTarget | None = None,
    ) -> CommitStatusTarget:
        """为 PR Head 写入可用于 GitHub Ruleset 的 Commit Status。"""

        response = await self.post_json(
            f"repos/{repository.project}/statuses/{sha}",
            {
                # GitHub Commit Status 没有运行中和取消枚举，沿用其原生兼容值。
                "state": {"running": "pending", "cancelled": "error"}.get(state, state),
                "context": context,
                "description": description[:140],
                # 未确定访问地址时保持原状态协议，不发布不可用的详情入口。
                **({"target_url": target_url} if target_url else {}),
            },
        )
        # 部分兼容服务不返回 ID。仍保留真实写入结果，但不据此推断取消权限。
        status_id = response.get("id") if isinstance(response, dict) else None
        return CommitStatusTarget(
            project=repository.project, sha=sha, ref=ref,
            github_status_id=status_id if type(status_id) is int and status_id > 0 else None,
        )

    async def can_cancel_pending_status(
        self, repository: RepositoryConfig, sha: str, context: str, status_id: int,
    ) -> bool:
        """检查所有打开的 PR，再按时间倒序确认同名最新状态仍是本次等待记录。"""

        # 扫描水位和每轮扫描条数都不能用来证明旧提交已无人使用。
        path = f"repos/{repository.project}"
        page = 1
        while True:
            pulls = await self.get_json(f"{path}/pulls", params={
                "state": "open", "sort": "created", "direction": "asc", "per_page": 100, "page": page,
            })
            if not isinstance(pulls, list):
                return False
            for pull in pulls:
                head = pull.get("head") if isinstance(pull, dict) else None
                current = head.get("sha") if isinstance(head, dict) else None
                if not isinstance(current, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", current):
                    return False
                if current.lower() == sha.lower():
                    return False
            if len(pulls) < 100:
                break
            page += 1

        return await self.owns_commit_status(repository, sha, context, status_id, "pending")

    async def owns_commit_status(
        self, repository: RepositoryConfig, sha: str, context: str, status_id: int, state: str,
    ) -> bool:
        """按最新优先分页，只认首条同名状态，避免取消或补链覆盖其他运行。"""

        path = f"repos/{repository.project}"
        page = 1
        while True:
            statuses = await self.get_json(
                f"{path}/commits/{sha}/statuses", params={"per_page": 100, "page": page},
            )
            if not isinstance(statuses, list):
                return False
            for status in statuses:
                if not isinstance(status, dict) or not isinstance(status.get("context"), str):
                    return False
                if status["context"].casefold() == context.casefold():
                    return (status.get("state") == state and type(status.get("id")) is int
                            and status["id"] == status_id)
            if len(statuses) < 100:
                return False
            page += 1

    def _ci_artifact_origin(self) -> str:
        """上传和删除使用同一网页站点，禁止跨实例操作。"""

        api = urlsplit(self.config.base_url)
        if api.scheme not in {"http", "https"} or not api.hostname or api.username is not None:
            raise ProviderError("GitHub API 地址不能用于构造报告链接")
        return "https://github.com" if api.netloc == "api.github.com" else f"{api.scheme}://{api.netloc}"

    async def put_ci_artifact(
        self, repository: RepositoryConfig, number: int, *, name: str, body: str, head_sha: str,
    ) -> str:
        """每卷使用固定名称，响应丢失后再次 PUT 仍更新同一份报告。"""

        prefix = f"{self._ci_artifact_origin()}/{quote(repository.project, safe='/')}/pull/{number}/artifacts/"
        path = f"repos/{repository.project}/pulls/{number}/artifacts/{quote(name, safe='')}"
        try:
            response = await self.client.put(
                path, headers={"X-GitHub-Api-Version": "2026-03-10"},
                json={"type": "embedded_html", "body": body, "commit_oid": head_sha},
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            # 响应可能包含整份日志，不向队列或评论透传正文。
            raise ProviderError(f"GitHub PR Artifact 上传失败，HTTP {exc.response.status_code}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f"GitHub PR Artifact 上传异常，{type(exc).__name__}") from exc

        # 网页使用 PR 内的正整数编号，不接受来自响应的任意跳转地址。
        artifact_number = payload.get("number") if isinstance(payload, dict) else None
        if type(artifact_number) is not int or artifact_number < 1:
            raise ProviderError("GitHub PR Artifact 未返回有效编号")
        return f"{prefix}{artifact_number}"

    async def delete_ci_artifact(
        self, repository: RepositoryConfig, number: int, *, url: str,
    ) -> None:
        """只接受上传时生成的本 PR 数字编号，已手动删除的卷视为清理成功。"""

        # 只折叠项目路径的大小写，实例、PR 路径及数字卷号仍须逐项精确匹配。
        origin = self._ci_artifact_origin()
        project = quote(repository.project, safe="/")
        match = re.fullmatch(re.escape(origin) + rf"/([^/]+/[^/]+)/pull/{number}/artifacts/([1-9][0-9]*)", url)
        if not match or not match[1].isascii() or project_path_key("github", match[1]) != project_path_key("github", project):
            raise ProviderError("GitHub CI 报告链接与当前 PR 不匹配，已跳过删除")
        await self.delete_resource(
            f"repos/{repository.project}/pulls/{number}/artifacts/{match[2]}",
            missing_ok=True, headers={"X-GitHub-Api-Version": "2026-03-10"},
        )

    async def verify_ci_artifact(
        self, repository: RepositoryConfig, number: int, *, name: str, head_sha: str, digest: str,
    ) -> bool:
        """跨提交检查本 PR 的最新保留版本。重名或内容变化时禁止补偿删除。"""

        # 列表直接携带 HTML 正文，限制单页体积，不跟随外部地址。
        path = f"repos/{repository.project}/pulls/{number}/artifacts"
        found = False
        page = 1
        seen = set()
        while True:
            records, headers = await self.get_json_response(
                path, params={"commit_oid": "all", "page": page, "per_page": 4},
                headers={"X-GitHub-Api-Version": "2026-03-10"},
            )
            if not isinstance(records, list):
                raise ProviderError("无法核验 GitHub PR 分卷列表")
            for record in records:
                if (not isinstance(record, dict) or not isinstance(record.get("name"), str)
                        or type(record.get("number")) is not int or record["number"] <= 0):
                    raise ProviderError("GitHub PR 分卷信息不完整")
                if record["number"] in seen:
                    raise ProviderError("GitHub PR 分卷分页重复，保留原卷")
                seen.add(record["number"])
                if record["name"] != name:
                    continue
                body = record.get("body")
                if (found or record.get("type") != "embedded_html" or record.get("commit_oid") != head_sha
                        or not isinstance(body, str) or stable_hash(name, hashlib.sha256(body.encode()).hexdigest()) != digest):
                    raise ProviderError("GitHub PR 分卷重名或与上传记录不符，保留原卷")
                found = True
            if 'rel="next"' not in headers.get("link", "") and len(records) < 4:
                return found
            if not records:
                raise ProviderError("GitHub PR 分卷分页异常")
            page += 1

    async def delete_own_ci_artifact(self, repository: RepositoryConfig, number: int, *, name: str) -> None:
        """按确切的非数字卷名删除，仅当前认证账号创建的卷能命中。"""

        if not re.fullmatch(r"CI 第[1-9][0-9]*卷 - [0-9a-f]{12}", name):
            raise ProviderError("不支持的 CI 分卷名称")
        await self.delete_resource(
            f"repos/{repository.project}/pulls/{number}/artifacts/{quote(name, safe='')}",
            headers={"X-GitHub-Api-Version": "2026-03-10"},
        )

    async def create_change_request_comment(
        self,
        repository: RepositoryConfig,
        number: int,
        body: str,
    ) -> str:
        """通过 GitHub Issue Comments API 创建 PR 评论。"""

        payload = await self._write_comment(
            f"repos/{repository.project}/issues/{number}/comments",
            body,
        )
        if not isinstance(payload, dict) or payload.get("id") is None:
            raise ProviderError("GitHub PR 评论返回格式异常")
        return str(payload["id"])

    async def update_change_request_comment(
        self,
        repository: RepositoryConfig,
        comment_id: str,
        body: str,
        *,
        number: int | None = None,
    ) -> bool:
        """更新已有 GitHub PR 评论；已被删除时交由调用方重建。"""

        payload = await self._write_comment(
            "repos/"
            f"{repository.project}/issues/comments/{quote(comment_id, safe='')}",
            body, update=True,
        )
        return payload is not None

    async def _write_comment(self, path: str, body: str, *, update: bool = False) -> object:
        """只把正文超长响应转换为可分段错误，其余平台错误保留原有重试语义。"""

        try:
            request = self.patch_optional_json if update else self.post_json
            return await request(path, {"body": body})
        except ProviderError as exc:
            cause = exc.__cause__
            if isinstance(cause, httpx.HTTPStatusError):
                response = cause.response
                too_long = response.status_code == 413
                if response.status_code == 422:
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = {}
                    if isinstance(payload, dict):
                        messages = [payload.get("message", "")]
                        errors = payload.get("errors", [])
                        if isinstance(errors, list):
                            messages.extend(
                                error.get("message", "") for error in errors
                                if isinstance(error, dict) and error.get("field") in ("body", "data")
                            )
                        too_long = any(
                            isinstance(message, str) and "body is too long" in message.lower()
                            for message in messages
                        )
                if too_long:
                    raise ProviderCommentTooLong("GitHub 拒绝超长评论正文，需缩小预算后重新分段") from exc
            raise

    async def change_request_comment_url(
        self, repository: RepositoryConfig, number: int, comment_id: str,
    ) -> str | None:
        """只接受当前 GitHub 实例、仓库与 PR 对应的原生评论地址。"""

        payload = await self.get_optional_json(
            f"repos/{repository.project}/issues/comments/{quote(comment_id, safe='')}", None,
        )
        if payload is None:
            return None
        value = payload.get("html_url") if isinstance(payload, dict) else None
        parsed = urlsplit(value) if isinstance(value, str) else None
        api_host = urlsplit(self.config.base_url).netloc
        web_host = "github.com" if api_host == "api.github.com" else api_host
        if (
            parsed is None or any(character.isspace() for character in value)
            or parsed.scheme not in {"http", "https"}
            or parsed.netloc != web_host or parsed.username or parsed.password or parsed.query
            or parsed.path not in {
                f"/{repository.project}/pull/{number}", f"/{repository.project}/issues/{number}",
            }
            or parsed.fragment != f"issuecomment-{comment_id}"
        ):
            raise ProviderError("GitHub CI 评论未返回有效的平台永久链接")
        return value

    async def delete_change_request_comment(
        self,
        repository: RepositoryConfig,
        comment_id: str,
        *,
        number: int | None = None,
    ) -> None:
        """删除 GitHub PR 评论；评论已不存在时按成功处理。"""

        await self.delete_resource(
            "repos/"
            f"{repository.project}/issues/comments/{quote(comment_id, safe='')}",
            missing_ok=True,
        )

    async def get_branch_head(
        self,
        repository: RepositoryConfig,
        branch: str,
    ) -> str:
        """通过 Git Ref API 读取 GitHub 分支当前提交。"""

        payload = await self.get_json(
            f"repos/{repository.project}/git/ref/heads/{quote(branch, safe='')}"
        )
        if not isinstance(payload, dict):
            raise ProviderError(f"GitHub 分支 {branch} 返回格式异常")
        target = payload.get("object") or {}
        if not isinstance(target, dict) or not target.get("sha"):
            raise ProviderError(f"GitHub 分支 {branch} 缺少 Head SHA")
        return str(target["sha"])

    async def list_change_requests(
        self,
        repository: RepositoryConfig,
        *,
        updated_since: datetime | None = None,
    ) -> list[ChangeRequestSnapshot]:
        """自动分页读取最近更新的 PR，并在时间水位处提前停止。"""

        pulls: dict[int, dict[str, Any]] = {}
        limit = self.scanner.max_items_per_repository
        page_size = min(self.scanner.api_page_size, limit)
        offset = 0
        while offset < limit:
            # GitHub 根据页号和每页数量共同计算起点，末页只截取结果，不再改变每页数量。
            params = {
                "state": "all", "sort": "updated", "direction": "desc",
                "per_page": page_size, "page": offset // page_size + 1,
            }

            def reduce_page_size() -> None:
                """从覆盖未读位置的小页继续，不能沿用原页号或向上舍入跳过 PR。"""

                nonlocal page_size
                if page_size <= self.REDUCED_PULL_PAGE_SIZE:
                    return
                logger.warning("仓库 %s 的 PR 列表连续断流，本轮每页从 %d 条降至 %d 条",
                               repository.id, page_size, self.REDUCED_PULL_PAGE_SIZE)
                page_size = self.REDUCED_PULL_PAGE_SIZE
                params.update(per_page=page_size, page=offset // page_size + 1)

            payload = await self.get_json(
                f"repos/{repository.project}/pulls", params=params, on_repeated_disconnect=reduce_page_size,
            )
            if not isinstance(payload, list):
                raise ProviderError("GitHub Pull Request 列表返回格式异常")
            reached_watermark = False
            for item in payload:
                if not isinstance(item, dict):
                    continue
                if updated_since and parse_datetime(item.get("updated_at")) < updated_since:
                    reached_watermark = True
                    break
                # 例如前 50 条已读，20 条一页的第 3 页会包含已经处理过的第 41～50 条。
                pulls.setdefault(int(item["number"]), item)
                if len(pulls) >= limit:
                    break
            if reached_watermark or len(payload) < page_size or len(pulls) >= limit:
                break
            offset = (offset // page_size + 1) * page_size

        semaphore = asyncio.Semaphore(8)

        async def guarded(item: dict[str, Any]) -> ChangeRequestSnapshot:
            async with semaphore:
                return await self._build_snapshot(repository, item)

        return await asyncio.gather(*(guarded(item) for item in pulls.values()))

    @staticmethod
    def _timeline_item_id(item: dict[str, Any]) -> str:
        """返回所有 Timeline 项都可使用的稳定标识。"""

        identity = item.get("node_id") or item.get("id")
        if identity is not None:
            return str(identity)
        return stable_hash(
            "github-timeline",
            item.get("event"),
            item.get("sha"),
            item.get("created_at"),
            item.get("url"),
        )

    @staticmethod
    def _last_timeline_page(headers: dict[str, str]) -> int:
        """从 GitHub Link 响应头解析最后一页，缺失时按单页处理。"""

        link = headers.get("link") or headers.get("Link") or ""
        for part in link.split(","):
            if 'rel="last"' not in part:
                continue
            match = re.search(r"[?&]page=(\d+)", part)
            if match:
                return max(1, int(match.group(1)))
        return 1

    @staticmethod
    def _timeline_item_occurred_at(item: dict[str, Any]) -> datetime | None:
        """读取 Timeline 项中平台能够提供的活动时间。"""

        author = item.get("author") or {}
        committer = item.get("committer") or {}
        if not isinstance(author, dict):
            author = {}
        if not isinstance(committer, dict):
            committer = {}
        occurred_value = (
            item.get("created_at")
            or item.get("submitted_at")
            or author.get("date")
            or committer.get("date")
        )
        return parse_datetime(str(occurred_value)) if occurred_value else None

    @classmethod
    def _timeline_activity(
        cls,
        item: dict[str, Any],
    ) -> ChangeRequestActivity | None:
        """将 GitHub Timeline 项收敛为事件检测需要的最小活动。"""

        event_type = str(item.get("event") or "")
        if event_type not in cls.TIMELINE_EVENT_TYPES:
            return None
        label = item.get("label") or {}
        if not isinstance(label, dict):
            label = {}
        return ChangeRequestActivity(
            id=cls._timeline_item_id(item),
            type=event_type,
            occurred_at=cls._timeline_item_occurred_at(item),
            data={
                "sha": str(item.get("sha") or ""),
                "commit_id": str(item.get("commit_id") or ""),
                "label": str(label.get("name") or ""),
            },
        )

    @classmethod
    def _latest_supported_activity(
        cls,
        items: list[object],
    ) -> ChangeRequestActivity | None:
        """按 Timeline 原始顺序返回最后一条可转换活动。"""

        for item in reversed(items):
            if not isinstance(item, dict):
                continue
            activity = cls._timeline_activity(item)
            if activity is not None:
                return activity
        return None

    @staticmethod
    def _cursor_latest_activity(
        cursor: dict[str, object] | None,
    ) -> ChangeRequestActivity | None:
        """兼容读取游标中缓存的最新 Provider 活动。"""

        if not cursor or not isinstance(cursor.get("latest_activity"), dict):
            return None
        try:
            return ChangeRequestActivity.model_validate(cursor["latest_activity"])
        except (TypeError, ValueError):
            return None

    async def list_change_request_activities(
        self,
        repository: RepositoryConfig,
        number: int,
        *,
        cursor: dict[str, object] | None = None,
        since: datetime | None = None,
    ) -> ChangeRequestActivityBatch:
        """按不透明游标增量读取，或首次回看限定时间内的 Timeline。"""

        path = f"repos/{repository.project}/issues/{number}/timeline"
        first_payload, headers = await self.get_json_response(
            path,
            params={"per_page": self.TIMELINE_PAGE_SIZE, "page": 1},
        )
        if not isinstance(first_payload, list):
            raise ProviderError(f"GitHub PR #{number} Timeline 返回格式异常")

        if cursor is None:
            page_cache: dict[int, list[object]] = {1: first_payload}
            last_page = self._last_timeline_page(headers)
            last_payload = first_payload
            if last_page > 1:
                last_payload = await self.get_json(
                    path,
                    params={
                        "per_page": self.TIMELINE_PAGE_SIZE,
                        "page": last_page,
                    },
                )
                if not isinstance(last_payload, list):
                    raise ProviderError(f"GitHub PR #{number} Timeline 返回格式异常")
                page_cache[last_page] = last_payload
            elif len(first_payload) == self.TIMELINE_PAGE_SIZE:
                # 非 GitHub 兼容服务可能省略 Link，首次基线需顺序找到真正末页。
                page = 2
                while True:
                    payload = await self.get_json(
                        path,
                        params={
                            "per_page": self.TIMELINE_PAGE_SIZE,
                            "page": page,
                        },
                    )
                    if not isinstance(payload, list):
                        raise ProviderError(
                            f"GitHub PR #{number} Timeline 返回格式异常"
                        )
                    if payload:
                        last_page = page
                        last_payload = payload
                        page_cache[page] = payload
                    if len(payload) < self.TIMELINE_PAGE_SIZE:
                        break
                    if page >= self.MAX_TIMELINE_PAGES_PER_SCAN:
                        raise ProviderError(
                            f"GitHub PR #{number} Timeline 首次基线超过 "
                            f"{self.MAX_TIMELINE_PAGES_PER_SCAN} 页"
                        )
                    page += 1
            latest_activity: ChangeRequestActivity | None = None
            latest_activity_page = last_page
            latest_activity_pages_read = 0
            while latest_activity_page >= 1:
                payload = page_cache.get(latest_activity_page)
                if payload is None:
                    payload = await self.get_json(
                        path,
                        params={
                            "per_page": self.TIMELINE_PAGE_SIZE,
                            "page": latest_activity_page,
                        },
                    )
                    if not isinstance(payload, list):
                        raise ProviderError(
                            f"GitHub PR #{number} Timeline 返回格式异常"
                        )
                    page_cache[latest_activity_page] = payload
                latest_activity_pages_read += 1
                latest_activity = self._latest_supported_activity(payload)
                if latest_activity is not None:
                    break
                if (
                    latest_activity_pages_read
                    >= self.MAX_TIMELINE_PAGES_PER_SCAN
                    and latest_activity_page > 1
                ):
                    raise ProviderError(
                        f"GitHub PR #{number} Timeline 最新事件回看超过 "
                        f"{self.MAX_TIMELINE_PAGES_PER_SCAN} 页"
                    )
                latest_activity_page -= 1
            latest_id = (
                self._timeline_item_id(last_payload[-1])
                if last_payload and isinstance(last_payload[-1], dict)
                else ""
            )
            next_cursor = {"page": last_page, "item_id": latest_id}
            if since is None:
                return ChangeRequestActivityBatch(
                    cursor=next_cursor,
                    latest_activity=latest_activity,
                    baseline=True,
                )

            # 首次扫描只从末页向前回看到本扫描周期，
            # 避免重放全部历史动作。
            recent_pages: list[tuple[int, list[object]]] = []
            page = last_page
            pages_read = 0
            while page >= 1:
                payload = page_cache.get(page)
                if payload is None:
                    payload = await self.get_json(
                        path,
                        params={
                            "per_page": self.TIMELINE_PAGE_SIZE,
                            "page": page,
                        },
                    )
                if not isinstance(payload, list):
                    raise ProviderError(f"GitHub PR #{number} Timeline 返回格式异常")
                recent_pages.append((page, payload))
                pages_read += 1
                occurred_times = [
                    occurred_at
                    for item in payload
                    if isinstance(item, dict)
                    and (occurred_at := self._timeline_item_occurred_at(item)) is not None
                ]
                if occurred_times and all(value < since for value in occurred_times):
                    break
                if page == 1:
                    break
                if pages_read >= self.MAX_TIMELINE_PAGES_PER_SCAN:
                    raise ProviderError(
                        f"GitHub PR #{number} Timeline 首次回看超过 "
                        f"{self.MAX_TIMELINE_PAGES_PER_SCAN} 页"
                    )
                page -= 1

            entries = [
                item
                for _, payload in reversed(recent_pages)
                for item in payload
                if isinstance(item, dict)
            ]
            activities = tuple(
                activity
                for item in entries
                if (activity := self._timeline_activity(item)) is not None
                and activity.occurred_at is not None
                and activity.occurred_at >= since
            )
            return ChangeRequestActivityBatch(
                activities=activities,
                latest_activity=latest_activity,
                cursor=next_cursor,
            )

        previous_latest_activity = self._cursor_latest_activity(cursor)
        try:
            cursor_page = max(1, int(cursor.get("page") or 1))
        except (TypeError, ValueError):
            cursor_page = 1
        cursor_item_id = str(cursor.get("item_id") or "")
        start_page = max(1, cursor_page - 1)
        entries: list[tuple[int, dict[str, Any]]] = []
        page = start_page
        pages_read = 0
        while True:
            if page == 1:
                payload = first_payload
            else:
                payload = await self.get_json(
                    path,
                    params={"per_page": self.TIMELINE_PAGE_SIZE, "page": page},
                )
            if not isinstance(payload, list):
                raise ProviderError(f"GitHub PR #{number} Timeline 返回格式异常")
            entries.extend(
                (page, item) for item in payload if isinstance(item, dict)
            )
            pages_read += 1
            if len(payload) < self.TIMELINE_PAGE_SIZE:
                break
            if pages_read >= self.MAX_TIMELINE_PAGES_PER_SCAN:
                raise ProviderError(
                    f"GitHub PR #{number} Timeline 单轮增量超过 "
                    f"{self.MAX_TIMELINE_PAGES_PER_SCAN} 页"
                )
            page += 1

        marker_index = next(
            (
                index
                for index, (_, item) in enumerate(entries)
                if self._timeline_item_id(item) == cursor_item_id
            ),
            None,
        )
        earlier_page = start_page - 1
        while marker_index is None and cursor_item_id and earlier_page >= 1:
            payload = await self.get_json(
                path,
                params={
                    "per_page": self.TIMELINE_PAGE_SIZE,
                    "page": earlier_page,
                },
            )
            if not isinstance(payload, list):
                raise ProviderError(f"GitHub PR #{number} Timeline 返回格式异常")
            prefix = [
                (earlier_page, item) for item in payload if isinstance(item, dict)
            ]
            entries = prefix + entries
            pages_read += 1
            marker_index = next(
                (
                    index
                    for index, (_, item) in enumerate(entries)
                    if self._timeline_item_id(item) == cursor_item_id
                ),
                None,
            )
            if pages_read >= self.MAX_TIMELINE_PAGES_PER_SCAN:
                break
            earlier_page -= 1

        if not entries:
            return ChangeRequestActivityBatch(
                cursor={"page": 1, "item_id": ""},
                latest_activity=previous_latest_activity,
                baseline=bool(cursor_item_id),
            )

        latest_page, latest_item = entries[-1]
        next_cursor = {
            "page": latest_page,
            "item_id": self._timeline_item_id(latest_item),
        }
        if cursor_item_id and marker_index is None:
            # 游标对应的 Timeline 项可能被删除；重建基线比重放历史更安全。
            latest_activity = self._latest_supported_activity(
                [item for _, item in entries]
            )
            return ChangeRequestActivityBatch(
                cursor=next_cursor,
                latest_activity=latest_activity or previous_latest_activity,
                baseline=True,
            )

        new_entries = entries[(marker_index + 1) if marker_index is not None else 0 :]
        activities = tuple(
            activity
            for _, item in new_entries
            if (activity := self._timeline_activity(item)) is not None
        )
        latest_activity = activities[-1] if activities else previous_latest_activity
        return ChangeRequestActivityBatch(
            activities=activities,
            latest_activity=latest_activity,
            cursor=next_cursor,
        )

    async def _build_snapshot(
        self,
        repository: RepositoryConfig,
        item: dict[str, Any],
    ) -> ChangeRequestSnapshot:
        """并行读取单个 PR 的补充信息。"""

        number = int(item["number"])
        detail_result, reviews_result, status_result = await asyncio.gather(
            self.get_json(f"repos/{repository.project}/pulls/{number}"),
            self.get_optional_json(
                f"repos/{repository.project}/pulls/{number}/reviews",
                [],
                params={"per_page": 100},
            ),
            self.get_optional_json(
                f"repos/{repository.project}/commits/{item['head']['sha']}/status",
                {},
            ),
        )
        if not isinstance(detail_result, dict):
            raise ProviderError(f"GitHub PR #{number} 详情返回格式异常")
        detail = detail_result
        reviews = reviews_result if isinstance(reviews_result, list) else []
        status = status_result if isinstance(status_result, dict) else {}

        latest_reviews: dict[str, tuple[str, str]] = {}
        for review in reviews:
            if not isinstance(review, dict) or not isinstance(review.get("user"), dict):
                continue
            login = str(review["user"].get("login", ""))
            submitted_at = str(review.get("submitted_at") or "")
            current = latest_reviews.get(login)
            if login and (current is None or submitted_at >= current[0]):
                latest_reviews[login] = (submitted_at, str(review.get("state", "")))
        approvals = sum(
            1 for _, state in latest_reviews.values() if state.upper() == "APPROVED"
        )

        if detail.get("merged_at"):
            normalized_state = "merged"
        elif detail.get("state") == "closed":
            normalized_state = "closed"
        else:
            normalized_state = "opened"

        mergeable = detail.get("mergeable")
        mergeable_state = str(detail.get("mergeable_state") or "unknown")
        if mergeable is True and mergeable_state == "clean":
            merge_status = "mergeable"
        elif mergeable is False and mergeable_state == "dirty":
            merge_status = "conflict"
        else:
            merge_status = mergeable_state

        head = detail.get("head") or item.get("head") or {}
        base = detail.get("base") or item.get("base") or {}
        head_repository = head.get("repo") or {}
        source_project = ""
        if isinstance(head_repository, dict):
            head_project = str(head_repository.get("full_name") or "").strip()
            if head_project and head_project.casefold() != repository.project.casefold():
                source_project = head_project
        return ChangeRequestSnapshot(
            provider=self.name,
            repository_id=repository.id,
            number=number,
            title=str(detail.get("title") or ""),
            state=normalized_state,
            draft=bool(detail.get("draft", False)),
            source_branch=str(head.get("ref") or ""),
            target_branch=str(base.get("ref") or ""),
            head_sha=str(head.get("sha") or ""),
            source_project=source_project,
            labels=tuple(
                sorted(
                    str(label.get("name"))
                    for label in detail.get("labels", [])
                    if isinstance(label, dict) and label.get("name") is not None
                )
            ),
            approvals=approvals,
            pipeline_status=str(status.get("state") or "unknown"),
            merge_status=merge_status,
            created_at=(
                parse_datetime(detail.get("created_at"))
                if detail.get("created_at")
                else None
            ),
            updated_at=parse_datetime(detail.get("updated_at")),
            web_url=str(detail.get("html_url") or ""),
            raw={"pull_request": detail, "reviews": reviews, "status": status},
        )
