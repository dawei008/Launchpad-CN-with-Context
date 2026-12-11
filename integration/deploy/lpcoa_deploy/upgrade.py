"""升级的步骤表：把一次升级里分在三台机器上的动作按固定顺序串起来。

顺序是定死的：先身份源和入口（COA 阶段一），
再其余的栈（阶段二），最后控制台主机。每个大步骤前后是现有预检的 ``pre`` / ``post``。四个关口
（``gate-*``）是各版本特有的一次性步骤插进来的地方（``conditions.py``）。

这里每一步要么调用一个已有的下层工具，要么在主机上起一个跑下层工具的作业；本文件不含任何部署逻辑。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from lpcoa_preflight import guard, snapshot
from lpcoa_preflight import steps as preflight_steps

from . import conditions, hostenv, remote, state as state_module, store
from .engine import BUILD_HOST, CONSOLE_HOST, LOCAL, STORE, Run, Step, StepFailed, StepSkipped, python_tool

PREFLIGHT = "integration/deploy/lpcoa-preflight"
DEPLOY_TOOL = "integration/deploy/lpcoa-deploy"
BUILDHOST_TOOL = "platform/buildhost/buildhost.py"
DATA_PROTECTION = "coa/scripts/cn_data_protection.py"
#: serve runtime 的资源策略：只放行各个栈记下来的调用方（入口、数据层函数、MCP 的各个 runtime）。
SERVE_POLICY = "coa/scripts/cn_serve_runtime_policy.py"
#: 专用 runtime 的资源策略和它的控制项（认哪一种形式的用户令牌也在控制项里）。
RUNTIME_POLICY = "coa/scripts/cn_service_runtime_policy.py"
HOST_UPDATE = "launchpad/scripts/host-update.sh"
#: 相对控制台主机上 Launchpad 的目录（``ConsoleHostLayout.checkout``），不是仓库根。
ATTACH_INTERCEPTOR = "scripts/attach-interceptor.sh"
WIRING = "integration/scripts/coa-wiring"
#: 开始关口这一步。它通过之前什么都没改，部署输入可以照它的条目改；它通过时的输入就是这次升级的输入。
START_GATE = "gate-start"
#: 过了开始关口还可以补进部署输入的几项：interceptor-smoke 缺了就记为“跳过”、并说“给齐之后再跑同一条命令”的输入里，
#: 两台主机上的部署和各项预检都不读的那些（测试账户、读哪个数据域、控制台的工作区）。只能补——过开始关口时没有给的，
#: 之后可以给；那时已经有值的，和别的输入一样不许再变。
LATE_INPUTS = ("LPCOA_SMOKE_USER_LOGIN", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER", "LPCOA_NAMESPACE_ID", "LPCOA_CONSOLE_WORKSPACE_ID")
#: ``--override`` 被拒绝时说的：升级里可以放行的是哪几类步骤。
UPGRADE_CHECK_KINDS = "各项预检、控制台的健康检查、快照比对"


@dataclass(frozen=True)
class BuildHostLayout:
    """构建主机上的路径（``platform/buildhost/README.md``）。测试里换成临时目录。"""

    host_env: str = "/etc/lpcoa/buildhost.env"
    fetch_bundle: str = "/opt/lpcoa/fetch-bundle.sh"
    source_root: str = "/opt/lpcoa/src"
    inputs_dir: str = "/root"
    python: str = "python3.12"  # 工具链装的那一个（host/toolchain.env）；系统自带的 python3 太旧
    job_root: str = remote.JOB_ROOT
    login: bool = True  # 与手工流程的 sudo -i 一样读 /etc/profile.d（工具链在那里进 PATH）

    def checkout(self, commit: str) -> str:
        return f"{self.source_root}/{commit}"

    def inputs(self, env: str) -> str:
        return f"{self.inputs_dir}/lpcoa-{env}.env"


@dataclass(frozen=True)
class ConsoleHostLayout:
    """控制台主机上的路径（``launchpad/docs/cn/interfaces/deploy.md`` 第 8.1 节）。"""

    checkout: str = "/home/ubuntu/launchpad"
    as_owner: str = "sudo -u ubuntu -H"
    script_dir: str = "/root"
    health_url: str = "http://127.0.0.1:8000/api/health"
    job_root: str = remote.JOB_ROOT
    login: bool = False  # 手工流程是 sudo 脚本，不是登录 shell


@dataclass
class Options:
    location: store.Location
    profile: str | None
    confirm: tuple[str, ...] = ()
    supersede: str | None = None
    redo: bool = False
    keep_buildhost: bool = False
    build_host: BuildHostLayout = BuildHostLayout()
    console_host: ConsoleHostLayout = ConsoleHostLayout()
    #: 服务名 → 客户端。只有真正执行时才调用。
    clients: Callable[[str], Any] | None = None
    channel_sleep: Callable[[float], None] | None = None
    # ---- 只有从零部署（up.py）用 ----
    #: 读进来的输入文件（``upinput.Settings``）和它的路径。
    settings: Any = None
    input_path: Any = None
    # ---- 两个命令都用 ----
    #: 放了资源策略之后、验证之前至少等这么久（cn_service_runtime_policy.py、cn_serve_runtime_policy.py：至少一分钟）。
    settle_seconds: float = 65.0
    #: 阶段二在构建主机上启动之后先看这么久：开头的一串检查没过，在部署 Launchpad 之前就知道。
    watch_seconds: float = 150.0
    #: 之后去部署 Launchpad 的那一步做着的时候，隔这么久看一眼阶段二的作业：它失败了当时就说。只有从零部署用。
    look_seconds: float = 120.0
    #: 确认之后接手另一次运行留下的环境锁（那一次的编号）。
    break_lock: str | None = None
    #: 在这套环境留下的数据卷上重新建控制台主机（``deploy_cn.py`` 的 ``host_rebuild``）。只有从零部署用，由人明说。
    launchpad_host_rebuild: bool = False
    #: 放行上一次运行没过的一条只读核对：（步骤，理由）。
    override: tuple[str, str] | None = None
    #: 由人手工做完、这次不再执行的步骤：（步骤们，理由）。只有升级用。
    by_hand: tuple[tuple[str, ...], str] | None = None


# ---- 小工具 ---------------------------------------------------------------------------


def _credentials(options: Options) -> list[str]:
    return ["--profile", options.profile] if options.profile else ["--ambient-credentials"]


def _preflight(run: Run, options: Options, *arguments: str, cloud: bool = True) -> list[str]:
    argv = [*python_tool(run, PREFLIGHT), *arguments]
    if cloud:
        argv += ["--env-file", str(run.env_file), "--execute", *_credentials(options)]
    return argv


def _buildhost(run: Run, options: Options, command: str, *extra: str) -> list[str]:
    location = options.location
    return [
        *python_tool(run, BUILDHOST_TOOL), command, "--stack-name", f"lpcoa-{location.env}-buildhost",
        "--region", location.region, "--account-id", run.fact("account"), *extra,
    ]  # fmt: skip


def buildhost_left_running(location: Any, profile: str | None, account: str | None) -> str:
    """命令停在半路、构建主机还开着时说的话：关掉它的整条命令，照抄就能跑（在检出的根目录里）。

    ``buildhost.py`` 没有 ``--profile``，凭证取自环境变量，所以配置名写在命令前面；三个参数都是必需的。
    """
    command = (
        f"python3 {BUILDHOST_TOOL} stop --stack-name lpcoa-{location.env}-buildhost "
        f"--region {location.region} --account-id {account or '<账户号>'}"
    )
    if profile:
        how = "这个脚本没有 --profile，凭证取自环境变量，所以配置名写在命令前面"
        command = f"AWS_PROFILE={profile} {command}"
    else:
        how = "这个脚本没有 --profile，凭证取自环境变量：用跑这条命令时的同一份凭证"
    return (
        "构建主机还开着，在计费（留着看日志、接着做）。接着做就重跑同一条命令，它接着用这台主机；"
        f"当天不再继续时在检出的根目录里关掉它（{how}）：\n"
        f"  {command}\n"
    )


def _client(options: Options, service: str) -> Any:
    if options.clients is None:
        raise StepFailed("没有可用的凭证：这一步要访问账号")
    return options.clients(service)


def _has_service_identity(run: Run) -> bool:
    return "SCL_MCP_SERVICE_IDENTITIES" in run.values


def _version(tag: str) -> str:
    return tag[1:] if tag.startswith("v") else tag


def _bash(*lines: str) -> str:
    return "\n".join(["set -euo pipefail", *lines]) + "\n"


def _sha256_file(path: Any) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---- 开头：标签、输入 --------------------------------------------------------------------


def resolve_release(repo: Any, tag: str) -> tuple[str, str]:
    """标签在这份检出里指向哪个提交，并且这份检出就是那个提交、是干净的、VERSION 对得上。

    返回（提交，版本号）。不对就 ``guard.Refused``。在碰任何别的东西之前调用。
    """

    def git(*arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True, text=True, check=False)  # noqa: S603

    if not guard._RELEASE_TAG.fullmatch(tag):  # noqa: SLF001 - 发布标签的写法只有这一处定义
        raise guard.Refused([f"{tag} 不是发布标签的写法：v 加 X.Y.Z"])
    found = git("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    if found.returncode != 0:
        raise guard.Refused([f"这份检出里没有标签 {tag}（先 git fetch --tags）"])
    commit = found.stdout.strip()
    problems: list[str] = []
    head = git("rev-parse", "HEAD").stdout.strip()
    if head != commit:
        problems.append(f"这份检出在 {head[:12]}，标签 {tag} 在 {commit[:12]}：升级命令要在发布标签的检出里跑")
    if git("status", "--porcelain").stdout.strip():
        problems.append("这份检出不干净（有改动或没有跟踪的文件）")
    try:
        version = (repo / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        version = ""
    if f"v{version}" != tag:
        problems.append(f"VERSION 是 {version or '读不到'}，标签是 {tag}")
    if problems:
        raise guard.Refused(problems)
    return commit, version


def _digest_without(values: dict[str, str], location: store.Location, names: Any) -> str:
    """这组输入去掉 ``names`` 这几项之后的摘要。"""
    return hostenv.digest(hostenv.render({name: value for name, value in values.items() if name not in names}, location.inputs))


def _do_tag(run: Run, options: Options) -> None:
    commit, _ = resolve_release(run.repo, run.tag)
    if commit != run.commit:
        raise StepFailed(f"标签 {run.tag} 现在指向 {commit}，状态文件记的是 {run.commit}：标签被移动过")
    run.echo(f"标签 {run.tag} = {commit}；检出干净\n")


def _do_inputs(run: Run, options: Options) -> None:
    location = options.location
    ssm = _client(options, "ssm")
    inputs = store.Boto3Parameters(ssm, location.inputs)
    records = store.record_parameters(ssm, location)
    # 开始关口没过之前，参数库里的输入还不是这一版要的样子（留着这一版去掉了的名字、有这一版的静态检查不认的值）
    # 不在这里拦：改它们也许正是开始关口的条目（去掉之前值要不要先记下来，写在条目里）。记下不对的地方，什么都不动，
    # 由开始关口连同它的全部条目一起说（``_gate``）。过了开始关口，照旧在这里整份拒绝。
    started = run.state.status(START_GATE) == state_module.PASSED
    not_ready: list[str] = []
    if started:
        stored = store.read(inputs, location)
    else:
        stored, outside = store.read_known(inputs, location)
        if outside:
            not_ready.append(f"参数库里有这一版的变量清单里没有的名字：{'、'.join(outside)}。{hostenv.RETIRED_NAME_HINT}")
    if not stored:
        raise StepFailed(
            f"参数库的 {location.inputs} 下还没有这个环境的部署输入。先用 lpcoa-deploy inputs import 把变量文件导进去"
        )
    record = store.read_record(records, location)
    if record and record.get("state") == "deploying":
        raise StepFailed(
            f"参数库记着这个环境的从零部署（lpcoa-deploy up，{record.get('tag')}）还没有做完。先用那一次的工作目录把它做完，再升级"
        )
    if run.state.fact("previous_tag") is None:
        previous_tag, previous_commit = stored.get("LPCOA_RELEASE_TAG", ""), stored.get("SCL_EXPECT_COMMIT", "")
        if record and record.get("state") == "upgrading":
            if record.get("tag") == run.tag or record.get("tag") == options.supersede:
                # 上一次没做完（也许状态文件丢了）：升级之前部署的是记录里的那个版本，不是参数库里已经改过的标签。
                previous_tag, previous_commit = record.get("previous_tag", ""), record.get("previous_commit", "")
            else:
                raise StepFailed(
                    f"参数库记着一次没做完的升级：从 {record.get('previous_tag')} 到 {record.get('tag')}。"
                    f"先用那一次的工作目录把它做完；确实要越过它直接升到 {run.tag}，加 --supersede {record.get('tag')}"
                )
        if previous_tag == run.tag and not options.redo:
            # 最容易出的错：导入时把标签填成了要升到的那个。那样"从哪个版本升上来"就丢了，中间各版本的一次性步骤会被跳过。
            raise StepFailed(
                f"参数库里记着现在部署的已经是 {run.tag}。如果这个环境其实还在更早的版本上，是导入时标签填错了："
                "用 inputs set 把 LPCOA_RELEASE_TAG 和 SCL_EXPECT_COMMIT 改成现在部署着的那一版。"
                f"如果确实是要把同一个版本再部署一遍，加 --redo：{REDO_MEANS}"
            )
        # 作业名里带着这一次升级自己的编号：同一次升级换了工作目录，认领的还是主机上那几个作业；
        # 做完之后重新再做一遍同一个标签，是另一个编号，主机上旧的作业不会被当成这一次的结果。
        resumed = record is not None and record.get("state") == "upgrading" and record.get("tag") == run.tag
        run_id = (record or {}).get("run_id") if resumed else None
        run.state.remember(previous_tag=previous_tag, previous_commit=previous_commit, run_id=run_id or secrets.token_hex(3))
    previous_tag = run.fact("previous_tag")
    if not guard._RELEASE_TAG.fullmatch(previous_tag):  # noqa: SLF001
        raise StepFailed(f"参数库里现在部署的标签是 {previous_tag or '空的'}，不是 v 加 X.Y.Z")

    candidate = {**stored, "LPCOA_RELEASE_TAG": run.tag, "SCL_EXPECT_COMMIT": run.commit}
    try:
        items = conditions.collect(run.repo, _version(previous_tag), _version(run.tag))
    except conditions.ConditionError as error:
        raise StepFailed(str(error)) from error
    try:
        store.require_valid(candidate, location)
    except guard.Refused as refusal:
        if started:
            raise StepFailed("部署输入没过静态检查：\n  " + "\n  ".join(refusal.problems)) from refusal
        not_ready.append("部署输入没过这一版的静态检查：\n    " + "\n    ".join(refusal.problems))
    items.append(conditions.diff_read(_version(run.tag), str(run.log_path("coa-diff"))))
    unknown = sorted(set(options.confirm) - {item.key for item in items if item.kind == "confirm"})
    if unknown:
        raise StepFailed("--confirm 给的不是这次升级要确认的条目：" + "、".join(unknown))
    refused = override_problems(run, options, SPECS, UPGRADE_CHECK_KINDS) + by_hand_problems(run, options, SPECS)
    if refused:
        raise StepFailed("\n  ".join(refused))

    run.extras["conditions"] = items
    if not_ready:
        run.extras["inputs_not_ready"] = not_ready
        run.echo("参数库里的部署输入还不是这一版要的样子。这里不拦：到开始关口，连同它的条目一起说\n")
        return
    run.values = candidate
    run.extras["stored"] = stored
    text = hostenv.render(candidate, location.inputs)
    hostenv.write_private(run.env_file, text, overwrite=True)
    run.extras["inputs_sha256"] = hostenv.digest(text)
    # 一次升级从头到尾用同一份输入：构建主机上那份是 host-inputs 那一步读的，中途参数库变了它不会跟着变。
    # 这份输入在开始关口通过时定下来，不是第一次读到时：关口之前的步骤都只读、每次重做，而开始关口的条目正是要人
    # 改输入的地方（去掉这一版不再有的项、写进核对要用的账户）。关口没过，每次读到的就是这次的；过了才拿它比。
    # 定下来的是全部输入。之后只许补那时还没有给的 ``LATE_INPUTS``（记在 ``inputs_not_given`` 里）：比的时候把它们放在一边。
    if run.state.status(START_GATE) != state_module.PASSED or run.state.fact("inputs_sha256") is None:
        run.state.remember(inputs_sha256=run.extras["inputs_sha256"], inputs_not_given=[name for name in LATE_INPUTS if name not in candidate])
    else:
        not_given = run.state.fact("inputs_not_given") or []
        if run.state.fact("inputs_sha256") != _digest_without(candidate, location, not_given):
            late = f"过开始关口时还没有给的{'、'.join(not_given)}可以现在补上（读它们的只有 interceptor-smoke 这样缺了就跳过的步骤），别的不行。" if not_given else ""
            raise StepFailed(
                "这次升级过了开始关口之后，参数库里的部署输入变了。已经做过的步骤（包括构建主机上读到的那一份）用的是过开始关口时的值。"
                f"{late}把改动改回去再接着做；确实要用新的值，换一个工作目录重新开始（做过的步骤都会重做，它们都是可以重做的）"
            )

    if run.state.fact("account") is None:
        run.state.remember(account=_client(options, "sts").get_caller_identity()["Account"])
    cloudformation = _client(options, "cloudformation")
    names = guard.Names(candidate)
    for host, stack, layout in (
        (BUILD_HOST, names.buildhost_stack, options.build_host),
        (CONSOLE_HOST, candidate["LPCOA_LAUNCHPAD_STACK_NAME"], options.console_host),
    ):
        found = cloudformation.describe_stacks(StackName=stack)["Stacks"]
        outputs = {row["OutputKey"]: row["OutputValue"] for row in (found[0].get("Outputs") or [])}
        instance = outputs.get("InstanceId")
        if not instance:
            raise StepFailed(f"栈 {stack} 没有输出 InstanceId")
        arguments: dict[str, Any] = {"job_root": layout.job_root, "login": layout.login}
        if options.channel_sleep is not None:
            arguments["sleep"] = options.channel_sleep
        run.channels[host] = remote.Channel(ssm, instance, **arguments)
    from .up import take_lock  # noqa: PLC0415 - up 导入本模块，这里晚一点导入它

    take_lock(run, options, "upgrade")
    arm_override(run, options)
    arm_by_hand(run, options, SPECS)
    run.echo(
        f"部署输入 {len(stored)} 项；现在部署的是 {previous_tag}，要升到 {run.tag}；"
        f"{_lists_passed(run.repo, previous_tag, run.tag, items)}\n"
    )


#: 带 ``--redo`` 时做什么、不做什么。拒绝时和第 2 步说的是同一句，读的人不会以为两句说的是两回事。
REDO_MEANS = (
    "每一步照常重做，各版本清单里的一次性步骤一条都不过（升到这个版本时已经做过），"
    "每次升级都有的“读过差异”那一条照样要确认"
)


def _lists_passed(repo: Path, previous_tag: str, tag: str, items: list[conditions.Item]) -> str:
    """第 2 步末尾那一句：这次过哪几个版本的清单、各几条。每次升级都有的读差异那一条另说，不算进任何版本的清单。"""
    previous, target = _version(previous_tag), _version(tag)
    if previous == target:
        return f"同一个版本再部署一遍（--redo）：{REDO_MEANS}"
    counts = {version: 0 for version in conditions.versions_between(repo, previous, target)}
    for item in items:
        if item.id != conditions.DIFF_READ:
            counts[item.version] = counts.get(item.version, 0) + 1
    listed = "、".join(f"{version}（{count} 条）" for version, count in counts.items())
    return f"这次要过的版本清单：{listed}；另有每次升级都有的“读过差异”那一条"


def _do_release(run: Run, options: Options) -> None:
    location = options.location
    ssm = _client(options, "ssm")
    stored = run.extras["stored"]
    store.write_record(
        store.record_parameters(ssm, location),
        {
            "tag": run.tag, "commit": run.commit, "state": "upgrading", "at": state_module.now(),
            "previous_tag": run.fact("previous_tag"), "previous_commit": run.fact("previous_commit"), "run_id": run.fact("run_id"),
        },
    )  # fmt: skip
    changes = {name: run.values[name] for name in ("LPCOA_RELEASE_TAG", "SCL_EXPECT_COMMIT") if stored.get(name) != run.values[name]}
    after = store.write(store.Boto3Parameters(ssm, location.inputs), location, changes)
    if after != run.values:
        raise StepFailed("写完之后参数库里的部署输入与这次要用的不一样（有人同时在改？）")
    run.extras["stored"] = after
    run.echo(f"参数库：记下这次升级；改了 {'、'.join(sorted(changes)) or '0 项'}\n")
    run.local(STEPS_BY_ID["release"], _preflight(run, options, "validate", "--env-file", str(run.env_file), cloud=False))


def _do_finish_record(run: Run, options: Options) -> None:
    store.write_record(
        store.record_parameters(_client(options, "ssm"), options.location),
        {
            "tag": run.tag, "commit": run.commit, "state": "done", "at": state_module.now(),
            "previous_tag": run.fact("previous_tag"), "previous_commit": run.fact("previous_commit"), "run_id": run.fact("run_id"),
        },
    )  # fmt: skip
    run.echo(f"参数库：{run.tag} 升级完成\n")


# ---- 关口 -----------------------------------------------------------------------------


def _item_lines(item: Any) -> list[str]:
    lines = [f"  {item.key}  {item.title}", f"    为什么：{item.why}", f"    怎么做：{item.how}"]
    return [*lines, f"    谁确认：{item.who}"] if item.who else lines


def _inputs_not_ready(run: Run, options: Options, items: list[Any], not_ready: list[str]) -> str:
    """开始关口说的话，在参数库里的输入还不是这一版要的样子时：哪里不对，和这个关口的全部条目。

    条目一条都不漏：改输入的那几条（去掉之前要先记下值的，写在它的“怎么做”里）正是操作者这时要照着做的。
    只读核对列出来、这次不跑——它们读的是导出的变量文件，输入读不全时没有这份文件。
    """
    for item in items:
        if item.kind == "confirm" and item.key in options.confirm:
            run.state.confirm(item.key)
    lines = ["参数库里的部署输入还不是这一版要的样子，开始关口过不了：", *(f"  - {problem}" for problem in not_ready)]
    lines.append("先看下面的条目：说到这几项的，照那一条做；没有哪一条说到的，用 inputs set、inputs remove 改好。什么都还没有动。")
    confirms = [item for item in items if item.kind == "confirm"]
    checks = [item for item in items if item.kind == "check"]
    if confirms:
        lines.append("这个关口的一次性步骤：")
        for item in confirms:
            lines += _item_lines(item) if not run.state.confirmed(item.key) else [f"  {item.key}（已确认）{item.title}"]
    if checks:
        lines.append("这个关口的只读核对（部署输入读得全之后才跑）：")
        lines += [f"  {item.key}  {item.title}" for item in checks]
    pending = [item for item in confirms if not run.state.confirmed(item.key)]
    lines.append("改好部署输入、做完上面的条目之后重跑" + ("，并加上：" + " ".join(f"--confirm {item.key}" for item in pending) if pending else ""))
    return "\n".join(lines)


def _gate(name: str) -> Callable[[Run, Options], None]:
    def do(run: Run, options: Options) -> None:
        step = STEPS_BY_ID[f"gate-{name}"]
        items = [item for item in run.extras["conditions"] if item.gate == name]
        not_ready = run.extras.get("inputs_not_ready")
        if not_ready:
            raise StepFailed(_inputs_not_ready(run, options, items, not_ready))
        if not items:
            run.echo("这个关口没有条目\n")
        pending = []
        location = options.location
        placeholders = {
            "env_file": str(run.env_file), "work": str(run.work), "tag": run.tag, "commit": run.commit,
            "coa_prefix": location.coa_prefix, "coa_env": location.env, "region": location.region,
        }  # fmt: skip
        for item in items:
            if item.kind == "check":
                run.echo(f"{item.key}（核对）{item.title}\n")
                argv = conditions.fill(item.run, placeholders)
                tool = run.repo / argv[0]
                run.local(step, ([*python_tool(run, argv[0])] if tool.suffix == ".py" else [str(tool)]) + argv[1:])
                continue
            if item.key in options.confirm:
                run.state.confirm(item.key)
            if run.state.confirmed(item.key):
                run.echo(f"{item.key}（已确认）{item.title}\n")
            else:
                pending.append(item)
        if pending:
            lines = ["这个关口有还没确认的一次性步骤："]
            for item in pending:
                lines += _item_lines(item)
            lines.append("做完（或看过、同意）之后重跑，并加上：" + " ".join(f"--confirm {item.key}" for item in pending))
            raise StepFailed("\n".join(lines))

    return do


def _describe_gate(name: str) -> Callable[[Run, Options], list[str]]:
    def describe(run: Run, options: Options) -> list[str]:
        try:
            items = [item for item in conditions.load_version(run.repo, _version(run.tag)) if item.gate == name]
        except conditions.ConditionError as error:
            return [str(error)]
        if name == "coa":
            items.append(conditions.diff_read(_version(run.tag), str(run.work / "logs" / run.tag / "coa-diff.log")))
        lines = [f"{item.key}（{'人工确认' if item.kind == 'confirm' else '只读核对'}）{item.title}" for item in items]
        return lines or ["这个版本在这个关口没有条目（中间隔着别的版本时，它们的条目在真正运行时才知道）"]

    return describe


# ---- 构建主机 -------------------------------------------------------------------------


def _send_bundle(run: Run, options: Options) -> list[str]:
    """代码包带着这个提交的全部历史：两台主机取的是同一个对象，谁都不用先有上一次的提交。"""
    return _buildhost(run, options, "send-bundle", "--repo", str(run.repo), "--ref", run.tag, "--commit", run.commit)


def bundle_uri(run: Run, options: Options) -> str:
    """``send-bundle`` 放进制品桶的那个代码包。控制台主机的角色只读得到这个桶的 ``bundles/``。"""
    names = guard.Names({"LPCOA_INTEGRATION_PREFIX": f"lpcoa-{options.location.env}-", "LPCOA_REGION": options.location.region})
    return f"s3://{names.artifact_bucket(run.fact('account'))}/bundles/{run.commit}.bundle"


def _host_checkout(run: Run, options: Options) -> str:
    layout = options.build_host
    checkout = layout.checkout(run.commit)
    return _bash(
        f". {layout.host_env}",
        f'aws s3 cp "s3://$LPCOA_ARTIFACT_BUCKET/host/fetch-bundle.sh" {layout.fetch_bundle} --region "$LPCOA_REGION"',
        f"bash {layout.fetch_bundle} --commit {run.commit}",
        f"cd {checkout}",
        "platform/buildhost/host/install-toolchain.sh --check",
        f"cd {checkout}/coa",
        "scripts/cn-inregion-setup.sh",
        "scripts/cn-inregion-setup.sh --check",
    )


def _host_inputs(run: Run, options: Options) -> str:
    layout, location = options.build_host, options.location
    target = layout.inputs(location.env)
    expected = run.extras.get("inputs_sha256", "<本机导出物的 SHA-256>")
    return _bash(
        f"cd {layout.checkout(run.commit)}",
        f"{layout.python} {DEPLOY_TOOL} host-env --coa-prefix {location.coa_prefix} --env {location.env} "
        f"--region {location.region} --output {target} --expect-sha256 {expected}",
        f"{layout.python} {PREFLIGHT} validate --env-file {target} --step 3 --phase pre",
    )


def _build_inputs(run: Run, options: Options) -> str:
    return _bash(
        f"cd {options.build_host.checkout(run.commit)}",
        "platform/buildhost/host/fetch-build-inputs.sh",
        "platform/buildhost/host/fetch-build-inputs.sh --check",
    )


DIFF_MARKS = r"\[-\]|\[~\].*(replace|requires replacement)|AccessDenied"


def _coa_diff(run: Run, options: Options) -> str:
    """只读的差异，照 ``platform/buildhost/README.md``"三条验证"第 3 条的写法（deploy.sh 没有只做 diff 的模式）。

    ``--no-change-set`` 不能省：不带它，cdk 会为已有的栈建一个变更集再删掉，那就不是只读了。
    """
    layout, location = options.build_host, options.location
    return _bash(
        f"set -a; . {layout.inputs(location.env)}; set +a",
        'export AWS_REGION="$LPCOA_REGION" AWS_DEFAULT_REGION="$LPCOA_REGION"',
        f"cd {layout.checkout(run.commit)}/coa",
        f'ENV={location.env}; REPO_ROOT=$PWD; CONTEXT=(--context "env=$ENV"); source scripts/lib/cdk-context.sh',
        "diff=$(mktemp); trap 'rm -f \"$diff\"' EXIT",
        # 打包用的镜像源只放在这一条命令上，不在 shell 里导出（导出了，之后的 uv sync 会改写 uv.lock）。
        'if [ -n "${SCL_BUNDLING_PIP_INDEX_URL:-}" ]; then',
        '  UV_DEFAULT_INDEX="$SCL_BUNDLING_PIP_INDEX_URL" pnpm --filter coa-infra exec cdk diff --no-change-set "${CONTEXT[@]}" > "$diff" 2>&1 || status=$?',
        "else",
        '  pnpm --filter coa-infra exec cdk diff --no-change-set "${CONTEXT[@]}" > "$diff" 2>&1 || status=$?',
        "fi",
        'cat "$diff"',
        '[ "${status:-0}" -eq 0 ] || { echo "cdk diff exited ${status}" >&2; exit "${status}"; }',
        'echo; echo "==== 要对着版本说明读的行（删除、替换） ===="',
        f"grep -nE '{DIFF_MARKS}' \"$diff\" || echo '（没有）'",
        # 读不了账号的差异不算差异。
        'if grep -q AccessDenied "$diff"; then echo "the diff could not read the account (AccessDenied)" >&2; exit 1; fi',
    )


def _coa_phase(phase: int) -> Callable[[Run, Options], str]:
    def body(run: Run, options: Options) -> str:
        layout, location = options.build_host, options.location
        return _bash(
            f"set -a; . {layout.inputs(location.env)}; set +a",
            'export AWS_REGION="$LPCOA_REGION"',
            f"cd {layout.checkout(run.commit)}/coa",
            f"scripts/deploy.sh {location.env} --phase {phase} --publish-assets-first",
        )

    return body


def _protect(run: Run, options: Options, *phase: str) -> list[str]:
    location = options.location
    return [
        *python_tool(run, DATA_PROTECTION), "--prefix", location.coa_prefix, "--env", location.env,
        "--region", location.region, *phase, "--enable",
    ]  # fmt: skip


def _wiring(command: str, *extra: str) -> Argv:
    """接线工具的一个子命令，参数全部来自部署输入。"""

    def argv(run: Run, options: Options) -> list[str]:
        return wiring_argv(run, options, command, *extra)

    return argv


#: 接线工具的每个子命令，除环境标识之外还带不带主体（``--principal``）、数据域（``--namespace-id``）。这是它自己的
#: 命令行定的，``up`` 和 ``upgrade`` 都从这一处拼（``wiring_argv``），不各拼各的：两处各拼的话，一处漏了必填的数据域，
#: 下层就以退出码 2 拒绝。它要的带上，它不收的不带；可带可不带的，主体带（预检
#: 多核对 COA 的资源策略认的是不是网关现在的角色）、数据域不带——开放哪些数据域是在控制台的数据域页面上定的，部署
#: 工具不拿它和部署输入比。``tests/test_deploy_wiring_commands.py`` 逐个对着接线工具的解析器核对这张表。
WIRING_NEEDS: dict[str, tuple[bool, bool]] = {
    "validate": (False, False), "register-catalog": (False, False), "sync-target": (False, False), "delete-target": (False, False),
    "precheck": (True, False), "check-namespaces": (True, False), "create-target": (True, False), "smoke-channel": (True, False),
    # 写入开放的数据域和读数据的几步：要一个数据域，在部署输入的 LPCOA_NAMESPACE_ID 里
    "set-namespaces": (True, True), "smoke-ungranted": (True, True), "smoke-user-token": (True, True), "smoke-granted": (True, True),
    "check-pin": (True, True), "check-limits": (True, True), "check-killswitch": (True, True),
}  # fmt: skip


def wiring_argv(run: Run, options: Options, command: str, *extra: str) -> list[str]:
    """接线工具一个子命令的整条命令行：环境标识，这个子命令要的主体和数据域（``WIRING_NEEDS``），凭证，再加 ``extra``。"""
    principal, namespace = WIRING_NEEDS[command]
    return [
        *python_tool(run, WIRING), command,
        "--region", options.location.region, "--launchpad-env", run.value("LPCOA_LAUNCHPAD_ENV"),
        "--gateway-name", run.value("LPCOA_GATEWAY_NAME"), "--target-name", run.value("LPCOA_TARGET_NAME"),
        "--runtime-arn", run.value("LPCOA_SERVICE_RUNTIME_ARN"), "--coa-prefix", options.location.coa_prefix,
        "--coa-env", options.location.env, "--identity-name", run.value("LPCOA_IDENTITY_NAME"),
        *(("--principal", run.value("LPCOA_SERVICE_PRINCIPAL")) if principal else ()),
        *(("--namespace-id", run.value("LPCOA_NAMESPACE_ID")) if namespace else ()),
        *(() if command == "validate" else _credentials(options)), *extra,  # validate 不连云，不收凭证
    ]  # fmt: skip


# ---- 控制台主机 -----------------------------------------------------------------------


def _update_script(run: Run, options: Options) -> str:
    return f"{options.console_host.script_dir}/host-update-{run.commit[:12]}.sh"


def _console_plan(run: Run, options: Options) -> str:
    layout = options.console_host
    script = _update_script(run, options)
    local = run.repo / HOST_UPDATE
    expected = _sha256_file(local) if local.is_file() else "<本机这份检出里 host-update.sh 的 SHA-256>"
    git = f"{layout.as_owner} git -C {layout.checkout}".strip()
    source = bundle_uri(run, options)
    name = f"{run.commit}.bundle"
    region = options.location.region
    return _bash(
        # 先把代码包和它的校验值从制品桶取到一个临时目录（检出属主读得到），核对是送出去的那一个。区域要明说：
        # 主机上的命令行工具没有配置区域，作业也不读 /etc/launchpad/env，不说的话在中国区取不到对象（400）；
        'work=$(mktemp -d); trap \'rm -rf "$work"\' EXIT; chmod 755 "$work"',
        f'aws s3 cp "{source}" "$work/{name}" --only-show-errors --region {region}',
        f'aws s3 cp "{source}.sha256" "$work/{name}.sha256" --only-show-errors --region {region}',
        f"""[ "$(sha256sum "$work/{name}" | cut -d' ' -f1)" = "$(awk 'NR == 1 {{print $1}}' "$work/{name}.sha256")" ]"""
        ' || { echo "the bundle is not the one that was sent (SHA-256 differs)" >&2; exit 1; }',
        # 以检出属主的身份从包里取回标签，核对它就是要升到的那个提交；
        f'{git} fetch "$work/{name}" refs/tags/{run.tag}:refs/tags/{run.tag}',
        f"fetched=$({git} rev-parse 'refs/tags/{run.tag}^{{commit}}')",
        f'[ "$fetched" = "{run.commit}" ] || {{ echo "the tag in the bundle is at $fetched, not {run.commit}" >&2; exit 1; }}',
        # 再把新版的更新脚本取到检出之外（更新会改写检出里的那一份，不能边跑边被改），与本机的逐字相同才用；
        f"{git} show {run.commit}:{HOST_UPDATE} > {script}",
        f'echo "{expected}  {script}" | sha256sum -c -',
        f"chmod 700 {script}",
        # 最后只演练：不改主机上任何东西。
        f'{script} --root {layout.checkout} --ref {run.tag} --bundle "$work/{name}" --with-cdk --dry-run',
    )


def _console_update(run: Run, options: Options) -> str:
    layout = options.console_host
    return _bash(f"{_update_script(run, options)} --root {layout.checkout} --ref {run.tag} --bundle {bundle_uri(run, options)} --with-cdk")


_KMS_KEY_ARN = re.compile(r"arn:aws[a-z-]*:kms:[a-z0-9-]+:\d{12}:key/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def user_token_key(run: Run, options: Options) -> str:
    """数据服务的那把钥的 ARN（契约修订 20）：COA 的 mcp 栈建钥时写进参数库的那一个。挂接把它交给控制台主机记进台账，
    从此后端先用它加密一个人的数据令牌，再封进主体令牌。读不到就停下：没有钥的挂接等于继续密封明文。"""
    if run.planning:
        return "<数据服务的钥的 ARN>"
    name = f"/{options.location.coa_prefix}/mcp/service/{run.value('LPCOA_IDENTITY_NAME')}/user-token-key-arn"
    try:
        parameter = _client(options, "ssm").get_parameter(Name=name)["Parameter"]
    except Exception as exc:  # noqa: BLE001 — 没有这个参数、读不了，都是同一个结论
        raise StepFailed(
            f"参数库里读不到 {name}（{type(exc).__name__}）。这把钥是 COA 阶段二照服务身份里的 userTokenSealerRoleArn 和 "
            "userTokenKeyAlias 建的：部署输入的 SCL_MCP_SERVICE_IDENTITIES 里没有这两项时不会有它（1.0.11 的升级清单里开始关口的"
            "那一条）。没有去挂接"
        ) from exc
    value = str(parameter.get("Value", "")).strip()
    if parameter.get("Type") != "String" or not _KMS_KEY_ARN.fullmatch(value):
        raise StepFailed(f"参数 {name} 不是一把 KMS 钥的 ARN。没有去挂接")
    return value


def _interceptor(*mode: str) -> Body:
    """控制台主机上挂网关拦截器的那一步（契约修订 18、20）：``attach-interceptor.sh`` 不带 ``--apply`` 只演练，带上才改。
    它自己读主机的环境文件、以检出属主的身份跑后端的挂接脚本。两种都带着数据服务的钥：演练先探测一次主机角色能不能用它加密，
    ``--apply`` 探测之后把它记进台账。"""

    def script(run: Run, options: Options) -> str:
        layout = options.console_host
        return _bash(" ".join([
            f"{layout.checkout}/{ATTACH_INTERCEPTOR}", "--root", layout.checkout, *mode,
            "--coa-user-token-key", shlex.quote(user_token_key(run, options)),
        ]))  # fmt: skip

    return script


def _interceptor_check(run: Run, options: Options) -> str:
    """挂接之后的只读核对：不只是“挂着”，而是密封路是完整的——函数是这一版的代码、配着这个网关和数据目标的名字，
    后端封得了（有钥，已发布的网关包列着它），名叫数据目标的那个目标指向的确实是专用 runtime（把 ARN 交给它逐字比），
    台账里记着数据服务的钥、主机此刻能用它加密（``--require-data-key``：没有记钥在这里是一项不完整，不是一句提示），
    而且记着的就是 COA 的栈写在参数库里的那一把（``--coa-user-token-key``：两边不是同一把钥，数据服务解不开，报不一致）。"""
    layout = options.console_host
    return _bash(" ".join([
        f"{layout.checkout}/{ATTACH_INTERCEPTOR}", "--root", layout.checkout, "--check",
        "--coa-runtime-arn", shlex.quote(run.value("LPCOA_SERVICE_RUNTIME_ARN")), "--require-data-key",
        "--coa-user-token-key", shlex.quote(user_token_key(run, options)),
    ]))


def user_token_form(form: str, *extra: str) -> Argv:
    """专用服务认哪一种形式的用户令牌（控制项的 ``userTokenForm``）：``sealed`` 是只认封给它的。脚本写完自己读回。"""

    def argv(run: Run, options: Options) -> list[str]:
        location = options.location
        return [
            *python_tool(run, RUNTIME_POLICY), "token-form", "--form", form, *extra, "--name", run.value("LPCOA_IDENTITY_NAME"),
            "--region", location.region, "--resource-prefix", location.coa_prefix, "--env", location.env,
        ]  # fmt: skip

    return argv


#: 排在挂接、核对和经密封路读一次之后：控制台已经在加密了，才让专用服务不再认明文。写一次，再只读核对一次。两个命令共用。
USER_TOKEN_FORM_TITLE = "专用服务从此只认封给它的用户令牌（控制项 userTokenForm=sealed），写完读回"
USER_TOKEN_FORM: tuple[Argv, ...] = (user_token_form("sealed"), user_token_form("sealed", "--check-only"))


#: 挂接之后按本人读一次数据要的输入：测试账户的两项（``up`` 的输入里叫同样的名字），读哪个数据域，和登录控制台要的三项。
SEALED_SMOKE_INPUTS = (
    "LPCOA_SMOKE_USER_LOGIN", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER", "LPCOA_NAMESPACE_ID",
    "SCL_LAUNCHPAD_ORIGIN", "LPCOA_CONSOLE_WORKSPACE_ID", "LPCOA_ENTRY_ORIGIN",
)
SEALED_SMOKE = ("smoke-user-token", "--execute", "--coa-checks", "--require-interceptor")
NO_SEALED_SMOKE = (
    "挂接之后“以测试账户本人经控制台读一次数据、确认走的是密封路”这一次没有做：{why}。"
    "interceptor-check 已经核对过函数的代码和配置、密封钥和网关包、数据目标的地址；真的走一遍留给人做"
    "（以一个在数据域里有授权的账户经 Agent 问一次数，读得到，COA 的审计行里是这个人；或者把缺的输入补上之后重跑这一步）"
)


def _entry_ca(run: Run, options: Options) -> Any:
    """入口的 CA 证书（公开的证书，明文参数）存到工作目录：登录控制台要用它校验。"""
    target = run.work / "entry-ca.pem"
    if run.planning:
        return target
    name = f"/{options.location.coa_prefix}/{options.location.env}/entry/ca-certificate"
    parameter = _client(options, "ssm").get_parameter(Name=name)["Parameter"]
    if parameter.get("Type") != "String" or "BEGIN CERTIFICATE" not in str(parameter.get("Value", "")):
        raise StepFailed(f"参数 {name} 不是一张明文存放的证书")
    hostenv.write_private(target, str(parameter["Value"]).rstrip("\n") + "\n", overwrite=True)
    return target


def _do_interceptor_smoke(run: Run, options: Options) -> None:
    """挂接之后真的走一遍：以测试账户登录控制台试调一个数据工具。网关上必须挂着拦截器（接线工具自己核对），直连的
    四次拿到的是拦截器的拒绝，经控制台的一次按这个人读到数据——读到的只可能是经密封路来的。没有测试账户时这一步记为
    “跳过”（``StepSkipped``）：不算通过，汇总和 ``status`` 里列出没有做什么。"""
    missing = [] if run.planning else [name for name in SEALED_SMOKE_INPUTS if not run.values.get(name)]
    if missing:
        raise StepSkipped(NO_SEALED_SMOKE.format(why="部署输入里没有 " + "、".join(missing)))
    ca = _entry_ca(run, options)
    run.local(STEPS_BY_ID["interceptor-smoke"], wiring_argv(
        run, options, *SEALED_SMOKE, "--user-granted", "yes",
        "--console-url", run.value("SCL_LAUNCHPAD_ORIGIN"), "--console-ca-file", str(ca),
        "--console-workspace", run.value("LPCOA_CONSOLE_WORKSPACE_ID"),
        "--idp-issuer", run.value("LPCOA_ENTRY_ORIGIN") + preflight_steps.IDP_REALM_PATH,
        "--user-login", run.value("LPCOA_SMOKE_USER_LOGIN"),
        "--user-password-parameter", run.value("LPCOA_SMOKE_USER_PASSWORD_PARAMETER"),
    ))


def skipped_summary(state: Any) -> list[str]:
    """汇总里的一段：这次跳过、没有做的步骤和各自的原因（没有就是空的）。``up`` 和 ``upgrade`` 收尾时都打。"""
    skipped = state.skipped_steps()
    if not skipped:
        return []
    return ["跳过、没有做的步骤（不算通过；给齐它要的输入之后再跑同一条命令会做）：", *(f"  {step_id}：{why}" for step_id, why in skipped)]


def _describe_interceptor(run: Run, options: Options) -> list[str]:
    return [
        "提问人的数据令牌从这一版起封在主体令牌里，只有网关上的拦截器打得开；没挂拦截器的网关上，令牌仍然交给 Harness 的运行时，",
        "别的运行时查不了数，查数 Agent 的回放被拒。挂接依次做：网关的第一把密封钥、引擎钥对象、网关角色调用函数的授权、",
        "网关包写好并生效，然后 UpdateGateway（带上读到的全部字段，只改拦截器配置），读回逐字段核对之后才在账本里记“已挂”。",
        "已经挂着时什么也不改。这一版起挂接带着数据服务的那把钥（参数库 /<前缀>/mcp/service/<身份名>/user-token-key-arn）：",
        "先用它探测一次加密（主机角色要有这一版主机栈模板里的那条 kms:Encrypt），再记进台账；之后后端先加密再密封，",
        "网关和专用运行时即使记下请求体，里面也只有密文。",
    ]


_HEALTH_CHECK = """\
import json, sys
health = json.load(open(sys.argv[1], encoding="utf-8"))
build = health.get("build") or {}
print(json.dumps({"status": health.get("status"), "version": health.get("version"), "build_sha": build.get("sha")}))
wrong = []
if health.get("status") != "ok":
    wrong.append("status is not ok")
