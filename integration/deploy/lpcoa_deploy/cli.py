"""命令行：``lpcoa-deploy init``、``up``、``down``、``inputs …``、``upgrade``、``status``、``host-env``。"""

from __future__ import annotations

import argparse
import fcntl
import os
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, TextIO

from lpcoa_preflight import envfile, guard
from lpcoa_preflight.aws import boto3_clients

from . import EXIT_ERROR, EXIT_FAILED, EXIT_OK, EXIT_REFUSED, TOOL, conditions, down, engine, hostenv, remote, store, up, upgrade, upinput
from . import state as state_module
from .hostenv import InputError

REPO = Path(__file__).resolve().parents[3]
ClientsFor = Callable[..., Callable[[str], Any]]
#: ``up --confirm`` 认的、本工具自己的条目（帮助文字里写的就是它们；``build_parser`` 里 ``up`` 这个名字另有所指）。
UP_CONFIRMABLE = "、".join(up.CONFIRMABLE)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=TOOL,
        description="一条命令从零部署、一条命令升级，和存在参数库里的部署输入。下层工具（预检、deploy.sh、buildhost.py、deploy_cn.py、host-update.sh）不变，本工具只按顺序调用它们。",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="不连云：生成从零部署的输入文件（十来项，带注释），并说明两样密钥该存成什么")
    init.add_argument("--coa-prefix", required=True, help="COA 资源前缀，例如 coa3")
    init.add_argument("--env", required=True, help="环境名，例如 v3。不超过 3 个字符时它也是控制台的环境名")
    init.add_argument("--launchpad-env", help="控制台的环境名（1 到 3 个小写字母或数字）：只在环境名超过 3 个字符时给，写进输入文件的 LPCOA_LAUNCHPAD_ENV")
    init.add_argument("--work", type=Path, required=True, help="工作目录（仓库之外）；输入文件写成 <工作目录>/up.env")
    init.add_argument("--overwrite", action="store_true")

    new = commands.add_parser("up", help="从零部署一套环境（在发布标签的检出里跑）；失败了处理完原因再跑同一条")
    _location(new)
    new.add_argument("--tag", required=True, help="发布标签，v 加 X.Y.Z")
    new.add_argument("--work", type=Path, required=True, help="工作目录（仓库之外）：状态文件、每一步的输出、Launchpad 的配置和状态文件")
    new.add_argument("--input", type=Path, help="输入文件；不给就是 <工作目录>/up.env")
    new.add_argument("--plan", action="store_true", help="只列出要做什么、建哪些栈、多久、哪些步骤花钱、哪里要人；不连云，不改任何东西")
    new.add_argument(
        "--confirm", action="append", default=[], metavar="条目",
        help=f"确认一条停下来问过的事已经做过（可以给多次）。只在换标签续跑时有：{UP_CONFIRMABLE}，和新版本清单里的 <版本>:<id>",
    )
    new.add_argument("--retry-lost", action="append", default=[], metavar="步骤", help="重做一个作业没留下退出码的步骤（先到主机上看清）")
    new.add_argument("--keep-buildhost", action="store_true", help="做完不关构建主机")
    new.add_argument("--break-lock", metavar="编号", help="接手另一次运行留下的环境锁（先确认那一次已经不在跑）")
    new.add_argument("--continue-from", metavar="旧标签", help="用更新的标签（--tag）接着做这个工作目录里旧标签没做完的部署：留着的步骤照旧核对，其余的在新标签下重做")
    new.add_argument("--launchpad-host-rebuild", action="store_true", help="控制台的主机栈建失败、由人删掉之后：在留下的数据卷上重新建主机（deploy_cn.py 的 host_rebuild）")
    new.add_argument("--override", metavar="步骤", help="放行上一次运行没过的一条只读核对（预检、差异、健康检查、快照比对）；要同时给 --reason")
    new.add_argument("--reason", help="为什么可以放行：连同当时的差异、是谁、什么时候，记进状态文件和部署记录")

    gone = commands.add_parser("down", help="拆掉一套环境的方案（只有 --plan：顺序、要人解除的保护、会丢的数据；不实现删除）")
    _location(gone)
    gone.add_argument("--input", type=Path, help="当初的输入文件（栈名、参数名改过默认值时要它）")
    gone.add_argument("--plan", action="store_true", help="只打印方案；不连云")

    inputs = commands.add_parser("inputs", help="参数库里的部署输入：导入、比对、导出、改一项")
    actions = inputs.add_subparsers(dest="action", required=True)
    for name, text in (
        ("import", "把一份变量文件导进参数库（默认只比对；加 --execute 才写）"),
        ("diff", "只读：参数库里的与一份变量文件逐项比；不一样时退出码 1"),
    ):
        sub = actions.add_parser(name, help=text)
        _location(sub)
        sub.add_argument("--env-file", type=Path, required=True)
        sub.add_argument("--values", action="store_true", help="把不一样的值也打出来（里面有地址和带账号的 ARN）")
        if name == "import":
            sub.add_argument("--execute", action="store_true")
    export = actions.add_parser("export", help="只读：把参数库里的部署输入导出成一份变量文件（导出物，参数库为准）")
    _location(export)
    export.add_argument("--output", type=Path, required=True, help="仓库之外的路径")
    export.add_argument("--overwrite", action="store_true")
    show = actions.add_parser("show", help="只读：列出参数库里有哪些部署输入")
    _location(show)
    show.add_argument("--values", action="store_true")
    change = actions.add_parser("set", help="改一项或几项部署输入：名字=值（默认只演练；加 --execute 才写）")
    _location(change)
    change.add_argument("assignments", nargs="+", metavar="名字=值")
    change.add_argument("--execute", action="store_true")
    remove = actions.add_parser("remove", help="去掉一项或几项部署输入（默认只演练；加 --execute 才删）")
    _location(remove)
    remove.add_argument("names", nargs="+", metavar="名字")
    remove.add_argument("--execute", action="store_true")

    up = commands.add_parser("upgrade", help="把这个环境升级到一个发布标签（在该标签的检出里跑）")
    _location(up)
    up.add_argument("--tag", required=True, help="发布标签，v 加 X.Y.Z")
    up.add_argument("--work", type=Path, required=True, help="工作目录（仓库之外）：状态文件、每一步的输出、快照")
    up.add_argument("--plan", action="store_true", help="只列出要做什么；不连云，不改任何东西")
    up.add_argument("--confirm", action="append", default=[], metavar="版本:id", help="确认一条一次性步骤已经做过（可以给多次）")
    up.add_argument("--retry-lost", action="append", default=[], metavar="步骤", help="重做一个作业没留下退出码的步骤（先到主机上看清）")
    up.add_argument("--supersede", metavar="标签", help="越过参数库里记着的一次没做完的升级")
    up.add_argument("--redo", action="store_true", help="参数库里记着已经是这个标签，仍然再部署一遍")
    up.add_argument("--keep-buildhost", action="store_true", help="做完不关构建主机")
    up.add_argument("--break-lock", metavar="编号", help="接手另一次运行留下的环境锁（先确认那一次已经不在跑）")
    up.add_argument("--override", metavar="步骤", help="放行上一次运行没过的一条只读核对（预检、控制台的健康检查、快照比对）；要同时给 --reason")
    up.add_argument(
        "--done-by-hand", action="append", default=[], metavar="步骤",
        help="一个会改东西的步骤工具做不了、已经由人照它的命令手工做完：这次不再执行它，记下是谁和为什么，它后面的核对照常做（可以给多次）；要同时给 --reason",
    )
    up.add_argument("--reason", help="为什么可以放行：连同当时的差异、是谁、什么时候，记进状态文件和部署记录")

    status = commands.add_parser("status", help="不连云：一次部署或升级做到哪了（读状态文件）")
    status.add_argument("--work", type=Path, required=True)
    status.add_argument("--tag", required=True)
    status.add_argument("--of", choices=("up", "upgrade"), help="工作目录里两种状态文件都有时，看哪一个")

    host = commands.add_parser("host-env", help="在构建主机上：从参数库读部署输入，写成变量文件")
    host.add_argument("--coa-prefix", required=True)
    host.add_argument("--env", required=True)
    host.add_argument("--region", required=True)
    host.add_argument("--output", type=Path, required=True)
    host.add_argument("--expect-sha256", help="导出物的 SHA-256 必须是这个值（操作者机器上那份的），不是就不写")
    return parser


