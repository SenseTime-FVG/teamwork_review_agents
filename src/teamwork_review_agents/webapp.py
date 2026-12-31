"""FastAPI 管理 API、SSE 日志和 React 静态资源入口。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from fastapi import FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from .agent_workspace_manager import AgentWorkspaceWarmupManager
from .ci_diagnosis import DiagnosisRetryManager
from .codex_account import (
    CodexAccountError,
    CodexLoginManager,
    inspect_codex_account,
    read_codex_runtime_snapshot,
)
from .codex_connection import (
    CodexConnectionTestError,
    CodexConnectionTestTimeout,
    test_codex_connection,
)
from .config import ModelProviderConfig, ModelSelectionConfig, RepositoryConfig
from .config_manager import ConfigManager, ConfigRevisionConflict
from .quick_setup import SetupRequest, check_setup_connection, setup_summary
from .codex_settings import codex_home, inspect_runtime_options
from .environment import RUNTIME_VARIABLE_NAMES, PromptRenderError, prompt_variable_names, render_prompt
from .events import (
    FIELD_EVENTS,
    TARGET_COMMITS_CHANGED_EVENT,
    activity_event_type,
    create_manual_activity_event,
    create_manual_replay_event,
    detect_events,
)
from .prompt_files import (
    MAX_PROMPT_FILE_BYTES,
    import_prompt_file,
    list_prompt_files,
    read_prompt_for_variables,
)
from .model_provider_client import (
    ExternalModelClient,
    discover_model_catalog,
    discover_provider_models,
)
from .model_provider_credentials import ModelProviderCredentialStore
from .models import ChangeEvent
from .preflight_manager import ManualPreflightManager
from .providers.base import provider_class
from .repository_initialization import RepositoryInitializationManager
from .repository_remote import remote_changed
from .repository_sync import RepositorySync
from .rules import rule_matches
from .runtime import BackgroundRuntime
from .workspace_cleanup import CleanupSkipped
from .skill_files import (
    MAX_SKILL_FILE_BYTES,
    MAX_SKILL_FILES,
    MAX_SKILL_TOTAL_BYTES,
    create_managed_skill,
    import_skill_directory,
    inspect_skill_path,
    list_skill_directories,
    read_managed_skill_document,
    update_managed_skill,
)


ExecutionStatusGroup = Literal[
    "waiting",
    "running",
    "success",
    "failure",
    "timed_out",
    "cancelled",
]

AGENT_EXECUTION_STATUS_GROUPS: dict[str, tuple[str, ...]] = {
    "waiting": ("queued", "preparing"),
    "running": ("running",),
    "success": ("completed",),
    "failure": ("failed",),
    "timed_out": ("timed_out",),
    "cancelled": ("cancelled",),
}

PREFLIGHT_EXECUTION_STATUS_GROUPS: dict[str, tuple[str, ...]] = {
    "waiting": ("waiting_for_space",),
    "running": ("running",),
    "success": ("success",),
    "failure": ("failure", "error"),
    "timed_out": ("timed_out",),
    "cancelled": ("cancelled",),
}


def _expand_execution_status_groups(
    status_groups: list[ExecutionStatusGroup] | None,
    mappings: dict[str, tuple[str, ...]],
) -> tuple[str, ...] | None:
    """将多个统一状态组按选择顺序展开并去重。"""

    if status_groups is None:
        return None
    return tuple(
        dict.fromkeys(
            status
            for status_group in status_groups
            for status in mappings[status_group]
        )
    )


class PreflightRerunRequest(BaseModel):
    """只接收所见运行编号，提交和命令由服务端确定。"""

    run_id: str = Field(min_length=1, max_length=128)


class DiagnosisRetryRequest(BaseModel):
    """客户端最后看到的诊断序号，用于防止重复提交。"""

    attempt: int = Field(ge=1, strict=True)


class ConfigDocumentRequest(BaseModel):
    """UI 提交的完整配置文档。"""

    document: dict[str, Any]


class SaveConfigRequest(ConfigDocumentRequest):
    """整页写入必须携带打开编辑器时的配置版本，单独校验文档不需要版本。"""

    revision: str = Field(min_length=1)


class TemporaryModelRequest(BaseModel):
    """独立修改全局临时项，截止时间须带时区。"""

    revision: str = Field(min_length=1)
    action: Literal["set", "extend", "end"]
    selection: ModelSelectionConfig | None = None
    duration_hours: int | None = Field(default=None, gt=0, strict=True)
    expires_at: AwareDatetime | None = None


class AgentConfigRequest(BaseModel):
    """UI 提交的单个 Agent 配置。"""

    revision: str
    name: str
    agent: dict[str, Any]


class AgentDeleteRequest(BaseModel):
    """UI 删除单个 Agent 时提交的配置版本。"""

    revision: str


class RuleConfigRequest(BaseModel):
    """UI 提交的单条触发规则配置。"""

    revision: str
    name: str
    rule: dict[str, Any]


class RuleDeleteRequest(BaseModel):
    """UI 删除单条触发规则时提交的配置版本。"""

    revision: str


class ScheduledRuleConfigRequest(BaseModel):
    """UI 提交的单条定时触发规则配置。"""

    revision: str
    name: str
    rule: dict[str, Any]


class ScheduledRuleDeleteRequest(BaseModel):
    """UI 删除单条定时触发规则时提交的配置版本。"""

    revision: str


class ProviderConfigRequest(BaseModel):
    """UI 提交的单个平台连接配置。"""

    revision: str
    name: str
    provider: dict[str, Any]


class ProviderDeleteRequest(BaseModel):
    """UI 删除单个平台连接时提交的配置版本。"""

    revision: str


class ModelProviderConfigRequest(BaseModel):
    """UI 提交的单个模型 Provider 配置。"""

    revision: str
    provider_id: str
    provider: dict[str, Any]
    codex_runtime: dict[str, Any] | None = None
    api_key: str | None = None


class ModelProviderDeleteRequest(BaseModel):
    """UI 删除模型 Provider 时提交的配置版本。"""

    revision: str


class ModelProviderKeyRequest(BaseModel):
    """UI 创建或替换模型 Provider API Key。"""

    api_key: str = Field(min_length=1)


class ModelProviderRefreshRequest(BaseModel):
    """刷新模型目录时绑定的配置版本。"""

    revision: str


class ModelProviderDiscoveryRequest(BaseModel):
    """使用 Provider 草稿参数检测模型目录，不保存草稿。"""

    driver: Literal[
        "openai_responses",
        "openai_chat_completions",
        "anthropic_messages",
        "gemini_generate_content",
    ]
    base_url: str = Field(min_length=1)
    request_timeout_seconds: int = Field(default=120, gt=0)
    provider_id: str | None = None
    api_key: str | None = Field(default=None, min_length=1)


class RepositoryConfigRequest(BaseModel):
    """UI 提交的单个仓库配置。"""

    revision: str
    repository_id: str
    repository: dict[str, Any]
    # 标识仅用于关联本次提交与进度，绝不写入 YAML。
    sync_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class RepositoryDeleteRequest(BaseModel):
    """UI 删除单个仓库时提交的配置版本。"""

    revision: str


class ManualLatestEventTarget(BaseModel):
    """批量手动触发中的单个 MR / PR 目标。"""

    repository_id: str = Field(min_length=1)
    number: int = Field(ge=1)


class ManualLatestEventBatchRequest(BaseModel):
    """批量手动触发最新事件请求。"""

    targets: list[ManualLatestEventTarget] = Field(min_length=1, max_length=100)


class ManualEventReplayBatchRequest(BaseModel):
    """批量手动重放历史事件请求。"""

    event_ids: list[str] = Field(min_length=1, max_length=100)


class PromptPreviewRequest(BaseModel):
    """Prompt 模板的纯文本预览请求。"""

    template: str
    variables: dict[str, str] = Field(default_factory=dict)


class PromptVariablesRequest(BaseModel):
    """识别变量只需要一种模板来源，不接收变量值。"""

    template: str | None = None
    prompt_file: str | None = None


class SkillInspectRequest(BaseModel):
    """服务端 Skill 目录检查请求。"""

    path: str


class SkillDocumentRequest(BaseModel):
    """UI 新建或更新受管 SKILL.md 的请求。"""

    name: str = Field(max_length=128)
    description: str = Field(max_length=4096)
    body: str = Field(max_length=1024 * 1024)


def _provider_response_text(response: dict[str, Any]) -> str:
    """从统一模型响应中提取连接测试回复。"""

    output_text = response.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()
    texts: list[str] = []
    for item in response.get("output", []):
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content", []):
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
    return "".join(texts).strip()


def _ui_version(index_file: Path) -> str | None:
    """只公布已就绪的前端版本，原地部署时跳过入口或资源尚不完整的时段。"""

    try:
        html = index_file.read_text(encoding="utf-8")
        match = re.search(r'<meta name="teamwork-ui-version" content="([0-9a-f]{24})"', html)
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', html)
        if match and assets and all((index_file.parent / asset[1:]).is_file() for asset in assets):
            return match.group(1)
    except (OSError, UnicodeError):
        pass
    return None


def create_app(
    config_path: str | Path,
    *,
    start_scheduler: bool = True,
) -> FastAPI:
    """创建可测试的后台应用实例。"""

    manager = ConfigManager(config_path)
    runtime = BackgroundRuntime(manager)
    login_manager = CodexLoginManager()
    repository_initialization_manager = RepositoryInitializationManager(manager)
    latest_sync: RepositorySync | None = None
    sync_task: asyncio.Task[None] | None = None
    manual_preflight_manager = ManualPreflightManager(manager)
    diagnosis_retries = DiagnosisRetryManager(runtime.capacity)
    agent_workspace_warmup_manager = AgentWorkspaceWarmupManager(manager)
    model_provider_credentials = ModelProviderCredentialStore(
        manager.config.database.path.parent / "model-provider-credentials"
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if start_scheduler:
            await runtime.start()
            # 自动预热复用独立 CI 管理器。维护、热更新、扫描和管理员写操作优先。
            manual_preflight_manager.start_warmups(
                lambda: not (runtime.paused or runtime.draining or runtime.activity.blocked
                             or runtime.pending_operations() or active_api_writes)
            )
        try:
            yield
        finally:
            # 刷新页面后可能只剩服务持有同步任务，关闭运行时前先等维护窗口结束。
            if sync_task is not None:
                await asyncio.gather(sync_task, return_exceptions=True)
            await diagnosis_retries.close()
            if not start_scheduler:
                await runtime.curl_runtime.close()
            await manual_preflight_manager.close()
            await agent_workspace_warmup_manager.close()
            await repository_initialization_manager.close()
            await login_manager.close()
            if start_scheduler:
                await runtime.stop()

    app = FastAPI(
        title="Teamwork Review Agents",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.state.config_manager = manager
    app.state.runtime = runtime
    app.state.codex_login_manager = login_manager
    app.state.repository_initialization_manager = repository_initialization_manager
    app.state.manual_preflight_manager = manual_preflight_manager
    app.state.agent_workspace_warmup_manager = agent_workspace_warmup_manager
    app.state.model_provider_credentials = model_provider_credentials
    active_api_writes = 0
    # 明确带仓库 ID 的手动任务按仓库互斥，其余配置写入和跨仓库操作保留全局互斥。
    repository_writes: dict[str, int] = {}

    def pending_operations(active_runs: int = 0) -> int:
        """在同一事件循环内检查写请求与从请求中独立出去的长任务。"""

        return runtime.pending_operations(active_runs) + active_api_writes + sum(
            owner.has_active_operations() for owner in (
                repository_initialization_manager, agent_workspace_warmup_manager,
                manual_preflight_manager, diagnosis_retries, login_manager,
            )
        )

    app.state.pending_operations = pending_operations

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        """配置管理员 Token 后保护全部管理 API。"""

        nonlocal active_api_writes
        is_api = request.url.path.startswith("/api/") and request.url.path != "/api/health"
        if is_api:
            token_env = manager.config.web.admin_token_env
            expected = os.getenv(token_env, "") if token_env else ""
            if token_env:
                authorization = request.headers.get("Authorization", "")
                bearer = authorization.removeprefix("Bearer ").strip()
                supplied = request.headers.get("X-Admin-Token", "") or bearer
                if not expected or supplied != expected:
                    return JSONResponse({"detail": "管理员认证失败"}, status_code=401)
        writing = is_api and request.method not in {"GET", "HEAD", "OPTIONS"}
        scoped = re.fullmatch(
            r"/api/(?:repositories/([^/]+)/(?:workspace/.+|preflight/start)"
            r"|change-requests/([^/]+)/[0-9]+/(?:emit-discovered|trigger-latest-event))",
            request.url.path,
        ) if writing else None
        repository_id = (scoped[1] or scoped[2]) if scoped else None
        if (runtime.repository_migrating or runtime.activity.blocked) and (
            (writing and (not repository_id or repository_id in runtime.activity.blocked))
            or request.url.path.startswith("/api/config")
        ):
            return JSONResponse({"detail": "仓库正在迁移，请稍后重试"}, status_code=409)
        if writing:
            # 等待期仍可改配置、取消任务和入队。即将切换时封闭写入口。
            if runtime.restarting:
                return JSONResponse(status_code=503, content={"detail": "后台正在自动重启，请稍后重试"})
            if runtime.draining and request.url.path.endswith((
                "/workspace/initialize", "/workspace/warmup/start", "/preflight/start",
                "/codex/login", "/runtime/curl/prepare", "/diagnosis/retry",
            )):
                return JSONResponse(status_code=409, content={"detail": "后台正在等待更新，请稍后启动新任务"})
            active_api_writes += 1
            if repository_id:
                repository_writes[repository_id] = repository_writes.get(repository_id, 0) + 1
        try:
            return await call_next(request)
        finally:
            if writing:
                active_api_writes -= 1
                if repository_id:
                    repository_writes[repository_id] -= 1
                    if not repository_writes[repository_id]:
                        del repository_writes[repository_id]

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(request: Request, exc: RequestValidationError):
        """向导请求包含凭据，结构校验也不得回显完整请求体。"""

        if request.url.path.startswith("/api/setup/"):
            return JSONResponse(status_code=422, content={"detail": "向导请求格式无效，请检查填写内容或重新打开向导"})
        # 旧页面缺少版本号时给出明确提示，不回显提交的完整配置。
        if request.url.path == "/api/config" and request.method == "PUT":
            return JSONResponse(status_code=422, content={"detail": "保存需要配置文档和版本号，请保留修改内容并刷新页面后重试"})
        return await request_validation_exception_handler(request, exc)

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "version": app.version, "pid": os.getpid()}

    @app.get("/api/status")
    async def status(repository_id: str | None = None) -> dict[str, Any]:
        """仓库范围只影响概览数据，全局服务控制状态保持不变。"""

        snapshot = await runtime.snapshot(repository_id=repository_id or None)
        # 调度器可能尚未应用新版本，编辑器应跟踪最近一次成功保存的版本。
        snapshot["saved_config_revision"] = manager.config.revision
        snapshot["ui_version"] = await asyncio.to_thread(_ui_version, index_file)
        return snapshot

    @app.post("/api/control/scan")
    async def scan_now() -> dict[str, Any]:
        runtime.scan_now()
        return {"accepted": True}

    @app.post("/api/control/pause")
    async def pause() -> dict[str, Any]:
        runtime.pause()
        return {"paused": True}

    @app.post("/api/control/resume")
    async def resume() -> dict[str, Any]:
        runtime.resume()
        return {"paused": False}

    @app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return {**(await asyncio.to_thread(manager.document_snapshot)), "error": manager.last_error}

    @app.post("/api/config/validate")
    async def validate_config(body: ConfigDocumentRequest) -> dict[str, Any]:
        try:
            config = await asyncio.to_thread(manager.validate, body.document)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"valid": True, "revision": config.revision}

    @app.put("/api/config")
    async def save_config(body: SaveConfigRequest) -> dict[str, Any]:
        try:
            await asyncio.to_thread(
                manager.save,
                body.document,
                source="ui",
                expected_revision=body.revision,
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    async def item_config_response() -> dict[str, Any]:
        """返回保存后的最新完整配置视图及与其匹配的版本。"""

        return await asyncio.to_thread(manager.document_snapshot)

    @app.put("/api/config/temporary-model")
    async def change_temporary_model(body: TemporaryModelRequest) -> dict[str, Any]:
        """只提交临时模型修改，避免浏览器用全局草稿覆盖其他配置。"""

        try:
            await asyncio.to_thread(
                manager.change_temporary_model, expected_revision=body.revision, action=body.action,
                selection=body.selection, duration_hours=body.duration_hours, expires_at=body.expires_at,
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    async def save_repository_config(target_id: str, migrating: bool, function, *args, **kwargs):
        """切换远端与搬移目录共用维护窗口，请求取消后仍等写入线程完成。"""

        async def persist():
            task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

        if not migrating:
            return await persist()
        if active_api_writes - sum(repository_writes.values()) > 1:
            raise ValueError("还有管理操作正在处理，请稍后再迁移仓库")
        new_id = kwargs.get("repository_id", target_id).strip()
        for repo_id in dict.fromkeys((target_id, new_id)):
            if repository_writes.get(repo_id):
                raise ValueError(f"仓库 {repo_id} 正在处理手动操作，请在完成后重试")
            for owner, operation in (
                (repository_initialization_manager, "初始化 Git 仓库"),
                (agent_workspace_warmup_manager, "预热工作区"),
                (manual_preflight_manager, "执行手动 CI"),
                (diagnosis_retries, "重新诊断 CI"),
            ):
                if owner.has_active_operations(repo_id):
                    raise ValueError(f"仓库 {repo_id} 正在{operation}，请在完成后重试")
        with runtime.repository_maintenance(target_id, new_id):
            result = await persist()
            repository_initialization_manager.forget_finished(target_id)
            agent_workspace_warmup_manager.forget_finished(target_id)
            return result

    async def setup_candidate(body: SetupRequest, *, persist: bool = False):
        """统一配置版本冲突与错误脱敏，禁止校验错误回显 Token。"""

        try:
            if persist and body.existing_repository_id:
                previous = manager.config.repository_map().get(body.existing_repository_id)
                switching = previous is not None and previous.clone_url != body.remote.strip()
                return await save_repository_config(
                    body.existing_repository_id, switching, manager.prepare_setup, body, persist=True,
                )
            return await asyncio.to_thread(manager.prepare_setup, body, persist=persist)
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            if isinstance(exc, ValidationError):
                errors = [f"{'.'.join(map(str, item['loc']))}：{item['msg']}" for item in exc.errors(include_input=False)]
                message = "配置校验失败：" + "；".join(errors)
            else:
                message = str(exc)
            secret = body.token.get_secret_value().strip()
            if secret:
                message = message.replace(secret, "********")
            raise HTTPException(status_code=422, detail=message) from exc

    @app.post("/api/setup/preview")
    async def preview_setup(body: SetupRequest) -> dict[str, Any]:
        """校验完整草稿并预览最终规则范围，不保存配置。"""

        config, repository_id = await setup_candidate(body)
        return setup_summary(config, repository_id)

    @app.post("/api/setup/check")
    async def check_setup(body: SetupRequest) -> dict[str, Any]:
        """只检测读取能力，不触发扫描、评论或 Agent。"""

        config, repository_id = await setup_candidate(body)
        return {"checks": await check_setup_connection(config, repository_id)}

    @app.post("/api/setup/complete")
    async def complete_setup(body: SetupRequest) -> dict[str, Any]:
        """按规则勾选结果原子保存，后台只按正常触发语义继续运行。"""

        await setup_candidate(body, persist=True)
        runtime.notify_config_changed()
        return await item_config_response()

    @app.post("/api/config/agents")
    async def create_agent(body: AgentConfigRequest) -> dict[str, Any]:
        """基于指定版本创建一个 Agent。"""

        try:
            await asyncio.to_thread(
                manager.save_agent,
                expected_revision=body.revision,
                name=body.name,
                agent=body.agent,
                source="ui-agent-create",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.put("/api/config/agents/{agent_name:path}")
    async def update_agent(
        agent_name: str,
        body: AgentConfigRequest,
    ) -> dict[str, Any]:
        """基于指定版本更新或重命名一个 Agent。"""

        try:
            await asyncio.to_thread(
                manager.save_agent,
                expected_revision=body.revision,
                original_name=agent_name,
                name=body.name,
                agent=body.agent,
                source="ui-agent-update",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.delete("/api/config/agents/{agent_name:path}")
    async def delete_agent(
        agent_name: str,
        body: AgentDeleteRequest,
    ) -> dict[str, Any]:
        """基于指定版本删除一个 Agent。"""

        try:
            await asyncio.to_thread(
                manager.delete_agent,
                expected_revision=body.revision,
                name=agent_name,
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.post("/api/config/rules")
    async def create_rule(body: RuleConfigRequest) -> dict[str, Any]:
        """基于指定版本创建一条触发规则。"""

        try:
            await asyncio.to_thread(
                manager.save_rule,
                expected_revision=body.revision,
                name=body.name,
                rule=body.rule,
                source="ui-rule-create",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.put("/api/config/rules/{rule_name:path}")
    async def update_rule(
        rule_name: str,
        body: RuleConfigRequest,
    ) -> dict[str, Any]:
        """基于指定版本更新或重命名一条触发规则。"""

        try:
            await asyncio.to_thread(
                manager.save_rule,
                expected_revision=body.revision,
                original_name=rule_name,
                name=body.name,
                rule=body.rule,
                source="ui-rule-update",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.delete("/api/config/rules/{rule_name:path}")
    async def delete_rule(
        rule_name: str,
        body: RuleDeleteRequest,
    ) -> dict[str, Any]:
        """基于指定版本删除一条触发规则。"""

        try:
            await asyncio.to_thread(
                manager.delete_rule,
                expected_revision=body.revision,
                name=rule_name,
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.post("/api/config/scheduled-rules")
    async def create_scheduled_rule(
        body: ScheduledRuleConfigRequest,
    ) -> dict[str, Any]:
        """基于指定版本创建一条定时触发规则。"""

        try:
            await asyncio.to_thread(
                manager.save_scheduled_rule,
                expected_revision=body.revision,
                name=body.name,
                rule=body.rule,
                source="ui-scheduled-rule-create",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.put("/api/config/scheduled-rules/{rule_name:path}")
    async def update_scheduled_rule(
        rule_name: str,
        body: ScheduledRuleConfigRequest,
    ) -> dict[str, Any]:
        """基于指定版本更新或重命名一条定时触发规则。"""

        try:
            await asyncio.to_thread(
                manager.save_scheduled_rule,
                expected_revision=body.revision,
                original_name=rule_name,
                name=body.name,
                rule=body.rule,
                source="ui-scheduled-rule-update",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.delete("/api/config/scheduled-rules/{rule_name:path}")
    async def delete_scheduled_rule(
        rule_name: str,
        body: ScheduledRuleDeleteRequest,
    ) -> dict[str, Any]:
        """基于指定版本删除一条定时触发规则。"""

        try:
            await asyncio.to_thread(
                manager.delete_scheduled_rule,
                expected_revision=body.revision,
                name=rule_name,
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    async def ensure_repository_idle(repository_id: str) -> None:
        """禁止在基础仓库或 Agent 正在准备工作区时修改目标配置。"""

        if await repository_initialization_manager.is_busy(repository_id):
            raise HTTPException(
                status_code=409,
                detail="仓库正在执行 Git 操作，请等待完成或先取消操作",
            )

    @app.post("/api/config/providers")
    async def create_provider(body: ProviderConfigRequest) -> dict[str, Any]:
        """基于指定版本创建一个平台连接。"""

        try:
            await asyncio.to_thread(
                manager.save_provider,
                expected_revision=body.revision,
                name=body.name,
                provider=body.provider,
                source="ui-provider-create",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.put("/api/config/providers/{provider_name:path}")
    async def update_provider(
        provider_name: str,
        body: ProviderConfigRequest,
    ) -> dict[str, Any]:
        """基于指定版本更新或重命名一个平台连接。"""

        try:
            await asyncio.to_thread(
                manager.save_provider,
                expected_revision=body.revision,
                original_name=provider_name,
                name=body.name,
                provider=body.provider,
                source="ui-provider-update",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.delete("/api/config/providers/{provider_name:path}")
    async def delete_provider(
        provider_name: str,
        body: ProviderDeleteRequest,
    ) -> dict[str, Any]:
        """基于指定版本安全删除一个平台连接。"""

        try:
            await asyncio.to_thread(
                manager.delete_provider,
                expected_revision=body.revision,
                name=provider_name,
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    def model_provider_snapshot() -> dict[str, Any]:
        """返回 Provider 配置、凭据掩码与引用数量。"""

        config = manager.config
        referenced_agents: dict[str, list[str]] = {
            provider_id: [] for provider_id in config.model_providers
        }
        global_fallback_providers = {
            selection.provider
            for selection in config.runtime.default_model_fallbacks
        }
        for agent_name, agent in config.agents.items():
            if agent.model_provider in referenced_agents:
                referenced_agents[agent.model_provider].append(agent_name)
            for selection in agent.model_fallbacks or []:
                if selection.provider in referenced_agents:
                    referenced_agents[selection.provider].append(agent_name)
        providers: list[dict[str, Any]] = []
        for provider_id, provider in config.model_providers.items():
            is_external = provider.driver != "codex_cli"
            providers.append(
                {
                    "id": provider_id,
                    **provider.model_dump(mode="json"),
                    "builtin": provider_id == "codex-cli",
                    "deletable": provider_id != "codex-cli",
                    "api_key_configured": (
                        model_provider_credentials.configured(provider_id)
                        if is_external
                        else False
                    ),
                    "masked_key": (
                        model_provider_credentials.masked(provider_id)
                        if is_external
                        else None
                    ),
                    "referenced_agents": sorted(set(referenced_agents[provider_id])),
                    "is_global_default": (
                        config.runtime.default_model.provider == provider_id
                    ),
                    "is_global_fallback": provider_id in global_fallback_providers,
                    "is_temporary_model": bool(config.runtime.temporary_model and
                                               config.runtime.temporary_model.provider == provider_id),
                }
            )
        return {
            "providers": providers,
            "default_model": config.runtime.default_model.model_dump(mode="json"),
        }

    @app.get("/api/model-providers")
    async def list_model_providers() -> dict[str, Any]:
        """返回模型 Provider 管理页快照。"""

        return await asyncio.to_thread(model_provider_snapshot)

    @app.post("/api/model-providers")
    async def create_model_provider(
        body: ModelProviderConfigRequest,
    ) -> dict[str, Any]:
        """创建模型 Provider，并可同时写入首个 API Key。"""

        try:
            if body.provider_id in manager.config.model_providers:
                raise ValueError(f"模型 Provider 已存在：{body.provider_id}")
            await asyncio.to_thread(
                manager.save_model_provider,
                expected_revision=body.revision,
                provider_id=body.provider_id,
                provider=body.provider,
                codex_runtime=body.codex_runtime,
                source="ui-model-provider-create",
            )
            if body.api_key:
                await asyncio.to_thread(
                    model_provider_credentials.replace,
                    body.provider_id,
                    body.api_key,
                )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return {
            **(await item_config_response()),
            "model_providers": await asyncio.to_thread(model_provider_snapshot),
        }

    @app.put("/api/model-providers/{provider_id}")
    async def update_model_provider(
        provider_id: str,
        body: ModelProviderConfigRequest,
    ) -> dict[str, Any]:
        """更新模型 Provider；稳定 ID 不允许重命名。"""

        if body.provider_id != provider_id:
            raise HTTPException(status_code=422, detail="模型 Provider ID 不允许修改")
        try:
            await asyncio.to_thread(
                manager.save_model_provider,
                expected_revision=body.revision,
                provider_id=provider_id,
                provider=body.provider,
                codex_runtime=body.codex_runtime,
                source="ui-model-provider-update",
            )
            if body.api_key:
                await asyncio.to_thread(
                    model_provider_credentials.replace,
                    provider_id,
                    body.api_key,
                )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return {
            **(await item_config_response()),
            "model_providers": await asyncio.to_thread(model_provider_snapshot),
        }

    @app.delete("/api/model-providers/{provider_id}")
    async def delete_model_provider(
        provider_id: str,
        body: ModelProviderDeleteRequest,
    ) -> dict[str, Any]:
        """删除外部 Provider，并按约定回退默认模型和 Agent。"""

        try:
            await asyncio.to_thread(
                manager.delete_model_provider,
                expected_revision=body.revision,
                provider_id=provider_id,
            )
            await asyncio.to_thread(model_provider_credentials.delete, provider_id)
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return {
            **(await item_config_response()),
            "model_providers": await asyncio.to_thread(model_provider_snapshot),
        }

    @app.get("/api/model-providers/{provider_id}/key")
    async def reveal_model_provider_key(
        provider_id: str,
        response: Response,
    ) -> dict[str, str]:
        """为管理页小眼睛按需返回模型 API Key 明文。"""

        if provider_id not in manager.config.model_providers:
            raise HTTPException(status_code=404, detail="模型 Provider 不存在")
        try:
            api_key = await asyncio.to_thread(
                model_provider_credentials.reveal,
                provider_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="API Key 尚未配置") from exc
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return {"api_key": api_key}

    @app.put("/api/model-providers/{provider_id}/key")
    async def replace_model_provider_key(
        provider_id: str,
        body: ModelProviderKeyRequest,
    ) -> dict[str, Any]:
        """创建或替换外部模型 Provider API Key。"""

        provider = manager.config.model_providers.get(provider_id)
        if provider is None:
            raise HTTPException(status_code=404, detail="模型 Provider 不存在")
        if provider.driver == "codex_cli":
            raise HTTPException(status_code=422, detail="内置 Codex Provider 不使用 API Key")
        await asyncio.to_thread(
            model_provider_credentials.replace,
            provider_id,
            body.api_key,
        )
        return await asyncio.to_thread(model_provider_snapshot)

    @app.post("/api/model-providers/discover-models")
    async def discover_model_provider_models(
        body: ModelProviderDiscoveryRequest,
    ) -> dict[str, Any]:
        """使用当前 Provider 草稿参数检测模型目录，不写入配置。"""

        api_key = body.api_key
        if body.provider_id:
            saved_provider = manager.config.model_providers.get(body.provider_id)
            if saved_provider is None:
                raise HTTPException(status_code=404, detail="模型 Provider 不存在")
            if not api_key:
                try:
                    api_key = await asyncio.to_thread(
                        model_provider_credentials.reveal,
                        body.provider_id,
                    )
                except KeyError as exc:
                    raise HTTPException(status_code=422, detail="API Key 尚未配置") from exc
        if not api_key:
            raise HTTPException(status_code=422, detail="请先填写 API Key")
        try:
            # 借用同一配置模型校验 Base URL，避免草稿和已保存配置出现不同规则。
            draft_provider = ModelProviderConfig.model_validate(
                {
                    "display_name": "草稿 Provider",
                    "driver": body.driver,
                    "base_url": body.base_url,
                    "default_model": "__model_discovery__",
                    "request_timeout_seconds": body.request_timeout_seconds,
                }
            )
            models = await discover_model_catalog(
                driver=body.driver,
                base_url=str(draft_provider.base_url or ""),
                api_key=api_key,
                timeout_seconds=min(float(body.request_timeout_seconds), 60.0),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"models": models}

    @app.post("/api/model-providers/{provider_id}/refresh-models")
    async def refresh_model_provider_models(
        provider_id: str,
        body: ModelProviderRefreshRequest,
    ) -> dict[str, Any]:
        """从外部 Provider 刷新模型目录并保存。"""

        provider = manager.config.model_providers.get(provider_id)
        if provider is None:
            raise HTTPException(status_code=404, detail="模型 Provider 不存在")
        try:
            api_key = await asyncio.to_thread(
                model_provider_credentials.reveal,
                provider_id,
            )
            models = await discover_provider_models(provider, api_key)
            provider_document = provider.model_dump(mode="json")
            provider_document["models"] = models
            await asyncio.to_thread(
                manager.save_model_provider,
                expected_revision=body.revision,
                provider_id=provider_id,
                provider=provider_document,
                source="ui-model-provider-model-refresh",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return {
            "models": models,
            **(await item_config_response()),
            "model_providers": await asyncio.to_thread(model_provider_snapshot),
        }

    @app.post("/api/model-providers/{provider_id}/connection-test")
    async def test_model_provider_connection(provider_id: str) -> dict[str, Any]:
        """使用已保存配置完成一次不调用工具的最小模型回合。"""

        config = manager.config
        provider = config.model_providers.get(provider_id)
        if provider is None:
            raise HTTPException(status_code=404, detail="模型 Provider 不存在")
        if not provider.enabled:
            raise HTTPException(status_code=422, detail="模型 Provider 已停用")
        model = provider.default_model or next(iter(provider.models), None)
        started_at = asyncio.get_running_loop().time()
        try:
            if provider.driver == "codex_cli":
                test_config = config.model_copy(deep=True)
                if model:
                    test_config.runtime.codex.model = model
                result = await test_codex_connection(test_config)
                return {
                    **result,
                    "provider_id": provider_id,
                    "provider_driver": provider.driver,
                }
            if model is None:
                raise ValueError("Provider 尚未配置可用于测试的模型")
            api_key = await asyncio.to_thread(
                model_provider_credentials.reveal,
                provider_id,
            )
            client = ExternalModelClient(
                provider,
                api_key,
                timeout_seconds=min(float(provider.request_timeout_seconds), 30.0),
                idle_timeout_seconds=30.0,
            )
            test_payload: dict[str, Any] = {
                "model": model,
                "instructions": "只回复 hi，不调用任何工具。",
                "input": [
                    {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hi"}],
                    }
                ],
                "stream": False,
                "store": False,
            }
            response = await asyncio.wait_for(
                client.create_response(test_payload),
                timeout=30.0,
            )
            reply = _provider_response_text(response)
            if not reply:
                raise ValueError("模型连接测试没有返回文本")
            return {
                "success": True,
                "provider_id": provider_id,
                "provider_driver": provider.driver,
                "mode": "model",
                "model": model,
                "reply": reply[:200],
                "elapsed_seconds": round(
                    asyncio.get_running_loop().time() - started_at,
                    3,
                ),
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/config/repositories")
    async def create_repository(body: RepositoryConfigRequest) -> dict[str, Any]:
        """基于指定版本创建一个仓库。"""

        try:
            await asyncio.to_thread(
                manager.save_repository,
                expected_revision=body.revision,
                repository_id=body.repository_id,
                repository=body.repository,
                source="ui-repository-create",
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.get("/api/repository-sync")
    async def repository_sync_status(
        response: Response, repository_id: str, operation_id: str | None = None,
    ) -> dict[str, Any] | None:
        """同步时配置文件被锁定，独立查询进度，旧客户端也可按仓库查最近一次。"""

        response.headers["Cache-Control"] = "no-store"
        if latest_sync is None or repository_id != latest_sync.repository_id:
            return None
        if operation_id is not None and operation_id != latest_sync.operation_id:
            return None
        return latest_sync.snapshot()

    @app.put("/api/config/repositories/{repository_id:path}")
    async def update_repository(
        repository_id: str,
        body: RepositoryConfigRequest,
    ) -> dict[str, Any]:
        """更新展示名称，或在维护窗口内迁移仓库 ID 和目录。"""

        nonlocal latest_sync, sync_task
        await ensure_repository_idle(repository_id)
        try:
            previous = manager.config.repository_map().get(repository_id)
            requested = Path(str(body.repository.get("workspace", ""))).expanduser()
            requested = (
                requested
                if requested.is_absolute()
                else manager.path.parent / requested
            )
            relocating = previous is not None and (
                repository_id != body.repository_id.strip() or previous.workspace != requested.resolve()
            )
            # 只归一化远端字段，避免校验报错时带出仓库环境变量。
            switching = previous is not None and not relocating and remote_changed(
                previous, RepositoryConfig.model_validate({
                    "id": body.repository_id, "workspace": requested,
                    **{key: body.repository.get(key) for key in ("provider", "project", "clone_url")},
                }),
            )
            sync = RepositorySync(repository_id, body.sync_id or uuid.uuid4().hex) if switching else None

            async def save() -> None:
                """维护窗口退出并完成热加载后才发布终态，浏览器刷新不改变操作结果。"""

                try:
                    await save_repository_config(
                        repository_id, relocating or switching, manager.save_repository,
                        expected_revision=body.revision, original_id=repository_id, sync=sync,
                        repository_id=body.repository_id, repository=body.repository, source="ui-repository-update",
                    )
                    runtime.notify_config_changed()
                except BaseException as exc:
                    if sync:
                        sync.fail(exc, pending_recovery=runtime.repository_migrating)
                    raise
                if sync:
                    sync.finish()

            if sync:
                # 两个请求可能同时通过中间件。登记前复核，不能用冲突请求覆盖正在运行的进度。
                if sync_task and not sync_task.done():
                    raise HTTPException(status_code=409, detail="已有仓库正在同步，请稍后重试")

                def release(task: asyncio.Task[None]) -> None:
                    """断连后由后台消费异常并释放草稿，查询只保留脱敏结果。"""

                    nonlocal sync_task
                    if sync_task is task:
                        sync_task = None
                    if not task.cancelled():
                        task.exception()

                latest_sync = sync
                sync_task = asyncio.create_task(save())
                sync_task.add_done_callback(release)
                # 请求取消不再等待未受保护的任务，避免连续取消信号打断配置重载。
                await asyncio.shield(sync_task)
            else:
                await save()
        except HTTPException:
            raise
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return await item_config_response()

    @app.delete("/api/config/repositories/{repository_id:path}")
    async def delete_repository(
        repository_id: str,
        body: RepositoryDeleteRequest,
    ) -> dict[str, Any]:
        """基于指定版本安全删除一个仓库配置。"""

        await ensure_repository_idle(repository_id)
        try:
            await asyncio.to_thread(
                manager.delete_repository,
                expected_revision=body.revision,
                repository_id=repository_id,
            )
        except ConfigRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime.notify_config_changed()
        return await item_config_response()

    @app.get("/api/config/versions")
    async def config_versions(limit: int = Query(default=20, ge=1, le=100)):
        return await asyncio.to_thread(manager.store.list_config_versions, limit)

    @app.get("/api/config/versions/{revision}")
    async def config_version(revision: str):
        version = await asyncio.to_thread(manager.store.get_config_version, revision)
        if version is None:
            raise HTTPException(status_code=404, detail="配置版本不存在")
        return version

    @app.get("/api/options")
    async def options() -> dict[str, Any]:
        return {
            "events": [
                "change_request.discovered",
                "change_request.opened",
                "change_request.reopened",
                "change_request.closed",
                "change_request.merged",
                *sorted(
                    set(FIELD_EVENTS.values()) | {TARGET_COMMITS_CHANGED_EVENT}
                ),
                "change_request.updated",
            ],
            "operators": [
                "eq",
                "ne",
                "contains",
                "not_contains",
                "in",
                "not_in",
                "gte",
                "lte",
                "gt",
                "lt",
                "changed",
            ],
        }

    @app.get("/api/repositories/workspaces")
    async def repository_workspaces() -> list[dict[str, Any]]:
        """返回已保存仓库的基础 Git 目录状态。"""

        return await repository_initialization_manager.list()

    @app.get("/api/repositories/{repository_id}/workspace")
    async def repository_workspace(repository_id: str) -> dict[str, Any]:
        """返回一个已保存仓库的基础 Git 目录状态。"""

        result = await repository_initialization_manager.get(repository_id)
        if result is None:
            raise HTTPException(status_code=404, detail="仓库配置不存在")
        return result

    @app.get("/api/repositories/{repository_id}/workspace/details")
    async def repository_workspace_details(repository_id: str) -> dict[str, Any]:
        """返回最近一次基础仓库或 Agent Git 操作的脱敏详情。"""

        result = await repository_initialization_manager.detail(repository_id)
        if result is None:
            raise HTTPException(status_code=404, detail="仓库配置不存在")
        return result

    @app.post("/api/repositories/{repository_id}/workspace/initialize")
    async def initialize_repository(repository_id: str) -> dict[str, Any]:
        """启动基础仓库初始化或增量更新。"""

        try:
            result = await repository_initialization_manager.start(repository_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="仓库配置不存在")
        return result

    @app.post("/api/repositories/{repository_id}/workspace/cancel")
    async def cancel_repository_initialization(repository_id: str) -> dict[str, Any]:
        """取消仍在进行的基础仓库初始化或更新。"""

        result = await repository_initialization_manager.cancel(repository_id)
        if result is None:
            raise HTTPException(status_code=404, detail="仓库配置不存在")
        return result

    @app.get("/api/repositories/{repository_id}/workspace/warmup")
    async def repository_workspace_warmup(repository_id: str) -> dict[str, Any]:
        """返回仓库级 Agent 依赖快照及当前预热状态。"""

        result = await agent_workspace_warmup_manager.get(repository_id)
        if result is None:
            raise HTTPException(status_code=404, detail="仓库配置不存在")
        return result

    @app.post("/api/repositories/{repository_id}/workspace/warmup/start")
    async def start_repository_workspace_warmup(
        repository_id: str,
    ) -> dict[str, Any]:
        """在远端默认分支启动一次 Agent 工作区准备与快照预热。"""

        try:
            result = await agent_workspace_warmup_manager.start(repository_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="仓库配置不存在")
        return result

    @app.post("/api/repositories/{repository_id}/workspace/warmup/cancel")
    async def cancel_repository_workspace_warmup(
        repository_id: str,
    ) -> dict[str, Any]:
        """取消仍在进行的 Agent 工作区快照预热。"""

        result = await agent_workspace_warmup_manager.cancel(repository_id)
        if result is None:
            raise HTTPException(status_code=404, detail="仓库配置不存在")
        return result

    @app.post("/api/repositories/{repository_id}/preflight/start")
    async def start_manual_preflight(repository_id: str) -> dict[str, object]:
        """对仓库远端默认分支最新提交启动一次不限时手动 CI。"""

        try:
            return await manual_preflight_manager.start(repository_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/codex/runtime-options")
    async def codex_runtime_options(response: Response) -> dict[str, Any]:
        """返回本机 Codex 模型目录和当前可验证的继承模型来源。"""

        # 整次查询绑定同一份已保存配置，防止等待期间的热更新混合不同 Home。
        config = manager.config
        response.headers["Cache-Control"] = "no-store"
        snapshot = await read_codex_runtime_snapshot(
            config.runtime.codex_binary,
            codex_home(config.runtime.codex_home),
        )
        codex_provider = config.model_providers["codex-cli"]
        codex_settings = config.runtime.codex.model_copy(
            update={"model": codex_provider.default_model}
        )
        return await asyncio.to_thread(
            inspect_runtime_options,
            codex_settings,
            config.runtime.codex_binary,
            config.runtime.codex_home,
            config.runtime.expected_codex_version,
            snapshot.config,
            snapshot.config_error,
            config.runtime.managed_sandbox,
            snapshot.models,
            snapshot.models_error,
        )

    @app.get("/api/runtime/workspace-cleanup")
    async def workspace_cleanup_status() -> dict[str, Any]:
        """只查询已保存清理计划和结果，读取接口绝不触发删除。"""

        return runtime.workspace_cleanup.snapshot()

    @app.post("/api/runtime/storage/{action}", status_code=202)
    async def storage_task(action: Literal["scan", "cleanup"]) -> dict[str, Any]:
        """只接受固定操作，不能通过管理请求指定待删目录或绕过使用租约。"""

        try:
            runtime.workspace_cleanup.start_storage_task(action)
        except CleanupSkipped as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return runtime.workspace_cleanup.snapshot()

    @app.get("/api/runtime/curl")
    async def curl_runtime_status() -> dict[str, Any]:
        """查询程序准备状态，不能通过 GET 触发下载或执行。"""

        return runtime.curl_runtime.snapshot()

    @app.post("/api/runtime/curl/prepare")
    async def prepare_curl_runtime() -> dict[str, Any]:
        """管理员重试本部署的固定 curl 分发，复用现有 API 鉴权。"""

        manager.reload_if_changed()
        return runtime.curl_runtime.start(retry=True)

    @app.post("/api/codex/connection-test")
    async def codex_connection_test() -> dict[str, Any]:
        """使用当前已保存配置完成一次真实的最小 Codex 模型回合。"""

        try:
            return await test_codex_connection(manager.config)
        except CodexConnectionTestTimeout as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except CodexConnectionTestError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/codex/account")
    async def codex_account() -> dict[str, Any]:
        """返回已保存独立 Codex Home 的脱敏账户和额度信息。"""

        try:
            return await inspect_codex_account(
                manager.config.runtime.codex_binary,
                manager.config.runtime.codex_home,
            )
        except (CodexAccountError, OSError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/codex/login")
    async def start_codex_login() -> dict[str, Any]:
        """为已保存的独立 Codex Home 启动 ChatGPT 浏览器登录。"""

        home = manager.config.runtime.codex_home
        if home is None:
            raise HTTPException(
                status_code=409,
                detail="请先配置并保存独立的后台 Codex Home",
            )
        try:
            return await login_manager.start(
                manager.config.runtime.codex_binary,
                home,
            )
        except (CodexAccountError, OSError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/codex/login/{session_id}")
    async def codex_login_status(session_id: str) -> dict[str, Any]:
        """返回登录会话状态，不包含任何认证凭据。"""

        session = login_manager.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Codex 登录会话不存在")
        return session

    @app.post("/api/codex/login/{session_id}/cancel")
    async def cancel_codex_login(session_id: str) -> dict[str, Any]:
        """取消仍在等待浏览器授权的 Codex 登录。"""

        session = await login_manager.cancel(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Codex 登录会话不存在")
        return session

    @app.post("/api/prompts/preview")
    async def preview_prompt(body: PromptPreviewRequest) -> dict[str, str]:
        """按运行时相同的沙盒 Jinja 规则预览 Prompt。"""

        try:
            rendered = render_prompt(body.template, body.variables)
        except PromptRenderError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"rendered": rendered}

    @app.get("/api/prompts/agent-variables")
    def agent_prompt_variables() -> dict[str, Any]:
        """仓库编辑器一次读取全部可选 Agent 的模板变量名，不返回模板、变量值或宿主机环境。"""

        config = manager.config
        names: dict[str, list[str]] = {}
        errors: dict[str, str] = {}
        # 每次请求只解析一次相同模板。单个模板不可用时仍提供其余 Agent 的候选。
        parsed: dict[Path | str, list[str]] = {}
        for name, agent in config.agents.items():
            source = agent.prompt_file or agent.prompt or ""
            try:
                if source not in parsed:
                    template = read_prompt_for_variables(config, str(source)) if agent.prompt_file else str(source)
                    if len(template.encode("utf-8")) > MAX_PROMPT_FILE_BYTES:
                        raise ValueError("自动识别变量的 Prompt 不能超过 1 MiB")
                    parsed[source] = prompt_variable_names(template)
                names[name] = parsed[source]
            except ValueError as exc:
                errors[name] = str(exc)
        return {"names": names, "errors": errors, "reserved": sorted(RUNTIME_VARIABLE_NAMES)}

    @app.post("/api/prompts/variables")
    def prompt_variables(body: PromptVariablesRequest) -> dict[str, list[str]]:
        """在工作线程内读取并解析模板，只返回可配置的变量名。"""

        if (body.template is None) == (body.prompt_file is None):
            raise HTTPException(status_code=422, detail="请选择文件或内联模板中的一种")
        try:
            template = body.template
            if template is None:
                template = read_prompt_for_variables(manager.config, body.prompt_file or "")
            if len(template.encode("utf-8")) > MAX_PROMPT_FILE_BYTES:
                raise ValueError("自动识别变量的 Prompt 不能超过 1 MiB")
            return {"names": prompt_variable_names(template)}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/prompt-files")
    async def prompt_files() -> list[dict[str, Any]]:
        """列出配置目录下已经导入的 Prompt 文件。"""

        return await asyncio.to_thread(list_prompt_files, manager.path)

    @app.post("/api/prompt-files/import")
    async def upload_prompt_file(file: UploadFile = File(...)) -> dict[str, Any]:
        """将浏览器选择的文本文件复制到配置旁的 prompts 目录。"""

        filename = file.filename or ""
        try:
            content = await file.read(MAX_PROMPT_FILE_BYTES + 1)
            if len(content) > MAX_PROMPT_FILE_BYTES:
                raise HTTPException(status_code=413, detail="Prompt 文件不能超过 1 MiB")
            return await asyncio.to_thread(
                import_prompt_file,
                manager.path,
                filename,
                content,
            )
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            await file.close()

    @app.get("/api/skill-directories")
    async def skill_directories() -> list[dict[str, Any]]:
        """列出配置目录旁已经导入的 Skill 文件夹。"""

        return await asyncio.to_thread(list_skill_directories, manager.path)

    @app.post("/api/skill-directories")
    async def create_skill(body: SkillDocumentRequest) -> dict[str, Any]:
        """在配置目录旁创建一个可由 UI 管理的 Skill。"""

        try:
            return await asyncio.to_thread(
                create_managed_skill,
                manager.path,
                name=body.name,
                description=body.description,
                body=body.body,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/skill-directories/inspect")
    async def inspect_skill(body: SkillInspectRequest) -> dict[str, Any]:
        """检查服务端已有 Skill 路径并读取展示元数据。"""

        try:
            return await asyncio.to_thread(inspect_skill_path, manager.path, body.path)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/skill-directories/{directory}/document")
    async def managed_skill_document(directory: str) -> dict[str, Any]:
        """读取受管 Skill 根部的可编辑 SKILL.md。"""

        try:
            return await asyncio.to_thread(
                read_managed_skill_document,
                manager.path,
                directory,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.put("/api/skill-directories/{directory}/document")
    async def save_managed_skill_document(
        directory: str,
        body: SkillDocumentRequest,
    ) -> dict[str, Any]:
        """更新受管 Skill 根部的 SKILL.md。"""

        try:
            return await asyncio.to_thread(
                update_managed_skill,
                manager.path,
                directory,
                name=body.name,
                description=body.description,
                body=body.body,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/skill-directories/import")
    async def upload_skill_directory(
        files: list[UploadFile] = File(...),
    ) -> dict[str, Any]:
        """将浏览器选择的完整 Skill 文件夹复制到配置旁的 skills 目录。"""

        if len(files) > MAX_SKILL_FILES:
            for file in files:
                await file.close()
            raise HTTPException(
                status_code=413,
                detail=f"单个 Skill 最多包含 {MAX_SKILL_FILES} 个文件",
            )
        uploaded: list[tuple[str, bytes]] = []
        total_bytes = 0
        try:
            for file in files:
                content = await file.read(MAX_SKILL_FILE_BYTES + 1)
                if len(content) > MAX_SKILL_FILE_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Skill 单个文件不能超过 8 MiB：{file.filename or ''}",
                    )
                total_bytes += len(content)
                if total_bytes > MAX_SKILL_TOTAL_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="单个 Skill 全部文件合计不能超过 32 MiB",
                    )
                uploaded.append((file.filename or "", content))
            return await asyncio.to_thread(
                import_skill_directory,
                manager.path,
                uploaded,
            )
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            for file in files:
                await file.close()

    @app.get("/api/runs")
    async def runs(
        limit: int = Query(default=50, ge=1),
        all_records: bool = False,
        status: str | None = None,
        status_group: list[ExecutionStatusGroup] | None = Query(default=None),
        agent_name: str | None = None,
        repository_id: str | None = None,
        number: int | None = Query(default=None, ge=1),
    ):
        """返回支持统一状态分组的 Agent 运行摘要。"""

        if status and status_group:
            raise HTTPException(
                status_code=422,
                detail="status 与 status_group 不能同时使用",
            )
        return await asyncio.to_thread(
            manager.store.list_runs,
            None if all_records else limit,
            status=status,
            statuses=_expand_execution_status_groups(
                status_group,
                AGENT_EXECUTION_STATUS_GROUPS,
            ),
            agent_name=agent_name,
            repository_id=repository_id,
            number=number,
        )

    @app.get("/api/runs/{run_id}")
    async def run_detail(run_id: str):
        run = await asyncio.to_thread(manager.store.get_run, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="运行记录不存在")
        return run

    @app.get("/api/preflight-runs")
    async def preflight_runs(
        limit: int = Query(default=100, ge=1),
        all_records: bool = False,
        status: Literal[
            "running",
            "waiting_for_space",
            "success",
            "failure",
            "timed_out",
            "error",
            "cancelled",
            "superseded",
        ]
        | None = None,
        status_group: list[ExecutionStatusGroup] | None = Query(default=None),
        repository_id: str | None = None,
        number: int | None = Query(default=None, ge=1),
    ):
        """返回本地 Preflight / CI 运行摘要，不包含完整输出。"""

        if status and status_group:
            raise HTTPException(
                status_code=422,
                detail="status 与 status_group 不能同时使用",
            )
        return await asyncio.to_thread(
            manager.store.list_preflight_runs,
            None if all_records else limit,
            status=status,
            statuses=_expand_execution_status_groups(
                status_group,
                PREFLIGHT_EXECUTION_STATUS_GROUPS,
            ),
            repository_id=repository_id,
            number=number,
        )

    @app.get("/api/preflight-runs/{run_id}")
    async def preflight_run_detail(run_id: str):
        """按需返回本地 Preflight / CI 完整结果。"""

        run = await asyncio.to_thread(manager.store.get_preflight_run, run_id, include_history=True)
        if run is None:
            raise HTTPException(status_code=404, detail="本地 CI 运行记录不存在")
        return run

    @app.post("/api/preflight-runs/{run_id}/diagnosis/retry", status_code=202)
    async def retry_preflight_diagnosis(run_id: str, request: DiagnosisRetryRequest) -> dict[str, object]:
        """仅重新启动失败诊断，客户端无法指定日志、仓库或源码版本。"""

        # 领取记录与注册后台任务之间不能因浏览器断开而丢失调度。
        start = asyncio.create_task(diagnosis_retries.start(manager.config, manager.store, run_id, request.attempt))
        try:
            attempt = await asyncio.shield(start)
        except asyncio.CancelledError:
            await start
            raise
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"accepted": True, "run_id": run_id, "attempt": attempt}

    @app.post("/api/preflight-runs/{run_id}/cancel")
    async def cancel_preflight_run(run_id: str) -> dict[str, object]:
        """取消仍在执行的手动 CI；自动事件 CI 不允许从此接口中止。"""

        run = await asyncio.to_thread(manager.store.get_preflight_run, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="本地 CI 运行记录不存在")
        if run.get("trigger_source") not in {"manual", "warmup"}:
            raise HTTPException(status_code=409, detail="自动事件 CI 不支持手动取消")
        accepted = await manual_preflight_manager.cancel(run_id)
        return {
            "accepted": accepted,
            "run_id": run_id,
            "reason": "已请求取消手动 CI" if accepted else "手动 CI 已经结束",
        }

    @app.get("/api/preflight-runs/{run_id}/logs")
    async def preflight_run_logs(
        run_id: str,
        after_id: int = Query(default=0, ge=0),
        limit: int = Query(default=500, ge=1, le=2000),
    ):
        """按游标返回 CI 实时日志。"""

        if await asyncio.to_thread(manager.store.get_preflight_run, run_id) is None:
            raise HTTPException(status_code=404, detail="本地 CI 运行记录不存在")
        return await asyncio.to_thread(
            manager.store.list_preflight_logs,
            run_id,
            after_id=after_id,
            limit=limit,
        )

    async def stream_logs(run_id: str, after_id: int, *, preflight: bool) -> StreamingResponse:
        """共用日志游标、心跳和结束判断，只有正常终态需要等待迟到的尾部日志。"""

        store = manager.store
        if await asyncio.to_thread(store.log_run_status, run_id, preflight=preflight) is None:
            raise HTTPException(status_code=404, detail="本地 CI 运行记录不存在" if preflight else "运行记录不存在")
        if preflight:
            list_logs = store.list_preflight_logs
            terminal_states = {"success", "failure", "timed_out", "error", "cancelled", "superseded"}
        else:
            list_logs = store.list_run_logs
            terminal_states = {"completed", "failed", "timed_out", "cancelled"}

        async def generate() -> AsyncIterator[str]:
            cursor = after_id
            idle_after_terminal = 0
            heartbeat_ticks = 0
            while not runtime.restarting:
                logs = await asyncio.to_thread(list_logs, run_id, after_id=cursor, limit=500)
                for log in logs:
                    cursor = int(log["id"])
                    heartbeat_ticks = 0
                    yield (
                        f"id: {cursor}\n"
                        f"event: {log['event_type']}\n"
                        f"data: {json.dumps(log, ensure_ascii=False)}\n\n"
                    )
                status = await asyncio.to_thread(store.log_run_status, run_id, preflight=preflight)
                if status is None:
                    # 运行和日志已级联删除，发完本批后不再轮询，也不让页面继续请求详情。
                    yield 'event: end\ndata: {"reason":"removed"}\n\n'
                    return
                if not logs and status in terminal_states:
                    idle_after_terminal += 1
                    if idle_after_terminal >= 2:
                        yield "event: end\ndata: {}\n\n"
                        return
                else:
                    idle_after_terminal = 0
                if not logs and status not in terminal_states:
                    heartbeat_ticks += 1
                    if heartbeat_ticks >= 30:
                        # 定期注释帧避免反向代理关闭安静但仍在运行的日志流。
                        yield ": heartbeat\n\n"
                        heartbeat_ticks = 0
                await asyncio.sleep(0.5)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/preflight-runs/{run_id}/stream")
    async def stream_preflight_logs(
        run_id: str,
        after_id: int = Query(default=0, ge=0),
    ) -> StreamingResponse:
        """持续推送 CI 阶段与命令输出，终态日志排空后主动结束。"""

        return await stream_logs(run_id, after_id, preflight=True)

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel_run(run_id: str) -> dict[str, Any]:
        """持久化取消指定运行及其全部后代。"""

        run_ids = await asyncio.to_thread(manager.store.request_cancel_run, run_id)
        if run_ids is None:
            raise HTTPException(status_code=404, detail="运行记录不存在")
        if not run_ids:
            return {"accepted": False, "run_ids": [], "reason": "运行已经结束"}
        for active_run_id in run_ids:
            await asyncio.to_thread(
                manager.store.append_run_log,
                active_run_id,
                stream="system",
                event_type="run.cancel_requested",
                payload="管理员已请求取消运行",
            )
        return {
            "accepted": True,
            "run_ids": run_ids,
            "reason": f"已请求取消 {len(run_ids)} 个运行",
        }

    @app.get("/api/runs/{run_id}/logs")
    async def run_logs(
        run_id: str,
        after_id: int = Query(default=0, ge=0),
        limit: int = Query(default=500, ge=1, le=2000),
    ):
        return await asyncio.to_thread(
            manager.store.list_run_logs,
            run_id,
            after_id=after_id,
            limit=limit,
        )

    @app.get("/api/runs/{run_id}/stream")
    async def stream_run_logs(
        run_id: str,
        after_id: int = Query(default=0, ge=0),
    ) -> StreamingResponse:
        return await stream_logs(run_id, after_id, preflight=False)

    @app.get("/api/events")
    async def events(
        limit: int = Query(default=50, ge=1),
        all_records: bool = False,
        page: int | None = Query(default=None, ge=1),
        repository_id: str | None = None,
        number: int | None = Query(default=None, ge=1),
        sort_by: Literal["occurred_at", "number"] = "occurred_at",
        sort_direction: Literal["asc", "desc"] = "desc",
        status: list[
            Literal[
                "pending",
                "waiting_for_space",
                "processing",
                "unmatched",
                "triggered",
                "completed",
                "failed",
                "cancelled",
            ]
        ]
        | None = Query(default=None),
    ):
        query_limit = None if all_records else limit
        if page is None:
            return await asyncio.to_thread(
                manager.store.list_events,
                query_limit,
                status=status,
                repository_id=repository_id,
                number=number,
                sort_by=sort_by,
                sort_direction=sort_direction,
            )
        total = await asyncio.to_thread(
            manager.store.count_events,
            status=status,
            repository_id=repository_id,
            number=number,
        )
        total_pages = 1 if all_records else max(1, (total + limit - 1) // limit)
        effective_page = 1 if all_records else min(page, total_pages)
        items = await asyncio.to_thread(
            manager.store.list_events,
            query_limit,
            offset=0 if all_records else (effective_page - 1) * limit,
            status=status,
            repository_id=repository_id,
            number=number,
            sort_by=sort_by,
            sort_direction=sort_direction,
        )
        return {
            "items": items,
            "total": total,
            "page": effective_page,
            "page_size": total if all_records else limit,
            "total_pages": total_pages,
        }

    @app.get("/api/events/{event_id}")
    async def event_detail(event_id: str):
        """按需返回事件处理、Agent 调度和本地 CI 详情。"""

        detail = await asyncio.to_thread(manager.store.get_event_detail, event_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="事件不存在")
        # 失败后可能仍在退避。与调度器共用「首次执行 + 允许重试次数」的上限。
        detail["retry_pending"] = (
            detail["status"] == "failed"
            and bool(detail["retryable"])
            and detail["attempts"] < manager.config.runtime.event_retry_count + 1
        )
        return detail

    async def create_manual_event_replay(event_id: str, *, batch_id: str | None = None):
        """校验来源事件并创建尚未入库的手动重放事件。"""

        source = await asyncio.to_thread(manager.store.load_event, event_id)
        if source is None:
            raise HTTPException(status_code=404, detail="来源事件不存在")
        repository = manager.config.repository_map().get(source.repository_id)
        if repository is None or not repository.enabled:
            raise HTTPException(status_code=409, detail="仓库未启用，不能手动触发事件")
        return create_manual_replay_event(source, batch_id=batch_id), source

    async def enqueue_manual_batch(events: list[ChangeEvent]) -> int:
        """合法项整体入队后再唤醒调度，避免调度器看到尚未完整写入的批次。"""

        if not events:
            return 0
        try:
            inserted = await asyncio.to_thread(
                manager.store.enqueue_events, events, require_all=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        runtime.dispatch_events_now()
        return inserted

    @app.post("/api/events/{event_id}/preflight/rerun", status_code=202)
    async def rerun_event_preflight(event_id: str, request: PreflightRerunRequest):
        """为当前源提交新建一次门禁事件，保持原事件和普通重放语义不变。"""

        event, source = await create_manual_event_replay(event_id)
        config = manager.config
        repository = config.repository_map()[source.repository_id]
        if not repository.preflight.enabled or not repository.preflight.steps:
            raise HTTPException(status_code=409, detail="仓库未启用本地 CI 或未配置检查步骤")
        if source.provider != repository.provider or source.current_snapshot.state != "opened":
            raise HTTPException(status_code=409, detail="原事件已关闭或仓库连接已变更")
        event = event.model_copy(update={"preflight_rerun_of": request.run_id})
        if not any(rule.run_preflight and rule.agents and rule_matches(rule, event) for rule in config.rules):
            raise HTTPException(status_code=409, detail="当前已没有要求本地 CI 的规则匹配该事件")
        try:
            await asyncio.to_thread(
                manager.store.enqueue_preflight_rerun, event, max_attempts=config.runtime.event_retry_count + 1,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        runtime.dispatch_events_now()
        return {"event_id": event.id, "source_event_id": source.id, "rerun_of": request.run_id}

    @app.post("/api/events/{event_id}/replay")
    async def replay_event(event_id: str):
        """复制一条历史事件并作为新的手动事件送入规则引擎。"""

        event, source = await create_manual_event_replay(event_id)
        inserted = await asyncio.to_thread(manager.store.enqueue_events, [event])
        if not inserted:
            raise HTTPException(status_code=409, detail="手动事件未能写入，请重新操作")
        runtime.dispatch_events_now()
        return {
            "created": True,
            "source_event_id": source.id,
            "event_id": event.id,
            "event_type": event.type,
            "reason": f"已手动重放 {event.type}",
        }

    @app.post("/api/events/replay")
    async def replay_events(request: ManualEventReplayBatchRequest):
        """逐项校验历史事件，合法项作为一个手动批次原子入队。"""

        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        batch_id = f"manual:{uuid.uuid4().hex}"
        events: list[ChangeEvent] = []
        for event_id in request.event_ids:
            if event_id in seen:
                results.append(
                    {
                        "source_event_id": event_id,
                        "created": False,
                        "status_code": 409,
                        "reason": "批量请求中存在重复事件",
                    }
                )
                continue
            seen.add(event_id)
            try:
                event, source = await create_manual_event_replay(event_id, batch_id=batch_id)
            except HTTPException as exc:
                results.append(
                    {
                        "source_event_id": event_id,
                        "created": False,
                        "status_code": exc.status_code,
                        "reason": str(exc.detail),
                    }
                )
                continue

            events.append(event)
            results.append(
                {
                    "source_event_id": source.id,
                    "created": True,
                    "status_code": 200,
                    "event_id": event.id,
                    "event_type": event.type,
                    "reason": f"已手动重放 {event.type}",
                }
            )

        created_count = await enqueue_manual_batch(events)
        failed_count = len(results) - created_count
        return {
            "requested": len(request.event_ids),
            "created": created_count,
            "failed": failed_count,
            "results": results,
            "reason": f"批量手动触发完成：成功 {created_count} 项，失败 {failed_count} 项",
        }

    @app.get("/api/change-requests")
    async def change_requests(
        limit: int = Query(default=100, ge=1),
        all_records: bool = False,
        page: int | None = Query(default=None, ge=1),
        repository_id: str | None = None,
        sort_by: Literal[
            "updated_at",
            "number",
            "scanned_at",
            "latest_event_at",
        ] = "updated_at",
        sort_direction: Literal["asc", "desc"] = "desc",
        status: list[Literal["opened", "closed", "merged"]] | None = Query(
            default=None
        ),
    ):
        """返回扫描器已经建立基线的 MR/PR 最新快照。"""

        query_limit = None if all_records else limit
        total: int | None = None
        effective_page = page
        total_pages: int | None = None
        if page is not None:
            total = await asyncio.to_thread(
                manager.store.count_snapshots,
                repository_id=repository_id,
                status=status,
            )
            total_pages = 1 if all_records else max(1, (total + limit - 1) // limit)
            effective_page = 1 if all_records else min(page, total_pages)
        records = await asyncio.to_thread(
            manager.store.list_snapshots,
            query_limit,
            offset=(
                0
                if all_records or effective_page is None
                else (effective_page - 1) * limit
            ),
            repository_id=repository_id,
            status=status,
            sort_by=sort_by,
            sort_direction=sort_direction,
        )
        provider_map = manager.config.providers
        for record in records:
            provider = provider_map.get(str(record.get("provider") or ""))
            record["latest_event_supported"] = bool(
                provider is not None and provider_class(provider.kind).supports_activities
            )
        if page is None:
            return records
        return {
            "items": records,
            "total": total,
            "page": effective_page,
            "page_size": total if all_records else limit,
            "total_pages": total_pages,
        }

    @app.get("/api/change-request-detail")
    async def change_request_detail(
        repository_id: str,
        number: int = Query(ge=1),
    ):
        """按需返回 MR/PR 当前快照与关联事件摘要。"""

        detail = await asyncio.to_thread(
            manager.store.get_change_request_detail,
            repository_id,
            number,
        )
        if detail is None:
            raise HTTPException(status_code=404, detail="MR/PR 快照不存在")
        provider = manager.config.providers.get(str(detail.get("provider") or ""))
        detail["latest_event_supported"] = bool(
            provider is not None and provider_class(provider.kind).supports_activities
        )
        return detail

    @app.post("/api/change-requests/{repository_id}/{number}/emit-discovered")
    async def emit_discovered(repository_id: str, number: int):
        """为已有快照幂等补发首次发现事件，并唤醒后台处理规则。"""

        snapshot = await asyncio.to_thread(
            manager.store.load_snapshot,
            f"{repository_id}:{number}",
        )
        if snapshot is None:
            raise HTTPException(status_code=404, detail="MR / PR 快照不存在，请先执行扫描")

        event_type = "change_request.discovered"
        already_emitted = await asyncio.to_thread(
            manager.store.has_event_type,
            repository_id,
            number,
            event_type,
        )
        if already_emitted:
            return {"created": False, "reason": "首次发现事件已经存在"}

        event = detect_events(None, snapshot, emit_initial=True)[0]
        inserted = await asyncio.to_thread(manager.store.enqueue_events, [event])
        if inserted:
            runtime.dispatch_events_now()
        return {
            "created": bool(inserted),
            "event_id": event.id,
            "reason": "首次发现事件已补发" if inserted else "首次发现事件已经存在",
        }

    async def create_latest_manual_event(
        repository_id: str, number: int, *, batch_id: str | None = None,
    ):
        """校验目标并创建尚未写入数据库的最新手动事件。"""
        snapshot = await asyncio.to_thread(
            manager.store.load_snapshot,
            f"{repository_id}:{number}",
        )
        if snapshot is None:
            raise HTTPException(status_code=404, detail="MR / PR 快照不存在，请先执行扫描")
        repository = manager.config.repository_map().get(repository_id)
        if repository is None or not repository.enabled:
            raise HTTPException(status_code=409, detail="仓库未启用，不能手动触发事件")
        if snapshot.provider != repository.provider:
            raise HTTPException(status_code=409, detail="仓库平台连接已变更，请重新扫描后触发")
        cursor = await asyncio.to_thread(
            manager.store.load_activity_cursor,
            snapshot.provider,
            repository_id,
            number,
        )
        activity = manager.store._latest_activity_from_cursor(cursor)
        if activity is not None and activity_event_type(activity.type) and not (cursor or {}).get("activity_error"):
            return create_manual_activity_event(snapshot, activity, batch_id=batch_id), "platform"
        source = await asyncio.to_thread(manager.store.load_latest_detected_event, snapshot)
        if source is not None:
            return create_manual_replay_event(source, batch_id=batch_id), "system"
        raise HTTPException(
            status_code=409,
            detail="暂无可触发的平台事件或当前版本的系统检测事件，请先完成一次扫描",
        )

    @app.post(
        "/api/change-requests/{repository_id}/{number}/trigger-latest-event"
    )
    async def trigger_latest_event(repository_id: str, number: int):
        """把平台活动或当前版本的系统检测事件重放到规则引擎。"""

        event, source = await create_latest_manual_event(repository_id, number)
        inserted = await asyncio.to_thread(manager.store.enqueue_events, [event])
        if not inserted:
            raise HTTPException(status_code=409, detail="手动事件未能写入，请重新操作")
        runtime.dispatch_events_now()
        return {
            "created": True,
            "event_id": event.id,
            "event_type": event.type,
            "source": source,
            "source_event_id": event.source_event_id,
            "source_activity_id": event.source_activity_id,
            "source_occurred_at": (
                (event.source_event_occurred_at or event.source_occurred_at).isoformat()
                if event.source_event_occurred_at or event.source_occurred_at
                else None
            ),
            "reason": f"已手动发送 {event.type}",
        }

    @app.post("/api/change-requests/trigger-latest-events")
    async def trigger_latest_events(request: ManualLatestEventBatchRequest):
        """逐项校验最新事件，平台与系统来源共同组成一个手动批次。"""

        results: list[dict[str, Any]] = []
        seen: set[tuple[str, int]] = set()
        batch_id = f"manual:{uuid.uuid4().hex}"
        events: list[ChangeEvent] = []
        for target in request.targets:
            key = (target.repository_id, target.number)
            if key in seen:
                results.append(
                    {
                        "repository_id": target.repository_id,
                        "number": target.number,
                        "created": False,
                        "status_code": 409,
                        "reason": "批量请求中存在重复目标",
                    }
                )
                continue
            seen.add(key)
            try:
                event, source = await create_latest_manual_event(*key, batch_id=batch_id)
            except HTTPException as exc:
                results.append(
                    {
                        "repository_id": target.repository_id,
                        "number": target.number,
                        "created": False,
                        "status_code": exc.status_code,
                        "reason": str(exc.detail),
                    }
                )
                continue

            events.append(event)
            results.append(
                {
                    "repository_id": target.repository_id,
                    "number": target.number,
                    "created": True,
                    "status_code": 200,
                    "event_id": event.id,
                    "event_type": event.type,
                    "source": source,
                    "source_event_id": event.source_event_id,
                    "source_activity_id": event.source_activity_id,
                    "source_occurred_at": (
                        (event.source_event_occurred_at or event.source_occurred_at).isoformat()
                        if event.source_event_occurred_at or event.source_occurred_at
                        else None
                    ),
                    "reason": f"已手动发送 {event.type}",
                }
            )

        created_count = await enqueue_manual_batch(events)
        failed_count = len(results) - created_count
        return {
            "requested": len(request.targets),
            "created": created_count,
            "failed": failed_count,
            "results": results,
            "reason": (
                f"批量手动触发完成：成功 {created_count} 项，失败 {failed_count} 项"
            ),
        }

    static_directory = Path(__file__).parent / "web" / "dist"
    index_file = static_directory / "index.html"
    if static_directory.is_dir():
        assets = static_directory / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        async def frontend(path: str):
            static_root = static_directory.resolve()
            requested = (static_root / path).resolve()
            if path and requested != index_file.resolve() and requested.is_file() and requested.is_relative_to(static_root):
                return FileResponse(requested)
            # 只要求入口重新验证，带内容哈希的脚本和样式仍可使用缓存。
            return FileResponse(index_file, headers={"Cache-Control": "no-cache, must-revalidate"})
    else:
        @app.get("/", include_in_schema=False)
        async def frontend_missing():
            return JSONResponse(
                {"message": "管理 UI 尚未构建，请在 ui 目录运行 npm run build"}
            )

    return app
