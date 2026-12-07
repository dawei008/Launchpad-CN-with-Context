"""换标签续跑（``up --continue-from``）等于一次升级：新版本清单里的条目在各自的关口问到，核对不过就停在关口上；
不换标签的从零部署没有关口。"""

# ruff: noqa: F811 - 夹具的名字就是参数的名字
from __future__ import annotations

import json
import pathlib
from typing import Any

import deploy_fakes
from lpcoa_deploy import conditions
from lpcoa_deploy import up as up_module
from lpcoa_deploy import upgrade as upgrade_module
from test_deploy_up import _steps, fresh, up, work, write_input  # noqa: F401 - 夹具
from test_deploy_up_continue import NEWER, _console, _count


REPO = pathlib.Path(__file__).resolve().parents[3]


# ---- 新版本的清单 ----------------------------------------------------------------------------------------


def test_a_newer_tag_without_its_checklist_is_refused_like_an_upgrade(
    up: Any, fresh: Any, release: Any, work: pathlib.Path
) -> None:
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    journal = len(fresh.journal())
    old_tag, _ = deploy_fakes.next_tag(
        release, NEWER, change={"integration/deploy/FIXED": "a fix\n"}
    )
    code, out, err = up("--continue-from", old_tag)
    assert (
        code == 2
        and "换标签续跑等于一次升级" in err
        and f"upgrades/{NEWER}.json" in err
    ), out + err
    assert (
        len(fresh.journal()) == journal
        and not (work / f"up-{release.tag}.json").exists()
    )


def _confirm(name: str, gate: str) -> dict[str, str]:
    return {
        "id": name,
        "gate": gate,
        "kind": "confirm",
        "title": f"{gate} 关口的一条",
        "why": "新版要它",
        "how": "照版本说明做",
        "who": "操作者",
    }


def test_the_checklist_of_the_newer_version_is_asked_at_each_of_its_gates(
    up: Any, fresh: Any, release: Any, work: pathlib.Path
) -> None:
    _console(fresh, release)
    fresh.set_rules(
        {"tool": "cn_service_runtime_policy.py", "starts": ["verify"], "exit": 1}
    )
    assert up()[0] == 1  # 两个产品都建好了
    check = {
        "id": "inventory",
        "gate": "console",
        "kind": "check",
        "title": "只读清点",
        "why": "有残留就不能更新",
        "run": [
            "integration/deploy/lpcoa-preflight",
            "post",
            "4b",
            "--env-file",
            "{env_file}",
        ],
    }
    items = [
        _confirm("before", "start"),
        _confirm("coa-side", "coa"),
        check,
        _confirm("after", "finish"),
    ]
    change = {
        "integration/deploy/FIXED": "a fix\n",
        f"integration/deploy/upgrades/{NEWER}.json": deploy_fakes.conditions_file(
            NEWER, items
        ),
    }
    old_tag, _ = deploy_fakes.next_tag(release, NEWER, change=change)
    fresh.set_health(status="ok", version=NEWER, sha=release.commit)
    fresh.set_rules()

    # 开始之前的那一关：新标签什么都还没做
    code, out, _ = up("--continue-from", old_tag)
    assert (
        code == 1
        and "停在第 4 步 gate-start" in out
        and f"--confirm {NEWER}:before" in out
    ), out[-800:]
    assert (
        _count(fresh, "make", "policy-engine-artifact") == 1
        and _count(fresh, "deploy.sh", "--phase", "1") == 1
    )
    # 后面关口的确认不能在这里一起给
    code, out, _ = up("--confirm", f"{NEWER}:before", "--confirm", f"{NEWER}:after")
    assert (
        code == 1
        and f"--confirm {NEWER}:after 给早了：gate-finish 这一关还没有停下来问过" in out
    )
    # COA 那一关：读差异和清单里的条目一起问
    code, out, _ = up("--confirm", f"{NEWER}:before")
    assert (
        code == 1
        and "gate-coa" in out
        and "up:diff-read" in out
        and f"{NEWER}:coa-side" in out
    ), out[-800:]
    assert _count(fresh, "deploy.sh", "--phase", "1") == 1
    # 控制台那一关是一条只读核对，自己跑；然后停在做完之后的那一关，部署记录还不是完成
    code, out, _ = up("--confirm", "up:diff-read", "--confirm", f"{NEWER}:coa-side")
    assert (
        code == 1
        and "gate-finish" in out
        and f"{NEWER}:inventory（核对）" in out
        and f"--confirm {NEWER}:after" in out
    ), out[-800:]
    assert (
        len(
            [
                row
                for row in fresh.ran("host-update.sh")
                if "--dry-run" not in row["argv"]
            ]
        )
        == 1
    )
    assert fresh.record()["state"] == "deploying"
    code, out, err = up("--confirm", f"{NEWER}:after")
    assert code == 0, (out + err)[-600:]
    assert fresh.record()["state"] == "done" and {
        "gate-start",
        "gate-coa",
        "gate-console",
        "gate-finish",
    } <= {
        step for step, row in _steps(work, release).items() if row["status"] == "passed"
    }