def _location(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--coa-prefix", required=True, help="COA 资源前缀（SCL_PREFIX）。没有默认环境，必须显式给出")
    parser.add_argument("--env", required=True, help="COA 环境名（LPCOA_COA_ENV）")
    parser.add_argument("--region", default=store.DEFAULT_REGION)
    parser.add_argument("--profile", help="AWS 配置名；不给就用环境里已有的凭证")


class _Out:
    def __init__(self, stdout: TextIO, stderr: TextIO) -> None:
        self.stdout, self.stderr = stdout, stderr

    def say(self, text: str) -> None:
        self.stdout.write(text)
        self.stdout.flush()

    def refuse(self, problems: list[str]) -> int:
        self.stderr.write(f"{TOOL}：拒绝运行\n")
        for problem in problems:
            self.stderr.write(f"  - {problem}\n")
        return EXIT_REFUSED


# ---- inputs ---------------------------------------------------------------------------


def _print_difference(out: _Out, difference: store.Difference, stored: dict[str, str], given: dict[str, str], values: bool) -> None:
    out.say(f"相同 {len(difference.same)} 项\n")
    for title, names in (
        ("不一样", difference.changed),
        ("只在变量文件里", difference.only_in_file),
        ("只在参数库里", difference.only_in_store),
    ):
        if not names:
            continue
        out.say(f"{title} {len(names)} 项：{'、'.join(names)}\n")
        if values:
            for name in names:
                out.say(f"  {name}\n    参数库：{stored.get(name, '（没有）')}\n    文件：  {given.get(name, '（没有）')}\n")


def _lock_work(work: Path) -> int:
    """工作目录的文件锁：同一个工作目录同一时间只有一条 up 或 upgrade。进程结束（包括被杀）时自己放掉。"""
    descriptor = os.open(str(work / ".lpcoa-deploy.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        os.close(descriptor)
        raise guard.Refused([f"另一条 {TOOL} 命令正在用工作目录 {work}（拿不到 {work / '.lpcoa-deploy.lock'} 的锁）。等它结束"]) from error
    return descriptor


def _run_locked(run: engine.Run, steps: list[engine.Step], out: _Out) -> int:
    """拿工作目录的锁，执行步骤表；结束时（不论怎么结束）放掉环境锁和工作目录的锁。"""
    descriptor = _lock_work(run.work)
    try:
        return engine.execute(run, steps)
    finally:
        unlock = run.extras.pop("unlock", None)
        try:
            if unlock is not None:
                unlock()
        except Exception as error:  # noqa: BLE001 - 放锁失败不盖掉这次运行本身的结果
            out.say(f"环境锁没有放掉（{error}）。下次用同一个工作目录重跑会接着用它\n")
        os.close(descriptor)


def _command_inputs(args: argparse.Namespace, out: _Out, clients_for: ClientsFor, repo: Path) -> int:
    location = store.require_location(args.coa_prefix, args.env, args.region)
    client = clients_for(profile=args.profile, region=location.region)("ssm")
    parameters = store.Boto3Parameters(client, location.inputs)

    if args.action in ("import", "diff"):
        loaded = envfile.load(args.env_file)
        unknown = envfile.unknown_names(loaded)
        if unknown:
            return out.refuse(["变量文件里有清单之外的名字：" + "、".join(unknown)])
        given = envfile.filled(loaded)
        stored = store.read(parameters, location)
        difference = store.compare(stored, given)
        out.say(f"参数库 {location.inputs} 对 {args.env_file.name}：\n")
        _print_difference(out, difference, stored, given, args.values)
        if args.action == "diff":
            return EXIT_OK if difference.identical else EXIT_FAILED
        store.require_valid(given, location, for_this_checkout=False)
        changes = {name: given[name] for name in (*difference.changed, *difference.only_in_file)}
        if not args.execute:
            out.say(f"演练：会写 {len(changes)} 项，什么都没改。加 --execute 才写\n")
            return EXIT_OK
        after = store.compare(store.write(parameters, location, changes), given)
        if after.changed or after.only_in_file:
            out.say("导入之后再比对，还有不一样的：\n")
            _print_difference(out, after, {}, {}, False)
            return EXIT_FAILED
        out.say(f"写了 {len(changes)} 项；读回比对：变量文件里的 {len(given)} 项都与参数库相同\n")
        if after.only_in_store:
            out.say(f"参数库里另有 {len(after.only_in_store)} 项变量文件里没有，没有动：{'、'.join(after.only_in_store)}\n")
        return EXIT_OK

    if args.action == "remove":
        # 先不整份读：清单里已经没有的名字正是要用这条命令去掉的，整份读会被它们挡住。
        rows = parameters.fetch()
        present = {str(row.get("Name", ""))[len(location.inputs) + 1 :] for row in rows}
        absent = sorted(set(args.names) - present)
        if absent:
            return out.refuse(["参数库里没有：" + "、".join(absent)])
        kept = [row for row in rows if str(row.get("Name", ""))[len(location.inputs) + 1 :] not in args.names]
        # 留下的里面另有清单之外的名字时不挡这一次：它们也只能用这条命令去掉，一个挡一个就谁都去不掉。
        # 留下的其余各项照常要自洽；末尾说明还剩哪几个、去掉之前整份读不出来。
        retired = sorted(present - set(args.names) - set(envfile.BY_NAME))
        remaining = hostenv.from_parameters(
            [row for row in kept if str(row.get("Name", ""))[len(location.inputs) + 1 :] not in retired], location.inputs
        )
        if remaining:
            store.require_valid(remaining, location, for_this_checkout=False)
        still = (
            f"参数库里还有清单之外的名字：{'、'.join(retired)}。去掉它们之前整份部署输入读不出来（一条命令可以给几个名字）\n"
            if retired
            else ""
        )
        if not args.execute:
            out.say(f"演练：会去掉 {'、'.join(sorted(args.names))}。加 --execute 才删\n" + still)
            return EXIT_OK
        for name in sorted(args.names):
            parameters.delete(name)
        out.say(f"去掉了 {'、'.join(sorted(args.names))}\n" + still)
        return EXIT_OK

    stored = store.read(parameters, location)
    if args.action == "show":
        out.say(f"{location.inputs}：{len(stored)} 项\n")
        for variable in envfile.VARIABLES:
            if variable.name in stored:
                out.say(f"  {variable.name}" + (f"={stored[variable.name]}" if args.values else "") + "\n")
        return EXIT_OK
    if args.action == "export":
        _outside(repo, args.output, "导出物")
        text = hostenv.render(stored, location.inputs)
        hostenv.write_private(args.output, text, overwrite=args.overwrite)
        out.say(f"{args.output}：{len(stored)} 项，sha256 {hostenv.digest(text)}\n")
        return EXIT_OK
    if args.action == "set":
        changes: dict[str, str] = {}
        for assignment in args.assignments:
            name, separator, value = assignment.partition("=")
            if not separator:
                return out.refuse([f"{assignment} 不是“名字=值”"])
            changes[name] = value
        store.require_valid({**stored, **changes}, location, for_this_checkout=False)
        real = {name: value for name, value in changes.items() if stored.get(name) != value}
        if not args.execute:
            out.say(f"演练：会改 {'、'.join(sorted(real)) or '0 项'}。加 --execute 才写\n")
            return EXIT_OK
        store.write(parameters, location, real)
        out.say(f"改了 {'、'.join(sorted(real)) or '0 项'}；已读回\n")
        return EXIT_OK
    raise AssertionError(args.action)


def _outside(repo: Path, path: Path, what: str) -> None:
    resolved = path.resolve()
    if resolved == repo.resolve() or repo.resolve() in resolved.parents:
        raise guard.Refused([f"{what}要放在仓库之外（里面有地址和带账号的 ARN）：{path}"])


# ---- host-env -------------------------------------------------------------------------


def _command_host_env(args: argparse.Namespace, out: _Out) -> int:
    path = hostenv.inputs_path(args.coa_prefix, args.env)
    values = hostenv.from_parameters(store.AwsCliParameters(path, args.region).fetch(), path)
    if not values:
        raise InputError(f"参数库的 {path} 下没有部署输入")
    text = hostenv.render(values, path)
    digest = hostenv.digest(text)
    if args.expect_sha256 and digest != args.expect_sha256:
        raise InputError(
            f"从参数库读到的部署输入（sha256 {digest}）与操作者机器上的那份（{args.expect_sha256}）不一样：没有写 {args.output}"
        )
    hostenv.write_private(args.output, text, overwrite=True)
    out.say(f"{args.output}：{len(values)} 项，sha256 {digest}\n")
    return EXIT_OK


# ---- init、up、down ---------------------------------------------------------------------


def _up_state_path(work: Path, tag: str) -> Path:
    return work / f"up-{tag}.json"


def _require_names(settings: upinput.Settings, location: store.Location, repo: Path, *, tag: str | None = None, commit: str | None = None) -> None:
    """不连云：输入里给的和由名字推出的整组变量，过冻结名单、写法、互相一致、说的是不是命令行上这个环境。

    ``init`` 和 ``up`` 走的是这同一条：``init`` 放过的前缀和环境名，``up`` 不会因为名字再拒绝。
    """
    store.require_valid(upinput.seed(settings, repo=repo, tag=tag, commit=commit, account=None), location)


def _command_init(args: argparse.Namespace, out: _Out, repo: Path) -> int:
    location = store.require_location(args.coa_prefix, args.env, upinput.DEFAULT_REGION)
    given = {"SCL_PREFIX": location.coa_prefix, "LPCOA_COA_ENV": location.env}
    if args.launchpad_env is not None:
        given["LPCOA_LAUNCHPAD_ENV"] = args.launchpad_env
    try:
        _require_names(upinput.Settings(given=given, up={}), location, repo)
    except guard.Refused as refusal:
        problems = list(refusal.problems)
        if args.launchpad_env is None and any("LPCOA_LAUNCHPAD_ENV" in problem for problem in problems):
            problems.append(
                f"没有另给时，控制台的环境名（LPCOA_LAUNCHPAD_ENV）就是 --env 给的 {location.env}。"
                "换一个不超过 3 个字符、不是保留名的环境名；或者留着它，加 --launchpad-env 另给控制台一个 1 到 3 个字符的名字"
            )
        raise guard.Refused(problems) from refusal
    console = args.launchpad_env or location.env
    target = args.work / "up.env"
    _outside(repo, target, "输入文件")
    args.work.mkdir(parents=True, exist_ok=True)
    args.work.chmod(0o700)
    hostenv.write_private(target, upinput.render_template(location.coa_prefix, location.env, args.launchpad_env), overwrite=args.overwrite)
    out.say(
        f"{target}：写好了（600）。三件事：\n"
        f"  1. 用编辑器打开它，把 <…> 的几项填上（模型网关的地址和模型名、你的出口地址）。\n"
        f"  2. 存好两样密钥（命令见 docs/deployment-guide/install.md 第 5 步；本工具不经手它们的值）：\n"
        f"       模型网关的密钥    Secrets Manager 的密钥对象，名字你定，填进 UP_LLM_API_KEY_SECRET\n"
        f"       内置管理员的密码  SSM 参数（SecureString）launchpad-console-password-{console}；随机生成，20 位以上\n"
        f"  3. 在发布标签的检出里：\n"
        f"       {TOOL} up --coa-prefix {location.coa_prefix} --env {location.env} --tag v$(cat VERSION) --work {args.work} --profile <配置名> --plan\n"
        f"     看过之后去掉 --plan。\n"
    )
    return EXIT_OK


def _command_up(args: argparse.Namespace, out: _Out, clients_for: ClientsFor, repo: Path, overrides: dict[str, Any]) -> int:
    location = store.require_location(args.coa_prefix, args.env, args.region)
    if args.reason and not args.override:
        return out.refuse(["--reason 是 --override 的理由，要和它一起给"])
    _outside(repo, args.work, "工作目录")
    input_path = args.input or args.work / "up.env"
    _outside(repo, input_path, "输入文件")
    settings = upinput.load(input_path)
    commit, _version = upgrade.resolve_release(repo, args.tag)
    # 不连云先过一遍：冻结名单、写法、互相一致、说的是不是命令行上这个环境。
    _require_names(settings, location, repo, tag=args.tag, commit=commit)
    options = upgrade.Options(
        location=location, profile=args.profile, confirm=tuple(args.confirm), keep_buildhost=args.keep_buildhost,
        settings=settings, input_path=input_path, break_lock=args.break_lock,
        override=(args.override, args.reason or "") if args.override else None, launchpad_host_rebuild=args.launchpad_host_rebuild,
    )  # fmt: skip
    options = replace(options, **{key: overrides[key] for key in ("build_host", "console_host", "channel_sleep", "settle_seconds", "watch_seconds", "look_seconds") if key in overrides})
    steps = up.build(options)
    identity = {"command": "up", "coa_prefix": location.coa_prefix, "env": location.env, "region": location.region, "tag": args.tag, "commit": commit}
    environment = engine.lower_environment(args.profile, location.region)
    environment["COA_WIRING_OUTPUT_DIR"] = str(args.work / "wiring")
    state_path = _up_state_path(args.work, args.tag)

    if args.plan:
        # 账号 ID 要连云才知道；这里用占位符把按名字推出来的两项也写出来。
        shown = upinput.seed(settings, repo=repo, tag=args.tag, commit=commit, account="<账号>")
        run = engine.Run(
            repo=repo, work=args.work, tag=args.tag, commit=commit, echo=out.say, environment=environment, planning=True, values=shown,
            state=state_module.State(state_path, {"schema": state_module.SCHEMA, "identity": identity, "steps": {}, "confirmations": {}}),
        )  # fmt: skip
        out.say(f"{TOOL} up --plan：从零部署 {location.coa_prefix}-{location.env}，{args.tag}（{commit[:12]}）。只列出，不执行：\n\n")
        out.say("\n".join(up.overview(run, options)) + "\n")
        engine.plan(run, steps)
        return EXIT_OK

    unknown = sorted(set(args.retry_lost) - {step.id for step in steps})
    if unknown:
        return out.refuse(["--retry-lost 给的不是步骤名：" + "、".join(unknown)])
    args.work.mkdir(parents=True, exist_ok=True, mode=0o700)
    state = _open_up_state(args, out, state_path, identity, repo)
    state.save()
    options.clients = clients_for(profile=args.profile, region=location.region)
    run = engine.Run(
        repo=repo, work=args.work, tag=args.tag, commit=commit, state=state, echo=out.say, environment=environment,
        sleep=overrides.get("sleep", time.sleep), poll_seconds=overrides.get("poll_seconds", 30.0),
        extras={"retry_lost": tuple(args.retry_lost)}, connect=up.connect(options),
    )  # fmt: skip
    out.say(f"{TOOL} up：从零部署 {location.coa_prefix}-{location.env}，{args.tag}（{commit[:12]}）；状态文件 {state.path}\n")
    out.say(guard.frozen_sources() + "\n")
    code = _run_locked(run, steps, out)
    if code == 0:
        return EXIT_OK
    if state.status("buildhost") == state_module.PASSED and state.status("buildhost-stop") != state_module.PASSED:
        out.say(upgrade.buildhost_left_running(location, args.profile, state.fact("account")))
    return EXIT_FAILED


def _open_up_state(args: argparse.Namespace, out: _Out, path: Path, identity: dict[str, str], repo: Path) -> state_module.State:
    """这个标签的状态文件：已有的，新建的，或者（``--continue-from``）从旧标签的那一份接过来的。"""
    if path.exists():
        state = state_module.State.open(path, identity)
        if state.data.get("superseded_by"):
            raise guard.Refused([f"{args.tag} 的这次部署已经用 {state.data['superseded_by']} 续跑过：接着用 {state.data['superseded_by']} 跑"])
        earlier = (state.fact("continued_from") or {}).get("tag")
        if args.continue_from and earlier not in (args.continue_from, up.continued_tag(args.work, args.continue_from)):
            raise guard.Refused([f"{path} 已经在了，它不是从 {args.continue_from} 续过来的" + (f"（是从 {earlier}）" if earlier else "")])
        if not up.taken_over(state):
            # 这次续跑还没有过它开始之前的核对：什么都没做，旧标签这期间也许又往前做了。按旧标签现在的状态文件重建。
            path.unlink()
            state = up.continuation(state_module.State.load(_up_state_path(args.work, earlier)), path, identity, repo)
            out.say("\n".join(up.continuation_summary(state)) + "\n")
        return state
    unfinished = []
    for other in sorted(args.work.glob("up-v*.json")):
        found = state_module.State.load(other)
        same = all(found.data.get("identity", {}).get(key) == identity[key] for key in ("coa_prefix", "env", "region"))
        if same and not found.data.get("superseded_by") and found.status("record") != state_module.PASSED and up.taken_over(found):
            unfinished.append(str(found.data["identity"].get("tag")))
    if args.continue_from:
        earlier_path = _up_state_path(args.work, args.continue_from)
        if not earlier_path.exists():
            raise guard.Refused([f"{earlier_path} 不存在：这个工作目录里没有 {args.continue_from} 的部署"])
        state = up.continuation(state_module.State.load(earlier_path), path, identity, repo)
        out.say("\n".join(up.continuation_summary(state)) + "\n")
        return state
    if unfinished:
        raise guard.Refused([
            f"这个工作目录里有 {'、'.join(unfinished)} 没做完的部署。要用 {args.tag} 接着做它（修了工具或产品、打了新标签），"
            f"加 --continue-from {unfinished[-1]}；要另起一套环境，换一个工作目录"
        ])
    return state_module.State.open(path, identity)


def _command_down(args: argparse.Namespace, out: _Out, repo: Path) -> int:
    location = store.require_location(args.coa_prefix, args.env, args.region)
    if not args.plan:
        return out.refuse([down.NOT_IMPLEMENTED])
    if args.input:
        settings = upinput.load(args.input)
    else:
        settings = upinput.Settings(given={"SCL_PREFIX": location.coa_prefix, "LPCOA_COA_ENV": location.env, "LPCOA_REGION": location.region}, up={})
    values = {**upinput.seed(settings, repo=repo, tag="", commit="", account=None)}
    for name, wanted in (("SCL_PREFIX", location.coa_prefix), ("LPCOA_COA_ENV", location.env)):
        if values.get(name) != wanted:
            return out.refuse([f"输入文件里的 {name} 是 {values.get(name)}，命令行给的是 {wanted}：不是同一个环境"])
    problems = guard.frozen_hits(values)
    if problems:
        return out.refuse(problems)
    out.say("\n".join(down.plan(values, location)) + "\n")
    return EXIT_OK


# ---- upgrade、status ------------------------------------------------------------------


def _state_path(work: Path, tag: str) -> Path:
    return work / f"upgrade-{tag}.json"


def _command_upgrade(
    args: argparse.Namespace, out: _Out, clients_for: ClientsFor, repo: Path, overrides: dict[str, Any]
) -> int:
    location = store.require_location(args.coa_prefix, args.env, args.region)
    if args.reason and not (args.override or args.done_by_hand):
        return out.refuse(["--reason 是 --override 或 --done-by-hand 的理由，要和它们一起给"])
    _outside(repo, args.work, "工作目录")
    commit, _version = upgrade.resolve_release(repo, args.tag)
    options = upgrade.Options(
        location=location, profile=args.profile, confirm=tuple(args.confirm), supersede=args.supersede,
        keep_buildhost=args.keep_buildhost, redo=args.redo, break_lock=args.break_lock,
        override=(args.override, args.reason or "") if args.override else None,
        by_hand=(tuple(args.done_by_hand), args.reason or "") if args.done_by_hand else None,
    )  # fmt: skip
    options = replace(options, **{key: overrides[key] for key in ("build_host", "console_host", "channel_sleep", "settle_seconds") if key in overrides})
    steps = upgrade.build(options)
    identity = {"coa_prefix": location.coa_prefix, "env": location.env, "region": location.region, "tag": args.tag, "commit": commit}
    environment = engine.lower_environment(args.profile, location.region)
    environment["COA_WIRING_OUTPUT_DIR"] = str(args.work / "wiring")  # 接线工具的结果也放进工作目录

    if args.plan:
        run = engine.Run(
            repo=repo, work=args.work, tag=args.tag, commit=commit, echo=out.say, environment=environment, planning=True,
            state=state_module.State(_state_path(args.work, args.tag), {"schema": state_module.SCHEMA, "identity": identity, "steps": {}, "confirmations": {}}),
        )  # fmt: skip
        out.say(f"{TOOL} upgrade --plan：{location.coa_prefix}-{location.env} 升到 {args.tag}（{commit[:12]}）。只列出，不执行：\n")
        engine.plan(run, steps)
        return EXIT_OK

    unknown = sorted(set(args.retry_lost) - {step.id for step in steps})
    if unknown:
        return out.refuse(["--retry-lost 给的不是步骤名：" + "、".join(unknown)])
    # 和 init、up 一样只有属主能进：里面的快照和日志带账户里的资源名和公网地址
    args.work.mkdir(parents=True, exist_ok=True)
    args.work.chmod(0o700)
    state = state_module.State.open(_state_path(args.work, args.tag), identity)
    state.save()
    options.clients = clients_for(profile=args.profile, region=location.region)
    run = engine.Run(
        repo=repo, work=args.work, tag=args.tag, commit=commit, state=state, echo=out.say, environment=environment,
        sleep=overrides.get("sleep", time.sleep), poll_seconds=overrides.get("poll_seconds", 30.0),
        extras={"retry_lost": tuple(args.retry_lost)},
    )  # fmt: skip
    out.say(f"{TOOL} upgrade：{location.coa_prefix}-{location.env} 升到 {args.tag}（{commit[:12]}）；状态文件 {state.path}\n")
    code = _run_locked(run, steps, out)
    if code == 0:
        out.say(f"\n升级完成：{args.tag}。每一步的输出在 {args.work / 'logs' / args.tag}\n")
        for line in upgrade.skipped_summary(state):
            out.say(line + "\n")
        overridden = state.data.get("overrides") or []
        if overridden:
            out.say("这次升级里人工放行过的只读核对（也记在参数库的部署记录里）：\n")
            for entry in overridden:
                out.say(f"  {entry.get('step')}：{entry.get('who')}，{entry.get('at')}——{entry.get('reason')}\n")
        by_hand = state.data.get("by_hand") or []
        if by_hand:
            out.say("这次升级里由人手工完成、命令没有执行的步骤（也记在参数库的部署记录里）：\n")
            for entry in by_hand:
                out.say(f"  {entry.get('step')}：{entry.get('who')}，{entry.get('at')}——{entry.get('reason')}\n")
        return EXIT_OK
    if engine.BUILD_HOST in run.channels and state.status("buildhost-start") == state_module.PASSED and state.status("buildhost-stop") != state_module.PASSED:
        out.say(upgrade.buildhost_left_running(location, args.profile, state.fact("account")))
    return EXIT_FAILED


def _command_status(args: argparse.Namespace, out: _Out) -> int:
    paths = {"up": _up_state_path(args.work, args.tag), "upgrade": _state_path(args.work, args.tag)}
    found = [kind for kind, path in paths.items() if path.exists() and args.of in (None, kind)]
    if len(found) != 1:
        if found:
            return out.refuse([f"{args.work} 里 {args.tag} 的部署和升级两份状态文件都有：加 --of up 或 --of upgrade"])
        out.say(f"{args.work} 里没有 {args.tag} 的部署或升级的状态文件\n")
        return EXIT_FAILED
    state = state_module.State.load(paths[found[0]])
    identity = state.data.get("identity", {})
    if found[0] == "up":
        specs = up.SPECS
        out.say(f"{identity.get('coa_prefix')}-{identity.get('env')} 从零部署 {identity.get('tag')}（{str(identity.get('commit'))[:12]}）\n")
    else:
        specs = upgrade.SPECS
        out.say(
            f"{identity.get('coa_prefix')}-{identity.get('env')} 升到 {identity.get('tag')}（{str(identity.get('commit'))[:12]}）；"
            f"升级前是 {state.fact('previous_tag') or '还没读到'}\n"
        )
    done = True
    for number, spec in enumerate(specs, start=1):
        record = state.data["steps"].get(spec.id, {})
        status = {
            state_module.PASSED: "通过", state_module.FAILED: "失败", state_module.RUNNING: "进行中", state_module.SKIPPED: "跳过（没有做，不算通过）",
        }.get(record.get("status"), "没做")  # fmt: skip
        if spec.always and status == "通过":
            status = "通过（每次都重做）"
        if record.get("overridden"):
            status = f"人工放行（{record['overridden'].get('who')}：{record['overridden'].get('reason')}）"
        if record.get("by_hand"):
            status = f"由人手工完成，命令没有执行（{record['by_hand'].get('who')}：{record['by_hand'].get('reason')}）"
        if record.get("status") != state_module.PASSED:
            done = False
        line = f"[{number}/{len(specs)}] {spec.id}：{status}"
        if record.get("attempts", 0) > 1 and not spec.always:
            line += f"（第 {record['attempts']} 次）"
        if record.get("finished_at"):
            line += f" {record['finished_at']}"
        if record.get("job"):
            line += f" 作业 {record['job']['name']}"
        out.say(line + "\n")
        if record.get("status") in (state_module.FAILED, state_module.SKIPPED) and record.get("message"):
            out.say(f"      {record['message'].splitlines()[0]}\n")
    if state.data.get("confirmations"):
        out.say("已确认的一次性步骤：" + "、".join(sorted(state.data["confirmations"])) + "\n")
    out.say("（没做的步骤里可能有按条件不做的：没有配置服务身份时的 pre-5c、post-5c；从零部署还没有给数据域时的接线那一段）\n" if not done else "全部通过\n")
    return EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    clients_for: ClientsFor = boto3_clients,
    repo: Path = REPO,
    **overrides: Any,
) -> int:
    args = build_parser().parse_args(argv)
    out = _Out(stdout or sys.stdout, stderr or sys.stderr)
    try:
        if args.command == "inputs":
            return _command_inputs(args, out, clients_for, repo)
        if args.command == "host-env":
            return _command_host_env(args, out)
        if args.command == "status":
            return _command_status(args, out)
        if args.command == "init":
            return _command_init(args, out, repo)
        if args.command == "up":
            return _command_up(args, out, clients_for, repo, overrides)
        if args.command == "down":
            return _command_down(args, out, repo)
        return _command_upgrade(args, out, clients_for, repo, overrides)
    except guard.Refused as refusal:
        return out.refuse(refusal.problems)
    except (envfile.EnvFileError, InputError, state_module.StateError, conditions.ConditionError) as error:
        return out.refuse([str(error)])
    except remote.RemoteError as error:
        out.stderr.write(f"{TOOL}：{error}\n")
        return EXIT_ERROR
    except Exception as error:  # noqa: BLE001 - botocore 的错误类型只在执行时才导入
        details = getattr(error, "response", None)
        if not isinstance(details, dict):
            raise
        failure = details.get("Error") or {}
        out.stderr.write(f"{TOOL}：调用出错：{failure.get('Code', '?')}: {failure.get('Message', '')}\n")
        return EXIT_ERROR
