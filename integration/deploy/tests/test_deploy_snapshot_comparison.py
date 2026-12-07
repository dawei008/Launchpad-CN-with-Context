"""部署和升级之后的快照比对：哪些差异要人看过才往下、哪些只记下来；哪些名字算这套环境的；比对不过时带理由放行能做完。

名字的约定（与别的用例相同）：被升级的这套环境是 COA 前缀 ``coa3``、环境名 ``v3``、控制台环境名 ``v3``；
``p9`` 和不带后缀的名字是账户里别的环境的。
"""

# ruff: noqa: F811 - 夹具的名字就是参数的名字
from __future__ import annotations

import inspect
import json
import pathlib
import re
from typing import Any

import pytest
from lpcoa_deploy import up as up_module
from lpcoa_deploy import upgrade as upgrade_module
from lpcoa_preflight import guard, snapshot
from test_deploy_followup import MEANWHILE, OWN_BEFORE, _upgraded_up_to_the_comparison
from test_deploy_up import _snapshot, fresh, up, work, write_input  # noqa: F401 - 夹具
from test_deploy_upgrade import _deployed, upgrade  # noqa: F401 - 夹具


OURS = {"LPCOA_INTEGRATION_PREFIX": "lpcoa-v3-", "SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v3", "LPCOA_LAUNCHPAD_ENV": "v3"}


#: 升级之前账户里别的环境的东西。
THEIRS = {
    "stacks": {"launchpad-base": {"status": "UPDATE_COMPLETE", "last_updated": "t0", "termination_protection": True}},
    "gateways": {"launchpad-gw": {"status": "READY", "updated_at": "t0", "role": "launchpad-gateway-role"}},
    "gateway_targets": {"launchpad-gw/hr": {"status": "READY", "updated_at": "t0"}},
    "runtimes": {"somebodys_agent_0a1b2c": {"status": "READY", "version": "3", "last_updated_at": "t0"}},
    "workload_identities": {"somebodys_agent_0a1b2c": {}},
    "api_key_credential_providers": {"launchpad-qwen-p9": {"last_updated": "t0"}},
    "model_key_parameters": {"launchpad-qwen-p9-api-key": {"type": "SecureString", "version": 1, "last_modified": "t0"}},
}


def _sorted_out(after: dict[str, Any], before: dict[str, Any] | None = None) -> tuple[list[str], dict[str, Any]]:
    """两张真格式的快照 → 预检自己的比对 → 升级的分法：（要人看的，只记下来的）。"""
    result = snapshot.compare(json.loads(_snapshot(**(before or THEIRS))), json.loads(_snapshot(**after)))
    return upgrade_module.own_differences(result)


def _with(section: str, name: str, **fields: Any) -> dict[str, Any]:
    return {**THEIRS, section: {**THEIRS[section], name: {**THEIRS[section].get(name, {}), **fields}}}


# ---- 快照的每一节都分了类 --------------------------------------------------------------------------------


def test_every_section_of_a_snapshot_is_on_one_side_of_the_line() -> None:
    source = inspect.getsource(snapshot.take)
    sections = set(re.findall(r's\.read\(\s*"([a-z_]+)"', source)) | set(
        re.findall(r'out\["([a-z_]+)"\]', source)
    )
    assert {
        "stacks",
        "gateway_targets",
        "cdk_bootstrap",
        "elastic_ips",
    } <= sections and len(sections) >= 13
    shared, per_environment = (
        set(up_module.SHARED_SECTIONS),
        set(up_module.PER_ENVIRONMENT_SECTIONS),
    )
    assert not shared & per_environment
    assert sections == shared | per_environment | set(snapshot.INFORMATIONAL), (
        "预检的快照多了一节：定它是账号级共享的还是按环境的"
    )


