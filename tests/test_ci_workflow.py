"""TRA 自身的工作流不依赖真实 GitHub 凭据即可验证。"""

import runpy
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"


def test_duplicate_push_requires_same_open_pull_and_workflow():
    """没有对应 PR 实际运行证据时，推送必须照常测试。"""

    covered = runpy.run_path(str(SCRIPTS / "duplicate_push.py"))["covered"]
    project = {"full_name": "org/repo"}
    pull = {"state": "open", "number": 7, "head": {"repo": project, "ref": "feature/a", "sha": "current"}}
    push = {"created_at": "2026-12-30T10:30:01Z"}
    run = dict(head_repository=project, head_branch="feature/a", head_sha="current", event="pull_request",
               conclusion=None, created_at="2026-12-30T10:30:00Z", pull_requests=[{"number": 7}])

    def api(path, **params):
        """模拟 GitHub 三个只读接口。"""

        if path.endswith("/pulls"):
            assert params["head"] == "org:feature/a"
            return [pull]
        if path.endswith("/runs/123"):
            return push
        assert params == {"event": "pull_request", "head_sha": "current"}
        return {"workflow_runs": [run]}

    args = ("org/repo", "feature/a", "current", "123", api)
    assert covered(*args)
    for key, value in [("head_repository", {"full_name": "fork/repo"}), ("head_branch", "other"),
                       ("head_sha", "old"), ("conclusion", "cancelled"), ("pull_requests", []),
                       ("created_at", "2026-12-29T10:30:00Z")]:
        before = run[key]
        run[key] = value
        assert not covered(*args)
        run[key] = before
    pull["state"] = "closed"
    assert not covered(*args)


def test_parallel_collection_and_failure(tmp_path):
    """测试分组并集与退出码，真实验证第二个文件失败时不能被另一组的成功掩盖。"""

    script = SCRIPTS / "parallel_pytest.py"
    verify = runpy.run_path(str(script))["verify"]
    first = {"all": ["a", "b"], "selected": ["a"]}
    second = {"all": ["a", "b"], "selected": ["b"]}
    assert verify(first, second)
    assert not verify(first, {**second, "selected": ["a"]})
    assert not verify(first, {**second, "selected": []})
    assert not verify(first, {**second, "all": ["b"]})
    for i in (0, 1):
        (tmp_path / f"test_{i}.py").write_text(f"def test_case():\n    assert {i} == 0\n")
    failed = subprocess.run([sys.executable, str(script)], cwd=tmp_path, capture_output=True, timeout=45)
    assert failed.returncode == 1 and b"1 failed" in failed.stdout and b"1 passed" in failed.stdout


@pytest.mark.parametrize("name", ["windows", "posix"])
def test_workflow_keeps_existing_gate(name):
    """两个平台均使用同机分组，PR、默认分支、标签与手动运行不依赖探测成功。"""

    workflow = yaml.safe_load((ROOT / ".github/workflows/cross-platform.yml").read_text())
    assert set(workflow["on"]) == {"push", "pull_request", "workflow_dispatch"}
    assert "github.event.repository.default_branch" in workflow["jobs"]["push_guard"]["if"]
    job = workflow["jobs"][name]
    assert job["needs"] == "push_guard" and "!cancelled()" in job["if"]
    command = next(step["run"] for step in job["steps"] if "parallel_pytest.py" in step.get("run", ""))
    if name == "windows":
        assert "tests/test_process_manager.py" in command and "faulthandler_timeout" in command
    else:
        assert command == "python .github/scripts/parallel_pytest.py"
