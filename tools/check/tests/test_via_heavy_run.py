"""tools/check/via-heavy-run.sh：仓库里自己起 pytest 的脚本和 make 目标经它跑。

设了 HEAVY_RUN 就把命令交给那个排队脚本（带内存上限；--now 是不排队的那种），没设就直接跑；
命令已经在内存上限之下（它是被排队脚本起的）也直接跑，不占着一个名额再等一个。

"是不是已经在上限之下"读的是进程自己的 cgroup。这个测试本身可能就跑在排队脚本里，所以用脚本留的两个变量把
那两处指到临时文件上，不看这台机器的真实状态。
"""
from __future__ import annotations

import ast
import functools
import os
import pathlib
import re
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[3]
SCRIPT = REPO / "tools" / "check" / "via-heavy-run.sh"


@pytest.fixture
def world(tmp_path):
    """一个记下自己参数的假排队脚本，和一份假的 cgroup：memory.max 默认是 max（没有上限）。"""
    log = tmp_path / "queue.log"
    queue = tmp_path / "heavy-run"
    queue.write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ "$1" = --now ] && shift\nexec "$@"\n', encoding="utf-8")
    queue.chmod(0o755)
    (tmp_path / "cgroup").write_text("0::/user.slice/run-r0.scope\n", encoding="utf-8")
    limit = tmp_path / "fs" / "user.slice" / "run-r0.scope" / "memory.max"
    limit.parent.mkdir(parents=True)
    limit.write_text("max\n", encoding="utf-8")

    def run(*argv: str, heavy_run: str | None = str(queue)) -> subprocess.CompletedProcess:
        env = {"PATH": os.environ["PATH"], "LPCOA_CGROUP_FILE": str(tmp_path / "cgroup"), "LPCOA_CGROUP_ROOT": str(tmp_path / "fs")}
        if heavy_run is not None:
            env["HEAVY_RUN"] = heavy_run
        return subprocess.run([str(SCRIPT), *argv], env=env, capture_output=True, text=True, timeout=30)

    run.log, run.limit = log, limit
    return run


def test_without_the_variable_the_command_runs_directly(world):
    for unset in (None, ""):
        done = world("sh", "-c", "echo ran; exit 7", heavy_run=unset)
        assert (done.returncode, done.stdout) == (7, "ran\n")
    assert not world.log.exists()


def test_with_the_variable_a_suite_waits_for_a_slot_and_a_quick_run_does_not(world):
    assert world("echo", "suite").stdout == "suite\n"
    assert world("--now", "echo", "one file").stdout == "one file\n"
    assert world.log.read_text(encoding="utf-8").splitlines() == ["echo suite", "--now echo one file"]


def test_the_exit_status_is_the_commands(world):
    assert world("sh", "-c", "exit 5").returncode == 5
    assert world("--now", "sh", "-c", "exit 6").returncode == 6


def test_a_command_already_under_a_memory_cap_does_not_queue_again_and_says_which_cap_it_found(world):
    world.limit.write_text("34359738368\n", encoding="utf-8")
    for argv in (("echo", "inside"), ("--now", "echo", "inside")):
        done = world(*argv)
        assert done.stdout == "inside\n"
        assert done.stderr == ("via-heavy-run.sh: not through $HEAVY_RUN: already under a memory cap of "
                               "34359738368 bytes (cgroup /user.slice/run-r0.scope)\n")
    assert not world.log.exists()


def test_it_says_nothing_when_it_runs_directly_for_want_of_the_variable_or_through_the_queue(world):
    world.limit.write_text("34359738368\n", encoding="utf-8")
    assert world("echo", "x", heavy_run=None).stderr == ""        # 没设变量：直接跑，一声不出
    world.limit.write_text("max\n", encoding="utf-8")
    assert world("echo", "x").stderr == ""


