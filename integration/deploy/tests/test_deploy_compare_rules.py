"""快照比对按节分的规则。

升级的比对和放行另有用例钉着；这里是其余的几处：预检说“相同”时也要再分一次、这套环境名下的东西
在日常层里一样比、只记的逐项打出来、预检的结论和读出来的对不上时停。

名字的约定同别的用例：被升级的是 COA 前缀 ``coa3``、环境名 ``v3``；``p9`` 和不带后缀的名字是账户里别的环境的。
"""

# ruff: noqa: F811 - 夹具的名字就是参数的名字
from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from lpcoa_deploy import upgrade as upgrade_module
from lpcoa_preflight import snapshot
from test_deploy_followup import MEANWHILE, OWN_BEFORE, _upgraded_up_to_the_comparison
from test_deploy_up import BEFORE, _snapshot
from test_deploy_upgrade import upgrade, work  # noqa: F401 - 夹具

KEY = {"type": "SecureString", "version": 1, "last_modified": "t0"}
#: 升级之前就在的：这套环境的一个 COA runtime、网关上的两个目标、一个模型密钥；另一个环境（p9）的一个模型密钥，
#: 它的提供方的名字里恰好有“-v3”。
OWN_AND_NEAR = {
    "runtimes": {**BEFORE["runtimes"], "coa3_v3_mcp_server": {"status": "READY", "version": "7", "last_updated_at": "t0"}},
    "gateway_targets": {"launchpad-gw-v3/coa": {"status": "READY"}, "launchpad-gw-v3/crm": {"status": "READY"}},
    "model_key_parameters": {"launchpad-acme-v3-api-key": KEY, "launchpad-demo-v3-p9-api-key": KEY},
}
#: 升级之后，别的都没动：两张快照里只有这套环境名下的东西不同时，预检的 compare 说“相同”。
QUIET = {**BEFORE, **OWN_BEFORE, **OWN_AND_NEAR}


def _strictly_equal(upgrade: Any, account: Any, release: Any, work: pathlib.Path, after: dict[str, Any]) -> None:
    """升级停在比对上，换成两张真格式的快照，再让假的 compare 以 0 结束——与真的预检对这两张快照的结论一致。"""
    _upgraded_up_to_the_comparison(upgrade, account, release, work, after)
    before = work / f"snapshot-{release.tag}-before.json"
    before.write_text(_snapshot(**QUIET), encoding="utf-8")
    assert snapshot.compare(json.loads(before.read_text(encoding="utf-8")), json.loads(_snapshot(**after)))["ok"]
    account.set_rules()


