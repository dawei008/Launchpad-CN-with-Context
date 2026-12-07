"""不带用户令牌的冒烟，和授权后以一个测试账号的身份带数据调用。"""

from __future__ import annotations

import copy
import json

import pytest
from wiring_fakes import (
    AWS_ARGS, BASE_ARGS, CONSOLE_URL, IDS, ISSUER, NAMESPACE, OTHER_NAMESPACE, PASSWORD, PRINCIPAL, PRINCIPAL_ARGS, USER_LOGIN,
    WORKSPACE, check, failed,
)

from coa_wiring import guard, steps

UNGRANTED = {"probe_tool": "list_metrics", "coa_checks": False, "audit_wait": 30}
FIXTURE = {
    "calls": {
        "list_metrics": {"arguments": {}, "contains": ["Net_Revenue"]},
        "query": {"arguments": {"query": "What is Net Revenue?"}, "contains": ["188000"]},
        "describe_schema": {"arguments": {}, "contains": ["customers"]},
        "rag_retrieval": {"arguments": {"query": "late delivery incident"}},
        "translate_sparql": {"arguments": {"query": "How many orders are there?"}, "contains": ["SELECT"]},
        "graph_traversal": {"arguments": {"startUri": "http://coa.example/namespace/{namespace_id}/ontology#Customers"}},
    },
}


#: smoke-granted 以哪个账号、经哪个控制台发调用。
AS_USER = {
    "console_url": CONSOLE_URL, "ca_file": "/outside/ca.pem", "workspace": WORKSPACE, "issuer": ISSUER,
    "login": USER_LOGIN, "password_parameter": "smoke-analyst-password-v3", "call_timeout": 200,
}


def planned(fixture=FIXTURE, unpinned=OTHER_NAMESPACE):
    return steps.granted_calls(IDS, copy.deepcopy(fixture), unpinned)


def console_calls(world):
    """经控制台“试调一个工具”发出的调用（带着登录账号的令牌）。"""
    return [(params["name"], params["arguments"]) for method, params in world.mcp_requests if method == "console:tools/call"]


# ---- 授权前 ----


def test_the_smoke_without_a_user_passes_when_the_call_is_refused_for_naming_nobody(world, run):
    world.add_target()
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert report.ok, failed(report)
    assert world.tool_calls() == [("coa___list_metrics", {"namespaceId": NAMESPACE})]
    assert check(report, "tools.exactly_seven")["actual"] == sorted(IDS.tool_names)
    assert report.data["gateway_tool_count"] == 8  # 网关上别的目标的工具不算
    assert report.data["calls"][0]["isError"] is True and "coa.identity.no_user" in report.data["calls"][0]["head"]
    assert PRINCIPAL not in report.data["calls"][0]["head"] and NAMESPACE not in report.data["calls"][0]["head"]
    assert {item["id"] for item in report.skipped} == {"coa.call_counted", "coa.audit_refused_no_user"}
    assert world.mutations() == []


def test_it_passes_whatever_the_service_principal_was_granted(world, run):
    """服务主体在数据域里有授权，没带令牌的调用照样被拒。这一步在授权之后也做得了。"""
    world.add_target()
    world.granted = True
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert report.ok, failed(report)


def test_it_fails_on_a_service_that_still_answers_as_its_service_identity(world, run):
    """没升级的专用服务，服务主体又有授权：调用成功了，读到了数据。"""
    world.add_target()
    world.granted = True
    world.service_fallback = True
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert failed(report) == ["ungranted.refused", "ungranted.no_user_code"]


def test_ungranted_smoke_fails_when_the_refusal_names_the_principal_or_the_namespace(world, run):
    """拒绝的文字会给到调用方的模型和用户：里面不该有主体的 sub 和命名空间 ID。"""
    world.add_target()
    world.refusal_names_ids = True
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert failed(report) == ["ungranted.no_internal_ids"]


def test_ungranted_smoke_fails_when_the_identity_is_not_enabled(world, run):
    """被拒，但原因是开关没开：不能算通过。"""
    world.add_target()
    world.enabled = False
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert check(report, "ungranted.refused")["ok"] and "ungranted.no_user_code" in failed(report)