def test_a_failing_check_of_the_checklist_stops_before_the_console_host_is_touched(
    up: Any, fresh: Any, release: Any
) -> None:
    _console(fresh, release)
    fresh.set_rules(
        {"tool": "cn_service_runtime_policy.py", "starts": ["verify"], "exit": 1}
    )
    assert up()[0] == 1
    check = {
        "id": "inventory",
        "gate": "console",
        "kind": "check",
        "title": "只读清点",
        "why": "有残留就不能更新",
        "run": [
            "integration/deploy/lpcoa-preflight",
            "leftovers",
            "--env-file",
            "{env_file}",
        ],
    }
    change = {
        "integration/deploy/FIXED": "a fix\n",
        f"integration/deploy/upgrades/{NEWER}.json": deploy_fakes.conditions_file(
            NEWER, [check]
        ),
    }
    old_tag, _ = deploy_fakes.next_tag(release, NEWER, change=change)
    fresh.set_health(status="ok", version=NEWER, sha=release.commit)
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["leftovers"], "exit": 1})
    assert up("--continue-from", old_tag)[0] == 1  # 读差异那一关
    code, out, _ = up("--confirm", "up:diff-read")
    assert code == 1 and "gate-console" in out and not fresh.ran("host-update.sh"), out[
        -800:
    ]
    # 关口不是只读核对的那一类：没有放行
    code, out, _ = up(
        "--override", "gate-console", "--reason", "清点的结果我看过，是误报"
    )
    assert (
        code == 1
        and "--override 不能用于 gate-console" in out
        and not fresh.ran("host-update.sh")
    )


def test_the_one_time_steps_of_the_newer_version_are_asked_before_the_console_host_is_updated(up: Any, fresh: Any, release: Any) -> None:  # noqa: F811
    """旧标签把 Launchpad 整个建好了。新标签的清单里有一条“更新控制台主机之前”的一次性步骤
    （例如先把主机上的策略引擎程序换掉）。用 ``upgrade`` 升到这个版本会在 ``gate-console`` 停下等人确认；
    ``--continue-from`` 走的是同一段更新，应当问同一件事。
    """
    import deploy_fakes  # noqa: PLC0415

    _console(fresh, release)
    fresh.set_rules({"tool": "cn_service_runtime_policy.py", "starts": ["verify"], "exit": 1})
    assert up()[0] == 1  # 两个产品都建好了
    item = {"id": "engine-binary", "gate": "console", "kind": "confirm", "title": "主机上的策略引擎程序换成新的", "why": "新版的控制台要它", "how": "照报告做", "who": "操作者"}
    version = "1.0.11"
    earlier = deploy_fakes.next_tag(release, version, change={f"{conditions.DIRECTORY}/{version}.json": deploy_fakes.conditions_file(version, [item])})
    fresh.set_health(status="ok", version=version, sha=release.commit)
    fresh.set_rules()
    code, out, _ = up("--continue-from", earlier[0])
    assert code == 1 and "换标签续跑等于一次升级，这次要过的关口" in out and "1.0.11:engine-binary（gate-console）" in out  # 一开始就说要问什么
    assert up("--confirm", "up:diff-read")[0] == 1  # 读过差异；COA 更新完，停在控制台那一关
    code, out, err = up()
    updated = [row for row in fresh.ran("host-update.sh") if "--dry-run" not in row["argv"]]
    assert not updated and code == 1 and "engine-binary" in out, f"退出码 {code}；控制台主机已经更新了 {len(updated)} 次，没有问过这一条"
    assert "gate-console" in out and "--confirm 1.0.11:engine-binary" in out and not fresh.ran("host-update.sh")
    code, out, err = up("--confirm", "1.0.11:engine-binary")
    assert code == 0, (out + err)[-400:]
    assert len([row for row in fresh.ran("host-update.sh") if "--dry-run" not in row["argv"]]) == 1


