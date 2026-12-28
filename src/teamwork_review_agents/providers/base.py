"""Provider 公共接口与工厂。"""

from __future__ import annotations

import logging
import math
import os
from abc import ABC, abstractmethod
from asyncio import sleep
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import BinaryIO, Literal
from urllib.parse import urlsplit

import httpx

from ..config import ProviderConfig, RepositoryConfig, ScannerConfig
from ..models import ChangeRequestActivityBatch, ChangeRequestSnapshot, CommitStatusTarget


logger = logging.getLogger(__name__)

# 只为只读请求重试瞬态故障，写入请求保持单次执行，避免重复产生副作用。
_GET_MAX_ATTEMPTS = 3
_GET_RETRY_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_GET_RETRY_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
_GET_MAX_RETRY_DELAY_SECONDS = 30.0


def _get_retry_delay(attempt: int, response: httpx.Response | None) -> float:
    """使用一秒、两秒退避，并在有界等待内尊重平台 Retry-After。"""

    delay = float(2 ** (attempt - 1))
    retry_after = response.headers.get("Retry-After") if response is not None else None
    if retry_after:
        try:
            requested_delay = float(retry_after)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=UTC)
                requested_delay = (retry_at - datetime.now(UTC)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                requested_delay = 0.0
        if math.isfinite(requested_delay):
            delay = max(delay, requested_delay)
    return min(delay, _GET_MAX_RETRY_DELAY_SECONDS)


class ProviderError(RuntimeError):
    """表示代码托管平台请求或数据解析失败。"""


class ProviderCommentTooLong(ProviderError):
    """仅表示平台明确拒绝超长评论，可由报告发布方重新分段。"""


class BaseProvider(ABC):
    """统一 Provider 异步接口。"""

    supports_activities = False

    def __init__(
        self,
        name: str,
        config: ProviderConfig,
        scanner: ScannerConfig,
        *,
        token: str | None = None,
    ) -> None:
        self.name = name
        self.config = config
        self.scanner = scanner
        resolved_token = os.getenv(config.token_env) if token is None else token
        if not resolved_token:
            raise ProviderError(
                f"Provider {name} 缺少 Token：请在全局环境或宿主机环境配置 "
                f"{config.token_env}"
            )
        self.token = resolved_token
        self.client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/") + "/",
            timeout=config.request_timeout_seconds,
            headers=self.headers(),
        )

    @abstractmethod
    def headers(self) -> dict[str, str]:
        """返回平台认证和内容协商请求头。"""

    async def close(self) -> None:
        """关闭底层 HTTP 连接池。"""

        await self.client.aclose()

    async def __aenter__(self) -> "BaseProvider":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def _get_with_retry(
        self, path: str, *, on_repeated_disconnect: Callable[[], None] | None = None, **kwargs: object,
    ) -> httpx.Response:
        """完整读取响应后返回；短暂断流、超时和服务端繁忙时有限重试。"""

        disconnects = 0
        for attempt in range(1, _GET_MAX_ATTEMPTS + 1):
            response = None
            try:
                response = await self.client.get(path, **kwargs)
                disconnects = 0
                if (
                    response.status_code not in _GET_RETRY_STATUS_CODES
                    or attempt == _GET_MAX_ATTEMPTS
                ):
                    return response
                reason = f"HTTP {response.status_code}"
            except _GET_RETRY_ERRORS as exc:
                if attempt == _GET_MAX_ATTEMPTS:
                    raise
                reason = type(exc).__name__
                # 只有连续读取断流才调整下一次请求，连接失败、超时、限流都沿用原参数。
                disconnects = disconnects + 1 if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)) else 0
                if disconnects == 2 and on_repeated_disconnect is not None:
                    on_repeated_disconnect()
            delay = _get_retry_delay(attempt, response)
            if response is not None:
                await response.aclose()
            # 仅记录路径与错误类别，不记录查询参数、认证头或响应正文。
            logger.warning(
                "Provider %s GET 短暂失败：%s，原因=%s，尝试=%s/%s，%.1f 秒后重试",
                self.name,
                urlsplit(path).path,
                reason,
                attempt,
                _GET_MAX_ATTEMPTS,
                delay,
            )
            # 取消和外层截止时间可直接打断等待，不能被重试逻辑吞掉。
            await sleep(delay)
        raise AssertionError("GET 重试次数异常")

    async def get_json_response(
        self,
        path: str,
        **kwargs: object,
    ) -> tuple[object, dict[str, str]]:
        """执行 GET，并同时返回分页所需的响应头。"""

        try:
            response = await self._get_with_retry(path, **kwargs)
            response.raise_for_status()
            return response.json(), dict(response.headers)
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                f"Provider {self.name} 请求失败：{exc.response.status_code} {path}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f"Provider {self.name} 请求失败：{path}：{exc}") from exc

    async def get_json(self, path: str, **kwargs: object) -> object:
        """执行 GET 并将平台错误转换为不泄露凭据的异常。"""

        payload, _ = await self.get_json_response(path, **kwargs)
        return payload

    async def get_optional_json(
        self,
        path: str,
        default: object,
        **kwargs: object,
    ) -> object:
        """读取非关键补充信息，权限不足或不存在时返回默认值。"""

        try:
            response = await self._get_with_retry(path, **kwargs)
            if response.status_code in {403, 404}:
                return default
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                f"Provider {self.name} 请求失败：{exc.response.status_code} {path}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f"Provider {self.name} 请求失败：{path}：{exc}") from exc

    async def post_json(self, path: str, payload: dict[str, object]) -> object:
        """执行 POST，并将平台错误转换为不泄露凭据的异常。"""

        try:
            response = await self.client.post(path, json=payload)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                f"Provider {self.name} 请求失败：{exc.response.status_code} {path}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f"Provider {self.name} 请求失败：{path}：{exc}") from exc

    async def upload_ci_log(self, repository: RepositoryConfig, file: BinaryIO, filename: str) -> str:
        """只有支持项目附件的平台实现此接口，其余平台不改变原有行为。"""

        raise ProviderError("当前平台不支持上传 CI 日志附件")

    async def put_ci_artifact(
        self, repository: RepositoryConfig, number: int, *, name: str, body: str, head_sha: str,
    ) -> str:
        """按调用者和名称写入与本次提交关联的 PR 报告。"""

        raise ProviderError("当前平台不支持 PR Artifacts")

    async def delete_ci_artifact(
        self, repository: RepositoryConfig, number: int, *, url: str,
    ) -> None:
        """只删除已记录且与当前 PR 对应的 CI 报告。"""

        raise ProviderError("当前平台不支持清理 PR Artifacts")

    async def verify_ci_artifact(
        self, repository: RepositoryConfig, number: int, *, name: str, head_sha: str, digest: str,
    ) -> bool:
        """核验未取得编号的报告，只有确认不存在时返回假。"""

        raise ProviderError("当前平台不支持核验 PR Artifacts")

    async def delete_own_ci_artifact(self, repository: RepositoryConfig, number: int, *, name: str) -> None:
        """仅用于补偿清理已核验且属于当前账号的分卷。"""

        raise ProviderError("当前平台不支持按所有者清理 PR Artifacts")

    async def change_request_comment_url(
        self, repository: RepositoryConfig, number: int, comment_id: str,
    ) -> str | None:
        """由平台提供评论永久链接，不能猜测管理后台地址。"""

        raise ProviderError("当前平台不支持读取评论永久链接")

    async def patch_optional_json(
        self,
        path: str,
        payload: dict[str, object],
    ) -> object | None:
        """执行 PATCH；远端资源不存在时返回空，其余错误保持显式失败。"""

        try:
            response = await self.client.patch(path, json=payload)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                f"Provider {self.name} 请求失败：{exc.response.status_code} {path}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f"Provider {self.name} 请求失败：{path}：{exc}") from exc

    async def put_optional_json(
        self,
        path: str,
        payload: dict[str, object],
    ) -> object | None:
        """执行 PUT；远端资源不存在时返回空，其余错误保持显式失败。"""

        try:
            response = await self.client.put(path, json=payload)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                f"Provider {self.name} 请求失败：{exc.response.status_code} {path}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f"Provider {self.name} 请求失败：{path}：{exc}") from exc

    async def delete_resource(
        self, path: str, *, missing_ok: bool = False, headers: dict[str, str] | None = None,
    ) -> None:
        """执行 DELETE；可选择把远端资源已不存在视为成功。"""

        try:
            response = await self.client.delete(path, headers=headers)
            if missing_ok and response.status_code == 404:
                return
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                f"Provider {self.name} 请求失败：{exc.response.status_code} {path}"
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"Provider {self.name} 请求失败：{path}：{exc}") from exc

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
        """写入提交状态；具体平台必须显式实现。"""

        raise ProviderError(f"Provider {self.name} 不支持提交状态回写")

    async def create_change_request_comment(
        self,
        repository: RepositoryConfig,
        number: int,
        body: str,
    ) -> str:
        """创建 MR/PR 评论并返回远端 ID；具体平台必须显式实现。"""

        raise ProviderError(f"Provider {self.name} 不支持创建 MR/PR 评论")

    async def update_change_request_comment(
        self,
        repository: RepositoryConfig,
        comment_id: str,
        body: str,
        *,
        number: int | None = None,
    ) -> bool:
        """更新 MR/PR 评论；评论已不存在时返回假。"""

        raise ProviderError(f"Provider {self.name} 不支持更新 MR/PR 评论")

    async def delete_change_request_comment(
        self,
        repository: RepositoryConfig,
        comment_id: str,
        *,
        number: int | None = None,
    ) -> None:
        """删除 MR/PR 评论；具体平台必须显式实现。"""

        raise ProviderError(f"Provider {self.name} 不支持删除 MR/PR 评论")

    @abstractmethod
    async def list_change_requests(
        self,
        repository: RepositoryConfig,
        *,
        updated_since: datetime | None = None,
    ) -> list[ChangeRequestSnapshot]:
        """列出数量上限内、指定时间之后更新的变更请求。"""

    async def list_change_request_activities(
        self,
        repository: RepositoryConfig,
        number: int,
        *,
        cursor: dict[str, object] | None = None,
        since: datetime | None = None,
    ) -> ChangeRequestActivityBatch | None:
        """读取单个 MR/PR 的增量或限定时间窗口活动；不支持时返回空能力。"""

        return None

    async def get_branch_head(
        self,
        repository: RepositoryConfig,
        branch: str,
    ) -> str:
        """读取仓库分支真实 Head；具体平台必须显式实现。"""

        raise ProviderError(f"Provider {self.name} 不支持读取分支 Head")


def parse_datetime(value: str | None) -> datetime:
    """解析平台 ISO 时间；缺失时使用当前 UTC 时间。"""

    if not value:
        return datetime.now(UTC)
    normalized = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def create_provider(
    name: str,
    config: ProviderConfig,
    scanner: ScannerConfig,
    *,
    token: str | None = None,
) -> BaseProvider:
    """根据配置创建平台适配器。"""

    return provider_class(config.kind)(name, config, scanner, token=token)


def provider_class(kind: str) -> type[BaseProvider]:
    """无须读取凭据或建立客户端即可查询适配器能力。"""

    from .github import GitHubProvider
    from .gitlab import GitLabProvider

    adapters = {"github": GitHubProvider, "gitlab": GitLabProvider}
    if kind not in adapters:
        raise ProviderError(f"不支持的 Provider 类型：{kind}")
    return adapters[kind]
