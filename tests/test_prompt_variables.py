"""Agent 编辑页只识别外部模板变量，不渲染内容或改变配置。"""

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from teamwork_review_agents.environment import prompt_variable_names, runtime_variables
from teamwork_review_agents.events import detect_events
from teamwork_review_agents.models import ScheduledRunContext
from teamwork_review_agents.prompt_files import MAX_PROMPT_FILE_BYTES
from teamwork_review_agents.webapp import create_app


def test_general_review_variables() -> None:
    """审核开关虽只用于条件判断，语言回退虽是过滤器参数，也都应可配置。"""

    template = Path(__file__).resolve().parents[1] / "prompts" / "general-review.md"
    assert prompt_variable_names(template.read_text(encoding="utf-8")) == [
        "GENERAL_REVIEWER_LANGUAGE", "LANGUAGE", "REVIEW_AUTO_MERGE",
        "REVIEW_SKILLS", "REVIEW_DESIGN_DOC_DIR", "REVIEW_CHANGE_HISTORY_DIR",
    ]


def test_prompt_variable_scopes() -> None:
    """兼容旧语法，忽略局部名、纯文本、注释、非法变量名及重复引用。"""

    template = (
        "EXAMPLE {# {{ IGNORE }} #} {% raw %}{{ RAW }}{% endraw %}"
        "${{ LEGACY }} {% set local = SOURCE %}{{ local }}"
        "{% for item in ITEMS %}{{ loop.index }}{{ item }}{% endfor %}"
        "{% macro show(arg) %}{{ arg }}{{ EXTRA }}{% endmacro %}{{ show(VALUE) }}"
        "{% if ENABLED | as_bool %}{{ LEGACY }}{% else %}{{ OTHER }}{% endif %}"
        "{{ _invalid }}{{ 中文 }}{{ 'TEXT' }}"
    )
    assert prompt_variable_names(template) == [
        "LEGACY", "SOURCE", "ITEMS", "EXTRA", "VALUE", "ENABLED", "OTHER",
    ]


def test_excludes_runtime_names(configured_app_factory, snapshot_factory) -> None:
    """用实际注入的两类运行变量校验排除范围，避免遗漏新增的系统变量。"""

    repository = configured_app_factory().repositories[0]
    snapshot = snapshot_factory()
    event = detect_events(None, snapshot, emit_initial=True)[0]
    schedule = ScheduledRunContext(
        rule_name="daily", occurrence_id="one", repository_id=repository.id,
        scheduled_at=snapshot.updated_at, created_at=snapshot.updated_at,
    )
    names = runtime_variables(repository, event, "review").keys() | runtime_variables(
        repository, None, "scheduled", schedule=schedule,
    ).keys()
    template = "".join("{{ " + name + " }}" for name in names)
    assert prompt_variable_names(template + "{{ MR_CUSTOM }}") == ["MR_CUSTOM"]


def test_variables_api_is_read_only(tmp_path, monkeypatch) -> None:
    """内联、导入、同路径修改及已配置的外部文件只返回名称。"""

    config = tmp_path / "config.yaml"
    external = tmp_path / "review.md"
    external.write_text("私有正文 {{ CHOICE }}", encoding="utf-8")
    config.write_text(yaml.safe_dump({
        "database": {"path": str(tmp_path / "state.db")},
        "web": {"admin_token_env": "TEST_ADMIN_TOKEN"},
        "agents": {"review": {"prompt_file": "review.md"}},
        "environment": {"global": {"CHOICE": "全局值"}},
    }), encoding="utf-8")
    original = config.read_bytes()
    monkeypatch.setenv("TEST_ADMIN_TOKEN", "test-only")
    endpoint = "/api/prompts/variables"
    with TestClient(create_app(config, start_scheduler=False)) as client:
        assert client.post(endpoint, json={"template": "{{ A }}"}).status_code == 401
        client.headers["X-Admin-Token"] = "test-only"
        assert client.post(endpoint, json={"prompt_file": "review.md"}).json() == {"names": ["CHOICE"]}
        assert client.post(endpoint, json={"template": "{{ A }}{{ MR_NUMBER }}"}).json() == {"names": ["A"]}
        assert client.post(endpoint, json={"template": ""}).json() == {"names": []}
        imported = client.post("/api/prompt-files/import", files={
            "file": ("入口.md", b"{{ FIRST }}", "text/markdown"),
        }).json()
        body = {"prompt_file": imported["path"]}
        assert client.post(endpoint, json=body).json() == {"names": ["FIRST"]}
        (tmp_path / imported["path"]).write_text("{{ SECOND }}", encoding="utf-8")
        assert client.post(endpoint, json=body).json() == {"names": ["SECOND"]}
    assert config.read_bytes() == original


def test_variables_api_errors(tmp_path, configured_app_factory) -> None:
    """识别失败不回传正文，不读取任意外部路径或超限文件。"""

    config = configured_app_factory()
    directory = tmp_path / "prompts"
    directory.mkdir()
    outside = tmp_path / "other.md"
    outside.write_text("{{ OTHER }}", encoding="utf-8")
    (directory / "large.txt").write_bytes(b"x" * (MAX_PROMPT_FILE_BYTES + 1))
    (directory / "bad.md").write_bytes(b"\xff")
    with TestClient(create_app(config.config_path, start_scheduler=False)) as client:
        for body in (
            {}, {"template": "", "prompt_file": "other.md"},
            {"template": "{% if PRIVATE %}"}, {"template": "{{ A | PRIVATE }}"},
            {"prompt_file": "prompts/../other.md"}, {"prompt_file": str(outside)},
            {"prompt_file": "prompts/missing.md"}, {"prompt_file": "prompts/bad.md"},
            {"prompt_file": "prompts/large.txt"},
        ):
            result = client.post("/api/prompts/variables", json=body)
            assert result.status_code == 422
            assert "PRIVATE" not in result.text


def test_variables_api_rejects_external_link(tmp_path, configured_app_factory) -> None:
    """受管目录内的链接不应扩大允许读取的范围。"""

    config = configured_app_factory()
    directory = tmp_path / "prompts"
    directory.mkdir()
    outside = tmp_path / "other.md"
    outside.write_text("{{ OTHER }}", encoding="utf-8")
    try:
        (directory / "link.md").symlink_to(outside)
    except OSError:
        pytest.skip("当前环境不允许创建符号链接")
    with TestClient(create_app(config.config_path, start_scheduler=False)) as client:
        result = client.post("/api/prompts/variables", json={"prompt_file": "prompts/link.md"})
        assert result.status_code == 422
