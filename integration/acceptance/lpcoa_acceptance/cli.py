"""命令行入口。

    A="@<检出之外>/acceptance.args"          # 全部环境标识，每行一个参数；没有任何默认值
    lpcoa-acceptance $A --round                              # 演练：打印计划，什么都不调
    lpcoa-acceptance $A --round --execute --profile <配置名>  # 全部的项按序跑完，写 summary.json
    lpcoa-acceptance $A --run-id ID --items 24 --execute …   # 在同一轮里把一项重跑
    lpcoa-acceptance $A --run-id ID --teardown --execute …   # 删掉这一轮自己建的
    lpcoa-acceptance $A --run-id ID --summary                # 只按盘上的结果重新生成 summary.json

参数文件里空行和以 ``#`` 开头的行是说明，不算参数：样例（``integration/examples/acceptance.args.example``）带着说明照抄就行，
暂时没有值可填的参数，把它的两行在行首加 ``#``。

不加 ``--execute`` 不发任何请求：不建 AWS 会话，不连控制台，不连身份源。打印的计划写明每一步会发的调用和会改的东西。

执行模式在第一项之前先问目标"你是哪套环境"（``identify``）：接线工具的 ``precheck`` 按名字查到网关；
身份源的发现文档报的签发者就是给的那个；控制台把登录交给这个签发者；内置管理员登录后，控制台自己的网关就是
按名字查到的那个。有一条对不上就拒绝，一项都不跑。

退出码：0 期望的项全部通过；1 有没通过或没跑的；2 拒绝运行（参数、拒绝名单、目标对不上）；3 运行出错。

身份源第一个管理员的登录名和密码只从环境变量取（``E2E_ADMIN_USER``、``E2E_ADMIN_PASSWORD``，与 COA 的验收同名）；
控制台内置管理员的密码只从给定名字的 SSM 参数读。
"""

from __future__ import annotations

import argparse
import datetime
import io
import json
import os
import pathlib
import re
import sys
import time
import urllib.parse
from typing import Any, Callable, Mapping, TextIO

from coa_wiring import cli as wiring_cli
from coa_wiring import gateway as wiring_gateway
from coa_wiring.guard import FROZEN, FROZEN_GUARD, Identifiers, Refused, enforce, gateway_checks, is_uuid, static_checks
from coa_wiring.report import Check

from . import TOOL_NAME, idp, items, items_more
from .aws import AwsError
from .console import LOGIN_CLIENT, OIDC_CALLBACK_PATH, ConsoleError
from .evidence import Masker, Run, expected_last_time, summarize, verdict_line
from .http import HttpError, UrllibTransport, origin_of

EXIT_OK, EXIT_NOT_OK, EXIT_REFUSED, EXIT_ERROR = 0, 1, 2, 3
FROZEN_HOSTS_VARIABLE = "LAUNCHPAD_E2E_FROZEN_HOSTS"  # 与 launchpad/tests/e2e/cn/target.ts 同一个变量
_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
_PARAMETER_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_PROVIDER_NAME = re.compile(r"[a-z][a-z0-9-]{1,31}")
_PARAMETER_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_ISSUER_PATH = re.compile(r"/idp/realms/[a-z][a-z0-9-]{0,35}")
_WORKSPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

DepsFactory = Callable[[argparse.Namespace, Identifiers], items.Deps]

#: 每一项除共同标识之外还要哪些参数。
ITEM_ARGUMENTS: dict[int, tuple[str, ...]] = {
    items.MODEL: ("model_provider_name", "model_base_url", "model_name"),
    items.AGENT: ("model_provider_name", "model_name"),
    items.COA_TOOLS: ("fixture", "unpinned_namespace_id"),
    items.LIMITS: ("expect_calls_per_minute", "expect_calls_per_day"),
    items.CONCURRENT: ("concurrent_sign_ins",),
    items.PROTECTION: ("launchpad_stack_name",),
    items.HOST_SURFACE: ("launchpad_stack_name",),
    items.PLATFORM: ("model_provider_name", "model_name", "agent_questions"),
    items.AGENT_QUESTIONS: ("model_provider_name", "model_name", "agent_questions"),
}
#: 只有一部分依赖接线的项里，只被那一部分用到的参数：(项, 参数)。
WIRING_ONLY_ARGUMENTS = ((items.PLATFORM, "agent_questions"),)
#: 要身份源第一个管理员的登录名和密码（环境变量）的项。
ITEMS_AS_FIRST_ADMIN = (items.FIRST_ADMIN, items.COA_TOOLS, items.DATA_PAGES)


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("要是正整数")
    return value


