"""从零部署停下来让操作者做一件事的每一处：照它说的做完，重跑（或用 ``--continue-from`` 接着做）走得通。

要防的是：工具让人做一件事，做完之后工具自己的检查又拒绝往下走（升级命令的同一类用例在 ``test_deploy_upgrade.py`` 末尾几组）。
从零部署里这个形状有三处，都在换标签续跑时：

- 新标签的变量清单去掉了某项输入，参数库里还留着它（按旧标签记的）：``inputs`` 不整份拒绝，走到写着“先把值记下来”的开始关口。
- Launchpad 按旧标签建到一半：让人“回到旧标签把这一步做完”时，旧标签还能跑，不被记成“已经续跑过”。
- 新标签换了由检出推出的值（构建输入）：这一项不能写进输入文件，停下时给出新值和整条 ``inputs set`` 命令。

后一半把其余的停点过一遍：各有一条“照做之后同一条命令做完”。
"""

from __future__ import annotations

import json
import pathlib
import re
import shlex
from typing import Any, Callable

import deploy_fakes
import preflight_fakes as fakes
import pytest
from lpcoa_deploy import up as up_module
from lpcoa_deploy import upinput
from lpcoa_preflight import guard
from test_deploy_up import LOCATION, PASSWORD, RELEASE_BUCKET, fresh, up, work, write_input  # noqa: F401 - 夹具

# ruff: noqa: F811

NEWER = "1.0.11"
RETIRED_ITEM = {
    "id": "retired", "gate": "start", "kind": "confirm", "title": "参数库的部署输入里已经没有 LPCOA_RETIRED_INPUT；它的值记下了",
    "why": "这一版的变量清单里没有它了，它的值后面还要用", "how": "先把它现在的值记下来，再 integration/deploy/lpcoa-deploy inputs remove … LPCOA_RETIRED_INPUT", "who": "操作者",
}  # fmt: skip
RETIRED = f"{NEWER}:retired"
LOCK = "/coa3/v3/deploy/record/lock"


def _newer(fresh: Any, release: Any, version: str = NEWER, items: list[dict[str, Any]] | None = None, change: dict[str, str] | None = None) -> tuple[str, str]:
    """修了一处、打了新标签（带它的一次性步骤清单）。返回（旧标签，旧提交）。"""
    files = {f"integration/deploy/FIXED-{version}": "a fix\n", f"integration/deploy/upgrades/{version}.json": deploy_fakes.conditions_file(version, items or []), **(change or {})}
    earlier = deploy_fakes.next_tag(release, version, change=files)
    fresh.set_health(status="ok", version=version, sha=release.commit)
    return earlier


def _checkout(release: Any, commit: str) -> None:
    deploy_fakes._git(release.repo, "checkout", "-q", "--detach", commit)  # noqa: SLF001


def _printed_command(out: str) -> list[str]:
    """停下时打出来的那条 ``lpcoa-deploy inputs set … --execute``，拆成参数：测试照抄它，不自己拼。"""
    found = re.findall(r"integration/deploy/lpcoa-deploy (inputs set .*? --execute)", out)
    assert len(found) == 1, out[-1500:]
    return shlex.split(found[0])


# ---- 新标签去掉了一项输入 ----------------------------------------------------------------------


