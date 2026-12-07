"""按顺序做一串步骤：做过的跳过，失败就停，下层工具的输出原样打出并存一份。

这里没有任何"自动处理失败"的逻辑：不重试、不回滚、不解除保护。一步失败，命令以非零退出，状态文件
记着停在哪；人看过原因、处理完，再跑同一条命令，从失败的那一步接着做。
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import remote, state as state_module
from .state import State

LOCAL = "本机"
STORE = "参数库"
BUILD_HOST = "构建主机"
CONSOLE_HOST = "控制台主机"


#: 预检等下层工具的约定：1 是“核对了、有没过的”，2 是拒绝运行（输入不对），3 是调用出错。后两种不是核对的结论。
TOOL_ERROR_CODES = (2, 3)


class StepFailed(Exception):  # noqa: N818 - 失败是一种结果
    """这一步没过。``exit_code`` 是下层工具的退出码（有的话）。"""

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class StepSkipped(Exception):  # noqa: N818 - 跳过是一种结果
    """这一步这次做不了、也不必停：做它要的东西没有给。记为“跳过”，不记为通过；命令接着往下做，汇总里列出来。"""


class StepWaiting(Exception):  # noqa: N818
    """这一步的作业还在主机上跑，本次不再等。步骤保持"进行中"，下次接着跟。"""


@dataclass
class Step:
    id: str
    title: str
    where: str
    changes: bool
    run: Callable[["Run"], None]
    #: 这一步会发出的命令（演练时打印）。
    describe: Callable[["Run"], list[str]] = field(default=lambda run: [])
    #: 每次运行都做（不看状态文件）：只读的、后面的步骤要用它读到的值。
    always: bool = False
    #: 不做的条件（比如没有配置服务身份时不做 5c 的检查）。
    skip: Callable[["Run"], str | None] = field(default=lambda run: None)
    #: 状态文件记着"已通过"的步骤，跳过之前核对它的结果还在不在。还在返回 ``None``；
    #: 不在了返回一句话（缺的是什么），这一步重做。
    verify: Callable[["Run"], str | None] = field(default=lambda run: None)
    #: 只读的核对：不过时，操作者看过之后可以带理由放行（``Run.extras["override"]``）。会改东西的步骤永远是 False。
    overridable: bool = False


@dataclass
class Run:
    """一次运行里各步共用的东西。"""

    repo: Path
    work: Path
    tag: str
    commit: str
    state: State
    echo: Callable[[str], None]
    environment: dict[str, str]
    planning: bool = False
    #: 部署输入（参数库里读到的）。演练时是空的，``value`` 返回占位符。
    values: dict[str, str] = field(default_factory=dict)
    channels: dict[str, remote.Channel] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)
    sleep: Callable[[float], None] = field(default=lambda seconds: None)
    poll_seconds: float = 30.0
    #: 一台主机的命令通道还没有时怎么建（从零部署：主机是中途才建出来的）。
    connect: Callable[["Run", str], remote.Channel] | None = None

    # ---- 值 ----

    def value(self, name: str) -> str:
        if name in self.values:
            return self.values[name]
        if self.planning:
            return f"<{name}>"
        raise StepFailed(f"部署输入里没有 {name}")

    def fact(self, name: str) -> str:
        found = self.state.fact(name)
        if found is None:
            if self.planning:
                return f"<{name}>"
            raise StepFailed(f"状态文件里没有记下 {name}（前面的步骤没有做完）")
        return str(found)

    # ---- 文件 ----

    @property
    def env_file(self) -> Path:
        return self.work / f"inputs-{self.tag}.env"

    def log_path(self, step_id: str) -> Path:
        directory = self.work / "logs" / self.tag
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / f"{step_id}.log"
        if not path.exists():
            # 日志里有地址和带账号的 ARN（没有密钥）：只有属主能读。
            os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT, 0o600))
        return path

    # ---- 本机上的下层工具 ----

    def local(self, step: Step, argv: list[str], *, cwd: Path | None = None, check: bool = True) -> int:
        """跑一个下层工具：输出原样打到屏幕并追加进这一步的日志；退出码不是 0 就是这一步失败。

        ``check=False`` 时不把非零退出码当失败，返回它：给"下层工具说不过、由这一步再判断"的地方用。
        """
        log = self.log_path(step.id)
        self.echo(f"$ {' '.join(argv)}\n")
        with open(log, "ab") as handle:
            handle.write(f"$ {' '.join(argv)}\n".encode("utf-8"))
            handle.flush()
            try:
                process = subprocess.Popen(  # noqa: S603 - 下层工具的路径来自本仓库的检出
                    argv, cwd=str(cwd or self.repo), env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
                )
            except OSError as error:
                raise StepFailed(f"启动不了 {argv[0]}：{error}") from error
            assert process.stdout is not None  # noqa: S101
            for raw in iter(process.stdout.readline, b""):
                handle.write(raw)
                self.echo(raw.decode("utf-8", errors="replace"))
            code = process.wait()
        if code != 0 and check:
            raise StepFailed(f"{argv[0]} 退出码 {code}；全部输出在 {log}", exit_code=code)
        return code

    # ---- 主机上的作业 ----

    def channel(self, host: str) -> remote.Channel:
        if host not in self.channels:
            if self.connect is None:
                raise StepFailed(f"还没有{host}的命令通道（前面的步骤没有做完）")
            self.channels[host] = self.connect(self, host)
        return self.channels[host]

    def remote_start(self, step: Step, target: str, host: str, body: str, *, watch_seconds: float = 0.0) -> None:
        """现在就在主机上启动 ``target`` 那一步的作业，不等它跑完；``step`` 是做这件事的那一步。

        ``target`` 那一步轮到的时候认领这个作业接着跟（``remote_job``）；中间可以去做本机上的别的步骤。
        名字先记进状态文件再启动，重跑时用同一个名字，主机上的启动脚本保证同名的作业不跑第二遍。

        ``watch_seconds``：启动之后先跟这么久。作业在这段时间里就失败了（开头的一串检查没过），是 ``step`` 失败——
        不等别的步骤都做完才发现；``step`` 重做时另起一个新的作业。到时间还在跑就放下它，往下做。
        """
        jobs = self.state.data.setdefault("prestarted", {})
        job = jobs.get(target)
        if job is not None and job["adopted"]:
            return
        if job is None or job.get("failed"):
            attempt = self.state.step(step.id)["attempts"]
            job = {"name": f"{self.tag}-{self.fact('run_id')}-{target}-early{attempt}", "host": host, "started": False, "adopted": False, "offset": 0}
            jobs[target] = job
            self.state.save()
        write = remote.LogSink(self.log_path(target), self.echo)

        def sink(chunk: bytes) -> None:
            write(chunk)
            job["offset"] += len(chunk)

        outcome = None
        try:
            channel = self.channel(host)
            started = channel.start(job["name"], body)
            job["started"] = True
            self.state.save()
            self.echo(f"[{host}] 作业 {job['name']}：{'已启动' if started == 'started' else '已经在主机上'}\n")
            if watch_seconds > 0:
                outcome = remote.follow(
                    channel, job["name"], sink=sink, offset=job["offset"],
                    wait_seconds=watch_seconds, poll_seconds=self.poll_seconds, sleep=self.sleep,
                )  # fmt: skip
        except remote.RemoteError as error:
            raise StepWaiting(f"{host}的命令通道出错，作业 {job['name']} 的状态不知道：{error}\n再跑一次本命令") from error
        finally:
            self.state.save()
        if outcome is not None and not (outcome.state == "running" or (outcome.state == "done" and outcome.exit_code == 0)):
            job["failed"] = True
            self.state.save()
            raise StepFailed(
                f"{host}上的作业 {job['name']} 刚启动就结束了（{outcome.state}，退出码 {outcome.exit_code}）；输出在 {self.log_path(target)}。"
                "后面的步骤还没有开始",
                exit_code=outcome.exit_code,
            )
        self.echo(f"[{host}] 作业 {job['name']} 过了开头，还在跑；先做后面的步骤，轮到 {target} 时接着跟\n")

    def remote_job(self, step: Step, host: str, body: str, *, wait_minutes: float) -> None:
        """在主机上把 ``body`` 当作一个作业跑完。同一次尝试只启动一次；上次没等完的接着跟。"""
        record = self.state.step(step.id)
        job = record.get("job")
        try:
            channel = self.channel(host)
        except (StepFailed, remote.RemoteError) as error:
            if job is not None and job.get("started"):
                # 这一步的作业已经在主机上：通道这一下没开起来（主机还没在线、一次限流）不等于作业失败。
                # 记了失败，下次就会在它旁边另起一个同样的作业。
                raise StepWaiting(f"{host}的命令通道没有开起来，作业 {job['name']} 的状态不知道：{error}\n再跑一次本命令接着跟") from error
            raise
        if job is None:
            early = self.state.data.get("prestarted", {}).get(step.id)
            if early and early["started"] and not early["adopted"] and not early.get("failed"):
                # 这一步的作业早先已经启动（remote_start）：认领它，只认领一次；它失败之后的重做是新的作业。
                early["adopted"] = True
                job = {"name": early["name"], "offset": early.get("offset", 0), "host": host, "started": True}
            else:
                job = {"name": f"{self.tag}-{self.fact('run_id')}-{step.id}-{record['attempts']}", "offset": 0, "host": host, "started": False}
            record["job"] = job
            self.state.save()  # 先记下名字再启动：中途断了，下次用同一个名字去认领，不会跑第二遍
        log = self.log_path(step.id)
        write = remote.LogSink(log, self.echo)

        def sink(chunk: bytes) -> None:
            write(chunk)
            job["offset"] += len(chunk)

        try:
            if not job["started"]:
                # 启动脚本自己是"只启动一次"的：上次命令发出去了、应答没收到，这里再发也不会跑第二遍。
                started = channel.start(job["name"], body)
                job["started"] = True
                self.state.save()
                self.echo(f"[{host}] 作业 {job['name']}：{'已启动' if started == 'started' else '已经在主机上，接着跟'}\n")
            else:
                self.echo(f"[{host}] 接着跟作业 {job['name']}（日志已取回 {job['offset']} 字节）\n")
            outcome = remote.follow(
                channel, job["name"], sink=sink, offset=job["offset"],
                wait_seconds=wait_minutes * 60, poll_seconds=self.poll_seconds, sleep=self.sleep,
            )  # fmt: skip
        except remote.RemoteError as error:
            # 通道出了问题不等于作业失败：作业也许正在跑。不记失败（记了失败，下次就会另起一个作业）。
            raise StepWaiting(f"{host}的命令通道出错，作业 {job['name']} 的状态不知道：{error}\n再跑一次本命令接着跟") from error
        finally:
            self.state.save()
        where = f"{channel.job_root}/{job['name']}"
        if outcome.state == "running":
            raise StepWaiting(f"{host}上的作业 {job['name']} 等了 {wait_minutes:g} 分钟还在跑。没有动它；再跑一次本命令接着等")
        if outcome.state == "done" and outcome.exit_code == 0:
            return
        if outcome.state == "done":
            raise StepFailed(
                f"{host}上的作业 {job['name']} 退出码 {outcome.exit_code}；输出在 {log}，主机上在 {where}/log",
                exit_code=outcome.exit_code,
            )
        record["lost"] = True
        raise StepFailed(
            f"{host}上的作业 {job['name']} 没有留下退出码（{outcome.state}）：进程不在了，或者作业目录不在了。"
            f"它做到哪一步、它起的进程还在不在，要到主机上看（{where}/log）。"
            f"看清之后要重做这一步，重跑时加 --retry-lost {step.id}"
        )


def _difference(run: Run, step: Step, failure: Exception, limit: int = 1500) -> str:
    """放行时记下的"当时不过的是什么"：失败的那句话，加这一步日志的末尾（下层工具说的差异在那里）。"""
    try:
        tail = run.log_path(step.id).read_bytes()[-limit:].decode("utf-8", errors="replace")
    except OSError:
        tail = ""
    return f"{failure}\n{tail}".strip()[: limit + 400]


def python_tool(run: Run, relative: str) -> list[str]:
    """用跑本工具的同一个解释器去跑仓库里的一个 Python 下层工具。"""
    return [sys.executable, str(run.repo / relative)]


def lower_environment(profile: str | None, region: str) -> dict[str, str]:
    """下层工具看到的环境：操作者自己的环境，加上凭证的配置名和区域。"""
    environment = dict(os.environ)
    if profile:
        environment["AWS_PROFILE"] = profile
    environment["AWS_REGION"] = environment["AWS_DEFAULT_REGION"] = region
    return environment


def execute(run: Run, steps: list[Step]) -> int:
    """按顺序做。返回 0（全部通过）、1（某一步没过或还在等）。"""
    total = len(steps)
    for number, step in enumerate(steps, start=1):
        label = f"[{number}/{total}] {step.id}（{step.where}）{step.title}"
        reason = step.skip(run)
        if reason:
            run.echo(f"{label}：不做——{reason}\n")
            continue
        if run.state.status(step.id) == state_module.PASSED and not step.always:
            try:
                gone = step.verify(run)
            except (StepFailed, remote.RemoteError) as failure:
                run.echo(f"{label}：状态文件记着已通过，核对它的结果时停下——{failure}\n没有往下做。\n")
                return 1
            if not gone:
                run.echo(f"{label}：已通过，跳过\n")
                continue
            run.echo(f"{label}：状态文件记着已通过，但它的结果不在了（{gone}）。这一步重做\n")
        by_hand = run.extras.get("by_hand")
        if by_hand and step.id in by_hand["steps"]:
            # 这一步由人手工做完了（工具自己做不了的那一次）：不执行，记下是谁、为什么；它后面的核对照常做。
            try:
                gone = step.verify(run)
            except (StepFailed, remote.RemoteError) as failure:
                run.echo(f"{label}：--done-by-hand 说它已经由人做完，核对它的结果时停下——{failure}\n没有记为完成，没有往下做。\n")
                return 1
            if gone:
                run.echo(f"{label}：--done-by-hand 说它已经由人做完，但它的结果不在（{gone}）。没有记为完成，没有往下做。\n")
                return 1
            entry = {"kind": "done-by-hand", "step": step.id, "at": state_module.now(), "who": by_hand["who"], "reason": by_hand["reason"]}
            run.state.by_hand(step.id, entry)
            recorder, where = run.extras.get("on_by_hand"), "状态文件和部署记录"
            try:
                if recorder is not None:
                    recorder(entry)
            except Exception as error:  # noqa: BLE001 - 已经记在状态文件里并且生效：部署记录写不进要说清，不能让命令崩在这里
                entry["not_in_the_deployment_record"] = str(error)[:300]
                run.state.save()
                where = f"状态文件（参数库里的部署记录没有写进去：{error}；这一条只在状态文件里有）"
            run.echo(
                f"{label}：没有执行——按 --done-by-hand 记为已由人手工完成（{by_hand['who']}：{by_hand['reason']}）。"
                f"已记进{where}；它后面的核对照常做。\n"
            )
            continue
        previous = run.state.status(step.id)
        if run.state.step(step.id).get("lost") and step.id not in run.extras.get("retry_lost", ()):
            run.echo(
                f"{label}：上次这一步的作业没有留下退出码。先到主机上看清它做到哪了；"
                f"确认可以重做，再加 --retry-lost {step.id}\n"
            )
            return 1
        if previous == state_module.FAILED:
            run.echo(f"{label}：上次在这一步失败，这次重做\n")
        elif previous != state_module.PASSED or step.always:
            run.echo(f"{label}\n")
        run.state.begin(step.id)
        try:
            step.run(run)
        except StepWaiting as waiting:
            run.echo(f"\n还在进行：{waiting}\n")
            return 1
        except StepSkipped as skipped:
            run.state.skipped(step.id, str(skipped))
            run.echo(f"\n第 {number} 步 {step.id} 跳过，没有做（不记为通过）：{skipped}\n")
            continue
        except (StepFailed, remote.RemoteError) as failure:
            code = getattr(failure, "exit_code", None)
            wanted = run.extras.get("override")
            broken = code in TOOL_ERROR_CODES  # 下层工具自己出了错（凭证过期、调用报错），不是“核对了、不过”
            if wanted and wanted["step"] == step.id and step.overridable and isinstance(failure, StepFailed) and broken:
                run.echo(f"\n{step.id} 这次不是核对不过，是工具自己出了错（退出码 {code}）：不能放行。先解决它，再跑。\n")
            if wanted and wanted["step"] == step.id and step.overridable and isinstance(failure, StepFailed) and not broken:
                # 只读的核对没过，操作者看过、带着理由放行：记下谁、什么时候、为什么、当时不过的是什么，然后往下做。
                entry = {
                    "step": step.id, "at": state_module.now(), "who": wanted["who"], "reason": wanted["reason"],
                    "difference": _difference(run, step, failure),
                }  # fmt: skip
                run.state.override(step.id, entry)
                recorder, where = run.extras.get("on_override"), "状态文件和部署记录"
                try:
                    if recorder is not None:
                        recorder(entry)
                except Exception as error:  # noqa: BLE001 - 放行已经记在状态文件里并且生效：部署记录写不进要说清，不能让命令崩在这里
                    entry["not_in_the_deployment_record"] = str(error)[:300]
                    run.state.save()
                    where = f"状态文件（参数库里的部署记录没有写进去：{error}；这一条只在状态文件里有）"
                run.echo(
                    f"\n第 {number} 步 {step.id} 没有通过：{failure}\n"
                    f"按 --override 放行（{wanted['who']}：{wanted['reason']}）。已记进{where}，接着往下做。\n"
                )
                continue
            run.state.finish(step.id, passed=False, exit_code=code, message=str(failure))
            run.echo(
                f"\n停在第 {number} 步 {step.id}：{failure}\n"
                "没有重试，没有回滚，没有改动任何保护设置。处理完原因之后再跑同一条命令，会从这一步接着做。\n"
            )
            if step.overridable and not broken:
                run.echo(
                    "这一步是只读的核对。看过它说的、认为是核对本身判断错了或者不是这次部署造成的：重跑时加 "
                    f"--override {step.id} --reason <理由>（会记下来）。\n"
                )
            if step.id in run.extras.get("by_hand_steps", ()):
                run.echo(
                    "这一步如果工具做不了、只能由人照它的命令手工做完：做完之后重跑时加 "
                    f"--done-by-hand {step.id} --reason <做了什么、为什么>（会记下来；这一步不再执行，它后面的核对照常做）。\n"
                )
            return 1
        run.state.finish(step.id, passed=True)
    return 0


def plan(run: Run, steps: list[Step]) -> None:
    """只列出要做什么，一条命令都不发。"""
    for number, step in enumerate(steps, start=1):
        kind = "会改动" if step.changes else "只读"
        run.echo(f"[{number}/{len(steps)}] {step.id}（{step.where}，{kind}）{step.title}\n")
        for line in step.describe(run):
            run.echo(f"      {line}\n")
