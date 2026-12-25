"""按源版本代次托管顶层评论的行为测试。"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from teamwork_review_agents.config import EnvironmentVariable
from teamwork_review_agents.events import (
    create_manual_replay_event,
    detect_events,
    detect_target_branch_event,
)
from teamwork_review_agents.managed_comments import ManagedCommentService, comment_body_byte_limit
from teamwork_review_agents.models import InvocationContext
from teamwork_review_agents.state import StateStore


def test_legacy_preflight_comment_is_migrated_only_once(tmp_path) -> None:
    """旧失败评论迁移后不得因后续重启而复活已删除的映射。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    store.save_preflight_failure_comment(
        repository_id="demo",
        number=7,
        status_context="teamwork/local-ci",
        remote_comment_id="legacy-101",
        head_sha="a" * 40,
        content_hash="legacy-hash",
    )

    store.initialize()
    migrated = store.get_managed_comment(
        repository_id="demo",
        number=7,
        namespace="preflight",
        slot="teamwork/local-ci",
        source_generation=1,
    )
    assert migrated is not None
    assert migrated["remote_comment_id"] == "legacy-101"
    assert store.get_preflight_failure_comment("demo", 7) is None

    store.delete_managed_comment(
        repository_id="demo",
        number=7,
        namespace="preflight",
        slot="teamwork/local-ci",
        source_generation=1,
    )
    store.initialize()
    assert store.get_managed_comment(
        repository_id="demo",
        number=7,
        namespace="preflight",
        slot="teamwork/local-ci",
        source_generation=1,
    ) is None