@pytest.mark.parametrize(
    "key",
    [
        "existing_changed",
        "added_not_attributable_to_new_environment",
        "existing_removed",
    ],
)
def test_a_section_this_tool_has_not_classified_stops(key: str) -> None:
    result = {
        "ok": False,
        "existing_changed": {},
        "added_not_attributable_to_new_environment": {},
        "existing_removed": {},
        "incomplete": {},
    }
    result[key] = {"a_section_added_later": ["something"]}
    mine, others = up_module.own_differences(result)
    assert mine and not others


_LATER = {"theirs-changed": {"before": {"version": "3", "updated": "t0"}, "after": {"version": "4", "updated": "t1"}}}


@pytest.mark.parametrize("section", up_module.PER_ENVIRONMENT_SECTIONS)
def test_more_or_changed_under_another_environment_stops_in_the_deployment_sections_and_is_recorded_in_the_everyday_ones(
    section: str,
) -> None:
    """七节分两层：栈、网关、网关目标三节多了、变了也停；
    另外四节多了、只有版本和时间变了的只记。没了的在哪一节都停。
    """
    result = {
        "ok": False, "existing_changed": {section: _LATER}, "added_not_attributable_to_new_environment": {section: ["theirs-new"]},
        "existing_removed": {}, "incomplete": {},
    }  # fmt: skip
    mine, others = up_module.own_differences(result)
    if section in upgrade_module.DEPLOYMENT_SECTIONS:
        assert not others and len(mine) == 2 and "theirs-changed（updated t0→t1、version 3→4）" in mine[0] and "theirs-new" in mine[1]
    else:
        assert not mine and sum(len(items) for sections in others.values() for items in sections.values()) == 2
    result["existing_removed"] = {section: ["theirs-gone"]}
    mine, others = up_module.own_differences(result)
    assert any("原有的没了" in line and "theirs-gone" in line for line in mine)


@pytest.mark.parametrize("section", upgrade_module.EVERYDAY_SECTIONS)
def test_a_change_whose_fields_cannot_be_read_stops_even_in_an_everyday_section(section: str) -> None:
    """“只有版本和时间变了”要读得出是哪个字段才算数：读不出前后内容的（结果的格式不是预检现在给的样子），停。"""
    result = {"ok": False, "existing_changed": {section: ["theirs-changed"]}, "added_not_attributable_to_new_environment": {}, "existing_removed": {}, "incomplete": {}}
    mine, others = up_module.own_differences(result)
    assert mine and not others


# ---- 别的环境名下“变了、多出来”：哪些该停 --------------------------------------------------------------


#: 一次升级有可能误碰到别人的那一层：按名字拼出来的 ``cdk deploy``、网关上的操作落到了别人的名字上。别的环境在
#: 我们升级的一两个小时里自己动这一层是部署级的事，少见；出现了就该有人看一眼。
DEPLOYMENT_LEVEL = {
    "another environment's stack was updated": _with("stacks", "launchpad-base", status="UPDATE_COMPLETE", last_updated="t1"),
    "another environment's stack lost its termination protection": _with("stacks", "launchpad-base", termination_protection=False),
    "another environment's stack is left in a failed state": _with("stacks", "launchpad-base", status="UPDATE_ROLLBACK_FAILED", last_updated="t1"),
    "a stack appeared under nobody's name": _with("stacks", "launchpad-memory", status="CREATE_COMPLETE", last_updated="t1"),
    "another environment's gateway got another role": _with("gateways", "launchpad-gw", role="launchpad-gateway-role-cn-northwest-1-v3", updated_at="t1"),
    "another environment's gateway was updated": _with("gateways", "launchpad-gw", updated_at="t1"),
    "a target was added to another environment's gateway": _with("gateway_targets", "launchpad-gw/coa", status="READY", updated_at="t1"),
    "a target of another environment's gateway was changed": _with("gateway_targets", "launchpad-gw/hr", updated_at="t1"),
}


#: 用户和管理员日常在控制台里动的那一层里，不像日常的变化。
NOT_EVERYDAY = {
    "another environment's runtime left the ready state": _with("runtimes", "somebodys_agent_0a1b2c", status="UPDATE_FAILED", last_updated_at="t1"),
    "another environment's model key is no longer a secure string": _with("model_key_parameters", "launchpad-qwen-p9-api-key", type="String", version=2, last_modified="t1"),
}


