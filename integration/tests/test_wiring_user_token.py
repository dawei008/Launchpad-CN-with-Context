"""最终用户身份的一组冒烟（``coa/docs/cn/interfaces/mcp-service-identity.md`` 第 3a 节）：没带、无效、有效。"""

from __future__ import annotations

import base64
import json
import pathlib
from types import SimpleNamespace

import pytest
from wiring_fakes import (
    AWS_ARGS, BASE_ARGS, CONSOLE_URL, ISSUER, PASSWORD, PRINCIPAL_ARGS, USER_LOGIN, USER_SUB, USER_TOKEN, WORKSPACE,
    check, failed,
)

from coa_wiring import coa, sso, steps

STEP = {
    "probe_tool": "list_metrics", "user_granted": True,
    "console_url": CONSOLE_URL, "ca_file": "/outside/ca.pem", "workspace": WORKSPACE, "issuer": ISSUER,
    "login": USER_LOGIN, "password_parameter": "smoke-analyst-password-v3",
    "coa_checks": True, "audit_wait": 30, "call_timeout": 200,
}
AUDIT_CHECKS = [
    "coa.audit_none_refused", "coa.audit_system_task_refused", "coa.audit_forged_refused", "coa.audit_empty_refused",
    "coa.audit_valid_is_user",
]
LABELS = ["none", "none.system_task", "invalid.forged", "invalid.empty"]

REPO = pathlib.Path(__file__).resolve().parents[2]


def metas(world):
    """直接经网关发的每次工具调用的 ``_meta``（没带的是 ``None``）。"""
    return [params.get("_meta") for method, params in world.mcp_requests if method == "tools/call"]


# ---- 通过的情形 ----


def test_all_three_groups_pass_on_a_service_that_follows_the_contract(world, run):
    world.add_target()
    report = run(steps.smoke_user_token, **STEP)
    assert report.ok, failed(report)
    # 直接经网关四次：没带（只有调用方引用）、没带并自报 system_task、伪造、空串；经控制台一次。
    none, stated, forged, empty = metas(world)
    assert coa.USER_TOKEN_META_KEY not in none and coa.USER_TOKEN_META_KEY not in stated
    assert "noUserReason" not in none[coa.CALLER_REF_META_KEY]
    assert stated[coa.CALLER_REF_META_KEY]["noUserReason"] == "system_task"
    assert forged[coa.USER_TOKEN_META_KEY].count(".") == 2 and empty[coa.USER_TOKEN_META_KEY] == ""
    for meta, turn in ((forged, "invalid-forged"), (empty, "invalid-empty")):
        ref = meta[coa.CALLER_REF_META_KEY]
        assert (ref["agentId"], ref["turn"], ref["userSub"]) == ("coa-wiring", turn, steps.FORGED_SUBJECT)
        assert ref["sessionId"] == report.data["caller_session"]
    assert [method for method, _ in world.mcp_requests].count("console:tools/call") == 1
    assert world.sign_ins == [(USER_LOGIN, ISSUER, "password given")]
    assert [row["label"] for row in report.data["calls"]] == [*LABELS, "valid"]
    assert all(check(report, check_id)["ok"] for check_id in AUDIT_CHECKS)
    assert world.mutations() == []


@pytest.mark.parametrize(("service_granted", "user_granted"), [(True, True), (True, False), (False, True), (False, False)])
def test_a_call_without_a_token_is_refused_whatever_the_service_principal_was_granted(world, run, service_granted, user_granted):
    """没有服务身份后备：服务主体在数据域里有没有授权，没带令牌的两次都被拒；带令牌的那次只看这个用户的授权。"""
    world.add_target()
    world.granted, world.user_granted = service_granted, user_granted
    report = run(steps.smoke_user_token, **{**STEP, "user_granted": user_granted})
    assert report.ok, failed(report)
    rows = {row["label"]: row for row in report.data["calls"]}
    assert all(rows[label]["isError"] is True for label in LABELS)
    assert "coa.identity.no_user" in rows["none"]["head"] and "coa.identity.no_user" in rows["none.system_task"]["head"]
    assert rows["valid"]["isError"] is (not user_granted)


