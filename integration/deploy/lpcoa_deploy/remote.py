"""主机上的作业：经 Systems Manager 的命令通道启动、查看，日志分块取回本机。

为什么不是"一条命令等到底"：阶段二要跑一个多小时，命令通道的一次调用既等不了那么久，输出也只留
24000 个字符。所以每个远端步骤都是主机上的一个**作业**——一个目录，里面是脚本、日志、退出码、进程号：

    <作业根>/<作业名>/run.sh   要跑的脚本（bash）
    <作业根>/<作业名>/log      它的全部输出
    <作业根>/<作业名>/pid      包着它的那个进程
    <作业根>/<作业名>/rc       它的退出码；有这个文件就是跑完了

权限的约定：作业目录是 700，里面这四个文件是 600（脚本和日志里有主机上的路径和部署输入的名字，不给别人读）；
作业**要跑的命令**在 umask 022 下执行——它取出的检出、构建的制品要给容器里的非 root 用户和 Lambda 读。
启动脚本自己用 077 建目录和文件，``run.sh`` 的第一行把 umask 设回 022（见 ``start_script``）。

启动只做一次：目录里已经有 ``pid`` 或 ``rc`` 就不再启动（同一个作业名不会跑第二遍）。之后每次查看都是
一条很短的命令：报告状态，并把日志从上次取到的位置起的一段（base64）带回来。

命令通道把文本交给 ``/bin/sh``（Ubuntu 上是 dash），所以发出去的每一条都是 ``bash -c '…'``；
通道自己报的成功失败不作数，作数的是主机上的 ``rc`` 文件。
"""

from __future__ import annotations

import base64
import codecs
import re
import shlex
import time
from dataclasses import dataclass
from typing import Any, Callable

JOB_ROOT = "/var/lib/lpcoa-deploy/jobs"
#: 一次取回的日志字节数：base64 之后不到 22000 个字符，在命令通道 24000 个字符的上限之内。
CHUNK = 16384
#: 作业的命令看到的 umask；``run.sh`` 的第一行。
JOB_UMASK_LINE = "umask 022\n"
_JOB_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_STATUS = re.compile(r"^state=(started|exists|running|done|lost|absent) rc=(-|\d+) size=(\d+)\s*$")
_WAITING = frozenset({"Pending", "InProgress", "Delayed"})


class RemoteError(Exception):
    """命令通道本身出了问题（发不出去、主机不在线、应答看不懂）。不是作业失败。"""


@dataclass(frozen=True)
class CommandResult:
    status: str
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class JobView:
    state: str  # running / done / lost / absent
    exit_code: int | None
    size: int
    chunk: bytes


def start_script(job_root: str, name: str, body: str, *, login: bool) -> str:
    """启动一个作业的脚本。``login`` 时作业以登录 shell 跑（与 ``sudo -i`` 之后手工跑一样读 /etc/profile.d）。"""
    if not _JOB_NAME.fullmatch(name):
        raise RemoteError(f"作业名不合法：{name!r}")
    # 077 只管作业目录和里面的文件。作业的命令不能继承它：077 下取出的检出全是 600，镜像构建时容器里的
    # 非 root 用户读不了，打进 Lambda 包的文件运行时读不了。放在 run.sh 的第一行而不是包装里：登录 shell
    # 先读 /etc/profile.d，那里设的 umask（加固过的主机常见 027）也不能留给作业。
    encoded = base64.b64encode((JOB_UMASK_LINE + body).encode("utf-8")).decode("ascii")
    shell = "bash -l" if login else "bash"
    wrapper = f'echo $$ > "$1/pid"; {shell} "$1/run.sh" > "$1/log" 2>&1; echo $? > "$1/rc.tmp"; mv "$1/rc.tmp" "$1/rc"'
    return "\n".join(
        [
            "set -eu",
            "umask 077",  # 这条启动脚本和包装建出来的东西：作业目录 700，run.sh / log / pid / rc 600
            f"job={shlex.quote(job_root.rstrip('/') + '/' + name)}",
            'mkdir -p "$job"',
            'if [ -e "$job/rc" ] || [ -e "$job/pid" ]; then echo "state=exists rc=- size=0"; exit 0; fi',
            f'printf %s {shlex.quote(encoded)} | base64 -d > "$job/run.sh"',
            "export HOME=${HOME:-/root}",
            f'nohup setsid bash -c {shlex.quote(wrapper)} lpcoa-job "$job" </dev/null >/dev/null 2>&1 &',
            'n=0; while [ ! -e "$job/pid" ] && [ "$n" -lt 50 ]; do sleep 0.1; n=$((n+1)); done',
            '[ -e "$job/pid" ] || { echo "the job did not start" >&2; exit 1; }',
            'echo "state=started rc=- size=0"',
        ]
    )


