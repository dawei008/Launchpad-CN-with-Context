"""总验收：一条命令按固定的顺序跑完三部分，汇成一份总的 ``summary.json``。

    R="--env-file <变量文件> --ca-file <入口 CA> --evidence-dir <检出之外> --wiring-fixture <夹具>
       --coa-python <装了 COA 验收依赖的 python> --coa-fixtures <COA 测试数据的清单>"
    lpcoa-round $R                                   # 演练：打印计划，什么都不调
    lpcoa-round $R --execute --profile <配置名>        # 预检的 post 检查 → COA 的 12 项 → Launchpad 与整合层的二十三项
    lpcoa-round $R --run-id ID --summary             # 只按盘上的结果重新汇总

1. **预检**（``integration/deploy/lpcoa-preflight post <步骤>``，只读）：每个有 post 检查的步骤一行，71 起。
2. **COA 的 12 项**（``coa/e2e-cn/run.py --round``，另起一个进程，用 ``--coa-python``）：1 到 12。
3. **Launchpad 与整合层的二十三项**（``lpcoa-acceptance --round``）：21 到 43。
4. 给了 ``--snapshot-before`` 时，最后拍一张账户快照与它比对：90。

环境的名字全部取自变量文件（``integration/deploy/env.example.env`` 的那一份），这里没有默认值；文件路径在命令行上给。
拒绝名单走的是预检和接线工具的那两套规则（都只问 ``platform/guard``）。任何一部分拒绝运行（退出码 2），总验收就停在那里。

与 COA 那一轮的三条约定在这里落实，不靠人记：

- **第一个管理员首次登录只做一次。** ``--first-admin-login`` 只交给先登录的那一部分（有 COA 就是 COA，否则是 Launchpad）；
  后一部分不带它，它的 22 项反过来核对"临时密码已经登不上、选定的密码能登"。
- **两部分用同一个口令，取法也相同**：环境变量 ``E2E_ADMIN_USER``、``E2E_ADMIN_PASSWORD``，原样传给两边；
  登录名必须等于变量文件里的 ``SCL_IDP_ADMIN_USERNAME``。
- **内置管理员登出的那一项（21）在整轮的最后。** 它登出一次，内置管理员的所有会话都失效，包括 COA 那一轮用来批准账号的；
  所以 COA 的一轮先跑完，Launchpad 这一轮里它也排在最后。

退出码：0 全部通过；1 有没通过或没跑的；2 拒绝运行；3 运行出错。
"""

from __future__ import annotations

import argparse
import datetime
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, TextIO

from coa_wiring import cli as wiring_cli
from coa_wiring.guard import Refused

from . import REPO, items
from . import cli as launchpad_cli
from .evidence import NOT_RUN, PASS, ROUND_KEYS, Item, Masker, Run, summarize, verdict_line

TOOL_NAME = "lpcoa-round"
EXIT_OK, EXIT_NOT_OK, EXIT_REFUSED, EXIT_ERROR = 0, 1, 2, 3
PARTS = ("preflight", "coa", "launchpad")
REALM = "platform"  # 定死的（coa/idp/init/idp_init.py 的 REALM）
COA_DRIVER = REPO / "coa" / "e2e-cn" / "run.py"
COA_ITEMS = list(range(1, 13))
POST_BASE = 70  # 预检的 post 步骤从 71 起
SNAPSHOT_ITEM = 90
_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")

#: 变量文件里可选、但验收一定要的两项。
ALSO_REQUIRED = ("LPCOA_CONSOLE_WORKSPACE_ID", "LPCOA_CONSOLE_ADMIN_USER")


def _preflight() -> Any:
    """预检工具的包（``integration/deploy/lpcoa_preflight``），按路径放进 ``sys.path``。"""
    path = str(REPO / "integration" / "deploy")
    if path not in sys.path:
        sys.path.insert(0, path)
    import lpcoa_preflight  # noqa: PLC0415
    from lpcoa_preflight import cli, envfile, guard, steps  # noqa: PLC0415

    return lpcoa_preflight, cli, envfile, guard, steps


def post_steps() -> list[tuple[int, str, str]]:
    """（项号，步骤，标题）：预检里有 post 检查的步骤，按部署的顺序。"""
    steps = _preflight()[4]
    return [(POST_BASE + index, step.id, step.title) for index, step in enumerate((s for s in steps.STEPS if s.post is not None), start=1)]


@dataclass
class Tools:
    """三部分各怎么跑。单元测试里换成假的。"""

    #: 在本进程里跑预检的一条命令：``(参数) -> (退出码, 结果文档)``。
    preflight: Callable[[list[str]], tuple[int, dict[str, Any]]]
    #: 另起进程跑 COA 的验收驱动：``(解释器, 参数, 环境变量) -> 退出码``。
    coa: Callable[[str, list[str], Mapping[str, str]], int]
    #: 在本进程里跑 Launchpad 与整合层的驱动：``(参数, 环境变量) -> 退出码``。
    launchpad: Callable[[list[str], Mapping[str, str]], int]
    now: Callable[[], datetime.datetime] = field(default=lambda: datetime.datetime.now(datetime.UTC))
    monotonic: Callable[[], float] = time.monotonic