class _Parser(argparse.ArgumentParser):
    """参数文件（``@文件``）每行一个参数；空行和以 ``#`` 开头的行是给人看的说明，不算参数。

    argparse 自己把文件的每一行都当成参数，样例里的说明行就成了“认不出的参数”。
    """

    def convert_arg_line_to_args(self, arg_line: str) -> list[str]:
        text = arg_line.strip()
        return [] if not text or text.startswith("#") else [arg_line]


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=TOOL_NAME, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, fromfile_prefix_chars="@"
    )
    first, last, every = min(items.TITLES), max(items.TITLES), len(items.TITLES)
    reads_a_domain = "、".join(str(number) for number in sorted(items.NEED_NAMESPACE))
    env = parser.add_argument_group("环境标识（全部必填，没有默认值）")
    env.add_argument("--region", required=True, help="区域，如 cn-northwest-1")
    env.add_argument("--launchpad-env", required=True, help="Launchpad 的环境名，如 v3")
    env.add_argument("--gateway-name", required=True, help="网关的名字，如 launchpad-gw-v3")
    env.add_argument("--target-name", required=True, help="网关上 COA 目标的名字")
    env.add_argument("--runtime-arn", help="COA 专用 runtime 的 ARN（必填，除非给了 --without-coa-wiring）")
    env.add_argument("--coa-prefix", required=True, help="COA 的资源前缀，如 coa3")
    env.add_argument("--coa-env", required=True, help="COA 的环境名，如 v3")
    env.add_argument("--identity-name", required=True, help="COA 服务身份的名字")
    env.add_argument("--principal", help="服务身份的主体（必填，除非给了 --without-coa-wiring）")
    env.add_argument("--namespace-id",
                     help=f"一个开放给 Agent 的数据域（命名空间）的 ID，也是数据页面要读到的那个。点名它的 {reads_a_domain} 项要执行时才要求："
                          "刚装完、还没有数据域的环境不给它，别的项照常跑")
    env.add_argument("--console-url", required=True, help="Launchpad 控制台，https://<地址>[:端口]")
    env.add_argument("--issuer", required=True, help="身份源的签发者，https://<入口地址>[:端口]/idp/realms/<realm>")
    env.add_argument("--ca-file", required=True, help="入口 CA 的证书（PEM）：两个地址的证书都由它签发，只信任它")
    env.add_argument("--console-workspace", required=True, help="控制台的工作区 ID")
    env.add_argument("--console-user", required=True,
                     help=f"控制台内置管理员的用户名：只有 {items.BUILTIN_ADMIN_USERNAME} 一个（标识一律显式给出，给别的名字会被拒绝）")
    env.add_argument("--console-password-parameter", required=True, help="存着它密码的 SSM 参数名（以 -<环境名> 结尾）")
    env.add_argument("--evidence-dir", required=True, help="结果目录，在任何 git 检出之外")

    staged = parser.add_argument_group(
        "分阶段（部署走到 4b、接线和数据页面还没接通的时候先验控制台）",
        "给了理由，依赖它的项不执行、记为 not-run 并带上这句理由；只有一部分依赖它的项照常跑其余的检查，整项也是 not-run。"
        "没有一项会因此记成通过。",
    )
    staged.add_argument("--without-coa-wiring", metavar="理由", help="COA 的专用 runtime、网关目标还没有：不要求 --runtime-arn，第一步只按名字认网关")
    staged.add_argument("--without-data-pages", metavar="理由", help="数据页面还没接通（入口还不认得控制台主机的地址、主机还没取到证书）")
    staged.add_argument("--without-end-user-identity", metavar="理由", help="最终用户身份那一步还没做：27 项只跑前一半")
    staged.add_argument("--keep-builtin-admin-sessions", metavar="理由", help="别人正在用内置管理员的会话：21 项不做登出那三条（它登出一次，它的所有会话都失效）")
    staged.add_argument("--test-administrator", metavar="理由",
                        help=f"{items.ADMIN_USER_VARIABLE} 不是第一个管理员，是为这一轮开的测试管理员（在 COA 的管理员组里，已经登录过一次）："
                             f"{items.COA_TOOLS} 的后一半和 {items.DATA_PAGES} 项以它登录，{items.FIRST_ADMIN} 项不跑（它验的是第一个管理员自己的临时密码）")
    staged.add_argument("--without-exclusive-items", metavar="理由", help=f"这一轮不跑独占的 {items.KILLSWITCH}、{items.LIMITS} 两项（它们让所有经网关调 COA 的调用短暂被拒）")

    what = parser.add_argument_group("跑什么（四选一）")
    what.add_argument("--round", action="store_true", help=f"{len(items.ROUND)} 项按序，之后按 --teardown-after 清理")
    what.add_argument("--items", default="", help=f"逗号分隔的项号，按给的顺序跑（{first} 到 {last}）")
    what.add_argument("--teardown", action="store_true", help="删掉 --run-id 那一轮自己建的账号、访问凭证、Agent")
    what.add_argument("--summary", action="store_true", help="只按盘上的结果重新生成 summary.json（不连任何东西）")
    what.add_argument("--run-id", help="小写字母、数字、'-'；不给就新起一个")
    what.add_argument("--execute", action="store_true", help="真正去做。不加就只打印计划")
    what.add_argument("--teardown-after", choices=["pass", "always", "never"], default="pass",
                      help="--round 之后：全部通过才清理（默认）、总是清理、不清理")
    what.add_argument("--expect", default=None,
                      help=f"汇总和退出码针对哪些项：all（{every} 项，默认）或一个列表，如 21,23；期望而没有结果的记为没跑。"
                           "单独 --teardown 而不给它时，沿用这一轮上一次汇总针对的项")

    credentials = parser.add_mutually_exclusive_group()
    credentials.add_argument("--profile", help="AWS 配置名（执行模式必须给它或 --ambient-credentials）")
    credentials.add_argument("--ambient-credentials", action="store_true", help="用环境里的凭证")

    one = parser.add_argument_group("各项的参数（选了那一项才要求）")
    one.add_argument("--first-admin-login", action="store_true",
                     help=f"{items.FIRST_ADMIN}：第一个管理员从没登录过，用部署存下的临时密码登录并选定 E2E_ADMIN_PASSWORD")
    one.add_argument("--first-admin-email", help="第一个管理员的邮箱；不给时：登录名带 @ 就是它，否则是 <登录名>@<realm>.invalid")
    one.add_argument("--model-provider-name", help=f"{items.MODEL}、{items.AGENT}：模型提供方在控制台里的名字")
    one.add_argument("--model-provider-kind", choices=["openai_compatible"], default="openai_compatible")
    one.add_argument("--model-base-url", help=f"{items.MODEL}：模型网关的地址")
    one.add_argument("--model-key-parameter",
                     help=f"{items.MODEL}：部署时指定给控制台读模型网关密钥的已有参数的名字（变量 LPCOA_MODEL_KEY_PARAMETER）；"
                          "不给时提供方读这套环境自己的 launchpad-<提供方名>-<环境名>-api-key")
    one.add_argument("--model-name", help=f"{items.MODEL}、{items.AGENT}：模型在模型网关上的名字")
    one.add_argument("--agent-harness-template", choices=["launchpad", "deepseek"], default="launchpad")
    one.add_argument("--keep-agent", action="store_true", help=f"{items.AGENT}：跑完不删 Agent")
    one.add_argument("--fixture", help=f"{items.COA_TOOLS}：接线工具的夹具文件（检出之外）")
    one.add_argument("--unpinned-namespace-id", help=f"{items.COA_TOOLS}：另一个命名空间的 ID，专用服务没有固定它")
    one.add_argument("--data-user-login", help=f"{items.COA_TOOLS}：身份源里一个在数据域里有授权的合成账号的登录名；六个工具带数据的调用以它的身份发（专用服务不按服务身份读数据）")
    one.add_argument("--data-user-password-parameter", help=f"{items.COA_TOOLS}：存着该账号密码的 SSM 参数名（以 -<Launchpad 环境名> 结尾；只由接线工具读取，不输出）")
    one.add_argument("--expect-calls-per-minute", type=_positive, help=f"{items.LIMITS}：应当读回的每分钟限额")
    one.add_argument("--expect-calls-per-day", type=_positive, help=f"{items.LIMITS}：应当读回的每日限额")
    one.add_argument("--include-daily", action="store_true", help=f"{items.LIMITS}：同时验证每日限额")
    one.add_argument("--backup-exempt", action="append",
                     help=f"{items.BACKUPS}：书面说明过不需要时间点恢复的表（物理名），可重复；名单之外的每张表都要开着")

    one.add_argument("--lockout-failures", type=_positive, default=30,
                     help=f"{items.IDP_SURFACE}：连续输错多少次之后应当被锁（realm 的设置，默认 30）")
    one.add_argument("--concurrent-sign-ins", type=_positive, help=f"{items.CONCURRENT}：同时登录的账号数（一堂课的人数）")
    one.add_argument("--launchpad-stack-name", help=f"{items.PROTECTION}、{items.HOST_SURFACE}：Launchpad 主机栈的名字（以 -<环境名> 结尾）")
    one.add_argument("--agent-questions", help=f"{items.PLATFORM}（只问第一题）、{items.AGENT_QUESTIONS}：题目文件（检出之外）：数据集上的问题和回答里必须出现的值")

    knobs = parser.add_argument_group("等待")
    knobs.add_argument("--disable-wait-seconds", type=_positive, default=960,
                       help=f"{items.DISABLE}：停用后等会话和访问凭证失效的最长时间（控制台最迟 15 分钟问一次身份源）")
    knobs.add_argument("--agent-deploy-timeout-seconds", type=_positive, default=1500)
    knobs.add_argument("--agent-turn-timeout-seconds", type=_positive, default=300)
    knobs.add_argument("--agent-delete-wait-seconds", type=_positive, default=300, help="删除请求之后，等 Agent 读回为不存在的最长时间")
    knobs.add_argument("--poll-seconds", type=_positive, default=10)
    knobs.add_argument("--logout-wait-seconds", type=_positive, default=60, help=f"{items.SIGN_OUT}：身份源一侧登出后，等控制台的会话失效的最长时间")
    knobs.add_argument("--trace-wait-seconds", type=_positive, default=300, help=f"{items.PLATFORM}：等这一轮的追踪出现的最长时间")
    knobs.add_argument("--audit-wait-seconds", type=_positive, default=120,
                       help=f"{items.COA_TOOLS}：等 COA 的审计行出现在专用 runtime 的日志组里的最长时间")
    return parser


