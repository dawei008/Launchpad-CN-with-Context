"""单个测试的时限：仓库里每一份 pytest 配置都写着十分钟，到时结束所在的进程。

两件事：
  1. 每一份 pytest 配置（各包的 pyproject.toml、根目录的 pytest.ini）都有 timeout = 600 和
     timeout_method = thread，管着它的锁文件里有 pytest-timeout。新加一个包而忘了写，这里失败。
  2. 没有装 pytest-timeout 的 Python（门禁轻的几段用的就是手边的 python3）由根目录的 conftest.py
     顶上：到时把各线程的栈写到 stderr，进程以 1 退出。这里在临时目录里用真的 pytest 跑一遍。

故意跑不完的那个用例只空转、不占内存，子进程另有 60 秒的上限。
"""
from __future__ import annotations

import configparser
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tomllib

REPO = pathlib.Path(__file__).resolve().parents[3]
LIMIT = 600
CONFIG_NAMES = {"pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg"}
_NEVER_ENTER = {"node_modules", "target", "dist", "cdk.out", "smithy-generated", "__pycache__"}


def _config_files() -> list[pathlib.Path]:
    """仓库里可能配置 pytest 的文件：有 git 时取被跟踪的和新加还没提交的，没有（不是 git 仓库的副本）就走一遍目录。"""
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--cached", "--others", "--exclude-standard"], capture_output=True)
    if out.returncode == 0:
        names = [name for name in out.stdout.decode("utf-8", "surrogateescape").split("\0") if name]
        return sorted(REPO / name for name in names if pathlib.PurePosixPath(name).name in CONFIG_NAMES)
    found = []
    for directory, subdirectories, files in os.walk(REPO):
        subdirectories[:] = [name for name in subdirectories if name not in _NEVER_ENTER and not name.startswith(".")]
        found += [pathlib.Path(directory) / name for name in files if name in CONFIG_NAMES]
    return sorted(found)


def _pytest_options(path: pathlib.Path) -> dict[str, object] | None:
    """这个文件里的 pytest 配置；它不配置 pytest 就是 None。"""
    if path.name == "pyproject.toml":
        return tomllib.loads(path.read_text(encoding="utf-8")).get("tool", {}).get("pytest", {}).get("ini_options")
    parser = configparser.ConfigParser()
    parser.read(path, encoding="utf-8")
    section = "pytest" if path.name != "setup.cfg" else "tool:pytest"
    return dict(parser[section]) if parser.has_section(section) else None


def _configured() -> dict[pathlib.Path, dict[str, object]]:
    found = {path: _pytest_options(path) for path in _config_files()}
    return {path: options for path, options in found.items() if options is not None}


def test_every_pytest_configuration_ends_a_test_after_ten_minutes():
    configured = _configured()
    names = {path.relative_to(REPO).as_posix() for path in configured}
    # 这几份一定在：少了哪一份，就是遍历出了问题，而不是"都合格"。
    assert {"pytest.ini", "coa/pyproject.toml", "launchpad/backend/pyproject.toml", "launchpad/infra/pyproject.toml"} <= names
    wrong = {path.relative_to(REPO).as_posix(): (options.get("timeout"), options.get("timeout_method"))
             for path, options in configured.items()
             if (str(options.get("timeout")), options.get("timeout_method")) != (str(LIMIT), "thread")}
    assert wrong == {}


def test_every_locked_environment_that_runs_such_a_suite_installs_the_plugin():
    locks = set()
    for path in _configured():
        if path.name != "pyproject.toml":
            continue
        lock = next((parent / "uv.lock" for parent in path.parents if (parent / "uv.lock").is_file()), None)
        assert lock is not None and REPO in lock.parents, f"{path} 上面没有锁文件"
        locks.add(lock)
    assert len(locks) >= 3
    for lock in sorted(locks):
        assert 'name = "pytest-timeout"' in lock.read_text(encoding="utf-8"), lock
        manifest = tomllib.loads((lock.parent / "pyproject.toml").read_text(encoding="utf-8"))
        assert any(str(entry).startswith("pytest-timeout") for entry in manifest["dependency-groups"]["dev"]), lock.parent