def view_script(job_root: str, name: str, offset: int) -> str:
    """查看一个作业：第一行是状态，第二行是日志从 ``offset`` 起的一段（base64）。只读。"""
    if not _JOB_NAME.fullmatch(name):
        raise RemoteError(f"作业名不合法：{name!r}")
    return "\n".join(
        [
            f"job={shlex.quote(job_root.rstrip('/') + '/' + name)}",
            'if [ ! -d "$job" ]; then echo "state=absent rc=- size=0"; exit 0; fi',
            # 进程号文件刚建出来、还没写进内容的那一瞬间不算"不在了"：下面会等两秒再看一次。
            'alive() { pid=$(cat "$job/pid" 2>/dev/null || true); [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; }',
            # 先看退出码，再看进程，再看一次退出码：作业可能正好在前两次查看之间结束。
            'look() { if [ -e "$job/rc" ]; then echo done; elif alive; then echo running; elif [ -e "$job/rc" ]; then echo done; else echo lost; fi; }',
            'state=$(look); if [ "$state" = lost ]; then sleep 2; state=$(look); fi',
            'size=$(stat -c %s "$job/log" 2>/dev/null || echo 0)',
            'if [ "$state" = done ]; then echo "state=done rc=$(cat "$job/rc") size=$size"; else echo "state=$state rc=- size=$size"; fi',
            f'tail -c +{int(offset) + 1} "$job/log" 2>/dev/null | head -c {CHUNK} | base64 -w0; echo',
        ]
    )


