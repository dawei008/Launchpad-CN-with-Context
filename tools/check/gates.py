#!/usr/bin/env python3
"""仓库顶层的统一门禁：按固定顺序跑各段检查，写一份机器可读的结果汇总。

    tools/check/gates.py                       # 全部，按下面的顺序
    tools/check/gates.py light                 # 只跑轻的几段（提交前）
    tools/check/gates.py scan platform         # 只跑点名的段；先后顺序仍是固定的那个
    tools/check/gates.py coa --skip coa-setup  # 一组里去掉某一段（依赖已经装过时）
    tools/check/gates.py --list                # 列出各段和分组

各段（固定顺序）：
    scan           敏感串扫描（tools/check/scan-sensitive.py，整个仓库）
    version        版本号只有一个来源（tools/release/version.py check）
    tools          tools/ 自己的测试
    platform       platform/ 的测试（冻结名单、地址栈、构建主机、VPC 栈）
    integration    integration/ 的测试（接线工具、部署预检），和总验收调起的数据服务自带验收的脚本测试（coa/e2e-cn/tests，约 4 分钟）
    coa-setup      COA：按锁文件装依赖、Smithy 代码生成                     ［重］
    coa-lint       COA：make lint（版本副本、分区检查、Dockerfile 来源、各项目 lint），再 ruff 查 e2e-cn ［重］
    coa-test       COA：各项目的测试（nx run-many -t test）                 ［重］
    coa-infra-py   COA：infra 的 Python 测试（nx 里它排在 jest 之后，jest 一失败就不跑）［重］
    coa-test-repo  COA：仓库级测试 tests/unit                              ［重］
    coa-synth      COA：宁夏区整套合成（不带凭证，占位地址）；再按部署工具允许的最长名字合成，查名字长度等 ［重］
    lp-setup       Launchpad：按锁文件装依赖                               ［重］
    lp-verify      Launchpad：make verify（含并入的数据页面的测试）；再按最长的环境名合成，查名字长度等；
                   再在这个检出的控制台和真的 Keycloak 上走数据服务验收里由浏览器走的几项（要 Docker）；
                   再跑这个检出里随内部测试带着的门禁步骤（公开副本不带内部测试，那里一步也没有） ［重］
分组：light = 前五段；coa = 六个 coa- 段；launchpad = 两个 lp- 段。

重的段经排队脚本跑（一台机器上几个工作区同时跑门禁时不互相挤占）：排队脚本取自环境变量
HEAVY_RUN，没有就找 PATH 上的 heavy-run；两处都没有时重的段不跑、以 2 退出，除非明说
--no-queue（这台机器只有你一个人在用）。
排队脚本同时给命令加内存上限（默认 32G，LPCOA_HEAVY_MEM 可改）。轻的几段里的 pytest 在有排队脚本时经它的
--now 跑：不排队，上限照旧；没有排队脚本（或 --no-queue）时直接跑。在共用的开发机上，门禁之外手工跑的
pytest 也经它：整套或大目录 `$HEAVY_RUN <命令>`（等一个名额），单个文件或小目录 `$HEAVY_RUN --now <命令>`。
仓库里自己起 pytest 的脚本和 make 目标经 tools/check/via-heavy-run.sh 做同一件事。

一段失败不停，接着跑后面的；只有装依赖的段失败时，靠它的那几段记为 blocked、不跑。
标了可以不跑的一步（may_skip）以 77 退出时，这一步记为没跑，它那一段记为 skipped：不算通过，这一次也不算整套。

结果在输出目录（--out，或环境变量 GATES_OUT，默认 <仓库>/.gates）：
    summary.json   汇总：提交、各段的结果、退出码、秒数、日志位置；发布打标签时读它
    logs/<段>.log  每段的完整输出
退出码：0 点名的段都通过；1 有失败或被挡住的；2 用法或环境不对，什么都没跑。

所有段都不带 AWS 凭证：凭证的各个来源在子进程的环境里都屏蔽了，实例元数据也关掉。
并行数封顶：pytest-xdist 6、vitest 4、cargo 6（已经设了对应环境变量的，用你设的）。
测试的临时目录是一个短路径（Launchpad 策略引擎的测试把 Unix 套接字放在临时目录下，
路径上限 107 字节，临时目录超过 25 个字符就超限），跑完即删。
"""
from __future__ import annotations

