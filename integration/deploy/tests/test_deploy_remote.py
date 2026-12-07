"""主机上的作业：启动一次、跟到结束、日志原样取回。命令文本由本机的 /bin/sh 真跑（deploy_fakes.Account）。"""

from __future__ import annotations

import os
import pathlib
import signal
import stat
import time
from typing import Any

import pytest
from lpcoa_deploy import remote


@pytest.fixture
def channel(account: Any, tmp_path: pathlib.Path) -> remote.Channel:
    client = account.clients_for(profile=None, region="cn-northwest-1")("ssm")
    return remote.Channel(client, "i-0bbbbccccddddeeee", job_root=str(tmp_path / "jobs"), login=False, sleep=lambda seconds: time.sleep(0.01))


def _follow(channel: remote.Channel, name: str, *, wait: float = 20, offset: int = 0) -> tuple[remote.JobOutcome, bytes]:
    got: list[bytes] = []
    outcome = remote.follow(channel, name, sink=got.append, offset=offset, wait_seconds=wait, poll_seconds=0.05, sleep=time.sleep)
    return outcome, b"".join(got)


def test_a_job_runs_once_and_its_exit_status_and_output_come_back(channel: remote.Channel, tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "ran"
    body = f'echo once >> {marker}\necho "标准输出 with 中文"\necho to-stderr >&2\nexit 7\n'
    assert channel.start("v1-step-1", body) == "started"
    # 同一个名字再启动一次：不再跑
    assert channel.start("v1-step-1", body) == "exists"
    outcome, log = _follow(channel, "v1-step-1")
    assert outcome == remote.JobOutcome("done", 7, len(log))
    assert log.decode("utf-8") == "标准输出 with 中文\nto-stderr\n"
    assert channel.start("v1-step-1", body) == "exists"
    assert marker.read_text(encoding="utf-8") == "once\n"


def test_a_long_log_comes_back_whole_in_pieces(channel: remote.Channel) -> None:
    channel.start("big", "seq 1 30000\n")
    outcome, log = _follow(channel, "big")
    assert outcome.state == "done" and outcome.exit_code == 0
    assert log == "".join(f"{n}\n" for n in range(1, 30001)).encode("ascii")
    assert len(log) > 5 * remote.CHUNK


def test_following_can_stop_waiting_and_take_up_later_without_touching_the_job(channel: remote.Channel, tmp_path: pathlib.Path) -> None:
    release = tmp_path / "go-on"
    channel.start("slow", f'echo first\nwhile [ ! -e {release} ]; do sleep 0.05; done\necho second\n')
    outcome, log = _follow(channel, "slow", wait=0.3)
    assert outcome.state == "running" and log == b"first\n"
    release.write_text("", encoding="utf-8")
    outcome, rest = _follow(channel, "slow", offset=outcome.log_bytes)
    assert outcome.state == "done" and outcome.exit_code == 0 and rest == b"second\n"


def test_a_job_whose_process_is_gone_without_an_exit_status_is_reported_as_lost(channel: remote.Channel, tmp_path: pathlib.Path) -> None:
    channel.start("killed", "echo before\nsleep 60\n")
    deadline = time.time() + 5
    pid_file = tmp_path / "jobs" / "killed" / "pid"
    while not pid_file.read_text(encoding="utf-8").strip() and time.time() < deadline:
        time.sleep(0.01)
    os.killpg(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)
    outcome, log = _follow(channel, "killed")
    assert outcome.state == "lost" and outcome.exit_code is None and log == b"before\n"


def test_a_job_that_was_never_started_is_absent(channel: remote.Channel) -> None:
    assert _follow(channel, "never")[0].state == "absent"


def test_short_jobs_are_never_mistaken_for_lost_ones(channel: remote.Channel) -> None:
    """作业正好在两次查看之间结束（先没有退出码，再看进程已经不在）不能算丢失。"""
    for number in range(40):
        name = f"quick-{number}"
        channel.start(name, "true\n")
        assert _follow(channel, name)[0] == remote.JobOutcome("done", 0, 0), name


def test_the_text_sent_is_run_by_sh_and_survives_quotes(channel: remote.Channel) -> None:
    body = """printf '%s\\n' "it's" 'a "quoted" $HOME' "$((1 + 2))"\n[[ a == a ]] && echo bash-only\n"""
    channel.start("quotes", body)
    outcome, log = _follow(channel, "quotes")
    assert outcome.exit_code == 0
    assert log.decode("utf-8") == "it's\na \"quoted\" $HOME\n3\nbash-only\n"


def _mode(path: pathlib.Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


@pytest.mark.parametrize("login", [False, True])
def test_the_commands_of_a_job_run_under_umask_022_while_the_job_directory_stays_private(
    account: Any, tmp_path: pathlib.Path, login: bool
) -> None:
    """启动脚本在真的 shell 里跑一遍：作业建的文件别人读得了，作业目录和里面的文件只有属主读得了。

    启动脚本的 ``umask 077`` 不能被作业继承：不然主机上取出的检出全是 600。
    """
    # 登录 shell 先读的 profile 里设了别的 umask（加固过的主机常见），它也不能留给作业的命令。
    (account.home / ".bash_profile").write_text("umask 027\nexport LPCOA_TEST_PROFILE=read\n", encoding="utf-8")
    client = account.clients_for(profile=None, region="cn-northwest-1")("ssm")
    jobs = tmp_path / "jobs"
    channel = remote.Channel(client, "i-0bbbbccccddddeeee", job_root=str(jobs), login=login, sleep=lambda seconds: time.sleep(0.01))
    made = tmp_path / "made"
    body = (
        f"mkdir {made}\numask > {made}/umask\necho x > {made}/file\n"
        # 作业里再起的进程（主机上是 runuser -m、pnpm、docker build）看到的也是它
        f"bash -c umask > {made}/child-umask\n"
        f'echo "${{LPCOA_TEST_PROFILE:-not-read}}" > {made}/profile\n'
    )
    assert channel.start("modes", body) == "started"
    assert _follow(channel, "modes")[0].exit_code == 0
    assert (made / "profile").read_text(encoding="utf-8").strip() == ("read" if login else "not-read")
    assert (made / "umask").read_text(encoding="utf-8").strip() == "0022"
    assert (made / "child-umask").read_text(encoding="utf-8").strip() == "0022"
    assert (_mode(made), _mode(made / "file")) == ("0o755", "0o644")
    job = jobs / "modes"
    assert (_mode(jobs), _mode(job)) == ("0o700", "0o700")
    assert {item.name: _mode(item) for item in job.iterdir()} == {"run.sh": "0o600", "log": "0o600", "pid": "0o600", "rc": "0o600"}


@pytest.mark.parametrize("name", ["", "a b", "../x", "x/y", "a;b"])
def test_job_names_cannot_leave_the_job_directory(channel: remote.Channel, name: str) -> None:
    with pytest.raises(remote.RemoteError):
        channel.start(name, "true\n")
    with pytest.raises(remote.RemoteError):
        channel.view(name, 0)


def test_a_command_that_cannot_be_sent_is_a_channel_error_not_a_job_failure(channel: remote.Channel, account: Any) -> None:
    account.channel_failures = 1
    with pytest.raises(remote.RemoteError, match="ThrottlingException"):
        channel.start("x", "true\n")
    # 下一次照常
    assert channel.start("x", "true\n") == "started"
