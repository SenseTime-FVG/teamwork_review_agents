"""将 GitHub 本地 CI 的完整脱敏日志发布为 PR 内的静态 HTML 报告。"""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import html
import tempfile
import uuid
from typing import BinaryIO, Iterator

from .config import AppConfig, RepositoryConfig
from .environment import SecretRedactor, resolve_provider_token, resolve_repository_process_environment
from .github_artifact_scope import artifact_name, artifact_scope, legacy_target
from .locks import ResourceLease
from .models import stable_hash
from .preflight_log_uploads import export_ci_log
from .providers.base import BaseProvider, ProviderError
from .state import StateStore


# 上限包含每一卷的 HTML 外壳，控制 GitHub 预览的加载量。
ARTIFACT_BYTES = 7 * 1024 * 1024
DIRECTORY_BYTES = 16 * 1024
REPORT_TIMEOUT_SECONDS = 600
ARTIFACT_LAYOUT = "github-pr-artifacts-v1"


def _escaped_size(file: BinaryIO) -> int:
    """预扫脱敏后的临时文件，按 html.escape(quote=False) 的字节增量计数。"""

    start = file.tell()
    size = 0
    while block := file.read(64 * 1024):
        size += len(block) + 4 * block.count(b"&") + 3 * (block.count(b"<") + block.count(b">"))
    file.seek(start)
    return size


def _safe_cut(data: bytearray, cut: int) -> int:
    """切点落在 UTF-8 字符、转义实体或 CRLF 内时，退回该单元的起点。"""

    while data[cut] & 0xC0 == 0x80:
        cut -= 1
    # 转义后的 & 必定是实体起点，最长的 &amp; 占五个字节。
    amp = data.rfind(b"&", max(0, cut - 4), cut)
    if amp >= 0 and b";" not in data[amp:cut]:
        return amp
    if data[cut - 1:cut + 1] == b"\r\n":
        return cut - 1
    return cut