import argparse
import datetime
import functools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCHEMA = 1
TMPDIR_LIMIT = 25
STEP_NOT_RUN = 77                     # may_skip 的一步用这个退出码说“没跑”

# 宁夏合成用的名字和地址：示例的前缀和环境名；三项地址是文档保留网段的占位值，
# 与 coa/infra/test/cn-wiring.test.ts 用的是同一组。
SYNTH_PREFIX = "coa3"
SYNTH_ENV = "v3"
SYNTH_CONTEXT = (
    "entry_eip_allocation_id=eipalloc-0123456789abcdef0 entry_ip_address=203.0.113.10 "
    "launchpad_origin=https://203.0.113.20:8443"
)

# 要读 CDK 合成结果的几份检查（名字在各服务的长度上限之内、IAM 说明的字符、实例 UserData 的大小）：不带合成时它们只读
# 仓库里的模板，在 tools 段里跑；合成要产品自己的工具链，所以带着 LPCOA_SYNTHESIZE 在装了工具链的段里再跑一遍。
LONGEST_NAME_CHECKS = (
    "tools/check/tests/test_aws_name_length_limits.py",
    "tools/check/tests/test_iam_description_characters.py",
    "tools/check/tests/test_instance_user_data_size.py",
)


def _at_the_longest_names(product: str) -> Step:
    return Step("names at their longest", ("env", f"LPCOA_SYNTHESIZE={product}", sys.executable, "-m", "pytest",
                                           *LONGEST_NAME_CHECKS, "-q", "-p", "no:cacheprovider"))


# 写 node_modules/.bin/esbuild 包装脚本（coa/docs/cn/interfaces/dev-setup.md 第 3 节，每个检出做一次）。
ESBUILD_WRAPPER = (
    'printf \'#!/bin/sh\\nexec "%s/infra/node_modules/.bin/esbuild" "$@"\\n\' "$PWD" > node_modules/.bin/esbuild'
    " && chmod +x node_modules/.bin/esbuild && mise exec -- pnpm exec -- esbuild --version"
)


@dataclass(frozen=True)
class Step:
    name: str
    argv: tuple[str, ...]
    cwd: str = "."
    quick: bool = False               # 轻的段里的一条 pytest：有排队脚本时经它的 --now 跑（不排队，带内存上限）
    may_skip: bool = False            # 退出 77 表示没跑（缺它要的东西，自己说了缺什么），不是失败；它那一段不算通过


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    steps: tuple[Step, ...]
    heavy: bool = False
    needs: str | None = None          # 这一段靠哪一段；那一段在本次运行里失败了，这一段就不跑
    env: str | None = None            # 另加哪一组环境变量：coa / launchpad


def _pytest(*paths: str) -> tuple[Step, ...]:
    # 每个目录单独一个进程：几个目录里各有自己的 conftest.py 和辅助模块，不放进同一次收集。
    return tuple(Step(path, (sys.executable, "-m", "pytest", path, "-q", "-p", "no:cacheprovider"), quick=True)
                 for path in paths)


_INTERNAL_STEP = "{product}/**/tests/internal/*/gate.sh"     # git 的 glob 写法：** 跨任意多层目录，* 只在一层之内


@functools.lru_cache(maxsize=None)
def _internal_steps(product: str) -> tuple[Step, ...]:
    """这个检出里随内部测试一起带着的门禁步骤：产品目录下某个内部测试目录的下一层、被 git 跟踪的 gate.sh，
    一个脚本一步，步骤名是它所在目录的名字。内部测试的目录不进公开副本，所以那里一步也没有，这一段照常算数。
    每一步都可以说“没跑”（退出 77：缺它要的东西）；那时它那一段记为 skipped，不算通过。"""
    listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "--", f":(glob){_INTERNAL_STEP.format(product=product)}"],
                            capture_output=True, text=True)
    if listed.returncode != 0:
        if (REPO / ".git").exists():        # 是个检出而 git 答不上来：不能当成“这里没有内部步骤”悄悄少跑
            raise RuntimeError(f"git ls-files 失败（退出码 {listed.returncode}）：{listed.stderr.strip()[:200]}")
        return ()                           # 不是 git 检出的树（导出时的临时目录）：没有内部测试，也就没有步骤
    paths = sorted(line for line in listed.stdout.splitlines() if line)
    return tuple(Step(f"internal: {Path(path).parent.name}", ("bash", path), may_skip=True) for path in paths)


