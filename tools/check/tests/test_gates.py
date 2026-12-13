"""顶层门禁入口 tools/check/gates.py：顺序、分组、排队、一段失败后怎么走、汇总的内容。

真的门禁（装依赖、整套测试、合成）不在这里跑。跑的那几个用例把各段换成几条 echo 之类的小命令，
在临时目录里的一次性仓库上走完整个流程，核对的是入口自己的行为。
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys

import pytest

CHECK = pathlib.Path(__file__).resolve().parents[1]
REPO = CHECK.parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("gates_under_test", CHECK / "gates.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


G = _load()
ORDER = ["scan", "version", "tools", "platform", "integration", "coa-setup", "coa-lint", "coa-test",
         "coa-infra-py", "coa-test-repo", "coa-synth", "lp-setup", "lp-verify"]


# ---- 段的清单 ----


def test_the_order_is_fixed():
    assert [section.id for section in G.sections()] == ORDER


def test_the_light_sections_are_not_queued_and_every_product_section_is():
    heavy = {section.id for section in G.sections() if section.heavy}
    assert heavy == set(G.GROUPS["coa"]) | set(G.GROUPS["launchpad"])
    assert set(G.GROUPS["light"]) == set(ORDER) - heavy
    assert sorted(name for group in G.GROUPS.values() for name in group) == sorted(ORDER), "每一段恰好属于一个分组"


def test_what_depends_on_installing_dependencies():
    needs = {section.id: section.needs for section in G.sections()}
    assert {name for name, need in needs.items() if need == "coa-setup"} == set(G.GROUPS["coa"]) - {"coa-setup"}
    assert needs["lp-verify"] == "lp-setup"
    assert all(needs[name] is None for name in (*G.GROUPS["light"], "coa-setup", "lp-setup"))


def test_every_path_a_section_names_exists():
    for section in G.sections():
        for step in section.steps:
            assert (REPO / step.cwd).is_dir(), (section.id, step.cwd)
            for part in step.argv:
                if part.startswith(("tools/", "platform/", "integration/")):
                    assert (REPO / part).exists(), (section.id, part)


def test_every_test_directory_outside_the_products_is_in_a_section():
    """tools/、platform/、integration/ 下新加一个测试目录而没有接进门禁，这里会红。"""
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "tools", "platform", "integration"],
                         capture_output=True, text=True, check=True).stdout
    have = {str(pathlib.PurePosixPath(name).parent) for name in out.splitlines()
            if pathlib.PurePosixPath(name).name.startswith("test_") and name.endswith(".py")}
    run = {part for section in G.sections() if not section.heavy for step in section.steps for part in step.argv}
    # 点名的目录连同它下面的子目录一起被收集
    assert {directory for directory in have if not any(directory == part or directory.startswith(part + "/") for part in run)} == set()


# 门禁之外的测试目录：每一个写明为什么不在门禁里、在哪里怎么跑。别的测试目录都要有一道门禁跑它。
OUTSIDE_THE_GATE = {
    "coa/tests/engines": "起真的数据库引擎容器（要 Docker），COA_ENGINE_TESTS=1 时才跑：见它的 conftest.py",
}


def _coa_project_test_paths() -> set[str]:
    """COA 各个 nx 项目的 test 目标里 pytest 收集的目录（命令在 coa/ 下执行）。"""
    paths = set()
    for project in (REPO / "coa").rglob("project.json"):
        if "node_modules" in project.parts:
            continue
        target = json.loads(project.read_text(encoding="utf-8")).get("targets", {}).get("test", {})
        words = str(target.get("command") or target.get("options", {}).get("command", "")).split()
        paths.update(f"coa/{words[at + 1]}" for at, word in enumerate(words[:-1]) if word == "pytest")
    return paths


def _launchpad_verify_paths() -> set[str]:
    """Launchpad 的 make verify（scripts/verify.sh）跑的 pytest：后端、infra 和飞书渠道的进程按各自的
    testpaths 收集，scripts/tests 逐个文件点名，BYOC 样例经 samples/byoc/check.sh。"""
    verify = (REPO / "launchpad/scripts/verify.sh").read_text(encoding="utf-8")
    paths = set()
    for project in ("backend", "infra", "channels/feishu"):
        settings = (REPO / f"launchpad/{project}/pyproject.toml").read_text(encoding="utf-8")
        assert 'testpaths = ["tests"]' in settings, project
        assert f'(cd "$ROOT/{project}" && "$VIA"' in verify and "uv run pytest -q" in verify, project
        paths.add(f"launchpad/{project}/tests")
    scripts = REPO / "launchpad/scripts/tests"
    if all(f"../scripts/tests/{test.name}" in verify for test in scripts.glob("test_*.py")):
        paths.add("launchpad/scripts/tests")
    if "samples/byoc/check.sh" in verify and '-m pytest -q -p no:cacheprovider "$HERE/tests"' in (
            REPO / "launchpad/samples/byoc/check.sh").read_text(encoding="utf-8"):
        paths.add("launchpad/samples/byoc/tests")
    return paths


def _gated_test_paths() -> set[str]:
    by_id = {section.id: section for section in G.sections()}
    paths = {part for section in G.sections() if not section.heavy for step in section.steps for part in step.argv
             if "/" in part and (REPO / part).is_dir()}
    for section in ("coa-infra-py", "coa-test-repo"):
        for step in by_id[section].steps:
            paths.update(f"{step.cwd}/{part}" for part in step.argv if "/" in part and (REPO / step.cwd / part).is_dir())
    return paths | _coa_project_test_paths() | _launchpad_verify_paths()


def test_every_test_directory_of_the_repository_is_run_by_a_gate_or_says_why_not():
    """仓库里任何一个放着 test_*.py 的目录，都由某一道门禁收集（点名的目录连同子目录），或者在 OUTSIDE_THE_GATE 里写着为什么不。

    数据服务自带验收的脚本测试（coa/e2e-cn/tests）原来不在任何一道门禁里：验收第 2 项的脚本没跟上控制台的登录页，
    门禁没有一处拦得住，到新装的环境上验收才红。"""
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "*.py"], capture_output=True, text=True, check=True).stdout
    have = {str(pathlib.PurePosixPath(name).parent) for name in out.splitlines()
            if pathlib.PurePosixPath(name).name.startswith("test_") and "/node_modules/" not in name}
    gated = _gated_test_paths()

    def under(directory: str, roots) -> bool:
        return any(directory == root or directory.startswith(root + "/") for root in roots)

    assert {directory for directory in have if not under(directory, gated | set(OUTSIDE_THE_GATE))} == set()
    # 门禁外的每一条都还在，而且确实没有门禁跑它
    for directory in OUTSIDE_THE_GATE:
        assert under(directory, have) and not under(directory, gated), directory


def test_the_data_service_s_acceptance_scripts_are_tested_in_the_light_gate():
    """它们用系统的解释器跑（要 playwright 和 chromium，RUNBOOK 第 8 节），所以在轻的那几段里，不在 COA 的 uv 环境里。"""
    [integration] = [section for section in G.sections() if section.id == "integration"]
    assert [step.name for step in integration.steps] == ["integration/tests", "integration/deploy/tests", "coa/e2e-cn/tests"]
    assert integration.steps[-1].argv[:3] == integration.steps[0].argv[:3] and integration.steps[0].argv[0] == sys.executable
    # 它们的 lint：e2e-cn 不是 nx 项目，make lint 不查它；用 COA 自己的 ruff 和配置（e2e-cn/ruff.toml 接着 ../ruff.toml）
    [lint] = [section for section in G.sections() if section.id == "coa-lint"]
    assert [(step.argv[-3:], step.cwd) for step in lint.steps if "e2e-cn" in step.argv] == [(("ruff", "check", "e2e-cn"), "coa")]


def test_the_synth_names_the_new_environment_and_placeholder_addresses():
    [synth] = [section for section in G.sections() if section.id == "coa-synth"]
    argv = " ".join(synth.steps[0].argv)
    assert "SCL_PREFIX=coa3" in argv and "ENV=v3" in argv and "OUT={tmp}/synth" in argv
    # 文档保留网段（203.0.113.0/24）里的地址，不是谁的地址
    assert "entry_ip_address=203.0.113." in argv and "launchpad_origin=https://203.0.113." in argv


def test_launchpad_is_verified_through_its_own_gate():
    [verify] = [section for section in G.sections() if section.id == "lp-verify"]
    assert (verify.steps[0].argv, verify.steps[0].cwd) == (("make", "verify"), "launchpad")
    names = [step.name for step in verify.steps]
    assert names[:3] == ["make verify", "names at their longest", "console walk"]
    # 后面只可能是这个检出里随内部测试带着的步骤（公开副本里没有）
    assert all(name.startswith("internal: ") for name in names[3:])


def test_the_browser_driven_items_are_walked_on_the_real_console_in_the_whole_gate():
    """数据服务自带验收里由浏览器走的几项，在 make verify 构建了控制台的页面之后，对这个检出的控制台和真的 Keycloak
    走一遍（coa/e2e-cn/tests/console_local/gate.sh）。coa/e2e-cn/tests 的替身是手写的，验收的各项只有在这里碰到
    控制台本身。它不在轻量门禁里；整套门禁里只有它可以说“没跑”（没有 Docker 时）。"""
    [verify] = [section for section in G.sections() if section.id == "lp-verify"]
    [walk] = [step for step in verify.steps if step.name == "console walk"]
    assert walk.argv == ("bash", "coa/e2e-cn/tests/console_local/gate.sh") and walk.cwd == "." and walk.may_skip
    assert (REPO / walk.argv[1]).is_file()
    may_skip = [step.name for section in G.sections() for step in section.steps if step.may_skip]
    assert may_skip[0] == "console walk" and all(name.startswith("internal: ") for name in may_skip[1:])
    assert "lp-verify" not in G.GROUPS["light"]


def test_a_checkout_brings_its_internal_gate_steps_and_one_without_them_has_none(tmp_path, monkeypatch):
    """随内部测试带着的门禁步骤是找出来的，不是写死的：产品目录下某个内部测试目录的下一层、被 git 跟踪的 gate.sh。
    公开副本不带内部测试的目录：那里找不到，lp-verify 就是前三步，照常算数。不是 git 仓库的树（导出时的临时目录）也一样。"""
    def steps(tree):
        monkeypatch.setattr(G, "REPO", tree)
        G._internal_steps.cache_clear()
        try:
            return G._internal_steps("sample")
        finally:
            G._internal_steps.cache_clear()

    def path(step, under="pkg"):          # 规则自己的写法填上名字：一个脚本该在的位置
        return G._INTERNAL_STEP.format(product="sample").replace("**", under).replace("*", step)

    bare = tmp_path / "bare"
    bare.mkdir()
    assert steps(bare) == ()                                        # 不是 git 仓库
    repo = tmp_path / "repo"
    is_a_step = [path("probe"), path("walk", under="deep/er")]
    is_not = [
        path("probe").replace("/gate.sh", "/deeper/gate.sh"),       # 再往下一层
        path("probe").replace("/probe/gate.sh", "/gate.sh"),        # 直接放在内部测试目录里
        path("walk").replace("gate.sh", "other.sh"),                # 不叫 gate.sh
        "sample/pkg/tests/probe/gate.sh",                           # 不在内部测试目录下
        path("probe").replace("sample/", "another/", 1),            # 别的产品的
    ]
    for rel in (*is_a_step, *is_not):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("#!/bin/sh\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert steps(repo) == ()                                        # 没有被跟踪的
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    found = steps(repo)
    assert [(step.name, step.argv) for step in found] == [
        ("internal: walk", ("bash", is_a_step[1])), ("internal: probe", ("bash", is_a_step[0]))]
    assert all(step.may_skip and step.cwd == "." for step in found)
    # 是个检出而 git 答不上来：报错，不当成“一步也没有”
    real = subprocess.run
    monkeypatch.setattr(G.subprocess, "run", lambda argv, **kw: real(["git", "-C", str(repo), "no-such-command"], **kw))
    with pytest.raises(RuntimeError, match="git ls-files 失败"):
        steps(repo)
    assert steps(bare) == ()                                        # 不是检出：照旧没有

def test_the_checks_that_read_a_synthesis_run_where_the_toolchain_is_installed():
    """读 CDK 合成结果的检查在 tools 段里只读仓库里的模板（合成那几条跳过）；两个产品各自装好依赖之后的段里，
    带着要合成哪一个再跑一遍。少了这一步，名字超限这一类就只在别人的账户里才看得见。"""
    by_id = {section.id: section for section in G.sections()}
    for section, product in (("coa-synth", "coa"), ("lp-verify", "launchpad")):
        [step] = [step for step in by_id[section].steps if step.name == "names at their longest"]
        assert step.argv[:2] == ("env", f"LPCOA_SYNTHESIZE={product}") and step.cwd == "." and "pytest" in step.argv
        assert set(G.LONGEST_NAME_CHECKS) <= set(step.argv)
        assert by_id[section].needs == f"{'coa' if product == 'coa' else 'lp'}-setup"
    # 这几份文件在，并且每一份都真的读合成结果（不然这一步只是把 tools 段重跑一遍）
    for name in G.LONGEST_NAME_CHECKS:
        assert "longest.synthesized(" in (REPO / name).read_text(encoding="utf-8"), name
    # 变量名和读它的那一处是同一个
    assert 'SYNTHESIZE = "LPCOA_SYNTHESIZE"' in (REPO / "tools/check/tests/templates_at_their_longest.py").read_text(encoding="utf-8")


# ---- 选哪些段 ----


def test_nothing_named_means_everything():
    assert G.select([], []) == ORDER


def test_named_sections_run_in_the_fixed_order_whatever_order_they_were_named_in():
    assert G.select(["platform", "scan"], []) == ["scan", "platform"]
    assert G.select(["launchpad", "light"], []) == [*G.GROUPS["light"], *G.GROUPS["launchpad"]]


def test_skip_takes_sections_and_groups_out():
    assert G.select([], ["coa-setup", "lp-setup"]) == [name for name in ORDER if not name.endswith("-setup")]
    assert G.select(["coa"], ["coa-setup"]) == list(G.GROUPS["coa"])[1:]
    assert G.select([], ["coa", "launchpad"]) == list(G.GROUPS["light"])


@pytest.mark.parametrize("names, skip", [(["nope"], []), ([], ["nope"])])
def test_an_unknown_name_is_an_error(names, skip):
    with pytest.raises(ValueError):
        G.select(names, skip)


# ---- 环境 ----


def test_no_credential_source_reaches_a_section(tmp_path):
    env = G.base_environment({"AWS_PROFILE": "p", "AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s",
                              "AWS_SESSION_TOKEN": "t", "AWS_REGION": "r", "AWS_DEFAULT_REGION": "r",
                              "AWS_WEB_IDENTITY_TOKEN_FILE": "f", "AWS_CONTAINER_CREDENTIALS_FULL_URI": "u",
                              "VIRTUAL_ENV": "/v", "PATH": "/usr/bin", "HOME": "/h"}, tmp_path)
    assert not [key for key in env if key.startswith("AWS_") and key not in
                ("AWS_EC2_METADATA_DISABLED", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE")]
    assert env["AWS_EC2_METADATA_DISABLED"] == "true"
    assert env["AWS_CONFIG_FILE"] == env["AWS_SHARED_CREDENTIALS_FILE"] == os.devnull
    assert "VIRTUAL_ENV" not in env and env["TMPDIR"] == str(tmp_path)


def test_parallelism_is_capped_unless_the_caller_set_it(tmp_path):
    env = G.base_environment({"PATH": "/usr/bin"}, tmp_path)
    assert env["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "6"
    assert env["VITEST_MAX_WORKERS"] == env["VITEST_MAX_THREADS"] == env["VITEST_MAX_FORKS"] == "4"
    assert G.base_environment({"PATH": "/usr/bin", "PYTEST_XDIST_AUTO_NUM_WORKERS": "2"}, tmp_path)["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"


def test_coa_sections_cannot_install_hooks_into_the_shared_directory(tmp_path):
    env = G.section_environment(G.base_environment({"PATH": "/usr/bin"}, tmp_path), "coa", REPO)
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_COUNT"]) == ("core.hooksPath", "1")
    assert env["MISE_TRUSTED_CONFIG_PATHS"] == str(REPO / "coa")
    assert env["NX_SKIP_NX_CACHE"] == "true", "nx 不能拿上一次的结果顶替这一次"
    assert "GIT_CONFIG_COUNT" not in G.section_environment(G.base_environment({"PATH": "/usr/bin"}, tmp_path), None, REPO)
    assert G.section_environment(G.base_environment({"PATH": "/usr/bin"}, tmp_path), "launchpad", REPO)["UV_PYTHON"] == "3.12"


def test_the_temporary_directory_is_short_enough_for_unix_sockets():
    path = G.make_tmpdir({})
    try:
        assert path.is_dir() and len(str(path)) <= G.TMPDIR_LIMIT
    finally:
        path.rmdir()


def test_a_long_temporary_directory_is_refused(tmp_path):
    long = tmp_path / ("x" * 30)
    with pytest.raises(ValueError, match="超过 25 个字符"):
        G.make_tmpdir({"GATES_TMPDIR": str(long)})


def test_the_queue_comes_from_the_variable_then_from_the_path(tmp_path):
    script = tmp_path / "heavy-run"
    script.write_text("#!/bin/sh\nexec \"$@\"\n", encoding="utf-8")
    script.chmod(0o755)
    assert G.find_queue({"HEAVY_RUN": "/somewhere/q", "PATH": str(tmp_path)}) == "/somewhere/q"
    assert G.find_queue({"PATH": str(tmp_path)}) == str(script)
    assert G.find_queue({"PATH": "/nonexistent"}) is None


# ---- 日志里的数 ----


def test_pytest_counts_come_from_the_last_summary_line():
    assert G.pytest_counts("...\n12 passed, 1 skipped in 0.41s\n") == {"passed": 12, "skipped": 1}
    assert G.pytest_counts("===== 3 failed, 10 passed, 2 warnings in 1.20s =====\n") == {"failed": 3, "passed": 10, "warnings": 2}
    assert G.pytest_counts("4 passed in 1s\nlater\n9 passed in 2.0s\n") == {"passed": 9}
    assert G.pytest_counts("no tests here") == {}


def test_launchpad_checks_are_read_from_verify_output():
    text = "════ a ════\n── ruff: OK\n── pytest: FAIL (exit 1)\n── policy-engine: SKIPPED (cargo not on PATH)\n"
    assert G.verify_checks(text) == [{"name": "ruff", "result": "ok"}, {"name": "pytest", "result": "failed"},
                                     {"name": "policy-engine", "result": "skipped"}]


# ---- 汇总 ----


def _rows(statuses: dict[str, str]) -> list[dict[str, object]]:
    return [{"id": name, "title": name, "status": status} for name, status in statuses.items()]


def _summary(selected: list[str], statuses: dict[str, str]) -> dict[str, object]:
    return G.summarize({"commit": "c" * 40, "dirty": False}, selected, _rows(statuses), queue=None, started="s",
                       finished="f", dirty_after=False, pruned=[], version="1.0.8")


def test_a_whole_green_run_is_passed_and_complete():
    summary = _summary(ORDER, dict.fromkeys(ORDER, "passed"))
    assert (summary["result"], summary["complete"]) == ("passed", True)
    assert [row["id"] for row in summary["sections"]] == ORDER and summary["schema"] == 1


def test_a_green_subset_is_passed_but_not_complete():
    light = list(G.GROUPS["light"])
    summary = _summary(light, dict.fromkeys(light, "passed"))
    assert (summary["result"], summary["complete"]) == ("passed", False)
    assert [row["status"] for row in summary["sections"]][5:] == ["not-run"] * 8


def test_one_failure_fails_the_run():
    statuses = dict.fromkeys(ORDER, "passed") | {"coa-lint": "failed"}
    assert _summary(ORDER, statuses)["result"] == "failed"


def test_a_blocked_section_fails_the_run_and_makes_it_incomplete():
    statuses = dict.fromkeys(ORDER, "passed") | {"lp-setup": "failed", "lp-verify": "blocked"}
    summary = _summary(ORDER, statuses)
    assert (summary["result"], summary["complete"]) == ("failed", False)


def test_a_section_with_a_step_that_did_not_run_is_not_passed_and_the_run_is_incomplete():
    statuses = dict.fromkeys(ORDER, "passed") | {"lp-verify": "skipped"}
    summary = _summary(ORDER, statuses)
    assert (summary["result"], summary["complete"]) == ("failed", False)


# ---- 残留的字节码 ----


def _git(repo: pathlib.Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def _touch(path: pathlib.Path, text: str = "x\n") -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "repo"
    _touch(root / ".gitignore", "__pycache__/\n.venv/\nnode_modules/\ndata/\n.gates/\n")
    _touch(root / "launchpad/backend/app/kept/mod.py")
    _touch(root / "coa/packages/kept/mod.py")
    _touch(root / "VERSION", "1.0.8\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "tree")
    return root


def test_directories_left_with_nothing_but_bytecode_are_removed(repo):
    _touch(repo / "launchpad/backend/app/removed/__pycache__/mod.cpython-312.pyc")
    _touch(repo / "launchpad/backend/app/removed/deeper/__pycache__/x.cpython-312.pyc")
    _touch(repo / "launchpad/vendor/gone/__pycache__/x.pyc")
    removed = G.prune_stale_bytecode(repo)
    assert sorted(removed) == ["launchpad/backend/app/removed", "launchpad/vendor"]
    assert not (repo / "launchpad/backend/app/removed").exists() and not (repo / "launchpad/vendor").exists()


def test_everything_else_is_left_alone(repo):
    live = _touch(repo / "launchpad/backend/app/kept/__pycache__/mod.cpython-312.pyc")     # 活着的包的字节码
    data = _touch(repo / "launchpad/data/launchpad.db")                                    # 被忽略的运行数据
    mixed = _touch(repo / "launchpad/backend/app/half/__pycache__/x.pyc")                  # 目录里还有别的文件
    note = _touch(repo / "launchpad/backend/app/half/notes.txt")
    venv = _touch(repo / "launchpad/backend/.venv/lib/pkg/__pycache__/x.pyc")
    modules = _touch(repo / "coa/node_modules/pkg/__pycache__/x.pyc")
    empty = repo / "coa/packages/empty"
    empty.mkdir()
    outside = _touch(repo / "elsewhere/__pycache__/x.pyc")                                 # 两个产品之外的不管
    assert G.prune_stale_bytecode(repo) == []
    assert all(path.exists() for path in (live, data, mixed, note, venv, modules, empty, outside))


# ---- 整个流程（各段换成小命令） ----


def _sections(*specs: tuple) -> tuple:
    built = []
    for name, script, options in specs:
        options = dict(options)
        quick = options.pop("quick", False)
        built.append(G.Section(name, name, (G.Step(name, ("sh", "-c", script), quick=quick),), **options))
    return tuple(built)


@pytest.fixture
def run(repo, tmp_path, monkeypatch):
    """用给定的几段跑一次 main；返回（退出码，汇总，输出目录）。"""
    out = tmp_path / "out"

    def go(specs, *argv: str, environ: dict[str, str] | None = None):
        monkeypatch.setattr(G, "sections", lambda: _sections(*specs))
        monkeypatch.setattr(G, "GROUPS", {"light": tuple(name for name, _, options in specs if not options.get("heavy"))})
        env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), **(environ or {})}
        code = G.main(["--repo", str(repo), "--out", str(out), *argv], env)
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8")) if (out / "summary.json").exists() else None
        return code, summary, out

    return go


def test_a_green_run_writes_a_summary_and_exits_zero(run, repo):
    code, summary, out = run([("a", "echo one", {}), ("b", "echo two; echo '3 passed in 0.1s'", {})])
    assert code == 0
    assert (summary["result"], summary["complete"], summary["selected"]) == ("passed", True, ["a", "b"])
    assert summary["commit"] == subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert summary["dirty"] is False and summary["dirty_after"] is False and summary["version"] == "1.0.8"
    assert summary["branch"] == "main" and len(summary["tree"]) == 40
    second = summary["sections"][1]
    assert second["status"] == "passed" and second["rc"] == 0 and second["steps"][0]["pytest"] == {"passed": 3}
    assert "two" in pathlib.Path(second["log"]).read_text(encoding="utf-8")
    assert pathlib.Path(second["log"]) == out / "logs" / "b.log"


def _skipping(name: str, script: str, *, may_skip: bool, **options) -> G.Section:
    return G.Section(name, name, (G.Step("first", ("sh", "-c", "echo first")),
                                  G.Step("walk", ("sh", "-c", script), may_skip=may_skip)), **options)


def test_a_step_that_says_it_did_not_run_leaves_its_section_not_passed(run, repo, tmp_path, monkeypatch):
    """可以说“没跑”的那一步以 77 退出：这一步没跑（它说了为什么），这一段记为 skipped，这一次不算通过、也不是整套，
    打发布标签会拒绝它。别的步骤退出 77 照样是失败。"""
    out = tmp_path / "out"
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/")}
    monkeypatch.setattr(G, "GROUPS", {"light": ("a", "b")})
    monkeypatch.setattr(G, "sections", lambda: (_skipping("a", "echo no docker >&2; exit 77", may_skip=True),
                                                _skipping("b", "exit 77", may_skip=False)))
    code = G.main(["--repo", str(repo), "--out", str(out)], env)
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    a, b = summary["sections"]
    assert code == 1 and (summary["result"], summary["complete"]) == ("failed", False)
    assert (a["status"], a["rc"], a["skipped"]) == ("skipped", 0, ["walk"])
    assert [step.get("skipped") for step in a["steps"]] == [None, True]
    assert (b["status"], b["rc"]) == ("failed", 77)
    assert "no docker" in pathlib.Path(a["log"]).read_text(encoding="utf-8")


def test_a_failure_does_not_stop_the_sections_after_it(run):
    code, summary, _ = run([("a", "exit 3", {}), ("b", "echo still", {})])
    assert code == 1 and summary["result"] == "failed"
    assert [(row["id"], row["status"], row["rc"]) for row in summary["sections"]] == [("a", "failed", 3), ("b", "passed", 0)]


def test_what_needs_a_failed_setup_is_blocked_not_run(run, tmp_path):
    marker = tmp_path / "ran"
    code, summary, _ = run([("x-setup", "exit 1", {}), ("x-test", f"touch {marker}", {"needs": "x-setup"}), ("y", "true", {})],
                           "--no-queue")
    assert code == 1 and not marker.exists()
    assert [(row["id"], row["status"]) for row in summary["sections"]] == [("x-setup", "failed"), ("x-test", "blocked"), ("y", "passed")]
    assert summary["sections"][1]["blocked_by"] == "x-setup" and summary["complete"] is False


def test_a_section_runs_alone_when_its_setup_was_not_asked_for(run, tmp_path):
    marker = tmp_path / "ran"
    code, summary, _ = run([("x-setup", "exit 1", {}), ("x-test", f"touch {marker}", {"needs": "x-setup"})], "x-test")
    assert code == 0 and marker.exists()
    assert (summary["result"], summary["complete"]) == ("passed", False)
    assert summary["sections"][0] == {"id": "x-setup", "status": "not-run"}


def test_heavy_sections_refuse_to_run_without_a_queue(run, tmp_path, capsys):
    marker = tmp_path / "ran"
    code, summary, _ = run([("a", f"touch {marker}", {}), ("big", f"touch {marker}", {"heavy": True})],
                           environ={"PATH": "/usr/bin:/bin"})
    assert code == 2 and summary is None and not marker.exists()
    assert "HEAVY_RUN" in capsys.readouterr().err


def test_heavy_sections_go_through_the_queue_and_light_ones_do_not(run, tmp_path):
    log = tmp_path / "queue.log"
    queue = tmp_path / "heavy-run"
    queue.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexec "$@"\n', encoding="utf-8")
    queue.chmod(0o755)
    code, summary, _ = run([("a", "echo light-one", {}), ("big", "echo heavy-one", {"heavy": True})], environ={"HEAVY_RUN": str(queue)})
    assert code == 0 and summary["queue"] == str(queue)
    queued = log.read_text(encoding="utf-8")
    assert "heavy-one" in queued and "light-one" not in queued


def _recording_queue(tmp_path) -> tuple[pathlib.Path, pathlib.Path]:
    log = tmp_path / "queue.log"
    queue = tmp_path / "heavy-run"
    queue.write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ "$1" = --now ] && shift\nexec "$@"\n', encoding="utf-8")
    queue.chmod(0o755)
    return queue, log


def test_the_pytest_steps_of_the_light_sections_are_the_ones_marked_quick():
    quick = {(section.id, step.name) for section in G.sections() for step in section.steps if step.quick}
    pytest_steps = {(section.id, step.name) for section in G.sections() if not section.heavy
                    for step in section.steps if "pytest" in step.argv}
    assert quick == pytest_steps and {name for name, _ in quick} == {"tools", "platform", "integration"}


def test_a_light_pytest_step_runs_under_the_queue_without_waiting_for_a_slot(run, tmp_path):
    queue, log = _recording_queue(tmp_path)
    code, _, _ = run([("a", "echo light-other", {}), ("t", "echo light-pytest", {"quick": True}),
                      ("big", "echo heavy-one", {"heavy": True})], environ={"HEAVY_RUN": str(queue)})
    assert code == 0
    assert log.read_text(encoding="utf-8").splitlines() == ["--now sh -c echo light-pytest", "sh -c echo heavy-one"]


def test_a_light_pytest_step_runs_directly_without_a_queue_script_or_with_no_queue(run, tmp_path):
    queue, log = _recording_queue(tmp_path)
    code, summary, _ = run([("t", "echo light-pytest", {"quick": True})], environ={"PATH": "/usr/bin:/bin"})
    assert code == 0 and summary["queue"] is None
    code, _, _ = run([("t", "echo light-pytest", {"quick": True})], "--no-queue", environ={"HEAVY_RUN": str(queue)})
    assert code == 0 and not log.exists()


def test_what_a_queued_section_starts_does_not_queue_a_second_time(run, tmp_path):
    """排队脚本里跑着的段不把 HEAVY_RUN 传下去：它起的 verify.sh、make 目标见不到，就不会占着一个名额再等一个。"""
    queue, _ = _recording_queue(tmp_path)
    seen = tmp_path / "seen"
    code, _, _ = run([("t", f'printf "%s " "light=${{HEAVY_RUN:-none}}" >> {seen}', {"quick": True}),
                      ("big", f'printf "%s " "heavy=${{HEAVY_RUN:-none}}" >> {seen}', {"heavy": True})],
                     environ={"HEAVY_RUN": str(queue)})
    assert code == 0
    assert seen.read_text(encoding="utf-8").split() == [f"light={queue}", "heavy=none"]


def test_no_queue_runs_heavy_sections_directly(run):
    code, summary, _ = run([("big", "echo heavy-one", {"heavy": True})], "--no-queue", environ={"PATH": "/usr/bin:/bin"})
    assert code == 0 and summary["queue"] is None and summary["sections"][0]["heavy"] is True


def test_a_queue_that_is_not_there_is_an_error_before_anything_runs(run, tmp_path):
    code, summary, _ = run([("big", "true", {"heavy": True})], environ={"HEAVY_RUN": str(tmp_path / "missing")})
    assert code == 2 and summary is None
    code, summary, _ = run([("t", "true", {"quick": True})], environ={"HEAVY_RUN": str(tmp_path / "missing")})
    assert code == 2 and summary is None
    code, summary, _ = run([("a", "true", {})], environ={"HEAVY_RUN": str(tmp_path / "missing")})
    assert code == 0, "一段既不重、也不是 pytest，用不到排队脚本"


def test_sections_see_a_short_temporary_directory_that_is_gone_afterwards(run, tmp_path):
    seen = tmp_path / "seen"
    code, _, _ = run([("a", f'printf %s "$TMPDIR" > {seen}; test -d "$TMPDIR"; test -z "$AWS_PROFILE"', {})],
                     environ={"AWS_PROFILE": "someone"})
    assert code == 0
    tmpdir = seen.read_text(encoding="utf-8")
    assert 0 < len(tmpdir) <= G.TMPDIR_LIMIT and not pathlib.Path(tmpdir).exists()


def test_placeholders_are_filled_with_the_output_and_temporary_directories(run):
    code, _, out = run([("a", 'echo "{out}" > "{out}/where"; test -d "{tmp}"', {})])
    assert code == 0 and (out / "where").read_text(encoding="utf-8").strip() == str(out)


def test_a_command_that_cannot_start_is_a_failure_with_a_log(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(G, "sections", lambda: (G.Section("a", "a", (G.Step("a", ("no-such-command-here",)),)),))
    out = tmp_path / "out"
    assert G.main(["--repo", str(repo), "--out", str(out)], {"PATH": "/usr/bin:/bin"}) == 1
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["sections"][0]["rc"] == 127 and "启动不了" in (out / "logs" / "a.log").read_text(encoding="utf-8")


def test_an_interrupted_run_takes_its_children_with_it_and_still_writes_a_summary(repo, tmp_path):
    """被 kill 时：这一步起的进程（包括孙进程）都结束，临时目录删掉，汇总记成中断、未通过。"""
    import signal
    import textwrap
    import time

    pids = tmp_path / "pids"
    out = tmp_path / "out"
    driver = tmp_path / "driver.py"
    driver.write_text(textwrap.dedent(f"""
        import importlib.util, sys
        spec = importlib.util.spec_from_file_location("g", {str(CHECK / "gates.py")!r})
        g = importlib.util.module_from_spec(spec); sys.modules["g"] = g; spec.loader.exec_module(g)
        script = 'sleep 300 & echo $! >> {pids}; echo $$ >> {pids}; printf %s "$TMPDIR" > {pids}.tmp; wait'
        g.sections = lambda: (g.Section("slow", "slow", (g.Step("slow", ("sh", "-c", script)),)),
                              g.Section("after", "after", (g.Step("after", ("true",)),)))
        sys.exit(g.main(["--repo", {str(repo)!r}, "--out", {str(out)!r}]))
    """), encoding="utf-8")
    process = subprocess.Popen([sys.executable, str(driver)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not (pids.exists() and len(pids.read_text().split()) == 2):
        time.sleep(0.05)
    children = [int(pid) for pid in pids.read_text().split()]
    assert len(children) == 2
    process.send_signal(signal.SIGTERM)
    output, _ = process.communicate(timeout=30)
    assert process.returncode == 1, output

    for pid in children:
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(pid, signal.SIGKILL)
            pytest.fail(f"进程 {pid} 在门禁被中断之后还活着")
    assert not pathlib.Path(pathlib.Path(str(pids) + ".tmp").read_text()).exists()
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["result"] == "failed" and summary["interrupted"] is True and summary["complete"] is False
    assert [row["status"] for row in summary["sections"]] == ["not-run", "not-run"]


def test_a_changed_tree_is_recorded(run, repo):
    (repo / "stray.txt").write_text("x\n", encoding="utf-8")
    _, summary, _ = run([("a", "true", {})])
    assert summary["dirty"] is True and summary["dirty_after"] is True


def test_stale_bytecode_is_pruned_before_product_sections_and_recorded(run, repo):
    _touch(repo / "launchpad/backend/app/removed/__pycache__/x.pyc")
    code, summary, _ = run([("p", "test ! -e launchpad/backend/app/removed", {"env": "launchpad"})])
    assert code == 0 and summary["pruned_stale_bytecode"] == ["launchpad/backend/app/removed"]


def test_an_unknown_section_exits_two_without_a_summary(run):
    code, summary, _ = run([("a", "true", {})], "nope")
    assert code == 2 and summary is None


# ---- Makefile ----


def _make(*args: str) -> str:
    # 这些测试自己也会在 make verify 里跑：外层 make 传下来的变量不带进来。
    env = {key: value for key, value in os.environ.items() if not key.startswith(("MAKE", "MFLAGS"))}
    out = subprocess.run(["make", "--no-print-directory", "-n", "-C", str(REPO), *args],
                         capture_output=True, text=True, check=True, env=env)
    return out.stdout.strip()


def test_make_verify_runs_everything_and_each_section_has_its_own_target():
    assert _make("verify").split() == ["python3", "tools/check/gates.py"]
    assert _make("verify-light").split() == ["python3", "tools/check/gates.py", "light"]
    for name in [name for name in ORDER if name != "version"] + ["coa", "launchpad"]:
        assert _make(name).split() == ["python3", "tools/check/gates.py", name]
    assert _make("version-check").split() == ["python3", "tools/check/gates.py", "version"]


def test_make_passes_skip_and_no_queue_through():
    assert _make("verify", "SKIP=coa-setup lp-setup", "NO_QUEUE=1").split() == [
        "python3", "tools/check/gates.py", "--no-queue", "--skip", "coa-setup", "--skip", "lp-setup"]


def test_the_release_target_rehearses_unless_told_to_execute():
    assert _make("release-tag").split() == ["python3", "tools/release/tag-release.py"]
    assert _make("release-tag", "EXECUTE=1").split() == ["python3", "tools/release/tag-release.py", "--execute"]
    assert _make("release-tag", "HOTFIX_OF=v1.0.8").split() == ["python3", "tools/release/tag-release.py", "--hotfix-of", "v1.0.8"]
    assert _make("release-tag", "EXECUTE=1", "HOTFIX_OF=v1.0.8").split() == [
        "python3", "tools/release/tag-release.py", "--execute", "--hotfix-of", "v1.0.8"]