@pytest.mark.parametrize("mutate", [lambda w: w.published_tools.pop(), lambda w: w.published_tools.append({"name": "coa___drop_table"})])
def test_tool_list_must_be_exactly_the_six(world, run, mutate):
    world.add_target()
    mutate(world)
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert failed(report) == ["tools.exactly_seven"]
    assert world.tool_calls() == []


def test_smoke_needs_a_ready_target_that_points_at_the_runtime(world, run):
    assert failed(run(steps.smoke_ungranted, **UNGRANTED)) == ["target.exists"]
    world.add_target(status="FAILED")
    assert failed(run(steps.smoke_ungranted, **UNGRANTED)) == ["target.ready"]
    assert world.mcp_requests == []


def test_ungranted_dry_run_sends_nothing_through_the_gateway(world, run):
    world.add_target()
    report = run(steps.smoke_ungranted, execute=False, **UNGRANTED)
    assert report.ok and world.mcp_requests == [] and len(report.planned) == 2


def test_coa_side_checks_read_the_counter_and_the_audit_line(world, run):
    world.add_target()
    report = run(steps.smoke_ungranted, probe_tool="list_metrics", coa_checks=True, audit_wait=30)
    assert report.ok, failed(report)
    assert check(report, "coa.call_counted")["actual"] == 1
    assert check(report, "coa.audit_refused_no_user")["actual"] == 1


def test_coa_side_checks_fail_without_the_audit_line_after_waiting(world, run):
    world.add_target()
    world._audit = lambda *args: None  # 日志里没有审计行
    report = run(steps.smoke_ungranted, probe_tool="list_metrics", coa_checks=True, audit_wait=12)
    assert failed(report) == ["coa.audit_refused_no_user"]
    assert world.clock.sleeps == [5, 5, 5]


def test_coa_side_checks_fail_when_the_call_was_not_counted(world, run):
    """调用在计数之前就被拒（比如开关没开）：日计数不变。"""
    world.add_target()
    world.enabled = False
    report = run(steps.smoke_ungranted, probe_tool="list_metrics", coa_checks=True, audit_wait=5)
    assert "coa.call_counted" in failed(report)


# ---- 授权后 ----


def test_granted_smoke_calls_six_tools_and_the_refusals_as_the_signed_in_account(world, run):
    world.add_target()
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert report.ok, failed(report)
    # 直接经网关只有一次：不带用户令牌，必须被拒。
    assert world.tool_calls() == [("coa___list_metrics", {"namespaceId": NAMESPACE})]
    assert check(report, "without_user.refused")["ok"]
    assert world.sign_ins == [(USER_LOGIN, ISSUER, "password given")]
    called = console_calls(world)
    assert [name for name, _ in called[:6]] == [
        "coa___list_metrics", "coa___query", "coa___describe_schema", "coa___rag_retrieval", "coa___translate_sparql", "coa___graph_traversal",
    ]
    # 夹具没有点名数据域的调用都点名 --namespace-id：开放的数据域多于一个时，不点名的调用到不了工具
    named = {"namespaceId": NAMESPACE}
    assert called[5][1] == {**named, "startUri": f"http://coa.example/namespace/{NAMESPACE}/ontology#Customers"}
    assert called[6:] == [
        ("coa___list_metrics", {"namespaceId": OTHER_NAMESPACE}),
        ("coa___query", {**named, "query": "What is Net Revenue?", "mode": "deep-reasoning"}),
        ("coa___query", {**named, "query": "What is Net Revenue?", "timeoutMs": 120000}),
        ("coa___rag_retrieval", {**named, "query": "late delivery incident", "maxResults": 5}),
        ("coa___list_metrics", {**named, "nextToken": "coa-wiring-invented-token"}),
    ]
    assert len(report.data["calls"]) == 12 and report.data["assertions_from_fixture"] == 4
    assert [row["label"] for row in report.data["calls"]][0] == "without_user"
    assert all(row["via"] == "console" for row in report.data["calls"][1:])
    for tool in guard.SERVICE_TOOLS:
        assert check(report, f"ok.{tool}.succeeded")["ok"] and check(report, f"ok.{tool}.not_empty")["ok"]
    for label in ("other_namespace", "mode", "timeout", "undeclared_argument", "invented_page_token"):
        assert check(report, f"refused.{label}.refused")["ok"] and check(report, f"refused.{label}.not_for_lack_of_a_user")["ok"]
    assert world.mutations() == []
    assert PASSWORD not in json.dumps(report.as_dict(), ensure_ascii=False)