def sections() -> tuple[Section, ...]:
    """全部的段，按固定顺序。{out} 和 {tmp} 在运行时换成输出目录和临时目录。"""
    mise = ("mise", "exec", "--")
    return (
        Section("scan", "敏感串扫描", (
            Step("scan-sensitive", (sys.executable, "tools/check/scan-sensitive.py", "--json", "{out}/scan-sensitive.json")),)),
        Section("version", "版本号只有一个来源", (
            Step("version check", (sys.executable, "tools/release/version.py", "check")),)),
        Section("tools", "tools/ 的测试", _pytest("tools/check/tests", "tools/release/tests")),
        Section("platform", "platform/ 的测试",
                _pytest("platform/guard/tests", "platform/addresses/tests", "platform/buildhost/tests",
                        "platform/network/tests")),
        # coa/e2e-cn/tests 用系统的解释器跑（要 playwright 和 chromium，coa/e2e-cn/RUNBOOK.md 第 8 节），所以在这一段，
        # 不在 COA 的 uv 环境里；它们是 lpcoa-round 调起的那 12 项的脚本的测试。
        Section("integration", "integration/ 和数据服务验收脚本的测试",
                _pytest("integration/tests", "integration/deploy/tests", "coa/e2e-cn/tests")),
        Section("coa-setup", "COA：装依赖、代码生成", (
            Step("make setup", (*mise, "make", "setup"), "coa"),
            Step("esbuild wrapper", ("sh", "-c", ESBUILD_WRAPPER), "coa"),
        ), heavy=True, env="coa"),
        Section("coa-lint", "COA：make lint", (
            Step("make lint", (*mise, "make", "lint"), "coa"),
            # e2e-cn 不是 nx 项目，make lint 不查它
            Step("ruff e2e-cn", (*mise, "uv", "run", "ruff", "check", "e2e-cn"), "coa"),
        ), heavy=True, needs="coa-setup", env="coa"),
        Section("coa-test", "COA：各项目的测试", (
            Step("nx run-many -t test", (*mise, "pnpm", "nx", "run-many", "-t", "test"), "coa"),),
                heavy=True, needs="coa-setup", env="coa"),
        Section("coa-infra-py", "COA：infra 的 Python 测试", (
            Step("pytest test/lambdas", (*mise, "uv", "run", "pytest", "test/lambdas", "-q", "-p", "no:cacheprovider"), "coa/infra"),),
                heavy=True, needs="coa-setup", env="coa"),
        Section("coa-test-repo", "COA：仓库级测试", (
            Step("pytest tests/unit", (*mise, "uv", "run", "pytest", "tests/unit", "-q", "-p", "no:cacheprovider"), "coa"),),
                heavy=True, needs="coa-setup", env="coa"),
        Section("coa-synth", "COA：宁夏合成", (
            Step("make cn-synth", ("env", f"SCL_PREFIX={SYNTH_PREFIX}", *mise, "make", "cn-synth", f"ENV={SYNTH_ENV}",
                                   "OUT={tmp}/synth", f"CONTEXT={SYNTH_CONTEXT}"), "coa"),
            _at_the_longest_names("coa"),
        ), heavy=True, needs="coa-setup", env="coa"),
        Section("lp-setup", "Launchpad：装依赖", (
            Step("backend uv sync --locked", ("uv", "sync", "--locked"), "launchpad/backend"),
            Step("infra uv sync --locked", ("uv", "sync", "--locked"), "launchpad/infra"),
            Step("channels/feishu uv sync --locked", ("uv", "sync", "--locked"),
                 "launchpad/channels/feishu"),
            Step("cfn-lint", ("uvx", "cfn-lint", "--version")),
            Step("frontend npm ci", ("npm", "ci", "--no-audit", "--no-fund"), "launchpad/frontend"),
        ), heavy=True, env="launchpad"),
        Section("lp-verify", "Launchpad：make verify", (
            Step("make verify", ("make", "verify"), "launchpad"),
            _at_the_longest_names("launchpad"),
            # 在 make verify 构建的控制台上走：coa/e2e-cn/tests 的替身是手写的，验收的各项只在这里碰到控制台本身
            Step("console walk", ("bash", "coa/e2e-cn/tests/console_local/gate.sh"), may_skip=True),
            *_internal_steps("launchpad"),
        ), heavy=True, needs="lp-setup", env="launchpad"),
    )


