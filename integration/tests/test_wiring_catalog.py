"""工具目录登记，以及控制台客户端。"""

from __future__ import annotations

import json

import product_source
import pytest
from wiring_fakes import AWS_ARGS, BASE_ARGS, CONSOLE_URL, GATEWAY_ID, PASSWORD, WORKSPACE, check, failed

from coa_wiring import steps
from coa_wiring import cli
from coa_wiring.console import ConsoleClient, ConsoleError, check_base_url, record_tools
from lpcoa_acceptance.http import UrllibTransport

PARAMETER = "launchpad-console-password-v3"


@pytest.fixture
def catalog_args(tmp_path):
    """register-catalog 的命令行参数；CA 文件在检出之外。``catalog_args(url=…, parameter=…, ca=…)`` 可以换其中一项。"""
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("placeholder", encoding="utf-8")

    def build(*, url=CONSOLE_URL, parameter=PARAMETER, ca=None):
        return ["register-catalog", *BASE_ARGS, *AWS_ARGS, "--console-url", url, "--console-workspace", WORKSPACE,
                "--console-user", "local-admin", "--console-password-parameter", parameter, "--console-ca-file", str(ca or ca_file)]

    return build


CATALOG = {
    "console_url": CONSOLE_URL, "ca_file": "ca.pem", "workspace": WORKSPACE,
    "username": "local-admin", "password_parameter": "launchpad-console-password-v3",
}


def test_register_imports_the_target_and_compares_definitions_with_the_gateway(world, run):
    world.add_target()
    report = run(steps.register_catalog, **CATALOG)
    assert report.ok, failed(report)
    posts = [(path, body) for method, path, _, body in world.console_requests if method == "POST"]
    assert posts == [
        ("/api/auth/login", {"username": "local-admin", "password": PASSWORD}),
        ("/api/registry/import-gateway", {"gateway_id": GATEWAY_ID, "target_ids": ["TARGET0001"], "refresh": True}),
    ]
    assert report.data["import"]["item"]["status"] == "APPROVED" and report.data["import"]["platform"] is True
    assert check(report, "catalog.definitions_match_live")["ok"]
    assert world.mutations() == ["registry.import"]
    assert world.tool_calls() == []  # 只列工具，不调用


def test_the_password_never_appears_in_the_result(world, invoke, catalog_args):
    world.add_target()
    code, document, err = invoke(*catalog_args(), "--execute")
    assert code == 0, document
    assert PASSWORD not in json.dumps(document) and PASSWORD not in err and "signed-session" not in json.dumps(document)


def test_register_is_a_dry_run_unless_executed(world, run):
    world.add_target()
    report = run(steps.register_catalog, execute=False, **CATALOG)
    assert report.ok and world.console_requests == [] and world.mcp_requests == [] and world.mutations() == []
    assert any("import-gateway" in line and "TARGET0001" in line for line in report.planned)


def test_register_needs_a_ready_target(world, run):
    report = run(steps.register_catalog, **CATALOG)
    assert failed(report) == ["target.exists"] and world.console_requests == []


def test_a_record_that_is_not_approved_fails(world, run):
    world.add_target()
    world.import_status = "PENDING_APPROVAL"
    report = run(steps.register_catalog, **CATALOG)
    assert failed(report) == ["import.status", "record.status"]


def test_a_stale_catalog_record_is_brought_up_to_the_gateway(world, run):
    """COA 多了一个工具、网关重新同步之后，目录里登记的还是旧的：这一步带着 refresh 导入，控制台把这条记录更新成网关
    现在列出的、重新批准，记录还是原来那一条（挂着它的 Agent 按 ID 认它）。"""
    world.add_target()
    assert run(steps.register_catalog, **CATALOG).ok
    record = world.records["record-target0001"]
    record["descriptors"]["mcp"]["tools"]["inlineContent"] = json.dumps({"tools": world.published_tools[:-1]})
    world.published_tools[2] = {**world.published_tools[2], "description": "changed"}
    report = run(steps.register_catalog, **CATALOG)
    assert report.ok, failed(report)
    item = report.data["import"]["item"]
    assert item["created"] is False and item["refreshed"] is True and item["record_id"] == "record-target0001"
    assert check(report, "catalog.tool_names")["ok"] and check(report, "catalog.definitions_match_live")["ok"]
    assert world.mutations() == ["registry.import", "registry.refresh"]
    assert list(world.records) == ["record-target0001"]  # 没有删，也没有另建


def test_a_record_that_already_matches_is_not_written_again(world, run):
    world.add_target()
    assert run(steps.register_catalog, **CATALOG).ok
    report = run(steps.register_catalog, **CATALOG)
    assert report.ok and report.data["import"]["item"]["refreshed"] is False
    assert world.mutations() == ["registry.import"]


