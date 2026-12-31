"""临时全局模型的时效、回退、运行快照与原子配置更新。"""

from datetime import UTC, datetime, timedelta

import yaml
from fastapi.testclient import TestClient

from test_model_providers import _write_provider_config
from teamwork_review_agents.config import ModelSelectionConfig, parse_config_data
from teamwork_review_agents.config_manager import ConfigManager
from teamwork_review_agents.model_provider_runtime import resolve_model_plan, resolve_model_selection, resolve_model_snapshot
from teamwork_review_agents.webapp import create_app


def test_temporary_plan_priority_expiration_and_snapshot(tmp_path):
    """到期边界只影响新计划。继承和显式 Agent 的回退顺序、窗口和推理参数各自保留。"""

    path = _write_provider_config(tmp_path)
    raw = yaml.safe_load(path.read_text())
    cutoff = datetime(2030, 1, 1, tzinfo=UTC)
    runtime = raw["runtime"]
    runtime["default_model"].update(model="gpt-a", reasoning_effort="low", context_window_tokens=220000)
    runtime["default_model_fallbacks"] = [
        {"provider": "external-openai", "model": "gpt-b"},
        {"provider": "external-openai", "model": "gpt-c", "reasoning_effort": "high", "context_window_tokens": 180000},
        {"provider": "codex-cli", "model": "gpt-c"},
    ]
    runtime["temporary_model"] = {**runtime["default_model_fallbacks"][1], "expires_at": cutoff.isoformat()}
    config = parse_config_data(raw, path)
    before = cutoff - timedelta(microseconds=1)
    inherited = config.agents["inherited"]
    explicit = config.agents["explicit"]
    inherited.model_fallbacks = explicit.model_fallbacks = [ModelSelectionConfig(model="gpt-agent")]
    frozen = resolve_model_plan(config, inherited, now=before)
    assert [s.model for s in frozen.selections] == ["gpt-c", "gpt-a", "gpt-agent", "gpt-b", "gpt-c"]
    assert frozen.selections[-1].provider_id == "codex-cli"
    assert [s.context_window_tokens for s in frozen.selections[:2]] == [180000, 220000]
    assert [s.reasoning_effort for s in frozen.selections[:2]] == ["high", "low"]
    assert [s.model for s in resolve_model_plan(config, explicit, now=before).selections] == [
        "agent-model", "gpt-agent", "gpt-c", "gpt-a", "gpt-b", "gpt-c",
    ]
    assert [s.model for s in resolve_model_plan(config, inherited, now=cutoff).selections] == [
        "gpt-a", "gpt-agent", "gpt-b", "gpt-c", "gpt-c",
    ]
    # 模拟解析运行快照之前临时项已被移除。
    config.runtime.temporary_model = None
    snapshot = resolve_model_snapshot(config, inherited, plan=frozen)
    assert snapshot["model_source"] == "temporary_global"
    assert snapshot["temporary_model_expires_at"] == cutoff.isoformat()
    assert [s["model"] for s in snapshot["fallback_plan"]] == [s.model for s in frozen.selections]
    assert resolve_model_selection(config, inherited).model == "gpt-a"


def test_temporary_model_api_and_restart(tmp_path):
    """相对时长只在保存时换算一次，支持延长、修改和立即结束，配置版本冲突不能覆盖。"""

    path = _write_provider_config(tmp_path)
    route = "/api/config/temporary-model"
    with TestClient(create_app(path, start_scheduler=False)) as client:
        original = client.get("/api/config").json()
        selection = {"provider": "external-openai", "model": "gpt-custom", "reasoning_effort": "high"}
        now = datetime.now(UTC)
        saved = client.put(route, json={"revision": original["revision"], "action": "set",
                                        "selection": selection, "duration_hours": 48})
        assert saved.status_code == 200, saved.text
        data = saved.json()
        temporary = data["document"]["runtime"]["temporary_model"]
        cutoff = datetime.fromisoformat(temporary["expires_at"])
        assert now + timedelta(days=2) <= cutoff <= datetime.now(UTC) + timedelta(days=2)
        restarted = ConfigManager(path)
        assert restarted.config.runtime.temporary_model.expires_at == cutoff
        assert resolve_model_selection(restarted.config, restarted.config.agents["inherited"]).model == "gpt-custom"
        assert client.put(route, json={"revision": original["revision"], "action": "end"}).status_code == 409
        data = client.put(route, json={"revision": data["revision"], "action": "extend", "duration_hours": 3}).json()
        extended = data["document"]["runtime"]["temporary_model"]
        assert datetime.fromisoformat(extended["expires_at"]) == cutoff + timedelta(hours=3)
        # 指定带时区的绝对时间，留空模型时应使用该 Provider 的默认值。
        data = client.put(route, json={"revision": data["revision"], "action": "set",
                                      "selection": {"provider": "external-openai"},
                                      "expires_at": "2099-01-01T12:00:00+08:00"}).json()
        assert data["document"]["runtime"]["temporary_model"]["expires_at"] == "2099-01-01T04:00:00+00:00"
        config = ConfigManager(path).config
        assert resolve_model_selection(config, config.agents["inherited"]).model == "provider-model"
        ended = client.put(route, json={"revision": data["revision"], "action": "end"}).json()
        assert ended["document"]["runtime"] == original["document"]["runtime"]


def test_invalid_and_expired_temporary_models(tmp_path):
    """拒绝无效时长、过期时间、无时区时间和无效节点。到期后不自动续期。"""

    path = _write_provider_config(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw["runtime"]["temporary_model"] = {
        "provider": "external-openai", "model": "expired", "expires_at": "2000-01-01T00:00:00Z",
    }
    path.write_text(yaml.safe_dump(raw))
    config = ConfigManager(path).config
    assert resolve_model_selection(config, config.agents["inherited"]).model == "global-model"
    with TestClient(create_app(path, start_scheduler=False)) as client:
        base = {"action": "set", "revision": config.revision, "selection": {"provider": "codex-cli"}}
        for patch in [
            {"duration_hours": 0}, {"duration_hours": -1}, {"duration_hours": True},
            {"expires_at": "2000-01-01T00:00:00Z"}, {"expires_at": "2099-01-01T00:00"},
            {"duration_hours": 2, "expires_at": "2099-01-01T00:00:00Z"},
            {"duration_hours": 1, "selection": {"provider": "missing"}},
            {"duration_hours": 1, "selection": {"provider": "codex-cli", "context_window_tokens": 2048}},
            {"action": "extend", "duration_hours": 1, "selection": None},
        ]:
            result = client.put("/api/config/temporary-model", json=base | patch)
            assert result.status_code == 422, result.text
        assert client.get("/api/config").json()["revision"] == config.revision


def test_temporary_provider_disabled_and_deleted(tmp_path):
    """停用临时 Provider 时使用常驻模型，删除 Provider 时同步移除引用。"""

    path = _write_provider_config(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw["runtime"]["default_model"] = {"provider": "codex-cli", "model": "stable"}
    raw["runtime"]["temporary_model"] = {
        "provider": "external-openai", "model": "test", "expires_at": "2099-01-01T00:00:00Z",
    }
    raw["model_providers"]["external-openai"]["enabled"] = False
    path.write_text(yaml.safe_dump(raw))
    manager = ConfigManager(path)
    assert resolve_model_plan(manager.config, manager.config.agents["inherited"]).primary.model == "stable"
    saved = manager.delete_model_provider(expected_revision=manager.config.revision, provider_id="external-openai")
    assert saved.runtime.temporary_model is None
    assert saved.runtime.default_model.model == "stable"
