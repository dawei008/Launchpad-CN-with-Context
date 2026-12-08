"""驱动按字面依赖的另一边的东西，在 ``launchpad/`` 和 ``coa/`` 的源码里还找得到。

这里不起后端，保证的是：驱动发的每一个请求在后端的路由表里有，读的每一个字段、认的每一个
错误码、用的每一个名字在源码里有。那边改了字面，这里会红，提醒把 ``lpcoa_acceptance`` 跟上。
"""

from __future__ import annotations

import pathlib
import re

import acceptance_fakes as fakes
import pytest
from acceptance_support import EXECUTE

from lpcoa_acceptance import console, items

REPO = pathlib.Path(__file__).resolve().parents[2]
BACKEND = REPO / "launchpad" / "backend" / "app"


def source(*parts: str) -> str:
    return (REPO.joinpath(*parts)).read_text(encoding="utf-8")


def routes() -> list[tuple[str, re.Pattern[str]]]:
    """Launchpad 后端的路由表（``core/route_policy.py``）：（方法，路径的模式）。"""
    found = re.findall(r'\("(GET|POST|PUT|PATCH|DELETE)", "(/api/[^"]*)"\)', source("launchpad", "backend", "app", "core", "route_policy.py"))
    assert len(found) > 100
    return [(method, re.compile(re.sub(r"\{[a-z_]+\}", "[^/]+", re.escape(path).replace(r"\{", "{").replace(r"\}", "}")))) for method, path in found]


@pytest.mark.parametrize("applications", [False, True], ids=["application page closed", "application page open"])
def test_every_request_of_a_round_to_the_console_api_is_a_route_of_the_backend(env, files, accept, applications):
    env.idp.registration_open = applications
    code, _, _ = accept("--round", "--first-admin-login", "--run-id", "r1", *EXECUTE)
    assert code == 0
    table = routes()
    sent = {(method, url.removeprefix(fakes.CONSOLE)) for method, url in env.requests if url.startswith(f"{fakes.CONSOLE}/api/")}
    # 申请页开着时第 35 项多出来的四条：申请入口，管理员的列表、通过、拒绝
    asked = {path.split("/")[-1] for method, path in sent if "/applications" in path or path.endswith("/oidc/apply")}
    assert asked == ({"apply", "applications", "approve", "reject"} if applications else set())
    # 数据请求不是后端的路由：主机的 nginx 问过后端之后把它转给 COA 的入口（前缀见 test_the_host_serves_…）
    forwarded = {(method, path) for method, path in sent if path.startswith("/api/coa/data/")}
    assert len(forwarded) >= 8
    sent -= forwarded
    assert len(sent) > 20
    unknown = sorted((method, path) for method, path in sent if not any(m == method and p.fullmatch(path) for m, p in table))
    assert unknown == []


def test_the_public_api_route_and_its_header():
    text = source("launchpad", "backend", "app", "routers", "public_api.py")
    assert 'APIRouter(prefix="/v1"' in text and '@router.get("/agents"' in text and "authorization: str | None = Header(" in text
    assert f'CODE_INVALID = "{console.INVALID_TOKEN}"' in source("launchpad", "backend", "app", "services", "api_access.py")


def test_the_pairing_routes_and_what_they_answer():
    """程序一侧的两个接口在 /v1 下，不在路由表里（那张表只管 /api）；字面照后端的写。"""
    text = source("launchpad", "backend", "app", "routers", "api_access.py")
    assert 'public_router = APIRouter(prefix="/v1/auth"' in text and 'router = APIRouter(prefix="/api/auth"' in text
    assert console.PAIRING_START_PATH == "/v1/auth/pairings" and '@public_router.post("/pairings"' in text
    assert console.PAIRING_TOKEN_PATH == "/v1/auth/pairings/token" and '@public_router.post("/pairings/token"' in text
    assert console.CREDENTIALS_PATH == "/api/auth/api-credentials" and console.PAIRINGS_PATH == "/api/auth/pairings"
    for literal in ('"device_code": device_code', '"user_code": user_code', '"access_token": raw', '"credential_id": credential.id',
                    '"username": user.username', '{"redirect": _begin_confirmation(', '"credentials": rows', f'PAGE = "{console.API_ACCESS_PAGE}"',
                    'return _back(view, settings, confirmed="1")', "error=reason"):
        assert literal in text, literal
    oidc = source("launchpad", "backend", "app", "services", "oidc.py")
    assert 'query["max_age"] = "0"' in oidc and 'query["prompt"] = "login"' in oidc