@pytest.mark.parametrize("what", [*DEPLOYMENT_LEVEL, *NOT_EVERYDAY])
def test_a_change_under_another_environment_that_an_upgrade_could_have_caused_is_shown_to_a_person(what: str) -> None:
    mine, others = _sorted_out({**DEPLOYMENT_LEVEL, **NOT_EVERYDAY}[what])
    assert mine, f"只进了“别的环境自己的变化”，升级不会停：{json.dumps(others, ensure_ascii=False)}"


EVERYDAY = {
    "somebody published an agent again": _with("runtimes", "somebodys_agent_0a1b2c", version="4", last_updated_at="t1"),
    "somebody made a new agent": {
        **_with("runtimes", "a_new_agent_9f8e7d", status="READY", version="1", last_updated_at="t1"),
        "workload_identities": {**THEIRS["workload_identities"], "a_new_agent_9f8e7d": {}},
    },
    "an administrator rotated a model key": {
        **_with("model_key_parameters", "launchpad-qwen-p9-api-key", version=2, last_modified="t1"),
        "api_key_credential_providers": {"launchpad-qwen-p9": {"last_updated": "t1"}},
    },
    "an administrator registered a model": {
        **_with("model_key_parameters", "launchpad-glm-p9-api-key", type="SecureString", version=1, last_modified="t1"),
        "api_key_credential_providers": {**THEIRS["api_key_credential_providers"], "launchpad-glm-p9": {"last_updated": "t1"}},
    },
}


@pytest.mark.parametrize("what", sorted(EVERYDAY))
def test_everyday_activity_of_another_environment_is_recorded_and_does_not_stop_the_upgrade(what: str) -> None:
    """建一个 Agent、重新发布、登记或轮换一个模型密钥：别的环境的人天天在做，只记不停是对的。"""
    mine, others = _sorted_out(EVERYDAY[what])
    assert not mine and others, mine


def test_an_upgrade_during_which_a_stack_of_another_environment_changed_stops_until_a_person_has_looked(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:  # noqa: F811
    """升级期间别的环境的一个栈被更新、终止保护被关掉：升级停在比对上，屏幕上有它的名字和变了的字段，看过之后可以放行。"""
    after = {**MEANWHILE, "stacks": {**MEANWHILE["stacks"], "other-env-stack": {"status": "UPDATE_COMPLETE", "last_updated": "t1", "termination_protection": False}}}
    _upgraded_up_to_the_comparison(upgrade, account, release, work, after)
    code, out, _ = upgrade()
    assert code == 1 and account.record()["state"] == "upgrading"
    assert "原有的变了：stacks 的 other-env-stack（last_updated t0→t1、termination_protection true→false）" in out
    assert "--override snapshot-after --reason" in out
    code, out, err = upgrade("--override", "snapshot-after", "--reason", "那个栈是另一个环境的操作者这期间自己升级的，已同他确认")
    assert code == 0 and account.record()["state"] == "done", (out + err)[-600:]


# ---- 别的环境的东西没了 ----------------------------------------------------------------------------------


@pytest.mark.parametrize("section", ["stacks", "runtimes", "gateways", "gateway_targets"])
def test_something_of_another_environment_that_is_gone_is_shown_to_a_person(section: str) -> None:
    """别的环境在这两个小时里多一个 Agent、升一次级，只记不停，是对的。但原有的一个栈、runtime 或网关**没了**是另一回事：
    少见，后果重，而且可以放行——停下让人看一眼的代价只是一次 ``--override``。
    """
    result = {
        "ok": False, "existing_changed": {}, "added_not_attributable_to_new_environment": {},
        "existing_removed": {section: ["something-of-the-live-environment"]}, "incomplete": {},
    }  # fmt: skip
    mine, others = up_module.own_differences(result)
    assert mine, f"{section} 里原有的一项没了，只进了“别的环境自己的变化”：{others}"


# ---- 哪些算“这套环境的” --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "coa3-v3-identity", "coa3_v3_mcp_server", "coa3_v3_mcp_svc_launchpad", "/coa3/config", "lpcoa-v3-buildhost",
        "launchpad-base-v3", "launchpad-cn-ec2-v3", "launchpad-gw-v3", "launchpad-qwen-v3", "launchpad-qwen-v3-api-key",
        "launchpad_eval_worker_v3_ab12cd",  # 系统自己的评估 worker：预检按整串的形状认它
    ],
)  # fmt: skip
def test_what_is_named_after_this_environment_is_its_own(name: str) -> None:
    assert guard.Names(OURS).is_new_environment(name)