def test_a_deployment_from_nothing_has_no_gate(
    up: Any, fresh: Any, release: Any, work: pathlib.Path
) -> None:
    """不换标签的那条路不读清单：发布检出里有当前版本的清单并且带条目，``up`` 照样一次走完。"""
    item = _confirm("only-for-upgrades", "start")
    path = release.repo / f"integration/deploy/upgrades/{release.tag[1:]}.json"
    assert path.exists(), "夹具里目标版本应当带着清单"
    assert up()[0] == 0
    steps = _steps(work, release)
    assert not {"gate-start", "gate-coa", "gate-console", "gate-finish"} & set(
        steps
    ) and item["id"] not in json.dumps(steps)


def test_every_gate_a_list_in_the_repository_names_is_asked_by_both_commands() -> None:
    gates = {item.gate for path in sorted((REPO / conditions.DIRECTORY).glob("*.json")) for item in conditions.load_version(REPO, path.stem)}
    assert gates <= set(conditions.GATES)  # 仓库里可以一份清单也不带：这里只核对带着的那些
    for table in (upgrade_module.SPECS, up_module.SPECS):
        assert {f"gate-{gate}" for gate in conditions.GATES} <= {spec.id for spec in table}


# ---- 连着换两次标签 --------------------------------------------------------------------------------------


def _list_of(version: str, items: list[dict[str, str]]) -> dict[str, str]:
    """假的下一版带的那份清单：路径由版本号拼出来。"""
    return {f"{conditions.DIRECTORY}/{version}.json": deploy_fakes.conditions_file(version, items)}


def test_the_list_of_a_version_that_was_itself_continued_and_never_reached_its_gate_is_still_asked(up: Any, fresh: Any, release: Any) -> None:  # noqa: F811
    """第一个标签把 Launchpad 整个建好了。第二个标签（清单里有一条“更新控制台主机之前”）续跑，还没到控制台那一关就又
    停下、又修了一次。第三个标签接着做：控制台主机这时还是第一个标签的，更新它跨过了第二个版本，那一条应当照样问。
    """
    _console(fresh, release)
    fresh.set_rules({"tool": "cn_service_runtime_policy.py", "starts": ["verify"], "exit": 1})
    assert up()[0] == 1  # 两个产品都建好了
    fresh.set_rules()
    item = {"id": "engine-binary", "gate": "console", "kind": "confirm", "title": "主机上的策略引擎程序换成新的", "why": "新版的控制台要它", "how": "照报告做", "who": "操作者"}
    first = deploy_fakes.next_tag(release, "1.0.11", change=_list_of("1.0.11", [item]))
    code, out, _ = up("--continue-from", first[0])
    assert code == 1 and "1.0.11:engine-binary（gate-console）" in out and "gate-coa" in out  # 第二个标签停在读差异，没到控制台那一关
    second = deploy_fakes.next_tag(release, "1.0.12", change=_list_of("1.0.12", []))
    fresh.set_health(status="ok", version="1.0.12", sha=release.commit)
    assert up("--continue-from", second[0])[0] == 1  # 读差异
    code, out, err = up("--confirm", "up:diff-read")
    updated = [row for row in fresh.ran("host-update.sh") if "--dry-run" not in row["argv"]]
    assert not updated and code == 1 and "1.0.11:engine-binary" in out, f"退出码 {code}；控制台主机从第一个标签直接更新到了第三个，1.0.11 的那一条没有问"