def run_preflight(argv: list[str]) -> tuple[int, dict[str, Any]]:
    out = io.StringIO()
    try:
        code = _preflight()[1].main(argv, stdout=out, stderr=io.StringIO())
    except SystemExit as exit_:  # argparse 拒绝了参数
        return EXIT_REFUSED, {"ok": False, "refused": [f"lpcoa-preflight 不接受这些参数（退出码 {exit_.code}）"]}
    try:
        return code, json.loads(out.getvalue())
    except ValueError:
        return code, {"ok": False, "refused": ["lpcoa-preflight 没有输出结果"]}


def run_coa(python: str, argv: list[str], environ: Mapping[str, str]) -> int:
    return subprocess.run([python, str(COA_DRIVER), *argv], env=dict(environ), check=False).returncode  # noqa: S603 - 参数是列表


def run_launchpad(argv: list[str], environ: Mapping[str, str]) -> int:
    return launchpad_cli.main(argv, environ=environ)


REAL_TOOLS = Tools(preflight=run_preflight, coa=run_coa, launchpad=run_launchpad)


# ---- 命令行 --------------------------------------------------------------------------------


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("要是正整数")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=TOOL_NAME, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    must = parser.add_argument_group("必填（没有默认值）")
    must.add_argument("--env-file", required=True, help="部署的变量文件：环境的每一个名字都从它取")
    must.add_argument("--ca-file", required=True, help="入口 CA 的证书（PEM），在检出之外")
    must.add_argument("--evidence-dir", required=True, help="结果目录，在任何 git 检出之外")

    what = parser.add_argument_group("跑什么")
    what.add_argument("--parts", default=",".join(PARTS), help="逗号分隔：preflight、coa、launchpad（默认三部分都跑，按这个顺序）")
    what.add_argument("--run-id", help="小写字母、数字、'-'；不给就新起一个。三部分用同一个")
    what.add_argument("--execute", action="store_true", help="真正去做。不加就只打印计划")
    what.add_argument("--summary", action="store_true", help="只按盘上的结果重新汇总（要 --run-id）")
    what.add_argument("--teardown-after", choices=["pass", "always", "never"], default="pass", help="交给 COA 和 Launchpad 两部分各自的清理规则")
    what.add_argument("--snapshot-before", help="部署前拍的那张快照；给了就在最后再拍一张与它比对（预检的 snapshot、compare）")
    credentials = parser.add_mutually_exclusive_group()
    credentials.add_argument("--profile", help="AWS 配置名（执行模式必须给它或 --ambient-credentials；COA 的驱动只认 --profile）")
    credentials.add_argument("--ambient-credentials", action="store_true", help="用环境里的凭证")
    what.add_argument("--first-admin-login", action="store_true",
                      help="身份源第一个管理员从没登录过：只交给先登录的那一部分，由它选定 E2E_ADMIN_PASSWORD")

    shared = parser.add_argument_group(
        "环境正有人在用的时候（给了理由，对应的项不执行或只做一部分，记 not-run 并带上这句理由；没有一项会因此记成通过）")
    shared.add_argument("--keep-builtin-admin-sessions", metavar="理由", help=f"别人正在用内置管理员的会话：{items.BUILTIN_ADMIN} 项不做登出那三条")
    shared.add_argument("--test-administrator", metavar="理由",
                        help=f"不以第一个管理员登录：E2E_ADMIN_USER 是为这一轮开的测试管理员（在 COA 的管理员组里，已经登录过一次），"
                             f"两部分都以它登录；{items.FIRST_ADMIN} 项不跑。要同时给 --test-administrator-email")
    shared.add_argument("--test-administrator-email", metavar="邮箱", help="那个测试管理员在控制台里登记的邮箱（两部分用它认这个账号）")
    shared.add_argument("--without-exclusive-items", metavar="理由", help=f"这一轮不跑独占的 {items.KILLSWITCH}、{items.LIMITS} 两项")

    coa = parser.add_argument_group("COA 的 12 项（选了 coa 才要求）")
    coa.add_argument("--coa-python", help="装了 COA 验收依赖（playwright、httpx、boto3）的 python")
    coa.add_argument("--coa-fixtures", help="COA 测试数据的清单（coa/e2e-cn/tools/fixtures.py create 写的那份，检出之外）")
    coa.add_argument("--coa-diff-log", help="第 1 项：部署之后的 cdk diff 输出")
    coa.add_argument("--coa-second-deploy-log", help="第 1 项：第二次 cdk deploy 的输出")
    coa.add_argument("--coa-expect-stacks", type=_positive, help="第 1 项：这套部署至少有多少个栈")
    coa.add_argument("--coa-expected-change", action="append", default=[], help="第 1 项：允许有变化的栈（正则），可重复")
    coa.add_argument("--coa-regression-repo", help="第 11 项：一个为测试装好依赖的检出里的 coa 目录")
    coa.add_argument("--coa-gate", help="第 11 项：每条重型命令前面加的限流器")

    lp = parser.add_argument_group("Launchpad 与整合层的二十三项（选了 launchpad 才要求）")
    lp.add_argument("--wiring-fixture", help="接线工具的夹具文件（27 项，检出之外）")
    lp.add_argument("--agent-questions", help="题目文件（43 项，检出之外）：数据集上的问题和回答里必须出现的值")
    lp.add_argument("--include-daily", action="store_true", help="30 项同时验证每日限额")
    lp.add_argument("--agent-harness-template", choices=["launchpad", "deepseek"], default="launchpad")
    lp.add_argument("--keep-agent", action="store_true")
    lp.add_argument("--backup-exempt", action="append", help="31 项：书面说明过不需要时间点恢复的表（物理名），可重复")
    return parser


