"""precheck，以及目标的建、等就绪、重新同步、删。"""

from __future__ import annotations

import dataclasses
import datetime

import pytest
from wiring_fakes import ACCOUNT, GATEWAY_ID, IDS, REGION, RUNTIME_ARN, check, failed

from coa_wiring import guard, steps

WAIT = {"timeout": 60, "interval": 5}


def test_precheck_reports_gateway_runtime_and_missing_target(world, run):
    report = run(steps.precheck, execute=False)
    assert report.ok, failed(report)
    assert report.data["gateway"]["gatewayId"] == GATEWAY_ID
    assert report.data["runtime"]["settings"]["callsPerMinute"] == 300
    assert report.data["target"] is None and report.data["targets"] == []
    assert check(report, "runtime.principal")["ok"] and check(report, "runtime.namespace_pinned")["ok"]
    assert world.mutations() == [] and world.mcp_requests == []


@pytest.mark.parametrize(
    ("mutate", "rule"),
    [
        (lambda w: w.gateways[0].update(status="UPDATING"), "gateway.status"),
        (lambda w: w.runtime.update(status="UPDATING"), "runtime.status"),
        (lambda w: w.runtime.update(agentRuntimeArn=IDS.runtime_arn + "x"), "runtime.arn"),
        (lambda w: w.runtime.update(protocolConfiguration={"serverProtocol": "HTTP"}), "runtime.protocol"),
        (lambda w: setattr(w, "account", "111111111111"), "operator.account"),
        (lambda w: w.runtime["environmentVariables"].update(MCP_SERVICE_PRINCIPAL="someone-else"), "runtime.principal"),
        (lambda w: w.runtime["environmentVariables"].update(MCP_SERVICE_RATE_TABLE="coa-dev-mcp-service-calls"), "runtime.rate_table"),
        (lambda w: w.gateways[0].update(gatewayUrl="http://elsewhere.example/mcp"), "gateway.url"),
    ],
)
def test_a_failed_precondition_stops_create_before_any_change(world, run, mutate, rule):
    mutate(world)
    report = run(steps.create_target, **WAIT)
    assert failed(report) == [rule]
    assert world.mutations() == []


def test_runtime_without_environment_variables_is_reported_as_skipped(world, run):
    del world.runtime["environmentVariables"]
    report = run(steps.precheck, execute=False)
    # 开放的数据域不在 runtime 的配置里：照样按控制项核对。
    assert report.ok and [item["id"] for item in report.skipped] == ["runtime.settings"]
    assert check(report, "runtime.namespace_pinned")["ok"]


@pytest.mark.parametrize(
    "gateway",
    [
        {"gatewayId": "launchpad-gw-0123456789"},
        {"roleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}"},
    ],
)
def test_a_gateway_that_resolves_to_the_live_one_is_refused(world, run, gateway):
    """名字过了离线规则，按名字查到的却是冻结的网关或角色：拒绝，不建目标。"""
    world.gateways[0].update(gateway)
    with pytest.raises(guard.Refused):
        run(steps.create_target, **WAIT)
    assert world.mutations() == []


@pytest.mark.parametrize("count", [0, 2])
def test_gateway_name_must_match_exactly_one_gateway(world, run, count):
    world.gateways = [dict(world.gateways[0], gatewayId=f"launchpad-gw-v3-{index}bcdefghi") for index in range(count)]
    with pytest.raises(guard.Refused, match=f"有 {count} 个"):
        run(steps.precheck)


def test_gateway_is_found_on_a_later_page(world, run):
    world.gateways.insert(0, {"gatewayId": "other-gw-v3-abcdefghij", "name": "other-gw-v3", "status": "READY"})
    report = run(steps.precheck)
    assert report.data["gateway"]["gatewayId"] == GATEWAY_ID


def test_create_is_a_dry_run_unless_executed(world, run):
    report = run(steps.create_target, execute=False, **WAIT)
    assert report.ok and report.mode == "dry-run"
    assert world.mutations() == []
    assert any("create_gateway_target" in line and GATEWAY_ID in line for line in report.planned)
    assert report.as_dict()["planned"] == report.planned