def test_a_cgroup_that_cannot_be_read_counts_as_no_cap(world):
    world.limit.unlink()
    assert world("echo", "x").stdout == "x\n"
    assert world.log.read_text(encoding="utf-8").splitlines() == ["echo x"]


def test_a_queue_script_that_is_not_there_fails_instead_of_running_without_the_cap(world, tmp_path):
    done = world("echo", "x", heavy_run=str(tmp_path / "missing"))
    assert done.returncode != 0 and done.stdout == ""


def test_no_command_is_a_usage_error(world):
    assert world().returncode == 2 and world("--now").returncode == 2


# ---- 变异检查：在入口处把自己经它重新起一次 ----

MUTATIONS = REPO / "coa" / "e2e-cn" / "tests" / "run_mutations.py"


def _mutations(world, tmp_path, *, heavy_run: bool = True) -> subprocess.CompletedProcess:
    """只点一个不存在的变异编号：脚本走完入口、什么都不跑就结束。"""
    env = {"PATH": os.environ["PATH"], "LPCOA_CGROUP_FILE": str(tmp_path / "cgroup"), "LPCOA_CGROUP_ROOT": str(tmp_path / "fs")}
    if heavy_run:
        env["HEAVY_RUN"] = str(tmp_path / "heavy-run")
    return subprocess.run([sys.executable, str(MUTATIONS), "NO-SUCH-MUTATION"], env=env, capture_output=True, text=True, timeout=60)


def test_the_mutation_check_puts_itself_under_the_queue_script_once(world, tmp_path):
    done = _mutations(world, tmp_path)
    assert done.returncode == 0 and "survivors: none; not applied: none" in done.stdout, done.stderr
    assert world.log.read_text(encoding="utf-8").splitlines() == [f"{sys.executable} {MUTATIONS} NO-SUCH-MUTATION"]


def test_the_mutation_check_runs_directly_without_the_variable_or_under_an_existing_cap(world, tmp_path):
    done = _mutations(world, tmp_path, heavy_run=False)
    assert done.returncode == 0 and "survivors: none" in done.stdout and done.stderr == ""
    world.limit.write_text("2147483648\n", encoding="utf-8")
    done = _mutations(world, tmp_path)
    assert done.returncode == 0 and "survivors: none" in done.stdout
    assert "already under a memory cap of 2147483648 bytes" in done.stderr
    assert not world.log.exists()


# ---- 仓库里自己起 pytest 的入口都经它 ----
#
# 不靠一份文件名单：扫仓库里每一个脚本、Makefile、package.json / project.json、任务和流水线的配置、Python 文件，
# 找出起 pytest 的地方。起了而不经 via-heavy-run.sh 的，除非在下面的例外里写着理由，这里失败。
#
# 怎样算"起 pytest"：
#   脚本和配置里的一行命令：`uv run … pytest`、`-m pytest`，或 pytest 站在命令的位置上；
#   Python 里：一个参数列表（list / tuple）里有 "pytest" 这一项，`pytest.main(...)`，
#   或者交给 subprocess / os.system 的一整条命令字符串。注释、文档字符串、报错文字不算。
# 怎样算"经它"：那一条命令（续行算在一起）或那个参数列表里，pytest 之前有 via-heavy-run.sh，
#   或者有一个指着它的变量（`$(VIA)`、`"$VIA"`、`VIA_HEAVY_RUN`），并且这个文件里确实写着 via-heavy-run.sh。

# 例外：路径 -> 理由（一行一条）。一条点不到任何"起 pytest 的地方"的例外也算失败：改掉了就把它删掉。
EXCEPTIONS = {
    "tools/check/gates.py": "门禁入口自己把排队脚本放在这些步骤前面（Runner._argv：重的段排队，轻的段 --now），test_gates.py 守着",
    "tools/check/tests/test_pytest_time_limit.py": "测试自己起的几个小套件（临时目录里，各带 60 秒上限），跑在已经在上限之下的那个 pytest 里面",
    "coa/e2e-cn/tests/run_mutations.py": "几百次很短的 pytest：每次套一层会起几百个作用域，所以它在入口处经 via-heavy-run.sh 把自己重新起一次，整段在一个上限之下（下面有测试）",
}
# 旁边要是有 internal 包，它自己的例外也并进来；没有这个包就只用上面这张表。
try:
    from internal import pytest_entry_exceptions as _internal