def chosen_parts(args: argparse.Namespace) -> list[str]:
    given = [part.strip() for part in args.parts.split(",") if part.strip()]
    unknown = [part for part in given if part not in PARTS]
    if unknown or not given or len(set(given)) != len(given):
        raise Refused(f"--parts：要是 {', '.join(PARTS)} 里不重复的几个，实际 {args.parts!r}")
    return [part for part in PARTS if part in given]  # 顺序是定死的


# ---- 变量文件 → 两个驱动的参数 --------------------------------------------------------------


def load_values(path: str) -> dict[str, str]:
    """读变量文件，过预检的拒绝名单和一致性规则，并且步骤 6 要的变量都已填。"""
    _, _, envfile, guard, _ = _preflight()
    try:
        values = envfile.load(pathlib.Path(path).expanduser())
        unknown = envfile.unknown_names(values)
        if unknown:
            raise Refused(f"变量文件里有清单之外的名字（拼错的变量等于没给）：{', '.join(unknown)}")
        guard.require(values)
    except envfile.EnvFileError as error:
        raise Refused(str(error)) from error
    except guard.Refused as refusal:
        raise Refused("；".join(refusal.problems) if hasattr(refusal, "problems") else str(refusal)) from refusal
    missing = envfile.missing_for("6", values) + [name for name in ALSO_REQUIRED if not envfile.is_filled(values.get(name))]
    if missing:
        raise Refused(f"步骤 6（验收）要用的变量还没填：{', '.join(missing)}")
    return envfile.filled(values)


def issuer_of(values: Mapping[str, str]) -> str:
    return f"{values['LPCOA_ENTRY_ORIGIN'].rstrip('/')}/idp/realms/{REALM}"


def credentials_of(args: argparse.Namespace) -> list[str]:
    return ["--profile", args.profile] if args.profile else (["--ambient-credentials"] if args.ambient_credentials else [])


def launchpad_arguments(args: argparse.Namespace, v: Mapping[str, str], run_id: str | None, part_dir: str, *, first_login: bool) -> list[str]:
    argv = [
        "--region", v["LPCOA_REGION"], "--launchpad-env", v["LPCOA_LAUNCHPAD_ENV"], "--gateway-name", v["LPCOA_GATEWAY_NAME"],
        "--target-name", v["LPCOA_TARGET_NAME"], "--runtime-arn", v["LPCOA_SERVICE_RUNTIME_ARN"], "--coa-prefix", v["SCL_PREFIX"],
        "--coa-env", v["LPCOA_COA_ENV"], "--identity-name", v["LPCOA_IDENTITY_NAME"], "--principal", v["LPCOA_SERVICE_PRINCIPAL"],
        "--namespace-id", v["LPCOA_NAMESPACE_ID"], "--unpinned-namespace-id", v["LPCOA_UNPINNED_NAMESPACE_ID"],
        "--console-url", v["SCL_LAUNCHPAD_ORIGIN"], "--issuer", issuer_of(v), "--ca-file", args.ca_file,
        "--console-workspace", v["LPCOA_CONSOLE_WORKSPACE_ID"], "--console-user", v["LPCOA_CONSOLE_ADMIN_USER"],
        "--console-password-parameter", v["LPCOA_CONSOLE_PASSWORD_PARAMETER"], "--evidence-dir", part_dir,
        "--model-provider-name", v["LPCOA_MODEL_PROVIDER_NAME"], "--model-base-url", v["LPCOA_MODEL_BASE_URL"],
        "--model-name", v["LPCOA_MODEL_NAME"], "--expect-calls-per-minute", v["LPCOA_CALLS_PER_MINUTE"],
        "--expect-calls-per-day", v["LPCOA_CALLS_PER_DAY"], "--agent-harness-template", args.agent_harness_template,
        "--concurrent-sign-ins", v["LPCOA_CLASS_SIZE"],
        "--launchpad-stack-name", v["LPCOA_LAUNCHPAD_STACK_NAME"],
        "--round", "--teardown-after", args.teardown_after,
    ]
    # 部署时指定了控制台读模型网关密钥的已有参数：验收登记提供方时指向它。没指定就不带这个参数
    argv += ["--model-key-parameter", v["LPCOA_MODEL_KEY_PARAMETER"]] if v.get("LPCOA_MODEL_KEY_PARAMETER") else []
    argv += ["--fixture", args.wiring_fixture] if args.wiring_fixture else []
    argv += ["--agent-questions", args.agent_questions] if args.agent_questions else []
    argv += administrator_email_argument(args, v)
    for flag, reason in (("--keep-builtin-admin-sessions", args.keep_builtin_admin_sessions), ("--test-administrator", args.test_administrator),
                         ("--without-exclusive-items", args.without_exclusive_items)):
        argv += [flag, reason] if reason is not None else []
    argv += ["--run-id", run_id] if run_id else []
    argv += ["--include-daily"] if args.include_daily else []
    argv += ["--keep-agent"] if args.keep_agent else []
    for table in args.backup_exempt or []:
        argv += ["--backup-exempt", table]
    argv += ["--first-admin-login"] if first_login else []
    return argv


