"""并行 CI 用真实子进程验证依赖顺序、取消、超时、容量与步骤追踪。"""

import asyncio
import os
import signal
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from teamwork_review_agents.config import PreflightConfig
from teamwork_review_agents import process_control
from teamwork_review_agents.environment import SecretRedactor
from teamwork_review_agents.models import PreflightResult
from teamwork_review_agents.preflight import build_preflight_environment, execute_preflight_steps
from teamwork_review_agents.state import StateStore


def step(name, script="pass", requires=None, **options):
    """独立运行 Python 命令，不调用真实仓库或远端平台。"""

    return dict(name=name, command=[sys.executable, "-c", "from pathlib import Path; import time; " + script],
                depends_on=requires, **options)


def pipeline(steps, **options):
    """显式启用并行调度。"""

    return PreflightConfig(enabled=True, parallel_enabled=True, steps=steps, **options)


async def execute(config, cwd, **kwargs):
    """与生产 CI 共用隔离的进程环境。"""

    return await execute_preflight_steps(config, cwd=cwd, environment=build_preflight_environment(), **kwargs)


@pytest.mark.parametrize(("steps", "reason"), [
    ([step("a"), step("a")], "唯一"),
    ([step("a", requires=["x"])], "不存在"),
    ([step("a", requires=["a"])], "自身"),
    ([step("a", requires=["b"]), step("b")], "循环"),
    ([step("a", requires=["b"]), step("b", requires=["c"]), step("c", requires=["a"])], "循环"),
])
def test_dependency_validation(steps, reason):
    """非法关系必须在执行前被拒绝。"""

    with pytest.raises(ValueError, match=reason):
        pipeline(steps)


async def test_parallel_diamond_and_output(tmp_path):
    """两个分支互相等待文件，串行调度会失败，汇总必须等两边全部通过。"""

    def branch(name, peer):
        return step(name, f"assert Path('init').exists(); Path('{name}').touch(); "
                    f"print('secret-sample-{name}'); start=time.monotonic()\n"
                    f"while not Path('{peer}').exists():\n time.sleep(0.02); assert time.monotonic()-start < 3\n"
                    f"Path('{name}.done').touch()", ["准备"])

    checks = [
        step("准备", "Path('init').touch()"), branch("a", "b"), branch("b", "a"),
        step("汇总", "assert Path('a.done').exists() and Path('b.done').exists(); print('ok')"),
    ]
    logs = []

    async def capture(text):
        logs.append(text)

    result = await execute(pipeline(checks), tmp_path, on_output=capture, redactor=SecretRedactor(["secret-sample"]))
    assert result.status == "success" and "[汇总] ok" in result.output
    assert "[a] ********-a" in "".join(logs) and "[b] ********-b" in "".join(logs)
    assert "secret-sample" not in "".join(logs) + result.output


@pytest.mark.parametrize("parallel,limit,peak", [(False, 3, 1), (True, 2, 2), (True, 1, 1)])
async def test_parallel_limits_and_legacy_order(tmp_path, parallel, limit, peak):
    """关闭时沿用串行，开启后不超过单次并发上限。"""

    running = set()
    maximum = 0

    async def record(update):
        nonlocal maximum
        if update.status == "running":
            running.add(update.step_index)
            maximum = max(maximum, len(running))
        else:
            running.discard(update.step_index)

    config = PreflightConfig(enabled=True, parallel_enabled=parallel, max_parallel_steps=limit,
                             steps=[step(str(i), "time.sleep(0.06)", []) for i in range(4)])
    result = await execute(config, tmp_path, on_step_update=record)
    assert result.status == "success" and maximum == peak and not running


@pytest.mark.parametrize("fast", [True, False])
async def test_first_failure_cancels_or_continues_independent_checks(tmp_path, fast):
    """快速失败保留首错，关闭时独立检查继续，失败下游永不运行。"""

    updates = {}

    async def record(update):
        updates[update.step_index] = update.status

    config = pipeline([
        step("失败", "time.sleep(0.15); print('failed here'); raise SystemExit(7)", []),
        step("独立", "time.sleep(0.7); Path('done').touch()", []),
        step("下游", "Path('bad').touch()", ["失败"]),
        step("更多", "Path('more').touch()", ["独立"]),
    ], fail_fast=fast)
    result = await execute(config, tmp_path, on_step_update=record)
    assert result.status == "failure" and result.failed_step == "失败" and result.exit_code == 7
    assert "failed here" in result.output
    assert not (tmp_path / "bad").exists() and updates[2] == "skipped"
    assert updates[1] == ("cancelled" if fast else "success")
    if fast:
        await asyncio.sleep(0.8)
    assert (tmp_path / "done").exists() != fast and (tmp_path / "more").exists() != fast