@pytest.mark.parametrize(
    "name",
    [
        "coa3-v3x-identity", "coa3x-v3-identity", "coa3_v3x_mcp_server", "/coa3x/config", "lpcoa-v3x-buildhost", "coa-dev-sources",
        "launchpad-base", "launchpad-base-p9", "launchpad-base-v3x", "launchpad-gw", "launchpad-gw-p9", "launchpad-qwen-p9-api-key",
    ],
)  # fmt: skip
def test_what_is_named_after_another_environment_is_not(name: str) -> None:
    assert not guard.Names(OURS).is_new_environment(name)


#: 别的环境的东西，名字里有一段是人起的（模型提供方的名字），那一段里恰好有“-v3”。
SOMEBODY_ELSES = ["launchpad-glm-v3-p9-api-key", "launchpad-glm-v3-p9", "launchpad-deepseek-v3-api-key", "launchpad-glm-v3"]


def _everyday_section(name: str) -> tuple[str, dict[str, Any]]:
    if name.endswith("-api-key"):
        return "model_key_parameters", {"type": "SecureString", "version": 1, "last_modified": "t0"}
    return "api_key_credential_providers", {"last_updated": "t0"}


@pytest.mark.parametrize("name", SOMEBODY_ELSES)
def test_a_name_of_another_environment_that_happens_to_hold_this_environments_short_name_is_not_put_aside(name: str) -> None:
    """按名字分不开：没有后缀的那个环境里叫 ``<某名>-v3`` 的提供方，和这套环境里叫 ``<某名>`` 的提供方，
    名字是同一个。所以钉的是结果：名字规则把它认成这套环境的，
    但日常层不按名字把东西放到一边——它没了会停，变了看得到。
    """
    assert guard.Names(OURS).is_new_environment(name)  # 名字上分不开，这是事实
    section, row = _everyday_section(name)
    before = {**THEIRS, section: {**THEIRS[section], name: row}}
    mine, _ = _sorted_out(THEIRS, before)
    assert any(f"原有的没了：{section} 的 {name}" in line for line in mine), mine
    later = {field: ("t1" if isinstance(value, str) and value == "t0" else value) for field, value in row.items()}
    mine, others = _sorted_out({**THEIRS, section: {**THEIRS[section], name: later}}, before)
    assert not mine and name in json.dumps(others, ensure_ascii=False)
    if section == "model_key_parameters":
        mine, _ = _sorted_out({**THEIRS, section: {**THEIRS[section], name: {**row, "type": "String"}}}, before)
        assert any(name in line and "type SecureString→String" in line for line in mine), mine


def test_a_model_key_of_another_environment_that_disappears_during_the_upgrade_is_seen() -> None:
    before = {**THEIRS, "model_key_parameters": {"launchpad-glm-v3-p9-api-key": {"type": "SecureString", "version": 1, "last_modified": "t0"}}}
    mine, _ = _sorted_out({**THEIRS, "model_key_parameters": {}}, before)
    assert mine, "别的环境（p9）的模型密钥参数没了，比对里什么都没有"