def identifiers_from(args: argparse.Namespace) -> Identifiers:
    """没有接线的时候 runtime 的 ARN 是空的：用到它的每一项那时都不执行（``items.Context.wired``）。"""
    return Identifiers(
        region=args.region, launchpad_env=args.launchpad_env, gateway_name=args.gateway_name, target_name=args.target_name,
        runtime_arn=args.runtime_arn or "", coa_prefix=args.coa_prefix, coa_env=args.coa_env, identity_name=args.identity_name,
        principal=args.principal, namespace_id=args.namespace_id,
    )


# ---- 跑什么 --------------------------------------------------------------------------------


def _numbers(text: str, flag: str) -> list[int]:
    try:
        numbers = [int(part) for part in text.split(",") if part.strip()]
    except ValueError as error:
        raise Refused(f"{flag}：不是项号的列表：{text}") from error
    unknown = [n for n in numbers if n not in items.TITLES]
    if unknown:
        raise Refused(f"{flag}：没有这样的项 {unknown}（{min(items.TITLES)} 到 {max(items.TITLES)}）")
    if len(set(numbers)) != len(numbers):
        raise Refused(f"{flag}：有重复的项 {text}")
    return numbers


def chosen_items(args: argparse.Namespace) -> list[int]:
    modes = [name for name in ("round", "items", "teardown", "summary") if getattr(args, name)]
    if len(modes) != 1:
        raise Refused("--round、--items、--teardown、--summary 要恰好给一个")
    if (args.teardown or args.summary) and not args.run_id:
        raise Refused("--teardown 和 --summary 针对已有的一轮：要给 --run-id")
    if args.round:
        return list(items.ROUND)
    return _numbers(args.items, "--items") if args.items else []