def test_the_forged_token_is_shaped_like_the_real_one_and_signed_by_nobody(world):
    token = steps.forged_token(world.clock.now())
    header, claims, signature = (base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)) for part in token.split("."))
    assert json.loads(header) == {"alg": "RS256", "typ": "JWT", "kid": "coa-wiring-smoke"}
    document = json.loads(claims)
    assert (document["aud"], document["azp"], document["sub"]) == ("coa-mcp-delegated", "launchpad-web", steps.FORGED_SUBJECT)
    assert document["exp"] - document["iat"] == 900
    assert signature.startswith(b"coa-wiring: not a signature")


# ---- 抓得住的缺陷 ----


def test_a_service_that_still_answers_as_its_service_identity_fails(world, run):
    """按服务身份回答的专用服务，服务主体又有授权：没带令牌的调用成功了，正因为如此才不过。"""
    world.add_target()
    world.granted = True
    world.service_fallback = True
    report = run(steps.smoke_user_token, **STEP)
    assert failed(report) == [
        "none.refused", "none.code", "none.system_task.refused", "none.system_task.code",
        "coa.audit_none_refused", "coa.audit_system_task_refused",
    ]


def test_a_service_that_downgrades_an_invalid_token_fails_even_though_the_calls_succeed(world, run):
    """无效令牌被降成服务身份去执行：调用成功了，正因为如此才是缺陷。"""
    world.add_target()
    world.granted = True
    world.service_fallback = True
    world.downgrades_invalid_tokens = True
    report = run(steps.smoke_user_token, **STEP)
    assert {
        "invalid.forged.refused", "invalid.forged.code", "invalid.empty.refused", "invalid.empty.code",
        "coa.audit_forged_refused", "coa.audit_empty_refused",
    } <= set(failed(report))


def test_a_service_that_ignores_the_keys_is_caught_by_the_valid_call(world, run):
    """两个键被忽略的专用服务：带着有效令牌的调用也成了“没带”，被拒。"""
    world.add_target()
    world.ignores_user_tokens = True
    report = run(steps.smoke_user_token, **STEP)
    assert {"invalid.forged.code", "invalid.empty.code", "valid.succeeded", "coa.audit_valid_is_user"} <= set(failed(report))


def test_a_console_that_does_not_send_the_token_is_caught_by_the_call_and_the_audit_line(world, run):
    """控制台没有带令牌（或拦截器删了两个键）：这次调用到 COA 时没有点名用户，被拒；服务主体有授权也一样。"""
    world.add_target()
    world.granted = True
    world.console_sends_token = False
    report = run(steps.smoke_user_token, **STEP)
    assert failed(report) == ["valid.succeeded", "coa.audit_valid_is_user"]
    assert "令牌没有到 COA" in check(report, "coa.audit_valid_is_user")["detail"]
    assert "coa.identity.no_user" in next(row for row in report.data["calls"] if row["label"] == "valid")["head"]


def test_a_user_without_a_grant_must_not_be_served_by_the_service_identitys_grant(world, run):
    world.add_target()
    world.granted = True
    world.user_granted = False
    report = run(steps.smoke_user_token, **{**STEP, "user_granted": False})
    assert report.ok, failed(report)
    assert "coa.identity.not_authorized" in next(row for row in report.data["calls"] if row["label"] == "valid")["head"]
    # 说它有授权而实际被拒，或者反过来，都不过。
    report = run(steps.smoke_user_token, **{**STEP, "user_granted": True})
    assert failed(report) == ["valid.succeeded"]


def test_a_refusal_for_another_reason_does_not_count_as_the_expected_refusal(world, run):
    world.add_target()
    world.enabled = False  # 开关没开：三次都被拒，但原因不是身份
    report = run(steps.smoke_user_token, **STEP)
    assert {"none.code", "none.system_task.code", "invalid.forged.code", "invalid.empty.code", "valid.succeeded"} <= set(failed(report))
    assert check(report, "invalid.forged.refused")["ok"]


def test_an_account_that_cannot_sign_in_is_a_failed_check_and_the_rest_is_still_judged(world, run):
    world.add_target()
    report = run(steps.smoke_user_token, **{**STEP, "login": "someone-else"})
    assert failed(report) == ["valid.signed_in"]
    assert [row["label"] for row in report.data["calls"]] == LABELS
    assert "coa.audit_valid_is_user" not in [item["id"] for item in report.as_dict()["checks"]]
    assert PASSWORD not in json.dumps(report.as_dict(), ensure_ascii=False)