def test_granted_smoke_does_not_need_and_does_not_use_a_grant_of_the_service_principal(world, run):
    world.add_target()
    world.granted = True  # 给服务主体的授权：不影响结果，也读不到任何东西
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert report.ok, failed(report)


def test_granted_smoke_fails_when_the_account_holds_no_grant(world, run):
    world.add_target()
    world.user_granted = False
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert {f"ok.{tool}.succeeded" for tool in guard.SERVICE_TOOLS} <= set(failed(report))


def test_granted_smoke_fails_on_a_service_that_still_answers_without_a_user(world, run):
    world.add_target()
    world.granted = True
    world.service_fallback = True
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert failed(report) == ["without_user.refused"]
    assert check(report, "without_user.refused")["detail"].endswith("这一次成功了，说明专用服务在按服务身份回答")


def test_granted_smoke_fails_when_the_console_does_not_carry_the_accounts_token(world, run):
    """调用到 COA 时没有点名用户：该成功的没成功，该因别的规则被拒的那一次（伪造的翻页令牌）是因为没带用户被拒的。"""
    world.add_target()
    world.console_sends_token = False
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert {f"ok.{tool}.succeeded" for tool in guard.SERVICE_TOOLS} <= set(failed(report))
    assert "refused.invented_page_token.not_for_lack_of_a_user" in failed(report)


def test_granted_smoke_stops_at_an_account_that_cannot_sign_in(world, run):
    world.add_target()
    report = run(steps.smoke_granted, calls=planned(), **{**AS_USER, "login": "someone-else"})
    assert failed(report) == ["user.signed_in"]
    assert console_calls(world) == []


def test_granted_smoke_compares_content_with_the_fixture(world, run):
    world.add_target()
    fixture = copy.deepcopy(FIXTURE)
    fixture["calls"]["query"]["contains"] = ["188000", "East"]
    report = run(steps.smoke_granted, calls=planned(fixture), **AS_USER)
    assert failed(report) == ["ok.query.contains_2"]


def test_a_call_that_should_be_refused_but_succeeds_fails_the_step(world, run):
    world.add_target()
    fixture = {**copy.deepcopy(FIXTURE), "extra_refusals": [{"tool": "query", "arguments": {"query": "How many employees?"}, "contains": ["Access denied"]}]}
    report = run(steps.smoke_granted, calls=planned(fixture), **AS_USER)
    assert failed(report) == ["refused.extra_1.refused", "refused.extra_1.contains_1"]


def test_a_cut_call_is_retried_once_and_both_attempts_are_recorded(world, run):
    world.add_target()
    world.console_cut_next = 1
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert report.ok, failed(report)
    first, second = report.data["calls"][1:3]
    assert (first["label"], first["attempt"], first["http"]) == ("ok.list_metrics", 1, 504)
    assert (second["label"], second["attempt"], second["http"]) == ("ok.list_metrics", 2, 200)


def test_a_call_cut_twice_fails(world, run):
    world.add_target()
    world.console_cut_next = 2
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert failed(report) == ["ok.list_metrics.succeeded", "ok.list_metrics.contains_1"]


