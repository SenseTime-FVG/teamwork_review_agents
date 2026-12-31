"""同一运行器上的双进程 pytest。两个进程独立收集，父进程核对完整的用例清单。"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

# 取自全量计时和 Windows 日志，单位为秒。只影响分配，不限制运行时间或测试选择。
POSIX_COST = {
    "test_repository_remote.py": 27, "test_preflight_rerun.py": 17, "test_ci_performance.py": 17,
    "test_workspace_cleanup.py": 16, "test_ci_parallel.py": 16, "test_workspace.py": 14,
    "test_backend_update.py": 14, "test_sub_agent_waiting.py": 13, "test_process_manager.py": 13,
}
WINDOWS_COST = {
    "test_workspace_cleanup.py": 90, "test_process_manager.py": 46, "test_sub_agent_waiting.py": 33,
    "test_preflight.py": 29, "test_sandbox_git.py": 25, "test_quick_setup.py": 22,
}


def assignments(nodes: list[str]) -> dict[str, int]:
    """耗时大的文件先放入较轻的一组，新文件以用例数估计，保持文件级夹具完整。"""

    costs = WINDOWS_COST if sys.platform == "win32" else POSIX_COST
    files = Counter(node.split("::", 1)[0] for node in nodes)
    weights = {file: costs.get(Path(file).name, 1 + min(count / 20, 6)) for file, count in files.items()}
    groups = {}
    load = [0.0, 0.0]
    for file in sorted(files, key=lambda path: (-weights[path], path)):
        group = 0 if load[0] <= load[1] else 1
        groups[file] = group
        load[group] += weights[file]
    return groups


def worker(directory: Path, index: int, args: list[str]) -> int:
    """沿用原有 pytest 参数与默认收集规则，临时目录隔离，禁止并发写入 pytest 缓存。"""

    sys.path.insert(0, str(Path.cwd()))
    import pytest

    manifest = {}

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(config, items):
        """保留本组文件并通知 pytest 其余用例移交另一组。"""

        nodes = [item.nodeid for item in items]
        groups = assignments(nodes)
        keep, other = [], []
        for item in items:
            bucket = keep if groups[item.nodeid.split("::", 1)[0]] == index else other
            bucket.append(item)
        config.hook.pytest_deselected(items=other)
        items[:] = keep
        manifest["all"] = nodes

    def pytest_collection_finish(session):
        """记录所有插件处理完毕后真正保留的用例。"""

        manifest["selected"] = [item.nodeid for item in session.items]

    from types import SimpleNamespace
    plugin = SimpleNamespace(pytest_collection_modifyitems=pytest_collection_modifyitems,
                             pytest_collection_finish=pytest_collection_finish)
    code = pytest.main([*args, "-p", "no:cacheprovider", f"--basetemp={directory / str(index)}"], plugins=[plugin])
    # 异常退出没有完成标记，不能只根据返回码判为成功。
    (directory / f"{index}.json").write_text(json.dumps(manifest), encoding="utf-8")
    return int(code)


def verify(first: dict, second: dict) -> bool:
    """核对完整集合、参数化用例和两组并集，收集差异必须打断检查。"""

    all_nodes = Counter(first["all"])
    left, right = Counter(first["selected"]), Counter(second["selected"])
    return bool(all_nodes and all_nodes == Counter(second["all"]) == left + right and not left & right)


def main(args: list[str]) -> int:
    """任一分组失败均保留失败结论，另一组仍输出自己的测试结果。"""

    with TemporaryDirectory(prefix="tra-tests-") as tmp:
        children = []
        try:
            for index in range(2):
                children.append(subprocess.Popen([sys.executable, "-u", __file__, "--worker", tmp, str(index), *args]))
            codes = [child.wait() for child in children]
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        if any(codes):
            print(f"测试进程退出码 {codes}", file=sys.stderr)
            return 1
        reports = [json.loads((Path(tmp) / f"{index}.json").read_text(encoding="utf-8")) for index in range(2)]
        if not verify(*reports):
            print("两组测试收集结果不一致，或存在遗漏、重复", file=sys.stderr)
            return 1
        print(f"已核对 {len(reports[0]['all'])} 个用例，分组无遗漏或重叠。")
        return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        sys.exit(worker(Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4:]))
    sys.exit(main(sys.argv[1:]))
