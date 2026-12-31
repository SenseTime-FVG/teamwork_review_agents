"""仅在已经存在对应的 PR 工作流时省去开发分支的重复推送检查。"""

import json
import os
import subprocess
from datetime import datetime


def query(path, **params):
    """查询字段按普通字符串传入，不将分支名拼接成命令或查询表达式。"""

    command = ["gh", "api", "--method", "GET", path]
    for key, value in params.items():
        command.extend(["--raw-field", f"{key}={value}"])
    return json.loads(subprocess.check_output(command, timeout=15))


def covered(repo, branch, sha, run_id, api=query):
    """要求同仓库、同分支、同提交，且 PR 运行属于本次推送，避免复用旧的同 SHA 运行。"""

    path = f"repos/{repo}"
    pulls = api(f"{path}/pulls", state="open", head=f"{repo.split('/')[0]}:{branch}")
    numbers = {
        pr["number"] for pr in pulls
        if pr["head"]["repo"]["full_name"] == repo and pr["head"]["ref"] == branch
        and pr["head"]["sha"] == sha and pr["state"] == "open"
    }
    if not numbers:
        return False
    push = api(f"{path}/actions/runs/{run_id}")
    runs = api(f"{path}/actions/workflows/cross-platform.yml/runs", event="pull_request", head_sha=sha)
    for run in runs["workflow_runs"]:
        if (run["head_repository"]["full_name"] != repo or run["head_branch"] != branch
                or run["head_sha"] != sha or run["event"] != "pull_request"
                or run["conclusion"] in {"cancelled", "skipped", "stale", "action_required"}):
            continue
        # 同一 SHA 再次推送时，过往的工作流不能代替本次验证。
        delta = datetime.fromisoformat(run["created_at"]) - datetime.fromisoformat(push["created_at"])
        if abs(delta.total_seconds()) <= 60 and any(pr["number"] in numbers for pr in run["pull_requests"]):
            return True
    return False


if __name__ == "__main__":
    try:
        skip = covered(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REF_NAME"],
                       os.environ["GITHUB_SHA"], os.environ["GITHUB_RUN_ID"])
    except (OSError, TypeError, ValueError, LookupError, subprocess.SubprocessError) as exc:
        print(f"无法确认重复检查，保留推送测试（{type(exc).__name__}）。")
        skip = False
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as result:
        print(f"duplicate={str(skip).lower()}", file=result)