def test_without_coa_checks_the_audit_lines_are_skipped_not_passed(world, run):
    world.add_target()
    report = run(steps.smoke_user_token, **{**STEP, "coa_checks": False})
    assert report.ok
    assert {item["id"] for item in report.skipped} == set(AUDIT_CHECKS)


def test_nothing_of_a_token_or_a_password_is_in_the_result(world, run):
    world.add_target()
    report = run(steps.smoke_user_token, **STEP)
    document = json.dumps(report.as_dict(), ensure_ascii=False, default=str)
    assert USER_TOKEN not in document and PASSWORD not in document
    assert "eyJ" not in document and "not a signature" not in document


def test_it_needs_a_ready_target(world, run):
    assert failed(run(steps.smoke_user_token, **STEP)) == ["target.exists"]
    assert world.tool_calls() == [] and world.sign_ins == []


# ---- 演练和命令行 ----

ARGS = [
    "smoke-user-token", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS,
    "--user-granted", "yes",
    "--console-url", CONSOLE_URL, "--console-workspace", WORKSPACE, "--idp-issuer", ISSUER,
    "--user-login", USER_LOGIN, "--user-password-parameter", "smoke-analyst-password-v3",
]


@pytest.fixture
def ca(tmp_path: pathlib.Path) -> str:
    path = tmp_path / "ca.pem"
    path.write_text("-----BEGIN CERTIFICATE-----\nnot a real one\n-----END CERTIFICATE-----\n")
    return str(path)


def test_the_default_is_a_dry_run_that_calls_nothing_and_signs_nobody_in(world, invoke, ca):
    world.add_target()
    code, result, _ = invoke(*ARGS, "--console-ca-file", ca, "--coa-checks")
    assert code == 0 and result["mode"] == "dry-run"
    assert world.tool_calls() == [] and world.sign_ins == [] and world.mutations() == []
    plan = "\n".join(result["planned"])
    for expected in ("没带令牌", "noUserReason=system_task", "coa.identity.no_user", "coa.identity.token_invalid", "coa.identity.token_malformed",
                     "/api/tools/call", USER_LOGIN, "identity=user"):
        assert expected in plan


def test_execute_through_the_command_line(world, invoke, ca):
    world.add_target()
    code, result, err = invoke(*ARGS, "--console-ca-file", ca, "--coa-checks", "--execute")
    assert code == 0, (failed(result), err)
    assert result["mode"] == "execute" and len(result["data"]["calls"]) == 5


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (["--user-password-parameter", "smoke-analyst-password"], "以 -v3 结尾"),
        (["--user-password-parameter", "/launchpad/v3/password-v3"], "不带斜杠"),
        (["--idp-issuer", "http://entry.example.internal:8443/idp/realms/platform"], "--idp-issuer"),
        (["--idp-issuer", "https://entry.example.internal:8443/idp"], "--idp-issuer"),
        (["--console-url", "http://console.example.internal:8443"], "https"),
        (["--user-login", "Admin@Example.com"], "--user-login"),
    ],
)
def test_arguments_are_checked_before_any_client_exists(world, invoke, ca, change, said):
    def no_clients(args, ids):
        raise AssertionError("这次调用不应当创建任何客户端")

    code, result, _ = invoke(*ARGS, "--console-ca-file", ca, *change, deps_factory=no_clients)
    assert code == 2 and said in result["error"]


def test_a_ca_file_inside_a_checkout_is_refused(world, invoke):
    inside = str(pathlib.Path(__file__).resolve().parent / "ca.pem")
    code, result, _ = invoke(*ARGS, "--console-ca-file", inside)
    assert code == 2 and "git 检出" in result["error"]


def test_the_expectation_must_be_stated(invoke, ca, capsys):
    with pytest.raises(SystemExit):
        invoke(*[a for a in ARGS if a not in ("--user-granted", "yes")], "--console-ca-file", ca)
    assert "--user-granted" in capsys.readouterr().err


# ---- 真实的登录代码与控制台接口的衔接（``coa_wiring.sso``） ----