# ---- 没有 pytest-timeout 时，根目录的 conftest.py 顶上 ----

SPINS = """\
import threading

import pytest


@pytest.mark.{mark}
def test_waits_for_a_thread_that_never_ends():
    def spin():
        while True:
            pass

    thread = threading.Thread(target=spin, daemon=True)
    thread.start()
    thread.join()
"""

WITHIN = """\
import pytest


@pytest.mark.timeout(30)
def test_passes():
    assert True
"""


def _suite(tmp_path: pathlib.Path, *, limit: int, tests: dict[str, str]) -> pathlib.Path:
    """临时目录里的一套测试，带着仓库根目录的 conftest.py 和一份只改了秒数的 pytest.ini。"""
    shutil.copy(REPO / "conftest.py", tmp_path / "conftest.py")
    text = (REPO / "pytest.ini").read_text(encoding="utf-8")
    assert f"timeout = {LIMIT}\n" in text
    (tmp_path / "pytest.ini").write_text(text.replace(f"timeout = {LIMIT}\n", f"timeout = {limit}\n"), encoding="utf-8")
    for name, body in tests.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    return tmp_path


def _run(suite: pathlib.Path, *extra: str) -> subprocess.CompletedProcess:
    # -p no:timeout：这台机器的 python3 装了 pytest-timeout 也照样走 conftest.py 这一边。
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    return subprocess.run([sys.executable, "-m", "pytest", "-v", "-p", "no:timeout", "-p", "no:cacheprovider", *extra],
                          cwd=suite, env=env, capture_output=True, text=True, timeout=60)


def test_a_test_over_its_own_limit_ends_the_process_and_the_tests_before_it_have_passed(tmp_path):
    suite = _suite(tmp_path, limit=LIMIT, tests={
        "test_a_normal.py": "def test_passes():\n    assert True\n",
        "test_b_runaway.py": SPINS.format(mark="timeout(1)"),
    })
    done = _run(suite)
    assert done.returncode == 1
    assert "test_a_normal.py::test_passes PASSED" in done.stdout
    assert "test_b_runaway.py::test_waits_for_a_thread_that_never_ends ran longer than its 1 s limit" in done.stderr
    assert "in spin" in done.stderr                       # 空转的那个线程的栈也在
    assert " passed in " not in done.stdout               # 进程是被结束的，没有走到小结


def test_the_limit_of_the_configuration_applies_to_a_test_that_names_none(tmp_path):
    suite = _suite(tmp_path, limit=1, tests={"test_runaway.py": SPINS.format(mark="filterwarnings('default')")})
    done = _run(suite)
    assert done.returncode == 1
    assert "ran longer than its 1 s limit" in done.stderr


def test_a_test_within_its_limit_is_left_alone_and_nothing_is_an_unknown_option_or_mark(tmp_path):
    suite = _suite(tmp_path, limit=LIMIT, tests={
        "test_fine.py": WITHIN,
    })
    done = _run(suite, "-W", "error", "--strict-markers")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "1 passed" in done.stdout


# ---- 变异检查的临时副本里也有这个时限 ----


def test_a_test_that_never_ends_in_a_mutation_copy_is_ended_by_the_limit(tmp_path):
    """coa/e2e-cn/tests/run_mutations.py 在临时目录里的副本上跑 pytest：副本里带着根目录的 pytest.ini。"""
    spec = importlib.util.spec_from_file_location("run_mutations_under_test", REPO / "coa" / "e2e-cn" / "tests" / "run_mutations.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    copy = module.copy_for_a_mutation(str(tmp_path))
    assert (copy / "pytest.ini").read_text(encoding="utf-8") == (REPO / "pytest.ini").read_text(encoding="utf-8")
    (copy / "tests" / "test_zz_runaway.py").write_text(SPINS.format(mark="timeout(1)"), encoding="utf-8")
    done = _run(copy, "tests/test_zz_runaway.py")
    assert done.returncode == 1
    assert "test_zz_runaway.py::test_waits_for_a_thread_that_never_ends ran longer than its 1 s limit" in done.stderr