def _balanced_cut(data: bytearray, remaining: int, volumes: int, limit: int) -> int:
    """在平均值附近选最近的行尾，不能把放不下的内容留给最后一卷。"""

    target = (remaining + volumes - 1) // volumes
    minimum = remaining - (volumes - 1) * limit
    tolerance = min(64 * 1024, max(5, target // 20))
    lower = max(minimum, target - tolerance)
    upper = min(limit, target + tolerance)
    before = data.rfind(b"\n", lower - 1, target) + 1
    after = data.find(b"\n", target, upper) + 1
    if before or after:
        return before if before and (not after or target - before <= after - target) else after

    # 没有合适的行尾时，按字符切开。恰好满卷时优先保障单卷上限。
    cut = _safe_cut(data, target)
    if cut < target:
        # 最长实体只有五字节，同时检查前后两个边界，避免始终向下取整。
        for end in range(target + 1, min(limit, cut + 5) + 1):
            if _safe_cut(data, end) == end:
                return end if cut < minimum or end - target < target - cut else cut
    return cut


def _escaped_log_parts(file: BinaryIO, *, byte_limit: int) -> Iterator[str]:
    """先按单卷上限求最少卷数，再按剩余字节均分，只缓冲一卷及少量预读。"""

    if byte_limit < 5:
        raise ValueError("日志分卷空间不足")
    remaining = _escaped_size(file)
    reader = codecs.getreader("utf-8")(file)
    data = bytearray()
    while remaining:
        while len(data) < min(remaining, byte_limit + 1):
            text = reader.read(64 * 1024)
            if not text:
                raise ValueError("导出的日志长度与分卷统计不一致")
            data.extend(html.escape(text, quote=False).encode("utf-8"))
        volumes = (remaining + byte_limit - 1) // byte_limit
        cut = remaining if volumes == 1 else _balanced_cut(data, remaining, volumes, byte_limit)
        yield data[:cut].decode("utf-8")
        del data[:cut]
        remaining -= cut


def _reports(file: BinaryIO, run: dict) -> Iterator[tuple[str, str]]:
    """日志只作为转义后的文本展示，报告不执行脚本，也不加载第三方资源。"""

    prefix = (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Teamwork 本地 CI 运行日志</title>'
        '<style>body{margin:24px;background:#0d1117;color:#e6edf3;font:14px system-ui}'
        'h1{font-size:18px}p{color:#a5b5c5}pre{white-space:pre-wrap;overflow-wrap:anywhere;'
        'padding:16px;border:1px solid #30363d;border-radius:8px;background:#090e14;'
        'font:13px/1.6 ui-monospace,monospace}</style>'
        f'<h1>Teamwork 本地 CI · PR #{run["number"]}</h1>'
        f'<p>Head SHA <code>{html.escape(run["head_sha"])}</code></p><pre>'
    )
    suffix = '</pre></html>'
    budget = ARTIFACT_BYTES - len((prefix + suffix).encode("utf-8"))
    for part in _escaped_log_parts(file, byte_limit=budget):
        body = prefix + part + suffix
        yield body, hashlib.sha256(body.encode("utf-8")).hexdigest()


def _report_links(urls: list[str], run_tag: str) -> str:
    """链接和开启说明共用一条失败评论，极长目录使用 GitHub 自带的报告列表。"""

    if len(urls) == 1:
        links = f"[查看完整 CI 运行日志 ↗]({urls[0]})"
    else:
        parts = " · ".join(f"[第 {n} 卷]({url})" for n, url in enumerate(urls, 1))
        links = f"**完整 CI 运行日志（共 {len(urls)} 卷）**　{parts}"
        if len(links.encode("utf-8")) > DIRECTORY_BYTES:
            index = urls[0].rsplit("/", 1)[0]
            links = (
                f"[查看全部 {len(urls)} 卷日志]({index})，在列表中搜索运行标识 `{run_tag}`。"
                f" [第一卷]({urls[0]}) · [最后一卷]({urls[-1]})"
            )
    return (
        f"{links}\n\n首次查看需开启 **Pull Request Artifacts**。\n\n"
        "<details>\n<summary>如何开启预览？点开报告后又回到 PR 首页也请看这里</summary>\n\n"
        "1. 登录 GitHub，点击右上角头像，选择 **Feature preview**。\n"
        "2. 选择 **Pull Request Artifacts**，将开关切到 **On**（启用）。\n"
        f"3. [重新打开报告]({urls[0]})。如果看到 HTML 源码，点击左上角的眼睛图标 **Preview**。\n\n"
        "[GitHub 官方说明](https://docs.github.com/en/pull-requests/reference/pull-request-artifacts)\n\n"
        "</details>"
    )


def github_log_details(upload: dict | None) -> str:
    """只展示新版报告入口，避免重试或晚到诊断把旧版内嵌日志带回评论。"""

    if not upload or upload.get("layout_key") != ARTIFACT_LAYOUT:
        return ""
    if upload["status"] == "failed":
        return "完整 CI 日志暂未上传成功，请先查看上方的失败信息。"
    return upload["inline_body"] if upload["status"] == "completed" else ""


def _is_current(store: StateStore, repository: RepositoryConfig, run: dict) -> bool:
    """每次远端写入前核对运行、执行尝试和源代次。"""

    current = store.get_preflight_run(run["run_id"])
    generation = store.source_generation(repository.id, run["number"])
    return bool(
        current and current["attempts"] == run["attempts"]
        and current["status"] == run["status"]
        # 报告可独立于共享提交状态投递，但必须仍是同一次已获准的异常报告。
        and (current["status_published"] or (current["github_report_only"] and current["status"] == "error"))
        and store.latest_preflight_run_id(repository.id, run["number"]) == run["run_id"]
        and generation in (None, run["source_generation"])
    )


def _artifact_lease(store: StateStore, repository: RepositoryConfig, run: dict) -> ResourceLease:
    """同一 PR 的上传和清理串行执行，防止旧上传在清理结束后才写入分卷记录。"""

    return ResourceLease(
        store, [f"ci-artifacts:{repository.id}:{run['number']}"], f"ci-artifacts:{uuid.uuid4()}", repository_id=repository.id,
        ttl_seconds=60, timeout_seconds=REPORT_TIMEOUT_SECONDS,
    )


def _legacy_targets(store: StateStore, repository: RepositoryConfig, base_url: str,
                    revision: str) -> set[tuple[str, str]]:
    """只认可当前目标原文及能从本次 CI 的配置版本核实的旧写法。"""

    targets = {(base_url, repository.project)}
    version = store.get_config_version(revision)
    if version and (old := legacy_target(version["content"], repository, base_url)):
        targets.add(old)
    return targets


async def clean_github_log_history(
    store: StateStore, repository: RepositoryConfig, run: dict, remote: BaseProvider,
) -> str:
    """新报告入口生效或 CI 通过后，在同一 PR 租约内清理旧版日志评论和分卷。"""

    async with _artifact_lease(store, repository, run) as lease:
        if not await asyncio.to_thread(_is_current, store, repository, run):
            return "obsolete"
        if run["status"] != "success":
            upload = await asyncio.to_thread(store.get_preflight_log_upload, run["run_id"])
            if not upload or upload["status"] != "completed" or not github_log_details(upload):
                return "obsolete"
        # 旧评论可以跨运行、跨尝试。逐条确认删除后再撤销登记，重试时从余下的评论继续。
        records = await asyncio.to_thread(store.list_preflight_log_comments, run["run_id"])
        for record in records:
            if lease.lost or not await asyncio.to_thread(_is_current, store, repository, run):
                return "obsolete"
            await remote.delete_change_request_comment(
                repository, str(record["remote_comment_id"]), number=run["number"],
            )
            await asyncio.to_thread(
                store.delete_managed_comment, repository_id=repository.id, number=run["number"],
                namespace="preflight-log", slot=record["slot"], source_generation=record["source_generation"],
                remote_comment_id=record["remote_comment_id"],
            )
        artifacts = await asyncio.to_thread(store.obsolete_preflight_artifacts, run, ARTIFACT_LAYOUT)
        historical: dict[str, set[tuple[str, str]]] = {}
        for artifact in artifacts:
            if lease.lost or not await asyncio.to_thread(_is_current, store, repository, run):
                return "obsolete"
            if artifact["url"]:
                await remote.delete_ci_artifact(repository, run["number"], url=artifact["url"])
            else:
                # 只恢复有本地意图的精确卷名。旧任务不能为补查编号而重新上传。
                name = artifact_name(artifact["run_id"], artifact["ci_attempt"], artifact["part"])
                head = artifact["head_sha"]
                base_url = remote.config.base_url
                if artifact["upload_scope"] != artifact_scope(base_url, repository.project, run["number"], name, head):
                    revision = artifact["config_revision"]
                    if revision not in historical:
                        historical[revision] = await asyncio.to_thread(
                            _legacy_targets, store, repository, base_url, revision,
                        )
                    if not any(artifact["upload_scope"] == stable_hash(base, path, run["number"], name, head)
                               for base, path in historical[revision]):
                        raise ProviderError("GitHub CI 分卷上传目标不匹配，保留原登记")
                exists = await remote.verify_ci_artifact(
                    repository, run["number"], name=name, head_sha=head, digest=artifact["digest"],
                )
                # 分页查询期间可能产生新的提交或丢失租约，删除前再次确认。
                if lease.lost or not await asyncio.to_thread(_is_current, store, repository, run):
                    return "obsolete"
                if exists:
                    await remote.delete_own_ci_artifact(repository, run["number"], name=name)
            await asyncio.to_thread(store.forget_preflight_artifact, artifact)
        return "completed"


async def ensure_github_log_report(
    config: AppConfig, store: StateStore, repository: RepositoryConfig,
    run: dict, remote: BaseProvider,
) -> str | None:
    """完成全部分卷后才公布入口，评论和状态补发不重新上传。"""

    if (run["number"] is None or run["trigger_source"] != "event"
        or run["status"] not in {"failure", "timed_out", "error"}):
        return None
    run_id, attempt = run["run_id"], run["attempts"]
    async with _artifact_lease(store, repository, run) as lease:
        if not await asyncio.to_thread(_is_current, store, repository, run):
            return None
        record = await asyncio.to_thread(store.get_preflight_log_upload, run_id)
        if record and record["status"] == "completed" and github_log_details(record):
            return record["url"]
        tries = (record["attempts"] if record else 0) + 1
        base_url = remote.config.base_url
        # 首次上传不用读取历史配置，重试仅核验一次旧写法。
        legacy = await asyncio.to_thread(
            _legacy_targets, store, repository, base_url, run["config_revision"],
        ) if record else set()
        token = resolve_provider_token(config, config.providers[repository.provider], repository)
        environment = resolve_repository_process_environment(config, repository, run_id)
        redactor = SecretRedactor((*environment.secret_values, token))
        # 卷号放在侧栏可见的开头，同一执行的各卷使用相同后缀，方便搜索。
        run_tag = stable_hash(run_id, attempt)[:12]

        async def save(status: str, *, artifact_count: int | None = None, **fields: str) -> None:
            """状态与链接绑定执行尝试，不能更新到下一次运行。"""

            await asyncio.to_thread(
                store.save_preflight_log_upload, run_id, attempt, status=status, attempts=tries,
                layout_key=ARTIFACT_LAYOUT, artifact_count=artifact_count, **fields,
            )

        await save("uploading")
        urls: list[str] = []
        try:
            async with asyncio.timeout(REPORT_TIMEOUT_SECONDS):
                saved = await asyncio.to_thread(store.preflight_log_artifacts, run_id, attempt)
                with tempfile.TemporaryFile(mode="w+b") as file:
                    # 先跨原始块脱敏，再分卷，防止凭据刚好横跨两卷。
                    await asyncio.to_thread(export_ci_log, store, run, file, redactor, include_comments=False)
                    reports = _reports(file, run)
                    while report := await asyncio.to_thread(next, reports, None):
                        body, body_digest = report
                        part = len(urls) + 1
                        name = artifact_name(run_id, attempt, part)
                        # 同名且内容相同才能跳过上传，避免跨版本续传混用新旧卷名。
                        digest = stable_hash(name, body_digest)
                        if part in saved and saved[part][0] == digest:
                            urls.append(saved[part][1])
                            continue
                        if lease.lost or not await asyncio.to_thread(_is_current, store, repository, run):
                            await save("obsolete")
                            return None
                        await asyncio.to_thread(
                            store.reserve_preflight_log_artifact, run_id, attempt, part, digest,
                            artifact_scope(base_url, repository.project, run["number"], name, run["head_sha"]),
                            legacy_scopes=tuple(stable_hash(base, path, run["number"], name, run["head_sha"])
                                                for base, path in legacy),
                        )
                        url = await remote.put_ci_artifact(
                            repository, run["number"], name=name,
                            body=body, head_sha=run["head_sha"],
                        )
                        await asyncio.to_thread(store.save_preflight_log_artifact, run_id, attempt, part, digest, url)
                        urls.append(url)
                if not await asyncio.to_thread(_is_current, store, repository, run):
                    await save("obsolete")
                    return None
                # 卷号从 1 连续递增。与入口原子保存实际卷数，补链成功后才允许清理旧尾卷。
                await save("completed", url=urls[0], inline_body=_report_links(urls, run_tag),
                           artifact_count=len(urls))
                return urls[0]
        except Exception as exc:
            await save("failed", error=redactor.text(str(exc) or type(exc).__name__))
            raise