def administrator_email_argument(args: argparse.Namespace, v: Mapping[str, str]) -> list[str]:
    """两部分用哪个邮箱认它们登录的那个管理员：第一个管理员的（变量文件），或这一轮的测试管理员的。"""
    email = args.test_administrator_email if args.test_administrator is not None else v.get("SCL_IDP_ADMIN_EMAIL")
    return ["--first-admin-email", email] if email else []


def coa_arguments(args: argparse.Namespace, v: Mapping[str, str], run_id: str | None, part_dir: str, *, first_login: bool) -> list[str]:
    argv = [
        "--prefix", v["SCL_PREFIX"], "--env", v["LPCOA_COA_ENV"], "--region", v["LPCOA_REGION"],
        "--base-url", v["LPCOA_ENTRY_ORIGIN"], "--console-url", v["SCL_LAUNCHPAD_ORIGIN"], "--ca-file", args.ca_file,
        "--evidence-dir", part_dir, "--console-user", v["LPCOA_CONSOLE_ADMIN_USER"],
        "--console-password-parameter", v["LPCOA_CONSOLE_PASSWORD_PARAMETER"], "--launchpad-env", v["LPCOA_LAUNCHPAD_ENV"],
        "--console-workspace", v["LPCOA_CONSOLE_WORKSPACE_ID"], "--round", "--teardown-after", args.teardown_after,
    ]
    argv += ["--profile", args.profile] if args.profile else []
    argv += ["--fixtures", args.coa_fixtures] if args.coa_fixtures else []
    argv += administrator_email_argument(args, v)
    argv += ["--run-id", run_id] if run_id else []
    for flag, value in (("--diff-log", args.coa_diff_log), ("--second-deploy-log", args.coa_second_deploy_log),
                        ("--expect-stacks", args.coa_expect_stacks), ("--regression-repo", args.coa_regression_repo), ("--gate", args.coa_gate)):
        argv += [flag, str(value)] if value else []
    for pattern in args.coa_expected_change:
        argv += ["--expected-change", pattern]
    argv += ["--first-admin-login"] if first_login else []
    return argv


def coa_flags_unknown(argv: list[str], driver: pathlib.Path | None = None) -> list[str]:
    """交给 COA 驱动的参数里，这个检出的驱动还不认识的那些（版本对不上时先说清楚，不等它自己报错）。"""
    driver = driver or COA_DRIVER
    try:
        known = set(re.findall(r'"(--[a-z][a-z-]*)"', driver.read_text(encoding="utf-8")))
        known |= set(re.findall(r'"(--[a-z][a-z-]*)"', (driver.parent / "lib" / "cmd.py").read_text(encoding="utf-8")))
    except OSError:
        return ["（读不到 COA 的验收驱动）"]
    return sorted({argument for argument in argv if argument.startswith("--") and argument not in known})


