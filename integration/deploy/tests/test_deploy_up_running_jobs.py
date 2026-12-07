"""构建主机上还有作业在跑时：同一个标签重跑不另起一个；换了标签，新标签等旧标签的作业结束，看不到它就停下。"""

# ruff: noqa: F811 - 夹具的名字就是参数的名字
from __future__ import annotations

import json
import pathlib
import time
from typing import Any

import deploy_fakes
import pytest
from lpcoa_deploy import up as up_module
from test_deploy_up import _steps, fresh, up, work, write_input  # noqa: F401 - 夹具
from test_deploy_up_continue import _console, _count, _fixed


# ---- 同一个标签重跑：作业还在跑，命令通道一时开不起来 ----------------------------------------------------


def test_a_host_that_cannot_be_reached_once_does_not_start_a_second_copy_of_a_running_job(
    up: Any, fresh: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """``host-setup`` 的作业在构建主机上跑着，操作者这边断了；再跑时开命令通道的那一下没成（主机还没在线、一次限流），
    这一步被记成失败。下一次重跑认领还在跑的那个作业，不另起一个同样的与它并排装工具链。
    """
    fresh.set_rules({"tool": "install-toolchain.sh", "sleep": 4})
    specs = tuple(up_module.Spec(**{**spec.__dict__, "wait_minutes": 0.001}) if spec.id == "host-setup" else spec for spec in up_module.SPECS)
    monkeypatch.setattr(up_module, "SPECS", specs)
    code, out, _ = up()
    assert code == 1 and "还在跑" in out
    first = _steps(work, release)["host-setup"]["job"]["name"]
    fresh.set_rules({"tool": "install-toolchain.sh", "sleep": 4}, {"tool": "buildhost.py", "starts": ["verify"], "exit": 1})
    assert up()[0] == 1
    fresh.set_rules()
    monkeypatch.setattr(up_module, "SPECS", tuple(up_module.Spec(**{**spec.__dict__, "wait_minutes": 1}) if spec.id == "host-setup" else spec for spec in specs))
    up()
    assert _steps(work, release)["host-setup"]["job"]["name"] == first, "另起了一个作业：" + _steps(work, release)["host-setup"]["job"]["name"]


def _host_setup_left_running_then_a_call_fails(up: Any, fresh: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> str:  # noqa: F811
    """``host-setup`` 的作业在跑；重跑时取通道的最后一下——读构建主机栈的实例号——被限流了一次。"""
    fresh.set_rules({"tool": "install-toolchain.sh", "sleep": 15})
    specs = up_module.SPECS
    monkeypatch.setattr(up_module, "SPECS", tuple(up_module.Spec(**{**spec.__dict__, "wait_minutes": 0.001}) if spec.id == "host-setup" else spec for spec in specs))
    code, out, _ = up()
    assert code == 1 and "还在跑" in out
    first = _steps(work, release)["host-setup"]["job"]["name"]
    real, once = deploy_fakes._Client.describe_stacks, {"left": 1}  # noqa: SLF001

    def throttled(self: Any, *, StackName: str | None = None, NextToken: str | None = None) -> Any:  # noqa: N803
        if StackName == "lpcoa-v3-buildhost" and once["left"]:
            once["left"] -= 1
            raise deploy_fakes.FakeClientError("Throttling", "Rate exceeded")
        return real(self, StackName=StackName, NextToken=NextToken)

    monkeypatch.setattr(deploy_fakes._Client, "describe_stacks", throttled)  # noqa: SLF001
    assert up()[0] == 1 and once["left"] == 0
    monkeypatch.setattr(deploy_fakes._Client, "describe_stacks", real)  # noqa: SLF001
    monkeypatch.setattr(up_module, "SPECS", specs)
    return first


def test_a_throttled_call_while_the_channel_is_opened_does_not_fail_a_step_whose_job_is_running(
    up: Any, fresh: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    first = _host_setup_left_running_then_a_call_fails(up, fresh, release, work, monkeypatch)
    record = _steps(work, release)["host-setup"]
    assert record["status"] == "running" and record["job"]["name"] == first, record.get("message")


# ---- 换标签续跑：旧标签的作业还在构建主机上跑 ------------------------------------------------------------


def test_a_newer_tag_does_not_start_beside_a_job_of_the_older_tag_that_is_still_running(up: Any, fresh: Any, release: Any) -> None:  # noqa: F811
    """最可能用到续跑的情形：阶段二在构建主机上跑着（约 75 分钟），Launchpad 这边因为一个缺陷失败了；二十分钟后修好、
    打了新标签、接着做——旧标签的阶段二还没跑完。新标签不应当在它旁边对同一批栈再起阶段一、阶段二。
    """
    _console(fresh, release)
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 12}, {"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1  # 阶段二的作业已经启动、还在跑；Launchpad 失败
    old_tag, _ = _fixed(fresh, release)
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 12})
    code, out, err = up("--continue-from", old_tag)
    started = [row for row in fresh.ran("deploy.sh") if str(fresh.source_root / release.commit) in row["cwd"]]
    assert not started, f"旧标签的阶段二作业还在跑，新标签已经在构建主机上起了：{[row['argv'] for row in started]}"
    assert code == 1
    assert "停在第 2 步 inputs" in out and f"{old_tag} 的作业还在构建主机上跑" in out and "coa-phase-2-early1" in out and "等它结束再续跑" in out, out[-1500:]
    assert not fresh.ran("make")[1:] and not [row for row in fresh.ran("buildhost.py", "send-bundle") if release.tag in row["argv"]]  # 新标签什么都没开始


def _until_the_older_job_ends(up: Any, old_tag: str) -> tuple[int, str]:
    deadline = time.monotonic() + 90
    code, out, _ = up("--continue-from", old_tag)
    while "还在构建主机上跑" in out and time.monotonic() < deadline:
        time.sleep(1)
        code, out, _ = up("--continue-from", old_tag)
    return code, out


def test_once_the_job_of_the_older_tag_has_ended_the_newer_tag_goes_on(
    up: Any, fresh: Any, release: Any, work: pathlib.Path
) -> None:
    _console(fresh, release)
    fresh.set_rules(
        {"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 6},
        {"tool": "uv", "match": ["apply"], "exit": 1},
    )
    assert up()[0] == 1  # 阶段二先启动了、还在跑；Launchpad 失败
    old_tag, _ = _fixed(fresh, release)
    fresh.set_rules()
    code, out, _ = up("--continue-from", old_tag)
    assert (
        code == 1
        and "停在第 2 步 inputs" in out
        and "coa-phase-2-early1" in out
        and "由人到主机上停掉它" in out
    )
    assert (
        "earlier_jobs_settled"
        not in json.loads(
            (work / f"up-{release.tag}.json").read_text(encoding="utf-8")
        )["facts"]
    )
    code, out = _until_the_older_job_ends(up, old_tag)
    # 旧作业结束了：照常往下，到读差异那一关（旧标签的阶段二把 COA 建出来了，差异是一次更新）
    assert code == 1 and "gate-coa" in out and "up:diff-read" in out, out[-800:]
    assert (
        json.loads((work / f"up-{release.tag}.json").read_text(encoding="utf-8"))[
            "facts"
        ]["earlier_jobs_settled"]
        is True
    )
    assert _count(fresh, "deploy.sh", "--phase", "2") == 1  # 新标签的阶段二还没有起


def test_a_step_of_the_older_tag_that_was_left_running_counts_too(
    up: Any, fresh: Any, release: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不只是先启动的阶段二：旧标签停在“还在跑”的那一步（这里是装工具链），它的作业也算。"""
    fresh.set_rules({"tool": "install-toolchain.sh", "sleep": 6})
    specs = up_module.SPECS
    monkeypatch.setattr(
        up_module,
        "SPECS",
        tuple(
            up_module.Spec(**{**spec.__dict__, "wait_minutes": 0.001})
            if spec.id == "host-setup"
            else spec
            for spec in specs
        ),
    )
    code, out, _ = up()
    assert code == 1 and "还在跑" in out
    monkeypatch.setattr(up_module, "SPECS", specs)
    old_tag, _ = _fixed(fresh, release)
    fresh.set_rules()
    code, out, _ = up("--continue-from", old_tag)
    assert (
        code == 1 and f"{old_tag} 的作业还在构建主机上跑" in out and "host-setup" in out
    )
    def installs() -> list[Any]:
        return [row for row in fresh.ran("install-toolchain.sh") if "--check" not in row["argv"]]

    assert len(installs()) == 1
    code, out = _until_the_older_job_ends(up, old_tag)
    assert code == 0, out[-800:]
    assert len(installs()) == 2  # 新标签自己的那一次，在旧的结束之后


def test_a_job_of_the_older_tag_whose_step_was_wrongly_recorded_as_failed_is_still_looked_at(
    up: Any, fresh: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    first = _host_setup_left_running_then_a_call_fails(up, fresh, release, work, monkeypatch)
    old_tag, _ = _fixed(fresh, release)
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and first in out and "还在构建主机上跑" in out, out[-600:]


# ---- 看不到旧作业时是停下，不是放过 ----------------------------------------------------------------------


def _new_tag_started(fresh: Any, release: Any) -> list[Any]:  # noqa: F811
    """新标签在构建主机上起过的东西：它自己那份检出里跑过的命令。"""
    return [row for row in fresh.journal() if str(fresh.source_root / release.commit) in row.get("cwd", "")]


def _phase_two_left_running(up: Any, fresh: Any, release: Any) -> str:  # noqa: F811
    _console(fresh, release)
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 12}, {"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1  # 阶段二的作业在跑；Launchpad 失败
    old_tag, _ = _fixed(fresh, release)
    fresh.set_rules()
    return old_tag


def test_a_command_channel_that_does_not_answer_stops_the_newer_tag(up: Any, fresh: Any, release: Any) -> None:  # noqa: F811
    old_tag = _phase_two_left_running(up, fresh, release)
    fresh.channel_failures = 50
    code, out, _ = up("--continue-from", old_tag)
    fresh.channel_failures = 0
    assert code == 1 and "停在第 2 步 inputs" in out, out[-600:]
    assert not _new_tag_started(fresh, release)


def test_a_build_host_that_cannot_be_brought_up_stops_the_newer_tag(up: Any, fresh: Any, release: Any) -> None:  # noqa: F811
    old_tag = _phase_two_left_running(up, fresh, release)
    fresh.set_rules({"tool": "buildhost.py", "starts": ["verify"], "exit": 1})
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "停在第 2 步 inputs" in out, out[-600:]
    assert not _new_tag_started(fresh, release)


def test_an_older_state_file_that_cannot_be_read_any_more_stops_the_newer_tag(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:  # noqa: F811
    old_tag = _phase_two_left_running(up, fresh, release)
    assert up("--continue-from", old_tag)[0] == 1  # 旧作业在跑：拒绝；新标签的状态文件这时已经建了
    (work / f"up-{old_tag}.json").write_text("{ not json", encoding="utf-8")
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and f"读不了 {old_tag} 的状态文件" in out, out[-600:]
    assert not _new_tag_started(fresh, release)
