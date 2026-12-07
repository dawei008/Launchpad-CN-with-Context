"""用更新的标签续跑（``up --continue-from``）：真跑到一半发现工具或产品要修，修完是一个新标签，接着做，不从头来。

每一步已通过的结果在新标签下还作不作数，定在 ``up.ON_NEW_TAG``；这里测的是这张表的后果。
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import deploy_fakes
import preflight_fakes as fakes
import pytest
from lpcoa_deploy import up as up_module
from test_deploy_up import LAUNCHPAD_STACKS, LOCATION, _effects, _steps, fresh, up, work, write_input  # noqa: F401 - 夹具

NEWER = "1.0.11"


def _console(fresh: Any, release: Any) -> None:  # noqa: F811
    """Launchpad 的主机栈报出它的实例（续跑时要经命令通道上去更新控制台）。"""
    effects = [effect for effect in _effects(release) if effect["tool"] != "uv"]
    launchpad = {name: {} for name in LAUNCHPAD_STACKS}
    launchpad["launchpad-base-v3"] = {"GatewayRoleArn": fakes.GATEWAY_ROLE}
    launchpad["launchpad-cn-ec2-v3"] = {"InstanceId": deploy_fakes.CONSOLE_INSTANCE}
    fresh.set_effects(*effects, {"tool": "uv", "match": ["apply"], "stacks": launchpad, "files": [{"after": "--state", "text": json.dumps({"status": "platform_ready"})}]})


def _fixed(fresh: Any, release: Any) -> tuple[str, str]:  # noqa: F811
    """修了一处、打了新标签；控制台更新之后报的是新版本。"""
    change = {"integration/deploy/FIXED": "a fix\n", f"integration/deploy/upgrades/{NEWER}.json": deploy_fakes.conditions_file(NEWER, [])}
    earlier = deploy_fakes.next_tag(release, NEWER, change=change)
    fresh.set_health(status="ok", version=NEWER, sha=release.commit)
    return earlier


def _count(fresh: Any, tool: str, *parts: str) -> int:  # noqa: F811
    return len(fresh.ran(tool, *parts))


def test_the_table_decides_every_step_and_no_changing_step_is_left_to_a_default() -> None:
    assert list(up_module.ON_NEW_TAG) == [spec.id for spec in up_module.SPECS]
    assert set(up_module.ON_NEW_TAG.values()) == {up_module.KEEP, up_module.REDO, up_module.WITH_LAUNCHPAD, up_module.IF_SAME_BUILD_INPUTS}
    kept = {step for step, policy in up_module.ON_NEW_TAG.items() if policy == up_module.KEEP}
    # 留着的：与标签无关的资源，和守着它们的那几条 pre。别的都重做（Launchpad 的四步、构建输入的上传有自己的条件）
    assert kept == {"release-bucket", "snapshot-before", "pre-1", "addresses", "pre-1n", "network", "pre-2", "buildhost", "pre-5b", "service-identity"}
    # 绑在专用 runtime 上的几步重做（新标签可能把它换掉）；接线的几步带不过来，如实写成重做
    for step in ("log-retention", "pre-5e", "service-policy-put", "service-policy-verify", "service-enable", "pre-5j", "gateway-target", "channel-smoke", "register-catalog", "data-smoke"):
        assert up_module.ON_NEW_TAG[step] == up_module.REDO, step
    # 从检出里出来的东西没有一样是留着的
    for step in ("engine-artifact", "send-bundle", "host-setup", "host-inputs-1", "host-inputs-2", "coa-phase-1", "coa-phase-2-start", "coa-phase-2", "store-inputs", "record"):
        assert up_module.ON_NEW_TAG[step] == up_module.REDO, step
    for step in ("launchpad-config", "pre-4b", "launchpad-plan", "launchpad-apply"):
        assert up_module.ON_NEW_TAG[step] == up_module.WITH_LAUNCHPAD, step


def test_a_fix_found_before_anything_of_coa_exists_is_picked_up_and_the_stacks_already_built_stay(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:  # noqa: F811
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1  # 停在阶段一之前：地址栈、构建主机、构建输入、主机上的检出都有了
    old_tag, old_commit = _fixed(fresh, release)
    fresh.set_rules()

    # 不明说就不接：新标签在这个工作目录里是另一份状态文件
    code, _, err = up()
    assert code == 2 and f"有 {old_tag} 没做完的部署" in err and f"--continue-from {old_tag}" in err
    code, out, err = up("--continue-from", old_tag)
    assert code == 0, out + err
    assert f"用 {release.tag} 接着做 {old_tag}" in out and "留着、不重做的" in out

    # 留着的没有再做；从检出里出来的重做了
    assert _count(fresh, "addresses.py", "deploy") == 1 and _count(fresh, "buildhost.py", "deploy") == 1
    assert len([row for row in fresh.ran("aws", "s3", "cp") if row["argv"][3].startswith("s3://")]) == 3  # 构建输入的清单没变：不再上传
    assert _count(fresh, "make", "policy-engine-artifact") == 2
    bundles = fresh.ran("buildhost.py", "send-bundle")
    assert [row["argv"][row["argv"].index("--ref") + 1] for row in bundles] == [old_tag, release.tag]
    assert all("--base" not in row["argv"] for row in bundles)  # 每个标签送的都是完整的包：控制台主机取的也是它
    assert [row["argv"][-1] for row in fresh.ran("fetch-bundle.sh")] == [old_commit, release.commit]
    assert _count(fresh, "deploy.sh", "--phase", "1") == 1 and _count(fresh, "deploy.sh", "--phase", "2") == 1
    assert all(str(fresh.source_root / release.commit) in row["cwd"] for row in fresh.ran("deploy.sh"))
    # 还没有 COA 的栈：差异仍然是“只有新建”，没有要人读的那一关；控制台是按新标签建的，不用更新
    assert "gate-coa（本机）" in out and "续跑开始时 COA 还没有栈" in out and not fresh.ran("host-update.sh")
    assert json.loads((work / "deploy-cn.json").read_text(encoding="utf-8"))["parameters"]["GitCommit"] == release.commit

    # 参数库和部署记录是新标签的，记着从哪个标签续的；旧的状态文件不能再用
    stored, record = fresh.inputs(), fresh.record()
    assert (stored["LPCOA_RELEASE_TAG"], stored["SCL_EXPECT_COMMIT"]) == (release.tag, release.commit)
    assert (record["tag"], record["state"], record["continued_from"]) == (release.tag, "done", f"{old_tag}@{old_commit}")
    assert json.loads((work / f"up-{old_tag}.json").read_text(encoding="utf-8"))["superseded_by"] == release.tag
    assert (work / f"snapshot-{release.tag}-before.json").exists()
    assert fresh.ran("lpcoa-preflight", "snapshot")[0]["argv"][2] == str(work / f"snapshot-{old_tag}-before.json")  # 部署前的快照只拍过一张
    assert len([row for row in fresh.ran("lpcoa-preflight", "snapshot") if "-before.json" in row["argv"][2]]) == 1


def test_with_coa_partly_built_a_person_reads_the_diff_and_phase_one_is_updated_in_place(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:  # noqa: F811
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "5b"], "exit": 1})
    assert up()[0] == 1  # 阶段一做完了
    old_tag, _ = _fixed(fresh, release)
    # 新标签下的差异不再是全部新建：有一处修改（修的就是它）
    fresh.set_rules({"tool": "pnpm", "output": "Stack coa3-v3-identity\n[~] AWS::ECS::TaskDefinition Entry"})
    # 确认不能预先给：这一关还没停下来问过
    code, out, _ = up("--continue-from", old_tag, "--confirm", "up:diff-read")
    assert code == 1 and "--confirm up:diff-read 给早了：gate-coa 这一关还没有停下来问过" in out and _count(fresh, "make", "policy-engine-artifact") == 1
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "gate-coa" in out and "up:diff-read" in out and f"从 {old_tag} 到 {release.tag}" in out
    assert _count(fresh, "deploy.sh", "--phase", "1") == 1  # 没读过差异，COA 没有动
    code, out, err = up("--continue-from", old_tag, "--confirm", "up:diff-read")
    assert code == 0, out + err
    assert _count(fresh, "deploy.sh", "--phase", "1") == 2 and _count(fresh, "deploy.sh", "--phase", "2") == 1
    assert _count(fresh, "cn_data_protection.py", "--phase", "1") == 2
    # 读到的输出与记下的相同（原地更新，地址没变）：没有新写，也没有停
    assert fresh.inputs()["LPCOA_IDP_EGRESS_CIDR"] == fakes.good_values()["LPCOA_IDP_EGRESS_CIDR"]


def test_after_launchpad_is_up_both_phases_are_redone_and_the_console_is_updated_not_rebuilt(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:  # noqa: F811
    _console(fresh, release)
    fresh.set_rules({"tool": "cn_service_runtime_policy.py", "starts": ["verify"], "exit": 1})
    assert up()[0] == 1  # 两个产品都建好了，停在资源策略的验证
    config = (work / "deploy-cn.json").read_text(encoding="utf-8")
    old_tag, old_commit = _fixed(fresh, release)
    fresh.set_rules()
    assert up("--continue-from", old_tag)[0] == 1  # COA 已经有栈：先读差异
    code, out, err = up("--continue-from", old_tag, "--confirm", "up:diff-read")
    assert code == 0, out + err

    # COA：两个阶段都原地更新到新提交。Launchpad：不重新建，配置和状态文件原样
    assert _count(fresh, "deploy.sh", "--phase", "1") == 2 and _count(fresh, "deploy.sh", "--phase", "2") == 2
    assert _count(fresh, "uv", "apply") == 1 and _count(fresh, "uv", "plan") == 1
    assert (work / "deploy-cn.json").read_text(encoding="utf-8") == config
    # 控制台主机用升级的那一段更新到新标签：先演练，再更新；之后的健康检查认的是新版本
    updates = fresh.ran("host-update.sh")
    assert [("--dry-run" in row["argv"], row["argv"][row["argv"].index("--ref") + 1]) for row in updates] == [(True, release.tag), (False, release.tag)]
    order = [i for i, row in enumerate(fresh.journal()) if row["tool"] == "host-update.sh"]
    second_phase_two = [i for i, row in enumerate(fresh.journal()) if row["tool"] == "deploy.sh" and "2" in row["argv"]][-1]
    assert second_phase_two < order[0]  # 先 COA，再控制台
    assert f"控制台：status ok，version {NEWER}" in out
    # 服务身份与标签无关，不重做；绑在专用 runtime 上的（资源策略、验证、启用）对着更新之后的 runtime 再做一遍
    assert len([call for call in fresh.calls if "add-service-identity" in call]) == 1
    assert _count(fresh, "cn_service_runtime_policy.py", "put") == 2 and _count(fresh, "cn_service_runtime_policy.py", "verify") == 2
    assert len([call for call in fresh.calls if "enable-service-identity" in call]) == 1 and fresh.identities == {"launchpad": True}
    # 再跑一次（比如之后给了数据域）：控制台不再更新
    assert up()[0] == 0 and len(fresh.ran("host-update.sh")) == 2


def test_launchpad_built_halfway_under_the_old_tag_is_not_continued_blindly(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:  # noqa: F811
    fresh.set_rules({"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1
    # 主机栈建失败了，状态栈已经在
    stacks = fresh.made_stacks()
    stacks["launchpad-cn-host-state-v3"] = {"status": "CREATE_COMPLETE", "outputs": {}}
    stacks["launchpad-cn-ec2-v3"] = {"status": "CREATE_FAILED", "outputs": {}}
    (fresh.home / "stacks.json").write_text(json.dumps(stacks), encoding="utf-8")
    old_tag, _ = _fixed(fresh, release)
    fresh.set_rules()
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "停在第 2 步 inputs" in out and f"Launchpad 按 {old_tag} 建到一半（launchpad-cn-ec2-v3（CREATE_FAILED））" in out
    assert "--launchpad-host-rebuild" in out and len(fresh.ran("deploy.sh", "--phase", "1")) == 1

    # 人把失败的主机栈删了；留下的状态栈上重新建主机要明说
    fresh.drop_stack("launchpad-cn-ec2-v3")
    code, out, _ = up("--continue-from", old_tag)
    assert code == 1 and "留下了 launchpad-cn-host-state-v3（主机栈不在）" in out and "--launchpad-host-rebuild" in out
    assert up("--continue-from", old_tag, "--launchpad-host-rebuild")[0] == 1  # 停在读差异那一关
    code, out, err = up("--launchpad-host-rebuild", "--confirm", "up:diff-read")
    assert code == 0, out + err
    config = json.loads((work / "deploy-cn.json").read_text(encoding="utf-8"))
    assert config["host_rebuild"] is True and config["parameters"]["GitCommit"] == release.commit
    aside = sorted(path.name for path in work.glob("deploy-cn.json.*"))
    assert len(aside) == 1 and aside[0].startswith("deploy-cn.json.before-rebuild-")
    assert up()[0] == 0  # 之后不带这个开关重跑：配置不变


def test_the_same_tag_recovers_a_failed_host_stack_with_the_explicit_rebuild(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:  # noqa: F811
    fresh.set_rules({"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1
    stacks = fresh.made_stacks()
    stacks["launchpad-cn-ec2-v3"] = {"status": "CREATE_FAILED", "outputs": {}}
    (fresh.home / "stacks.json").write_text(json.dumps(stacks), encoding="utf-8")
    fresh.set_rules()
    code, out, _ = up("--launchpad-host-rebuild")
    assert code == 1 and "--launchpad-host-rebuild：主机栈 launchpad-cn-ec2-v3 还在（CREATE_FAILED）" in out and len(fresh.ran("uv", "apply")) == 1
    fresh.drop_stack("launchpad-cn-ec2-v3")
    code, out, err = up("--launchpad-host-rebuild")
    assert code == 0, out + err
    assert json.loads((work / "deploy-cn.json").read_text(encoding="utf-8"))["host_rebuild"] is True and len(fresh.ran("uv", "apply")) == 2


def test_new_build_inputs_in_the_newer_tag_are_uploaded_again(up: Any, fresh: Any, release: Any) -> None:  # noqa: F811
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    newer = "torch/torch-2.1+cpu-cp312-linux_x86_64.whl"
    listed = [*deploy_fakes.BUILD_INPUTS[:2], newer]
    sums = "".join(f"{deploy_fakes.build_input_digest(relative)}  {relative}\n" for relative in listed)
    change = {"platform/buildhost/host/build-inputs.sha256": sums, f"integration/deploy/upgrades/{NEWER}.json": deploy_fakes.conditions_file(NEWER, [])}
    old_tag, _ = deploy_fakes.next_tag(release, NEWER, change=change)
    fresh.set_health(status="ok", version=NEWER, sha=release.commit)
    fresh.set_rules()
    code, out, err = up("--continue-from", old_tag)
    # 新标签换了一个构建输入：它进了镜像变量，而那一项已经按旧值记在参数库里——停下，不悄悄换
    assert code == 1 and "SCL_IMAGE_TORCH_FIND_LINKS 与参数库里已经记下的不同" in out and "inputs set" in out


@pytest.mark.parametrize("problem", ["no such state", "not an ancestor", "finished"])
def test_what_cannot_be_continued_is_refused_before_anything_is_touched(problem: str, deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:  # noqa: F811
    arguments = ("up", *LOCATION, "--work", work, "--profile", "operator")
    if problem == "finished":
        assert up()[0] == 0
    else:
        fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
        assert up()[0] == 1
    journal, old_tag, old_commit = len(fresh.journal()), release.tag, release.commit
    if problem == "not an ancestor":
        # 新标签打在另一条线上：已经部署的东西不是它的前身
        deploy_fakes._git(release.repo, "checkout", "-q", "--detach", release.previous_commit)  # noqa: SLF001
        deploy_fakes.next_tag(release, NEWER, change={"X": "x\n"})
    else:
        deploy_fakes.next_tag(release, NEWER, change={"X": "x\n"})
    expected = {
        "no such state": (("--tag", release.tag, "--continue-from", release.previous_tag), f"没有 {release.previous_tag} 的部署"),
        "not an ancestor": (("--tag", release.tag, "--continue-from", old_tag), f"不是在 {old_tag}（{old_commit[:12]}）之上的提交"),
        "finished": (("--tag", release.tag, "--continue-from", old_tag), "已经做完（部署记录是完成）：换版本用 lpcoa-deploy upgrade"),
    }[problem]
    code, _, err = deploy(*arguments, *expected[0])
    assert code == 2 and expected[1] in err, err
    assert len(fresh.journal()) == journal and not (work / f"up-{release.tag}.json").exists()


def test_the_old_tag_cannot_be_used_again_and_the_flag_must_name_where_it_came_from(deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:  # noqa: F811
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1})
    assert up()[0] == 1
    old_tag, old_commit = _fixed(fresh, release)
    assert up("--continue-from", old_tag)[0] == 1  # 还停在同一处（规则没清）：新的状态文件已经建了
    # 回到旧标签的检出再跑旧标签：拒绝
    deploy_fakes._git(release.repo, "checkout", "-q", "--detach", old_commit)  # noqa: SLF001
    code, _, err = deploy("up", *LOCATION, "--tag", old_tag, "--work", work, "--profile", "operator")
    assert code == 2 and f"已经用 {release.tag} 续跑过" in err
    deploy_fakes._git(release.repo, "checkout", "-q", "--detach", release.commit)  # noqa: SLF001
    # 续跑的方向只能是往新的；给的来处要对
    code, _, err = up("--continue-from", release.previous_tag)
    assert code == 2 and f"它不是从 {release.previous_tag} 续过来的（是从" in err
    fresh.set_rules()
    assert up()[0] == 0  # 续过一次之后，不带这个参数接着跑新标签就行


def test_a_work_directory_of_another_prefix_is_refused_in_words_that_fit_a_deployment(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    """换了前缀、沿用原来的工作目录：拒绝是对的，话要说对——这是一次部署，不是升级；点出文件、哪一项、两条出路。"""
    work.mkdir(exist_ok=True)
    path = work / f"up-{release.tag}.json"
    path.write_text(
        json.dumps({"schema": 1, "identity": {"coa_prefix": "coa9", "env": "v3", "region": fakes.REGION, "tag": release.tag, "commit": release.commit}, "steps": {}}),
        encoding="utf-8",
    )
    code, out, err = up()
    said = out + err
    assert code == 2, said
    assert "升级" not in said.split("记的是另一次运行")[1].split("\n")[0]
    assert f"{path} 记的是另一次运行" in said and "coa_prefix：文件里是 coa9，这一次是 coa3" in said
    assert "换一个工作目录" in said and "挪走" in said
    assert not fresh.ran("addresses.py") and fresh.calls == []


# ---- 专用 runtime 被新标签换掉之后，绑在它身上的那几步 ------------------------------------------


REPLACED_RUNTIME = fakes.RUNTIME_ARN[:-10] + "ZyXwVu9876"


def test_a_service_runtime_replaced_by_the_newer_tag_gets_its_policy_again(up: Any, fresh: Any, release: Any, deploy: Any) -> None:  # noqa: F811
    """旧标签做到资源策略放好、验证过；新标签的阶段二把专用 runtime 换掉了（ARN 变了）。``service-runtime`` 那一步因为
    ARN 与记下的不同而停，这是对的。人用 ``inputs set`` 记下新的 ARN 之后，资源策略、验证、日志保留期都得对着新的那个再做
    一遍；这四步原样留着的话，只有预检的 ``post 5d``、``post 5e`` 能发现。
    """
    _console(fresh, release)
    fresh.set_rules({"tool": "cn_service_runtime_policy.py", "starts": ["show"], "exit": 1})
    assert up()[0] == 1  # 策略已经放好、验证过，停在存档那一步
    assert len(fresh.ran("cn_service_runtime_policy.py", "put")) == 1
    old_tag, _ = _fixed(fresh, release)
    fresh.set_rules()
    effects = [effect for effect in json.loads((fresh.home / "effects.json").read_text(encoding="utf-8")) if effect.get("match") != ["--phase", "2"]]
    second = next(effect for effect in _effects(release) if effect.get("match") == ["--phase", "2"])
    second["stacks"]["coa3-v3-mcp"] = {"ServiceLaunchpadRuntimeArn": REPLACED_RUNTIME}
    fresh.set_effects(*effects, second)

    assert up("--continue-from", old_tag)[0] == 1  # 停在读差异那一关（确认不能预先给）
    code, out, err = up("--continue-from", old_tag, "--confirm", "up:diff-read")
    assert code == 1 and "service-runtime" in out and "LPCOA_SERVICE_RUNTIME_ARN 与参数库里已经记下的不同" in out, out + err
    code, out, err = deploy("inputs", "set", *LOCATION, "--profile", "operator", f"LPCOA_SERVICE_RUNTIME_ARN={REPLACED_RUNTIME}", "--execute")
    assert code == 0, out + err
    code, out, err = up("--continue-from", old_tag, "--confirm", "up:diff-read")
    assert len(fresh.ran("cn_service_runtime_policy.py", "put")) == 2, "命令的结果是 %s，资源策略没有对着新的 runtime 再放一次" % code
    assert code == 0, (out + err)[-400:]
    assert f"logs:PutRetentionPolicy /aws/bedrock-agentcore/runtimes/{REPLACED_RUNTIME.rpartition('/')[2]}-DEFAULT 90" in fresh.calls


# ---- 部署做完、接线没做完 --------------------------------------------------------------------------------


def test_a_fix_needed_in_the_wiring_section_has_a_way_forward(up: Any, fresh: Any, release: Any, write_input: Any) -> None:  # noqa: F811
    """两个产品都起来了（部署记录是完成），接线的某一步因为工具的缺陷过不去；修了，打了新标签。

    两种做法都可以：让 ``--continue-from`` 接着做接线；或者拒绝时说清接线剩下的几条由人用 coa-wiring 做。
    拒绝时只说“换版本用 upgrade”不够：升级之后 ``up`` 也接不上（部署记录是另一次运行写的）。
    """
    _console(fresh, release)
    fresh.set_rules({"tool": "coa-wiring", "starts": ["create-target"], "exit": 1})
    assert up()[0] == 1  # 接线排在部署记录之后：这时记录已经是完成
    old_tag, _ = _fixed(fresh, release)
    fresh.set_rules()
    code, out, err = up("--continue-from", old_tag)
    assert code == 0 or "coa-wiring" in err + out, (out + err)[-300:]


def test_the_wiring_entries_of_the_table_can_never_be_carried() -> None:
    """上一条的原因：接线那几步通过的前提（record 通过）正是续跑被拒绝的条件，所以表里它们是“重做”，不是“留着”；
    拒绝的话里说清剩下的几条怎么手工做。"""
    ids = [spec.id for spec in up_module.SPECS]
    after_record = set(ids[ids.index("record") + 1 :])
    wiring = ("pre-5j", "gateway-target", "channel-smoke", "register-catalog", "data-smoke")
    assert set(wiring) <= after_record
    assert all(up_module.ON_NEW_TAG[step] == up_module.REDO for step in wiring)
    refusal = pathlib.Path(up_module.__file__).read_text(encoding="utf-8").split("def continuation(")[1].split("if not problems:")[0]
    assert "已经做完" in refusal and "coa-wiring" in refusal