def test_granted_dry_run_lists_every_call_and_sends_nothing(world, run):
    world.add_target()
    report = run(steps.smoke_granted, execute=False, calls=planned(), **AS_USER)
    assert report.ok and world.mcp_requests == [] and world.sign_ins == [] and len(report.planned) == 15


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda f: f["calls"].pop("graph_traversal"), "恰好有六个工具"),
        (lambda f: f["calls"].update(drop_table={"arguments": {}}), "恰好有六个工具"),
        (lambda f: f["calls"]["query"].update(arguments={}), "要有 query"),
        (lambda f: f["calls"]["query"].update(contains="188000"), "contains"),
        (lambda f: f["calls"]["query"].update(expect="ok"), "不认识的键"),
        (lambda f: f.update(extra_refusals=[{"tool": "delete", "arguments": {}}]), "六个工具之一"),
        (lambda f: f.update(namespace="x"), "不认识的顶层键"),
        (lambda f: f.pop("calls"), "顶层要有 calls"),
    ],
)
def test_a_malformed_fixture_is_refused(mutate, message):
    fixture = copy.deepcopy(FIXTURE)
    mutate(fixture)
    with pytest.raises(guard.Refused, match=message):
        planned(fixture)


@pytest.mark.parametrize("unpinned", [NAMESPACE, "not-a-uuid", OTHER_NAMESPACE + "\n"])
def test_the_unpinned_namespace_must_be_another_namespace(unpinned):
    with pytest.raises(guard.Refused, match="unpinned-namespace-id"):
        planned(unpinned=unpinned)


def test_cli_reads_the_fixture_before_any_client_exists(invoke, world, tmp_path):
    def no_clients(args, ids):
        raise AssertionError("不应当创建任何客户端")

    path = tmp_path / "fixture.json"
    path.write_text("{not json", encoding="utf-8")
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nnot a real one\n-----END CERTIFICATE-----\n")
    common = [
        "smoke-granted", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--unpinned-namespace-id", OTHER_NAMESPACE, "--fixture", str(path),
        "--console-url", CONSOLE_URL, "--console-ca-file", str(ca), "--console-workspace", WORKSPACE, "--idp-issuer", ISSUER,
        "--user-login", USER_LOGIN, "--user-password-parameter", "smoke-analyst-password-v3",
    ]
    code, document, _ = invoke(*common, "--execute", deps_factory=no_clients)
    assert code == 2 and "夹具文件" in document["error"]

    path.write_text(json.dumps(FIXTURE), encoding="utf-8")
    world.add_target()
    code, document, _ = invoke(*common)
    assert code == 0 and document["mode"] == "dry-run" and world.mcp_requests == []
    code, document, _ = invoke(*common, "--execute")
    assert code == 0 and document["ok"] and len(document["data"]["calls"]) == 12