def test_a_tool_list_the_console_could_not_read_stops_the_step_even_when_the_record_matches(world, run):
    """控制台读不到网关现在列出的工具时判不了记录是不是最新的：记录其实一致，这一步也不通过，重跑即可。"""
    world.add_target()
    assert run(steps.register_catalog, **CATALOG).ok
    world.refresh_refusal = "registry.refresh_unavailable"
    report = run(steps.register_catalog, **CATALOG)
    assert failed(report) == ["import.no_error"] and check(report, "catalog.definitions_match_live")["ok"]


@pytest.mark.parametrize("code", ["registry.not_refreshable", "registry.refresh_unavailable"])
def test_a_refresh_the_console_refuses_stops_the_step(world, run, code):
    """管理员否决或停用过的记录、网关当下列不出工具：控制台不改记录，这一步不通过。"""
    world.add_target()
    assert run(steps.register_catalog, **CATALOG).ok
    world.published_tools[2] = {**world.published_tools[2], "description": "changed"}
    world.refresh_refusal = code
    report = run(steps.register_catalog, **CATALOG)
    assert failed(report)[0] == "import.no_error" and check(report, "import.no_error")["actual"] == code
    assert "catalog.definitions_match_live" in failed(report)
    assert world.mutations() == ["registry.import"]


def test_a_record_with_missing_tools_fails_where_the_console_refuses_to_refresh(world, run):
    world.add_target()
    assert run(steps.register_catalog, **CATALOG).ok
    record = world.records["record-target0001"]
    record["descriptors"]["mcp"]["tools"]["inlineContent"] = json.dumps({"tools": []})
    world.refresh_refusal = "registry.not_refreshable"
    report = run(steps.register_catalog, **CATALOG)
    assert failed(report) == ["import.no_error", "catalog.tool_names", "catalog.definitions_match_live"]


def test_an_import_error_item_fails(world, run):
    world.add_target()
    original = world.console_http

    def held(method, url, headers, body, timeout=None):
        status, response_headers, text = original(method, url, headers, body, timeout)
        if url.endswith("/import-gateway"):
            document = json.loads(text)
            document["results"][0].update(error="name 'coa' is held", error_code="registry.name_held", status="DRAFT", record_id=None)
            text = json.dumps(document)
        return status, response_headers, text

    world.console_http = held
    report = run(steps.register_catalog, **CATALOG)
    assert failed(report) == ["import.no_error", "import.status"]
    assert check(report, "import.no_error")["actual"] == "registry.name_held"


def test_wrong_password_exits_3_without_importing(world, invoke, catalog_args):
    world.add_target()
    world.console_password = "something-else"
    code, document, _ = invoke(*catalog_args(), "--execute")
    assert code == 3 and document["error"] == "登录: HTTP 401 (auth.invalid_credentials)"
    assert world.mutations() == []


@pytest.mark.parametrize("url", ["http://console.example:8443", "https://console.example:8443/api", "console.example", "https://"])
def test_console_url_must_be_a_bare_https_origin(url, invoke, world, catalog_args):
    with pytest.raises(ConsoleError):
        check_base_url(url)
    code, _, _ = invoke(*catalog_args(url=url), "--execute", deps_factory=lambda a, i: (_ for _ in ()).throw(AssertionError("no clients")))
    assert code == 2


def test_missing_ca_file_is_refused(invoke, catalog_args):
    code, document, _ = invoke(*catalog_args(ca="/nonexistent/ca.pem"))
    assert code == 2 and "CA 文件" in document["error"]


def test_console_client_sends_workspace_and_session_cookie(world):
    client = ConsoleClient(CONSOLE_URL + "/", WORKSPACE, world.console_http)
    client.login("local-admin", PASSWORD)
    world.add_target()
    client.import_gateway(GATEWAY_ID, ["TARGET0001"])
    _, path, headers, _ = world.console_requests[-1]
    assert path == "/api/registry/import-gateway"
    assert headers["Cookie"] == "launchpad_session=signed-session" and headers["X-Workspace"] == WORKSPACE
    assert client.record("record-target0001")["status"] == "APPROVED"
    with pytest.raises(ConsoleError, match="HTTP 404"):
        client.record("missing")


@pytest.mark.parametrize("set_cookie", [[], [("Set-Cookie", "another=x; Path=/api")]])
def test_login_without_a_session_cookie_is_an_error(set_cookie):
    client = ConsoleClient(CONSOLE_URL, WORKSPACE, lambda *request: (200, set_cookie, "{}"))
    with pytest.raises(ConsoleError, match="Cookie"):
        client.login("local-admin", "x")