class _Console:
    """验收驱动的 ``Console`` 里这一步用到的两样。"""

    def __init__(self, kind: str = "console", status: int = 200, body: object = None, permissions: object = ("agents.deploy", "identity.grant")) -> None:
        self.kind, self.status, self.body = kind, status, body
        #: what GET /api/auth/status says the signed-in account holds; an exception class means the route fails
        self.permissions = permissions
        self.accounts: list[tuple[str, str]] = []
        self.requests: list[tuple[str, str, object, float]] = []

    def sso_sign_in(self, account, issuer):
        self.accounts.append((account.login, issuer))
        return SimpleNamespace(kind=self.kind, code="auth.account_pending" if self.kind == "pending" else "")

    def call(self, method, path, body=None, *, timeout=60.0, headers=None):
        self.requests.append((method, path, body, timeout))
        if path == "/api/auth/status":
            if self.permissions is None:
                return SimpleNamespace(status=500, json=lambda: {"code": "internal"})
            return SimpleNamespace(status=200, json=lambda: {"authenticated": True, "username": USER_LOGIN, "permissions": sorted(self.permissions)})
        return SimpleNamespace(status=self.status, json=lambda: self.body)


def test_the_signed_in_user_tries_the_tool_through_the_consoles_own_endpoint():
    console = _Console(body={"content": [{"type": "text", "text": '{"metrics": []}'}], "isError": False})
    user = sso.SignedInUser(console)
    user.sign_in(USER_LOGIN, PASSWORD, ISSUER)
    assert console.accounts == [(USER_LOGIN, ISSUER)]
    answer = user.call_tool("coa___list_metrics", {}, timeout=200)
    # 登录之后先只读地看一眼这个账号有没有经控制台调工具要的那项权限，再调
    assert [request[:2] for request in console.requests] == [("GET", "/api/auth/status"), ("POST", "/api/tools/call")]
    assert console.requests[1] == ("POST", "/api/tools/call", {"name": "coa___list_metrics", "arguments": {}}, 200)
    assert answer == {"http": 200, "isError": False, "text": '{"metrics": []}'}


def test_a_refusal_by_coa_comes_back_as_a_tool_error_with_its_text():
    text = "Error executing tool list_metrics: coa.identity.not_authorized: User 'x' has no grants on namespace 'y'"
    user = sso.SignedInUser(_Console(body={"content": [{"type": "text", "text": text}], "isError": True}))
    assert user.call_tool("coa___list_metrics", {}, timeout=1) == {"http": 200, "isError": True, "text": text}


def test_a_console_error_is_not_mistaken_for_a_tool_result():
    user = sso.SignedInUser(_Console(status=401, body={"code": "auth.sign_in_again"}))
    assert user.call_tool("coa___list_metrics", {}, timeout=1) == {"http": 401, "isError": None, "text": "auth.sign_in_again"}


@pytest.mark.parametrize("kind", ["pending", "refused", "idp-refused"])
def test_an_account_that_does_not_reach_the_console_is_an_error_without_credentials(kind):
    user = sso.SignedInUser(_Console(kind=kind))
    with pytest.raises(sso.SsoError) as caught:
        user.sign_in(USER_LOGIN, PASSWORD, ISSUER)
    assert kind in str(caught.value) and PASSWORD not in str(caught.value)


def test_an_account_without_the_permission_to_call_tools_is_told_so_before_any_call():
    """经控制台调工具（POST /api/tools/call）要“部署”这项权限，新批准的成员默认没有。

    不先看的话，读数据的冒烟到调用那一步才以 403 auth.permission_required 停下，话里看不出缺的是哪一项、去哪里给。
    """
    console = _Console(permissions=("identity.grant",))
    user = sso.SignedInUser(console)
    with pytest.raises(sso.SsoError) as caught:
        user.sign_in(USER_LOGIN, PASSWORD, ISSUER)
    said = str(caught.value)
    assert USER_LOGIN in said and "agents.deploy" in said and "部署" in said and "POST /api/tools/call" in said
    assert "配置中心" in said and "用户" in said and PASSWORD not in said
    assert [request[:2] for request in console.requests] == [("GET", "/api/auth/status")]


def test_the_permission_is_the_one_the_consoles_route_asks_for():
    policy = (REPO / "launchpad/backend/app/core/route_policy.py").read_text(encoding="utf-8")
    assert f'PERM_AGENT_DEPLOY = "perm:{sso.TOOL_CALL_PERMISSION}"' in policy
    assert '("POST", "/api/tools/call"): PERM_AGENT_DEPLOY' in policy
    words = json.loads((REPO / "launchpad/frontend/src/locales/zh-CN/common.json").read_text(encoding="utf-8"))

    def said(value):
        if isinstance(value, dict):
            return set().union(*(said(inner) for inner in value.values())) if value else set()
        return {value} if isinstance(value, str) else set()

    assert sso.TOOL_CALL_PERMISSION_LABEL in said(words)