def test_a_newer_tag_that_dropped_an_input_reaches_its_start_gate_and_goes_on_once_the_item_is_done(deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    """去掉旧输入是开始关口的条目（值要先记下来，写在条目里）：续跑的第一次运行走到关口、把条目打出来，不在读输入那一步被整份拒绝。"""
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    fresh.seed_inputs({"LPCOA_RETIRED_INPUT": "kept-for-later"})  # 旧标签的变量清单里有它，是那时记下的
    old_tag, old_commit = _newer(fresh, release, items=[RETIRED_ITEM])
    fresh.set_rules()
    before, journal, commands = dict(fresh.parameters), len(fresh.journal()), len(fresh.commands)

    code, out, err = up("--continue-from", old_tag)
    assert code == 1 and "拒绝运行" not in out + err, out + err
    assert "停在第 4 步 gate-start" in out and "停在第 2 步 inputs" not in out
    assert "参数库里有这一版的变量清单里没有的名字：LPCOA_RETIRED_INPUT" in out
    assert "先把它现在的值记下来，再" in out and f"--confirm {RETIRED}" in out
    # 什么都没有动：参数库一项没变（没有锁，没有换部署记录），没有跑下层工具，没有碰主机（构建主机没有为这一眼开机）
    assert fresh.parameters == before and len(fresh.journal()) == journal and len(fresh.commands) == commands
    assert fresh.record()["tag"] == old_tag

    # 只给确认、没有照做：还是停在这一关，说的是输入还不对
    code, out, _ = up("--confirm", RETIRED)
    assert code == 1 and "停在第 4 步 gate-start" in out and "LPCOA_RETIRED_INPUT" in out and fresh.parameters == before

    # 照条目做完（值记下了，去掉这一项），带确认重跑：做完
    code, out, err = deploy("inputs", "remove", *LOCATION, "--profile", "operator", "LPCOA_RETIRED_INPUT", "--execute")
    assert code == 0, out + err
    code, out, err = up("--confirm", RETIRED)
    assert code == 0, (out + err)[-1500:]
    assert (fresh.record()["tag"], fresh.record()["state"]) == (release.tag, "done")
    assert "LPCOA_RETIRED_INPUT" not in (fresh.build_root / "lpcoa-v3.env").read_text(encoding="utf-8")
    assert json.loads((work / f"up-{old_tag}.json").read_text(encoding="utf-8"))["superseded_by"] == release.tag
    del old_commit


def test_a_dropped_input_that_no_item_speaks_of_is_removed_as_the_gate_says_and_the_run_goes_on(deploy: Any, up: Any, fresh: Any, release: Any) -> None:
    """新版本的清单没有哪一条说到这一项（清单漏了，或者是人自己写进参数库的）：关口说用 inputs remove 去掉，去掉之后不用确认什么。"""
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    fresh.seed_inputs({"LPCOA_RETIRED_INPUT": "x"})
    old_tag, _ = _newer(fresh, release)
    fresh.set_rules()
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "停在第 4 步 gate-start" in out and "没有哪一条说到的，用 inputs set、inputs remove 改好" in out and "--confirm" not in out.split("停在第 4 步")[1]
    assert deploy("inputs", "remove", *LOCATION, "--profile", "operator", "LPCOA_RETIRED_INPUT", "--execute")[0] == 0
    code, out, err = up()
    assert code == 0, (out + err)[-800:]


ACCOUNTS_ITEM = {
    "id": "accounts", "gate": "start", "kind": "confirm", "title": "读数据的测试账户写进了部署输入", "why": "升级中的读数冒烟要用它",
    "how": "integration/deploy/lpcoa-deploy inputs set … LPCOA_SMOKE_USER_LOGIN=<登录名> LPCOA_SMOKE_USER_PASSWORD_PARAMETER=<参数名>", "who": "操作者",
}  # fmt: skip


def test_inputs_written_to_the_store_as_a_start_item_asks_do_not_stop_the_continued_run(deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    """开始关口的条目让人用 ``inputs set`` 把测试账户写进参数库时，续跑不因此停下。

    从零部署拿输入文件和参数库比，只比两边都有的项：参数库里多出来的不算“变了”，带确认重跑做完。读数的那一步看的是输入文件，
    它说“把两项填进输入文件，再跑同一条命令”，照做（与参数库里的值相同）之后也做了。
    """
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE)
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    old_tag, _ = _newer(fresh, release, items=[ACCOUNTS_ITEM])
    fresh.set_rules()
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "停在第 4 步 gate-start" in out and "inputs set" in out
    account = ("LPCOA_SMOKE_USER_LOGIN=smoke-reader", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER=lpcoa-smoke-reader-password-v3")
    assert deploy("inputs", "set", *LOCATION, "--profile", "operator", *account, "--execute")[0] == 0
    code, out, err = up("--confirm", f"{NEWER}:accounts")
    assert code == 0, (out + err)[-1200:]
    steps = json.loads((work / f"up-{release.tag}.json").read_text(encoding="utf-8"))["steps"]
    assert steps["interceptor-smoke"]["status"] == "skipped" and "把这两项填进输入文件之后再跑同一条命令" in steps["interceptor-smoke"]["message"]
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE, **dict(pair.split("=") for pair in account))
    code, out, err = up()
    assert code == 0, (out + err)[-1200:]
    assert len(fresh.ran("coa-wiring", "smoke-user-token", "--require-interceptor")) == 1 and "跳过、没有做的步骤" not in out


def test_past_the_start_gate_and_in_a_plain_run_a_name_outside_the_list_is_still_refused(up: Any, fresh: Any, release: Any) -> None:
    """只有换标签续跑、开始关口还没过时放到关口去说。不是续跑的运行里参数库不该有清单之外的名字；过了关口再冒出来的，照旧整份拒绝。"""
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    fresh.seed_inputs({"LPCOA_RETIRED_INPUT": "x"})
    journal = len(fresh.journal())
    code, _, err = up()
    assert code == 2 and "LPCOA_RETIRED_INPUT 不在变量清单里" in err and "先记下来" in err and len(fresh.journal()) == journal

    old_tag, _ = _newer(fresh, release, items=[RETIRED_ITEM])
    assert up("--continue-from", old_tag)[0] == 1  # 停在开始关口
    del fresh.parameters["/coa3/v3/deploy/inputs/LPCOA_RETIRED_INPUT"]
    fresh.seed_inputs({})
    code, out, _ = up("--confirm", RETIRED)
    assert code == 1 and "pre-3" in out  # 过了开始关口，停在原来那一处（规则没清）
    fresh.seed_inputs({"LPCOA_RETIRED_INPUT": "back-again"})
    journal = len(fresh.journal())
    code, _, err = up()
    assert code == 2 and "LPCOA_RETIRED_INPUT 不在变量清单里" in err and len(fresh.journal()) == journal


def test_a_line_of_the_input_file_that_this_version_no_longer_has_says_what_to_do_and_removing_it_is_enough(up: Any, fresh: Any, write_input: Any) -> None:
    """新标签去掉的输入项也可能还写在输入文件里（它原来可以是必填项）：拒绝的话要说清是去掉这一行，去掉之前看哪里。"""
    write_input(LPCOA_RETIRED_INPUT="kept-for-later")
    code, _, err = up()
    assert code == 2 and fresh.calls == []
    (problem,) = [line for line in err.splitlines() if "LPCOA_RETIRED_INPUT" in line]
    assert "这一版去掉了的输入项" in problem and "升级清单和版本说明" in problem and "先记下来" in problem and "再从 up.env 里去掉这一行" in problem
    write_input()
    code, out, err = up()
    assert code == 0, (out + err)[-800:]


# ---- Launchpad 按旧标签建到一半：两条路都走得通 ----------------------------------------------------


def _launchpad_half_built(up: Any, fresh: Any, release: Any) -> tuple[str, str]:
    """旧标签的 Launchpad 那一步失败在半路（主机栈建成了，负载均衡栈没有）；另一处的修复打成了新标签。"""
    fresh.set_rules({"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1
    stacks = fresh.made_stacks()
    stacks["launchpad-cn-host-state-v3"] = {"status": "CREATE_COMPLETE", "outputs": {}}
    stacks["launchpad-cn-ec2-v3"] = {"status": "CREATE_COMPLETE", "outputs": {}}
    (fresh.home / "stacks.json").write_text(json.dumps(stacks), encoding="utf-8")
    earlier = _newer(fresh, release)
    fresh.set_rules()
    return earlier


def test_going_back_to_the_old_tag_to_finish_launchpad_as_the_stop_says_works(deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    """停下时说的第一条路：回到旧标签的检出把 Launchpad 这一步做完，再续跑。这次续跑还什么都没有动，旧标签要还能跑。"""
    old_tag, old_commit = _launchpad_half_built(up, fresh, release)
    new_commit = release.commit
    journal = len(fresh.journal())
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "停在第 2 步 inputs" in out and f"Launchpad 按 {old_tag} 建到一半" in out
    assert f"回到 {old_tag} 的检出重跑 {old_tag} 的那条命令把 Launchpad 这一步做完" in out and len(fresh.journal()) == journal
    assert "superseded_by" not in json.loads((work / f"up-{old_tag}.json").read_text(encoding="utf-8"))

    # 照做：旧标签的检出、旧标签的那条命令。Launchpad 做完，它接着往下做，停在新标签要修的那一处
    _checkout(release, old_commit)
    fresh.set_health(status="ok", version=old_tag[1:], sha=old_commit)
    fresh.set_rules({"tool": "cn_service_runtime_policy.py", "starts": ["verify"], "exit": 1})
    code, out, err = deploy("up", *LOCATION, "--tag", old_tag, "--work", work, "--profile", "operator")
    assert code == 1 and "拒绝运行" not in err and "停在" in out and "service-policy-verify" in out, (out + err)[-800:]
    old_steps = json.loads((work / f"up-{old_tag}.json").read_text(encoding="utf-8"))["steps"]
    assert len(fresh.ran("uv", "apply")) == 2 and old_steps["launchpad-apply"]["status"] == "passed"

    # 再回到新标签续跑：按旧标签现在做到的地方接（Launchpad 已经整个建好，留着），读过差异之后做完
    _checkout(release, new_commit)
    fresh.set_health(status="ok", version=NEWER, sha=new_commit)
    fresh.set_rules()
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "gate-coa" in out and "launchpad-apply" in out.split("其余的在新标签下重做")[0]
    code, out, err = up("--confirm", "up:diff-read")
    assert code == 0, (out + err)[-1500:]
    assert len(fresh.ran("uv", "apply")) == 2 and len(fresh.ran("host-update.sh")) == 2  # Launchpad 没有重建；控制台更新到新标签
    assert (fresh.record()["tag"], fresh.record()["state"]) == (release.tag, "done")

    # 新标签开始之前的核对通过之后，旧标签不能再跑
    _checkout(release, old_commit)
    code, _, err = deploy("up", *LOCATION, "--tag", old_tag, "--work", work, "--profile", "operator")
    assert code == 2 and f"已经用 {release.tag} 续跑过" in err


@pytest.mark.parametrize("named", ["the old tag", "the tag that never started"])
def test_a_third_tag_continues_the_old_tags_deployment_when_the_second_never_got_past_its_checks(named: str, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    """没接手的续跑什么都没做：再打一个标签时，没做完的仍然是旧标签的部署。提示指着旧标签；点了中间那个标签也接到旧标签上。"""
    old_tag, _ = _launchpad_half_built(up, fresh, release)
    assert up("--continue-from", old_tag)[0] == 1  # 停在开始之前的核对：没有接手
    stalled = release.tag
    _newer(fresh, release, "1.0.12")
    code, _, err = up()
    assert code == 2 and f"有 {old_tag} 没做完的部署" in err and f"--continue-from {old_tag}；" in err and stalled not in err
    given = old_tag if named == "the old tag" else stalled
    for _ in range(2):  # 同一条命令重跑也不被“不是从它续过来的”挡住
        code, out, err = up("--continue-from", given)
        assert code == 1 and f"用 {release.tag} 接着做 {old_tag}" in out and f"Launchpad 按 {old_tag} 建到一半" in out, out + err
    state = json.loads((work / f"up-{release.tag}.json").read_text(encoding="utf-8"))
    assert state["facts"]["continued_from"]["tag"] == old_tag and state["facts"]["continued_chain"] == [state["facts"]["continued_from"]]


# ---- 新标签换了由检出推出的值：停下时给出整条命令，照抄就过 ------------------------------------------


def test_values_the_newer_checkout_derives_are_recorded_with_the_command_the_stop_prints(deploy: Any, up: Any, fresh: Any, release: Any) -> None:
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    wheel = "torch/torch-2.1+cpu-cp312-linux_x86_64.whl"
    sums = "".join(f"{deploy_fakes.build_input_digest(relative)}  {relative}\n" for relative in (*deploy_fakes.BUILD_INPUTS[:2], wheel))
    old_tag, _ = _newer(fresh, release, change={"platform/buildhost/host/build-inputs.sha256": sums})
    fresh.set_rules()
    code, out, _ = up("--continue-from", old_tag)
    # 不悄悄换；这一项不能写进输入文件，所以不说“改输入文件”，说的是新值和整条命令
    assert code == 1 and "停在第 2 步 inputs" in out and "SCL_IMAGE_TORCH_FIND_LINKS 与参数库里已经记下的不同" in out
    assert f"这份检出（{release.tag}）推出的" in out and "不用写进输入文件" in out and "把输入文件改回去" not in out
    argv = _printed_command(out)
    assert any(word.startswith("SCL_IMAGE_TORCH_FIND_LINKS=") and "torch-2.1%2Bcpu" in word for word in argv)
    code, text, err = deploy(*argv)
    assert code == 0, text + err
    code, out, err = up()
    assert code == 0, (out + err)[-1500:]
    uploaded = [row["argv"][2] for row in fresh.ran("aws", "s3", "cp") if row["argv"][3].startswith("s3://")]
    assert uploaded[-3:] == [str(pathlib.Path(row).parent / pathlib.Path(row).name) for row in uploaded[-3:]] and uploaded[-1].endswith("torch-2.1+cpu-cp312-linux_x86_64.whl")
    assert "torch-2.1%2Bcpu" in fresh.inputs()["SCL_IMAGE_TORCH_FIND_LINKS"]


def test_an_input_changed_on_purpose_is_recorded_with_the_command_the_stop_prints(deploy: Any, up: Any, fresh: Any, write_input: Any) -> None:
    """写在输入文件里的一项改了，和原来写着、现在去掉了（取回默认值）的一项：都给出整条命令，照抄之后同一条命令接着做。"""
    write_input(LPCOA_VPC_CIDR="10.7.0.0/16")
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    fresh.set_rules()
    write_input(LPCOA_VPC_CIDR="10.9.0.0/16")
    code, out, _ = up()
    assert code == 1 and "输入文件给出的 LPCOA_VPC_CIDR 与参数库里已经记下的不同" in out and "把输入文件改回去" in out
    argv = _printed_command(out)
    assert "LPCOA_VPC_CIDR=10.9.0.0/16" in argv
    assert deploy(*argv)[0] == 0
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1 and fresh.inputs()["LPCOA_VPC_CIDR"] == "10.9.0.0/16"  # 过了 inputs，停在原来那一处

    write_input()  # 去掉这一行：现在取的是默认值
    fresh.set_rules()
    code, out, _ = up()
    assert code == 1 and "输入文件里没有写、取默认值或由别的项推出的 LPCOA_VPC_CIDR 与参数库里已经记下的不同" in out
    argv = _printed_command(out)
    assert "LPCOA_VPC_CIDR=10.1.0.0/16" in argv
    assert deploy(*argv)[0] == 0
    code, out, err = up()
    assert code == 0, (out + err)[-800:]


def test_a_range_found_overlapping_after_it_was_recorded_names_both_places_to_change(deploy: Any, up: Any, fresh: Any, write_input: Any) -> None:
    """输入已经记进参数库之后、VPC 还没建，账号里多出一个重叠的 VPC：只说“改输入文件”的话，照做会被“与记下的不同”再拦一次。"""
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "1n"], "exit": 1})
    assert up()[0] == 1
    fresh.set_rules()
    fresh.vpcs = [*fresh.vpcs, "10.1.128.0/20"]
    code, out, _ = up()
    assert code == 1 and "与账号里已有的 VPC 的网段重叠：10.1.128.0/20。在输入文件里另给一个网段" in out and "这一项已经记在参数库里，同时改参数库" in out
    argv = [word.replace("<新网段>", "10.9.0.0/16") for word in _printed_command(out)]
    assert "LPCOA_VPC_CIDR=10.9.0.0/16" in argv
    write_input(LPCOA_VPC_CIDR="10.9.0.0/16")
    assert deploy(*argv)[0] == 0
    code, out, err = up()
    assert code == 0, (out + err)[-800:]


def test_another_model_key_object_is_recorded_with_the_command_the_stop_prints(deploy: Any, up: Any, fresh: Any, write_input: Any) -> None:
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    fresh.set_rules()
    other = fakes.SECRET_ARN.replace("llm-gateway-key", "llm-gateway-key-two")
    assert other != fakes.SECRET_ARN and guard._SECRET_ARN.fullmatch(other)  # noqa: SLF001
    fresh.secrets["lpcoa-v3-llm-api-key-2"] = other
    write_input(UP_LLM_API_KEY_SECRET="lpcoa-v3-llm-api-key-2")
    code, out, _ = up()
    assert code == 1 and "UP_LLM_API_KEY_SECRET 指的密钥对象不是参数库里已经记下的那一个" in out and "把输入文件改回去" in out
    argv = _printed_command(out)
    assert f"SCL_LLM_API_KEY_SECRET_ARN={other}" in argv
    assert deploy(*argv)[0] == 0
    code, out, err = up()
    assert code == 0, (out + err)[-800:]
    assert fresh.inputs()["SCL_LLM_API_KEY_SECRET_ARN"] == other


# ---- 部署做完、接线没做完，又打了新标签 -----------------------------------------------------------


def test_a_deployment_that_is_done_but_not_wired_is_finished_with_the_old_tag_as_the_refusal_says(deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "coa-wiring", "starts": ["create-target"], "exit": 1})
    assert up()[0] == 1  # 接线排在部署记录之后：记录已经是完成
    old_tag, old_commit = _newer(fresh, release)
    fresh.set_rules()
    code, _, err = up("--continue-from", old_tag)
    assert code == 2 and "已经做完（部署记录是完成）：换版本用 lpcoa-deploy upgrade" in err
    # 话里点的步骤都是步骤表里有的
    steps = {spec.id for spec in up_module.SPECS}
    assert set(up_module.WIRING_STEPS) <= steps and all(step in err for step in up_module.WIRING_STEPS) and "namespace-pin" not in err
    assert f"{old_tag} 做得完的，先在它的检出里重跑它的那条命令把它做完，再升级" in err and "升级到新标签之后 up 接不上" in err
    _checkout(release, old_commit)
    code, out, err = deploy("up", *LOCATION, "--tag", old_tag, "--work", work, "--profile", "operator")
    assert code == 0, (out + err)[-800:]
    assert len(fresh.ran("coa-wiring", "register-catalog")) == 1


# ---- 其余的停点：照它说的做完，同一条命令做完 ------------------------------------------------------

Repair = Callable[[], None]


def _no_model_key(fresh: Any, **_: Any) -> Repair:
    saved = dict(fresh.secrets)
    fresh.secrets.clear()
    return lambda: fresh.secrets.update(saved)


def _no_password(fresh: Any, **_: Any) -> Repair:
    saved = fresh.parameters.pop(PASSWORD)
    return lambda: fresh.parameters.__setitem__(PASSWORD, saved)


def _plain_password(fresh: Any, **_: Any) -> Repair:
    fresh.parameters[PASSWORD]["Type"] = "String"
    return lambda: fresh.parameters[PASSWORD].update(Type="SecureString")  # 删掉重建成 SecureString


def _no_tool(fresh: Any, monkeypatch: pytest.MonkeyPatch, **_: Any) -> Repair:
    monkeypatch.setattr(up_module, "LOCAL_TOOLS", (*up_module.LOCAL_TOOLS, "lpcoa-no-such-compiler"))

    def install() -> None:
        tool = fresh.localbin / "lpcoa-no-such-compiler"
        tool.write_text("#!/bin/sh\n", encoding="utf-8")
        tool.chmod(0o755)

    return install


def _old_boto3(fresh: Any, monkeypatch: pytest.MonkeyPatch, **_: Any) -> Repair:
    monkeypatch.setattr(up_module, "_local_python_problems", lambda: ["这个 python3 里的 boto3（1.26.0）不认得 bedrock-agentcore-control：太旧了。升级 boto3"])
    return lambda: monkeypatch.setattr(up_module, "_local_python_problems", lambda: [])


def _no_bootstrap(fresh: Any, **_: Any) -> Repair:
    saved = fresh.stacks.pop("CDKToolkit")
    return lambda: fresh.stacks.__setitem__("CDKToolkit", saved)  # 做了一次 cdk bootstrap


def _leftover_parameters(fresh: Any, **_: Any) -> Repair:
    fresh.parameters["/coa3/config"] = {"Value": "{}", "Type": "String"}
    return lambda: fresh.parameters.__delitem__("/coa3/config")  # 确实是一套已经拆掉的环境留下的：由人删掉


def _bucket_name_taken(fresh: Any, write_input: Any, **_: Any) -> Repair:
    fresh.foreign_buckets.add(RELEASE_BUCKET)
    return lambda: write_input(LPCOA_LAUNCHPAD_RELEASE_BUCKET=f"{RELEASE_BUCKET}-b")


def _an_older_engine_artifact(release: Any, **_: Any) -> Repair:
    dist = release.repo / "launchpad/policy-engine/dist"
    dist.mkdir(parents=True, exist_ok=True)
    older = [dist / "launchpad-policy-engine-0.0.9-aarch64.tar.gz", dist / "launchpad-policy-engine-0.0.9-aarch64.tar.gz.sha256"]
    for path in older:
        path.write_text("an older build\n", encoding="utf-8")

    def move_away() -> None:
        for path in older:
            path.unlink()

    return move_away


STOPS: dict[str, tuple[Callable[..., Repair], str, str]] = {
    "the model gateway key is not stored": (_no_model_key, "inputs", "缺少模型网关的密钥"),
    "the password is not stored": (_no_password, "inputs", "缺少控制台内置管理员 local-admin 的密码"),
    "the password is a plain parameter": (_plain_password, "inputs", "应当是 SecureString（删掉重建）"),
    "a tool is not installed": (_no_tool, "inputs", "这台机器上没有：lpcoa-no-such-compiler"),
    "boto3 is too old": (_old_boto3, "inputs", "升级 boto3"),
    "the account is not bootstrapped": (_no_bootstrap, "bootstrap", "先在这个账号和区域做一次 cdk bootstrap"),
    "parameters of a removed environment are left": (_leftover_parameters, "inputs", "由人先删掉它们"),
    "the bucket name belongs to another account": (_bucket_name_taken, "release-bucket", "在输入文件里用 LPCOA_LAUNCHPAD_RELEASE_BUCKET 另给一个名字"),
    "an older engine artifact is left in dist": (_an_older_engine_artifact, "engine-artifact", "有旧版本留下的就挪走，再重跑"),
}  # fmt: skip


@pytest.mark.parametrize("stop", sorted(STOPS))
def test_after_doing_what_a_stop_before_the_first_stack_says_the_same_command_finishes(
    stop: str, up: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spoil, step, said = STOPS[stop]
    write_input()
    repair = spoil(fresh=fresh, release=release, write_input=write_input, monkeypatch=monkeypatch)
    code, out, _ = up()
    assert code == 1 and f"步 {step}：" in out and said in out, out[-1200:]
    assert not fresh.ran("addresses.py")  # 一个栈都还没有建
    repair()
    code, out, err = up()
    assert code == 0, (out + err)[-1200:]


def test_a_launchpad_config_that_no_longer_matches_goes_on_once_the_change_is_taken_back(deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    """配置已经写下、这一步却没过（它的核对失败）之后换了凭证的配置名：停下说的是“多半是输入或凭证的配置名改了”，改回去就接着做。"""
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["validate"], "match": ["--launchpad-config"], "exit": 1})
    code, out, _ = up()
    assert code == 1 and "步 launchpad-config：" in out and (work / "deploy-cn.json").exists()
    fresh.set_rules()
    code, out, _ = deploy("up", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "another-profile")
    assert code == 1 and "步 launchpad-config：" in out and "多半是输入或凭证的配置名改了" in out and not fresh.ran("uv", "apply")
    code, out, err = up()
    assert code == 0, (out + err)[-800:]


def test_every_stop_that_tells_the_operator_to_change_the_store_prints_the_whole_command() -> None:
    """让人改参数库的地方不留 ``<名字>=<值>`` 这样的空：值只有工具知道时（由检出推出的），人填不出来。"""
    source = pathlib.Path(up_module.__file__).read_text(encoding="utf-8")
    assert "inputs set <" not in source
    assert source.count("_inputs_set(options, ") == 5  # 三种“与记下的不同”、密钥对象换了、网段重叠
    settings = upinput.Settings(given={"SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v3"}, up={})
    assert not (set(upinput.NOT_GIVEN) & set(settings.given))
