"""``lpcoa-deploy down --plan``：拆一套环境的顺序，和环境的 VPC 是谁的有关的那几步。只打印，不连云。

三种环境：VPC 在部署建出来的 VPC 栈里；VPC 是操作者给的；数据服务的网络栈自己拥有 VPC。
"""

from __future__ import annotations

import pathlib
import re
from typing import Any

import preflight_fakes as fakes
from test_deploy_up import LOCATION, _offline, fresh, work, write_input  # noqa: F401 - 夹具

REPO = pathlib.Path(__file__).resolve().parents[3]
DESTROY = (REPO / "coa/scripts/destroy.sh").read_text(encoding="utf-8")
GIVEN = {
    "LPCOA_GIVEN_VPC_ID": fakes.NETWORK["SCL_VPC_ID"],
    "LPCOA_GIVEN_PUBLIC_SUBNET_IDS": fakes.NETWORK["SCL_VPC_PUBLIC_SUBNET_IDS"],
    "LPCOA_GIVEN_PRIVATE_SUBNET_IDS": fakes.NETWORK["SCL_VPC_PRIVATE_SUBNET_IDS"],
    "LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID": fakes.NETWORK["SCL_EXECUTE_API_VPC_ENDPOINT_ID"],
}
OWN_VPC = "数据服务的网络栈自己拥有 VPC 的环境"


def _plan(release: Any, fresh: Any, *more: Any) -> str:  # noqa: F811
    code, out, err = _offline(release, fresh, "down", *LOCATION, "--plan", *more)
    assert code == 0, err
    assert fresh.calls == [] and fresh.journal() == []
    return out


def _steps(out: str) -> dict[int, str]:
    """顺序里的每一步：编号 → 它的全部文字（到下一步或空行为止）。"""
    order = out[out.index("顺序（") :]
    order = order[: order.index("\n\n")]
    found = re.split(r"^ {1,2}(\d+)\. ", order, flags=re.M)[1:]
    return {int(number): text for number, text in zip(found[::2], found[1::2], strict=True)}


def _step(out: str, said: str) -> int:
    (number,) = [number for number, text in _steps(out).items() if said in text.splitlines()[0]]
    return number


def test_the_steps_are_numbered_without_a_gap_in_both_plans(fresh: Any, release: Any, write_input: Any) -> None:  # noqa: F811
    for out in (_plan(release, fresh), _plan(release, fresh, "--input", write_input(**GIVEN))):
        numbers = list(_steps(out))
        assert numbers == list(range(1, len(numbers) + 1)) and len(numbers) >= 12
        # 正文里点到的“第 N 步”都是有的
        for number in re.findall(r"第 (\d+) 步", out):
            assert int(number) in numbers, number


def test_the_first_step_asks_for_the_agents_only(fresh: Any, release: Any, write_input: Any) -> None:  # noqa: F811
    # 工具目录的登记存在控制台主机的数据卷上，随主机状态栈那一步删掉：方案不让人去停用它
    for out in (_plan(release, fresh), _plan(release, fresh, "--input", write_input(**GIVEN))):
        first = _steps(out)[1]
        assert first.startswith("人：在控制台里删掉所有 Agent。") and "工具目录" not in out


def test_the_model_key_parameter_is_deleted_only_when_no_other_environment_reads_it(fresh: Any, release: Any) -> None:  # noqa: F811
    out = _plan(release, fresh)
    kept = out[out.index("不要动的：") :]
    assert "删之前看账户里别的环境的部署输入 LPCOA_MODEL_KEY_PARAMETER 有没有指着它" in kept


def test_the_vpc_stack_goes_after_everything_that_lives_in_its_vpc(fresh: Any, release: Any) -> None:  # noqa: F811
    out = _plan(release, fresh)
    data, host, destroy, vpc, addresses = (
        _step(out, "人决定数据要不要"), _step(out, "构建主机栈 lpcoa-v3-buildhost"), _step(out, "coa/scripts/destroy.sh"),
        _step(out, "VPC 栈 lpcoa-v3-vpc"), _step(out, "地址栈 lpcoa-v3-addresses"),
    )  # fmt: skip
    # 重做 COA 的部署要构建主机；构建主机在环境的 VPC 里，它还在时卸载脚本不清 GuardDuty 留在 VPC 里的东西
    assert data < host < destroy < vpc < addresses
    steps = _steps(out)
    assert "SCL_DESTROY_VPC_STACK=lpcoa-v3-vpc" in steps[destroy] and "SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1" in steps[destroy]
    assert "它自己从不删 VPC" in steps[destroy]
    assert "解除终止保护、删栈" in steps[vpc] and "不要手工删 VPC" in steps[vpc] and "8 小时" in steps[vpc]
    assert f"第 {destroy} 步之前" in steps[host] and "GuardDuty" in steps[host]
    protected = out[out.index("有保护、要人先解除的") : out.index("会丢的数据")]
    assert "lpcoa-v3-vpc" in protected
    # 控制台的台账没有备份：方案里不提
    assert "备份" not in out