def test_the_comparison_is_sorted_again_even_when_the_preflight_says_the_snapshots_are_equal(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    """别的环境（p9）的一个模型密钥没了。它的名字里有“-v3-”，预检把它认成这套环境的、说两张快照相同；升级照样停。"""
    after = {**QUIET, "model_key_parameters": {"launchpad-acme-v3-api-key": KEY}}
    _strictly_equal(upgrade, account, release, work, after)
    code, out, _ = upgrade()
    assert code == 1 and account.record()["state"] == "upgrading"
    assert "原有的没了：model_key_parameters 的 launchpad-demo-v3-p9-api-key" in out and "--override snapshot-after --reason" in out


def test_what_the_upgrade_did_to_this_environment_does_not_stop_it_and_what_is_gone_is_listed(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    """升级重新发布了这套环境的 COA runtime（版本和时间变了）：只记。网关上除了 coa 之外的一个目标没了：不停，列出来。"""
    after = {
        **QUIET,
        "runtimes": {**BEFORE["runtimes"], "coa3_v3_mcp_server": {"status": "READY", "version": "8", "last_updated_at": "t1"}},
        "gateway_targets": {"launchpad-gw-v3/coa": {"status": "READY", "updated_at": "t1"}},
    }
    _strictly_equal(upgrade, account, release, work, after)
    code, out, err = upgrade()
    assert code == 0 and account.record()["state"] == "done", (out + err)[-600:]
    assert "有 2 处只记不停，不算这次升级的差异" in out
    assert "  - 原有的变了：runtimes 的 coa3_v3_mcp_server（last_updated_at t0→t1、version 7→8）" in out
    assert "  - 这套环境名下原有的、现在没了：gateway_targets 的 launchpad-gw-v3/crm" in out
    # 这套环境的网关目标变了（部署层、名字认得准）不在任何一边
    assert "launchpad-gw-v3/coa" not in out.split("只记不停")[1].split("没有要人看的差异")[0]
    kept = json.loads((work / f"snapshot-{release.tag}-after-others.json").read_text(encoding="utf-8"))
    assert kept == {
        "原有的变了": {"runtimes": ["coa3_v3_mcp_server（last_updated_at t0→t1、version 7→8）"]},
        "这套环境名下原有的、现在没了": {"gateway_targets": ["launchpad-gw-v3/crm"]},
    }


@pytest.mark.parametrize(
    "section, rows, said",
    [
        ("runtimes", {**BEFORE["runtimes"]}, "原有的没了：runtimes 的 coa3_v3_mcp_server"),
        ("runtimes", {**BEFORE["runtimes"], "coa3_v3_mcp_server": {"status": "UPDATE_FAILED", "version": "8", "last_updated_at": "t1"}}, "status READY→UPDATE_FAILED"),
        ("model_key_parameters", {"launchpad-demo-v3-p9-api-key": KEY}, "原有的没了：model_key_parameters 的 launchpad-acme-v3-api-key"),
        ("model_key_parameters", {**OWN_AND_NEAR["model_key_parameters"], "launchpad-acme-v3-api-key": {**KEY, "type": "String"}}, "type SecureString→String"),
    ],
)
def test_in_the_everyday_sections_what_is_named_after_this_environment_is_compared_like_everything_else(
    section: str, rows: dict[str, Any], said: str, upgrade: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    _strictly_equal(upgrade, account, release, work, {**QUIET, section: rows})
    code, out, _ = upgrade()
    assert code == 1 and said in out and account.record()["state"] == "upgrading"


def test_a_preflight_verdict_that_the_snapshots_do_not_bear_out_is_not_taken_for_no_difference(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    """预检的 compare 没有以 0 结束，两张快照里却读不出差异（它自己出了错、被打断）：停，不当作没有差异。"""
    _upgraded_up_to_the_comparison(upgrade, account, release, work, {**BEFORE, **OWN_BEFORE})
    code, out, _ = upgrade()
    assert code == 1 and "lpcoa-preflight compare 以 1 结束，两张快照里却读不出差异" in out and account.record()["state"] == "upgrading"


def test_the_list_of_a_comparison_that_stopped_does_not_outlive_the_next_one(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    _upgraded_up_to_the_comparison(upgrade, account, release, work, {**MEANWHILE, "lakeformation_admins": {}})
    kept = work / f"snapshot-{release.tag}-after-others.json"
    assert upgrade()[0] == 1 and kept.exists()
    _strictly_equal(upgrade, account, release, work, QUIET)
    code, out, err = upgrade()
    assert code == 0 and not kept.exists() and "只记不停" not in out, (out + err)[-600:]


def test_every_section_of_the_snapshot_has_a_rule() -> None:
    assert set(upgrade_module.PER_ENVIRONMENT_SECTIONS) == {*upgrade_module.DEPLOYMENT_SECTIONS, *upgrade_module.EVERYDAY_SECTIONS}
    assert not {*upgrade_module.DEPLOYMENT_SECTIONS} & {*upgrade_module.EVERYDAY_SECTIONS}
    assert set(upgrade_module.FIELDS_THAT_STOP) <= {*upgrade_module.EVERYDAY_SECTIONS}


def test_the_preflights_own_verdict_does_not_count_what_is_named_after_the_new_environment() -> None:
    """预检的 compare 多给了两项（这套环境名下变了的、没了的），它自己的结论不看它们。"""
    after = {**QUIET, "model_key_parameters": {}, "gateway_targets": {"launchpad-gw-v3/coa": {"status": "FAILED"}}}
    result = snapshot.compare(json.loads(_snapshot(**QUIET)), json.loads(_snapshot(**after)))
    assert result["ok"] and not result["existing_changed"] and not result["existing_removed"]
    assert result["new_environment_removed"] == {
        "gateway_targets": ["launchpad-gw-v3/crm"],
        "model_key_parameters": ["launchpad-acme-v3-api-key", "launchpad-demo-v3-p9-api-key"],
    }
    assert result["new_environment_changed"] == {"gateway_targets": {"launchpad-gw-v3/coa": {"before": {"status": "READY"}, "after": {"status": "FAILED"}}}}