@pytest.mark.parametrize("path, literals", [
    ("routers/auth.py", [f'COOKIE_NAME = "{console.SESSION_COOKIE}"', 'SESSION_COOKIE_PATH = "/api"', f'OIDC_SESSION_COOKIE = "{console.OIDC_SESSION_COOKIE}"',
                         '"auth.invalid_credentials"', '"auth_required"', '"authenticated"', '"sso_login_url"', '"username"', '"user_id"', '"role"',
                         '"email"', "logout_url", 'f"/?auth_error={code}"']),
    ("services/oidc.py", [f'LOGIN_PATH = "{console.OIDC_LOGIN_PATH}"', f'CALLBACK_PATH = "{console.OIDC_CALLBACK_PATH}"', '"code_challenge_method": "S256"']),
    ("services/users.py", [f'"{console.PENDING}"', f'"{console.DISABLED}"']),
    ("routers/users.py", ["workspace_ids", '"items"']),
    ("routers/workspaces.py", [f'WORKSPACE_HEADER = "{console.WORKSPACE_HEADER}"']),
    ("routers/api_access.py", ['@router.get("/api-credentials")', '@router.delete("/api-credentials/{credential_id}")', '@router.delete("/api-credentials")',
                               '@router.get("/pairings/{user_code}")', '@router.post("/pairings/{user_code}/approve")']),
    ("routers/registry.py", ['"/import-gateway/preview"']),
    ("routers/agents.py", ['"job_id": job.id', '"agents": out', '"status": agent.status']),
    ("schemas/agent.py", ["harness_template: HarnessTemplate", "model_id: str", "class InvokeResponse", "latency_ms: int", "session_id: str",
                          'HarnessTemplate = Literal["launchpad", "deepseek"]']),
    ("schemas/model_providers.py", ["models_seen: list[str]", "findings: dict[str, Any]", "configured: bool", "credential_ssm_parameter: str | None",
                                    "credential_provider: str", "api_model_name: str", "model_id: str", "probe: bool = True",
                                    'ProviderKind = Literal["openai_compatible"]', 'ProbeState = Literal["never", "ok", "failed"]']),
    ("core/model_credential_names.py", ["launchpad-<provider>-<env>", "launchpad-<provider>-<env>-api-key"]),
])
def test_the_console_literals_the_driver_relies_on(path, literals):
    text = (BACKEND / path).read_text(encoding="utf-8")
    assert [literal for literal in literals if literal not in text] == []


def test_the_identity_function_actions_and_their_answers():
    handler = source("coa", "idp", "init", "handler.py")
    for action in ("add-user", "delete-user", "disable-user", "get-user"):
        assert f'action == "{action}"' in handler
    for literal in ('event.get("resetPassword"', '"passwordSecretName": secret_name', '"created": created'):
        assert literal in handler
    documented = source("coa", "docs", "cn", "interfaces", "idp.md")
    for literal in ('`{"username", "email", "found", "enabled": false}`', '`{"username", "email", "exists", "id", "enabled", "emailVerified", "approved", "groups", "groupPaths"}`',
                    "<prefix>-<env>-idp/initial-admin-password", "{prefix}-{env}-idp/users/", "`<login name>@platform.invalid`"):
        assert literal in documented, literal