async def test_shared_timeout_and_branch_timeout(tmp_path):
    """晚启动的检查不能重新获得全部超时预算。"""

    config = pipeline([
        step("短", "time.sleep(0.5)", []), step("长", "time.sleep(0.8)", ["短"]),
    ], timeout_seconds=1)
    result = await execute(config, tmp_path)
    assert result.status == "timed_out" and result.failed_step == "长"
    limited = pipeline([step("单步", "time.sleep(3)", [], timeout_seconds=1)], timeout_seconds=5)
    assert (await execute(limited, tmp_path)).status == "timed_out"


async def test_cancellation_reaps_children(tmp_path):
    """手动取消或服务协程退出均不能让后台子进程继续写工作区。"""

    config = pipeline([step(str(i), f"Path('start{i}').touch(); time.sleep(0.8); Path('orphan').touch()", [])
                       for i in range(2)])
    for external in (False, True):
        cancel = asyncio.Event()
        task = asyncio.create_task(execute(config, tmp_path, cancel_check=cancel.is_set, unlimited=True))
        async with asyncio.timeout(4):
            while not all((tmp_path / f"start{i}").exists() for i in range(2)):
                await asyncio.sleep(0.02)
        if external:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            cancel.set()
            assert (await task).status == "cancelled"
        for i in range(2):
            (tmp_path / f"start{i}").unlink()
    await asyncio.sleep(0.85)
    assert not (tmp_path / "orphan").exists()


@pytest.mark.skipif(os.name == "nt", reason="验证 POSIX 独立进程组")
@pytest.mark.parametrize("stop", ["fail_fast", "cancel", "timeout", "task"])
async def test_stop_without_descendant_enumeration(tmp_path, monkeypatch, stop):
    """只拒绝读取后代，真实组信号必须仍能阻止步骤在结算后写文件。"""

    def denied(_pid):
        """模拟受限环境的原生权限错误。"""

        raise PermissionError("无权枚举进程")

    monkeypatch.setattr(process_control, "descendant_process_identities", denied)
    marker = tmp_path / "started"
    slow = step("长命令", "import os; Path('started').write_text(str(os.getpid())); "
                "time.sleep(1.6); Path('late').touch()", [], timeout_seconds=1 if stop == "timeout" else 5)
    config = pipeline([slow])
    if stop == "fail_fast":
        config = pipeline([slow, step("首错", "\nwhile not Path('started').exists(): time.sleep(0.01)\n"
                                    "raise SystemExit(7)", [])])
    if stop == "task":
        # 直接取消串行任务也必须等回收，不能只依赖并行调度器的停止标志。
        config.parallel_enabled = False
    cancel = asyncio.Event()
    task = asyncio.create_task(execute(config, tmp_path, cancel_check=cancel.is_set))
    async with asyncio.timeout(5):
        while not marker.exists() or not marker.read_text():
            await asyncio.sleep(0.01)
        pid = int(marker.read_text())
        if stop == "task":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if stop == "cancel":
                cancel.set()
            outcome = await task
            assert outcome.status == {"fail_fast": "failure", "cancel": "cancelled", "timeout": "timed_out"}[stop]
            if stop == "fail_fast":
                assert outcome.failed_step == "首错" and outcome.exit_code == 7
    try:
        assert not process_control.pid_exists(pid)
        assert not (tmp_path / "late").exists()
    finally:
        # 回归时也只回收本测试创建的进程组。
        if process_control.pid_exists(pid):
            os.killpg(pid, signal.SIGKILL)


async def test_cancel_during_process_launch_still_reaps_command(tmp_path, monkeypatch):
    """在系统已创建命令、协程尚未拿到句柄时取消，仍要等到退出再结算。"""

    launch = asyncio.create_subprocess_exec
    started, resume = asyncio.Event(), asyncio.Event()
    processes = []
    updates = []

    async def delayed_launch(*args, **kwargs):
        """控制句柄交付时机，无需依赖系统的进程启动速度。"""

        processes.append(await launch(*args, **kwargs))
        started.set()
        await resume.wait()
        return processes[0]

    async def record(update):
        """在步骤写入终态时检查真实退出码。"""

        updates.append((update.status, processes[0].returncode if processes else None))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_launch)
    config = PreflightConfig(enabled=True, steps=[step("启动", "time.sleep(5)")])
    task = asyncio.create_task(execute(config, tmp_path, on_step_update=record))
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert [status for status, _ in updates] == ["running", "cancelled"]
        assert updates[-1][1] is not None and processes[0].returncode != 0
    finally:
        resume.set()
        for process in processes:
            if process.returncode is None:
                process.kill()
                await process.wait()


