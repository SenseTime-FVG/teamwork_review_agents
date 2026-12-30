"""审核状态取证仅使用本轮 PR 的可信提交，模拟 GitHub 响应，不访问真实平台。"""

from types import SimpleNamespace

import pytest

from teamwork_review_agents.events import detect_events
from teamwork_review_agents.providers import BaseProvider, ProviderError
from teamwork_review_agents.review_materials import platform_facts


HEAD = "a" * 40
MERGE = "b" * 40
QUEUE = "c" * 40


@pytest.fixture
def review(configured_app_factory, snapshot_factory, monkeypatch):
    """复用生产审核入口，源提交默认成功，目标引用已向前推进。"""

    config = configured_app_factory()
    repo = config.repositories[0]
    change = detect_events(None, snapshot_factory(provider=repo.provider, head_sha=HEAD), emit_initial=True)[0]
    detail = {
        "number": 7, "state": "open", "title": "测试", "head": {"sha": HEAD},
        "base": {"ref": "main", "sha": "e" * 40}, "merge_commit_sha": MERGE, "mergeable": True,
    }
    refs = {
        "number": 7, "headRefOid": HEAD, "potentialMergeCommit": {"oid": MERGE},
        "isInMergeQueue": True, "mergeQueueEntry": {"headCommit": {"oid": QUEUE}},
    }
    replies = {
        (HEAD, "status"): {"sha": HEAD, "state": "success", "total_count": 1},
    }
    calls = []

    async def post_json(self, path, payload):
        """只允许按固定仓库和编号查询合并队列。"""

        assert path == "graphql" and "mutation" not in payload["query"]
        assert "mergeQueueEntry" in payload["query"] and "headRefOid" in payload["query"]
        assert payload["variables"]["number"] == 7
        if not refs:
            return {"errors": [{"message": "不可信正文"}]}
        return {"data": {"repository": {"pullRequest": refs}}}

    async def get_json(self, path, **kwargs):
        """仅记录固定提交上的检查请求，不允许遍历全仓工作流或历史评论。"""

        if path.endswith("/pulls/7"):
            return detail
        if path.endswith("/git/ref/heads/main"):
            return {"object": {"sha": "d" * 40}}
        sha, kind = path.split("/")[-2:]
        calls.append((sha, kind))
        value = replies.get((sha, kind))
        if isinstance(value, Exception):
            raise value
        if value is not None:
            return value
        if kind == "status":
            return {"total_count": 0, "sha": sha, "state": "pending"}
        return {kind.replace("-", "_"): [], "total_count": 0}

    async def read():
        """检查结果只返回状态和数量，不能携带检查或平台正文。"""

        facts = await platform_facts(config, repo, change, {"GITHUB_TOKEN": "fake-token"})
        assert facts["target_sha"] == "d" * 40
        assert "不可信正文" not in str(facts)
        return facts["ci"]

    monkeypatch.setattr(BaseProvider, "post_json", post_json)
    monkeypatch.setattr(BaseProvider, "get_json", get_json)
    return SimpleNamespace(detail=detail, refs=refs, replies=replies, read=read, calls=calls)


@pytest.mark.parametrize("field", ["head", "base"])
async def test_missing_review_ref_is_retryable(review, field):
    """详情缺少引用不能判为换版，恢复后仍可复核同一提交。"""

    original = review.detail.pop(field)
    with pytest.raises(ValueError, match="无法核实审核版本"):
        await review.read()
    review.detail[field] = original
    assert (await review.read())["status"] == "success"


@pytest.mark.parametrize("sha,kind", [(MERGE, "check-runs"), (QUEUE, "check-suites"), (QUEUE, "status")])
async def test_review_includes_merge_and_queue_failures(review, sha, kind):
    """源提交成功时，合并检查、队列套件或提交状态的有效失败都须优先。"""

    if kind == "status":
        reply = {"total_count": 1, "sha": sha, "state": "failure"}
    else:
        reply = {"total_count": 1, kind.replace("-", "_"): [{
            "head_sha": sha, "name": "不可信正文", "status": "completed", "conclusion": "failure",
            "pull_requests": [{"number": 7, "head": {"sha": HEAD}, "base": {"sha": "e" * 40}}],
        }]}
    review.replies[sha, kind] = reply
    assert (await review.read())["status"] == "failure"
    assert len(set(review.calls)) == len(review.calls) == 9