except ImportError:
    _internal = None
EXCEPTIONS = {**EXCEPTIONS, **getattr(_internal, "EXCEPTIONS", {})}

# 一定扫得到的几处：哪一处没扫到，是扫描坏了，不是"都合格"。
KNOWN = {"launchpad/scripts/verify.sh", "launchpad/Makefile", "launchpad/samples/byoc/check.sh", "coa/Makefile",
         "coa/infra/package.json", "coa/packages/vkg/project.json", "tools/check/gates.py"}

_COMMAND = re.compile(
    r"""\buv\s+run\s+(?:--\S+\s+)*pytest\b          # uv run [--frozen …] pytest
      | -m\s+pytest\b                                # python -m pytest
      | (?:^|[;&|(]\s*|\bexec\s+|\bthen\s+|\bdo\s+|--\s+|:\s*"|=\s*")\s*pytest(?=\s|"|$)   # pytest 在命令的位置上
    """, re.VERBOSE)
_HELPER = re.compile(r"""via-heavy-run\.sh|\$\(VIA\)|"?\$\{?VIA\}?"?|VIA_HEAVY_RUN""")
_NEVER_ENTER = {"node_modules", "target", "dist", "cdk.out", "smithy-generated", "__pycache__"}
_TEXT_SUFFIXES = {".sh", ".bash", ".mk", ".yml", ".yaml", ".toml"}
_TEXT_NAMES = {"Makefile", "makefile", "GNUmakefile", "package.json", "project.json"}


def _repository_files() -> list[pathlib.Path]:
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         capture_output=True)
    if out.returncode == 0:
        names = [name for name in out.stdout.decode("utf-8", "surrogateescape").split("\0") if name]
        return sorted(path for path in (REPO / name for name in names) if path.is_file())
    found = []          # 这份副本不是 git 仓库
    for directory, subdirectories, files in os.walk(REPO):
        subdirectories[:] = [name for name in subdirectories if name not in _NEVER_ENTER and not name.startswith(".")]
        found += [pathlib.Path(directory) / name for name in files]
    return sorted(found)


def _kind(path: pathlib.Path) -> str | None:
    """这个文件按哪一种读：python、text（脚本和配置），还是不看。"""
    if path.suffix == ".py":
        return "python"
    if path.suffix in _TEXT_SUFFIXES or path.name in _TEXT_NAMES:
        return "text"
    if path.suffix == "" and os.access(path, os.X_OK):       # 没有后缀的可执行脚本
        with open(path, "rb") as handle:
            first = handle.readline(200)
        if first.startswith(b"#!"):
            return "python" if b"python" in first else "text"
    return None


def _text_starts(text: str) -> list[tuple[int, bool]]:
    """（行号，是否经 via-heavy-run.sh）：脚本或配置里每一条起 pytest 的命令。"""
    found, lines, index = [], text.splitlines(), 0
    while index < len(lines):
        first = index
        command = lines[index]
        while command.rstrip().endswith("\\") and index + 1 < len(lines):      # 续行算一条
            index += 1
            command = command.rstrip()[:-1] + " " + lines[index]
        index += 1
        if command.lstrip().startswith(("#", "//")):
            continue
        hit = _COMMAND.search(command)
        if hit:
            routed = bool(_HELPER.search(command[:hit.start()])) and "via-heavy-run.sh" in text
            found.append((first + 1, routed))
    return found