def expected_items(args: argparse.Namespace) -> list[int]:
    return sorted(items.TITLES) if args.expect in (None, "all") else sorted(_numbers(args.expect, "--expect"))


# ---- 连云之前的规则 ------------------------------------------------------------------------


def _origin_check(check_id: str, url: str) -> Check:
    parsed = urllib.parse.urlsplit(url)
    ok = parsed.scheme == "https" and bool(parsed.netloc) and parsed.path in ("", "/") and not parsed.query and not parsed.fragment
    return Check(check_id, ok, expected="https://<地址>[:端口]，不带路径", actual=url)


def _frozen_host(url: str, environ: Mapping[str, str]) -> str | None:
    """这个地址为什么是冻结环境的；不是就返回 ``None``。地址本身不在仓库里：按机器上记的名单和名单里的哈希认。"""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    listed = [h.strip().lower() for h in re.split(r"[\s,]+", environ.get(FROZEN_HOSTS_VARIABLE, "")) if h.strip()]
    if host in listed:
        return f"{FROZEN_HOSTS_VARIABLE} 里记着它是冻结环境的地址"
    for value in (host, parsed.netloc.lower(), origin_of(url)):
        if FROZEN_GUARD.value_frozen(value, FROZEN):
            return "冻结环境的名单里有它的哈希"
    return None