@pytest.mark.parametrize("fault", ["queue", "permission", "page", "wrong_sha", "malformed", "unrelated"])
async def test_review_partial_evidence_cannot_turn_green(review, fault):
    """关联不明、缺权限和分页不完整都不能复用源提交的绿色状态。"""

    if fault == "queue":
        review.refs["mergeQueueEntry"] = None
    elif fault == "permission":
        review.replies[QUEUE, "status"] = ProviderError("无法读取队列状态")
    elif fault == "page":
        review.replies[MERGE, "check-runs"] = {"total_count": 1, "check_runs": []}
    elif fault == "wrong_sha":
        review.replies[MERGE, "status"] = {"total_count": 1, "sha": HEAD, "state": "success"}
    elif fault == "malformed":
        review.refs["mergeQueueEntry"] = {"headCommit": {"oid": "../another-repo"}}
    else:
        review.refs["number"] = 8
    assert (await review.read())["status"] == "unknown"
    assert all(sha in {HEAD, MERGE, QUEUE} for sha, _ in review.calls)


async def test_review_valid_failure_survives_other_endpoint_error(review):
    """一个接口不可读不能抹去其他接口已经证实的失败。"""

    review.replies[MERGE, "status"] = {"total_count": 1, "sha": MERGE, "state": "error"}
    review.replies[QUEUE, "check-runs"] = ProviderError("读取失败")
    assert (await review.read())["status"] == "failure"


async def test_review_changed_source_never_uses_new_queue(review):
    """两次平台查询之间源提交已改变，不能用新队列的失败判断旧版本。"""

    review.refs["headRefOid"] = "f" * 40
    assert (await review.read())["status"] == "head_changed"
    assert not any(sha == QUEUE for sha, _ in review.calls)


async def test_review_missing_queue_permission_still_checks_known_merge(review):
    """队列读取被拒绝时不能确认通过，仍要识别已核实的测试合并提交失败。"""

    review.refs.clear()
    assert (await review.read())["status"] == "unknown"
    review.replies[MERGE, "status"] = {"sha": MERGE, "total_count": 1, "state": "failure"}
    assert (await review.read())["status"] == "failure"


async def test_review_only_uses_latest_verified_merge_ref(review):
    """源提交没变但测试合并已重新生成，旧引用的失败不能覆盖新检查。"""

    old = "f" * 40
    review.detail["merge_commit_sha"] = old
    review.replies[old, "status"] = {"sha": old, "state": "failure", "total_count": 1}
    review.replies[MERGE, "status"] = {"sha": MERGE, "state": "success", "total_count": 1}
    assert (await review.read())["status"] == "success"
    assert all(sha != old for sha, _ in review.calls)


async def test_review_latest_checks_and_deduplicated_commits(review):
    """重跑以同一套件的最新记录为准，同一合并提交只查询一次。"""

    review.refs["mergeQueueEntry"] = {"headCommit": {"oid": MERGE}}
    checks = [
        {"head_sha": MERGE, "id": run, "name": "tests", "check_suite": {"id": 31},
         "status": "completed", "conclusion": outcome}
        for run, outcome in [(22, "success"), (21, "failure")]
    ]
    review.replies[MERGE, "check-runs"] = {"total_count": 2, "check_runs": checks}
    result = await review.read()
    assert result["status"] == "success" and result["check_count"] == 1
    assert len(set(review.calls)) == len(review.calls) == 6
    checks[0]["status"] = "in_progress"
    checks[0]["conclusion"] = None
    assert (await review.read())["status"] == "pending"
