"""应用命令行入口。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sqlite3
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable

import uvicorn

from .backend_update import BackendUpdater, PACKAGE, fresh_python, source_version
from .config import load_config, validate_runtime_files
from .history_retention import preview_retention
from .orchestrator import Orchestrator
from .process_manager import (
    ProcessActionResult,
    ServiceLease,
    resolve_config_path,
    start_background,
    stop_managed_process,
)
from .state import StateStore
from .service_urls import service_access_message
from .webapp import create_app


DEFAULT_CONFIG_PATH = Path("config.yaml")
# 仅供同一进程内的服务循环向持锁入口交接，不能作为普通退出码返回。
_UPDATE_READY = 75


def _configure_standard_streams(*streams: Any) -> None:
    """统一使用 UTF-8 输出，避免 Windows 重定向控制台无法编码中文。"""

    targets = streams or (sys.stdout, sys.stderr)
    for stream in targets:
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            # 已关闭或不允许重配的流继续沿用宿主环境设置。
            continue


def add_config_argument(parser: argparse.ArgumentParser) -> None:
    """为子命令增加默认读取根目录 config.yaml 的参数。"""

    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="配置文件路径，默认：config.yaml",
    )


def add_server_arguments(
    parser: argparse.ArgumentParser,
    *,
    include_managed_child: bool = False,
) -> None:
    """为前后台服务命令增加监听覆盖参数。"""

    add_config_argument(parser)
    parser.add_argument("--host", help="覆盖配置中的监听地址")
    parser.add_argument("--port", type=int, help="覆盖配置中的监听端口")
    if include_managed_child:
        parser.add_argument("--managed-child", action="store_true", help=argparse.SUPPRESS)
        parser.add_argument("--after-update", action="store_true", help=argparse.SUPPRESS)


def _positive_timeout(value: str) -> float:
    """在执行启停操作之前校验用户提供的启动确认秒数。"""

    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("启动确认超时必须为数字秒数") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("启动确认超时必须为大于零的有限秒数")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器。"""

    parser = argparse.ArgumentParser(
        prog="teamwork-review-agents",
        description="定时扫描 GitHub/GitLab 变更请求并编排 Codex CLI Agent",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate", help="校验配置和本地文件")
    add_config_argument(validate)

    preview = subparsers.add_parser("retention-preview", help="只读预览事件、运行及日志的清理数量")
    add_config_argument(preview)

    scan_once = subparsers.add_parser("scan-once", help="执行一次扫描与事件处理")
    add_config_argument(scan_once)
    scan_once.add_argument(
        "--dry-run",
        action="store_true",
        help="保存快照和变化事件，但不启动 Agent",
    )

    run = subparsers.add_parser("run", help="在当前终端前台持续运行")
    add_server_arguments(run, include_managed_child=True)

    start = subparsers.add_parser("start", help="在后台启动服务")
    add_server_arguments(start)

    stop = subparsers.add_parser("stop", help="停止当前配置对应的服务")
    add_config_argument(stop)

    end = subparsers.add_parser("end", help="stop 的等价命令")
    add_config_argument(end)

    restart = subparsers.add_parser("restart", help="停止后重新在后台启动服务")
    add_server_arguments(restart)
    for background_parser in (start, restart):
        background_parser.add_argument(
            "--startup-timeout",
            type=_positive_timeout,
            metavar="SECONDS",
            help="后台启动确认最长等待秒数，所有平台默认 30；就绪后立即返回",
        )

    serve = subparsers.add_parser("serve", help="兼容命令，等同于 run")
    add_server_arguments(serve, include_managed_child=True)

    runs = subparsers.add_parser("runs", help="查看最近 Agent 运行摘要")
    add_config_argument(runs)
    runs.add_argument("--limit", type=int, default=20)
    return parser


async def _scan_once(config_path: Path, dry_run: bool) -> int:
    config = load_config(config_path)
    errors = validate_runtime_files(config)
    if errors:
        for error in errors:
            print(f"配置错误：{error}")
        return 2
    summary = await Orchestrator(config).run_once(dry_run=dry_run)
    print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    return 1 if summary.errors else 0


async def _serve(
    config_path: Path,
    host_override: str | None,
    port_override: int | None,
    *,
    stop_check: Callable[[], bool] | None = None,
    after_update: bool = False,
) -> int:
    config_path = resolve_config_path(config_path)
    config = load_config(config_path)
    errors = validate_runtime_files(config)
    if errors:
        for error in errors:
            print(f"配置错误：{error}")
        return 2
    host = host_override or config.web.host
    port = port_override if port_override is not None else config.web.port
    if not 1 <= port <= 65535:
        print("配置错误：监听端口必须在 1 到 65535 之间")
        return 2
    if host not in {"127.0.0.1", "localhost", "::1"} and not config.web.admin_token_env:
        print("配置错误：监听非本机地址时必须配置 web.admin_token_env")
        return 2
    app = create_app(config_path)
    if after_update:
        app.state.runtime.restore_update_state()
    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="info")
    )

    async def report_access_when_ready() -> None:
        """只在绑定端口及应用启动成功后打印，避免把失败启动误报为可访问。"""

        while not server.started and not server.should_exit:
            await asyncio.sleep(0.05)
        if server.started and not server.should_exit:
            message = await asyncio.to_thread(
                service_access_message, host, port,
                admin_token_required=bool(config.web.admin_token_env),
            )
            print(message, flush=True)

    address_reporter = asyncio.create_task(report_access_when_ready(), name="teamwork-service-address-reporter")
    watcher: asyncio.Task[None] | None = None
    update_task: asyncio.Task[None] | None = None
    update_ready = False
    if stop_check is not None:

        async def watch_stop_request() -> None:
            """轮询配置专属请求，并让 Uvicorn 进入正常 lifespan 收尾。"""

            while not server.should_exit:
                if await asyncio.to_thread(stop_check):
                    server.should_exit = True
                    return
                await asyncio.sleep(0.1)

        watcher = asyncio.create_task(
            watch_stop_request(),
            name="teamwork-service-stop-watcher",
        )

        async def watch_updates() -> None:
            """常驻服务持有单实例租约后才启动监听，显式停止优先。"""

            nonlocal update_ready
            runtime = app.state.runtime
            try:
                baseline = await asyncio.to_thread(source_version, PACKAGE)
            except OSError:
                # 无 Git 时保持当前服务，恢复读取后再建立提交基准。
                baseline = ""
            logging.getLogger("uvicorn.error").info(
                "后端自动更新%s，当前 Git 源码版本 %s",
                "已开启" if runtime.manager.config.web.backend_auto_update else "已关闭",
                baseline[:10] or "待读取",
            )
            updater = BackendUpdater(runtime, app.state.pending_operations, host, port, baseline)
            await updater.watch()
            if not server.should_exit and not stop_check():
                update_ready = True
                app.state.runtime.update_handoff = True
                server.should_exit = True

        update_task = asyncio.create_task(watch_updates(), name="teamwork-backend-update")
    try:
        await server.serve()
    finally:
        if update_task is not None:
            update_task.cancel()
            with suppress(asyncio.CancelledError):
                await update_task
        address_reporter.cancel()
        with suppress(asyncio.CancelledError):
            await address_reporter
        if watcher is not None:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
    return _UPDATE_READY if update_ready else 0