def checks_before_anything(args: argparse.Namespace, parts: list[str], v: Mapping[str, str], environ: Mapping[str, str]) -> None:
    """连云之前的规则。不过就 ``Refused``。"""
    problems: list[str] = []
    for what, path in (("--ca-file", args.ca_file), ("--evidence-dir", args.evidence_dir), ("--env-file", args.env_file),
                       ("--coa-fixtures", args.coa_fixtures), ("--snapshot-before", args.snapshot_before), ("--agent-questions", args.agent_questions)):
        if path and wiring_cli.repository_of(path) is not None:
            problems.append(f"{what} {path} 在 git 检出里：带环境名字的文件放到检出之外")
    if args.run_id is not None and not _RUN_ID.fullmatch(args.run_id):
        problems.append(f"--run-id {args.run_id!r}：小写字母、数字、'-'，最多 31 个字符")
    if args.snapshot_before and not os.path.isfile(os.path.expanduser(args.snapshot_before)):
        problems.append(f"--snapshot-before {args.snapshot_before} 不存在")
    if "launchpad" in parts:
        if not args.wiring_fixture or not args.agent_questions:
            problems.append("选了 launchpad：要给 --wiring-fixture 和 --agent-questions")
        lp_args = launchpad_cli.build_parser().parse_args(launchpad_arguments(args, v, args.run_id, args.evidence_dir, first_login=False))
        failed = [check for check in launchpad_cli.acceptance_checks(lp_args, launchpad_cli.identifiers_from(lp_args), items.ROUND, {}) if not check.ok]
        problems += [f"{check.id}: 期望 {check.expected}，实际 {check.actual!r}" for check in failed]
    if "coa" in parts:
        if not args.coa_python:
            problems.append("选了 coa：要给 --coa-python（装了 COA 验收依赖的解释器，没有默认值）")
        elif args.execute and not os.path.isfile(os.path.expanduser(args.coa_python)):
            problems.append(f"--coa-python {args.coa_python} 不存在")
        if args.ambient_credentials:
            problems.append("选了 coa：COA 的验收驱动只认 --profile，不认 --ambient-credentials")
        unknown = coa_flags_unknown(coa_arguments(args, v, args.run_id, args.evidence_dir, first_login=True))
        if unknown:
            problems.append(f"这个检出里 COA 的验收驱动（coa/e2e-cn/run.py）还不认识 {', '.join(unknown)}：先合入它那一侧的改动")
    if args.execute and not args.summary:
        if not (args.profile or args.ambient_credentials):
            problems.append("--execute 要明说用哪份凭证：--profile <配置名> 或 --ambient-credentials")
        if {"coa", "launchpad"} & set(parts):
            user, password = environ.get(items.ADMIN_USER_VARIABLE, ""), environ.get(items.ADMIN_PASSWORD_VARIABLE, "")
            if not user or not password:
                problems.append(f"{items.ADMIN_USER_VARIABLE} 和 {items.ADMIN_PASSWORD_VARIABLE} 没有设置：第一个管理员的登录名和口令，两部分共用，只从环境变量取")
            elif args.test_administrator is not None and user == v["SCL_IDP_ADMIN_USERNAME"]:
                problems.append(f"给了 --test-administrator，{items.ADMIN_USER_VARIABLE} 却是第一个管理员（{v['SCL_IDP_ADMIN_USERNAME']}）：这一轮说了不以它登录")
            elif args.test_administrator is None and user != v["SCL_IDP_ADMIN_USERNAME"]:
                problems.append(f"{items.ADMIN_USER_VARIABLE} 不等于变量文件里的 SCL_IDP_ADMIN_USERNAME（{v['SCL_IDP_ADMIN_USERNAME']}）")
            if args.first_admin_login and len(password) < items.MIN_PASSWORD:
                problems.append(f"--first-admin-login 会把 {items.ADMIN_PASSWORD_VARIABLE} 选定为口令：至少 {items.MIN_PASSWORD} 个字符")
    for flag, reason in (("--keep-builtin-admin-sessions", args.keep_builtin_admin_sessions), ("--test-administrator", args.test_administrator),
                         ("--without-exclusive-items", args.without_exclusive_items)):
        if reason is not None and len(reason.strip()) < 10:
            problems.append(f"{flag} 要一句话说明为什么（至少 10 个字符）")
    if args.test_administrator is not None:
        if not (args.test_administrator_email or "").strip():
            problems.append("--test-administrator 要同时给 --test-administrator-email：那个测试管理员在控制台里登记的邮箱")
        if args.first_admin_login:
            problems.append("--first-admin-login 是第一个管理员的首次登录：与 --test-administrator 不能同时给")
    elif args.test_administrator_email:
        problems.append("--test-administrator-email 只在给了 --test-administrator 时有意义")
    if v.get("LPCOA_CONSOLE_ADMIN_USER") != items.BUILTIN_ADMIN_USERNAME:
        problems.append(f"LPCOA_CONSOLE_ADMIN_USER 是 {v.get('LPCOA_CONSOLE_ADMIN_USER')}：控制台内置管理员只有一个名字 {items.BUILTIN_ADMIN_USERNAME}")
    if v.get("SCL_IDP_ADMIN_USERNAME") == items.BUILTIN_ADMIN_USERNAME:
        problems.append(f"SCL_IDP_ADMIN_USERNAME 不能是 {items.BUILTIN_ADMIN_USERNAME}：那是控制台内置管理员的名字，第一个管理员会被改名")
    if problems:
        raise Refused("；".join(problems))


def first_login_part(args: argparse.Namespace, parts: list[str]) -> str | None:
    """``--first-admin-login`` 交给谁：先登录的那一部分，只这一部分。"""
    if not args.first_admin_login:
        return None
    return next((part for part in ("coa", "launchpad") if part in parts), None)


# ---- 计划 ----------------------------------------------------------------------------------