def test_a_status_answer_that_cannot_be_read_does_not_stand_in_the_way():
    # 看不到不等于没有：调用自己会说
    console = _Console(permissions=None, body={"content": [], "isError": False})
    user = sso.SignedInUser(console)
    user.sign_in(USER_LOGIN, PASSWORD, ISSUER)
    assert user.call_tool("coa___list_metrics", {}, timeout=1)["http"] == 200


def test_the_real_factory_builds_the_acceptance_drivers_console_trusting_only_the_given_ca(ca, monkeypatch):
    trusted: list[str] = []

    def transport(ca_file):
        trusted.append(ca_file)
        return lambda *request: (599, [], "")

    monkeypatch.setattr(sso, "UrllibTransport", transport)
    user = sso.signed_in_user(CONSOLE_URL, ca, WORKSPACE)
    console = user._console
    assert type(console).__module__ == "lpcoa_acceptance.console"
    assert (console.base, console.workspace) == (CONSOLE_URL, WORKSPACE)
    assert trusted == [ca]


def test_user_sub_of_the_stand_in_is_not_the_forged_one():
    assert USER_SUB != steps.FORGED_SUBJECT


# ---- 网关上挂着拦截器 ----


def test_behind_the_interceptor_the_direct_calls_are_its_refusals_and_the_console_call_still_reads_as_the_user(world, run):
    """拦截器挂着时，直接经网关的四次由它先拒（调用方自己写的令牌不起作用），到不了 COA；按本人读数据的那一次经
    控制台，COA 的审计行里仍然是这个用户。"""
    world.add_target()
    world.interceptor_attached = True
    report = run(steps.smoke_user_token, **STEP)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is True
    for label in LABELS:
        assert steps.INTERCEPTOR_NO_PERSON in check(report, f"{label}.code")["expected"]
    assert check(report, "valid.succeeded")["ok"] and check(report, "coa.audit_valid_is_user")["ok"]
    skipped = {item["id"]: item["reason"] for item in report.skipped}
    assert set(skipped) == set(AUDIT_CHECKS[:4]) and set(skipped.values()) == {steps.BEHIND_INTERCEPTOR}
    assert world.mutations() == []


def test_behind_the_interceptor_a_direct_call_that_reaches_coa_fails_the_step(world, run):
    """网关说挂着拦截器，没带主体令牌的调用却到了 COA（被 COA 拒）：拦截器没有在请求路径上。"""
    world.add_target()
    world.interceptor_attached = True
    world.interceptor_in_path = False
    report = run(steps.smoke_user_token, **STEP)
    assert not report.ok
    assert set(failed(report)) >= {f"{label}.code" for label in LABELS}


def test_behind_the_interceptor_a_console_that_does_not_carry_the_user_is_still_caught(world, run):
    world.add_target()
    world.interceptor_attached = True
    world.console_sends_token = False
    report = run(steps.smoke_user_token, **STEP)
    assert not report.ok and "valid.succeeded" in failed(report)


def test_after_the_attach_the_step_requires_the_interceptor_and_so_shows_the_sealed_path(world, run):
    """挂接之后的那一次：网关上有拦截器、直连的四次拿到的是它的拒绝、经控制台的一次按这个人读到了数据——三件事
    一起成立，读到的数据只可能是经密封路来的。"""
    world.add_target()
    world.interceptor_attached = True
    report = run(steps.smoke_user_token, **STEP, require_interceptor=True)
    assert report.ok, failed(report)
    assert check(report, "gateway.interceptor_attached")["ok"]
    assert check(report, "valid.succeeded")["ok"] and check(report, "coa.audit_valid_is_user")["ok"]


def test_reading_data_on_a_gateway_without_the_interceptor_does_not_count_as_the_sealed_path(world, run):
    """网关上没有拦截器时，同样读得到数据（不经过密封路）：别的检查都过，这一步仍然不通过。"""
    world.add_target()
    report = run(steps.smoke_user_token, **STEP, require_interceptor=True)
    assert not report.ok and failed(report) == ["gateway.interceptor_attached"]
    assert check(report, "gateway.interceptor_attached")["detail"].endswith("网关上没有拦截器时，读到数据不经过密封路，不能算")
    # 不要求时，同样的环境是通过的
    assert run(steps.smoke_user_token, **STEP).ok