GROUPS = {
    "light": ("scan", "version", "tools", "platform", "integration"),
    "coa": ("coa-setup", "coa-lint", "coa-test", "coa-infra-py", "coa-test-repo", "coa-synth"),
    "launchpad": ("lp-setup", "lp-verify"),
}

_CREDENTIAL_VARIABLES = (
    "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI", "VIRTUAL_ENV",
)
_CAPS = {
    "PYTEST_XDIST_AUTO_NUM_WORKERS": "6",
    "VITEST_MAX_WORKERS": "4", "VITEST_MAX_THREADS": "4", "VITEST_MAX_FORKS": "4",
    "CARGO_BUILD_JOBS": "6", "RUST_TEST_THREADS": "6",
}


def base_environment(environ: dict[str, str], tmp: Path) -> dict[str, str]:
    """每一段的环境：没有凭证来源，并行数封顶，临时目录是那个短路径。"""
    env = {key: value for key, value in environ.items() if key not in _CREDENTIAL_VARIABLES}
    env.update(AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
    for key, value in _CAPS.items():
        env.setdefault(key, value)
    env["TMPDIR"] = str(tmp)
    env["PATH"] = f"{Path.home() / '.local' / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    return env


def section_environment(base: dict[str, str], kind: str | None, repo: Path) -> dict[str, str]:
    env = dict(base)
    if kind == "coa":
        # mise 信任这棵树的 .mise.toml；core.hooksPath 只设在这个进程的环境里，让 setup-dev.sh
        # 认为钩子目录由别人管理而跳过 pre-commit install：不然它会把钩子装进所有工作树共用的目录。
        # nx 的本地缓存关掉：门禁的结果要来自这一次真的跑过，而不是"输入看起来没变"时上一次的结果
        # （nx 不把上一级目录的文件算作输入，例如 VERSION）。
        env.update(MISE_TRUSTED_CONFIG_PATHS=str(repo / "coa"), CI="1", GIT_CONFIG_COUNT="1",
                   GIT_CONFIG_KEY_0="core.hooksPath", GIT_CONFIG_VALUE_0="/dev/null/hooks-managed-elsewhere",
                   NX_SKIP_NX_CACHE="true")
    elif kind == "launchpad":
        env["UV_PYTHON"] = "3.12"
    return env


def find_queue(environ: dict[str, str]) -> str | None:
    """排队脚本：HEAVY_RUN，没有就找 PATH 上的 heavy-run。"""
    named = environ.get("HEAVY_RUN", "").strip()
    if named:
        return named
    return shutil.which("heavy-run", path=environ.get("PATH"))


def select(names: list[str], skip: list[str]) -> list[str]:
    """点名的段（分组展开），按固定顺序；不给就是全部。不认识的名字抛 ValueError。"""
    order = [section.id for section in sections()]
    wanted: set[str] = set()
    for name in names or order:
        if name in GROUPS:
            wanted.update(GROUPS[name])
        elif name in order:
            wanted.add(name)
        else:
            raise ValueError(f"不认识的段或分组 '{name}'（--list 列出全部）")
    for name in skip:
        if name not in order and name not in GROUPS:
            raise ValueError(f"--skip 里不认识的段或分组 '{name}'")
        wanted.difference_update(GROUPS.get(name, (name,)))
    return [name for name in order if name in wanted]


def make_tmpdir(environ: dict[str, str]) -> Path:
    """一个短的临时目录。GATES_TMPDIR 指定了就用它（必须不超过 25 个字符）。"""
    named = environ.get("GATES_TMPDIR", "").strip()
    if named:
        path = Path(named)
        path.mkdir(parents=True, exist_ok=True)
    else:
        # 不用 tempfile.gettempdir()：它跟着 TMPDIR 走，TMPDIR 本身可能就是个长路径。
        base = Path("/dev/shm/lpcoa") if os.access("/dev/shm", os.W_OK) else Path("/tmp")
        base.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix="g", dir=base))
    if len(str(path)) > TMPDIR_LIMIT:
        shutil.rmtree(path, ignore_errors=True)
        raise ValueError(f"临时目录 {path} 超过 {TMPDIR_LIMIT} 个字符，Launchpad 策略引擎的测试会因为套接字路径过长成片失败；"
                         "用 GATES_TMPDIR 指一个短路径")
    return path


