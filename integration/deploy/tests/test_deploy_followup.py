"""升级和续跑的几条规则：升级命令的快照比对和放行与从零部署用同一套；连着换两次标签续跑；取通道时本工具自己的调用被限流；
工具做不了、由人手工做完的步骤。
"""

# ruff: noqa: F811 - 夹具的名字就是参数的名字
from __future__ import annotations

import json
import pathlib
from typing import Any

import deploy_fakes
import pytest
from lpcoa_deploy import up as up_module
from lpcoa_deploy import upgrade as upgrade_module
from test_deploy_up import BEFORE, OTHERS_MOVED, _snapshot, fresh, up, write_input  # noqa: F401 - 夹具
from test_deploy_up import _steps as _up_steps
from test_deploy_up_continue import _console, _count, _fixed
from test_deploy_up_running_jobs import _until_the_older_job_ends
from test_deploy_upgrade import _deployed, _steps, upgrade, work  # noqa: F401 - 夹具

OVERRIDES = "/coa3/v3/deploy/record/overrides"
REASON = "多出来的 runtime 是别的环境的人这期间建的，已同它的操作者确认"

# ---- 升级的快照比对 -------------------------------------------------------------------------------


def _upgraded_up_to_the_comparison(upgrade: Any, account: Any, release: Any, work: pathlib.Path, after: dict[str, Any]) -> None:
    """升级做到比对那一步停下（假的 compare 退出 1），再把两张快照换成真格式的：重跑时这一步重新拍“之后”、重新比。"""
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "lpcoa-preflight", "starts": ["compare"], "exit": 1})
    code, out, _ = upgrade()
    assert code == 1 and "snapshot-after" in out
    (work / f"snapshot-{release.tag}-before.json").write_text(_snapshot(**BEFORE, **OWN_BEFORE), encoding="utf-8")
    account.set_effects({"tool": "lpcoa-preflight", "starts": ["snapshot"], "files": [{"after": "--output", "text": _snapshot(**after)}]})


#: 被升级的这套环境自己的东西，升级之前就在。
OWN_BEFORE = {"gateways": {"launchpad-gw-v3": {"status": "READY"}}}
#: 一个多小时里：别的环境有人重新发布了一个 Agent、有人建了一个 Agent；这套环境自己的栈被升级改了，网关也变了。
MEANWHILE = {
    "stacks": {**OTHERS_MOVED["stacks"], "coa3-v3-identity": {"status": "UPDATE_COMPLETE", "last_updated": "t1"}},
    "runtimes": OTHERS_MOVED["runtimes"],
    "cdk_bootstrap": BEFORE["cdk_bootstrap"],
    "lakeformation_admins": BEFORE["lakeformation_admins"],
    "gateways": {"launchpad-gw-v3": {"status": "UPDATING"}},
}


