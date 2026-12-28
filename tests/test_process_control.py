"""跨平台进程创建与进程树回收测试。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from teamwork_review_agents import process_control
from teamwork_review_agents.process_control import (
    hidden_process_options,
    iter_process_commands,
    pid_exists,
    process_group_options,
    process_started_at,
    terminate_process,
)


@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_hidden_and_detached_process_flags(monkeypatch, platform) -> None:
    """精确检查窗口与进程组位掩码，防止误用优先级标志或混合互斥标志。"""

    # 只替换模块持有的系统信息，避免改变 pytest 和 pathlib 看到的平台。
    monkeypatch.setattr(process_control, "os", SimpleNamespace(name=platform))
    assert process_control._WINDOWS_CREATE_NO_WINDOW == 0x08000000
    if platform == "nt":
        assert hidden_process_options() == {"creationflags": 0x08000000}
        assert process_group_options() == {"creationflags": 0x08000200}
        assert process_group_options(detached=True) == {"creationflags": 0x00000208}
    else:
        assert hidden_process_options() == {}
        assert process_group_options() == {"start_new_session": True}
        assert process_group_options(detached=True) == {"start_new_session": True}


def test_process_group_options_match_current_platform() -> None:
    """子进程组参数必须只使用当前平台支持的字段。"""

    foreground = process_group_options()
    detached = process_group_options(detached=True)
    if os.name == "nt":
        assert "creationflags" in foreground
        assert "start_new_session" not in foreground
        assert foreground["creationflags"] == (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        )
        assert detached["creationflags"] == (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        )
    else:
        assert foreground == {"start_new_session": True}
        assert detached == foreground


def test_process_identity_and_command_discovery_include_current_process() -> None:
    """进程身份和命令枚举应覆盖当前 Python 进程。"""

    assert process_started_at(os.getpid()) is not None
    assert pid_exists(os.getpid())
    discovered = {pid: arguments for pid, arguments, _ in iter_process_commands()}
    assert os.getpid() in discovered
    assert discovered[os.getpid()]


@pytest.fixture
def windows_tree(monkeypatch):
    """用虚拟进程表模拟 Windows 保留的旧父 PID，全部信号只记录到内存。"""

    table = {}
    signals = []
    psutil = process_control.psutil

    def add(pid, parent, started):
        """每个实例绑定一个启动时间，替换同 PID 实例即可模拟身份变化。"""

        def created():
            if started is None:
                raise psutil.AccessDenied(pid)
            return started

        process = SimpleNamespace(
            pid=pid, info={"pid": pid, "ppid": parent, "create_time": started},
            ppid=lambda: parent, create_time=created, status=lambda: psutil.STATUS_RUNNING,
            is_running=lambda: table.get(pid) is process,
            terminate=lambda: signals.append(pid), kill=lambda: signals.append(pid),
        )
        table[pid] = process

    def lookup(pid):
        """已退出的根进程不再出现在进程表中。"""

        if pid not in table:
            raise psutil.NoSuchProcess(pid)
        return table[pid]

    monkeypatch.setattr(process_control, "os", SimpleNamespace(name="nt", getpid=lambda: 30))
    monkeypatch.setattr(process_control, "psutil", SimpleNamespace(
        Process=lookup, process_iter=lambda _attrs: list(table.values()),
        Error=psutil.Error, AccessDenied=psutil.AccessDenied, NoSuchProcess=psutil.NoSuchProcess,
        ZombieProcess=psutil.ZombieProcess, STATUS_ZOMBIE=psutil.STATUS_ZOMBIE, STATUS_DEAD=psutil.STATUS_DEAD,
    ))
    # CLI 复用了旧启动器的父 PID，沿原始 PPID 遍历会绕回 pytest 自身。
    add(10, 40, 1)
    add(20, 10, 2)
    add(30, 20, 3)
    add(40, 30, 4)
    add(50, 40, 5)
    add(60, 50, 5)
    return SimpleNamespace(add=add, table=table, signals=signals)


def test_windows_pid_reuse_filters_every_generation(windows_tree):
    """逐级拒绝早于父节点的整条旧分支，保留等时创建的真实子进程。"""

    tree = windows_tree
    tree.add(70, 50, 4.5)
    tree.add(71, 70, 6)
    tree.add(80, 40, None)
    tree.add(81, 80, 7)
    tracked = set()
    terminate_process(40, tree=True, tracked=tracked)
    assert tree.signals == [60, 50, 40]
    assert {identity.pid for identity in tracked} == {50, 60}


def test_windows_protects_caller_and_ancestors_even_without_root(windows_tree):
    """直接父进程已退出时仍找回真实后代，但不能把调用链当成孤儿一起终止。"""

    tree = windows_tree
    del tree.table[40]
    for pid in (30, 20, 10):
        terminate_process(pid, tree=False)
        terminate_process(pid, tree=True, force=True)
    assert not tree.signals
    terminate_process(40, tree=True, force=True)
    assert tree.signals == [60, 50]


def test_windows_unreadable_root_does_not_assume_missing_parent(windows_tree):
    """存活但无权读取时间的根进程不允许放开后代筛选。"""

    windows_tree.add(70, 30, None)
    windows_tree.add(80, 70, 9)
    terminate_process(70, tree=True)
    assert windows_tree.signals == [70]


@pytest.mark.parametrize("reused,expected", [(40, []), (50, [40])])
def test_windows_pid_replaced_during_enumeration(windows_tree, monkeypatch, reused, expected):
    """取得进程表后根或中间节点换了身份，不能用旧快照清理该分支。"""

    def snapshot(_attrs):
        processes = list(windows_tree.table.values())
        windows_tree.add(reused, 0, 8)
        return processes

    monkeypatch.setattr(process_control.psutil, "process_iter", snapshot)
    terminate_process(40, tree=True)
    assert windows_tree.signals == expected


def test_windows_saved_identities_recheck_ancestry_and_pid(windows_tree):
    """服务收尾的身份快照也排除调用链，不能把已复用的 PID 交给终止调用。"""

    tree = windows_tree
    tree.add(70, 50, 4.5)
    saved = process_control.descendant_process_identities(40)
    assert [item.pid for item in saved] == [50, 60]
    tree.add(60, 50, 8)
    protected = tuple(process_control.ProcessIdentity(pid, f"{tree.table[pid].create_time():.6f}")
                      for pid in (30, 20, 10))
    process_control.terminate_process_identities(saved + protected, force=True)
    assert tree.signals == [50]


def test_terminate_process_reclaims_descendant_tree(tmp_path) -> None:
    """终止独立进程组时必须同时回收其后代进程。"""

    child_pid_file = tmp_path / "child.pid"
    parent_code = (
        "import subprocess,sys,time; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); "
        "open(sys.argv[1],'w',encoding='utf-8').write(str(child.pid)); "
        "time.sleep(30)"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_code, str(child_pid_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **process_group_options(),
    )
    child_pid = 0
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not child_pid_file.exists():
            time.sleep(0.05)
        assert child_pid_file.exists()
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))

        terminate_process(parent.pid, force=False, tree=True)
        parent.wait(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and pid_exists(child_pid):
            time.sleep(0.05)
        assert not pid_exists(child_pid)
    finally:
        if parent.poll() is None:
            terminate_process(parent.pid, force=True, tree=True)
            parent.wait(timeout=5)
        if child_pid and pid_exists(child_pid):
            terminate_process(child_pid, force=True, tree=False)


def test_terminate_process_reclaims_descendant_in_separate_session(tmp_path) -> None:
    """后代自行创建独立会话后仍必须被进程树终止逻辑回收。"""

    child_pid_file = tmp_path / "separate-child.pid"
    parent_code = (
        "import subprocess,sys,time; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],"
        "start_new_session=True); "
        "open(sys.argv[1],'w',encoding='utf-8').write(str(child.pid)); "
        "time.sleep(30)"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_code, str(child_pid_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **process_group_options(),
    )
    child_pid = 0
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not child_pid_file.exists():
            time.sleep(0.05)
        assert child_pid_file.exists()
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))

        terminate_process(parent.pid, force=False, tree=True)
        parent.wait(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and pid_exists(child_pid):
            time.sleep(0.05)
        assert not pid_exists(child_pid)
    finally:
        if parent.poll() is None:
            terminate_process(parent.pid, force=True, tree=True)
            parent.wait(timeout=5)
        if child_pid and pid_exists(child_pid):
            terminate_process(child_pid, force=True, tree=False)


def test_terminate_process_finds_descendant_after_parent_exits(tmp_path) -> None:
    """直接父进程退出后仍应按原父 PID 找回并结束后代。"""

    child_pid_file = tmp_path / "orphan-child.pid"
    parent_code = (
        "import subprocess,sys; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); "
        "open(sys.argv[1],'w',encoding='utf-8').write(str(child.pid))"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_code, str(child_pid_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **process_group_options(),
    )
    child_pid = 0
    try:
        parent.wait(timeout=5)
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))

        terminate_process(parent.pid, force=True, tree=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and pid_exists(child_pid):
            time.sleep(0.05)
        assert not pid_exists(child_pid)
    finally:
        if child_pid and pid_exists(child_pid):
            terminate_process(child_pid, force=True, tree=False)
