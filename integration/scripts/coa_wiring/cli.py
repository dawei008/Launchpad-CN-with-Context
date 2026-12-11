"""命令行入口。

    coa-wiring <步骤> --region … --launchpad-env … --gateway-name … （全部显式，没有默认值）

每一步往标准输出写一份 JSON 结果（``--output`` 另存一份）。退出码：

    0  这一步的检查全部通过
    1  有检查没过（结果里 ``checks`` 中 ``ok`` 为假的那些）
    2  拒绝运行：参数不合法、标识互相不一致，或在冻结的名单里
    3  运行出错（云上的调用报错、控制台没有按预期作答）

会改东西或经网关发工具调用的步骤默认是演练：只做只读的读取，把要做的事列在 ``planned`` 里。
加 ``--execute`` 才真正去做。参数可以写进文件，用 ``@文件名`` 引用（每行一个参数）。

操作者给的文件（参数文件、夹具、CA）和工具产出的结果文件都必须在 git 检出之外：它们带着账号 ID 或环境的名字，
留在检出里是未跟踪文件，COA 的部署脚本会因为"检出不干净"而拒绝。结果默认存到
``$COA_WIRING_OUTPUT_DIR``，没设就是 ``~/.local/state/lpcoa/coa-wiring/``。
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import sys
import time
import urllib.parse
from typing import Any, Callable, Mapping, TextIO

from . import TOOL_NAME, coa, steps
from .console import ConsoleClient, ConsoleError, check_base_url
from .guard import LIST_TOOL, Identifiers, Refused, enforce, static_checks
from .mcp import McpClient, SigV4Transport
from .report import DRY_RUN, EXECUTE, READ_ONLY, Report, utc_text

EXIT_OK, EXIT_CHECK_FAILED, EXIT_REFUSED, EXIT_ERROR = 0, 1, 2, 3
OUTPUT_DIR_VARIABLE = "COA_WIRING_OUTPUT_DIR"
DEFAULT_OUTPUT_DIR = "~/.local/state/lpcoa/coa-wiring"
_PARAMETER_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_LOGIN_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}")
PROBE_TOOL = "list_metrics"  # 除了数据域（--namespace-id，每次调用都点名）不要别的参数的那一个工具

DepsFactory = Callable[[argparse.Namespace, Identifiers], steps.Deps]


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("要是正整数")
    return value


#: 以测试账户登录控制台的那一组参数（``steps.Person``）。
PERSON_OPTIONS = ("console_url", "console_ca_file", "console_workspace", "idp_issuer", "user_login", "user_password_parameter")
#: 网关上挂着拦截器时要以测试账户本人发调用的三步：这一组参数对它们是可选的，要给就给全。
PERSON_STEPS = ("check-killswitch", "check-limits", "check-pin")


def _signing_in(parser: argparse.ArgumentParser, *, required: bool) -> None:
    note = "" if required else "（网关上挂着拦截器时才用得到；要给就六项都给）"
    parser.add_argument("--console-url", required=required, help="Launchpad 控制台，https://<主机>[:端口]" + note)
    parser.add_argument("--console-ca-file", required=required, help="签发控制台和入口证书的 CA（PEM）；只信任它")
    parser.add_argument("--console-workspace", required=required, help="工作区 ID")
    parser.add_argument("--idp-issuer", required=required, help="身份源的签发者地址，https://<入口地址>:<端口>/idp/realms/<realm>；登录途中只允许停在它下面的页面上")
    parser.add_argument("--user-login", required=required, help="身份源里一个合成账号的登录名（不是内置管理员：它不在身份源里，没有用户令牌）")
    parser.add_argument("--user-password-parameter", required=required, help="存着该账号密码的 SSM 参数名（只读取，不输出）")


def as_person(parser: argparse.ArgumentParser) -> None:
    """切断开关、限额、开放的数据域这三步：网关上挂着拦截器时，调用以一个在数据域里有授权的测试账户经控制台发。"""
    _signing_in(parser.add_argument_group(
        "测试账户", "网关上挂着拦截器时，不带本人令牌的调用到不了 COA：这一步改为以这个账户本人经控制台发调用。没挂拦截器时不用给"),
        required=False)


def person_from(args: argparse.Namespace) -> steps.Person | None:
    """命令行上给的测试账户；一项都没给就是 ``None``（``_prepare`` 已经拒绝了只给一部分的）。"""
    if not any(getattr(args, name, None) for name in PERSON_OPTIONS):
        return None
    return steps.Person(
        console_url=args.console_url, ca_file=args.console_ca_file, workspace=args.console_workspace,
        issuer=args.idp_issuer.rstrip("/"), login=args.user_login, password_parameter=args.user_password_parameter,
        call_timeout=args.call_timeout_seconds,
    )


def build_parser() -> argparse.ArgumentParser:
    identifiers = argparse.ArgumentParser(add_help=False)
    group = identifiers.add_argument_group("环境标识（全部必填，没有默认值）")
    group.add_argument("--region", required=True, help="区域，如 cn-northwest-1")
    group.add_argument("--launchpad-env", required=True, help="Launchpad 的环境名，如 v3")
    group.add_argument("--gateway-name", required=True, help="网关的名字，如 launchpad-gw-v3；ID 由工具按名字查")
    group.add_argument("--target-name", required=True, help="网关目标的名字；工具名是 <目标名>___<工具>")
    group.add_argument("--runtime-arn", required=True, help="COA 专用 runtime 的 ARN（COA 栈的输出）")
    group.add_argument("--coa-prefix", required=True, help="COA 的资源前缀，如 coa3")
    group.add_argument("--coa-env", required=True, help="COA 的环境名，如 v3")
    group.add_argument("--identity-name", required=True, help="COA 服务身份的名字，如 launchpad")
    identifiers.add_argument(
        "--output", help=f"结果 JSON 存到这个文件（必须在 git 检出之外）。不给就存到 ${OUTPUT_DIR_VARIABLE} 或 {DEFAULT_OUTPUT_DIR} 下"
    )

    def principal(required: bool) -> argparse.ArgumentParser:
        parent = argparse.ArgumentParser(add_help=False)
        parent.add_argument("--principal", required=required, help="服务身份的主体（add-service-identity 返回的 sub）")
        parent.add_argument("--namespace-id", required=required, help="专用服务固定的命名空间 ID")
        return parent

    # 接线本身不需要数据域：建目标、通道冒烟只要主体。开放哪个数据域在控制台的数据域页面上做。
    wiring = argparse.ArgumentParser(add_help=False)
    wiring.add_argument("--principal", required=True, help="服务身份的主体（add-service-identity 返回的 sub）")
    wiring.add_argument("--namespace-id", help="可以不给。给了，预检另外核对它在开放的数据域里")

    pin = argparse.ArgumentParser(add_help=False)
    pin.add_argument("--principal", required=True, help="服务身份的主体（add-service-identity 返回的 sub）")
    which = pin.add_mutually_exclusive_group(required=True)
    which.add_argument("--namespace-id", help="专用服务要开放的命名空间 ID：写入之后开放的就只有它")
    which.add_argument("--clear", action="store_true", help="清空：此后专用服务拒绝一切调用，直到再次写入")

    aws = argparse.ArgumentParser(add_help=False)
    credentials = aws.add_mutually_exclusive_group(required=True)
    credentials.add_argument("--profile", help="AWS 配置名")
    credentials.add_argument("--ambient-credentials", action="store_true", help="用环境里的凭证（实例角色、环境变量）")
    aws.add_argument("--call-timeout-seconds", type=_positive, default=200, help="单次经网关调用的超时")

    execute = argparse.ArgumentParser(add_help=False)
    execute.add_argument("--execute", action="store_true", help="真正去做。不加就是演练")

    waiting = argparse.ArgumentParser(add_help=False)
    waiting.add_argument("--ready-timeout-seconds", type=_positive, default=300)
    waiting.add_argument("--poll-seconds", type=_positive, default=5)

    parser = argparse.ArgumentParser(prog=TOOL_NAME, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, fromfile_prefix_chars="@")
    sub = parser.add_subparsers(dest="step", required=True, metavar="<步骤>")
    sub.add_parser("validate", parents=[identifiers, principal(False)], help="不连云：只校验标识和拒绝名单")
    sub.add_parser("precheck", parents=[identifiers, principal(False), aws], help="只读：网关、runtime、目标的现状；给了 --principal 还核对 COA 的资源策略认的是不是网关现在的角色")
    sub.add_parser(
        "check-namespaces", parents=[identifiers, wiring, aws],
        help="只读：控制项里开放的数据域读得懂，现在开放的是哪些；给了 --namespace-id 还核对开放的恰好是它。升级时部署阶段二之前必须通过",
    )  # fmt: skip
    sub.add_parser(
        "set-namespaces", parents=[identifiers, pin, aws, execute],
        help="把专用服务开放的数据域写进控制项（条件写入，写完读回）；--clear 是清空。不用重新部署，下一次调用生效",
    )  # fmt: skip
    pin_check = sub.add_parser(
        "check-pin", parents=[identifiers, principal(True), aws, execute],
        help="清空后被拒、指向一个不存在的数据域（工具现生成的随机 ID）读不到数据、恢复后照常（独占；结束时恢复，恢复不了就清空）",
    )  # fmt: skip
    pin_check.add_argument("--attempts", type=_positive, default=3, help="清空后、恢复后各最多调几次")
    as_person(pin_check)
    sub.add_parser("create-target", parents=[identifiers, wiring, aws, execute, waiting], help="建目标并等到 READY（不需要数据域）")
    sub.add_parser(
        "smoke-channel", parents=[identifiers, wiring, aws, execute],
        help="通道冒烟（部署时做，不需要数据域）：七个工具列得出来；不带用户令牌的调用被拒——一个都没开放时原因是“没有数据域开放”",
    )  # fmt: skip
    sub.add_parser("sync-target", parents=[identifiers, aws, execute, waiting], help="让网关重新同步目标的工具清单")
    delete = sub.add_parser("delete-target", parents=[identifiers, aws, execute, waiting], help="删目标（建错了重来时用）")
    delete.add_argument("--confirm-target-id", required=True, help="要删的目标 ID，必须等于按名字查到的那个")

    ungranted = sub.add_parser("smoke-ungranted", parents=[identifiers, principal(True), aws, execute], help="不带用户令牌的冒烟：工具调用必须因没有点名用户被拒（任何时候都可以做）")
    ungranted.add_argument("--coa-checks", action="store_true", help="另外只读核对 COA 一侧：日计数加一、有 refused/user_token_missing 的审计行")
    ungranted.add_argument("--audit-wait-seconds", type=_positive, default=90, help="等审计行出现在日志里的最长时间")

    def signing_in(parser: argparse.ArgumentParser) -> None:
        """以身份源里的一个账号登录控制台、由控制台带着它的令牌调 COA 的两步共用的参数。"""
        _signing_in(parser, required=True)

    granted = sub.add_parser(
        "smoke-granted", parents=[identifiers, principal(True), aws, execute],
        help="授权后：以一个有授权的测试账号的身份，六个工具各一次带数据调用，加必须被拒的几种；另验不带令牌被拒",
    )
    granted.add_argument("--fixture", required=True, help="夹具文件（JSON）：这套环境的数据集上每个工具的参数和期望")
    granted.add_argument("--unpinned-namespace-id", required=True, help="另一个命名空间的 ID（专用服务没有固定它），用来验证会被拒")
    signing_in(granted)

    catalog = sub.add_parser("register-catalog", parents=[identifiers, aws, execute], help="把七个工具登记进 Launchpad 的工具目录并核对")
    catalog.add_argument("--console-url", required=True, help="Launchpad 控制台，https://<主机>[:端口]")
    catalog.add_argument("--console-ca-file", required=True, help="签发控制台证书的 CA（PEM）；只信任它")
    catalog.add_argument("--console-workspace", required=True, help="工作区 ID")
    catalog.add_argument("--console-user", required=True, help="控制台内置管理员的用户名（local-admin；admin 是身份源里的第一个管理员）")
    catalog.add_argument("--console-password-parameter", required=True, help="存着该用户密码的 SSM 参数名（只读取，不输出）")

    limits = sub.add_parser("check-limits", parents=[identifiers, principal(True), aws, execute], help="读回限额；执行模式下临时调低验证后恢复（独占）")
    limits.add_argument("--expect-calls-per-minute", type=_positive, required=True)
    limits.add_argument("--expect-calls-per-day", type=_positive, required=True)
    limits.add_argument("--burst-limit", type=_positive, default=3, help="验证时临时设的每分钟限额")
    limits.add_argument("--include-daily", action="store_true", help="同时验证每日限额")
    as_person(limits)

    user = sub.add_parser(
        "smoke-user-token", parents=[identifiers, principal(True), aws, execute],
        help="最终用户身份的一组：没带令牌必须被拒、无效令牌必须被拒（直接经网关）、有效令牌（以一个账号登录控制台试调工具）",
    )
    user.add_argument("--user-granted", choices=("yes", "no"), required=True, help="--user-login 这个账号在这个命名空间有没有授权：决定带有效令牌的调用应当成功还是被拒")
    signing_in(user)
    user.add_argument("--coa-checks", action="store_true", help="另外只读核对 COA 的审计行：没带令牌的两次被拒、两种无效令牌的拒绝原因、identity=user")
    user.add_argument("--require-interceptor", action="store_true", help="网关上必须挂着拦截器：挂接之后用来确认按本人读数据的那一次走的是密封路（没挂着这一步就不通过）")
    user.add_argument("--audit-wait-seconds", type=_positive, default=90, help="等审计行出现在日志里的最长时间")

    kill = sub.add_parser("check-killswitch", parents=[identifiers, principal(True), aws, execute], help="停用后被拒、启用后恢复（独占）")
    kill.add_argument("--attempts", type=_positive, default=3, help="停用后、启用后各最多调几次")
    as_person(kill)
    return parser


def identifiers_from(args: argparse.Namespace) -> Identifiers:
    return Identifiers(
        region=args.region,
        launchpad_env=args.launchpad_env,
        gateway_name=args.gateway_name,
        target_name=args.target_name,
        runtime_arn=args.runtime_arn,
        coa_prefix=args.coa_prefix,
        coa_env=args.coa_env,
        identity_name=args.identity_name,
        principal=getattr(args, "principal", None),
        namespace_id=getattr(args, "namespace_id", None),
    )


def real_deps(args: argparse.Namespace, ids: Identifiers) -> steps.Deps:
    """真实的客户端。只在这里引入 boto3；创建客户端本身不发请求。"""
    import boto3
    from botocore.config import Config

    session = boto3.Session(profile_name=args.profile, region_name=ids.region) if args.profile else boto3.Session(region_name=ids.region)
    if session.get_credentials() is None:
        raise Refused("没有找到 AWS 凭证")

    def frozen() -> Any:
        return session.get_credentials().get_frozen_credentials()

    def log(message: str) -> None:
        print(utc_text(_utcnow()), message, file=sys.stderr, flush=True)

    # 初始化函数的动作不自动重试：超时之后再发一次等于做两遍。
    once = Config(read_timeout=300, retries={"total_max_attempts": 1})
    return steps.Deps(
        control=session.client("bedrock-agentcore-control"),
        sts=session.client("sts"),
        lambda_=session.client("lambda", config=once),
        dynamodb=session.client("dynamodb"),
        logs=session.client("logs"),
        ssm=session.client("ssm"),
        iam=session.client("iam"),
        mcp=lambda url: McpClient(SigV4Transport(url, ids.region, frozen, args.call_timeout_seconds)),
        console=_console_client,
        sso=_signed_in_user,
        now=_utcnow,
        monotonic=time.monotonic,
        sleep=time.sleep,
        log=log,
    )


def _console_client(base: str, ca_file: str, workspace: str) -> ConsoleClient:
    from .sso import UrllibTransport  # 只有调控制台的这一步用得到验收驱动

    return ConsoleClient(base, workspace, UrllibTransport(ca_file))


def _signed_in_user(base: str, ca_file: str, workspace: str) -> Any:
    from .sso import signed_in_user  # 只有这一步用得到验收驱动里的登录代码

    return signed_in_user(base, ca_file, workspace)


def _password_parameter(option: str, parameter: str, ids: Identifiers) -> None:
    """存密码的参数属于哪套环境，只能从名字上看：要以 -<环境名> 结尾（默认部署的那一个不带后缀）。"""
    if not _PARAMETER_NAME.fullmatch(parameter) or not parameter.endswith(f"-{ids.launchpad_env}"):
        raise Refused(
            f"{option} {parameter!r}：要是不带斜杠的 SSM 参数名，以 -{ids.launchpad_env} 结尾"
            "（不带环境后缀的名字是默认部署的）"
        )


def _console_files(args: argparse.Namespace) -> None:
    try:
        check_base_url(args.console_url)
    except ConsoleError as error:
        raise Refused(str(error)) from error
    _outside_repository("CA 文件", args.console_ca_file)
    if not os.path.isfile(args.console_ca_file):
        raise Refused(f"CA 文件 {args.console_ca_file} 不存在")


def repository_of(path: str | os.PathLike[str]) -> pathlib.Path | None:
    """``path`` 所在的 git 检出的根；不在任何检出里就是 ``None``。（与预检工具同一条规则：往上有 ``.git``。）"""
    resolved = pathlib.Path(path).expanduser().resolve()
    return next((parent for parent in resolved.parents if (parent / ".git").exists()), None)


def _outside_repository(what: str, path: str | os.PathLike[str]) -> None:
    root = repository_of(path)
    if root is not None:
        raise Refused(
            f"{what} {path} 在 git 检出 {root} 里。带账号 ID 或环境名字的文件放到检出之外："
            "留在检出里是未跟踪文件，COA 的部署脚本会因为检出不干净而拒绝，也迟早被误提交"
        )


def output_path(args: argparse.Namespace, moment: datetime.datetime, environ: Mapping[str, str]) -> pathlib.Path:
    """结果文件的位置：``--output``，否则是默认目录下的 ``<步骤>-<UTC 时间>.json``。在检出里就拒绝。"""
    if args.output:
        path = pathlib.Path(args.output).expanduser()
    else:
        directory = pathlib.Path(environ.get(OUTPUT_DIR_VARIABLE) or DEFAULT_OUTPUT_DIR).expanduser()
        path = directory / f"{args.step}-{moment.astimezone(datetime.UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    _outside_repository("结果文件", path)
    return path


def _save(path: pathlib.Path, document: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # 里面有带账号 ID 的 ARN
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(document + "\n")


def _prepare(args: argparse.Namespace, ids: Identifiers) -> dict[str, Any]:
    """连云之前能查的都先查：文件的位置、夹具的形状、控制台地址、范围。不过就拒绝。"""
    prepared: dict[str, Any] = {}
    if args.step == "smoke-granted":
        _outside_repository("夹具文件", args.fixture)
        try:
            with open(args.fixture, encoding="utf-8") as handle:
                fixture = json.load(handle)
        except (OSError, ValueError) as error:
            raise Refused(f"夹具文件 {args.fixture} 读不了：{error}") from error
        prepared = {"calls": steps.granted_calls(ids, fixture, args.unpinned_namespace_id)}
    if args.step == "register-catalog":
        _console_files(args)
        _password_parameter("--console-password-parameter", args.console_password_parameter, ids)
    signs_in = args.step in ("smoke-user-token", "smoke-granted")
    if args.step in PERSON_STEPS:
        given = [name for name in PERSON_OPTIONS if getattr(args, name, None)]
        if given and len(given) != len(PERSON_OPTIONS):
            missing = ["--" + name.replace("_", "-") for name in PERSON_OPTIONS if name not in given]
            raise Refused(f"测试账户的六项要么都给、要么都不给；还缺 {'、'.join(missing)}")
        signs_in = bool(given)
    if signs_in:
        _console_files(args)
        _password_parameter("--user-password-parameter", args.user_password_parameter, ids)
        issuer = urllib.parse.urlsplit(args.idp_issuer)
        if issuer.scheme != "https" or not issuer.netloc or "/realms/" not in issuer.path or issuer.query:
            raise Refused(f"--idp-issuer {args.idp_issuer!r}：要是 https://<入口地址>[:端口]/…/realms/<realm>")
        if not _LOGIN_NAME.fullmatch(args.user_login):
            raise Refused(f"--user-login {args.user_login!r}：要是身份源里的登录名（3 到 32 个字符的小写字母、数字、. _ -）")
    if args.step == "check-limits" and args.burst_limit > 10:
        raise Refused("--burst-limit 最大 10")
    if args.step in ("check-killswitch", "check-pin") and args.attempts > 10:
        raise Refused("--attempts 最大 10")
    return prepared


def _run(args: argparse.Namespace, ids: Identifiers, deps: steps.Deps, report: Report, prepared: dict[str, Any]) -> None:
    waiting = {"timeout": getattr(args, "ready_timeout_seconds", 0), "interval": getattr(args, "poll_seconds", 0)}
    match args.step:
        case "precheck":
            steps.precheck(ids, deps, report)
        case "check-namespaces":
            steps.check_namespaces(ids, deps, report)
        case "set-namespaces":
            steps.set_namespaces(ids, deps, report, clear=args.clear)
        case "check-pin":
            steps.check_pin(ids, deps, report, probe_tool=PROBE_TOOL, attempts=args.attempts, person=person_from(args))
        case "create-target":
            steps.create_target(ids, deps, report, **waiting)
        case "sync-target":
            steps.sync_target(ids, deps, report, **waiting)
        case "delete-target":
            steps.delete_target(ids, deps, report, confirm_target_id=args.confirm_target_id, **waiting)
        case "smoke-channel":
            steps.smoke_channel(ids, deps, report, probe_tool=LIST_TOOL)
        case "smoke-ungranted":
            steps.smoke_ungranted(ids, deps, report, probe_tool=PROBE_TOOL, coa_checks=args.coa_checks, audit_wait=args.audit_wait_seconds)
        case "smoke-granted":
            steps.smoke_granted(
                ids, deps, report, calls=prepared["calls"],
                console_url=args.console_url, ca_file=args.console_ca_file, workspace=args.console_workspace,
                issuer=args.idp_issuer.rstrip("/"), login=args.user_login, password_parameter=args.user_password_parameter,
                call_timeout=args.call_timeout_seconds,
            )
        case "register-catalog":
            steps.register_catalog(
                ids, deps, report, console_url=args.console_url, ca_file=args.console_ca_file, workspace=args.console_workspace,
                username=args.console_user, password_parameter=args.console_password_parameter,
            )
        case "check-limits":
            steps.check_limits(
                ids, deps, report, expect_per_minute=args.expect_calls_per_minute, expect_per_day=args.expect_calls_per_day,
                burst_limit=args.burst_limit, include_daily=args.include_daily, probe_tool=PROBE_TOOL, person=person_from(args),
            )
        case "smoke-user-token":
            steps.smoke_user_token(
                ids, deps, report, probe_tool=PROBE_TOOL,
                user_granted=args.user_granted == "yes",
                console_url=args.console_url, ca_file=args.console_ca_file, workspace=args.console_workspace,
                issuer=args.idp_issuer.rstrip("/"), login=args.user_login, password_parameter=args.user_password_parameter,
                coa_checks=args.coa_checks, audit_wait=args.audit_wait_seconds, call_timeout=args.call_timeout_seconds,
                require_interceptor=args.require_interceptor,
            )
        case "check-killswitch":
            steps.check_killswitch(ids, deps, report, probe_tool=PROBE_TOOL, attempts=args.attempts, person=person_from(args))
        case _:  # pragma: no cover - argparse 已经拦住
            raise Refused(f"不认识的步骤 {args.step}")


def main(
    argv: list[str] | None = None,
    *,
    deps_factory: DepsFactory = real_deps,
    now: Callable[[], datetime.datetime] = _utcnow,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    parser = build_parser()
    arguments = sys.argv[1:] if argv is None else argv
    for argument in arguments:  # argparse 会去读 @文件：先看它在不在检出里
        if argument.startswith("@") and repository_of(argument[1:]) is not None:
            parser.error(f"参数文件 {argument[1:]} 在 git 检出里；里面有带账号 ID 的 ARN，放到检出之外")
    args = parser.parse_args(arguments)
    ids = identifiers_from(args)
    if args.step in ("validate", "precheck", "check-namespaces"):
        mode = READ_ONLY
    else:
        mode = EXECUTE if args.execute else DRY_RUN
    report = Report(args.step, mode, ids.as_dict(), now)
    saved: pathlib.Path | None = None
    try:
        checks = static_checks(ids)
        report.extend(checks)
        enforce(checks)
        saved = output_path(args, report.started_at, os.environ if environ is None else environ)
        prepared = _prepare(args, ids)
        if args.step != "validate":
            _run(args, ids, deps_factory(args, ids), report, prepared)
        code = EXIT_OK if report.ok else EXIT_CHECK_FAILED
    except Refused as refusal:
        report.error = str(refusal)
        code = EXIT_REFUSED
    except (coa.CoaError, ConsoleError) as error:
        report.error = str(error)
        code = EXIT_ERROR
    except Exception as error:  # noqa: BLE001 - 任何云上的报错都要变成一份结果和退出码 3
        report.error = f"{type(error).__name__}: {error}"
        code = EXIT_ERROR
    document = json.dumps(report.as_dict(), ensure_ascii=False, indent=1, default=str)
    print(document, file=out)
    if saved is not None:
        _save(saved, document)
    failed = [check.id for check in report.failed()]
    print(
        f"{utc_text(now())} {TOOL_NAME} {args.step} [{mode}] ok={report.ok} exit={code}"
        + (f" 没过的检查: {failed}" if failed else "")
        + (f" 错误: {report.error}" if report.error else "")
        + (f" 结果已存 {saved}" if saved is not None else " 结果没有存成文件"),
        file=err,
    )
    return code