def acceptance_checks(args: argparse.Namespace, ids: Identifiers, chosen: list[int], environ: Mapping[str, str]) -> list[Check]:
    """不连云的全部规则：接线工具的那一套（标识的形状、拒绝名单、互相一致），加上这个驱动自己的。"""
    checks = list(static_checks(ids))
    no_wiring, no_data = args.without_coa_wiring, args.without_data_pages
    for flag, reason in (("--without-coa-wiring", no_wiring), ("--without-data-pages", no_data), ("--without-end-user-identity", args.without_end_user_identity),
                         ("--keep-builtin-admin-sessions", args.keep_builtin_admin_sessions), ("--test-administrator", args.test_administrator),
                         ("--without-exclusive-items", args.without_exclusive_items)):
        if reason is not None:
            checks.append(Check(f"{flag.strip('-').replace('-', '_')}.reason", len(reason.strip()) >= 10, expected="一句话说明为什么还没有（至少 10 个字符）", actual=reason))
    if no_wiring is not None and not args.runtime_arn:  # 还没有 runtime：它的 ARN 的各条规则没有对象
        checks = [check for check in checks if not check.id.startswith(("runtime_arn.", "runtime_name."))]
    # 分阶段验收里不执行的项：它们要的标识和它们自己的参数（夹具、题目文件）都不要求
    idle = {n for n in chosen if (no_wiring is not None and n in items.NEED_WIRING) or (no_data is not None and n in items.NEED_DATA_PAGES)
            or (args.test_administrator is not None and n == items.FIRST_ADMIN) or (args.without_exclusive_items is not None and n in items.EXCLUSIVE)}
    # 数据域：只有点名它的那几项要执行时才要。接线本身不需要数据域（刚装完的环境接好了线、一个数据域都还没有），
    # 所以不跟着“接没接线”走——否则只跑登记模型、建 Agent 这样的项也得谎称没有接线。
    reads_a_domain = sorted(n for n in chosen if n in items.NEED_NAMESPACE and n not in idle)
    needs = {
        "--runtime-arn": no_wiring is None and not args.runtime_arn,
        "--principal": not args.principal and no_wiring is None,
        "--namespace-id": not args.namespace_id and bool(reads_a_domain),
    }
    absent = sorted(flag for flag, missing in needs.items() if missing)
    expected = "环境标识都给了（没有接线、数据页面没接通时用 --without-… 说明）"
    if needs["--namespace-id"]:
        expected += f"；--namespace-id 是 {'、'.join(map(str, reads_a_domain))} 项要读的数据域：还没有数据域就先不跑这几项"
    checks.append(Check("identifiers.given", not absent, expected=expected, actual=absent))
    env = ids.launchpad_env
    console, issuer = args.console_url.rstrip("/"), args.issuer.rstrip("/")
    parsed = urllib.parse.urlsplit(issuer)
    checks += [
        _origin_check("console_url.shape", args.console_url),
        Check(
            "issuer.shape",
            parsed.scheme == "https" and bool(parsed.netloc) and bool(_ISSUER_PATH.fullmatch(parsed.path)) and not parsed.query,
            expected="https://<入口地址>[:端口]/idp/realms/<realm>",
            actual=args.issuer,
        ),
        Check("console_url.not_the_entry", origin_of(console) != origin_of(issuer),
              expected="控制台和入口是两个地址", actual=f"{origin_of(console)} / {origin_of(issuer)}"),
    ]
    for check_id, url in (("console_url.not_frozen", console), ("issuer.not_frozen", issuer)):
        reason = _frozen_host(url, environ)
        checks.append(Check(check_id, reason is None, expected="不是冻结环境的地址", actual=reason or origin_of(url)))
    parameter = args.console_password_parameter
    checks += [
        Check(
            "console_password_parameter.env_suffix",
            bool(_PARAMETER_NAME.fullmatch(parameter)) and parameter.endswith(f"-{env}"),
            expected=f"不带斜杠的 SSM 参数名，以 -{env} 结尾（不带环境后缀的是默认部署的）",
            actual=parameter,
        ),
        Check("console_user.is_the_builtin_administrator", args.console_user == items.BUILTIN_ADMIN_USERNAME,
              expected=f"{items.BUILTIN_ADMIN_USERNAME}（内置管理员只有这一个名字；admin 是身份源里的第一个管理员）", actual=args.console_user),
        Check("console_workspace.shape", bool(_WORKSPACE.fullmatch(args.console_workspace)), expected="工作区 ID", actual=args.console_workspace),
        Check("ca_file.exists", os.path.isfile(os.path.expanduser(args.ca_file)), expected="CA 证书文件存在", actual=args.ca_file),
    ]
    for check_id, path in (("ca_file.outside_checkouts", args.ca_file), ("evidence_dir.outside_checkouts", args.evidence_dir),
                           ("fixture.outside_checkouts", args.fixture), ("agent_questions.outside_checkouts", args.agent_questions)):
        if path:
            root = wiring_cli.repository_of(path)
            checks.append(Check(check_id, root is None, expected="在任何 git 检出之外", actual=str(root or path)))
    if args.run_id is not None:
        checks.append(Check("run_id.shape", bool(_RUN_ID.fullmatch(args.run_id)), expected="小写字母、数字、'-'，最多 31 个字符", actual=args.run_id))

    if args.test_administrator is not None:
        checks.append(Check("test_administrator.not_with_first_admin_login", not args.first_admin_login,
                            expected="--first-admin-login 是第一个管理员的首次登录：与 --test-administrator 不能同时给", actual="两个都给了" if args.first_admin_login else None))
        # 不给邮箱时按“<登录名>@<realm>.invalid”认人，那是身份源给第一个管理员的地址：另开的管理员用的是它自己登记的邮箱，
        # 按那个地址找它的审计行找不到。
        checks.append(Check("test_administrator.with_its_email", bool((args.first_admin_email or "").strip()),
                            expected="--test-administrator 要同时给 --first-admin-email：那个测试管理员在控制台里登记的邮箱", actual="没有给 --first-admin-email"))
    # 只有一部分依赖接线的项：那一部分不做时，只有它用的参数也不要求
    unused = {(n, name) for n, name in WIRING_ONLY_ARGUMENTS if no_wiring is not None}
    missing = sorted({f"--{name.replace('_', '-')}" for n in chosen if n not in idle for name in ITEM_ARGUMENTS.get(n, ())
                      if (n, name) not in unused and getattr(args, name) in (None, "")})
    checks.append(Check("item_arguments.given", not missing, expected="选中的项要的参数都给了", actual=missing))
    if args.model_provider_name is not None:
        checks.append(Check("model_provider_name.shape", bool(_PROVIDER_NAME.fullmatch(args.model_provider_name)),
                            expected="小写字母开头，小写字母、数字、'-'，2 到 32 个字符", actual=args.model_provider_name))
    if args.model_base_url is not None:
        checks.append(Check("model_base_url.shape", args.model_base_url.startswith("https://"), expected="https://…", actual=args.model_base_url))
    if args.model_key_parameter is not None:
        checks.append(Check("model_key_parameter.shape", bool(_PARAMETER_NAME.fullmatch(args.model_key_parameter)),
                            expected="不带斜杠的 SSM 参数名（只要名字），最长 128 个字符", actual=args.model_key_parameter))
    if args.launchpad_stack_name is not None:
        name = args.launchpad_stack_name
        checks.append(Check(
            "launchpad_stack_name.env_suffix",
            name.endswith(f"-{env}") and not FROZEN_GUARD.stack_frozen(name, FROZEN),
            expected=f"以 -{env} 结尾，不是冻结环境的栈", actual=name,
        ))
    if args.concurrent_sign_ins is not None:
        checks.append(Check("concurrent_sign_ins.range", 2 <= args.concurrent_sign_ins <= 100, expected="2 到 100", actual=args.concurrent_sign_ins))
    if args.agent_questions is not None and {items.PLATFORM, items.AGENT_QUESTIONS} & set(chosen):
        try:
            items_more.load_questions(os.path.expanduser(args.agent_questions))
            problem = None
        except (OSError, ValueError) as error:
            problem = f"{type(error).__name__}: {error}"
        checks.append(Check("agent_questions.readable", problem is None, expected="题目文件读得了、形状对", actual=problem or args.agent_questions))
    if args.unpinned_namespace_id is not None:
        checks.append(Check(
            "unpinned_namespace_id.shape",
            is_uuid(args.unpinned_namespace_id) and args.unpinned_namespace_id != args.namespace_id,
            expected="一个不同于 --namespace-id 的命名空间 ID", actual=args.unpinned_namespace_id,
        ))
    if args.execute and not args.summary:
        checks.append(Check("credentials.named", bool(args.profile or args.ambient_credentials),
                            expected="--profile <配置名> 或 --ambient-credentials", actual=None))
        needs_admin = [n for n in chosen if n in ITEMS_AS_FIRST_ADMIN and n not in idle
                       and not (n == items.COA_TOOLS and args.without_end_user_identity is not None)]  # 27 只有后一半用它
        have = bool(environ.get(items.ADMIN_USER_VARIABLE)) and bool(environ.get(items.ADMIN_PASSWORD_VARIABLE))
        checks.append(Check("first_admin.credentials_in_environment", not needs_admin or have,
                            expected=f"{items.ADMIN_USER_VARIABLE} 和 {items.ADMIN_PASSWORD_VARIABLE}（项 {needs_admin} 要）",
                            actual="已设置" if have else "没有设置"))
        if args.first_admin_login and items.FIRST_ADMIN in chosen:
            long_enough = len(environ.get(items.ADMIN_PASSWORD_VARIABLE, "")) >= items.MIN_PASSWORD
            checks.append(Check("first_admin.password_to_choose", long_enough,
                                expected=f"--first-admin-login 会把 {items.ADMIN_PASSWORD_VARIABLE} 选定为密码：至少 {items.MIN_PASSWORD} 个字符",
                                actual="够长" if long_enough else "太短或没有设置"))
    return checks