def _server_settings(
    config_path: Path,
    host_override: str | None,
    port_override: int | None,
) -> tuple[Path, str, int, bool] | None:
    """校验服务配置并返回最终监听参数。"""

    resolved = resolve_config_path(config_path)
    config = load_config(resolved)
    errors = validate_runtime_files(config)
    if errors:
        for error in errors:
            print(f"配置错误：{error}")
        return None
    host = host_override or config.web.host
    port = port_override if port_override is not None else config.web.port
    if not 1 <= port <= 65535:
        print("配置错误：监听端口必须在 1 到 65535 之间")
        return None
    if host not in {"127.0.0.1", "localhost", "::1"} and not config.web.admin_token_env:
        print("配置错误：监听非本机地址时必须配置 web.admin_token_env")
        return None
    return resolved, host, port, bool(config.web.admin_token_env)


def _run_server(
    config_path: Path,
    host_override: str | None,
    port_override: int | None,
    *,
    detached: bool,
    after_update: bool = False,
) -> int:
    """申请单实例锁并在当前进程运行服务。"""

    settings = _server_settings(config_path, host_override, port_override)
    if settings is None:
        return 2
    resolved, host, port, _ = settings
    lease = ServiceLease.acquire(
        resolved,
        host=host,
        port=port,
        detached=detached,
    )
    if lease is None:
        print("服务已在运行；如需重启请使用 teamwork-review-agents restart")
        return 3
    with lease:
        try:
            result = asyncio.run(
                _serve(
                    resolved,
                    host,
                    port,
                    stop_check=lease.stop_requested,
                    after_update=after_update,
                )
            )
            if result != _UPDATE_READY or lease.stop_requested():
                return 0 if result == _UPDATE_READY else result
            # Uvicorn 已关闭监听和日志流。沿用原解释器、配置与实际端口，不递归调用 restart。
            command = [
                *fresh_python(), "-m", "teamwork_review_agents", "run", "-c", str(resolved),
                "--host", host, "--port", str(port), "--after-update",
            ]
            if detached:
                command.append("--managed-child")
            sys.stdout.flush()
            sys.stderr.flush()
            # POSIX 的锁描述符在 exec 时自动关闭。Windows 需要先交还文件锁。
            if os.name == "nt":
                lease.release()
            os.execv(sys.executable, command)
            raise RuntimeError("服务进程替换失败")
        except KeyboardInterrupt:
            # 终端 Ctrl+C 与服务管理命令发出的停止请求都视为正常停机。
            return 0