def test_what_other_environments_did_during_an_upgrade_is_recorded_and_does_not_stop_it(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    _upgraded_up_to_the_comparison(upgrade, account, release, work, MEANWHILE)
    code, out, err = upgrade()
    assert code == 0, (out + err)[-600:]
    assert "有 2 处只记不停，不算这次升级的差异" in out and "账号级共享的东西没有变" in out
    # 只记的逐项打在屏幕上：节、名字、哪个字段从什么变成什么
    assert "  - 原有的变了：runtimes 的 somebodys_agent（last_updated_at t0→t1、version 3→4）" in out
    assert "  - 多出来、归不到这套环境名下：runtimes 的 another_new_agent" in out
    others = json.loads((work / f"snapshot-{release.tag}-after-others.json").read_text(encoding="utf-8"))
    assert others == {
        "原有的变了": {"runtimes": ["somebodys_agent（last_updated_at t0→t1、version 3→4）"]},
        "多出来、归不到这套环境名下": {"runtimes": ["another_new_agent"]},
    }
    # 这套环境自己名下的（栈、网关）不在任何一边：升级改的就是它们
    assert "coa3-v3-identity" not in json.dumps(others) and "launchpad-gw-v3" not in json.dumps(others)
    assert account.record()["state"] == "done" and OVERRIDES not in account.parameters and "人工放行" not in out


@pytest.mark.parametrize(
    "change, said",
    [
        ({"cdk_bootstrap": {"CDKToolkit": {"exists": True, "bootstrap_version": "30"}}}, "原有的变了：cdk_bootstrap 的 CDKToolkit"),
        ({"lakeformation_admins": {}}, "原有的没了：lakeformation_admins 的 other-admin-role"),
        ({"elastic_ips": {"eipalloc-0f00": {"name": "somebody-else", "associated": False}}}, "多出来、归不到这套环境名下：elastic_ips 的 eipalloc-0f00"),
        # 别的环境名下原有的东西没了：按环境的节里也停
        ({"runtimes": {"another_new_agent": {"status": "READY"}}}, "原有的没了：runtimes 的 somebodys_agent"),
        ({"stacks": {}}, "原有的没了：stacks 的 other-env-stack"),
        # 别的环境的栈在这期间被更新了：部署层，停
        ({"stacks": {"other-env-stack": {"status": "UPDATE_COMPLETE", "last_updated": "t1", "termination_protection": True}}}, "原有的变了：stacks 的 other-env-stack（last_updated t0→t1）"),
        # 别的环境的一个 runtime 离开了 READY：日常层里不像日常的变化，停
        ({"runtimes": {"somebodys_agent": {"status": "UPDATE_FAILED", "version": "4", "last_updated_at": "t1"}}}, "原有的变了：runtimes 的 somebodys_agent（last_updated_at t0→t1、status READY→UPDATE_FAILED、version 3→4）"),
    ],
)
def test_what_an_upgrade_might_have_done_to_others_stops_it_until_a_person_has_looked(
    change: dict[str, Any], said: str, deploy: Any, upgrade: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    _upgraded_up_to_the_comparison(upgrade, account, release, work, {**MEANWHILE, **change})
    code, out, _ = upgrade()
    assert code == 1 and "snapshot-after" in out and said in out and "--override snapshot-after --reason" in out
    assert "与升级前的快照比，有要人看的差异" in out and account.record()["state"] == "upgrading"
    code, out, err = upgrade("--override", "snapshot-after", "--reason", REASON)
    assert code == 0, (out + err)[-600:]
    assert account.record()["state"] == "done" and "这次升级里人工放行过的只读核对" in out and REASON in out
    # 谁、什么时候、为什么、当时的差异：状态文件和部署记录里都有
    state = json.loads((work / f"upgrade-{release.tag}.json").read_text(encoding="utf-8"))
    entry = state["steps"]["snapshot-after"]["overridden"]
    assert entry["who"] == "assumed-role/Admin/operator-session" and entry["reason"] == REASON and entry["at"].endswith("Z")
    assert said in entry["difference"] and state["overrides"] == [entry]
    (recorded,) = json.loads(account.parameters[OVERRIDES]["Value"])
    assert (recorded["step"], recorded["who"], recorded["reason"]) == ("snapshot-after", entry["who"], REASON) and said in recorded["difference"]
    code, out, _ = deploy("status", "--work", work, "--tag", release.tag)
    assert "snapshot-after：人工放行（assumed-role/Admin/operator-session：" in out


def test_a_section_that_could_not_be_read_stops_the_upgrade(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    _upgraded_up_to_the_comparison(upgrade, account, release, work, MEANWHILE)
    broken = json.loads(_snapshot(**MEANWHILE))
    broken["errors"] = {"gateways": "AccessDeniedException"}
    account.set_effects({"tool": "lpcoa-preflight", "starts": ["snapshot"], "files": [{"after": "--output", "text": json.dumps(broken)}]})
    code, out, _ = upgrade()
    assert code == 1 and "有读不出来的节" in out and "AccessDeniedException" in out and account.record()["state"] == "upgrading"


def test_both_commands_compare_with_the_same_function() -> None:
    steps = {"up": {spec.id: spec for spec in up_module.SPECS}, "upgrade": {spec.id: spec for spec in upgrade_module.SPECS}}
    for command, step in (("up", "snapshot-phase-1"), ("up", "snapshot-after"), ("upgrade", "snapshot-after")):
        spec = steps[command][step]
        assert spec.overridable and not spec.changes
        assert spec.do.__qualname__.startswith("compare_with_before.") and spec.do.__module__ == upgrade_module.__name__, (command, step)
    assert up_module.own_differences is upgrade_module.own_differences


# ---- 升级的放行 -----------------------------------------------------------------------------------


def test_an_override_in_an_upgrade_is_only_for_a_read_only_check_that_has_just_failed(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "exit": 1})
    assert upgrade()[0] == 1
    journal = len(account.journal())
    # 会改东西的步骤没有放行
    code, out, _ = upgrade("--override", "coa-phase-1", "--reason", "栈其实更新好了，我在控制台里看过")
    assert code == 1 and "--override 不能用于 coa-phase-1：只有只读的核对（各项预检、控制台的健康检查、快照比对）可以放行" in out
    # 不是核对结论的步骤、守着数据域和身份那条线的核对、关口，也都没有
    for step in ("tag", "inputs", "release", "snapshot-before", "coa-diff", "gate-coa", "service-pin-check", "wiring-precheck", "record", "nothing"):
        assert upgrade("--override", step, "--reason", "一个足够长的理由，说明为什么")[0] == 1, step
    # 不改东西的那些，拒绝时不说它“会改东西”，也不指去 --done-by-hand
    for step in ("serve-policy-verify", "interceptor-check", "wiring-precheck", "service-pin-check"):
        code, out, _ = upgrade("--override", step, "--reason", "一个足够长的理由，说明为什么")
        assert code == 1 and f"--override 不能用于 {step}：只有只读的核对" in out and "这一步没有放行：核对不过只能修好原因重跑" in out, step
        assert "会改东西的步骤没有放行" not in out and "--done-by-hand" not in out, step
    code, out, _ = upgrade("--override", "gate-coa", "--reason", "一个足够长的理由，说明为什么")
    assert code == 1 and "它是关口：做完它列出的条目后用 --confirm" in out
    assert len(account.journal()) == journal
    # 没有失败过的核对不能预先放行；理由不能空着
    code, out, _ = upgrade("--override", "post-3", "--reason", "先放行了再说，省得它停")
    assert code == 1 and "post-3 现在不是“失败”" in out
    account.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "3"], "exit": 1})
    assert upgrade()[0] == 1
    code, out, _ = upgrade("--override", "post-3", "--reason", "ok")
    assert code == 1 and "--reason 要写清为什么" in out
    code, _, err = upgrade("--reason", "没有说放行哪一步")
    assert code == 2 and "--reason 是 --override 或 --done-by-hand 的理由" in err
    # 这次它自己过了：没有用到放行，什么都不记
    account.set_rules()
    code, out, err = upgrade("--override", "post-3", "--reason", "身份源的任务数这一项读晚了一步")
    assert code == 0, (out + err)[-600:]
    assert "overridden" not in _steps(work, release)["post-3"] and OVERRIDES not in account.parameters and "人工放行" not in out