def test_the_plan_says_how_to_tell_which_kind_of_environment_this_is(fresh: Any, release: Any) -> None:  # noqa: F811
    out = _plan(release, fresh)
    head = out[: out.index("顺序（")]
    assert "aws cloudformation list-stack-resources" in head and "--stack-name lpcoa-v3-vpc" in head and "AWS::EC2::VPC" in head
    assert "--input" in head and OWN_VPC in head


def test_an_environment_whose_network_stack_owns_its_vpc_is_upgraded_first(fresh: Any, release: Any) -> None:  # noqa: F811
    out = _plan(release, fresh)
    own = out[out.rindex(OWN_VPC) :]
    own = own[: own.index("\n\n")]
    assert "coa3-v3-network" in own and "AWS::EC2::VPC" in own
    assert "先用 lpcoa-deploy upgrade 把它升级到这份检出的版本，再照这份方案卸" in own and "不带 SCL_DESTROY_VPC_STACK" in own
    # 为什么不能拿这份检出的脚本直接卸：它认出没有升级的函数时已经删了东西
    assert "第 5 步才认出没有升级的函数并停下" in own and "runtime" in own
    assert f"跳过第 {_step(out, 'VPC 栈 lpcoa-v3-vpc')} 步" in own
    # 主机栈交出过网络的环境：留下的资源凭两样认，状态文件里记的 ID 和资源上的标签
    assert "network_left_behind" in own and "两样都对得上才删" in own
    script = (REPO / "launchpad/scripts/host_stack_update.py").read_text(encoding="utf-8")
    assert '"network_left_behind"' in script


def test_a_given_vpc_is_never_deleted_and_is_checked_for_what_is_left(fresh: Any, release: Any, write_input: Any) -> None:  # noqa: F811
    vpc = GIVEN["LPCOA_GIVEN_VPC_ID"]
    out = _plan(release, fresh, "--input", write_input(**GIVEN))
    assert "lpcoa-v3-vpc" not in out and OWN_VPC not in out
    assert f"装在你给的 VPC {vpc} 里" in out and "任何一步都不删、不改" in out
    steps = _steps(out)
    destroy = _step(out, "coa/scripts/destroy.sh")
    assert "不要带 SCL_DESTROY_VPC_STACK" in steps[destroy] and "SCL_DESTROY_VPC_STACK=" not in out
    host = _step(out, "构建主机栈 lpcoa-v3-buildhost")
    assert host < destroy < _step(out, "地址栈 lpcoa-v3-addresses")
    # 脚本不到给定的 VPC 里找 GuardDuty 的东西：构建主机先删的理由里也就没有它
    assert "GuardDuty" not in steps[host]
    left = out[out.index(f"{vpc} 里不该剩下这套环境的东西") :]
    left = left[: left.index("\n\n")]
    for said in ("describe-network-interfaces", "describe-security-groups", "list-hosted-zones-by-vpc", "coa3-v3-services.local", "agentic_ai", "8 小时"):
        assert said in left, said
    keep = out[out.index("不要动的") :]
    assert vpc in keep


def test_the_plan_names_both_parameters_the_operator_stored(fresh: Any, release: Any) -> None:  # noqa: F811
    keep = _plan(release, fresh)
    keep = keep[keep.index("不要动的") :]
    assert "launchpad-console-password-v3" in keep and "-api-key" in keep and "由你删" in keep
    # 拆除脚本对它不带标签的参数说的就是这句话
    assert "note: keeping SSM parameter" in (REPO / "launchpad/scripts/teardown.py").read_text(encoding="utf-8")


def test_what_the_plan_says_about_the_uninstall_script_is_what_the_script_does() -> None:
    from lpcoa_deploy import down, store, upinput  # noqa: PLC0415

    settings = upinput.Settings(given={"SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v3", "LPCOA_REGION": fakes.REGION}, up={})
    values = dict(upinput.seed(settings, repo=REPO, tag="", commit="", account=None))
    text = "\n".join(down.plan(values, store.require_location("coa3", "v3", fakes.REGION)))
    for variable in set(re.findall(r"\bSCL_DESTROY_[A-Z_]+\b", text)) | {"SCL_VPC_ID"}:
        assert f"${{{variable}:-" in DESTROY, variable
    assert {"SCL_DESTROY_VPC_STACK", "SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT", "SCL_DESTROY_DELETE_LEFTOVERS"} <= set(re.findall(r"\bSCL_DESTROY_[A-Z_]+\b", text))
    function = re.search(r'^CREATOR_FN="\$\{STACK_PREFIX\}-(\S+)"$', DESTROY, flags=re.M).group(1)
    assert f"coa3-v3-{function}" in text
    # 脚本在哪一步认出没有升级的函数、哪一步删栈：方案里说的步数是脚本自己的
    assert re.search(r"^echo \"=== Step 5/7: Delete the federated Glue connections", DESTROY, flags=re.M)
    # 私有域名是网络栈起的名字
    network = (REPO / "coa/infra/lib/stacks/foundation/network-stack.ts").read_text(encoding="utf-8")
    assert 'name: `${this.prefixed("services")}.local`' in network