def test_the_fake_console_sends_the_session_cookie_as_the_backend_does(world):
    """替身的会话 Cookie 取自后端 auth.py：1.0.11 的候选里替身发 Path=/，login() 对真控制台全错，测试却是绿的。"""
    name, path = product_source.session_cookie()
    assert (name, path) == ("launchpad_session", "/api")
    body = json.dumps({"username": "local-admin", "password": PASSWORD}).encode()
    _, headers, _ = world.console_http("POST", CONSOLE_URL + "/api/auth/login", {}, body)
    assert [value for key, value in headers if key == "Set-Cookie" and value.startswith(f"{name}=") and f"Path={path};" in value]


def test_record_tools_tolerates_records_without_a_tool_list():
    assert record_tools({}) is None
    assert record_tools({"descriptors": {"mcp": {"tools": {"inlineContent": "not json"}}}}) is None
    assert record_tools({"descriptors": {"mcp": {"tools": {"inlineContent": json.dumps({"tools": [{"name": "a"}]})}}}}) == [{"name": "a"}]


def test_error_statuses_over_the_real_transport_are_console_errors():
    import io
    import types
    import urllib.error

    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {"X-A": "b"}, io.BytesIO(b'{"code": "x"}'))

    transport = UrllibTransport.__new__(UrllibTransport)  # 不建校验上下文：只换掉发请求的那一个
    transport._opener = types.SimpleNamespace(open=opener)
    assert transport("GET", "https://c.example/api", {}, None, 5) == (403, [("X-A", "b")], '{"code": "x"}')
    with pytest.raises(ConsoleError, match=r"^读目录记录: HTTP 403 \(x\)$"):
        ConsoleClient(CONSOLE_URL, WORKSPACE, transport).record("record-1")


def test_the_real_console_client_needs_a_readable_ca_file(tmp_path):
    with pytest.raises(Exception):  # noqa: B017, PT011 - 不是证书的文件建不出校验上下文
        cli._console_client(CONSOLE_URL, str(tmp_path / "missing.pem"), WORKSPACE)


# ---- 控制台属于哪套环境 ----


def no_clients(args, ids):
    raise AssertionError("不应当创建任何客户端")


def test_nothing_is_imported_into_a_console_whose_own_gateway_is_another_one(world, run):
    """地址给成了另一套环境的控制台：它自己的网关不是要接线的网关，登录之后、导入之前就停下。"""
    world.add_target()
    world.console_platform_gateway = "launchpad-gw-0123456789"
    report = run(steps.register_catalog, **CATALOG)
    assert failed(report) == ["console.platform_gateway"]
    assert check(report, "console.platform_gateway")["actual"] == ["launchpad-gw-0123456789"]
    assert world.mutations() == [] and world.records == {}
    assert [(method, path) for method, path, _, _ in world.console_requests] == [
        ("POST", "/api/auth/login"), ("GET", "/api/registry/import-gateway/preview"),
    ]


def test_the_console_environment_is_checked_before_the_import(world, run):
    world.add_target()
    report = run(steps.register_catalog, **CATALOG)
    assert check(report, "console.platform_gateway") == {
        "id": "console.platform_gateway", "ok": True, "expected": [GATEWAY_ID], "actual": [GATEWAY_ID],
        "detail": check(report, "console.platform_gateway")["detail"],
    }
    paths = [path for _, path, _, _ in world.console_requests]
    assert paths.index("/api/registry/import-gateway/preview") < paths.index("/api/registry/import-gateway")


def test_a_console_without_a_platform_gateway_is_refused(world, run):
    world.add_target()
    original = world.console_http

    def none_marked(method, url, headers, body, timeout=None):
        status, response_headers, text = original(method, url, headers, body, timeout)
        if url.endswith("/preview"):
            text = json.dumps({"gateways": [{"gateway_id": GATEWAY_ID, "platform": False}]})
        return status, response_headers, text

    world.console_http = none_marked
    report = run(steps.register_catalog, **CATALOG)
    assert failed(report) == ["console.platform_gateway"] and world.records == {}


@pytest.mark.parametrize(
    "parameter",
    ["launchpad-console-password", "launchpad-console-password-t1", "/lpcoa/v3/console-password-v3", "launchpad-console-password-v3\n", "v3"],
)
def test_the_password_parameter_must_be_named_for_this_environment(invoke, world, catalog_args, parameter):
    world.add_target()
    code, document, _ = invoke(*catalog_args(parameter=parameter), "--execute", deps_factory=no_clients)
    assert code == 2 and "--console-password-parameter" in document["error"]
    assert "（不带环境后缀的名字是默认部署的）" in document["error"]
    assert world.console_requests == []


def test_a_ca_file_inside_a_checkout_is_refused(invoke, catalog_args, tmp_path):
    (tmp_path / "checkout" / ".git").mkdir(parents=True)
    ca_file = tmp_path / "checkout" / "ca.pem"
    ca_file.write_text("placeholder", encoding="utf-8")
    code, document, _ = invoke(*catalog_args(ca=ca_file), deps_factory=no_clients)
    assert code == 2 and "git 检出" in document["error"]
