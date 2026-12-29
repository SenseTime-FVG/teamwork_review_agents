"""按源版本代次或 GitLab 审批事件维护顶层评论。"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Literal

from .config import AppConfig
from .environment import SecretRedactor, resolve_provider_token, resolve_repository_process_environment
from .github_ci_logs import github_log_details
from .locks import ResourceLease
from .models import ChangeEvent, InvocationContext, PreflightResult, stable_hash
from .providers.base import create_provider
from .state import StateStore


MANAGED_COMMENT_BODY_BYTES = 60 * 1024
GITHUB_COMMENT_BODY_BYTES = 240 * 1024


def comment_body_byte_limit(provider_kind: str, *, saved_limit: int = 0) -> int:
    """按平台选择最终正文预算，并复用同次发布已确认的较小预算。"""

    limit = GITHUB_COMMENT_BODY_BYTES if provider_kind == "github" else MANAGED_COMMENT_BODY_BYTES
    return min(limit, saved_limit) if saved_limit > 0 else limit


_SignatureLanguage = Literal["zh", "en", "bilingual"]
_MODEL_SIGNATURE_PREFIXES = {
    "zh": "模型：",
    "en": "Model: ",
    "bilingual": "模型 / Model: ",
}
_UNKNOWN_MODEL_SIGNATURES = {
    "zh": "Codex 账号默认（未记录具体模型）",
    "en": "Codex account default (model not recorded)",
    "bilingual": (
        "Codex 账号默认（未记录具体模型） / "
        "Codex account default (model not recorded)"
    ),
}


class ManagedCommentService:
    """把远端评论映射、并发保护与平台差异收口到服务侧。"""

    def __init__(self, config: AppConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        self.repositories = {
            repository.id: repository for repository in config.repositories
        }

    async def publish_agent_comment(
        self,
        context: InvocationContext,
        body: str,
    ) -> dict[str, Any]:
        """使用可信调用上下文发布当前 Agent 的托管顶层评论。"""

        agent = self.config.agents.get(context.current_agent)
        if agent is None:
            raise RuntimeError(f"当前 Agent 不存在：{context.current_agent}")
        if context.event is None:
            raise PermissionError("当前定时运行没有 MR / PR 上下文，不能发布评论")
        if not agent.managed_comment:
            raise PermissionError(
                f"Agent {context.current_agent} 未启用托管顶层评论"
            )
        if "change_request" not in agent.write_scopes:
            raise PermissionError(
                f"Agent {context.current_agent} 缺少 change_request 写作用域"
            )
        if not agent.managed_comment_slot:
            raise RuntimeError(
                f"Agent {context.current_agent} 缺少稳定的托管评论槽位"
            )
        if agent.managed_comment_model_signature:
            body = await self._append_model_signature(
                context.run_id,
                body,
                language=agent.managed_comment_model_signature_language,
            )
        event = context.event
        namespace, slot = "agent", agent.managed_comment_slot
        if event.type == "change_request.approvals_changed":
            repository = self._repository(event.repository_id)
            if self.config.providers[repository.provider].kind == "gitlab":
                # 审批活动保留各自的评论，同一事件重放仍沿用原来的槽位。
                event_id = event.id
                if event.source_event_id:
                    event_id = await asyncio.to_thread(self._approval_comment_event_id, event)
                namespace = "agent-gitlab-approval"
                slot = stable_hash(slot, event_id)
        return await self.publish(
            repository_id=event.repository_id,
            number=event.number,
            namespace=namespace,
            slot=slot,
            source_generation=event.source_generation,
            source_head_sha=event.current_snapshot.head_sha,
            body=body,
        )

    def _approval_comment_event_id(self, event: ChangeEvent) -> str:
        """沿手动重放链定位最初的审批事件。"""

        visited = {event.id}
        while (source_id := event.source_event_id) and source_id not in visited:
            source = self.store.load_event_context(source_id)
            if source is None:
                return source_id
            if (
                source.type != event.type
                or source.provider != event.provider
                or source.repository_id != event.repository_id
                or source.number != event.number
                or source.source_generation != event.source_generation
            ):
                break
            visited.add(source_id)
            event = source
        return event.id

    async def _append_model_signature(
        self,
        run_id: str,
        body: str,
        *,
        language: _SignatureLanguage = "zh",
    ) -> str:
        """使用本轮固化的模型快照为非空评论正文追加签名。"""

        if not body.strip():
            return body
        run = await asyncio.to_thread(self.store.get_run, run_id)
        model_snapshot = run.get("model_snapshot") if run else None
        signature = self._format_model_signature(model_snapshot, language=language)
        # 签名语言只影响前缀和未知模型提示，正文保持原样。
        prefix = _MODEL_SIGNATURE_PREFIXES[language]
        return f"{body.rstrip()}\n\n---\n_{prefix}`{signature}`_"

    @staticmethod
    def _format_model_signature(
        model_snapshot: Any,
        *,
        language: _SignatureLanguage = "zh",
    ) -> str:
        """把可信模型快照规范为不会破坏 Markdown 的单行签名。"""

        snapshot = model_snapshot if isinstance(model_snapshot, dict) else {}
        # 评论只展示首段模型 ID，供应商和渠道留在原始运行快照中。
        model_id = ManagedCommentService._signature_part(snapshot.get("model"))
        model = model_id.partition("/")[0].rstrip()
        reasoning_effort = ManagedCommentService._signature_part(
            snapshot.get("reasoning_effort")
        )
        if not model:
            return _UNKNOWN_MODEL_SIGNATURES[language]
        if reasoning_effort:
            return f"{model} ({reasoning_effort})"
        return model

    @staticmethod
    def _signature_part(value: Any) -> str:
        """压缩空白并替换反引号，避免配置文本逃逸 Markdown 代码片段。"""

        if value is None:
            return ""
        normalized = " ".join(str(value).split())[:256]
        return normalized.replace("`", "ˋ")

    async def publish(
        self,
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
        source_generation: int,
        source_head_sha: str,
        body: str,
    ) -> dict[str, Any]:
        """创建或更新一个命名槽位在当前源代次的评论。"""

        normalized_body = body.strip()
        if not normalized_body:
            raise ValueError("publish_comment.body 必须是非空字符串")
        repository = self._repository(repository_id)
        self._validate_body(repository, normalized_body)
        if source_generation < 1:
            raise ValueError("托管评论的源版本代次必须大于零")
        resource_key = self._resource_key(
            repository_id=repository_id,
            number=number,
            namespace=namespace,
            slot=slot,
            source_generation=source_generation,
        )
        async with ResourceLease(
            self.store,
            [resource_key],
            f"managed-comment:{uuid.uuid4()}", repository_id=repository_id,
            ttl_seconds=self.config.runtime.lock_ttl_seconds,
            timeout_seconds=self.config.runtime.lock_timeout_seconds,
        ):
            record = await asyncio.to_thread(
                self.store.get_managed_comment,
                repository_id=repository_id,
                number=number,
                namespace=namespace,
                slot=slot,
                source_generation=source_generation,
            )
            content_hash = stable_hash(normalized_body)
            provider_config = self.config.providers[repository.provider]
            token = resolve_provider_token(self.config, provider_config, repository)
            async with create_provider(
                repository.provider,
                provider_config,
                self.config.scanner,
                token=token,
            ) as remote:
                if record is None:
                    remote_comment_id = await remote.create_change_request_comment(
                        repository,
                        number,
                        normalized_body,
                    )
                    action = "created"
                else:
                    remote_comment_id = str(record["remote_comment_id"])
                    updated = await remote.update_change_request_comment(
                        repository,
                        remote_comment_id,
                        normalized_body,
                        number=number,
                    )
                    if updated:
                        action = (
                            "unchanged"
                            if record["content_hash"] == content_hash
                            else "updated"
                        )
                    else:
                        remote_comment_id = (
                            await remote.create_change_request_comment(
                                repository,
                                number,
                                normalized_body,
                            )
                        )
                        action = "recreated"
            await asyncio.to_thread(
                self.store.save_managed_comment,
                repository_id=repository_id,
                number=number,
                namespace=namespace,
                slot=slot,
                source_generation=source_generation,
                remote_comment_id=remote_comment_id,
                source_head_sha=source_head_sha,
                content_hash=content_hash,
            )
        return {
            "action": action,
            "comment_id": remote_comment_id,
            "source_generation": source_generation,
        }

    async def delete(
        self,
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
        source_generation: int,
    ) -> bool:
        """删除当前代次的远端评论和本地映射。"""

        repository = self._repository(repository_id)
        resource_key = self._resource_key(
            repository_id=repository_id,
            number=number,
            namespace=namespace,
            slot=slot,
            source_generation=source_generation,
        )
        async with ResourceLease(
            self.store,
            [resource_key],
            f"managed-comment:{uuid.uuid4()}", repository_id=repository_id,
            ttl_seconds=self.config.runtime.lock_ttl_seconds,
            timeout_seconds=self.config.runtime.lock_timeout_seconds,
        ):
            record = await asyncio.to_thread(
                self.store.get_managed_comment,
                repository_id=repository_id,
                number=number,
                namespace=namespace,
                slot=slot,
                source_generation=source_generation,
            )
            if record is None:
                return False
            provider_config = self.config.providers[repository.provider]
            token = resolve_provider_token(self.config, provider_config, repository)
            async with create_provider(
                repository.provider,
                provider_config,
                self.config.scanner,
                token=token,
            ) as remote:
                await remote.delete_change_request_comment(
                    repository,
                    str(record["remote_comment_id"]),
                    number=number,
                )
            await asyncio.to_thread(
                self.store.delete_managed_comment,
                repository_id=repository_id,
                number=number,
                namespace=namespace,
                slot=slot,
                source_generation=source_generation,
            )
        return True

    async def publish_latest(
        self,
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
        source_generation: int,
        source_head_sha: str,
        body: str,
        replace_existing: bool,
        update_existing: bool = False,
        preflight_run_id: str | None = None,
        preflight_attempt: int | None = None,
        refresh_preflight_body: bool = False,
    ) -> dict[str, Any]:
        """在槽位内发布最新评论，可选择先删除全部历史评论。"""

        normalized_body = body.strip()
        if not normalized_body:
            raise ValueError("publish_comment.body 必须是非空字符串")
        repository = self._repository(repository_id)
        self._validate_body(repository, normalized_body)
        if source_generation < 1:
            raise ValueError("托管评论的源版本代次必须大于零")
        resource_key = self._slot_resource_key(
            repository_id=repository_id,
            number=number,
            namespace=namespace,
            slot=slot,
        )
        async with ResourceLease(
            self.store,
            [resource_key],
            f"managed-comment:{uuid.uuid4()}", repository_id=repository_id,
            ttl_seconds=self.config.runtime.lock_ttl_seconds,
            timeout_seconds=self.config.runtime.lock_timeout_seconds,
        ):
            retrying = False
            if preflight_run_id is not None:
                # 在同一评论锁内核对，避免成功清理后迟到的诊断重建旧失败评论。
                latest = await asyncio.to_thread(self.store.latest_preflight_run_id, repository_id, number)
                generation = await asyncio.to_thread(self.store.source_generation, repository_id, number)
                current_run = await asyncio.to_thread(self.store.get_preflight_run, preflight_run_id)
                if (
                    latest != preflight_run_id or (generation is not None and generation != source_generation)
                    or current_run is None or current_run["status"] not in {"failure", "timed_out", "error"}
                    or (preflight_attempt is not None and current_run["attempts"] != preflight_attempt)
                ):
                    return {"action": "obsolete", "comment_id": None, "source_generation": source_generation}
                if refresh_preflight_body:
                    # 在评论锁内重新拼接，附件与诊断并发完成时不能用旧正文互相覆盖。
                    from .preflight import build_failure_comment_body

                    environment = resolve_repository_process_environment(self.config, repository, preflight_run_id)
                    token = resolve_provider_token(self.config, self.config.providers[repository.provider], repository)
                    diagnosis = current_run.get("diagnosis") or {}
                    retrying = diagnosis.get("attempt", 1) > 1
                    upload = current_run.get("log_upload") or {}
                    github = self.config.providers[repository.provider].kind == "github"
                    normalized_body = build_failure_comment_body(
                        repository, PreflightResult.model_validate(current_run),
                        redactor=SecretRedactor((*environment.secret_values, token)),
                        diagnosis_report=diagnosis.get("report", "") if diagnosis.get("status") == "completed" else "",
                        diagnosis_status=diagnosis.get("status"),
                        diagnosis_error=diagnosis.get("error"),
                        github=github,
                        log_url=upload.get("url") if not github and upload.get("status") == "completed" else None,
                        log_details=github_log_details(upload) if github else "",
                    ).strip()
                    # 锁内重建后再次核对完整正文，不能绕过发布层的最终大小保护。
                    self._validate_body(repository, normalized_body, saved_limit=MANAGED_COMMENT_BODY_BYTES)
            records = await asyncio.to_thread(
                self.store.list_managed_comments,
                repository_id=repository_id,
                number=number,
                namespace=namespace,
                slot=slot,
            )
            # 手动诊断只补写原失败评论，过期、已清理或被用户删除的评论都不再创建。
            if retrying and (
                not update_existing or not records
                or records[-1]["source_generation"] != source_generation
                or records[-1]["source_head_sha"] != source_head_sha
            ):
                return {"action": "obsolete", "comment_id": None, "source_generation": source_generation}
            if records and not replace_existing and not update_existing:
                current = records[-1]
                return {
                    "action": "preserved",
                    "comment_id": str(current["remote_comment_id"]),
                    "source_generation": int(current["source_generation"]),
                }

            provider_config = self.config.providers[repository.provider]
            token = resolve_provider_token(self.config, provider_config, repository)
            async with create_provider(
                repository.provider,
                provider_config,
                self.config.scanner,
                token=token,
            ) as remote:
                if records and update_existing:
                    current = records[-1]
                    comment_id = str(current["remote_comment_id"])
                    updated = await remote.update_change_request_comment(repository, comment_id, normalized_body, number=number)
                    if updated:
                        await asyncio.to_thread(
                            self.store.save_managed_comment,
                            repository_id=repository_id, number=number, namespace=namespace, slot=slot,
                            source_generation=source_generation, remote_comment_id=comment_id,
                            source_head_sha=source_head_sha, content_hash=stable_hash(normalized_body),
                        )
                        return {"action": "updated", "comment_id": comment_id, "source_generation": source_generation}
                    if retrying:
                        return {"action": "obsolete", "comment_id": None, "source_generation": source_generation}
                for record in records:
                    await remote.delete_change_request_comment(
                        repository,
                        str(record["remote_comment_id"]),
                        number=number,
                    )
                    await asyncio.to_thread(
                        self.store.delete_managed_comment,
                        repository_id=repository_id,
                        number=number,
                        namespace=namespace,
                        slot=slot,
                        source_generation=int(record["source_generation"]),
                    )
                remote_comment_id = await remote.create_change_request_comment(
                    repository,
                    number,
                    normalized_body,
                )
            await asyncio.to_thread(
                self.store.save_managed_comment,
                repository_id=repository_id,
                number=number,
                namespace=namespace,
                slot=slot,
                source_generation=source_generation,
                remote_comment_id=remote_comment_id,
                source_head_sha=source_head_sha,
                content_hash=stable_hash(normalized_body),
            )
        return {
            "action": "replaced" if records else "created",
            "comment_id": remote_comment_id,
            "source_generation": source_generation,
        }

    async def delete_all(
        self,
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
        preflight_run_id: str | None = None,
    ) -> int:
        """删除一个命名槽位下全部源代次的远端评论和本地映射。"""

        repository = self._repository(repository_id)
        resource_key = self._slot_resource_key(
            repository_id=repository_id,
            number=number,
            namespace=namespace,
            slot=slot,
        )
        async with ResourceLease(
            self.store,
            [resource_key],
            f"managed-comment:{uuid.uuid4()}", repository_id=repository_id,
            ttl_seconds=self.config.runtime.lock_ttl_seconds,
            timeout_seconds=self.config.runtime.lock_timeout_seconds,
        ):
            if preflight_run_id is not None:
                # 锁内排除同时到达的新 CI。旧评论没有运行映射时仍沿用源代次校验。
                latest = await asyncio.to_thread(self.store.latest_preflight_run_id, repository_id, number)
                if latest is not None and latest != preflight_run_id:
                    return 0
            records = await asyncio.to_thread(
                self.store.list_managed_comments,
                repository_id=repository_id,
                number=number,
                namespace=namespace,
                slot=slot,
            )
            if not records:
                return 0
            provider_config = self.config.providers[repository.provider]
            token = resolve_provider_token(self.config, provider_config, repository)
            async with create_provider(
                repository.provider,
                provider_config,
                self.config.scanner,
                token=token,
            ) as remote:
                for record in records:
                    await remote.delete_change_request_comment(
                        repository,
                        str(record["remote_comment_id"]),
                        number=number,
                    )
                    await asyncio.to_thread(
                        self.store.delete_managed_comment,
                        repository_id=repository_id,
                        number=number,
                        namespace=namespace,
                        slot=slot,
                        source_generation=int(record["source_generation"]),
                    )
        return len(records)

    def _validate_body(self, repository, body: str, *, saved_limit: int = 0) -> None:
        """校验含服务端附加内容的最终 UTF-8 正文，不混用字符和字节。"""

        kind = self.config.providers[repository.provider].kind
        limit = comment_body_byte_limit(kind, saved_limit=saved_limit)
        if len(body.encode("utf-8")) > limit:
            raise ValueError(f"publish_comment.body 不能超过 {limit // 1024} KiB")

    def _repository(self, repository_id: str):
        """按 ID 解析仓库并返回清晰错误。"""

        repository = self.repositories.get(repository_id)
        if repository is None:
            raise RuntimeError(f"托管评论引用了不存在的仓库：{repository_id}")
        return repository

    @staticmethod
    def _resource_key(
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
        source_generation: int,
    ) -> str:
        """生成不会泄露槽位文本的评论级写锁键。"""

        return "managed-comment:" + stable_hash(
            repository_id,
            number,
            namespace,
            slot,
            source_generation,
        )

    @staticmethod
    def _slot_resource_key(
        *,
        repository_id: str,
        number: int,
        namespace: str,
        slot: str,
    ) -> str:
        """生成不会泄露槽位文本的跨代次评论写锁键。"""

        return "managed-comment-slot:" + stable_hash(
            repository_id,
            number,
            namespace,
            slot,
        )