def test_create_makes_the_target_and_waits_until_ready(world, run):
    report = run(steps.create_target, **WAIT)
    assert report.ok, failed(report)
    [(name, request)] = world.changes
    assert name == "create_gateway_target"
    assert request == {
        "gatewayIdentifier": GATEWAY_ID,
        "name": "coa",
        "description": request["description"],
        "targetConfiguration": {"mcp": {"mcpServer": {"endpoint": IDS.runtime_endpoint}}},
        "credentialProviderConfigurations": [
            {"credentialProviderType": "GATEWAY_IAM_ROLE", "credentialProvider": {"iamCredentialProvider": {"service": "bedrock-agentcore"}}}
        ],
    }
    assert report.data["created"] is True
    assert report.data["target"]["status"] == "READY" and report.data["target"]["endpoint"] == IDS.runtime_endpoint
    assert report.data["waited_seconds"] == 5 and world.clock.sleeps == [5]
    assert check(report, "target.ready") == {"id": "target.ready", "ok": True, "expected": "READY", "actual": "READY"}


def test_create_reports_a_target_that_ends_failed(world, run):
    world.create_statuses = ["CREATING", "FAILED"]
    report = run(steps.create_target, **WAIT)
    assert failed(report) == ["target.ready"] and check(report, "target.ready")["actual"] == "FAILED"


def test_create_gives_up_after_the_timeout(world, run):
    world.create_statuses = ["CREATING"] * 50
    report = run(steps.create_target, timeout=20, interval=5)
    assert failed(report) == ["target.ready"] and check(report, "target.ready")["actual"] == "CREATING"
    assert report.data["waited_seconds"] == 20


def test_create_adopts_an_existing_target_that_points_at_the_same_runtime(world, run):
    world.add_target()
    report = run(steps.create_target, **WAIT)
    assert report.ok and report.data["created"] is False
    assert world.mutations() == []


def test_create_never_touches_an_existing_target_that_points_elsewhere(world, run):
    world.add_target(endpoint="https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/runtimes/other/invocations")
    report = run(steps.create_target, **WAIT)
    assert failed(report) == ["target.endpoint_matches"]
    assert world.mutations() == []


def test_sync_resynchronizes_and_waits(world, run):
    world.add_target()
    world.clock.advance(60)
    report = run(steps.sync_target, **WAIT)
    assert report.ok, failed(report)
    assert world.changes == [("synchronize_gateway_targets", {"gatewayIdentifier": GATEWAY_ID, "targetIdList": ["TARGET0001"]})]
    assert check(report, "target.resynchronized")["ok"]


def test_sync_dry_run_and_missing_target(world, run):
    assert failed(run(steps.sync_target, **WAIT)) == ["target.exists"]
    world.add_target()
    report = run(steps.sync_target, execute=False, **WAIT)
    assert report.ok and world.mutations() == [] and "synchronize_gateway_targets" in report.planned[0]


def test_delete_needs_the_target_id_repeated(world, run):
    world.add_target()
    report = run(steps.delete_target, confirm_target_id="SOMETHINGELSE", **WAIT)
    assert failed(report) == ["target.confirmed"]
    assert world.mutations() == [] and len(world.targets) == 1


def test_delete_is_a_dry_run_unless_executed(world, run):
    world.add_target()
    report = run(steps.delete_target, execute=False, confirm_target_id="TARGET0001", **WAIT)
    assert report.ok and world.mutations() == [] and len(world.targets) == 1
    assert "delete_gateway_target" in report.planned[0]


def test_delete_removes_the_target_from_the_named_gateway_only(world, run):
    world.add_target()
    report = run(steps.delete_target, confirm_target_id="TARGET0001", **WAIT)
    assert report.ok, failed(report)
    assert world.changes == [("delete_gateway_target", {"gatewayIdentifier": GATEWAY_ID, "targetId": "TARGET0001"})]
    assert check(report, "target.deleted")["ok"]