def test_a_preflight_check_of_an_upgrade_can_be_let_through_and_the_upgrade_goes_on(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "4a"], "exit": 1, "output": '{"checks": [{"id": "coa.runtimes_ready", "ok": false, "actual": "another shape"}]}'})
    code, out, _ = upgrade()
    assert code == 1 and "post-4a" in out and not account.ran("host-update.sh")
    code, out, err = upgrade("--override", "post-4a", "--reason", "预检按另一种应答形状写的，runtime 在控制台里看是 READY")
    assert code == 0, (out + err)[-600:]
    assert "按 --override 放行（assumed-role/Admin/operator-session：预检按另一种应答形状写的" in out
    assert account.ran("host-update.sh") and account.record()["state"] == "done"
    (recorded,) = json.loads(account.parameters[OVERRIDES]["Value"])
    assert recorded["step"] == "post-4a" and "coa.runtimes_ready" in recorded["difference"]


@pytest.mark.parametrize("exit_code", [2, 3])
def test_a_check_of_an_upgrade_whose_tool_broke_cannot_be_let_through(exit_code: int, upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    """已知的限制，有意保持：预检的退出码 3（云上的只读调用报错）不能放行，即使错的是预检自己。出路是修、打标签。"""
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "3"], "exit": exit_code})
    code, out, _ = upgrade()
    assert code == 1 and "post-3" in out and "--override" not in out
    code, out, _ = upgrade("--override", "post-3", "--reason", "看过了，这一项是预检自己的调用写错了")
    assert code == 1 and f"是工具自己出了错（退出码 {exit_code}）：不能放行" in out
    assert "overridden" not in _steps(work, release)["post-3"] and OVERRIDES not in account.parameters
    assert not account.ran("deploy.sh", "--phase", "2")