def test_cli_ungranted_smoke_with_coa_checks(invoke, world):
    world.add_target()
    code, document, _ = invoke("smoke-ungranted", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--execute", "--coa-checks", "--audit-wait-seconds", "10")
    assert code == 0 and check(document, "coa.audit_refused_no_user")["ok"]


def test_the_shipped_example_fixture_is_well_formed():
    import pathlib

    example = pathlib.Path(__file__).resolve().parents[1] / "examples" / "granted-fixture.example.json"
    calls = steps.granted_calls(IDS, json.loads(example.read_text(encoding="utf-8")), OTHER_NAMESPACE)
    assert [call.tool for call in calls if call.succeeds] == [
        "list_metrics", "query", "describe_schema", "rag_retrieval", "translate_sparql", "graph_traversal",
    ]


# ---- 网关上挂着拦截器 ----


def test_behind_the_interceptor_the_call_without_a_user_is_refused_by_it_and_coa_is_not_asked(world, run):
    world.add_target()
    world.interceptor_attached = True
    report = run(steps.smoke_ungranted, probe_tool="list_metrics", coa_checks=True, audit_wait=30)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is True
    assert check(report, "ungranted.refused_by_interceptor")["ok"]
    assert steps.INTERCEPTOR_NO_PERSON in report.data["calls"][0]["head"]
    # 调用没有到 COA：两项 COA 一侧的核对不做，并说了为什么
    assert {item["id"]: item["reason"] for item in report.skipped} == {
        "coa.call_counted": steps.BEHIND_INTERCEPTOR, "coa.audit_refused_no_user": steps.BEHIND_INTERCEPTOR}
    assert world.audit == [] and world.mutations() == []


def test_behind_the_interceptor_a_refusal_by_coa_itself_fails_the_smoke(world, run):
    """网关说挂着拦截器，调用却到了 COA：拦截器没有在请求路径上。"""
    world.add_target()
    world.interceptor_attached = True
    world.interceptor_in_path = False
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert not report.ok and "ungranted.refused_by_interceptor" in failed(report)


def test_behind_the_interceptor_the_dry_run_says_what_is_not_checked(world, run):
    world.add_target()
    world.interceptor_attached = True
    report = run(steps.smoke_ungranted, execute=False, probe_tool="list_metrics", coa_checks=True, audit_wait=30)
    assert report.ok and any(steps.INTERCEPTOR_NO_PERSON in line for line in report.planned)
    assert world.tool_calls() == []


def test_the_interceptors_refusal_is_read_in_either_shape_it_can_arrive_in(world, run):
    """拦截器自己答的是 JSON-RPC 错误（假网关默认，用它的函数拼的）；平台或运行时把它压平成工具结果时是 isError 加
    同一段文字。两种形状都认。"""
    world.add_target()
    world.interceptor_attached = True
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert report.ok, failed(report)
    row = report.data["calls"][0]
    assert row["cut"] is True and row["isError"] is None and '"code": -32002' in row["head"]
    world.interceptor_flattened = True
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert report.ok, failed(report)
    row = report.data["calls"][0]
    assert row["cut"] is False and row["isError"] is True and row["head"].startswith("Tool execution failed: Tool Execution Denied")


@pytest.mark.parametrize("flattened", [False, True])
def test_behind_the_interceptor_the_reason_code_has_to_be_the_one_for_a_call_that_names_nobody(world, run, flattened):
    """原因码对得上才算：拦截器因为别的原因拒的（这里：它认出了调用方，后端没说为什么没封令牌），这一项不过。"""
    world.add_target()
    world.interceptor_attached, world.interceptor_flattened = True, flattened
    world.interceptor_why = "no_user_token"  # 拼出来的文字是 (reason: not_stated)
    report = run(steps.smoke_ungranted, **UNGRANTED)
    assert failed(report) == ["ungranted.refused_by_interceptor"]


# ---- smoke-granted 的第一条：不带用户令牌的那一次 ----
#
# 这一条保证的：数据只有带着本人令牌才读得到——不带令牌的直连调用被专用服务拒掉，文字是 coa.identity.no_user。
# 挂着拦截器时这一条由拦截器的拒绝担着（coa_identity_required，原因 no_principal）：调用到不了 COA，同样读不到数据。


def test_behind_the_interceptor_the_call_without_a_user_in_smoke_granted_is_the_interceptors_refusal(world, run):
    world.add_target()
    world.interceptor_attached = True
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is True
    first = report.data["calls"][0]
    assert first["label"] == "without_user" and "(reason: no_principal)" in first["head"]
    # 那一次没有到 COA；其余十一次是这个账户经控制台发的，照旧
    assert world.tool_calls() == [("coa___list_metrics", {"namespaceId": NAMESPACE})] and len(console_calls(world)) == 11
    assert [json.loads(event["message"])["identity"] for event in world.audit][0] == "user"


@pytest.mark.parametrize("flaw", ["interceptor_in_path", "interceptor_why"])
def test_behind_the_interceptor_smoke_granted_fails_when_the_call_without_a_user_is_not_refused_there(world, run, flaw):
    """变异：网关说挂着、函数却不在请求路径上（调用到了 COA，被它拒）；或者拦截器给的是别的原因。"""
    world.add_target()
    world.interceptor_attached = True
    setattr(world, flaw, False if flaw == "interceptor_in_path" else "no_user_token")
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert failed(report) == ["without_user.refused"]


def test_without_the_interceptor_the_call_without_a_user_in_smoke_granted_is_coas_refusal(world, run):
    world.add_target()
    report = run(steps.smoke_granted, calls=planned(), **AS_USER)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is False
    assert "coa.identity.no_user" in report.data["calls"][0]["head"]
    assert check(report, "without_user.refused")["expected"].endswith("'coa.identity.no_user'")