def plan(args: argparse.Namespace, parts: list[str], v: Mapping[str, str], tools: Tools) -> dict[str, Any]:
    """这次调用会做的每一步。预检和 Launchpad 两部分的计划是各自演练模式的输出；不调任何东西。"""
    run_id = args.run_id
    shown = run_id or "<run-id>"
    base = pathlib.Path(args.evidence_dir).expanduser() / shown
    first = first_login_part(args, parts)
    stages: list[dict[str, Any]] = []
    if "preflight" in parts:
        rows = []
        for number, step, title in post_steps():
            _, result = tools.preflight(["post", step, "--env-file", args.env_file])
            rows.append({"item": number, "step": f"post {step}: {title}", "calls": result.get("calls"), "refused": result.get("refused")})
        stages.append({"part": "preflight", "command": "integration/deploy/lpcoa-preflight post <步骤> --execute（只读）", "items": rows, "changes": ["none"]})
    if "coa" in parts:
        argv = coa_arguments(args, v, run_id, str(base / "coa"), first_login=first == "coa")
        stages.append({
            "part": "coa", "items": COA_ITEMS,
            "command": [args.coa_python or "<--coa-python>", "coa/e2e-cn/run.py", *argv, "--execute"],
            "changes": ["见它自己的计划：把上面的命令去掉 --execute 运行"],
        })
    if "launchpad" in parts:
        argv = launchpad_arguments(args, v, run_id, str(base / "launchpad"), first_login=first == "launchpad")
        out = io.StringIO()
        launchpad_cli.main(argv, stdout=out, stderr=io.StringIO(), environ={})
        own = json.loads(out.getvalue())
        stages.append({"part": "launchpad", "items": own["items"], "command": ["integration/acceptance/lpcoa-acceptance", *argv, "--execute"],
                       "planned": own["planned"]})
    if args.snapshot_before:
        stages.append({"part": "snapshot", "items": [SNAPSHOT_ITEM], "command": "lpcoa-preflight snapshot（只读），然后 compare（不连云）", "changes": ["none"]})
    return {
        "tool": TOOL_NAME, "mode": "dry-run", "run_id": run_id, "evidence_dir": str(base), "parts": parts,
        "conventions": {
            "first_admin_login": f"given to the {first} part only" if first else "not requested: both parts sign in with E2E_ADMIN_PASSWORD",
            "administrator_credentials": f"{items.ADMIN_USER_VARIABLE} / {items.ADMIN_PASSWORD_VARIABLE} from the environment, the same for both parts"
                                         + ("" if args.test_administrator is None else
                                            f": a test administrator of this round, not the first administrator (item {items.FIRST_ADMIN} is not run)"),
            "builtin_administrator_sign_out": (
                f"item {items.BUILTIN_ADMIN} is the last of the round: it ends every session of the built-in administrator"
                if args.keep_builtin_admin_sessions is None else
                f"item {items.BUILTIN_ADMIN} does not sign the built-in administrator out: its other sessions stay"),
        },
        "stages": stages,
    }


# ---- 执行 ----------------------------------------------------------------------------------


def _step(steps: list[dict[str, Any]], tools: Tools, name: str, action: Callable[[], Any]) -> Any:
    began = tools.monotonic()
    row: dict[str, Any] = {"at": tools.now().strftime("%Y-%m-%dT%H:%M:%SZ"), "step": name, "status": "done"}
    try:
        row["detail"] = action()
        return row["detail"]
    except Refused as refusal:
        row.update(status="failed", detail=str(refusal)[:600])
        raise
    except Exception as error:  # noqa: BLE001 - 记下来，再往上抛
        row.update(status="failed", detail=f"{type(error).__name__}: {str(error)[:400]}")
        raise
    finally:
        row["seconds"] = round(tools.monotonic() - began)
        steps.append(row)


def _record_checks(item: Item, result: dict[str, Any], code: int) -> None:
    for entry in result.get("checks") or []:
        detail = {key: entry.get(key) for key in ("expected", "actual", "detail") if entry.get(key) not in (None, "")}
        item.check(str(entry.get("id")), bool(entry.get("ok")), detail)
    for entry in result.get("skipped") or []:
        item.observe(f"skipped by lpcoa-preflight: {entry.get('id') if isinstance(entry, dict) else entry}", entry)
    for note in result.get("manual") or []:
        item.observe("for a person to confirm", note)
    if result.get("refused"):
        item.check("lpcoa_preflight.ran", False, result["refused"])
    item.check("lpcoa_preflight.exit_status", code == EXIT_OK and result.get("ok") is True, {"exit": code, "ok": result.get("ok")})


def run_preflight_part(args: argparse.Namespace, run: Run, masker: Masker, tools: Tools) -> None:
    for number, step, title in post_steps():
        output = run.evidence_dir / "preflight" / f"post-{step}.json"
        code, result = tools.preflight(["post", step, "--env-file", args.env_file, "--execute", *credentials_of(args), "--output", str(output)])
        if code == EXIT_REFUSED:
            raise Refused(f"预检拒绝运行（post {step}）：{'；'.join(result.get('refused') or [])}")
        with Item(run, number, f"Deployment check after step {step}: {title}", masker, target_note="lpcoa-preflight post (read-only)") as item:
            _record_checks(item, result, code)


