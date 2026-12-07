"""标识校验和拒绝名单。"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys

import pytest
from wiring_fakes import ACCOUNT, BASE_ARGS, GATEWAY_ID, IDS, REGION

from coa_wiring import cli, guard


def failing(ids: guard.Identifiers) -> set[str]:
    return {check.id for check in guard.static_checks(ids) if not check.ok}


def changed(**fields: str) -> guard.Identifiers:
    return dataclasses.replace(IDS, **fields)


def runtime_arn(name: str, partition: str = "aws-cn", region: str = REGION) -> str:
    return f"arn:{partition}:bedrock-agentcore:{region}:{ACCOUNT}:runtime/{name}-AbCdEf1234"


def test_new_environment_identifiers_pass_every_rule():
    assert failing(IDS) == set()
    guard.enforce(guard.static_checks(IDS))


def test_runtime_name_need_not_start_with_coa_underscore():
    """runtime 名不要求以 coa_ 开头，只要求它与显式给出的前缀、环境名、身份名一致。"""
    ids = changed(coa_prefix="lpx", coa_env="t9", identity_name="lp", runtime_arn=runtime_arn("lpx_t9_mcp_svc_lp"))
    assert failing(ids) == set()
    assert IDS.runtime_name.startswith("coa3_")


@pytest.mark.parametrize(
    ("fields", "rule"),
    [
        ({"gateway_name": "launchpad-gw"}, "gateway_name.not_live"),
        ({"gateway_name": "launchpad-gw-t1"}, "gateway_name.env_suffix"),
        ({"launchpad_env": ""}, "launchpad_env.not_live"),
        ({"launchpad_env": "default"}, "launchpad_env.not_live"),
        ({"launchpad_env": "kb"}, "launchpad_env.shape"),
        ({"launchpad_env": "V3"}, "launchpad_env.shape"),
        ({"coa_prefix": "coa", "coa_env": "dev"}, "coa_prefix.not_live"),
        ({"coa_prefix": "coa", "coa_env": "v3"}, "coa_prefix.not_live"),
        ({"coa_prefix": "Coa3"}, "coa_prefix.shape"),
        ({"region": "us-east-1"}, "region.shape"),
        ({"region": "cn-north-1"}, "runtime_arn.region"),
        ({"runtime_arn": runtime_arn("coa3_v3_mcp_svc_launchpad", partition="aws")}, "runtime_arn.partition"),
        ({"runtime_arn": runtime_arn("coa_dev_mcp_svc_launchpad")}, "runtime_name.not_live"),
        ({"runtime_arn": runtime_arn("coa_dev_mcp_svc_other")}, "runtime_name.not_live"),
        ({"runtime_arn": runtime_arn("coa3_v3_mcp_svc_other")}, "runtime_name.matches_identifiers"),
        ({"runtime_arn": "arn:aws-cn:lambda:cn-northwest-1:000000000000:function:x"}, "runtime_arn.shape"),
        ({"identity_name": "Launchpad"}, "identity_name.shape"),
        ({"principal": "not-a-uuid"}, "principal.shape"),
        # 末尾带换行的值：``$`` 会放过它，fullmatch 不会
        ({"coa_prefix": "coa3\n"}, "coa_prefix.shape"),
        ({"coa_prefix": "coa\n"}, "coa_prefix.shape"),
        ({"coa_env": "v3\n"}, "coa_env.shape"),
        ({"region": REGION + "\n"}, "region.shape"),
        ({"launchpad_env": "v3\n"}, "launchpad_env.shape"),
        ({"gateway_name": "launchpad-gw-v3\n"}, "gateway_name.shape"),
        ({"target_name": "coa\n"}, "target_name.shape"),
        ({"identity_name": "launchpad\n"}, "identity_name.shape"),
        ({"runtime_arn": IDS.runtime_arn + "\n"}, "runtime_arn.shape"),
        ({"principal": IDS.principal + "\n"}, "principal.shape"),
        ({"namespace_id": IDS.namespace_id + "\n"}, "namespace_id.shape"),
        ({"namespace_id": "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"}, "namespace_id.shape"),
    ],
)
def test_rule_refuses(fields: dict[str, str], rule: str):
    ids = changed(**fields)
    assert rule in failing(ids)
    with pytest.raises(guard.Refused) as refusal:
        guard.enforce(guard.static_checks(ids))
    assert rule in str(refusal.value)


def test_live_environment_as_a_whole_is_refused():
    live = guard.Identifiers(
        region=REGION, launchpad_env="", gateway_name="launchpad-gw", target_name="coa",
        runtime_arn=runtime_arn("coa_dev_mcp_svc_launchpad"), coa_prefix="coa", coa_env="dev", identity_name="launchpad",
    )
    assert {"launchpad_env.not_live", "gateway_name.not_live", "coa_prefix.not_live", "runtime_name.not_live"} <= failing(live)


def gateway(**fields: str) -> dict[str, str]:
    base = {"gatewayId": GATEWAY_ID, "name": "launchpad-gw-v3", "roleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}-v3"}
    return {**base, **fields}


def gateway_failing(**fields: str) -> set[str]:
    return {check.id for check in guard.gateway_checks(IDS, gateway(**fields)) if not check.ok}


def test_resolved_gateway_of_the_new_environment_passes():
    assert gateway_failing() == set()


@pytest.mark.parametrize(
    ("fields", "rule"),
    [
        # 名字对得上，查到的 ID 却是"launchpad-gw 加 10 位后缀"：那是不带环境后缀的主网关，照样拒绝
        ({"gatewayId": "launchpad-gw-0123456789"}, "gateway.id_not_live"),
        ({"gatewayId": ""}, "gateway.id_not_live"),
        ({"name": "launchpad-gw"}, "gateway.name_matches"),
        ({"roleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}"}, "gateway.role_not_live"),
        ({"roleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}-t1"}, "gateway.role_env_suffix"),
    ],
)
def test_resolved_gateway_rule_refuses(fields: dict[str, str], rule: str):
    assert rule in gateway_failing(**fields)


def test_gateway_id_suffix_rule_is_not_fooled_by_a_trailing_newline():
    assert "gateway.id_not_live" in gateway_failing(gatewayId="launchpad-gw-0123456789\n")
    said = {check.id: check.expected for check in guard.gateway_checks(IDS, gateway(gatewayId="launchpad-gw-0123456789"))}
    assert said["gateway.id_not_live"] == "不是冻结的网关"


def test_no_pattern_in_the_guard_relies_on_a_dollar_anchor():
    source = open(guard.__file__, encoding="utf-8").read()
    assert ".match(" not in source and '$")' not in source
    assert not guard.is_uuid(IDS.principal + "\n")


# ---- 只存哈希的网关 ID：全仓库只有 platform/guard 的名单里存着它的 sha256 ----

FABRICATED_ID = "some-other-gw-zzzzzzzzzz"  # 编的；形状规则拦不到它，只有哈希那一条拦得到


def test_a_gateway_id_is_refused_by_its_sha256_alone(monkeypatch):
    assert not guard.is_live_gateway_id(FABRICATED_ID)
    assert "gateway.id_not_live" not in gateway_failing(gatewayId=FABRICATED_ID, name="launchpad-gw-v3")
    digest = hashlib.sha256(FABRICATED_ID.encode()).hexdigest()
    monkeypatch.setattr(guard, "FROZEN", dataclasses.replace(guard.FROZEN, value_sha256=frozenset({digest})))
    assert guard.is_live_gateway_id(FABRICATED_ID)
    assert "gateway.id_not_live" in gateway_failing(gatewayId=FABRICATED_ID, name="launchpad-gw-v3")
    # 把 ID 当名字传进来也拒绝
    assert "gateway_name.not_live" in failing(changed(gateway_name=FABRICATED_ID))


def test_the_tool_keeps_no_digest_of_its_own():
    """哈希只在操作者自己的名单里：这个包里没有 64 位十六进制的字面值，也没有自己算哈希的代码。

    原值不在仓库里，由常设扫描 tools/check/scan-sensitive.py 查（它读同一份名单）。
    """
    for path in pathlib.Path(guard.__file__).parent.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert not re.search(r"[0-9a-f]{64}", source) and "hashlib" not in source, path.name


def test_live_gateway_role_is_refused_even_when_the_env_name_equals_the_region_digit():
    """环境名取 "1" 时，不带环境后缀的角色名 …-northwest-1 也以 -1 结尾；专门的那条规则仍然拦住它。"""
    ids = changed(launchpad_env="1", gateway_name="launchpad-gw-1")
    live_role = {"gatewayId": "launchpad-gw-1-abcdefghij", "name": "launchpad-gw-1",
                 "roleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}"}
    refused = {check.id: check.expected for check in guard.gateway_checks(ids, live_role) if not check.ok}
    assert refused == {"gateway.role_not_live": "不是冻结的网关角色（不带环境后缀的那个）"}


def test_names_derived_from_explicit_identifiers():
    assert IDS.account_id == ACCOUNT
    assert IDS.runtime_id == "coa3_v3_mcp_svc_launchpad-AbCdEf1234"
    assert IDS.expected_runtime_name == "coa3_v3_mcp_svc_launchpad"
    assert IDS.initializer_function == "coa3-v3-idp-init"
    assert IDS.rate_table == "coa3-v3-mcp-service-calls"
    assert IDS.runtime_log_group == "/aws/bedrock-agentcore/runtimes/coa3_v3_mcp_svc_launchpad-AbCdEf1234-DEFAULT"
    assert IDS.runtime_endpoint == (
        "https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/runtimes/"
        "arn%3Aaws-cn%3Abedrock-agentcore%3Acn-northwest-1%3A000000000000%3Aruntime%2Fcoa3_v3_mcp_svc_launchpad-AbCdEf1234"
        "/invocations?qualifier=DEFAULT"
    )
    assert IDS.tool_names == [
        "coa___query", "coa___translate_sparql", "coa___list_metrics",
        "coa___describe_schema", "coa___rag_retrieval", "coa___graph_traversal",
        "coa___list_data_domains",
    ]


# ---- 名单只有一个来源：platform/guard ----

REPO = pathlib.Path(guard.__file__).resolve().parents[3]


def test_the_frozen_names_are_read_from_the_repositorys_one_list():
    assert guard.GUARD_DIR == REPO / "platform" / "guard"
    listed = json.loads((guard.GUARD_DIR / "frozen-environments.json").read_text(encoding="utf-8"))
    assert guard.FROZEN.coa_prefixes == frozenset(listed["coa"]["prefixes"])
    assert guard.FROZEN.launchpad_env_names == frozenset(listed["launchpad"]["env_names"])
    assert guard.FROZEN.launchpad_gateway_names == frozenset(listed["launchpad"]["gateway_names"])
    # 这个包里没有第二份：名单里的每个名字都不作为字面值出现在 guard.py 和 cli.py 里
    names = guard.FROZEN.coa_prefixes | guard.FROZEN.launchpad_gateway_names | (guard.FROZEN.launchpad_env_names - {""})
    names |= {guard.FROZEN.launchpad_gateway_role_base}
    for module in ("guard.py", "cli.py"):
        source = (pathlib.Path(guard.__file__).parent / module).read_text(encoding="utf-8")
        for name in names:
            assert f'"{name}"' not in source, (module, name)


def test_changing_the_list_changes_what_is_refused(monkeypatch, tmp_path):
    other = tmp_path / "frozen-environments.json"
    other.write_text(json.dumps({
        "coa": {"prefixes": ["acme"]},
        "launchpad": {"env_names": ["", "zz"], "stack_names": ["acme-base"], "gateway_names": ["acme-gw"], "gateway_role_base": "acme-gateway-role"},
    }), encoding="utf-8")
    monkeypatch.setattr(guard, "FROZEN", guard.FROZEN_GUARD.load(other))
    acme = changed(coa_prefix="acme", runtime_arn=runtime_arn("acme_v3_mcp_svc_launchpad"))
    assert failing(acme) == {"coa_prefix.not_live", "runtime_name.not_live"}
    assert "launchpad_env.not_live" in failing(changed(launchpad_env="zz"))
    assert "gateway_name.not_live" in failing(changed(gateway_name="acme-gw"))
    assert "gateway.role_not_live" in gateway_failing(roleArn=f"arn:aws-cn:iam::{ACCOUNT}:role/acme-gateway-role-{REGION}")
    # 原来名单里的名字在换过的名单下不再是"冻结的"（形状和一致性规则照旧）
    assert "coa_prefix.not_live" not in failing(changed(coa_prefix="coa"))


@pytest.mark.parametrize(
    ("fields", "rule"),
    [
        ({"coa_prefix": "coa-v3"}, "coa_prefix.not_live"),      # 冻结前缀的一族：<前缀>-…
        ({"coa_prefix": "coa_dev"}, "coa_prefix.not_live"),     # <前缀>_…
        ({"coa_prefix": "COA"}, "coa_prefix.not_live"),         # 不分大小写
        ({"runtime_arn": runtime_arn("coa_v3_mcp_svc_launchpad")}, "runtime_name.not_live"),  # 冻结前缀下的任何 runtime
    ],
)
def test_the_rules_of_the_shared_list_apply_here(fields, rule):
    assert rule in failing(changed(**fields))


def test_the_live_gateway_role_is_refused_in_any_region():
    assert "gateway.role_not_live" in gateway_failing(roleArn=f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-cn-north-1")


@pytest.mark.parametrize("damage", ["missing", "malformed", "empty"])
def test_the_tool_refuses_to_run_when_the_list_cannot_be_read(tmp_path, damage):
    """读不到名单就不运行（退出码 2），不当成"没有冻结的环境"。在一份拷出来的副本上做，不动仓库。"""
    copy = tmp_path / "copy"
    shutil.copytree(REPO / "integration" / "scripts", copy / "integration" / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    if damage != "missing":
        shutil.copytree(guard.GUARD_DIR, copy / "platform" / "guard", ignore=shutil.ignore_patterns("__pycache__", "tests"))
        (copy / "platform" / "guard" / "frozen-environments.json").write_text(
            "{not json" if damage == "malformed" else json.dumps({"coa": {"prefixes": []}, "launchpad": {}}), encoding="utf-8")
    for command in ([str(copy / "integration" / "scripts" / "coa-wiring")], ["-m", "coa_wiring"]):
        done = subprocess.run(
            [sys.executable, "-B", *command, "validate", *BASE_ARGS], cwd=copy / "integration" / "scripts",
            capture_output=True, text=True, check=False,
        )
        assert done.returncode == 2, done.stderr
        assert "冻结环境的名单读不了" in done.stderr and done.stdout == ""


def test_the_copied_tool_runs_when_the_list_is_there(tmp_path, monkeypatch):
    copy = tmp_path / "copy"
    shutil.copytree(REPO / "integration" / "scripts", copy / "integration" / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(guard.GUARD_DIR, copy / "platform" / "guard", ignore=shutil.ignore_patterns("__pycache__", "tests"))
    done = subprocess.run(
        [sys.executable, "-B", str(copy / "integration" / "scripts" / "coa-wiring"), "validate", *BASE_ARGS],
        capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["ok"] is True


IDENTIFIER_FLAGS = [flag for flag in BASE_ARGS if flag.startswith("--")]


@pytest.mark.parametrize("missing", IDENTIFIER_FLAGS)
@pytest.mark.parametrize("step", ["validate", "precheck", "create-target", "delete-target", "check-killswitch"])
def test_no_identifier_has_a_default(step: str, missing: str, capsys: pytest.CaptureFixture[str]):
    """每一个环境标识都必填：漏掉任何一个，任何步骤都不运行。"""
    position = BASE_ARGS.index(missing)
    argv = [step, *BASE_ARGS[:position], *BASE_ARGS[position + 2:], "--ambient-credentials", "--confirm-target-id", "X",
            "--principal", "p", "--namespace-id", "n"]
    with pytest.raises(SystemExit) as exit_info:
        cli.build_parser().parse_args(argv)
    assert exit_info.value.code == 2
    assert missing in capsys.readouterr().err


def test_parser_declares_no_default_for_any_identifier():
    parser = cli.build_parser()
    subparsers = next(action for action in parser._actions if action.dest == "step")
    for name, sub in subparsers.choices.items():
        for action in sub._actions:
            if action.option_strings and action.option_strings[0] in IDENTIFIER_FLAGS:
                assert action.required and action.default is None, (name, action.option_strings)
            if action.dest in ("profile", "principal", "namespace_id", "console_url", "fixture"):
                assert action.default is None, (name, action.dest)