# ---- 真实的客户端 --------------------------------------------------------------------------


def run_wiring(argv: list[str], **overrides: Any) -> tuple[int, dict[str, Any]]:
    """在本进程里跑接线工具的一步，返回（退出码，结果文档）。"""
    out = io.StringIO()
    try:
        code = wiring_cli.main(argv, stdout=out, stderr=io.StringIO(), **overrides)
    except SystemExit as exit_:  # argparse 拒绝了参数
        return EXIT_REFUSED, {"ok": False, "error": f"coa-wiring 不接受这些参数（退出码 {exit_.code}）", "checks": []}
    try:
        document = json.loads(out.getvalue())
    except ValueError:
        document = {"ok": False, "error": "coa-wiring 没有输出结果", "checks": []}
    return code, document


def real_deps(args: argparse.Namespace, ids: Identifiers) -> items.Deps:
    """真实的客户端。只在这里引入 boto3；创建客户端本身不发请求。"""
    import boto3
    from botocore.config import Config

    session = boto3.Session(profile_name=args.profile, region_name=ids.region) if args.profile else boto3.Session(region_name=ids.region)
    if session.get_credentials() is None:
        raise Refused("没有找到 AWS 凭证")
    once = Config(read_timeout=300, retries={"total_max_attempts": 1})  # 客户端不自动重试；只读的动作由 aws.Directory 再问一次
    return items.Deps(
        transport=UrllibTransport(os.path.expanduser(args.ca_file)),
        ssm=session.client("ssm"),
        lambda_=session.client("lambda", config=once),
        secrets=session.client("secretsmanager"),
        wiring=run_wiring,
        now=lambda: datetime.datetime.now(datetime.UTC),
        monotonic=time.monotonic,
        sleep=time.sleep,
        environ=os.environ,
        log=lambda message: print(message, file=sys.stderr, flush=True),
        aws=session.client,
    )


# ---- 驱动自己做的步骤（汇总里的 steps） ----------------------------------------------------


class Steps:
    """各项之外驱动做的事：每一步、结果、用时。存在运行目录的 ``steps.json`` 里，同一轮之后的调用接着记。"""

    def __init__(self, run: Run, masker: Masker, deps: items.Deps, out: TextIO) -> None:
        self.masker, self.deps, self.out = masker, deps, out
        self.path = run.evidence_dir / "steps.json"
        self.rows: list[dict[str, Any]] = []
        self.failed: list[str] = []
        if self.path.exists():
            try:
                self.rows = json.loads(self.path.read_text(encoding="utf-8"))
            except ValueError:
                self.rows = []

    def run(self, name: str, action: Callable[[], Any], *, refuse: bool = False) -> bool:
        began = self.deps.monotonic()
        row: dict[str, Any] = {"at": self.deps.now().strftime("%Y-%m-%dT%H:%M:%SZ"), "step": name, "status": "done"}
        refusal: Refused | None = None
        try:
            row["detail"] = action()
        except Refused as error:
            refusal = error
            row.update(status="failed", detail=str(error)[:600])
        except Exception as error:  # noqa: BLE001 - 一步没做成要记下来；各项自己说明它的代价
            row.update(status="failed", detail=f"{type(error).__name__}: {str(error)[:400]}")
        row["seconds"] = round(self.deps.monotonic() - began)
        row = self.masker.obj(row)
        self.rows.append(row)
        if row["status"] != "done":
            self.failed.append(name)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.rows, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
        print(f"-- {name}: {row['status']}" + (f" — {row['detail']}" if row["status"] == "failed" else ""), file=self.out, flush=True)
        if refusal is not None and refuse:
            raise refusal
        return row["status"] == "done"


def identify(ctx: items.Context) -> str:
    """问目标它是哪套环境。对不上就抛 ``Refused``：之后的每一项都会在那个目标上建东西、改东西。"""
    ids, console_url, issuer = ctx.ids, ctx.console_url, ctx.issuer
    try:
        if ctx.no_wiring:
            # 接线之前：按名字查到网关（只读），过一遍拒绝名单；runtime 和目标还没有，不问
            found = wiring_gateway.find_gateway(ctx.deps.aws("bedrock-agentcore-control"), ids.gateway_name)
            enforce(gateway_checks(ids, found))
            gateway_id, wiring_says = found.get("gatewayId"), f"COA is not wired yet ({ctx.no_wiring})"
            if not gateway_id:
                raise Refused(f"没有查到这套环境的网关 {ids.gateway_name}")
        else:
            output = ctx.run.evidence_dir / "identify" / "coa-wiring-precheck.json"
            code, report = ctx.deps.wiring(["precheck", *items.wiring_arguments(ctx), "--output", str(output)])
            gateway = (report.get("data") or {}).get("gateway") or {}
            gateway_id = gateway.get("gatewayId")
            if code == EXIT_REFUSED or not gateway_id:
                raise Refused(f"接线工具的 precheck 没有认出这套环境的网关 {ids.gateway_name}：{report.get('error') or '没有查到网关'}")
            not_ready = [entry["id"] for entry in report.get("checks") or [] if not entry.get("ok")]
            wiring_says = f"coa-wiring precheck has failing checks: {not_ready}" if not_ready else "coa-wiring precheck passes"

        document = idp.discovery(ctx.new_console().agent, issuer)
        if document.get("issuer") != issuer:
            raise Refused(f"{issuer} 的发现文档报的签发者是 {document.get('issuer')!r}，不是它自己")
        anonymous = ctx.new_console()
        if not anonymous.auth_status().get("sso_login_url"):
            raise Refused(f"控制台 {console_url} 没有接统一登录：不是这套环境的控制台")
        _, facts = anonymous.sso_begin("/")
        if not facts.get("endpoint", "").startswith(issuer + "/"):
            raise Refused(f"控制台 {console_url} 把登录交给 {facts.get('endpoint')}，不是 {issuer}")
        if facts.get("client_id") != LOGIN_CLIENT or facts.get("redirect_uri") != console_url + OIDC_CALLBACK_PATH:
            raise Refused(f"控制台 {console_url} 的授权请求不是它自己的客户端和回调地址：{facts.get('client_id')} / {facts.get('redirect_uri')}")
        platform = ctx.admin().platform_gateway_ids()
        if platform != [gateway_id]:
            raise Refused(
                f"控制台 {console_url} 自己的网关是 {platform}，按名字 {ids.gateway_name} 查到的是 {gateway_id}：不是同一套环境"
            )
    except (HttpError, ConsoleError, idp.IdpError, AwsError) as error:
        raise Refused(f"问不到目标是哪套环境：{error}") from error
    return f"gateway {ids.gateway_name} is the console's own; the console signs in at {issuer}; {wiring_says}"