# ---- 连着换两次标签 -------------------------------------------------------------------------------


def _item(name: str, gate: str) -> dict[str, str]:
    return {"id": name, "gate": gate, "kind": "confirm", "title": f"{gate} 关口的一条", "why": "新版要它", "how": "照版本说明做", "who": "操作者"}


def _tag(release: Any, version: str, items: list[dict[str, str]]) -> str:
    """打一个新标签，带着它自己版本的清单；返回它之前的那个标签。"""
    change = {"integration/deploy/FIXED": f"fixed in {version}\n", f"integration/deploy/upgrades/{version}.json": deploy_fakes.conditions_file(version, items)}
    return deploy_fakes.next_tag(release, version, change=change)[0]


def test_what_the_middle_tag_asked_and_had_confirmed_is_not_asked_twice_and_what_it_never_reached_is(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    _console(fresh, release)
    fresh.set_rules({"tool": "cn_service_runtime_policy.py", "starts": ["verify"], "exit": 1})
    assert up()[0] == 1  # 第一个标签：两个产品都建好了
    fresh.set_rules()
    first = _tag(release, "1.0.11", [_item("before", "start"), _item("engine", "console"), _item("after", "finish")])
    assert up("--continue-from", first)[0] == 1  # 第二个标签：停在开始之前的那一关
    code, out, _ = up("--confirm", "1.0.11:before")
    assert code == 1 and "gate-coa" in out  # 确认了开始之前的那一条；停在读差异，没到控制台和收尾两关
    second = _tag(release, "1.0.12", [_item("again", "start")])
    fresh.set_health(status="ok", version="1.0.12", sha=release.commit)

    code, out, _ = up("--continue-from", second)
    state = json.loads((work / f"up-{release.tag}.json").read_text(encoding="utf-8"))
    assert state["facts"]["gates_from"] == {"start": first, "coa": first, "console": first, "finish": first}
    # 开始之前：1.0.11 的那条确认过，带过来了，不再问；1.0.12 自己的那条要问
    assert code == 1 and "gate-start" in out and "--confirm 1.0.12:again" in out and "--confirm 1.0.11:before" not in out
    assert "1.0.11:before（已确认）" in out
    # 读差异不带过来：这个标签的差异是另一份
    code, out, _ = up("--confirm", "1.0.12:again")
    assert code == 1 and "gate-coa" in out and "--confirm up:diff-read" in out
    # 控制台和收尾两关：第二个标签没走到，它那个版本的条目照样问
    code, out, _ = up("--confirm", "up:diff-read")
    assert code == 1 and "gate-console" in out and "--confirm 1.0.11:engine" in out and not fresh.ran("host-update.sh")
    code, out, _ = up("--confirm", "1.0.11:engine")
    assert code == 1 and "gate-finish" in out and "--confirm 1.0.11:after" in out and fresh.record()["state"] == "deploying"
    code, out, err = up("--confirm", "1.0.11:after")
    assert code == 0, (out + err)[-600:]


def test_a_console_host_the_middle_tag_built_itself_is_not_asked_the_middle_versions_console_items(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    """第一个标签停在阶段一之前（Launchpad 一个栈都没有）。第二个标签按自己建了 Launchpad；第三个标签更新控制台主机时，
    主机是第二个版本建的，第二个版本“更新控制台主机之前”的条目对它不适用，只问第三个版本的。"""
    _console(fresh, release)
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    first = _tag(release, "1.0.11", [_item("engine", "console")])
    fresh.set_rules({"tool": "cn_service_runtime_policy.py", "starts": ["verify"], "exit": 1})
    assert up("--continue-from", first)[0] == 1  # 第二个标签把两个产品都建好了，没有停在任何一关（没有东西可升级）
    assert _count(fresh, "uv", "apply") == 1 and not fresh.ran("host-update.sh")
    fresh.set_rules()
    second = _tag(release, "1.0.12", [_item("engine-again", "console")])
    fresh.set_health(status="ok", version="1.0.12", sha=release.commit)
    assert up("--continue-from", second)[0] == 1  # 读差异
    state = json.loads((work / f"up-{release.tag}.json").read_text(encoding="utf-8"))
    assert state["facts"]["gates_from"] == {"start": first, "coa": second, "console": second, "finish": first}
    code, out, _ = up("--confirm", "up:diff-read")
    assert code == 1 and "gate-console" in out and "--confirm 1.0.12:engine-again" in out and "1.0.11:engine" not in out.split("gate-console")[-1]


# ---- 取通道时本工具自己的调用 ---------------------------------------------------------------------


def _host_setup_left_running(up: Any, fresh: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> str:
    fresh.set_rules({"tool": "install-toolchain.sh", "sleep": 8})
    specs = up_module.SPECS
    monkeypatch.setattr(up_module, "SPECS", tuple(up_module.Spec(**{**spec.__dict__, "wait_minutes": 0.001}) if spec.id == "host-setup" else spec for spec in specs))
    code, out, _ = up()
    assert code == 1 and "还在跑" in out
    return _up_steps(work, release)["host-setup"]["job"]["name"]


def _failing_stack_reads(monkeypatch: pytest.MonkeyPatch, code: str, times: int) -> dict[str, int]:
    real, left = deploy_fakes._Client.describe_stacks, {"left": times, "calls": 0}  # noqa: SLF001

    def failing(self: Any, *, StackName: str | None = None, NextToken: str | None = None) -> Any:  # noqa: N803
        if StackName == "lpcoa-v3-buildhost":
            left["calls"] += 1
            if left["left"]:
                left["left"] -= 1
                raise deploy_fakes.FakeClientError(code, "the call did not go through")
        return real(self, StackName=StackName, NextToken=NextToken)

    monkeypatch.setattr(deploy_fakes._Client, "describe_stacks", failing)  # noqa: SLF001
    return left


def test_a_throttled_read_is_tried_again_and_the_step_goes_on_with_the_same_job(up: Any, fresh: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _host_setup_left_running(up, fresh, release, work, monkeypatch)
    left = _failing_stack_reads(monkeypatch, "ThrottlingException", 2)
    code, out, _ = up()
    assert code == 1 and left["left"] == 0 and left["calls"] == 3  # 退避了两次，第三次读到
    assert f"接着跟作业 {first}" in out and "状态不知道" not in out


@pytest.mark.parametrize("code, said", [("Throttling", "被限流，重试了 3 次仍然不成"), ("ExpiredTokenException", "调用出错")])
def test_a_read_that_keeps_failing_leaves_the_step_in_progress_with_its_state_unknown(
    code: str, said: str, up: Any, fresh: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _host_setup_left_running(up, fresh, release, work, monkeypatch)
    left = _failing_stack_reads(monkeypatch, code, 50)
    exit_code, out, _ = up()
    record = _up_steps(work, release)["host-setup"]
    assert exit_code == 1 and "还在进行" in out and f"作业 {first} 的状态不知道" in out and said in out
    assert record["status"] == "running" and record["job"]["name"] == first and record["attempts"] == 1
    assert left["calls"] == (4 if code == "Throttling" else 1)  # 只有限流才重试
    # 通了之后接着跟的还是同一个作业：没有另起
    left["left"] = 0
    up()
    assert _up_steps(work, release)["host-setup"]["job"]["name"] == first
    assert len([row for row in fresh.ran("install-toolchain.sh") if "--check" not in row["argv"]]) == 1


def test_a_step_with_no_job_yet_still_fails_when_the_channel_cannot_be_opened(up: Any, fresh: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """还没有作业的步骤：通道开不起来照旧是这一步失败——没有东西会被另起一遍，重跑就是重做。"""
    real, calls = up_module._output, []  # noqa: SLF001

    def throttled(options: Any, stack: str, key: str) -> str:
        if key == "InstanceId":
            calls.append(stack)
            raise deploy_fakes.FakeClientError("Throttling", "Rate exceeded")
        return real(options, stack, key)

    monkeypatch.setattr(up_module, "_output", throttled)
    code, out, _ = up()
    assert code == 1 and "停在第" in out and "host-setup：读构建主机的实例号（被限流，重试了 3 次仍然不成）" in out, out[-900:]
    record = _up_steps(work, release)["host-setup"]
    assert record["status"] == "failed" and not (record.get("job") or {}).get("started") and len(calls) == 4
    monkeypatch.setattr(up_module, "_output", real)
    assert up()[0] == 0
    assert len([row for row in fresh.ran("install-toolchain.sh") if "--check" not in row["argv"]]) == 1


def test_a_newer_tag_looks_at_the_jobs_of_every_tag_before_it_that_were_never_seen_to_end(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    """第一个标签的阶段二在跑；第二个标签因此在第 2 步被拒绝，马上又打了第三个标签。第三个标签接的是第二个标签的状态文件，
    里面没有作业——第一个标签的那个还得看。"""
    _console(fresh, release)
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 12}, {"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1
    first, _ = _fixed(fresh, release)
    fresh.set_rules()
    code, out, _ = up("--continue-from", first)
    assert code == 1 and "coa-phase-2-early1" in out
    second = _tag(release, "1.0.12", [])
    code, out, _ = up("--continue-from", second)
    assert code == 1 and "停在第 2 步 inputs" in out and f"{first}-" in out and "coa-phase-2-early1" in out and "还在构建主机上跑" in out, out[-600:]
    assert not [row for row in fresh.journal() if str(fresh.source_root / release.commit) in row.get("cwd", "")]
    # 它结束之后照常往下：参数库里记的还是第一个标签（第二个标签没走到写参数库那一步），这不算“输入变了”
    code, out = _until_the_older_job_ends(up, second)
    assert code == 1 and "gate-coa" in out and "up:diff-read" in out, out[-600:]


# ---- 第 2 步说的话 --------------------------------------------------------------------------------


def test_step_two_does_not_say_nothing_was_touched_after_it_has_started_the_build_host(up: Any, fresh: Any, release: Any) -> None:
    _console(fresh, release)
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 12}, {"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1
    old_tag, _ = _fixed(fresh, release)
    fresh.set_rules()
    starts = _count(fresh, "buildhost.py", "start")
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "还在构建主机上跑" in out
    assert "为了看旧标签的作业，构建主机现在开着" in out and "别的什么都没有动" in out and "核对没有通过，什么都没有动" not in out
    assert _count(fresh, "buildhost.py", "start") == starts + 1


def test_a_run_that_is_refused_anyway_does_not_start_the_build_host_to_look(up: Any, fresh: Any, release: Any, write_input: Any) -> None:
    _console(fresh, release)
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 12}, {"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1
    old_tag, _ = _fixed(fresh, release)
    fresh.set_rules()
    starts = _count(fresh, "buildhost.py", "start")
    write_input(LPCOA_VPC_CIDR="10.9.0.0/16")  # 输入与参数库里记下的不同：反正要被拒绝
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "核对没有通过，什么都没有动" in out and "还在构建主机上跑" not in out
    assert _count(fresh, "buildhost.py", "start") == starts


# ---- 工具做不了、由人手工做完的步骤 -----------------------------------------------------------------
# 有的步骤只能由人在主机上照命令做（例如作业的 umask 不对）。做完之后要有办法告诉这条命令，
# 不然它在主机已经是目标版本时把这两步再做一遍，后端因此多重启一次。

BY_HAND_REASON = "作业的 umask 不对，这两步在主机上按同样的命令手工做完了"


def test_a_step_done_by_hand_is_recorded_and_not_run_and_the_checks_after_it_still_judge(
    upgrade: Any, deploy: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "host-update.sh", "exit": 1})
    code, out, _ = upgrade()
    assert code == 1 and "console-plan" in out
    # 停下时说了出路
    assert "--done-by-hand console-plan --reason" in out
    assert _steps(work, release)["console-plan"]["status"] == "failed"
    ran = len(account.ran("host-update.sh"))

    # 人其实还没做：记下之后，它后面的健康检查照常做，照常不过
    account.set_health(status="ok", version="0.0.1", sha=release.previous_commit)
    code, out, _ = upgrade("--done-by-hand", "console-plan", "--done-by-hand", "console-update", "--reason", BY_HAND_REASON)
    assert code == 1 and "console-health" in out
    assert "console-update（控制台主机）" in out and "没有执行——按 --done-by-hand 记为已由人手工完成（assumed-role/Admin/operator-session：" + BY_HAND_REASON in out
    assert len(account.ran("host-update.sh")) == ran  # 两步都没有再执行
    steps = _steps(work, release)
    assert steps["console-health"]["status"] == "failed"
    for step in ("console-plan", "console-update"):
        assert steps[step]["status"] == "passed" and steps[step]["by_hand"]["reason"] == BY_HAND_REASON
        assert steps[step]["by_hand"]["who"] == "assumed-role/Admin/operator-session" and "exit_code" not in steps[step]

    # 主机确实是目标版本了：接着做完；已经记下的两步不再提，也不再执行
    account.set_health(status="ok", version=deploy_fakes.TARGET_VERSION, sha=release.commit)
    code, out, err = upgrade()
    assert code == 0, (out + err)[-600:]
    assert len(account.ran("host-update.sh")) == ran and account.record()["state"] == "done"
    assert "这次升级里由人手工完成、命令没有执行的步骤" in out and "console-update：assumed-role/Admin/operator-session" in out
    recorded = json.loads(account.parameters[OVERRIDES]["Value"])
    assert [(row["kind"], row["step"], row["reason"]) for row in recorded] == [
        ("done-by-hand", "console-plan", BY_HAND_REASON), ("done-by-hand", "console-update", BY_HAND_REASON)]
    code, out, _ = deploy("status", "--tag", release.tag, "--work", work)
    assert "console-update：由人手工完成，命令没有执行（assumed-role/Admin/operator-session：" + BY_HAND_REASON in out


@pytest.mark.parametrize(("step", "said"), [
    ("post-3", "--done-by-hand 不能用于 post-3：它不改东西（它是只读的核对，没过时用 --override）"),
    ("gate-console", "--done-by-hand 不能用于 gate-console：它不改东西（它是关口：做完它列出的条目后用 --confirm）"),
    # 守着谁能调到数据的核对：两个开关都不收，两句拒绝说的是同一条出路，不互相指
    ("serve-policy-verify", "--done-by-hand 不能用于 serve-policy-verify：它不改东西（这一步没有放行：核对不过只能修好原因重跑"),
    ("interceptor-check", "--done-by-hand 不能用于 interceptor-check：它不改东西（这一步没有放行"),
    ("coa-diff", "--done-by-hand 不能用于 coa-diff：它不改东西"),
    ("inputs", "--done-by-hand 不能用于 inputs：它不改东西"),
    ("release", "--done-by-hand 不能用于 release：它是这条命令自己的记账"),
    ("record", "--done-by-hand 不能用于 record：它是这条命令自己的记账"),
    ("nothing", "--done-by-hand 给的 nothing 不是步骤名"),
    ("coa-phase-1", "--done-by-hand 给的 coa-phase-1 已经是“通过”，不用再记"),
])
def test_only_a_changing_step_that_has_not_passed_is_recorded_as_done_by_hand(
    step: str, said: str, upgrade: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "host-update.sh", "exit": 1})
    assert upgrade()[0] == 1
    journal, before = len(account.journal()), _steps(work, release)
    code, out, _ = upgrade("--done-by-hand", step, "--reason", BY_HAND_REASON)
    assert code == 1 and said in out
    # 什么都没做，什么都没记
    after = _steps(work, release)
    assert len(account.journal()) == journal and OVERRIDES not in account.parameters
    assert {key: value.get("status") for key, value in after.items() if key != "inputs"} == {
        key: value.get("status") for key, value in before.items() if key != "inputs"}
    assert not [key for key, value in after.items() if value.get("by_hand")]


def test_done_by_hand_needs_a_reason_and_names_what_it_did_not_run(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "host-update.sh", "exit": 1})
    assert upgrade()[0] == 1
    code, out, _ = upgrade("--done-by-hand", "console-plan", "--reason", "ok")
    assert code == 1 and "--reason 要写清手工做了什么、为什么工具做不了" in out
    code, out, _ = upgrade("--done-by-hand", "console-plan")
    assert code == 1 and "--reason 要写清手工做了什么" in out
    assert _steps(work, release)["console-plan"]["status"] == "failed"
    # 只记了第一步：第二步照常由命令执行（这里它仍然失败）
    code, out, _ = upgrade("--done-by-hand", "console-plan", "--reason", BY_HAND_REASON)
    assert code == 1 and "停在第" in out and "console-update" in out
    steps = _steps(work, release)
    assert steps["console-plan"]["by_hand"]["step"] == "console-plan" and steps["console-update"]["status"] == "failed"
    assert "by_hand" not in steps["console-update"]


def test_a_step_said_to_be_done_by_hand_whose_result_is_not_there_is_not_recorded(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """步骤带着“结果还在不在”的核对时（从零部署的建栈步骤那一类），说它做完了之前先问这一句。"""
    import dataclasses  # noqa: PLC0415

    there = {"gone": "阶段二的栈还是升级前的样子"}
    specs = tuple(
        dataclasses.replace(spec, verify=lambda run, options: there["gone"]) if spec.id == "coa-phase-2" else spec
        for spec in upgrade_module.SPECS
    )
    monkeypatch.setattr(upgrade_module, "SPECS", specs)
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "exit": 17})
    assert upgrade()[0] == 1
    code, out, _ = upgrade("--done-by-hand", "coa-phase-2", "--reason", BY_HAND_REASON)
    assert code == 1 and "--done-by-hand 说它已经由人做完，但它的结果不在（阶段二的栈还是升级前的样子）" in out
    steps = _steps(work, release)
    assert steps["coa-phase-2"]["status"] == "failed" and "by_hand" not in steps["coa-phase-2"] and "protect-2" not in steps
    assert OVERRIDES not in account.parameters
    there["gone"] = None
    account.set_rules()
    code, out, err = upgrade("--done-by-hand", "coa-phase-2", "--reason", BY_HAND_REASON)
    assert code == 0, (out + err)[-600:]
    assert len(account.ran("deploy.sh", "--phase", "2")) == 1 and _steps(work, release)["coa-phase-2"]["by_hand"]


def test_a_lost_job_a_person_finished_by_hand_is_recorded_instead_of_redone(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lpcoa_deploy import remote  # noqa: PLC0415

    account.seed_inputs(_deployed(release))
    original = remote.follow
    monkeypatch.setattr(
        remote, "follow",
        lambda channel, name, **arguments: remote.JobOutcome("lost", None, 0) if name.endswith("-coa-phase-2-1") else original(channel, name, **arguments),
    )
    code, out, _ = upgrade()
    assert code == 1 and "没有留下退出码" in out
    monkeypatch.setattr(remote, "follow", original)
    ran = len(account.ran("deploy.sh"))
    code, out, err = upgrade("--done-by-hand", "coa-phase-2", "--reason", BY_HAND_REASON)
    assert code == 0, (out + err)[-600:]
    step = _steps(work, release)["coa-phase-2"]
    assert len(account.ran("deploy.sh")) == ran and step["by_hand"] and "lost" not in step and step["attempts"] == 1


def test_a_step_whose_job_is_still_running_is_not_recorded_as_done_by_hand(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "sleep": 2})
    specs = upgrade_module.SPECS
    monkeypatch.setattr(upgrade_module, "SPECS", tuple(
        upgrade_module.Spec(**{**spec.__dict__, "wait_minutes": 0.005}) if spec.id == "coa-phase-1" else spec for spec in specs
    ))
    code, out, _ = upgrade()
    assert code == 1 and "还在跑" in out and _steps(work, release)["coa-phase-1"]["status"] == "running"
    code, out, _ = upgrade("--done-by-hand", "coa-phase-1", "--reason", BY_HAND_REASON)
    assert code == 1 and "coa-phase-1 的作业还在主机上跑" in out
    assert "by_hand" not in _steps(work, release)["coa-phase-1"]
    # 等它自己做完：照常接着跟同一个作业
    monkeypatch.setattr(upgrade_module, "SPECS", specs)
    code, out, _ = upgrade()
    assert code == 0, out
    assert len(account.ran("deploy.sh", "--phase", "1")) == 1