def test_delete_without_a_target_does_nothing(world, run):
    report = run(steps.delete_target, confirm_target_id="TARGET0001", **WAIT)
    assert failed(report) == ["target.exists"] and world.mutations() == []


# ---- COA 的资源策略认的是不是网关现在的角色 ----

ROLE = f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}-v3"
ENDPOINT_ARN = RUNTIME_ARN + "/runtime-endpoint/DEFAULT"


def test_precheck_confirms_the_policy_was_verified_for_the_gateways_current_role(world, run):
    report = run(steps.precheck, execute=False)
    assert report.ok, failed(report)
    for check_id in ("caller_role.verified_for_gateway_role", "caller_role.verified_after_role_creation",
                     "resource_policy.runtime_allows_gateway_role", "resource_policy.endpoint_allows_gateway_role"):
        assert check(report, check_id)["ok"]
    assert report.data["caller_role"]["allowedPrincipals"] == {"runtime": [ROLE], "endpoint": [ROLE]}


def test_a_role_recreated_after_verification_is_detected_even_though_calls_would_still_pass(world, run):
    """角色同名重建：ARN 没变，验证记录也还在，只有创建时间晚于 verify。"""
    world.role_created_at = world.clock.now() - datetime.timedelta(minutes=5)
    report = run(steps.create_target, **WAIT)
    assert failed(report) == ["caller_role.verified_after_role_creation"]
    assert "重新 put、verify、enable" in check(report, "caller_role.verified_after_role_creation")["detail"]
    assert world.mutations() == []


@pytest.mark.parametrize(
    ("mutate", "rules"),
    [
        # 策略里的主体变成了内部 id
        (lambda w: w.policy_principals.update({RUNTIME_ARN: "AROAEXAMPLEEXAMPLE0000"}), ["resource_policy.runtime_allows_gateway_role"]),
        (lambda w: w.policy_principals.update({ENDPOINT_ARN: "AROAEXAMPLEEXAMPLE0000"}), ["resource_policy.endpoint_allows_gateway_role"]),
        # 端点上没有策略
        (lambda w: w.policy_principals.pop(ENDPOINT_ARN), ["resource_policy.endpoint_allows_gateway_role"]),
        # 策略是为别的角色（比如不带环境后缀的网关角色）放的
        (lambda w: w.policy_principals.update({RUNTIME_ARN: ROLE.removesuffix("-v3")}), ["resource_policy.runtime_allows_gateway_role"]),
        (lambda w: setattr(w, "verified_caller_role", ROLE.removesuffix("-v3")), ["caller_role.verified_for_gateway_role"]),
        # put 之后还没 verify：验证记录被撤销了
        (lambda w: (setattr(w, "verified_caller_role", None), setattr(w, "verified_at", None)),
         ["caller_role.verified_for_gateway_role", "caller_role.verified_after_role_creation"]),
    ],
)
def test_a_policy_that_does_not_match_the_gateway_role_stops_the_wiring(world, run, mutate, rules):
    mutate(world)
    report = run(steps.create_target, **WAIT)
    assert failed(report) == rules
    assert world.mutations() == []
    world.add_target()
    report = run(steps.smoke_ungranted, probe_tool="list_metrics", coa_checks=False, audit_wait=5)
    assert failed(report) == rules and world.mcp_requests == []


def test_without_a_principal_the_policy_is_not_read(world, run):
    """delete-target、sync-target、register-catalog 不带主体：不读计数表，也不读策略。"""
    world.policy_principals.clear()
    world.verified_caller_role = None
    report = run(steps.precheck, execute=False, ids=dataclasses.replace(IDS, principal=None, namespace_id=None))
    assert report.ok and "caller_role" not in report.data


def test_a_policy_read_error_other_than_not_found_is_raised(world, run):
    from wiring_fakes import make_deps

    from coa_wiring import coa

    class Denied(Exception):
        response = {"Error": {"Code": "AccessDeniedException"}}

    deps = make_deps(world)
    deps.control.get_resource_policy = lambda resourceArn: (_ for _ in ()).throw(Denied("no"))
    with pytest.raises(Denied):
        coa.allowed_principals(deps.control, RUNTIME_ARN)