def test_the_names_the_identity_stack_gives_its_secrets_and_function():
    stack = source("coa", "infra", "lib", "constructs", "cn", "idp", "self-hosted-idp.ts")
    assert '`${this.prefixed("idp")}/initial-admin-password`' in stack and '`${this.prefixed("idp")}/users/`' in stack
    # 函数名 <前缀>-<环境>-idp-init 是接线工具推出来的同一个（它的对照测试在 test_wiring_contract.py）
    ctx_names = {"console": "c", "issuer": "i", "init": "f", "password_parameter": "p", "initial_admin_secret": "s", "user_secret_prefix": "u",
                 "member": "m", "key": "k", "agent": "a", "provider": "pr", "model": "mo", "namespace": "n", "deployment": "d", "lockout": "30", "concurrent": "5", "host_stack": "h",
                 "identity": "i", "target": "t", "service_log_group": "g", "launchpad_env": "e"}
    assert all(items.plan_of(number, ctx_names)["calls"] for number in items.TITLES)


# 数据页面是“控制台后端代持令牌”（coa/docs/cn/interfaces/entry.md）：浏览器里没有 COA 的令牌，
# 没有 `<控制台>/authenticate/` 回调，转发前缀是 `/api/coa/data/`，请求只带控制台会话。下面三条把驱动
# 认的字面钉在两边的源码上。