def run_snapshot_part(args: argparse.Namespace, run: Run, masker: Masker, tools: Tools) -> None:
    after = run.evidence_dir / f"snapshot-after-{tools.now().strftime('%Y%m%dT%H%M%SZ')}.json"
    code, taken = tools.preflight(["snapshot", "--env-file", args.env_file, "--output", str(after), "--execute", *credentials_of(args)])
    if code == EXIT_REFUSED:
        raise Refused(f"预检拒绝运行（snapshot）：{'；'.join(taken.get('refused') or [])}")
    with Item(run, SNAPSHOT_ITEM, "Existing environments unchanged since the snapshot taken before the deployment", masker,
              target_note="lpcoa-preflight snapshot and compare") as item:
        item.require("snapshot.taken_without_errors", code == EXIT_OK, {"exit": code, "errors": sorted((taken.get("errors") or {}))})
        code, compared = tools.preflight(["compare", "--before", args.snapshot_before, "--after", str(after)])
        item.save_json("compare.json", compared)
        counts = {key: sum(len(rows) for rows in (compared.get(key) or {}).values())
                  for key in ("existing_changed", "existing_removed", "added_not_attributable_to_new_environment")}
        item.check("existing_environments.unchanged", code == EXIT_OK and compared.get("ok") is True, {"exit": code, **counts, "refused": compared.get("refused")})