@pytest.mark.skipif(os.name == "nt", reason="验证 POSIX 独立进程组")
async def test_cancellation_waits_for_group_even_when_parent_and_pipe_exit(tmp_path, monkeypatch):
    """父进程和管道先结束，组内子进程仍存活时不得释放名额。"""

    killpg = os.killpg
    loop = asyncio.get_running_loop()
    blocked = asyncio.Event()
    released = asyncio.Event()
    updates = []

    def delayed_kill(group, sig):
        """允许探测进程组，模拟停止请求暂时未生效。"""

        if sig == signal.SIGKILL and not released.is_set():
            (tmp_path / "stop").touch()
            loop.call_soon_threadsafe(blocked.set)
            return
        killpg(group, sig)

    async def record(update):
        """终态写入会同时释放全局名额。"""

        updates.append(update.status)

    monkeypatch.setattr(process_control.os, "killpg", delayed_kill)
    monkeypatch.setattr(process_control, "descendant_process_identities", lambda _pid: ())
    # 子进程继承进程组但关闭输出，父进程在第一次停止请求后自行退出。
    child = "import os,time; os.close(1); os.close(2); time.sleep(5)"
    config = pipeline([step("父命令", "import os,subprocess,sys; "
                            f"p=subprocess.Popen([sys.executable,'-c',{child!r}]); "
                            "Path('child').write_text(str(p.pid)); "
                            "\nwhile not Path('stop').exists(): time.sleep(0.01)", [])])
    cancel = asyncio.Event()
    task = asyncio.create_task(execute(config, tmp_path, on_step_update=record, cancel_check=cancel.is_set))
    try:
        async with asyncio.timeout(5):
            while not (tmp_path / "child").exists():
                await asyncio.sleep(0.01)
            cancel.set()
            await blocked.wait()
            await asyncio.sleep(1.1)
            assert not task.done() and updates == ["running"]
    finally:
        released.set()
        result = await asyncio.wait_for(task, 6)
    assert result.status == "cancelled" and updates == ["running", "cancelled"]
    assert not process_control.pid_exists(int((tmp_path / "child").read_text()))