def _print_process_result(result: ProcessActionResult) -> int:
    """输出进程管理结果并返回退出码。"""

    print(result.message)
    return result.exit_code


def main() -> None:
    """解析命令并返回适合脚本使用的退出码。"""

    _configure_standard_streams()
    args = build_parser().parse_args()
    if args.command == "validate":
        config = load_config(args.config)
        errors = validate_runtime_files(config)
        if errors:
            for error in errors:
                print(f"配置错误：{error}")
            raise SystemExit(2)
        print("配置校验通过")
        return
    if args.command == "retention-preview":
        # 预览不启动服务、扫描仓库或执行远端操作。
        config = load_config(args.config)
        try:
            counts = preview_retention(config)
        except (OSError, sqlite3.Error, ValueError) as exc:
            print(f"历史清理预览失败：{exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        print(json.dumps({"preview": True, "counts": counts}, ensure_ascii=False, indent=2))
        return
    if args.command == "scan-once":
        raise SystemExit(asyncio.run(_scan_once(args.config, args.dry_run)))
    if args.command in {"run", "serve"}:
        raise SystemExit(
            _run_server(
                args.config,
                args.host,
                args.port,
                detached=bool(args.managed_child),
                after_update=args.after_update,
            )
        )
    if args.command == "start":
        settings = _server_settings(args.config, args.host, args.port)
        if settings is None:
            raise SystemExit(2)
        resolved, host, port, admin_token_required = settings
        raise SystemExit(
            _print_process_result(start_background(
                resolved, host=host, port=port,
                startup_timeout_seconds=args.startup_timeout,
                admin_token_required=admin_token_required,
            ))
        )
    if args.command in {"stop", "end"}:
        raise SystemExit(_print_process_result(stop_managed_process(args.config)))
    if args.command == "restart":
        settings = _server_settings(args.config, args.host, args.port)
        if settings is None:
            raise SystemExit(2)
        resolved, host, port, admin_token_required = settings
        stop_result = stop_managed_process(resolved)
        if stop_result.exit_code:
            raise SystemExit(_print_process_result(stop_result))
        print(stop_result.message)
        raise SystemExit(
            _print_process_result(start_background(
                resolved, host=host, port=port,
                startup_timeout_seconds=args.startup_timeout,
                admin_token_required=admin_token_required,
            ))
        )
    if args.command == "runs":
        config = load_config(args.config)
        store = StateStore(config.database.path)
        store.initialize()
        print(json.dumps(store.list_runs(max(1, args.limit)), ensure_ascii=False, indent=2))