def test_the_driver_names_no_client_id_the_identity_provider_reserves():
    """驱动不替浏览器向身份源要任何令牌；它提到的客户端只有控制台登录用的那一个，而且身份源还在建它。"""
    initializer = source("coa", "idp", "init", "idp_init.py")
    listed = re.search(r"^RESERVED_CLIENT_IDS = \(([^)]*)\)", initializer, re.MULTILINE)
    assert listed is not None
    reserved = re.findall(r'"([^"]+)"', listed.group(1))
    assert reserved and console.LOGIN_CLIENT not in reserved and f'LAUNCHPAD_CLIENT_ID = "{console.LOGIN_CLIENT}"' in initializer
    package = REPO / "integration" / "acceptance" / "lpcoa_acceptance"
    for path in sorted(package.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert not [name for name in reserved if f'"{name}"' in text], path.name
        assert "data_token" not in text and "id_token_hint" not in text, path.name


def test_the_data_pages_shell_holds_no_token_and_sends_the_marker():
    shell = source("launchpad", "frontend", "src", "coa-shell", "README.md")
    for literal in ("`/runtime-config.json`", "`authority`", "`clientId`", "`apiEndpoint` (`/api/coa/data`)"):
        assert literal in shell, literal
    assert "authenticate/*" not in source("launchpad", "frontend", "src", "coa-shell", "routes.tsx")
    assert f'export const DATA_REQUEST_HEADER = "{console.DATA_REQUEST_HEADER}";' in source("launchpad", "frontend", "src", "coa", "auth", "session.ts")
    assert '<div id="root"></div>' in source("launchpad", "frontend", "index.html")


def test_the_sign_in_form_fields_are_the_ones_coas_own_acceptance_fills():
    """登录的做法与 COA 的验收对齐：同一张表单、同一组字段（那边用浏览器填，这里直接提交）。"""
    theirs = source("coa", "e2e-cn", "lib", "auth.py")
    for field in ("username", "password", "password-new", "password-confirm"):
        assert f'"#{field}"' in theirs, field
    ours = source("integration", "acceptance", "lpcoa_acceptance", "idp.py")
    for field in ('"password-new"', '"password-confirm"', '"password"', '"username"'):
        assert field in ours
    flow = source("coa", "e2e-cn", "lib", "oidc.py")
    for literal in ('"code_challenge_method": "S256"', '"scope": "openid email profile"', '"response_type": "code"'):
        assert literal in flow and literal in ours
    assert items.ADMIN_USER_VARIABLE in source("coa", "e2e-cn", "lib", "config.py") and items.ADMIN_PASSWORD_VARIABLE in source("coa", "e2e-cn", "lib", "config.py")


def test_the_data_api_paths_are_coas():
    models = "".join(path.read_text(encoding="utf-8") for path in (REPO / "coa" / "models").rglob("*.smithy"))
    for uri in ('uri: "/namespaces")', 'uri: "/namespaces/{namespaceId}")', 'uri: "/namespaces/{namespaceId}/sources")'):
        assert uri in models, uri
    assert "namespaces: NamespaceSummaryList" in models and "namespace: NamespaceDetail" in models and "namespaceId: Uuid" in models


def test_the_guard_is_the_repositorys_one():
    import coa_wiring.guard as wiring_guard

    from lpcoa_acceptance import cli

    assert cli.FROZEN is wiring_guard.FROZEN and cli.FROZEN_GUARD is wiring_guard.FROZEN_GUARD
    assert pathlib.Path(wiring_guard.FROZEN_GUARD.__file__).resolve() == REPO / "platform" / "guard" / "frozen_guard.py"
    assert cli.FROZEN_HOSTS_VARIABLE in source("launchpad", "tests", "e2e", "cn", "target.ts")


def test_the_host_serves_what_the_data_pages_item_reads():
    """28 项读的运行时配置、它走的转发路径、各种拒绝的代码，是主机脚本和后端写的那些。"""
    generated = source("launchpad", "infra", "ec2", "data-pages.sh")
    fake = fakes.Env().console.runtime_config
    assert fake is not None
    for literal in ('"authority": issuer', '"clientId": client', f'"apiEndpoint": "{fake["apiEndpoint"]}"', f'"agentCoreEndpoint": "{fake["agentCoreEndpoint"]}"'):
        assert literal in generated, literal
    site = source("launchpad", "infra", "ec2", "nginx-site.sh")
    for literal in ("location = /runtime-config.json {", f"location ^~ {fake['apiEndpoint']}/ {{", f"location = {console.DATA_AUTHORIZE_PATH} {{\n    return 404;",
                    f"location ^~ {console.DIRECT_COA_PREFIX.rsplit('/', 1)[0]}/ {{\n    return 404;", 'default "auth.required";',
                    f'"{console.NO_IDENTITY}" "{console.NO_IDENTITY}";', f'"{console.CROSS_SITE}" "{console.CROSS_SITE}";',
                    "auth_request /_launchpad_coa_authorize;", 'if (${NGINX_SESSION_COOKIE_VAR} !~ "${NGINX_SESSION_COOKIE_SHAPE}") { return 401; }'):
        assert literal in site, literal
    backend = source("launchpad", "backend", "app", "services", "data_pages.py")
    for literal in (f'CODE_NO_IDENTITY = "{console.NO_IDENTITY}"', f'CODE_CROSS_SITE = "{console.CROSS_SITE}"', f'ANTI_FORGERY_HEADER = "{console.DATA_REQUEST_HEADER}"',
                    'SUBREQUEST_HEADER = "X-Launchpad-Subrequest"', 'SUBREQUEST_VALUE = "data-pages"', 'AUTHORIZATION_HEADER = "X-Coa-Authorization"'):
        assert literal in backend, literal
    assert console.SIGN_IN_FIRST == "auth.required" and f'("GET", "{console.DATA_AUTHORIZE_PATH}")' in source("launchpad", "backend", "app", "core", "route_policy.py")


def test_the_literals_items_32_to_43_take_from_both_products():
    from lpcoa_acceptance import cli, items_more, items_sso

    golden = source("launchpad", "backend", "scripts", "e2e_golden_path.py")
    assert '"teal" in turn2["text"].lower()' in golden
    # 41 项挂的是网关上 COA 的目标，问的是题目文件的第一题
    assert items.PLATFORM in items.PARTLY_NEED_WIRING and "agent_questions" in cli.ITEM_ARGUMENTS[items.PLATFORM]
    # 41 项的轮次走对话页的那条路（成员在对话页用的就是它，带事件流）；同步的 /invoke 也记对话（记在发送者名下）
    chat = source("launchpad", "backend", "app", "routers", "chat.py")
    assert '@router.post("/chat/{agent_id}")' in chat and "_track_session = track_session" in chat
    invoke = source("launchpad", "backend", "app", "routers", "agents.py")
    assert "record_turn(" in invoke[invoke.index('@router.post("/agents/{agent_id}/invoke"'):invoke.index('@router.delete("/agents/{agent_id}")')]
    stream = source("launchpad", "backend", "app", "services", "chat.py") + source("launchpad", "backend", "app", "services", "invoke.py")
    for literal in ('meta = {"session_id": session_id,', '"event": "meta",', '"event": "delta",', '"data": {"text": text[index : index + BUFFERED_CHUNK_CHARS]},', 'yield {"event": "done", "data": done}'):
        assert literal in stream, literal
    assert '{"type": "gateway", "name": args.gateway_target}' in golden
    assert items_more.MEMORY_FACT == "teal"
    assert 'client.get(f"/api/traces/{session_id}")' in source("launchpad", "backend", "scripts", "e2e_traces.py")
    users = source("launchpad", "backend", "app", "services", "users.py")
    assert f'"{items_more.DEPLOY_PERMISSION}"' in users and '"expired" if is_expired(user, now)' in users and f'"{items_sso.EXPIRED}"' in users
    # 内置管理员的名字：两边是同一个常量
    assert f'BUILTIN_ADMIN_USERNAME = "{items.BUILTIN_ADMIN_USERNAME}"' in source("launchpad", "backend", "app", "core", "config.py")
    assert f"LAUNCHPAD_AUTH_USERNAME={items.BUILTIN_ADMIN_USERNAME}\\n" in source("launchpad", "infra", "ec2", "bootstrap-host.sh")
    # 新成员默认不能建 Agent，没有权限时的错误码（37 项）
    assert f'    "{items_more.DEPLOY_PERMISSION}": False,' in users
    assert f'"{items_more.PERMISSION_REQUIRED}"' in source("launchpad", "backend", "app", "routers", "auth.py")
    policy = source("launchpad", "backend", "app", "core", "route_policy.py")
    assert f'PERM_AGENT_DEPLOY = "perm:{items_more.DEPLOY_PERMISSION}"' in policy and '("POST", "/api/agents"): PERM_AGENT_DEPLOY,' in policy
    assert '"workspace.forbidden"' in source("launchpad", "backend", "app", "routers", "workspaces.py")
    assert '"chat.session_not_found"' in source("launchpad", "backend", "app", "routers", "chat.py")
    initializer = source("coa", "idp", "init", "idp_init.py")
    assert "BRUTE_FORCE_FAILURES = 30" in initializer and '"registrationAllowed": False' in initializer
    assert cli_default("lockout_failures") == 30
    service = source("coa", "docs", "cn", "interfaces", "mcp-service-identity.md")
    for literal in ('SecretId=f"<prefix>-<env>-idp/service/{NAME}"', '"grant_type": "client_credentials"', 's["tokenEndpoint"]', "`coa-mcp-service`"):
        assert literal in service, literal
    models = "".join(path.read_text(encoding="utf-8") for path in (REPO / "coa" / "models").rglob("*.smithy"))
    for uri in ('uri: "/grants")', 'uri: "/roles")', 'uri: "/system-health")', 'uri: "/namespaces/{namespaceId}/grants")'):
        assert uri in models, uri
    # 38 项（和 33、34 的探针）认的现状：平台的列表要求主体至少有一个角色，读自己的授权对每个已登录的主体放行
    from lpcoa_acceptance import items_more, items_sso

    assert items.OWN_GRANTS_PATH == "/principals/me/grants"
    assert 'uri: "/principals/{principalId}/grants")' in models and "grants: GrantSummaryList" in models
    assert 'SELF_PRINCIPAL = "me"' in source("coa", "packages", "control-plane", "src", "coa_control_plane", "grants", "list_principal_grants_handler.py")
    policy = " ".join(source("coa", "libs", "common", "src", "coa_authorization", "seed", "default.cedar").split())
    assert 'permit ( principal, action == SCL::Action::"viewOwnGrants", resource is SCL::Namespace );' in policy
    assert ('permit ( principal, action == SCL::Action::"list", resource is SCL::Namespace ) '
            "when { !principal.globalRoles.isEmpty() || !principal.resourceRoles.isEmpty() };") in policy


def test_the_applicants_names_follow_the_rule_the_entry_and_the_provider_apply():
    """第 35 项自己申请账号：登录名的规则、表单的字段、两个函数的名字、控制台的三条接口，都是产品里的那一份。"""
    from lpcoa_acceptance import console, idp, items_sso

    entry = source("coa", "entry", "src", "coa_entry", "bundled_idp.py")
    assert f'LOGIN_NAME = re.compile(r"{items_sso.APPLICANT_NAME.pattern}")' in entry
    fragments = re.search(r"RESERVED_LOGIN_FRAGMENTS = \(([^)]*)\)", entry).group(1)
    assert tuple(re.findall(r'"([^"]+)"', fragments)) == items_sso.RESERVED_FRAGMENTS
    assert 'REGISTRATION_NAME_FIELD = "username"' in entry and "/login-actions/registration" in entry
    assert items_sso.applicant_name_fits("lpcoa-acc-" + "r" * 18 + "-ap1") and not items_sso.applicant_name_fits("lpcoa-acc-" + "r" * 19 + "-ap1")
    registration = source("coa", "idp", "init", "registration.py")
    assert f'CONTACT_ATTRIBUTE = "{idp.CONTACT_FIELD}"' in registration
    initializer = source("coa", "idp", "init", "idp_init.py")
    assert f'DEFAULT_CLIENT_ID = "{idp.MCP_CLIENT}"' in initializer and f'MCP_LOOPBACK_REDIRECT = "{idp.MCP_REDIRECT}"' in initializer
    built_in = re.search(r"BUILT_IN_CLIENTS = \(([^)]*)\)", initializer).group(1)
    assert set(re.findall(r'"([^"]+)"', built_in)) | {console.LOGIN_CLIENT, idp.MCP_CLIENT} == set(idp.TOKEN_CLIENTS)
    handler = source("coa", "idp", "init", "handler.py")
    assert '"check-applications": frozenset({"action"})' in handler and "``<prefix>-<env>-idp-applications``" in handler
    # 那个函数没有按期限删申请的动作：验收里"定时的那次检查不删任何账号"量的就是它
    assert "sweep" not in handler and "sweep_applications" not in source("coa", "idp", "init", "applications.py")
    assert 'applications_function=f"{deployment}-idp-applications"' in source("integration", "acceptance", "lpcoa_acceptance", "items.py")
    # 控制台一侧
    oidc = source("launchpad", "backend", "app", "services", "oidc.py")
    assert f'APPLY_PATH = "{console.APPLY_PATH}"' in oidc
    router = source("launchpad", "backend", "app", "routers", "account_applications.py")
    for route in (f'@router.get("{console.APPLICATIONS_PATH}")', f'@router.post("{console.APPLICATIONS_PATH}/{{application_id}}/approve")',
                  f'@router.post("{console.APPLICATIONS_PATH}/{{application_id}}/reject")', "workspace_ids: list[str] | None = None", "groups: list[str]"):
        assert route in router, route
    service = source("launchpad", "backend", "app", "services", "idp_applications.py")
    assert f'"{console.APPLICATIONS_NOT_SUPPORTED}"' in service and '"rejected": answer.get("rejected") is True' in service
    assert '"create" in known.prompt_values_supported' in service  # 控制台和这一项按同一句话判断申请页开没开


def cli_default(name: str):
    from lpcoa_acceptance import cli

    return next(action.default for action in cli.build_parser()._actions if action.dest == name)


def test_the_stacks_with_data_are_the_ones_the_deployment_protects():
    from lpcoa_acceptance import items_more

    sys_path = str(REPO / "integration" / "deploy" / "tests")
    import sys

    if sys_path not in sys.path:
        sys.path.insert(0, sys_path)
    import preflight_fakes

    assert set(items_more.DATA_STACKS) == set(preflight_fakes.COA_PROTECTED)


def test_the_builtin_administrators_name_is_written_in_one_place():
    """内置应急管理员的名字，驱动自己不写（`--console-user`、变量文件的 LPCOA_CONSOLE_ADMIN_USER 给）；
    测试和本机脚本各只有一个变量写着它。"""
    package = REPO / "integration" / "acceptance" / "lpcoa_acceptance"
    for path in sorted(package.glob("*.py")):
        assert not re.search(r"""console_user\s*=\s*["']|login_local\(["']""", path.read_text(encoding="utf-8")), path.name
    tests = REPO / "integration" / "tests"
    written = {path.name: len(re.findall(r"""(?:--console-user|LPCOA_CONSOLE_ADMIN_USER)["']\s*[,:]\s*["'](?!--)""", path.read_text(encoding="utf-8")))
               for path in sorted(tests.glob("*acceptance*.py")) if path.name != pathlib.Path(__file__).name}
    assert not {name: count for name, count in written.items() if count}, written
    assert fakes.Env().console.admin_user == fakes.BUILTIN_ADMIN
    local = source("launchpad", "tests", "e2e", "oidc-local", "acceptance.py")
    assert local.count('"--console-user", BUILTIN_ADMIN') == 1 and '"--console-user", "' not in local
    assert f"LAUNCHPAD_AUTH_USERNAME={re.search(r'^BUILTIN_ADMIN = \"([^\"]+)\"', local, re.M).group(1)}\n" in source("launchpad", "tests", "e2e", "oidc-local", "env.sh")


def test_a_gateway_tool_reference_is_built_the_way_the_consoles_wizard_builds_it():
    """41、43 项挂网关目标：引用里带注册中心的记录号和这个工作区的网关号，取自可挂载的记录。只写名字的引用后端拒绝。"""
    registry = source("launchpad", "backend", "app", "services", "registry_console.py")
    for literal in ('"name": record["name"],', '"record_id": record["recordId"],', '"gateway_id": gateway.get("gatewayId"),', '"attachable": attachable,'):
        assert literal in registry, literal
    assert '@router.get("/attachables")' in source("launchpad", "backend", "app", "routers", "registry.py")
    wizard = source("launchpad", "frontend", "src", "lib", "agent-spec.ts")
    assert "? { record_id: server.record_id, gateway_id: server.gateway_id, ...kept }" in wizard and 'return { type: "gateway", name: n, ...(config ? { config } : {}) };' in wizard
    assert 'GATEWAY_TOOL_UNBOUND_CODE = "agent.gateway_tool_unbound"' in source("launchpad", "backend", "app", "schemas", "agent.py")


def test_the_last_administrator_rule_and_the_way_round_it_are_the_products():
    """38 项把测试账号临时升成控制台管理员：改回去时认的错误码、和不受这条规则管的那条路，都是后端写的。"""
    from lpcoa_acceptance import items_more

    users = source("launchpad", "backend", "app", "services", "users.py")
    assert f'"{items_more.LAST_ADMIN}",' in users and "def ensure_not_last_admin(db: Session, user: User) -> None:" in users
    withdrawn = users[users.index("def disable_for_provider("):users.index("# --- admin management")]
    assert "Deliberately NOT subject to the last-admin guard" in withdrawn and "current.status = STATUS_DISABLED" in withdrawn
    assert "if _is_active_admin(user):\n        ensure_not_last_admin(db, user)" in users  # 停用之后的那一行可以删


def test_trying_a_tool_needs_the_permission_item_27_lends():
    """27 项后一半让一个成员经控制台"试调一个工具"：这条路由在产品里要"部署"权限，驱动借出的就是这一项。"""
    from lpcoa_acceptance import identity

    policy = source("launchpad", "backend", "app", "core", "route_policy.py")
    assert '("POST", "/api/tools/call"): PERM_AGENT_DEPLOY' in policy and 'PERM_AGENT_DEPLOY = "perm:agents.deploy"' in policy
    assert identity.TRY_A_TOOL == "agents.deploy"
