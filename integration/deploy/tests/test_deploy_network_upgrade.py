"""升级不动环境的网络：两种环境都原样带着自己的那一组变量去部署。

数据服务的网络栈自己拥有 VPC 的已有环境靠 ``SCL_VPC_CIDR`` 定着那个 VPC 的网段：这一项少了、或者多出
``SCL_VPC_ID``，下一次部署就是替换 VPC。升级命令不建栈，也不按环境是哪一种分支；这里钉的是
它读进来什么就带什么。
"""

from __future__ import annotations

import pathlib
from typing import Any

import preflight_fakes as fakes
from test_deploy_upgrade import _deployed, upgrade, work  # noqa: F401 - 夹具


def _on_the_build_host(account: Any) -> dict[str, str]:
    text = (account.build_root / "lpcoa-v3.env").read_text(encoding="utf-8")
    return dict(line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#"))


def test_an_environment_whose_network_stack_owns_its_vpc_is_upgraded_with_its_range_and_nothing_else(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    deployed = {**fakes.own_vpc_values(), "LPCOA_RELEASE_TAG": release.previous_tag, "SCL_EXPECT_COMMIT": release.previous_commit}
    account.seed_inputs(deployed)
    code, out, err = upgrade()
    assert code == 0, out + err
    on_host = _on_the_build_host(account)
    assert on_host["SCL_VPC_CIDR"].strip("'") == "10.1.0.0/16"
    assert not [name for name in on_host if name.startswith("SCL_VPC_") and name != "SCL_VPC_CIDR"]
    assert "SCL_EXECUTE_API_VPC_ENDPOINT_ID" not in on_host
    # 参数库里除了标签和提交，一项没动
    stored = account.inputs()
    assert {k: v for k, v in stored.items() if k not in ("LPCOA_RELEASE_TAG", "SCL_EXPECT_COMMIT")} == {
        k: v for k, v in deployed.items() if k not in ("LPCOA_RELEASE_TAG", "SCL_EXPECT_COMMIT")
    }
    # 升级不建网络，也不给构建主机栈套模板
    assert not account.ran("network.py") and not account.ran("buildhost.py", "deploy")


def test_an_environment_in_a_vpc_of_no_component_is_upgraded_with_the_recorded_network(upgrade: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    assert upgrade()[0] == 0
    on_host = _on_the_build_host(account)
    for name, value in fakes.NETWORK.items():
        assert on_host[name].strip("'") == value, name
    assert "SCL_VPC_CIDR" not in on_host
    assert not account.ran("network.py") and not account.ran("buildhost.py", "deploy")