# ---- 演练 ----------------------------------------------------------------------------------


def plan(args: argparse.Namespace, ids: Identifiers, chosen: list[int], run_id: str | None, checks: list[Check]) -> dict[str, Any]:
    """这次调用会做的每一步。纯函数，什么都不调。"""
    console, issuer = args.console_url.rstrip("/"), args.issuer.rstrip("/")
    shown = run_id or "<新起一个>"
    deployment = f"{ids.coa_prefix}-{ids.coa_env}"
    names = {
        "console": console, "issuer": issuer, "init": ids.initializer_function,
        "password_parameter": args.console_password_parameter,
        "initial_admin_secret": f"{deployment}-idp/initial-admin-password", "user_secret_prefix": f"{deployment}-idp/users/",
        "member": f"lpcoa-acc-{shown}@example.com", "key": f"lpcoa-acc-{shown}", "agent": f"lpacc-{shown}", "deployment": deployment,
        "provider": str(args.model_provider_name), "model": str(args.model_name),
        "namespace": str(ids.namespace_id or "<no data domain given: --namespace-id>"),
        "lockout": str(args.lockout_failures), "concurrent": str(args.concurrent_sign_ins), "host_stack": str(args.launchpad_stack_name),
        "identity": ids.identity_name, "target": ids.target_name,
        "service_log_group": ids.runtime_log_group if ids.runtime_arn else "<the service runtime's log group: COA is not wired yet>",
        "launchpad_env": ids.launchpad_env,
    }
    steps: list[dict[str, Any]] = []
    if chosen or args.teardown:
        steps.append({
            "step": "identify: ask the target which environment it is; refuse unless it is the named one",
            "calls": ["bedrock-agentcore-control:ListGateways, GetGateway (the gateway by its name; COA is not wired yet)" if args.without_coa_wiring
                      else "coa-wiring precheck (read-only AWS control plane)", f"GET {issuer}/.well-known/openid-configuration",
                      f"GET {console}/api/auth/status", f"GET {console}/api/auth/oidc/login",
                      f"ssm:GetParameter {args.console_password_parameter} (with decryption)", f"POST {console}/api/auth/login",
                      f"GET {console}/api/registry/import-gateway/preview"],
            "changes": ["none"],
        })
    staged = items.Context.__new__(items.Context)  # 只为问"这一项现在跑不跑"：不建任何客户端
    staged.no_wiring = (args.without_coa_wiring or "").strip() or None
    staged.no_data_pages = (args.without_data_pages or "").strip() or None
    staged.no_end_user = (args.without_end_user_identity or "").strip() or None
    staged.keep_admin_sessions = (args.keep_builtin_admin_sessions or "").strip() or None
    staged.test_admin = (args.test_administrator or "").strip() or None
    staged.no_exclusive = (args.without_exclusive_items or "").strip() or None
    for number in chosen:
        step, reason = items.plan_of(number, names), staged.not_ready_for(number)
        if reason:
            step = {"step": step["step"], "calls": [], "changes": ["none"], "not run": reason}
        elif ((staged.no_data_pages and number in items.PARTLY_NEED_DATA_PAGES) or (staged.no_wiring and number in items.PARTLY_NEED_WIRING)
              or (staged.no_end_user and number in items.PARTLY_NEED_END_USER_IDENTITY)
              or (staged.keep_admin_sessions and number in items.PARTLY_SIGN_THE_BUILTIN_ADMIN_OUT)):
            step = {**step, "not run": "the part of this item that needs what is not there yet; the item ends as not-run, its other checks are recorded"}
        steps.append(step)
    if args.teardown or (args.round and args.teardown_after != "never"):
        when = {"pass": "when every item passed", "always": "always", "never": ""}[args.teardown_after]
        steps.append({
            "step": "teardown" + ("" if args.teardown else f" ({when})"),
            "calls": [f"DELETE {console}/api/auth/api-credentials/{{id}}", f"DELETE {console}/api/users/{{id}}",
                      f"lambda:Invoke {ids.initializer_function} (delete-user)", f"DELETE {console}/api/agents/{{id}}"],
            "changes": [f"deletes what the run recorded in its state.json: {names['member']} and the other accounts its items opened "
                        "(at the identity provider and in the console), their /v1 access credentials, the accounts it applied for, "
                        f"and its agents that are still there ({names['agent']} among them)"],
        })
    if args.summary:
        steps.append({"step": "regenerate summary.json from the results on disk", "calls": [], "changes": ["summary.json"]})
    return {
        "tool": TOOL_NAME,
        "mode": "execute" if args.execute else "dry-run",
        "run_id": run_id,
        "evidence_dir": str(pathlib.Path(args.evidence_dir).expanduser() / (run_id or "<run-id>")),
        "inputs": {**ids.as_dict(), "console_url": console, "issuer": issuer, "console_workspace": args.console_workspace,
                   "console_user": args.console_user, "console_password_parameter": args.console_password_parameter},
        "items": chosen,
        "exclusive_items": [] if staged.no_exclusive else sorted(set(chosen) & items.EXCLUSIVE),
        "checks": [check.as_dict() for check in checks],
        "planned": steps,
    }


