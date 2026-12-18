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
from .locks import ResourceLease
from .models import stable_hash
from .preflight_log_uploads import export_ci_log
from .providers.base import BaseProvider
from .state import StateStore


# 在 GitHub 实测的 16 MiB 边界内为平台变化留出余量，预算包含 HTML 外壳。
ARTIFACT_BYTES = 15 * 1024 * 1024
DIRECTORY_BYTES = 16 * 1024
REPORT_TIMEOUT_SECONDS = 600
ARTIFACT_LAYOUT = "github-pr-artifacts-v1"


def _escaped_log_parts(file: BinaryIO, *, byte_limit: int) -> Iterator[str]:
    """尽量保留完整行，单行过长时也不拆开 UTF-8 字符或 HTML 实体。"""

    if byte_limit < 5:
        raise ValueError("日志分卷空间不足")
    reader = codecs.getreader("utf-8")(file)
    part = bytearray()
    while True:
        # 普通字符最多 4 字节，转义后最长为 &amp; 的 5 字节。接近边界时逐字判断。
        count = min(64 * 1024, max(1, (byte_limit - len(part)) // 5))
        text = reader.read(count)
        if not text:
            break
        block = html.escape(text, quote=False).encode("utf-8")
        while len(part) + len(block) > byte_limit:
            # 回退到最后一个行尾。若移出的整行仍放不下，再按完整字符切分。
            cut = part.rfind(b"\n") + 1
            if not cut:
                # 超长单行恰好在 CR 和 LF 之间达到上限时，将两者一起留给下一卷。
                cut = len(part) - 1 if part.endswith(b"\r") and block == b"\n" else len(part)
            yield part[:cut].decode("utf-8")
            del part[:cut]
        part.extend(block)
    if part:
        yield part.decode("utf-8")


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
        and current["status"] == run["status"] and current["status_published"]
        and store.latest_preflight_run_id(repository.id, run["number"]) == run["run_id"]
        and generation in (None, run["source_generation"])
    )


async def ensure_github_log_report(
    config: AppConfig, store: StateStore, repository: RepositoryConfig,
    run: dict, remote: BaseProvider,
) -> str | None:
    """完成全部分卷后才公布入口，评论和状态补发不重新上传。"""

    if (run["number"] is None or run["trigger_source"] != "event"
        or run["status"] not in {"failure", "timed_out", "error"}):
        return None
    run_id, attempt = run["run_id"], run["attempts"]
    async with ResourceLease(
        store, [f"ci-log-upload:{run_id}:{attempt}"], f"ci-log-upload:{uuid.uuid4()}",
        ttl_seconds=60, timeout_seconds=35,
    ):
        if not await asyncio.to_thread(_is_current, store, repository, run):
            return None
        record = await asyncio.to_thread(store.get_preflight_log_upload, run_id)
        if record and record["status"] == "completed" and github_log_details(record):
            return record["url"]
        tries = (record["attempts"] if record else 0) + 1
        token = resolve_provider_token(config, config.providers[repository.provider], repository)
        environment = resolve_repository_process_environment(config, repository, run_id)
        redactor = SecretRedactor((*environment.secret_values, token))
        # 卷号放在侧栏可见的开头，同一执行的各卷使用相同后缀，方便搜索。
        run_tag = stable_hash(run_id, attempt)[:12]

        async def save(status: str, **fields: str) -> None:
            """状态与链接绑定执行尝试，不能更新到下一次运行。"""

            await asyncio.to_thread(
                store.save_preflight_log_upload, run_id, attempt, status=status, attempts=tries,
                layout_key=ARTIFACT_LAYOUT, **fields,
            )

        await save("uploading")
        urls: list[str] = []
        try:
            async with asyncio.timeout(REPORT_TIMEOUT_SECONDS):
                saved = await asyncio.to_thread(store.preflight_log_artifacts, run_id, attempt)
                with tempfile.TemporaryFile(mode="w+b") as file:
                    # 先跨原始块脱敏，再分卷，防止凭据刚好横跨两卷。
                    await asyncio.to_thread(export_ci_log, store, run, file, redactor)
                    reports = _reports(file, run)
                    while report := await asyncio.to_thread(next, reports, None):
                        body, body_digest = report
                        part = len(urls) + 1
                        name = f"CI 第{part}卷 - {run_tag}"
                        # 同名且内容相同才能跳过上传，避免跨版本续传混用新旧卷名。
                        digest = stable_hash(name, body_digest)
                        if part in saved and saved[part][0] == digest:
                            urls.append(saved[part][1])
                            continue
                        if not await asyncio.to_thread(_is_current, store, repository, run):
                            await save("obsolete")
                            return None
                        url = await remote.put_ci_artifact(
                            repository, run["number"], name=name,
                            body=body, head_sha=run["head_sha"],
                        )
                        await asyncio.to_thread(store.save_preflight_log_artifact, run_id, attempt, part, digest, url)
                        urls.append(url)
                if not await asyncio.to_thread(_is_current, store, repository, run):
                    await save("obsolete")
                    return None
                await save("completed", url=urls[0], inline_body=_report_links(urls, run_tag))
                return urls[0]
        except Exception as exc:
            await save("failed", error=redactor.text(str(exc) or type(exc).__name__))
            raise


async def clean_legacy_log_comments(
    store: StateStore, repository: RepositoryConfig, run: dict, remote: BaseProvider,
) -> None:
    """新入口发布成功后，仅回收同次执行原先创建的日志分段与目录。"""

    records = await asyncio.to_thread(store.list_preflight_log_comments, run["run_id"], run["attempts"])
    for record in records:
        if not await asyncio.to_thread(_is_current, store, repository, run):
            return
        await remote.delete_change_request_comment(repository, str(record["remote_comment_id"]), number=run["number"])
        await asyncio.to_thread(
            store.delete_managed_comment, repository_id=repository.id, number=run["number"],
            namespace="preflight-log", slot=record["slot"], source_generation=record["source_generation"],
        )