class Channel:
    """一台主机的命令通道。``client`` 是 ssm 客户端（或测试里的桩）。"""

    def __init__(
        self,
        client: Any,
        instance_id: str,
        *,
        job_root: str = JOB_ROOT,
        login: bool = True,
        sleep: Callable[[float], None] = time.sleep,
        command_wait: float = 180.0,
        command_poll: float = 2.0,
    ) -> None:
        self._client = client
        self.instance_id = instance_id
        self.job_root = job_root
        self.login = login
        self._sleep = sleep
        self._command_wait = command_wait
        self._command_poll = command_poll

    def command(self, script: str, *, comment: str) -> CommandResult:
        """发一条短命令并等它结束。"""
        try:
            sent = self._client.send_command(
                InstanceIds=[self.instance_id],
                DocumentName="AWS-RunShellScript",
                Comment=comment[:100],
                Parameters={"commands": ["bash -c " + shlex.quote(script)], "executionTimeout": ["120"]},
            )
            command_id = sent["Command"]["CommandId"]
        except Exception as error:  # noqa: BLE001 - botocore 的错误类型不在这里导入
            raise RemoteError(f"命令发不到主机 {self.instance_id}：{_brief(error)}") from error
        waited = 0.0
        while True:
            try:
                answer = self._client.get_command_invocation(CommandId=command_id, InstanceId=self.instance_id)
            except Exception as error:  # noqa: BLE001
                if "InvocationDoesNotExist" not in _brief(error):
                    raise RemoteError(f"读不到命令 {command_id} 的结果：{_brief(error)}") from error
                answer = {"Status": "Pending"}
            status = str(answer.get("Status", ""))
            if status not in _WAITING:
                return CommandResult(
                    status=status,
                    exit_code=int(answer.get("ResponseCode", -1)),
                    stdout=str(answer.get("StandardOutputContent", "")),
                    stderr=str(answer.get("StandardErrorContent", "")),
                )
            if waited >= self._command_wait:
                raise RemoteError(f"命令 {command_id} 等了 {int(waited)} 秒还没有结果（主机在线吗）")
            self._sleep(self._command_poll)
            waited += self._command_poll

    def _status(self, result: CommandResult, what: str) -> tuple[str, int | None, int, str]:
        lines = result.stdout.splitlines()
        match = _STATUS.match(lines[0]) if lines else None
        if result.status != "Success" or match is None:
            raise RemoteError(
                f"{what}没有得到预期的应答（通道状态 {result.status}，退出码 {result.exit_code}）：\n"
                f"{result.stdout}{result.stderr}"
            )
        code = None if match.group(2) == "-" else int(match.group(2))
        return match.group(1), code, int(match.group(3)), (lines[1] if len(lines) > 1 else "")

    def start(self, name: str, body: str) -> str:
        """启动作业。返回 ``started``，或者 ``exists``（这个名字的作业已经在主机上，没有再启动）。"""
        result = self.command(start_script(self.job_root, name, body, login=self.login), comment=f"lpcoa-deploy start {name}")
        return self._status(result, f"启动作业 {name} ")[0]

    def view(self, name: str, offset: int) -> JobView:
        result = self.command(view_script(self.job_root, name, offset), comment=f"lpcoa-deploy view {name}")
        state, code, size, encoded = self._status(result, f"查看作业 {name} ")
        try:
            chunk = base64.b64decode(encoded, validate=True) if encoded else b""
        except ValueError as error:
            raise RemoteError(f"作业 {name} 的日志片段不是 base64：{error}") from error
        return JobView(state=state, exit_code=code, size=size, chunk=chunk)


@dataclass(frozen=True)
class JobOutcome:
    state: str  # done / lost / absent / running（等不下去了，作业还在跑）
    exit_code: int | None
    log_bytes: int


def follow(
    channel: Channel,
    name: str,
    *,
    sink: Callable[[bytes], None],
    offset: int = 0,
    wait_seconds: float,
    poll_seconds: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
) -> JobOutcome:
    """跟一个作业直到它结束，把日志从 ``offset`` 起原样交给 ``sink``。

    作业还在跑、已经等了 ``wait_seconds`` 就返回 ``running``——**不动那个作业**，下次接着跟。
    """
    waited = 0.0
    pause = min(2.0, poll_seconds)
    while True:
        view = channel.view(name, offset)
        if view.chunk:
            sink(view.chunk)
            offset += len(view.chunk)
        if offset < view.size and view.chunk:
            continue  # 日志还有没取回的，接着取，不等
        if view.state in ("done", "lost", "absent"):
            return JobOutcome(view.state, view.exit_code, offset)
        if waited >= wait_seconds:
            return JobOutcome("running", None, offset)
        sleep(pause)
        waited += pause
        pause = min(poll_seconds, pause * 2)


class LogSink:
    """把取回的日志字节原样写进本机的文件，同时解成文字打到屏幕上。"""

    def __init__(self, path: Any, echo: Callable[[str], None]) -> None:
        self._path = path
        self._echo = echo
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def __call__(self, chunk: bytes) -> None:
        with open(self._path, "ab") as handle:
            handle.write(chunk)
        text = self._decoder.decode(chunk)
        if text:
            self._echo(text)


def _brief(error: Exception) -> str:
    details = getattr(error, "response", None)
    if isinstance(details, dict):
        failure = details.get("Error") or {}
        return f"{failure.get('Code', type(error).__name__)}: {failure.get('Message', '')}"
    return f"{type(error).__name__}: {error}"