async def test_atomic_capacity_and_history(tmp_path):
    """不同运行抢同一个全局名额，历史样本只来自同仓库同命令的成功步骤。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    config = pipeline([step("检查", "time.sleep(0.12)", [])])

    def init(run, repo="demo"):
        store.create_manual_preflight_run(run_id=run, repository_id=repo, config_revision="test")
        store.initialize_preflight_steps(run, [config.steps[0].model_dump()])

    async def run_check(run):
        async def record(update):
            return await asyncio.to_thread(store.update_preflight_step, run, update.step_index,
                                           status=update.status, concurrency_limit=1)

        result = await execute(config, tmp_path, on_step_update=record)
        store.finish_preflight_run(PreflightResult(run_id=run, repository_id="demo", head_sha="", status=result.status))
        return store.get_preflight_run(run)["steps"][0]

    init("a")
    init("b")
    runs = sorted(await asyncio.gather(run_check("a"), run_check("b")), key=lambda x: x["started_at"])
    assert runs[1]["started_at"] >= runs[0]["finished_at"]
    init("c")
    history = store.get_preflight_run("c", include_history=True)["steps"][0]
    assert history["history_count"] == 2 and history["history_average_seconds"] >= 0.1
    init("d", "other")
    assert "history_count" not in store.get_preflight_run("d", include_history=True)["steps"][0]


def test_step_start_time_excludes_wait_for_capacity_lock(tmp_path, monkeypatch):
    """后一步申请名额期间，前一步先结束。两步的执行时间不能重叠。"""

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    for run in ("a", "b"):
        store.create_manual_preflight_run(run_id=run, repository_id="demo", config_revision="test")
        store.initialize_preflight_steps(run, [step("检查")])

    # 用可控时钟固定两次申请的先后顺序，避免依赖机器负载或随机延时。
    now = 10.0
    monkeypatch.setattr("teamwork_review_agents.state.time", SimpleNamespace(time=lambda: now))
    assert store.update_preflight_step("a", 0, status="running", concurrency_limit=1)
    assert not store.update_preflight_step("b", 0, status="running", concurrency_limit=1)
    assert store.get_preflight_run("b")["steps"][0]["started_at"] is None

    waiter = StateStore(store.path)

    @contextmanager
    def connect_after_release():
        """模拟 B 已发起申请，A 在 B 取得写锁前释放唯一名额。"""

        nonlocal now
        now = 20.0
        store.update_preflight_step("a", 0, status="success")
        now = 21.0
        with store.connect() as connection:
            yield connection

    monkeypatch.setattr(waiter, "connect", connect_after_release)
    assert waiter.update_preflight_step("b", 0, status="running", concurrency_limit=1)
    assert store.get_preflight_run("a")["steps"][0]["finished_at"] == 20.0
    assert store.get_preflight_run("b")["steps"][0]["started_at"] == 21.0


async def test_cancel_while_waiting_for_global_capacity(tmp_path):
    """限额等待仍响应取消，不能启动进程。"""

    waiting = asyncio.Event()
    cancel = asyncio.Event()

    async def saturated(update):
        if update.status == "running":
            waiting.set()
            return False

    config = pipeline([step("排队", "Path('unexpected').touch()")], timeout_seconds=1)
    task = asyncio.create_task(execute(config, tmp_path, on_step_update=saturated, cancel_check=cancel.is_set))
    await asyncio.wait_for(waiting.wait(), 2)
    cancel.set()
    assert (await asyncio.wait_for(task, 2)).status == "cancelled"
    assert not (tmp_path / "unexpected").exists()


@pytest.mark.parametrize("parallel", [False, True])
async def test_wait_longer_than_timeout_still_runs(tmp_path, parallel):
    """纯排队超过整个预算后仍能执行，串行和并行入口均适用。"""

    attempts = 0

    async def admit(update):
        """前六次均没有名额，等待至少 1.2 秒。"""

        nonlocal attempts
        if update.status == "running":
            attempts += 1
            return attempts > 6

    config = PreflightConfig(enabled=True, parallel_enabled=parallel, timeout_seconds=1,
                             steps=[step("排队", "print('ok')", [], timeout_seconds=1)])
    result = await asyncio.wait_for(execute(config, tmp_path, on_step_update=admit), 5)
    assert result.status == "success" and "ok" in result.output


async def test_waiting_branch_cannot_extend_running_branch_budget(tmp_path):
    """第二条命令等待时第一条继续耗费预算，第一条结束后的纯等待才暂停。"""

    finished = False
    retries = 0
    admitted = []

    async def admit(update):
        """第一条命令结束后再模拟两轮名额紧张。"""

        nonlocal finished, retries
        if update.step_index == 0 and update.status == "success":
            finished = True
        if update.step_index == 1 and update.status == "running":
            if not finished:
                return False
            retries += 1
            if retries <= 2:
                return False
            admitted.append(update.timeout_seconds)

    config = pipeline([
        step("先执行", "time.sleep(0.55)", []), step("后执行", "time.sleep(0.8)", []),
    ], timeout_seconds=1)
    result = await asyncio.wait_for(execute(config, tmp_path, on_step_update=admit), 5)
    assert result.status == "timed_out" and result.failed_step == "后执行"
    assert len(admitted) == 1 and 0 < admitted[0] < 0.5


async def test_snapshot_hit_keeps_all_parallel_checks_and_offsets(tmp_path):
    """默认分支预热后检查仍须执行，步骤编号与准备阶段分开。"""

    from unittest.mock import AsyncMock
    from teamwork_review_agents.config import parse_config_data
    from teamwork_review_agents.preflight import run_ci_pipeline

    config = parse_config_data({
        "database": {"path": str(tmp_path / "state.db")},
        "providers": {"example": {"kind": "github", "base_url": "https://api.github.com", "token_env": "GITHUB_TOKEN"}},
        "repositories": [{
            "id": "demo", "provider": "example", "project": "org/demo", "workspace": str(tmp_path / "base"),
            "preflight": {
                "enabled": True, "snapshot_enabled": True, "snapshot_paths": ["deps"],
                "prepare_steps": [step("安装", "Path('deps').mkdir(); Path('deps/ok').touch()")],
                "parallel_enabled": True,
                "steps": [step(name, f"assert Path('deps/ok').exists(); Path('{name}').touch()", [])
                          for name in ["a", "b"]],
            },
        }],
    }, tmp_path / "config.yaml")
    for folder, scope in [("main", None), ("pr", (7, "fork"))]:
        cwd = tmp_path / folder
        cwd.mkdir()
        (cwd / "requirements.txt").touch()
        steps = {}
        performance = {}

        async def record(update):
            steps[update.step_index] = update.status

        result = await run_ci_pipeline(
            config, config.repositories[0], cwd=cwd, environment=build_preflight_environment(),
            on_step_update=record, on_output=AsyncMock(), secrets=(), scope=scope, performance=performance,
        )
        assert result.status == "success" and (cwd / "a").exists() and (cwd / "b").exists()
        assert performance["snapshot"] == ("hit" if scope else "miss")
        assert steps == {0: "skipped" if scope else "success", 1: "success", 2: "success"}


async def test_parallel_log_joins_interleaved_lines_before_export_and_analysis(tmp_path, monkeypatch):
    """两个步骤交错分块，错误、计时、末行及导出都保持完整。"""

    import io
    from teamwork_review_agents.ci_analysis import analyze_test_timings
    from teamwork_review_agents.ci_diagnosis_tools import failure_excerpt
    from teamwork_review_agents.preflight import StepExecutionOutcome
    from teamwork_review_agents.preflight_log_uploads import export_ci_log

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    store.create_manual_preflight_run(run_id="test", repository_id="demo", config_revision="v1")
    started, interleaved = asyncio.Event(), asyncio.Event()

    async def chunks(config, *, on_output, **kwargs):
        """固定输出块边界，不依赖进程调度或管道刷新时机。"""

        name = config.steps[0].name
        await on_output(f"\n[{name}]\n")
        if name == "a":
            await on_output("FAI")
            started.set()
            await interleaved.wait()
            await on_output("LED 用例\r")
            await on_output("\nValueEr")
            await on_output("ror: bad")
        else:
            await started.wait()
            await on_output("1.25s call tests/te")
            interleaved.set()
            await on_output("st_demo.py::test_ok\n第二行\n末行")
        return StepExecutionOutcome(status="success")

    async def save(text):
        """写入与真实 CI 相同的逐块记录。"""

        store.append_preflight_log("test", stream="stdout", event_type="output", payload=text)

    monkeypatch.setattr("teamwork_review_agents.preflight._execute_serial_steps", chunks)
    config = pipeline([step("a", requires=[]), step("b", requires=[])])
    result = await asyncio.wait_for(execute(config, tmp_path, on_output=save), timeout=5)
    log = "".join(store.iter_preflight_output("test"))
    assert log == result.output and "[a] FAILED 用例\r\n" in log
    assert "[a] ValueError: bad\n" in log and "[b] 末行\n" in log
    timing = analyze_test_timings(store.iter_preflight_output("test"), {"a", "b"})
    assert timing["slow_files"][0]["step"] == "b" and timing["slow_files"][0]["seconds"] == 1.25
    excerpt = failure_excerpt(store, "test", SecretRedactor([]))
    assert any("[a] ValueError: bad" in item["text"] for item in excerpt)
    exported = io.BytesIO()
    export_ci_log(store, store.get_preflight_run("test"), exported, SecretRedactor([]))
    assert log in exported.read().decode()


async def test_parallel_log_marks_continuations_without_dropping_text(tmp_path, monkeypatch):
    """超长行在限制处显式分段，刚好达到上限的行和末行不会多出空白行。"""

    monkeypatch.setattr("teamwork_review_agents.preflight._PARALLEL_LINE_CHARS", 8)
    config = pipeline([step("a", "print('12345678'); print('abcdefghijklmnop尾', end='')", [])])
    result = await execute(config, tmp_path)
    assert result.output.splitlines() == [
        "[a] 开始执行", "[a] 12345678", "[a] abcdefgh [长行未完]",
        "[a] [续行] ijklmnop [长行未完]", "[a] [续行] 尾",
    ]


async def test_capacity_fifo_across_connections_and_cancel(tmp_path):
    """不同实例按首次申请排队，先抢到写锁的后来者不能插队，取消释放队首。"""

    from teamwork_review_agents.ci_performance import command_notification

    store = StateStore(tmp_path / "state.db")
    store.initialize()
    other = StateStore(store.path)
    for run in ("active", "first", "second", "last"):
        store.create_manual_preflight_run(run_id=run, repository_id=run, config_revision="test")
        store.initialize_preflight_steps(run, [step("检查")])

    def claim(run):
        """模拟其他数据库连接上的工作线程。"""

        return other.update_preflight_step(run, 0, status="running", concurrency_limit=1)

    assert claim("active")
    assert not claim("first")
    assert not claim("second")
    assert not claim("first")
    with command_notification(store.path) as wake:
        await asyncio.to_thread(store.update_preflight_step, "active", 0, status="success")
        await asyncio.wait_for(wake.wait(), 1)
    assert not claim("last")
    assert not claim("second")
    assert store.request_cancel_preflight("first")
    assert not claim("last")
    assert claim("second")
    store.finish_preflight_run(PreflightResult(run_id="second", repository_id="second", head_sha="", status="error"))
    assert claim("last")
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM preflight_step_queue").fetchone()[0] == 0