_NEVER_ENTER = frozenset({".git", "node_modules", ".venv", "venv", "target", "dist", "cdk.out", ".gates"})


def prune_stale_bytecode(repo: Path, products: tuple[str, ...] = ("coa", "launchpad")) -> list[str]:
    """删掉"只剩 __pycache__"的未跟踪目录；返回删掉的目录（相对路径）。

    合并了删除类改动的工作区里，被删的包目录因为留着被忽略的字节码而还在；查"目录在不在"的测试
    会因此假失败。
    """
    out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--", *products], capture_output=True)
    if out.returncode != 0:
        return []
    tracked_dirs: set[Path] = set()
    for name in out.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if name:
            tracked_dirs.update((repo / name).parents)

    removed: list[str] = []

    def only_bytecode(directory: Path) -> bool:
        """这个未跟踪的目录里是不是只有 __pycache__（直接或隔着同样的子目录），且至少有一个。"""
        seen = False
        try:
            entries = list(directory.iterdir())
        except OSError:
            return False
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir() or entry.name in _NEVER_ENTER:
                return False
            if entry.name == "__pycache__" or only_bytecode(entry):
                seen = True
            else:
                return False
        return seen

    def walk(directory: Path) -> None:
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir() or entry.name in _NEVER_ENTER or entry.name == "__pycache__":
                continue
            if entry in tracked_dirs:
                walk(entry)
            elif only_bytecode(entry):
                shutil.rmtree(entry, ignore_errors=True)
                removed.append(str(entry.relative_to(repo)))

    for product in products:
        if (repo / product).is_dir():
            walk(repo / product)
    return removed


def git_state(repo: Path) -> dict[str, object]:
    def git(*args: str) -> str | None:
        out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
        return out.stdout.strip() if out.returncode == 0 else None

    status = git("status", "--porcelain")
    return {
        "commit": git("rev-parse", "HEAD"),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "tree": git("rev-parse", "HEAD^{tree}"),
        "trees": {name: git("rev-parse", f"HEAD:{name}") for name in ("coa", "launchpad", "platform", "integration")},
        "dirty": None if status is None else bool(status),
    }


_PYTEST_TAIL = re.compile(r"^(?:=+ )?((?:\d+ [a-z]+(?:, )?)+) in [\d.]+s", re.MULTILINE)
_VERIFY_LINE = re.compile(r"^── (.+?): (OK|FAIL \(exit \d+\)|SKIPPED\b.*)$", re.MULTILINE)


def pytest_counts(text: str) -> dict[str, int]:
    """日志里最后一行 pytest 小结的数（"12 passed, 1 skipped in 0.4s"）；没有就是空。"""
    found = _PYTEST_TAIL.findall(text)
    if not found:
        return {}
    return {word: int(number) for number, word in re.findall(r"(\d+) ([a-z]+)", found[-1])}


def verify_checks(text: str) -> list[dict[str, str]]:
    """Launchpad 的 verify.sh 每项门禁一行 "── 名字: OK / FAIL / SKIPPED"。"""
    return [{"name": name, "result": "ok" if verdict == "OK" else "skipped" if verdict.startswith("SKIPPED") else "failed"}
            for name, verdict in _VERIFY_LINE.findall(text)]


def run_step(argv: list[str], *, cwd: Path, env: dict[str, str], log) -> int:
    """跑一步，返回退出码。它在自己的进程组里：被中断时连同它起的所有进程一起结束，

    不留下还在往临时目录里写东西、占着排队名额的孤儿进程。
    """
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                               start_new_session=True)
    try:
        return process.wait()
    except BaseException:
        for sign, patience in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
            try:
                os.killpg(process.pid, sign)
            except ProcessLookupError:
                break
            try:
                process.wait(timeout=patience)
            except subprocess.TimeoutExpired:
                continue
        raise


def _interrupt(_signum, _frame):
    raise KeyboardInterrupt