def _python_starts(text: str) -> list[tuple[int, bool]]:
    """（行号，是否经 via-heavy-run.sh）：Python 文件里每一处起 pytest 的地方。"""
    if "pytest" not in text:
        return []
    found = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.List | ast.Tuple) and any(
                isinstance(item, ast.Constant) and item.value == "pytest" for item in node.elts):
            segment = ast.get_source_segment(text, node) or ""
            found.append((node.lineno, bool(_HELPER.search(segment)) and "via-heavy-run.sh" in text))
        elif isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name == "pytest.main":
                found.append((node.lineno, False))
            elif name.rsplit(".", 1)[-1] in {"run", "Popen", "call", "check_call", "check_output", "system"}:
                for argument in node.args[:1]:
                    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                        hit = _COMMAND.search(argument.value)
                        if hit:
                            found.append((node.lineno, bool(_HELPER.search(argument.value[:hit.start()]))))
    return sorted(found)


@functools.cache
def _pytest_starts() -> dict[str, list[tuple[int, bool]]]:
    """文件 -> 它里面起 pytest 的地方。"""
    starts = {}
    for path in _repository_files():
        kind = _kind(path)
        if kind is None:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        found = _python_starts(text) if kind == "python" else _text_starts(text)
        if found:
            starts[path.relative_to(REPO).as_posix()] = found
    return starts


def test_every_place_that_starts_pytest_goes_through_the_helper_or_is_a_named_exception():
    starts = _pytest_starts()
    assert KNOWN <= set(starts), sorted(KNOWN - set(starts))
    direct = {name: [line for line, routed in found if not routed]
              for name, found in starts.items() if name not in EXCEPTIONS}
    direct = {name: lines for name, lines in direct.items() if lines}
    assert direct == {}, "这些地方直接起 pytest，没有经 tools/check/via-heavy-run.sh：" + repr(direct)


def test_every_exception_still_names_a_place_that_starts_pytest():
    starts = _pytest_starts()
    stale = sorted(name for name in EXCEPTIONS if not any(not routed for _, routed in starts.get(name, [])))
    assert stale == [], stale


@pytest.mark.parametrize(("line", "starts"), [
    ("uv run pytest tests/unit -q", True),
    ("uv run --frozen --no-sync pytest entry/tests/test_x.py", True),
    ('$PY -m pytest -q "$HERE/tests"', True),
    ("\tcd backend && pytest -q", True),
    ('    "test": "jest && pytest test/lambdas"', True),
    ("mise exec -- pytest tests", True),
    ('    "pytest>=8.0",', False),
    ("[tool.pytest.ini_options]", False),
    ("pip install pytest pytest-timeout", False),
    ("echo run pytest by hand", False),
])
def test_what_the_scan_takes_for_a_command_that_starts_pytest(line, starts):
    assert bool(_text_starts(line)) is starts


def test_the_scan_reads_a_continued_command_as_one_and_wants_the_helper_before_pytest():
    script = 'VIA=tools/check/via-heavy-run.sh\ncd backend && \\\n  "$VIA" --now uv run pytest -q\nuv run pytest tests "$VIA"\n'
    assert _text_starts(script) == [(2, True), (4, False)]
    assert _text_starts('"$VIA" uv run pytest -q\n') == [(1, False)], "指着它的变量要在这个文件里真的指着它"


def test_the_scan_finds_pytest_in_python_argument_lists_and_not_in_text_about_it():
    source = (
        'import subprocess, sys\n'
        '"""Run with: uv run pytest tests -q"""\n'
        'VIA_HEAVY_RUN = "tools/check/via-heavy-run.sh"\n'
        'subprocess.run([sys.executable, "-m", "pytest", "tests"])\n'
        'subprocess.run([VIA_HEAVY_RUN, "uv", "run", "pytest", "tests"])\n'
        'subprocess.run("uv run pytest tests", shell=True)\n'
        'message = "uv run pytest tests failed"\n'
    )
    assert _python_starts(source) == [(4, False), (5, True), (6, False)]