if health.get("version") != sys.argv[2]:
    wrong.append("version is not " + sys.argv[2])
if build.get("sha") != sys.argv[3]:
    wrong.append("the running build is not " + sys.argv[3])
if wrong:
    sys.exit("health: " + "; ".join(wrong))
"""


def _console_health(run: Run, options: Options) -> str:
    layout = options.console_host
    return _bash(
        'answer=$(mktemp); check=$(mktemp); trap \'rm -f "$answer" "$check"\' EXIT',
        f'curl -fsS --max-time 20 -o "$answer" {layout.health_url}',
        "cat > \"$check\" <<'LPCOA_HEALTH_CHECK'",
        _HEALTH_CHECK.rstrip("\n"),
        "LPCOA_HEALTH_CHECK",
        f'python3 "$check" "$answer" {_version(run.tag)} {run.commit}',
    )


# ---- 快照 -----------------------------------------------------------------------------


def _snapshot_path(run: Run, which: str) -> Any:
    return run.work / f"snapshot-{run.tag}-{which}.json"


def _snapshot(which: str, step_id: str) -> Callable[[Run, Options], None]:
    def do(run: Run, options: Options) -> None:
        target = _snapshot_path(run, which)
        if target.exists():
            target.unlink()  # 上一次没做完留下的；快照工具不覆盖已有的文件
        run.local(STEPS_BY_ID[step_id], _preflight(run, options, "snapshot", "--output", str(target)))

    return do


#: 快照里账号级共享的几节：任何一处不同都停。
SHARED_SECTIONS = ("cdk_bootstrap", "apigateway_account", "lakeformation_admins", "logs_resource_policies", "elastic_ips")
#: 按环境的各节分两层。快照的每一节都在这三张名单之一里，或者是预检只作参考的节（有测试）。
#:
#: 部署层：栈、网关、网关目标。别的环境自己在一两个小时里动这一层是部署级的事，少见；而按名字拼出来的部署命令、
#: 网关上的操作落到了别人的名字上，留下的正是这一层的变化。不属于这套环境的项变了、多出来、没了，一律停。
#: 这一层的名字里没有人起的部分，按名字认归属是准的：这套环境名下的不比（升级改的就是它们），没了的列出来。
#: VPC 也在这一层：它按建它的栈归（CloudFormation 写的标签），新建、删除一个 VPC 同样是部署级的事。
DEPLOYMENT_SECTIONS = ("stacks", "gateways", "gateway_targets", "vpcs")
#: 日常层：用户建 Agent、重新发布，管理员登记、轮换模型密钥，天天在动；这套环境自己用户的 Agent 也在里面，名字不带
#: 环境名。没了的停；``FIELDS_THAT_STOP`` 里的字段变了停；多出来的、别的字段变了的只记。
#: 这一层**不按名字把东西放到一边**：模型密钥参数和凭据提供方的名字里有一段是人起的，别的环境里会恰好含着这套环境
#: 的短环境名，单凭名字分不开。
EVERYDAY_SECTIONS = ("runtimes", "workload_identities", "api_key_credential_providers", "model_key_parameters")
PER_ENVIRONMENT_SECTIONS = DEPLOYMENT_SECTIONS + EVERYDAY_SECTIONS
#: 日常层里不像日常的变化：runtime 离开了原来的状态、模型密钥参数不再是原来的类型。
FIELDS_THAT_STOP = {"runtimes": "status", "model_key_parameters": "type"}
_CHANGED, _REMOVED, _ADDED, _OWN_REMOVED = "原有的变了", "原有的没了", "多出来、归不到这套环境名下", "这套环境名下原有的、现在没了"


def _short(value: Any) -> str:
    text = "无" if value is None else value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 60 else text[:57] + "..."


def _fields(detail: Any) -> dict[str, str]:
    """一项“变了”里是哪几个字段、从什么变成什么。认不出前后两份内容时是空的。"""
    before, after = (detail.get("before"), detail.get("after")) if isinstance(detail, dict) else (None, None)
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {}
    return {
        field: f"{_short(before.get(field))}→{_short(after.get(field))}"
        for field in sorted({*before, *after})
        if before.get(field) != after.get(field)
    }


def _by_name(items: Any) -> dict[str, Any]:
    return dict(items) if isinstance(items, dict) else dict.fromkeys(items or ())


def own_differences(result: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """预检的 ``compare`` 之后再分一次：（要人看的，只记下来的）。两条命令共用。

    要人看的（停，可以放行）：
    - 账号级共享的几节、名单里没有的节（预检以后加的）里任何一处不同；
    - 部署层各节里，不属于这套环境的项变了、多出来、没了；
    - 日常层四节里，任何一项没了，runtime 的状态变了，模型密钥参数的类型变了，或者“变了”却读不出是哪个字段；
    - 两张快照有读不出来的节（读不出来就不能说没变）；文件不是快照。
    只记下来的（逐项打在屏幕上、写进文件，不停）：
    - 日常层里多出来的、只有版本和时间变了的；
    - 日常层之外，这套环境名下原有的、现在没了的（栈和 runtime 有各项 ``post`` 管；网关上别的目标不经 CloudFormation，
      没有哪一关管，至少让人看得到）。
    日常层之外这套环境名下变了的、所有节里这套环境名下多出来的，不在任何一边：升级、部署做的就是它们。
    返回的第二项是 ``{类别: {节: [逐项的文字]}}``。
    """
    if result.get("refused"):
        return [str(problem) for problem in result["refused"]], {}
    stops: dict[tuple[str, str], list[str]] = {}
    others: dict[str, Any] = {}

    def stop(label: str, section: str, item: str) -> None:
        stops.setdefault((label, section), []).append(item)

    def record(label: str, section: str, item: str) -> None:
        others.setdefault(label, {}).setdefault(section, []).append(item)

    own_changed, own_removed = result.get("new_environment_changed") or {}, result.get("new_environment_removed") or {}
    changed = {section: _by_name(items) for section, items in (result.get("existing_changed") or {}).items()}
    removed = {section: list(items) for section, items in (result.get("existing_removed") or {}).items()}
    for section in EVERYDAY_SECTIONS:  # 日常层：名字在这套环境名下的一样比
        if own_changed.get(section):
            changed[section] = {**changed.get(section, {}), **_by_name(own_changed[section])}
        if own_removed.get(section):
            removed[section] = [*removed.get(section, []), *own_removed[section]]

    for section, items in sorted(changed.items()):
        for name, detail in sorted(items.items()):
            fields = _fields(detail)
            item = f"{name}（{'、'.join(f'{field} {change}' for field, change in fields.items())}）" if fields else name
            everyday = section in EVERYDAY_SECTIONS and bool(fields) and FIELDS_THAT_STOP.get(section) not in fields
            (record if everyday else stop)(_CHANGED, section, item)
    for section, names in sorted(removed.items()):
        for name in sorted(names):
            stop(_REMOVED, section, name)
    for section, names in sorted((result.get("added_not_attributable_to_new_environment") or {}).items()):
        for name in sorted(names):
            (record if section in EVERYDAY_SECTIONS else stop)(_ADDED, section, name)
    for section, names in sorted(own_removed.items()):
        if section not in EVERYDAY_SECTIONS:
            for name in sorted(names):
                record(_OWN_REMOVED, section, name)

    mine = [f"{label}：{section} 的 {'、'.join(items)}" for (label, section), items in stops.items()]
    incomplete = {key: value for key, value in (result.get("incomplete") or {}).items() if value}
    if incomplete:
        mine.append(f"有读不出来的节（读不出来的不能算没变）：{json.dumps(incomplete, ensure_ascii=False)}")
    return mine, others


def compare_with_before(which: str, step_id: str, what: str) -> Callable[[Run, Options], None]:
    """再拍一张快照，与``what``（部署、升级）之前的那一张比。两条命令用的是这同一个函数。"""

    def do(run: Run, options: Options) -> None:
        step = STEPS_BY_ID[step_id]
        before, target = _snapshot_path(run, "before"), _snapshot_path(run, which)
        kept = run.work / f"snapshot-{run.tag}-{which}-others.json"
        if target.exists():
            target.unlink()  # 上一次没做完留下的；快照工具不覆盖已有的文件
        kept.unlink(missing_ok=True)
        run.local(step, _preflight(run, options, "snapshot", "--output", str(target)))
        strict = run.local(step, _preflight(run, options, "compare", "--before", str(before), "--after", str(target), cloud=False), check=False)
        # 预检说相同也要再分一次：它不比这套环境名下的东西，而日常层里按名字认归属会认错
        try:
            result = snapshot.compare(snapshot.load(before), snapshot.load(target))
        except (OSError, ValueError, AttributeError, TypeError) as error:
            raise StepFailed(f"读不了快照：{error}") from error
        mine, others = own_differences(result)
        if others:
            hostenv.write_private(kept, json.dumps(others, ensure_ascii=False, indent=2) + "\n", overwrite=True)
            lines = [f"{label}：{section} 的 {item}" for label, sections in others.items() for section, items in sections.items() for item in items]
            run.echo(f"比对里有 {len(lines)} 处只记不停，不算这次{what}的差异（也记在 {kept}）：\n  - " + "\n  - ".join(lines) + "\n")
        if strict != 0 and not mine and not others:
            # 预检的结论和这里读出来的对不上（它自己出了错、被打断）：不能当作没有差异
            raise StepFailed(f"lpcoa-preflight compare 以 {strict} 结束，两张快照里却读不出差异：看这一步的日志")
        if mine:
            raise StepFailed(
                f"与{what}前的快照比，有要人看的差异：\n  - " + "\n  - ".join(mine) + "\n"
                f"逐项判断是不是这次{what}造成的。不是（比如别的环境的操作者确认是他们在这期间做的），看过之后带 "
                f"--override {step_id} --reason <理由> 重跑"
            )
        run.echo("没有要人看的差异：账号级共享的东西没有变，别的环境的栈、网关、网关目标没有变\n")

    return do


def describe_compare(which: str) -> Callable[[Run, Options], list[str]]:
    def describe(run: Run, options: Options) -> list[str]:
        before, target = _snapshot_path(run, "before"), _snapshot_path(run, which)
        return [
            " ".join(_preflight(run, options, "snapshot", "--output", str(target))),
            " ".join(_preflight(run, options, "compare", "--before", str(before), "--after", str(target), cloud=False)),
            f"再分一次。停：账号级共享的几节（{'、'.join(SHARED_SECTIONS)}）有不同；别的环境的 {'、'.join(DEPLOYMENT_SECTIONS)} "
            "变了、多出来、没了；runtime、工作负载身份、凭据提供方、模型密钥参数里有没了的、runtime 的状态变了、模型密钥参数的"
            "类型变了；有读不出来的节。只记、逐项打出来：后四节里多出来的、只有版本和时间变了的；这套环境名下原有的、现在没了的",
        ]

    return describe


# ---- 只读核对的放行 --------------------------------------------------------------------


def override_problems(run: Run, options: Options, specs: tuple[Spec, ...], kinds: str) -> list[str]:
    """``--override``：只能放行只读的核对，只能放行上一次运行停下的那一步，要写理由。``kinds`` 是给人看的那几类步骤。"""
    if options.override is None:
        return []
    step_id, reason = options.override
    spec = next((spec for spec in specs if spec.id == step_id), None)
    if spec is None:
        return [f"--override 给的 {step_id} 不是步骤名"]
    if not spec.overridable:
        return [f"--override 不能用于 {step_id}：只有只读的核对（{kinds}）可以放行。{_not_overridable(spec)}"]
    problems = []
    if len(reason.strip()) < 8:
        problems.append("--reason 要写清为什么这一条可以放行（它会连同当时的差异记进状态文件和部署记录）")
    if run.state.status(step_id) != state_module.FAILED:
        problems.append(f"--override 只能放行上一次运行停下的那一步；{step_id} 现在不是“失败”。先不带它跑一次，看它说什么")
    return problems


def _not_overridable(spec: Spec) -> str:
    """一个不能放行的步骤为什么不能、出路是什么。``--override`` 和 ``--done-by-hand`` 拒绝时说的是同一句。"""
    if spec.changes:
        return "会改东西的步骤没有放行：处理完原因重跑，它会重做"
    if spec.id.startswith("gate-"):
        return "它是关口：做完它列出的条目后用 --confirm"
    # 守着“谁能调到数据”的核对（资源策略、拦截器、数据域的固定）、演练和存档：一句理由带不过去
    return "这一步没有放行：核对不过只能修好原因重跑（手册“升级”一节的“不能放行的”）"


def arm_override(run: Run, options: Options) -> None:
    """这次运行带着放行：记下是谁（STS 读到的调用者身份，不是自报的），和放行之后往哪记。生效与否由引擎在那一步停下时定。"""
    if options.override is None:
        return
    step_id, reason = options.override
    location = options.location
    who = str(_client(options, "sts").get_caller_identity().get("Arn", "")).rpartition(":")[2] or "（读不到调用者）"
    run.extras["override"] = {"step": step_id, "reason": reason.strip(), "who": who}
    run.extras["on_override"] = lambda entry: store.append_override(_client(options, "ssm"), location, entry)


# ---- 步骤表 ---------------------------------------------------------------------------

Body = Callable[[Run, Options], str]
Argv = Callable[[Run, Options], list[str]]


#: 这条命令自己的记账（升级记录的“进行中”和“完成”）：不能由人代做。
BOOKKEEPING_STEPS = ("release", "record")


def by_hand_steps(specs: tuple[Spec, ...]) -> tuple[str, ...]:
    """可以用 ``--done-by-hand`` 记为“由人手工做完”的步骤：会改东西的，除了命令自己的记账。
    只读的核对有 ``--override``，关口有 ``--confirm``，每次都重读的步骤没有可代做的。"""
    return tuple(spec.id for spec in specs if spec.changes and not spec.always and spec.id not in BOOKKEEPING_STEPS)


def by_hand_problems(run: Run, options: Options, specs: tuple[Spec, ...]) -> list[str]:
    """``--done-by-hand``：只能用于会改东西的步骤，不能用于已经通过的或作业还在跑的，要写理由。"""
    if options.by_hand is None:
        return []
    steps, reason = options.by_hand
    allowed, known = by_hand_steps(specs), {spec.id for spec in specs}
    problems = []
    for step_id in steps:
        record = run.state.data["steps"].get(step_id, {})  # 只读：不在状态文件里留下一条空记录
        if step_id not in known:
            problems.append(f"--done-by-hand 给的 {step_id} 不是步骤名")
        elif step_id in BOOKKEEPING_STEPS:
            problems.append(f"--done-by-hand 不能用于 {step_id}：它是这条命令自己的记账，不是可以由人代做的事")
        elif step_id not in allowed:
            spec = next(spec for spec in specs if spec.id == step_id)
            how = "它是只读的核对，没过时用 --override" if spec.overridable else _not_overridable(spec)
            problems.append(
                f"--done-by-hand 不能用于 {step_id}：它不改东西（{how}）；"
                "会改东西、而工具做不了的步骤才由人做完后用它记下"
            )
        elif record.get("status") == state_module.PASSED:
            problems.append(f"--done-by-hand 给的 {step_id} 已经是“通过”，不用再记")
        elif record.get("status") == state_module.RUNNING and not record.get("lost"):
            problems.append(f"--done-by-hand 给的 {step_id} 的作业还在主机上跑：等它结束，或者先到主机上看清它做到哪了")
    if len(reason.strip()) < 8:
        problems.append("--reason 要写清手工做了什么、为什么工具做不了（它会记进状态文件和部署记录）")
    return problems


def arm_by_hand(run: Run, options: Options, specs: tuple[Spec, ...]) -> None:
    """哪些步骤失败时提示“可以由人做完后记下”；这次带着 ``--done-by-hand`` 时，记下是谁（STS 读到的调用者身份）和往哪记。"""
    run.extras["by_hand_steps"] = by_hand_steps(specs)
    if options.by_hand is None:
        return
    steps, reason = options.by_hand
    location = options.location
    who = str(_client(options, "sts").get_caller_identity().get("Arn", "")).rpartition(":")[2] or "（读不到调用者）"
    run.extras["by_hand"] = {"steps": steps, "reason": reason.strip(), "who": who}
    run.extras["on_by_hand"] = lambda entry: store.append_override(_client(options, "ssm"), location, entry)


@dataclass(frozen=True)
class Spec:
    """步骤表的一行。``run`` 和 ``describe`` 在 ``build`` 里与这次的选项绑在一起。"""

    id: str
    title: str
    where: str
    changes: bool
    do: Callable[[Run, Options], None] | None = None
    local: tuple[Argv, ...] = ()
    job: Body | None = None
    host: str | None = None
    wait_minutes: float = 30
    describe: Callable[[Run, Options], list[str]] | None = None
    always: bool = False
    skip: Callable[[Run, Options], str | None] | None = None
    #: 已通过的步骤跳过之前：结果还在不在（``engine.Step.verify``）。
    verify: Callable[[Run, Options], str | None] | None = None
    #: 只读的核对，不过时操作者可以带理由放行（``engine.Step.overridable``）。
    overridable: bool = False
    #: 只给 ``--plan`` 用：大致多久；会不会开始计费；要不要人。
    minutes: str = ""
    cost: str = ""
    human: str = ""


def _no_identity(run: Run, options: Options) -> str | None:
    if run.planning:
        return None
    return None if _has_service_identity(run) else "没有配置服务身份（SCL_MCP_SERVICE_IDENTITIES）"


def _keep(run: Run, options: Options) -> str | None:
    return "给了 --keep-buildhost" if options.keep_buildhost else None


# ---- serve runtime 的资源策略（两个命令共用的三步）-------------------------------------------
#
# serve 的入站是 IAM：没有资源策略时，账户里身份策略允许调用它（或者允许调用所有 runtime）的角色都调得到它。
# 策略只放行各个栈记在参数库里的调用方（/<前缀>/<环境>/serve/callers/…，1.0.11 起），别人一律显式拒绝。
# 每次部署、每次升级都重放一遍并验证：阶段二可能换掉 runtime（策略跟着没了），也可能多出一个调用方。
# 验证证明的是“别人被拒”；“调用方照常读得到”靠排在后面的冒烟和做完关口的人工确认。


def serve_policy(command: str) -> Argv:
    def argv(run: Run, options: Options) -> list[str]:
        location = options.location
        return [
            *python_tool(run, SERVE_POLICY), command,
            "--region", location.region, "--resource-prefix", location.coa_prefix, "--env", location.env,
        ]  # fmt: skip

    return argv


def _do_serve_policy_put(run: Run, options: Options) -> None:
    run.local(STEPS_BY_ID["serve-policy-put"], serve_policy("put")(run, options))
    run.state.remember(serve_policy_put_at=time.time())


def _do_serve_policy_verify(run: Run, options: Options) -> None:
    waited = time.time() - float(run.state.fact("serve_policy_put_at") or 0)
    if waited < options.settle_seconds:
        run.echo(f"放了资源策略之后至少等一分钟再验证：再等 {options.settle_seconds - waited:.0f} 秒\n")
        run.sleep(options.settle_seconds - waited)
    run.local(STEPS_BY_ID["serve-policy-verify"], serve_policy("verify")(run, options))


SPECS: tuple[Spec, ...] = (
    Spec("tag", "核对发布标签、提交和这份检出", LOCAL, False, do=_do_tag, always=True,
         describe=lambda run, options: [f"git：{run.tag} = {run.commit}，检出干净，VERSION 对得上"]),
    Spec("inputs", "从参数库读部署输入，找到两台主机，读这次要过的版本清单", STORE, False, do=_do_inputs, always=True,
         describe=lambda run, options: [
             f"ssm:GetParametersByPath {options.location.inputs}（只读；不是 String 的参数整份拒绝）",
             f"导出成 {run.env_file}（600；导出物，参数库为准）",
             "sts:GetCallerIdentity；cloudformation:DescribeStacks（构建主机栈、控制台主机栈的 InstanceId）",
         ]),
    Spec("gate-start", "关口：开始之前的一次性步骤", LOCAL, False, do=_gate("start"), describe=_describe_gate("start")),
    Spec("release", "把这次的标签和提交写进参数库，再过一遍不连云的校验", STORE, True, do=_do_release,
         describe=lambda run, options: [
             f"ssm:PutParameter {options.location.record}/release（升级记录：进行中）",
             f"ssm:PutParameter {options.location.inputs}/LPCOA_RELEASE_TAG、SCL_EXPECT_COMMIT",
             " ".join(_preflight(run, options, "validate", "--env-file", str(run.env_file), cloud=False)),
         ]),
    Spec("snapshot-before", "给账户里原有的东西和账号级共享项拍升级前的快照", LOCAL, False, do=_snapshot("before", "snapshot-before"),
         describe=lambda run, options: [" ".join(_preflight(run, options, "snapshot", "--output", str(_snapshot_path(run, "before"))))]),
    Spec("console-before", "预检：升级之前控制台一侧是健康的（Launchpad 的栈和主机状态）", LOCAL, False, overridable=True,
         local=(lambda run, options: _preflight(run, options, "post", "4b"),)),
    Spec("buildhost-start", "开构建主机并核对", LOCAL, True,
         local=(lambda run, options: _buildhost(run, options, "start"), lambda run, options: _buildhost(run, options, "verify"))),
    Spec("send-bundle", "把标签的代码包送进构建主机的制品桶", LOCAL, True, local=(_send_bundle,)),
    Spec("host-checkout", "构建主机：取代码包成一个干净的检出，核对工具链，装 COA 的依赖", BUILD_HOST, True,
         job=_host_checkout, host=BUILD_HOST, wait_minutes=45),
    Spec("host-inputs", "构建主机：从参数库读部署输入，与本机的逐字相同，再过不连云的校验", BUILD_HOST, True,
         job=_host_inputs, host=BUILD_HOST, wait_minutes=10),
    Spec("build-inputs", "构建主机：取构建输入并校验，核对文件服务", BUILD_HOST, True,
         job=_build_inputs, host=BUILD_HOST, wait_minutes=30),
    Spec("pre-3", "预检：COA 阶段一之前", LOCAL, False, overridable=True, local=(lambda run, options: _preflight(run, options, "pre", "3"),)),
    Spec("coa-diff", "构建主机：COA 的只读差异（不建变更集），列出删除和替换的行", BUILD_HOST, False,
         job=_coa_diff, host=BUILD_HOST, wait_minutes=30),
    Spec("gate-coa", "关口：读过差异；COA 部署之前的一次性步骤", LOCAL, False, do=_gate("coa"), describe=_describe_gate("coa")),
    Spec("coa-phase-1", "COA 阶段一：网络、网卡预热、身份源和入口", BUILD_HOST, True,
         job=_coa_phase(1), host=BUILD_HOST, wait_minutes=90),
    Spec("protect-1", "打开身份源数据的删除保护并读回（只开不关）", LOCAL, True,
         local=(lambda run, options: _protect(run, options, "--phase", "1"),)),
    Spec("post-3", "预检：COA 阶段一之后", LOCAL, False, overridable=True, local=(lambda run, options: _preflight(run, options, "post", "3"),)),
    Spec("service-pin-check", "只读核对：控制项里开放的数据域读得懂", LOCAL, False, skip=_no_identity,
         local=(_wiring("check-namespaces"),),
         describe=lambda run, options: [
             "开放哪些数据域是在控制台的数据域页面上定的（一个都没开放也是正常状态），这里不拿它和部署输入比；结果里列出现在开放的是哪些、最后一次是谁在何时改的",
         ]),
    Spec("pre-5c", "预检：带服务身份的阶段二之前", LOCAL, False, overridable=True, skip=_no_identity,
         local=(lambda run, options: _preflight(run, options, "pre", "5c"),)),
    Spec("coa-phase-2", "COA 阶段二：全部的栈", BUILD_HOST, True, job=_coa_phase(2), host=BUILD_HOST, wait_minutes=240),
    Spec("protect-2", "打开每张表、图数据库集群、身份源数据库的删除保护并读回（只开不关）", LOCAL, True,
         local=(lambda run, options: _protect(run, options),)),
    Spec("post-5c", "预检：带服务身份的阶段二之后（专用 runtime、保护设置的读回）", LOCAL, False, overridable=True, skip=_no_identity,
         local=(lambda run, options: _preflight(run, options, "post", "5c"),)),
    Spec("post-4a", "预检：COA 阶段二之后（服务都在、保护设置的读回）", LOCAL, False, overridable=True,
         local=(lambda run, options: _preflight(run, options, "post", "4a"),)),
    # serve 的资源策略：排在阶段二之后（调用方是这一版的栈记下来的）、控制台更新和读数据的冒烟之前（冒烟证明调用方照常读得到）。
    Spec("serve-policy-put", "serve runtime 的资源策略：只放行各个栈记下来的调用方（入口、数据层函数、MCP 的各个 runtime）", LOCAL, True,
         do=_do_serve_policy_put, describe=lambda run, options: [" ".join(serve_policy("put")(run, options))]),
    Spec("serve-policy-verify", "等一分钟，验证 serve 的资源策略确实挡住了别人", LOCAL, False, do=_do_serve_policy_verify,
         describe=lambda run, options: [" ".join(serve_policy("verify")(run, options))]),
    Spec("serve-policy-show", "把 serve 的资源策略和记下来的调用方打出来存档", LOCAL, False, local=(serve_policy("show"),)),
    Spec("gate-console", "关口：控制台主机更新之前的一次性步骤", LOCAL, False, do=_gate("console"), describe=_describe_gate("console")),
    Spec("console-plan", "控制台主机：取回标签，把新版更新脚本取到检出之外并核对，只演练", CONSOLE_HOST, True,
         job=_console_plan, host=CONSOLE_HOST, wait_minutes=45),
    Spec("console-update", "控制台主机：更新到这个标签（代码、依赖、前端、三个 CDK 栈、迁移、重启）", CONSOLE_HOST, True,
         job=_console_update, host=CONSOLE_HOST, wait_minutes=90),
    Spec("console-health", "控制台主机：健康检查里的版本和正在运行的提交", CONSOLE_HOST, False, overridable=True,
         job=_console_health, host=CONSOLE_HOST, wait_minutes=5,
         describe=lambda run, options: [
             f"curl {options.console_host.health_url}：status 是 ok，version 是 {_version(run.tag)}，build.sha 是 {run.commit}"]),
    Spec("post-4b", "预检：Launchpad 的栈和主机状态", LOCAL, False, overridable=True,
         local=(lambda run, options: _preflight(run, options, "post", "4b"),)),
    Spec("interceptor-plan", "控制台主机：给网关挂拦截器的演练（什么都不改）", CONSOLE_HOST, False, skip=_no_identity,
         job=_interceptor(), host=CONSOLE_HOST, wait_minutes=10, describe=_describe_interceptor),
    Spec("interceptor-attach", "控制台主机：给网关挂上拦截器并读回（密封钥、网关包、UpdateGateway）；已经挂着时什么也不改", CONSOLE_HOST, True,
         skip=_no_identity, job=_interceptor("--apply"), host=CONSOLE_HOST, wait_minutes=15),
    Spec("interceptor-check", "控制台主机：只读核对密封路是完整的——挂着、函数是这一版的代码并配着数据目标、密封钥已列进网关包、数据目标指向专用 runtime",
         CONSOLE_HOST, False, skip=_no_identity, job=_interceptor_check, host=CONSOLE_HOST, wait_minutes=10),
    Spec("interceptor-smoke", "以测试账户本人经控制台读一次数据，确认走的是密封路（输入里没有测试账户时不做，并说明）", LOCAL, True, skip=_no_identity,
         do=_do_interceptor_smoke),
    Spec("wiring-precheck", "接线的只读核对：资源策略、网关角色、目标都还是升级前的样子", LOCAL, False, skip=_no_identity,
         local=(_wiring("precheck"),)),
    Spec("snapshot-after", "再拍一张快照，与升级前的比对（别的环境自己的变化只记下来）", LOCAL, False, overridable=True,
         do=compare_with_before("after", "snapshot-after", "升级"), describe=describe_compare("after")),
    Spec("user-token-form", USER_TOKEN_FORM_TITLE, LOCAL, True, skip=_no_identity, local=USER_TOKEN_FORM),
    Spec("gate-finish", "关口：做完之后的一次性步骤", LOCAL, False, do=_gate("finish"), describe=_describe_gate("finish")),
    Spec("record", "在参数库里记下这次升级完成", STORE, True, do=_do_finish_record,
         describe=lambda run, options: [f"ssm:PutParameter {options.location.record}/release（升级记录：完成）"]),
    Spec("buildhost-stop", "关构建主机", LOCAL, True, skip=_keep, local=(lambda run, options: _buildhost(run, options, "stop"),)),
)  # fmt: skip

STEPS_BY_ID: dict[str, Step] = {}


def build(options: Options, specs: tuple[Spec, ...] | None = None) -> list[Step]:
    """把步骤表（不给就是升级的那一张）与这次的选项绑在一起。"""
    steps: list[Step] = []
    for spec in SPECS if specs is None else specs:
        steps.append(_bind(spec, options))
    STEPS_BY_ID.clear()
    STEPS_BY_ID.update({step.id: step for step in steps})
    return steps


def _bind(spec: Spec, options: Options) -> Step:
    def run_step(run: Run) -> None:
        step = STEPS_BY_ID[spec.id]
        if spec.do is not None:
            spec.do(run, options)
        for argv in spec.local:
            run.local(step, argv(run, options))
        if spec.job is not None and spec.host is not None:
            run.remote_job(step, spec.host, spec.job(run, options), wait_minutes=spec.wait_minutes)

    def describe(run: Run) -> list[str]:
        lines: list[str] = []
        if spec.describe is not None:
            lines += spec.describe(run, options)
        lines += [" ".join(argv(run, options)) for argv in spec.local]
        if spec.job is not None and spec.describe is None:
            lines += [line for line in spec.job(run, options).splitlines() if line and line != "set -euo pipefail"]
        return lines

    def skip(run: Run) -> str | None:
        return spec.skip(run, options) if spec.skip is not None else None

    def verify(run: Run) -> str | None:
        return spec.verify(run, options) if spec.verify is not None else None

    if spec.overridable and spec.changes:
        raise AssertionError(f"{spec.id}：会改东西的步骤不能放行")
    return Step(spec.id, spec.title, spec.where, spec.changes, run_step, describe, spec.always, skip, verify, spec.overridable)