@dataclass
class Runner:
    repo: Path
    out: Path
    tmp: Path
    queue: str | None
    environ: dict[str, str]
    results: list[dict[str, object]] = field(default_factory=list)

    def _argv(self, section: Section, step: Step) -> list[str]:
        argv = [part.replace("{out}", str(self.out)).replace("{tmp}", str(self.tmp)) for part in step.argv]
        if self.queue and section.heavy:
            return [self.queue, *argv]
        if self.queue and step.quick:
            return [self.queue, "--now", *argv]
        return argv

    def run(self, section: Section) -> dict[str, object]:
        log = self.out / "logs" / f"{section.id}.log"
        env = section_environment(base_environment(self.environ, self.tmp), section.env, self.repo)
        if section.heavy and self.queue:
            # 这一段已经在排队脚本里跑：它起的脚本和 make 目标（via-heavy-run.sh）不再排第二次。
            env.pop("HEAVY_RUN", None)
        started = time.monotonic()
        steps: list[dict[str, object]] = []
        skipped: list[str] = []
        code = 0
        with open(log, "w", encoding="utf-8") as handle:
            for step in section.steps:
                argv = self._argv(section, step)
                handle.write(f"════ {section.id} · {step.name} ════\n$ (cd {step.cwd} && {shlex.join(argv)})\n")
                handle.flush()
                offset = handle.tell()
                begun = time.monotonic()
                try:
                    rc = run_step(argv, cwd=self.repo / step.cwd, env=env, log=handle)
                except OSError as error:
                    handle.write(f"gates: 启动不了：{error}\n")
                    rc = 127
                handle.flush()
                record: dict[str, object] = {"name": step.name, "rc": rc, "seconds": round(time.monotonic() - begun, 1)}
                with open(log, encoding="utf-8", errors="replace") as reader:
                    reader.seek(offset)
                    text = reader.read()
                if section.id == "lp-verify":
                    record["checks"] = verify_checks(text)
                elif counts := pytest_counts(text):
                    record["pytest"] = counts
                if rc == STEP_NOT_RUN and step.may_skip:
                    record["skipped"] = True
                    skipped.append(step.name)
                    rc = 0
                steps.append(record)
                handle.write(f"── {step.name}: {'没跑' if record.get('skipped') else f'exit {rc}'}\n")
                if rc != 0:
                    code = code or rc
                    if section.id.endswith("-setup"):
                        break               # 装依赖的一步失败，后面的步骤没有意义
        status = "failed" if code else "skipped" if skipped else "passed"
        result: dict[str, object] = {"id": section.id, "title": section.title, "status": status, "rc": code,
                                     "seconds": round(time.monotonic() - started, 1), "heavy": section.heavy,
                                     "log": str(log), "steps": steps}
        if skipped:
            result["skipped"] = skipped
        return result


def summarize(state: dict[str, object], selected: list[str], results: list[dict[str, object]], *, queue: str | None,
              started: str, finished: str, dirty_after: object, pruned: list[str], version: str | None) -> dict[str, object]:
    order = [section.id for section in sections()]
    by_id = {str(result["id"]): result for result in results}
    rows = [by_id.get(name) or {"id": name, "status": "not-run"} for name in order]
    statuses = {str(row["id"]): str(row["status"]) for row in rows}
    passed = all(statuses[name] == "passed" for name in selected) and bool(selected)
    return {
        "schema": SCHEMA,
        "result": "passed" if passed else "failed",
        # complete：每一段都跑了。发布打标签要求 result 是 passed 而且 complete 是 true。
        "complete": all(status not in ("not-run", "blocked", "skipped") for status in statuses.values()),
        "version": version,
        **state,
        "dirty_after": dirty_after,
        "started_utc": started,
        "finished_utc": finished,
        "queue": queue,
        "selected": selected,
        "pruned_stale_bytecode": pruned,
        "sections": rows,
    }