# ---- 入口 ----------------------------------------------------------------------------------


def _print_summary(summary: dict[str, Any], out: TextIO) -> None:
    for row in summary["items"]:
        took = f" {row['seconds']}s" if row.get("seconds") is not None else ""
        print(f"  {row['item']:>2} {row['status']:<8}{took:>7}  {row['title']}" + (f" — {row['reason']}" if row["reason"] else ""), file=out)
    for name, what in (summary.get("left_behind") or {}).items():
        print(f"  left behind: {name}: {what}", file=out)
    print(f"{verdict_line(summary)}; summary: {summary['evidence_dir']}/summary.json", file=out, flush=True)


def main(
    argv: list[str] | None = None,
    *,
    deps_factory: DepsFactory = real_deps,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    out, err = stdout or sys.stdout, stderr or sys.stderr
    environ = os.environ if environ is None else environ
    parser = build_parser()
    arguments = sys.argv[1:] if argv is None else argv
    for argument in arguments:  # argparse 会去读 @文件：先看它在不在检出里
        if argument.startswith("@") and wiring_cli.repository_of(argument[1:]) is not None:
            parser.error(f"参数文件 {argument[1:]} 在 git 检出里；里面有带账号 ID 的 ARN，放到检出之外")
    args = parser.parse_args(arguments)
    try:
        chosen = chosen_items(args)
        expected = expected_items(args)
        ids = identifiers_from(args)
        checks = acceptance_checks(args, ids, chosen, environ)
        failed = [check for check in checks if not check.ok]
        if failed and not args.execute and not args.summary:
            print(json.dumps(plan(args, ids, chosen, args.run_id, checks), ensure_ascii=False, indent=1), file=out)
        enforce(checks)
        if not args.execute and not args.summary:
            print(json.dumps(plan(args, ids, chosen, args.run_id, checks), ensure_ascii=False, indent=1), file=out)
            print(f"{TOOL_NAME}: 演练，什么都没有调用。加 --execute 才真正去做。", file=err)
            return EXIT_OK

        run_id = args.run_id or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        run = Run(run_id, pathlib.Path(args.evidence_dir).expanduser().resolve() / run_id, args.console_url.rstrip("/"))
        if args.teardown and args.expect is None:
            # 清理不是重判：这一轮上一次汇总针对哪些项，清理之后的汇总还针对哪些项
            expected = expected_last_time(run) or expected
        if args.summary:
            if not run.evidence_dir.is_dir():
                raise Refused(f"没有这一轮的结果目录 {run.evidence_dir}")
            summary = summarize(run, items.TITLES, expected)
            _print_summary(summary, out)
            return EXIT_OK if summary["ok"] else EXIT_NOT_OK

        deps = deps_factory(args, ids)
        run.evidence_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        masker = Masker([environ.get(items.ADMIN_PASSWORD_VARIABLE, "")])
        ctx = items.Context(args, ids, deps, run, masker)
        steps = Steps(run, masker, deps, out)
        print(f"run {run_id} -> {run.base_url} [{ids.coa_prefix}-{ids.coa_env}, launchpad {ids.launchpad_env}] evidence: {run.evidence_dir}", file=out)
        steps.run("identify: the target is the named environment", lambda: identify(ctx), refuse=True)

        for number in chosen:
            items.run(ctx, number)
        summary = summarize(run, items.TITLES, expected)
        clean = args.teardown or (args.round and (args.teardown_after == "always" or (args.teardown_after == "pass" and summary["ok"])))
        if clean:
            steps.run("teardown: what the run created", lambda: items.teardown(ctx))
        extra = {
            "deployment": {"prefix": ids.coa_prefix, "env": ids.coa_env, "region": ids.region,
                           "launchpad_env": ids.launchpad_env, "gateway": ids.gateway_name, "issuer": ctx.issuer},
            "steps": steps.rows,
            "left_behind": items.left_behind(ctx),
        }
        summary = summarize(run, items.TITLES, expected, extra)
        _print_summary(summary, out)
        if args.teardown and not chosen:
            remaining = [name for name, what in extra["left_behind"].items() if not what.startswith("kept on purpose")]
            return EXIT_OK if not remaining and not steps.failed else EXIT_NOT_OK
        return EXIT_OK if summary["ok"] else EXIT_NOT_OK
    except Refused as refusal:
        print(f"{TOOL_NAME}: 拒绝运行：{str(refusal).removeprefix('拒绝运行：')}", file=err)
        return EXIT_REFUSED
    except Exception as error:  # noqa: BLE001 - 任何没料到的报错都变成退出码 3
        print(f"{TOOL_NAME}: 运行出错：{type(error).__name__}: {error}", file=err)
        return EXIT_ERROR