def part_rows(run: Run, part: str, expected: list[int], titles: Mapping[int, str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """一个驱动自己的 ``summary.json`` 里的各行（证据路径改成相对总目录的），和它自己说的这一轮的事。"""
    path = run.evidence_dir / part / run.run_id / "summary.json"
    try:
        own = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        reason = f"the {part} part left no summary.json ({path.name} under {part}/{run.run_id}/)"
        rows = [{"item": n, "title": titles.get(n, ""), "status": NOT_RUN, "reason": reason, "attempts": 0, "outcome": "not run",
                 "seconds": None, "evidence": None, "part": part} for n in expected]
        return rows, {"ok": False, "summary": None}
    rows = []
    for row in own.get("items") or []:
        evidence = f"{part}/{run.run_id}/{row['evidence']}" if row.get("evidence") else None
        rows.append({**row, "evidence": evidence, "part": part})
    return rows, {"ok": own.get("ok") is True, "summary": f"{part}/{run.run_id}/summary.json", "not_run": own.get("not_run") or [],
                  "left_behind": own.get("left_behind") or {}, "outside": own.get("not_passing_outside_the_expected_items") or []}


def total_summary(run: Run, parts: list[str], snapshot: bool, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """总的 ``summary.json``：键与各部分的相同，多一个 ``parts``；每一行多一个 ``part``。"""
    rows: list[dict[str, Any]] = []
    about: dict[str, Any] = {}
    own_numbers = [number for number, _, _ in post_steps()] if "preflight" in parts else []
    own_numbers += [SNAPSHOT_ITEM] if snapshot else []
    titles = {number: f"Deployment check after step {step}: {title}" for number, step, title in post_steps()}
    titles[SNAPSHOT_ITEM] = "Existing environments unchanged since the snapshot taken before the deployment"
    kept: dict[str, Any] = {}
    previous = run.evidence_dir / "summary.json"
    if previous.exists():
        try:
            kept = {key: value for key, value in json.loads(previous.read_text(encoding="utf-8")).items() if key in ROUND_KEYS}
        except ValueError:
            kept = {}
    own = summarize(run, titles, own_numbers) if own_numbers else {"items": [], "ok": True}
    by_number = {row["item"]: row for row in own["items"]}
    if "preflight" in parts:
        mine = [{**by_number[number], "part": "preflight"} for number, _, _ in post_steps()]
        rows += mine
        about["preflight"] = {"ok": all(row["status"] == PASS for row in mine), "summary": None}
    if "coa" in parts:
        their, about["coa"] = part_rows(run, "coa", COA_ITEMS, {})
        rows += their
    if "launchpad" in parts:
        their, about["launchpad"] = part_rows(run, "launchpad", sorted(items.TITLES), items.TITLES)
        rows += their
    if snapshot:
        rows.append({**by_number[SNAPSHOT_ITEM], "part": "snapshot"})
        about["snapshot"] = {"ok": by_number[SNAPSHOT_ITEM]["status"] == PASS, "summary": None}
    left = {f"{part}: {name}": what for part in ("coa", "launchpad") for name, what in (about.get(part, {}).get("left_behind") or {}).items()}
    out = {
        "run_id": run.run_id,
        "base_url": run.base_url,
        "evidence_dir": str(run.evidence_dir),
        "expected_items": [row["item"] for row in rows],
        "ok": bool(rows) and all(row["status"] == PASS for row in rows) and all(entry["ok"] for entry in about.values()),
        "not_run": [row["item"] for row in rows if row["status"] == NOT_RUN],
        "results_outside_the_expected_items": [],
        "not_passing_outside_the_expected_items": [entry for part in ("coa", "launchpad") for entry in about.get(part, {}).get("outside") or []],
        "items": rows,
        "parts": {part: {key: value for key, value in entry.items() if key in ("ok", "summary")} for part, entry in about.items()},
        **kept,
        **{key: value for key, value in (extra or {}).items() if key in ROUND_KEYS},
        "left_behind": left,
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (run.evidence_dir / "summary.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out


def _print(summary: dict[str, Any], out: TextIO) -> None:
    for row in summary["items"]:
        took = f" {row['seconds']}s" if row.get("seconds") is not None else ""
        print(f"  {row['part']:<9} {row['item']:>2} {row['status']:<8}{took:>7}  {row['title']}" + (f" — {row['reason']}" if row.get("reason") else ""), file=out)
    for name, what in (summary.get("left_behind") or {}).items():
        print(f"  left behind: {name}: {what}", file=out)
    print(f"{verdict_line(summary)}; summary: {summary['evidence_dir']}/summary.json", file=out, flush=True)


def main(
    argv: list[str] | None = None,
    *,
    tools: Tools = REAL_TOOLS,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    out, err = stdout or sys.stdout, stderr or sys.stderr
    environ = os.environ if environ is None else environ
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        parts = chosen_parts(args)
        if args.summary and not args.run_id:
            raise Refused("--summary 针对已有的一轮：要给 --run-id")
        values = load_values(args.env_file)
        checks_before_anything(args, parts, values, environ)
        snapshot = bool(args.snapshot_before)
        if not args.execute and not args.summary:
            print(json.dumps(plan(args, parts, values, tools), ensure_ascii=False, indent=1), file=out)
            print(f"{TOOL_NAME}: 演练，什么都没有调用。加 --execute 才真正去做。", file=err)
            return EXIT_OK

        run_id = args.run_id or tools.now().strftime("%Y%m%d-%H%M%S")
        run = Run(run_id, pathlib.Path(args.evidence_dir).expanduser().resolve() / run_id, values["SCL_LAUNCHPAD_ORIGIN"],
                  login="see each part", tls="ca")
        if args.summary:
            if not run.evidence_dir.is_dir():
                raise Refused(f"没有这一轮的结果目录 {run.evidence_dir}")
            summary = total_summary(run, parts, snapshot or (run.evidence_dir / f"item{SNAPSHOT_ITEM}").is_dir())
            _print(summary, out)
            return EXIT_OK if summary["ok"] else EXIT_NOT_OK

        run.evidence_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        masker = Masker([environ.get(items.ADMIN_PASSWORD_VARIABLE, "")])
        first = first_login_part(args, parts)
        steps: list[dict[str, Any]] = []
        extra = {"deployment": {"prefix": values["SCL_PREFIX"], "env": values["LPCOA_COA_ENV"], "region": values["LPCOA_REGION"],
                                "launchpad_env": values["LPCOA_LAUNCHPAD_ENV"]}, "steps": steps}
        print(f"run {run_id} -> {', '.join(parts)}; evidence: {run.evidence_dir}", file=out, flush=True)

        def stopped(part: str, code: int) -> str:
            if code == EXIT_REFUSED:
                raise Refused(f"{part} 这一部分拒绝运行（退出码 2）：总验收停在这里，后面的部分没有跑")
            return f"exit {code}"

        try:
            if "preflight" in parts:
                _step(steps, tools, "preflight: the post checks of every deployment step", lambda: run_preflight_part(args, run, masker, tools))
            if "coa" in parts:
                argv_coa = [*coa_arguments(args, values, run_id, str(run.evidence_dir / "coa"), first_login=first == "coa"), "--execute"]
                _step(steps, tools, "coa: the twelve items (coa/e2e-cn/run.py --round)" + (" with --first-admin-login" if first == "coa" else ""),
                      lambda: stopped("coa", tools.coa(os.path.expanduser(args.coa_python), argv_coa, environ)))
            if "launchpad" in parts:
                argv_lp = [*launchpad_arguments(args, values, run_id, str(run.evidence_dir / "launchpad"), first_login=first == "launchpad"),
                           "--execute", *credentials_of(args)]
                _step(steps, tools, "launchpad: the twenty-three items (lpcoa-acceptance --round)" + (" with --first-admin-login" if first == "launchpad" else ""),
                      lambda: stopped("launchpad", tools.launchpad(argv_lp, environ)))
            if snapshot:
                _step(steps, tools, "snapshot: the account against the snapshot taken before", lambda: run_snapshot_part(args, run, masker, tools))
        finally:  # 中途停下（某一部分拒绝运行、出错）也把已经有的结果汇总出来：没跑到的部分记为没跑
            (run.evidence_dir / "steps.json").write_text(json.dumps(masker.obj(steps), indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
            summary = total_summary(run, parts, snapshot, extra)
            _print(summary, out)
        return EXIT_OK if summary["ok"] else EXIT_NOT_OK
    except Refused as refusal:
        print(f"{TOOL_NAME}: 拒绝运行：{str(refusal).removeprefix('拒绝运行：')}", file=err)
        return EXIT_REFUSED
    except Exception as error:  # noqa: BLE001 - 任何没料到的报错都变成退出码 3
        print(f"{TOOL_NAME}: 运行出错：{type(error).__name__}: {error}", file=err)
        return EXIT_ERROR