def _utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _version(repo: Path) -> str | None:
    try:
        raw = (repo / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw or None


def main(argv: list[str] | None = None, environ: dict[str, str] | None = None) -> int:
    environ = dict(os.environ if environ is None else environ)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*", help="段或分组；不给就是全部")
    parser.add_argument("--skip", action="append", default=[], metavar="段", help="去掉这一段或这一组（可重复）")
    parser.add_argument("--out", help="输出目录（默认取 GATES_OUT，再默认 <仓库>/.gates）")
    parser.add_argument("--no-queue", action="store_true", help="重的段不排队直接跑（没有排队脚本、机器只有你在用时）")
    parser.add_argument("--list", action="store_true", help="列出各段和分组，不跑")
    parser.add_argument("--repo", type=Path, default=REPO, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    catalog = {section.id: section for section in sections()}

    if args.list:
        for section in catalog.values():
            print(f"{section.id:14s} {'［重］' if section.heavy else '      '} {section.title}")
        for name, members in GROUPS.items():
            print(f"分组 {name}: {' '.join(members)}")
        return 0
    try:
        selected = select(args.names, args.skip)
    except ValueError as error:
        print(f"gates: {error}", file=sys.stderr)
        return 2
    if not selected:
        print("gates: 没有要跑的段", file=sys.stderr)
        return 2

    queue = None if args.no_queue else find_queue(environ)
    heavy = [name for name in selected if catalog[name].heavy]
    queued = heavy or any(step.quick for name in selected for step in catalog[name].steps)
    if heavy and queue is None and not args.no_queue:
        print("gates: 重的段（" + "、".join(heavy) + "）要经排队脚本跑：把它的路径放进环境变量 HEAVY_RUN，"
              "或者放一个 heavy-run 在 PATH 上；这台机器只有你在用时加 --no-queue。什么都没跑。", file=sys.stderr)
        return 2
    if queue is not None and queued and not (os.path.isfile(queue) and os.access(queue, os.X_OK)):
        print(f"gates: 排队脚本 {queue} 不在或不能执行。什么都没跑。", file=sys.stderr)
        return 2

    out = Path(args.out or environ.get("GATES_OUT") or repo / ".gates").resolve()
    (out / "logs").mkdir(parents=True, exist_ok=True)
    try:
        tmp = make_tmpdir(environ)
    except ValueError as error:
        print(f"gates: {error}", file=sys.stderr)
        return 2

    state = git_state(repo)
    started = _utc()
    runner = Runner(repo=repo, out=out, tmp=tmp, queue=queue, environ=environ)
    results: list[dict[str, object]] = []
    pruned: list[str] = []
    failed: set[str] = set()
    interrupted = False
    signal.signal(signal.SIGTERM, _interrupt)      # 被 kill 时与 Ctrl-C 一样收尾：结束子进程，删临时目录，写汇总
    print(f"gates: 提交 {str(state['commit'])[:12]}{'（工作树有改动）' if state['dirty'] else ''}，"
          f"{len(selected)} 段，结果写到 {out}")
    try:
        if any(catalog[name].env for name in selected):
            pruned = prune_stale_bytecode(repo)
            if pruned:
                print(f"gates: 清掉 {len(pruned)} 个只剩字节码的目录（被删的包留下的）")
        for name in selected:
            section = catalog[name]
            if section.needs in failed:
                results.append({"id": name, "title": section.title, "status": "blocked", "blocked_by": section.needs,
                                "heavy": section.heavy})
                print(f"gates: [{name}] 没跑：它靠的 {section.needs} 失败了")
                continue
            print(f"gates: [{name}] {section.title} …", flush=True)
            result = runner.run(section)
            results.append(result)
            if result["status"] != "passed":
                failed.add(name)
            said = {"passed": "通过", "skipped": "没跑完：" + "、".join(result.get("skipped", [])) + " 没跑"}
            print(f"gates: [{name}] {said.get(result['status'], '失败')}"
                  f"（退出码 {result['rc']}，{result['seconds']} 秒，日志 {result['log']}）", flush=True)
    except KeyboardInterrupt:
        interrupted = True
        print("gates: 被中断", file=sys.stderr)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    summary = summarize(state, selected, results, queue=queue, started=started, finished=_utc(),
                        dirty_after=git_state(repo)["dirty"], pruned=pruned, version=_version(repo))
    if interrupted:
        summary["result"] = "failed"
        summary["interrupted"] = True
    path = out / "summary.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print()
    for row in summary["sections"]:  # type: ignore[union-attr]
        if row["status"] != "not-run":
            print(f"  {row['id']:14s} {row['status']:8s}" + (f" {row['seconds']:>8} 秒" if "seconds" in row else ""))
    whole = "，整套都跑了" if summary["complete"] else "，不是整套（发布要整套）"
    print(f"gates: {'通过' if summary['result'] == 'passed' else '未通过'}{whole}。汇总在 {path}")
    return 0 if summary["result"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
