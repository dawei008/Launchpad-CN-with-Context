"""命令行。每个子命令往标准输出写一份 JSON，标准错误里一行摘要；账号 ID 不进任何输出。"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from . import EXIT_ERROR, EXIT_FAILED, EXIT_OK, EXIT_REFUSED, TOOL, envfile, guard, snapshot, steps
from .aws import AwsError, ClientFactory, Reader, Redactor, boto3_clients

ClientsFor = Callable[..., ClientFactory]

#: 模型网关的密钥对象与另一套环境共用时（guard.SHARED_OBJECT_VARIABLES），在哪几步的 manual 里提醒“那一套环境退役时不要把它一起删掉”：
#: 准备完成时、第一次用到它的部署之前、验收收尾时。
SHARED_OBJECT_REMINDERS = frozenset({("p", "post"), ("3", "pre"), ("6", "post")})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=TOOL,
        description="部署的只读预检与快照。默认只打印将要发出的只读调用；加 --execute 才真正调用。",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("steps", help="列出步骤（不连云）")
    commands.add_parser("variables", help="列出变量：由哪一步产生、被哪些步骤使用（不连云）")
    commands.add_parser("template", help="打印变量文件模板（env.example.env 就是它的输出）")

    validate = commands.add_parser("validate", help="不连云：变量文件的写法、拒绝名单、互相一致")
    validate.add_argument("--env-file", type=Path, required=True)
    validate.add_argument("--step", choices=sorted(steps.BY_ID), help="另外核对这一步要用的变量都已填")
    validate.add_argument("--phase", choices=("pre", "post"), default="post")
    validate.add_argument("--launchpad-config", type=Path, help="另外核对 deploy_cn.py 的配置文件与变量文件一致")

    for name, text in (("pre", "某一步做之前要成立的条件"), ("post", "某一步做之后的验证")):
        check = commands.add_parser(name, help=f"只读：{text}")
        check.add_argument("step", choices=sorted(steps.BY_ID))
        _cloud_arguments(check)
        check.add_argument("--output", type=Path, help="把结果另存一份（仓库之外）")

    snap = commands.add_parser("snapshot", help="只读：给账户里原有的东西和账号级共享项拍一张快照")
    _cloud_arguments(snap)
    snap.add_argument("--output", type=Path, required=True, help="快照文件（仓库之外；已存在就拒绝）")

    compare = commands.add_parser("compare", help="不连云：比对两张快照")
    compare.add_argument("--before", type=Path, required=True)
    compare.add_argument("--after", type=Path, required=True)
    return parser


def _cloud_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--env-file", type=Path, required=True, help="变量文件。没有默认环境，必须显式给出")
    parser.add_argument("--execute", action="store_true", help="真正发出只读调用；不加只打印计划")
    credentials = parser.add_mutually_exclusive_group()
    credentials.add_argument("--profile", help="执行时用的 AWS 配置名")
    credentials.add_argument("--ambient-credentials", action="store_true", help="执行时用环境里已有的凭证")


class _Output:
    def __init__(self, stdout: TextIO, stderr: TextIO, redactor: Redactor) -> None:
        self.stdout, self.stderr, self.redactor = stdout, stderr, redactor

    def result(self, result: dict[str, Any], *, save_to: Path | None = None) -> None:
        text = self.redactor.text(json.dumps(result, ensure_ascii=False, indent=1))
        self.stdout.write(text + "\n")
        if save_to is not None:
            # 快照和结果里有账户里的资源名和公网地址：只有属主能读，不看调用者的 umask
            save_to.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(str(save_to), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text + "\n")

    def say(self, line: str) -> None:
        self.stderr.write(self.redactor.text(f"{TOOL}: {line}") + "\n")


def _refuse(out: _Output, command: str, problems: list[str]) -> int:
    out.result({"tool": TOOL, "command": command, "ok": False, "refused": problems})
    out.say(f"拒绝运行（{len(problems)} 条）：" + "；".join(problems))
    return EXIT_REFUSED


def _load(args: argparse.Namespace, out: _Output, *, step: str | None, phase: str) -> tuple[dict[str, str], guard.Names]:
    """读变量文件并过拒绝名单；不合格就 ``guard.Refused``。"""
    try:
        values = envfile.load(args.env_file)
    except envfile.EnvFileError as error:
        raise guard.Refused([str(error)]) from error
    unknown = envfile.unknown_names(values)
    if unknown:
        raise guard.Refused([f"变量文件里有清单之外的名字（拼错的变量等于没给）：{', '.join(unknown)}"])
    out.redactor.accounts |= guard.Names(values).account_ids()
    names = guard.require(values)
    if step is not None:
        missing = envfile.missing_for(step, values, phase=phase)
        if missing:
            raise guard.Refused([f"步骤 {step}（{phase}）要用的变量还没填：{', '.join(missing)}"])
    return values, names


def _flatten(value: Any, path: str) -> dict[str, str]:
    if isinstance(value, dict):
        return {key: text for name, item in value.items() for key, text in _flatten(item, f"{path}.{name}").items()}
    if isinstance(value, list):
        return {key: text for index, item in enumerate(value) for key, text in _flatten(item, f"{path}[{index}]").items()}
    return {path: str(value)}


def launchpad_config_problems(config: Any, values: dict[str, str]) -> list[str]:
    """``deploy_cn.py`` 的配置文件与变量文件逐项一致，并且里面没有冻结环境的名字。"""
    if not isinstance(config, dict):
        return ["Launchpad 的配置文件不是 JSON 对象"]
    v = envfile.filled(values)
    parameters = config.get("parameters") if isinstance(config.get("parameters"), dict) else {}
    address = config.get("console_address") if isinstance(config.get("console_address"), dict) else {}
    pairs = (
        ("environment", config.get("environment"), "LPCOA_LAUNCHPAD_ENV"),
        ("stack_name", config.get("stack_name"), "LPCOA_LAUNCHPAD_STACK_NAME"),
        ("region", config.get("region"), "LPCOA_REGION"),
        ("release_bucket", config.get("release_bucket"), "LPCOA_LAUNCHPAD_RELEASE_BUCKET"),
        ("console_address.allocation_id", address.get("allocation_id"), "LPCOA_CONSOLE_EIP_ALLOCATION_ID"),
        ("console_address.ip_address", address.get("ip_address"), "LPCOA_CONSOLE_IP_ADDRESS"),
        # 主机检出的就是 COA 部署的那个提交；代码包在制品桶里按这个提交号命名
        ("parameters.GitCommit", parameters.get("GitCommit"), "SCL_EXPECT_COMMIT"),
        ("parameters.ConsolePasswordParameter", parameters.get("ConsolePasswordParameter"), "LPCOA_CONSOLE_PASSWORD_PARAMETER"),
        ("parameters.IdentityProviderCidr", parameters.get("IdentityProviderCidr"), "LPCOA_IDP_EGRESS_CIDR"),
        # 环境的 VPC：主机和负载均衡在第一个公有子网，策略拦截器在两个私有子网
        ("parameters.VpcId", parameters.get("VpcId"), "SCL_VPC_ID"),
        ("parameters.PrivateSubnetIds", parameters.get("PrivateSubnetIds"), "SCL_VPC_PRIVATE_SUBNET_IDS"),
        ("parameters.S3PrefixListId", parameters.get("S3PrefixListId"), "LPCOA_S3_PREFIX_LIST_ID"),
        ("parameters.IdentityDirectoryFunctionName", parameters.get("IdentityDirectoryFunctionName"), "LPCOA_IDP_DIRECTORY_FUNCTION"),
        # 控制台的数据页面经主机 nginx 同源转发到 COA 入口；转到别处（或没填）数据页面就不能用
        ("parameters.CoaEntryOrigin", parameters.get("CoaEntryOrigin"), "LPCOA_ENTRY_ORIGIN"),
    )
    problems = [f"配置的 {key} 不等于变量 {name}" for key, actual, name in pairs if name in v and actual != v[name]]
    # 控制台读模型网关密钥的参数：可以不给。给了，配置里是同一个名字；没给，配置里没有这一项。
    if parameters.get("ModelKeyParameter", "") != v.get(guard.MODEL_KEY_PARAMETER, ""):
        problems.append(f"配置的 parameters.ModelKeyParameter 不等于变量 {guard.MODEL_KEY_PARAMETER}")
    if "SCL_VPC_PUBLIC_SUBNET_IDS" in v and parameters.get("PublicSubnetId") != v["SCL_VPC_PUBLIC_SUBNET_IDS"].split(",")[0]:
        problems.append("配置的 parameters.PublicSubnetId 不是变量 SCL_VPC_PUBLIC_SUBNET_IDS 里的第一个子网")
    # 统一登录的四个名字是 COA identity 栈建出来的东西，由 COA 的前缀和环境名决定；指到别的环境
    # （尤其是冻结的那一套）上，主机会去读别人的证书和登录凭据。第四个是身份源的只读函数（只答
    # get-user；不是管理函数 …-idp-init，主机不该有改账号的能力）：少了它，在身份源停用一个人之后，
    # 他的 Launchpad 账号和 /v1 访问凭证照样能用。
    if "SCL_PREFIX" in v and "LPCOA_COA_ENV" in v:
        prefix, env = v["SCL_PREFIX"], v["LPCOA_COA_ENV"]
        for key, wanted in (
            ("ConsoleTlsSecretName", f"{prefix}-{env}-entry/launchpad-tls"),
            ("UnifiedSignInSecretName", f"{prefix}-{env}-idp/login/launchpad-web"),
            ("EntryCaCertificateParameter", f"/{prefix}/{env}/entry/ca-certificate"),
            ("IdentityDirectoryFunctionName", f"{prefix}-{env}-idp-directory"),
        ):
            if parameters.get(key) != wanted:
                problems.append(f"配置的 parameters.{key} 不是这个环境的 {wanted}")
    if config.get("console_entry") != "public_nlb":
        problems.append("配置的 console_entry 不是 public_nlb")
    # 主机自己的地址是地址栈给的，COA 第一次阶段一就被告知了它（SCL_LAUNCHPAD_HOST_ADDRESS）：入口给这个地址一半的
    # 连接数，控制台替用户带的令牌也只认从它来的。配置里的 host_address 必须就是那个地址和它的分配 ID，主机用了别的地址
    # 数据页面全部 401。只有主机栈自己持有地址的环境两边都没有：变量里没有分配 ID，
    # 配置里没有 host_address；deploy_cn.py 不按这样的配置新建主机栈。
    host_address = config.get("host_address")
    if host_address is not None or "LPCOA_HOST_EIP_ALLOCATION_ID" in v:
        given = host_address if isinstance(host_address, dict) else {}
        for key, name in (("allocation_id", "LPCOA_HOST_EIP_ALLOCATION_ID"), ("ip_address", "SCL_LAUNCHPAD_HOST_ADDRESS")):
            if given.get(key) != v.get(name):
                problems.append(f"配置的 host_address.{key} 不等于变量 {name}")
    # 控制台的端口在两处各设一次：地址栈给出的来源（身份源按它登记回调地址、签证书）和这里 NLB 实际监听的端口。
    # 不一致时登录会因回调地址不符失败，部署本身看不出来。deploy_cn.py 不给这个键时用 8443。
    origin = guard.ORIGIN.fullmatch(v.get("SCL_LAUNCHPAD_ORIGIN", ""))
    if origin is not None and str(parameters.get("ConsolePort", "8443")) != origin["port"]:
        problems.append(
            f"配置的 parameters.ConsolePort（{parameters.get('ConsolePort', '没给，按 8443')}）不是 SCL_LAUNCHPAD_ORIGIN 里的端口 {origin['port']}"
        )
    # 主机的代码从构建主机栈的制品桶取：桶名由环境名、账号、区域决定，账号不在变量里，按写法核对。
    if {"LPCOA_INTEGRATION_PREFIX", "LPCOA_REGION"} <= set(v):
        bucket = re.escape(guard.Names(v).artifact_bucket("ACCOUNT")).replace("ACCOUNT", r"\d{12}")
        if not re.fullmatch(bucket, str(parameters.get("CodeBucket", ""))):
            problems.append(
                f"配置的 parameters.CodeBucket（{parameters.get('CodeBucket', '没给')}）不是这套环境的制品桶 "
                f"{guard.Names(v).artifact_bucket('<账号>')}"
            )
    # 这几个键已经不是 deploy_cn.py 的参数（搜索域是环境自己的；主机的代码是制品桶里的代码包；
    # 没有本地账号，也就没有密码规则），有对照测试。
    for gone in ("MemoryDomainMode", "GitBranch", "GitRepoUrl", "GitRef", "GitDeployKeyParameter", "AuthPasswordPolicy", "AuthPasswordMinLength"):
        if gone in parameters:
            problems.append(f"配置里还有 parameters.{gone}：deploy_cn.py 已经不接受这个键")
    flat = _flatten(config, "配置")
    # 这一项和变量里的同一个名字一样不查冻结的名字（guard.SHARED_OBJECT_VARIABLES）：它是操作者自己的参数，
    # 可以是另一套环境在用的那一个；它与变量是否一致上面查过了。
    flat.pop("配置.parameters.ModelKeyParameter", None)
    return guard.frozen_hits(flat) + problems


def _command_validate(args: argparse.Namespace, out: _Output) -> int:
    values, _ = _load(args, out, step=args.step, phase=args.phase)
    problems: list[str] = []
    if args.launchpad_config is not None:
        try:
            config = json.loads(args.launchpad_config.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise guard.Refused([f"读不了 Launchpad 的配置文件：{type(error).__name__}"]) from error
        problems = launchpad_config_problems(config, values)
    if problems:
        raise guard.Refused(problems)
    filled = sorted(envfile.filled(values))
    out.result(
        {
            "tool": TOOL, "command": "validate", "ok": True, "step": args.step,
            "variables_filled": filled,
            "variables_not_filled": [v.name for v in envfile.VARIABLES if v.name not in filled and not v.optional],
            "notes": guard.shared_object_notes(values),
            "operator_frozen_list": guard.FROZEN.operator_file,
        }
    )  # fmt: skip
    out.say(f"变量文件通过：{len(filled)} 个变量已填，没有冻结的名字，互相一致。没有访问 AWS。")
    out.say(guard.frozen_sources() + "。")
    for note in guard.shared_object_notes(values):
        out.say(f"提示：{note}")
    return EXIT_OK


def _reader(args: argparse.Namespace, names: guard.Names, out: _Output, clients_for: ClientsFor) -> Reader:
    """演练模式的 ``Reader`` 没有客户端。执行模式先核对凭证属于变量文件里的账号。"""
    if not args.execute:
        return Reader(region=names.region, clients=None, redactor=out.redactor)
    if not args.profile and not args.ambient_credentials:
        raise guard.Refused(["--execute 要明说用哪份凭证：--profile <配置名> 或 --ambient-credentials"])
    reader = Reader(region=names.region, clients=clients_for(profile=args.profile, region=names.region), redactor=out.redactor)
    account = str(reader.call("sts", "GetCallerIdentity").get("Account", ""))
    out.redactor.add(account)
    expected = names.account_ids()
    if expected and account not in expected:
        raise guard.Refused(["凭证所属的账号不是变量文件里那些 ARN 的账号；除核对身份之外没有读任何东西"])
    return reader


def _command_check(args: argparse.Namespace, out: _Output, clients_for: ClientsFor) -> int:
    step = steps.BY_ID[args.step]
    phase = args.command
    if args.output is not None and (problem := snapshot.refuse_inside_repository(args.output)):
        raise guard.Refused([problem])
    _, names = _load(args, out, step=step.id, phase=phase)
    function = step.pre if phase == "pre" else step.post
    reader = _reader(args, names, out, clients_for)
    run = steps.Run(reader=reader, names=names)
    if function is not None:
        function(run)
    failed = [check["id"] for check in run.checks if not check["ok"]]
    result: dict[str, Any] = {
        "tool": TOOL, "command": phase, "step": step.id, "title": step.title,
        "mode": "execute" if args.execute else "plan",
        "ok": (not failed) if args.execute else None,
        "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "calls": reader.calls, "follow_up_calls": reader.notes,
        "checks": run.checks, "skipped": run.skipped, "unconfirmed": run.unconfirmed,
        "manual": list(step.manual_pre if phase == "pre" else step.manual_post)
        + (guard.shared_object_notes(names.values) if (step.id, phase) in SHARED_OBJECT_REMINDERS else []),
        "delegated": step.delegated, "data": run.data,
    }  # fmt: skip
    out.result(result, save_to=args.output)
    if not args.execute:
        out.say(f"演练：步骤 {step.id}（{phase}）会发出 {len(reader.calls)} 次只读调用，没有访问 AWS。加 --execute 才真正调用。")
        return EXIT_OK
    if function is None:
        out.say(f"步骤 {step.id}（{phase}）没有脚本能做的检查：{step.delegated or '见 manual'}")
    out.say(f"步骤 {step.id}（{phase}）：{len(run.checks) - len(failed)}/{len(run.checks)} 项通过" + (f"；没过的：{', '.join(failed)}" if failed else ""))
    for entry in run.unconfirmed:
        # 读不到不是通过：单独说出来，免得被“N/N 项通过”盖过去
        out.say(f"没能确认的：{entry['id']}——{entry['reason']}")
    return EXIT_FAILED if failed else EXIT_OK


def _command_snapshot(args: argparse.Namespace, out: _Output, clients_for: ClientsFor) -> int:
    if problem := snapshot.refuse_inside_repository(args.output):
        raise guard.Refused([problem])
    if args.output.exists():
        raise guard.Refused([f"{args.output} 已存在：快照不覆盖，换一个文件名"])
    _, names = _load(args, out, step=None, phase="post")
    missing = [name for name in ("LPCOA_REGION", "LPCOA_INTEGRATION_PREFIX", "SCL_PREFIX", "LPCOA_COA_ENV", "LPCOA_LAUNCHPAD_ENV") if not names.get(name)]
    if missing:
        raise guard.Refused([f"快照要靠这些变量区分这套环境的和账户里原有的，它们还没填：{', '.join(missing)}"])
    reader = _reader(args, names, out, clients_for)
    taken = snapshot.take(reader, names)
    if not args.execute:
        out.result({"tool": TOOL, "command": "snapshot", "mode": "plan", "ok": None, "calls": reader.calls, "follow_up_calls": reader.notes})
        out.say(f"演练：快照会发出 {len(reader.calls)} 次只读调用（另有按网关逐个的），没有访问 AWS，没有写文件。")
        return EXIT_OK
    out.result(taken, save_to=args.output)
    counts = {section: len(rows) for section, rows in taken["sections"].items()}
    out.say(f"快照已写入 {args.output}：{counts}" + (f"；读取失败的节：{sorted(taken['errors'])}" if taken["errors"] else ""))
    return EXIT_FAILED if taken["errors"] else EXIT_OK


def _command_compare(args: argparse.Namespace, out: _Output) -> int:
    try:
        before, after = snapshot.load(args.before), snapshot.load(args.after)
    except (OSError, ValueError) as error:
        raise guard.Refused([f"读不了快照文件：{type(error).__name__}"]) from error
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise guard.Refused(["快照文件不是 JSON 对象"])
    result = snapshot.compare(before, after)
    if "refused" in result:
        raise guard.Refused(result["refused"])
    out.result({"tool": TOOL, "command": "compare", **result})
    if result["ok"]:
        out.say("原有的逐项相同；多出来的每一项都属于这套环境。")
        return EXIT_OK
    out.say(
        "有差异或快照不完整："
        f"原有的变了 {sum(map(len, result['existing_changed'].values()))} 项，"
        f"少了 {sum(map(len, result['existing_removed'].values()))} 项，"
        f"多出来说不清归属的 {sum(map(len, result['added_not_attributable_to_new_environment'].values()))} 项。先弄清原因再做下一步。"
    )
    return EXIT_FAILED


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    clients_for: ClientsFor = boto3_clients,
) -> int:
    args = build_parser().parse_args(argv)
    out = _Output(stdout or sys.stdout, stderr or sys.stderr, Redactor())
    try:
        if args.command == "steps":
            out.result({"tool": TOOL, "steps": [{"id": s.id, "title": s.title, "pre": s.pre is not None, "post": s.post is not None, "delegated": s.delegated} for s in steps.STEPS]})
            return EXIT_OK
        if args.command == "variables":
            out.result({"tool": TOOL, "variables": [{"name": v.name, "produced_by": v.produced_by, "used_by": list(v.used_by), "optional": v.optional, "summary": v.summary} for v in envfile.VARIABLES]})
            return EXIT_OK
        if args.command == "template":
            out.stdout.write(envfile.render_template({step.id: step.title for step in steps.STEPS}))
            return EXIT_OK
        if args.command == "validate":
            return _command_validate(args, out)
        if args.command == "compare":
            return _command_compare(args, out)
        if args.command == "snapshot":
            return _command_snapshot(args, out, clients_for)
        return _command_check(args, out, clients_for)
    except guard.Refused as refusal:
        return _refuse(out, args.command, refusal.problems)
    except AwsError as error:
        out.result({"tool": TOOL, "command": args.command, "ok": False, "error": str(error)})
        out.say(f"只读调用出错：{error}")
        return EXIT_ERROR