def test_source_generation_is_monotonic_and_ignores_target_only_changes(
    tmp_path,
    snapshot_factory,
) -> None:
    """目标分支变化应复用代次，源分支变化和回退都必须推进代次。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    first = snapshot_factory(head_sha="a" * 40, target_head_sha="1" * 40)
    initial_event = detect_events(None, first, emit_initial=True)[0]
    store.save_snapshot_and_events(first, [initial_event])

    target_changed = snapshot_factory(
        head_sha="a" * 40,
        target_head_sha="2" * 40,
    )
    target_event = detect_target_branch_event(
        first,
        target_changed,
        batch_id="target-change",
        occurred_at=target_changed.updated_at,
    )[0]
    store.save_snapshot_and_events(target_changed, [target_event])
    assert store.source_generation("demo", 7) == 1

    source_changed = snapshot_factory(
        head_sha="b" * 40,
        target_head_sha="2" * 40,
    )
    source_events = detect_events(target_changed, source_changed)
    store.save_snapshot_and_events(source_changed, source_events)
    assert store.source_generation("demo", 7) == 2

    source_returned = snapshot_factory(
        head_sha="a" * 40,
        target_head_sha="2" * 40,
    )
    returned_events = detect_events(source_changed, source_returned)
    store.save_snapshot_and_events(source_returned, returned_events)
    assert store.source_generation("demo", 7) == 3

    with store.connect() as connection:
        generations = [
            int(row["generation"])
            for row in connection.execute(
                """
                SELECT json_extract(payload, '$.source_generation') AS generation
                FROM event_inbox
                WHERE repository_id = 'demo' AND number = 7
                ORDER BY created_at ASC
                """
            ).fetchall()
        ]
    assert 1 in generations
    assert 2 in generations
    assert 3 in generations


async def test_managed_comment_updates_appends_and_recreates_deleted_comment(
    tmp_path,
    snapshot_factory,
    configured_app_factory,
    monkeypatch,
) -> None:
    """同代次应更新，下一代应创建，远端删除后下次发布应重建。"""

    config = configured_app_factory()
    config.repositories[0].environment["GITHUB_TOKEN"] = EnvironmentVariable(
        value="repository-provider-token",
    )
    agent = config.agents["security-reviewer"]
    agent.managed_comment = True
    agent.managed_comment_slot = "stable-review-slot"
    agent.write_scopes = ["change_request"]
    store = StateStore(config.database.path)
    store.initialize()
    comments: dict[str, str] = {}
    created: list[str] = []
    updated: list[str] = []
    provider_tokens: list[str] = []

    class FakeProvider:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def create_change_request_comment(
            self,
            _repository,
            _number,
            body,
        ):
            comment_id = str(len(created) + 1)
            created.append(comment_id)
            comments[comment_id] = body
            return comment_id

        async def update_change_request_comment(
            self,
            _repository,
            comment_id,
            body,
            **_kwargs,
        ):
            if comment_id not in comments:
                return False
            comments[comment_id] = body
            updated.append(comment_id)
            return True

    def fake_create_provider(*_args, token: str, **_kwargs):
        provider_tokens.append(token)
        return FakeProvider()

    monkeypatch.setattr(
        "teamwork_review_agents.managed_comments.create_provider",
        fake_create_provider,
    )
    monkeypatch.setenv("GITHUB_TOKEN", "provider-token")
    service = ManagedCommentService(config, store)
    snapshot = snapshot_factory(provider="github-main", repository_id="demo")
    event = detect_events(None, snapshot, emit_initial=True)[0].model_copy(
        update={"source_generation": 1}
    )
    context = InvocationContext(
        config_path=str(config.config_path),
        current_agent="security-reviewer",
        run_id="run-one",
        root_run_id="run-one",
        event=event,
    )

    first = await service.publish_agent_comment(context, "第一次审核")
    second = await service.publish_agent_comment(context, "更新后的审核")
    unchanged = await service.publish_agent_comment(context, "更新后的审核")
    assert first["action"] == "created"
    assert second["action"] == "updated"
    assert unchanged["action"] == "unchanged"
    assert created == ["1"]
    assert updated == ["1", "1"]

    next_context = context.model_copy(
        update={
            "event": event.model_copy(update={"source_generation": 2}),
        }
    )
    appended = await service.publish_agent_comment(next_context, "新提交审核")
    assert appended["action"] == "created"
    assert created == ["1", "2"]

    del comments["2"]
    recreated = await service.publish_agent_comment(next_context, "新提交审核")
    assert recreated["action"] == "recreated"
    assert created == ["1", "2", "3"]
    assert provider_tokens
    assert set(provider_tokens) == {"repository-provider-token"}


@pytest.mark.parametrize(
    ("provider", "expected_ids", "expected_updates"),
    [
        ("gitlab-main", ["1", "2", "2", "3", "2", "2", "1"], ["2", "2", "2", "1"]),
        ("github-main", ["1"] * 7, ["1"] * 6),
    ],
)
async def test_approval_comment_keeps_gitlab_activity_history(
    provider, expected_ids, expected_updates,
    configured_app_factory, snapshot_factory, monkeypatch,
) -> None:
    """GitLab 审批活动各发一条，同事件重试及多级重放只更新自己的评论。"""

    config = configured_app_factory()
    config.repositories[0].provider = provider
    monkeypatch.setenv(config.providers[provider].token_env, "provider-token")
    agent = config.agents["security-reviewer"]
    agent.managed_comment = True
    agent.managed_comment_slot = "stable-review-slot"
    agent.write_scopes = ["change_request"]
    store = StateStore(config.database.path)
    store.initialize()
    remote = AsyncMock()
    remote.__aenter__.return_value = remote
    remote.create_change_request_comment.side_effect = ["1", "2", "3"]
    remote.update_change_request_comment.return_value = True
    monkeypatch.setattr(
        "teamwork_review_agents.managed_comments.create_provider", lambda *a, **kw: remote,
    )

    initial = snapshot_factory(provider=provider)
    approved = initial.model_copy(
        update={"approvals": 1, "updated_at": initial.updated_at + timedelta(minutes=1)},
    )
    revoked = initial.model_copy(
        update={"updated_at": initial.updated_at + timedelta(minutes=2)},
    )

    def save_event(old, new, event_type):
        """使用扫描器产生并持久化的事件，保留数据库固化的源代次。"""

        events = detect_events(old, new, emit_initial=True)
        store.save_snapshot_and_events(new, events)
        event_id = next(event.id for event in events if event.type == event_type)
        return store.load_event(event_id)

    opened = save_event(None, initial, "change_request.discovered")
    approval = save_event(initial, approved, "change_request.approvals_changed")
    revocation = save_event(approved, revoked, "change_request.approvals_changed")
    replay = create_manual_replay_event(approval)
    replay_again = create_manual_replay_event(replay)
    assert store.enqueue_events([replay, replay_again]) == 2
    context = InvocationContext(
        config_path=str(config.config_path),
        current_agent="security-reviewer",
        run_id="run-one",
        root_run_id="run-one",
        event=opened,
    )
    service = ManagedCommentService(config, store)
    results = []
    for index, event in enumerate(
        [opened, approval, approval, revocation, replay, replay_again, opened],
    ):
        result = await service.publish_agent_comment(
            context.model_copy(update={"event": event}), f"审核结果 {index}",
        )
        assert result["source_generation"] == 1
        results.append(result["comment_id"])

    assert results == expected_ids
    assert remote.create_change_request_comment.await_count == len(set(expected_ids))
    assert [
        call.args[1] for call in remote.update_change_request_comment.await_args_list
    ] == expected_updates


@pytest.mark.parametrize("provider", ["github-main", "gitlab-main"])
@pytest.mark.parametrize(
    ("language", "prefix", "unknown_model"),
    [
        ("zh", "模型：", "Codex 账号默认（未记录具体模型）"),
        ("en", "Model: ", "Codex account default (model not recorded)"),
        (
            "bilingual", "模型 / Model: ",
            "Codex 账号默认（未记录具体模型） / Codex account default (model not recorded)",
        ),
    ],
)
async def test_agent_comment_model_signature_uses_persisted_run_snapshot(
    snapshot_factory,
    configured_app_factory,
    monkeypatch,
    provider,
    language,
    prefix,
    unknown_model,
) -> None:
    """两个平台的签名只展示模型首段和推理强度，运行快照保留完整路由。"""

    config = configured_app_factory()
    config.repositories[0].provider = provider
    monkeypatch.setenv(config.providers[provider].token_env, "provider-token")
    agent = config.agents["security-reviewer"]
    agent.managed_comment = True
    agent.managed_comment_model_signature = True
    agent.managed_comment_model_signature_language = language
    agent.managed_comment_slot = "stable-review-slot"
    agent.write_scopes = ["change_request"]
    store = StateStore(config.database.path)
    store.initialize()
    snapshots = {
        "run-codex": {
            "model": "gpt-6.2-sol/vendor-a/channel-1",
            "reasoning_effort": "high",
        },
        "run-fallback": {
            "model": "gpt-6.1-terra/vendor-b/channel-2",
            "reasoning_effort": "xhigh",
        },
        "run-deepseek": {
            "model": "deepseek-v4-pro",
            "reasoning_effort": None,
        },
        "run-default": None,
    }
    monkeypatch.setattr(
        store,
        "get_run",
        lambda run_id: {"model_snapshot": snapshots[run_id]},
    )
    # 在平台接口处拦截，检查创建和后续更新实际收到的正文。
    remote = AsyncMock()
    remote.__aenter__.return_value = remote
    remote.create_change_request_comment.return_value = "1"
    remote.update_change_request_comment.return_value = True
    monkeypatch.setattr(
        "teamwork_review_agents.managed_comments.create_provider", lambda *a, **kw: remote,
    )

    service = ManagedCommentService(config, store)
    snapshot = snapshot_factory(provider=provider, repository_id="demo")
    event = detect_events(None, snapshot, emit_initial=True)[0].model_copy(
        update={"source_generation": 1}
    )
    context = InvocationContext(
        config_path=str(config.config_path),
        current_agent="security-reviewer",
        run_id="run-codex",
        root_run_id="run-codex",
        event=event,
    )

    await service.publish_agent_comment(context, "Codex 审核结果")
    await service.publish_agent_comment(
        context.model_copy(update={"run_id": "run-fallback"}),
        "备用模型审核结果",
    )
    await service.publish_agent_comment(
        context.model_copy(update={"run_id": "run-deepseek"}),
        "DeepSeek 审核结果",
    )
    await service.publish_agent_comment(
        context.model_copy(update={"run_id": "run-default"}),
        "默认模型审核结果",
    )
    agent.managed_comment_model_signature = False
    await service.publish_agent_comment(context, "不附加签名")

    remote.create_change_request_comment.assert_awaited_once()
    assert remote.create_change_request_comment.await_args.args[2] == (
        f"Codex 审核结果\n\n---\n_{prefix}`gpt-6.2-sol (high)`_"
    )
    assert [call.args[2] for call in remote.update_change_request_comment.await_args_list] == [
        f"备用模型审核结果\n\n---\n_{prefix}`gpt-6.1-terra (xhigh)`_",
        f"DeepSeek 审核结果\n\n---\n_{prefix}`deepseek-v4-pro`_",
        f"默认模型审核结果\n\n---\n_{prefix}`{unknown_model}`_",
        "不附加签名",
    ]
    assert snapshots["run-codex"]["model"] == "gpt-6.2-sol/vendor-a/channel-1"
    assert agent.managed_comment_model_signature_language == language


def test_model_signature_uses_only_first_segment() -> None:
    """首段缺失时不能将供应商作为模型名，无推理强度时也要隐藏路由。"""

    signature = ManagedCommentService._format_model_signature
    assert signature({"model": " deepseek-v4-pro /vendor/channel"}) == "deepseek-v4-pro"
    assert signature({"model": "/vendor/channel", "reasoning_effort": "high"}) == signature(None)


@pytest.mark.parametrize("language", ["zh", "en", "bilingual"])
def test_model_signature_normalizes_untrusted_snapshot_text(language) -> None:
    """模型快照中的空白和反引号不能破坏签名 Markdown。"""

    signature = ManagedCommentService._format_model_signature(
        {
            "model": "custom`model\nnext",
            "reasoning_effort": " very high ",
        },
        language=language,
    )
    assert signature == "customˋmodel next (very high)"


@pytest.mark.parametrize("language", ["zh", "en", "bilingual"])
@pytest.mark.parametrize("provider_kind", ["github", "gitlab"])
async def test_model_signature_counts_toward_comment_size_limit(
    snapshot_factory,
    configured_app_factory,
    monkeypatch,
    language,
    provider_kind,
) -> None:
    """签名计入各平台最终预算，GitHub 的 240 KiB 不能扩大 GitLab 限制。"""

    config = configured_app_factory()
    config.providers["github-main"].kind = provider_kind
    agent = config.agents["security-reviewer"]
    agent.managed_comment = True
    agent.managed_comment_model_signature = True
    agent.managed_comment_model_signature_language = language
    agent.managed_comment_slot = "stable-review-slot"
    agent.write_scopes = ["change_request"]
    store = StateStore(config.database.path)
    store.initialize()
    monkeypatch.setattr(
        store,
        "get_run",
        lambda _run_id: {
            "model_snapshot": {
                "model": "gpt-5.6-sol",
                "reasoning_effort": "high",
            }
        },
    )
    service = ManagedCommentService(config, store)
    snapshot = snapshot_factory(provider="github-main", repository_id="demo")
    event = detect_events(None, snapshot, emit_initial=True)[0].model_copy(
        update={"source_generation": 1}
    )
    context = InvocationContext(
        config_path=str(config.config_path),
        current_agent="security-reviewer",
        run_id="run-limit",
        root_run_id="run-limit",
        event=event,
    )

    budget = comment_body_byte_limit(provider_kind)
    with pytest.raises(ValueError, match=f"不能超过 {budget // 1024} KiB"):
        await service.publish_agent_comment(context, "x" * budget)