@pytest.mark.parametrize("name", ["sales_bot_ab12cd", "sales_bot_ab12cd-AbCdEf0123", "launchpad_eval_worker_p9_ab12cd"])
def test_an_agent_runtime_of_this_environment_cannot_be_told_from_anybody_elses(name: str) -> None:
    """控制台给用户的 Agent 起的 runtime 名是 ``<Agent 名>_<6 位十六进制>``，不带环境名（它的工作负载身份再加一段）。
    所以这套环境里用户的 Agent 在比对里和别的环境的 Agent 是一类：“runtime 变了就停”会被这套环境自己的用户触发。
    """
    assert not guard.Names(OURS).is_new_environment(name)


# ---- 这套环境自己名下原有的东西没了 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "section, name",
    [("gateway_targets", "launchpad-gw-v3/crm"), ("model_key_parameters", "launchpad-qwen-v3-api-key"), ("api_key_credential_providers", "launchpad-qwen-v3")],
)
def test_something_of_this_environment_that_is_gone_after_the_upgrade_is_at_least_shown(section: str, name: str) -> None:
    """不要求停（COA 的删除有读差异那一关，栈和 runtime 有各项 ``post``）。但网关上别的目标、模型密钥、凭据提供方不经
    CloudFormation，没有哪一关管它们：升级之后少了一个，至少要列出来。怎么列由实现定，这里只钉“看得到”。
    """
    before = {**THEIRS, **OWN_BEFORE, section: {**THEIRS.get(section, {}), name: {"status": "READY"}}}
    mine, others = _sorted_out({**THEIRS, **OWN_BEFORE}, before)
    assert name in json.dumps([mine, others], ensure_ascii=False)


# ---- 比对不过时有出路：人看过差异，带理由放行，同一条命令做完 --------------------------------------------


def test_a_change_somebody_else_made_in_the_account_does_not_leave_the_deployment_unfinishable(up: Any, fresh: Any, release: Any, work: Any) -> None:  # noqa: F811
    """部署的两个多小时里，账号里别的环境有人建了一个 Agent（多一个 runtime）或升级了一次（栈的更新时间变了）：
    真的 ``compare`` 退出 1（``lpcoa_preflight/snapshot.py``：现有的每一项逐项相同才算过）。那不是这次部署改的，
    人看过差异之后应当有办法确认并做完：带理由放行这一条只读核对（``--override``）。
    """
    # 只让部署之后的那一次比对不过（阶段一之后也比一次，那一次这里不管）
    after = str(work / f"snapshot-{release.tag}-after.json")
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["compare"], "match": [after], "exit": 1, "output": "runtimes: 多出 1 项，说不清归属"})
    code, out, _ = up()
    assert code == 1 and "snapshot-after" in out
    assert fresh.record()["state"] == "deploying"
    assert up()[0] == 1  # 原样重跑：比的还是同一张部署前快照，不会自己好
    code, out, err = up("--override", "snapshot-after", "--reason", "多出来的 runtime 是别的环境的人这期间建的 Agent")
    assert code == 0, (out + err)[-400:]
    assert fresh.record()["state"] == "done"


def test_an_upgrade_is_not_left_unfinishable_by_what_another_environment_did_meanwhile(upgrade: Any, account: Any, release: Any) -> None:  # noqa: F811
    """升级的一个多小时里别的环境有人建了一个 Agent：真的 ``compare`` 退出 1。两个产品这时都已经升完，
    差的只是 ``gate-finish`` 和把记录改成完成。人看过差异之后应当能在同一个工作目录里做完。
    """
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "lpcoa-preflight", "starts": ["compare"], "exit": 1, "output": "runtimes: 多出 1 项，说不清归属"})
    code, out, _ = upgrade()
    assert code == 1 and "snapshot-after" in out
    assert upgrade()[0] == 1  # 原样重跑：比的还是同一张升级前的快照
    code, out, err = upgrade("--override", "snapshot-after", "--reason", "多出来的 runtime 是别的环境的人这期间建的")
    assert code == 0, (out + err)[-300:]
