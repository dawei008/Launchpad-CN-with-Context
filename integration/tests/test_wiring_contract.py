"""工具照抄的另一边的常量，在仓库里还找得到。

接线工具按字面匹配 COA 专用服务说的话、调用它的初始化函数、读它的计数表，也调 Launchpad 控制台的接口。
这些都定义在 ``coa/`` 和 ``launchpad/`` 里。那边改了字面而这里没跟，单元测试（全是桩）看不出来，
所以在这里钉住：只读源码，不运行它们。
"""

from __future__ import annotations

import functools
import pathlib
import re

import pytest

from coa_wiring import coa, guard
from lpcoa_acceptance import console  # 接线工具经它调控制台：请求头是它发的

REPO = pathlib.Path(__file__).resolve().parents[2]


@functools.cache
def source(relative: str) -> str:
    """``relative`` 下全部 .py / .ts 源码拼在一起（不含测试和依赖目录）。"""
    root = REPO / relative
    assert root.exists(), f"{relative} 不在仓库里了：接线工具依赖的定义搬到哪去了？"
    files = [root] if root.is_file() else [
        path for path in root.rglob("*")
        if path.suffix in (".py", ".ts") and not {"node_modules", "tests", "__pycache__", ".venv"} & set(path.parts)
    ]
    return "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in files)


@pytest.mark.parametrize(
    "text",
    [coa.NOT_ENABLED_TEXT, coa.RATE_MINUTE_TEXT, coa.RATE_DAY_TEXT, coa.NOT_PINNED_TEXT, coa.NO_PIN_TEXT, coa.NAMESPACE_REQUIRED_TEXT,
     # 开放的数据域在控制项里：属性名、它的类型，以及两种读不到时的原因码
     'control.get("namespaces")', 'raw.get("SS")', '"no_namespace_pin"', '"bad_namespace_pin"',
     coa.MODE_REFUSED_TEXT, coa.TIMEOUT_REFUSED_TEXT, coa.UNDECLARED_TEXT, f'"{coa.AUDIT_EVENT}"',
     "MIN#%Y%m%d%H%M", "DAY#%Y%m%d", "SERVICE#"],
)
def test_coa_service_runtime_still_says_what_the_tool_matches(text):
    assert text in source("coa/packages/mcp-server/src")


@pytest.mark.parametrize(
    "text",
    [f'USER_TOKEN_META_KEY = "{coa.USER_TOKEN_META_KEY}"', f'CALLER_REF_META_KEY = "{coa.CALLER_REF_META_KEY}"',
     f'CODE_PREFIX = "{coa.IDENTITY_CODE_PREFIX}"', '"token_malformed"', '"token_invalid"', '"user_token_malformed"',
     '"user_token_invalid"', "not_authorized", "no_user", "identity=None if identity is None else identity.kind",
     'NO_USER_CODE = f"{CODE_PREFIX}no_user"', "namespace=None if namespace is None else _clip(namespace)", "principal=config.principal",
     "caller_agent_id=", "caller_session_id=", '"agentId"', '"userSub"'],
)
def test_coa_service_runtime_still_speaks_the_end_user_contract_the_tool_checks(text):
    assert text in source("coa/packages/mcp-server/src")


@pytest.mark.parametrize("text", ['@router.post("/tools/call")', "name: str", "arguments: dict[str, Any]", "coa_delegation.is_coa_tool"])
def test_launchpad_console_still_tries_a_coa_tool_as_the_signed_in_user(text):
    assert text in source("launchpad/backend/app/routers/tools.py")


@pytest.mark.parametrize("text", ['"hub"', "coa/user-token", "coa/caller-ref"])
def test_launchpad_still_sends_the_two_keys_and_names_the_console_hub(text):
    assert text in source("launchpad/backend/app/services/coa_delegation.py")


@pytest.mark.parametrize("tool", guard.SERVICE_TOOLS)
def test_coa_service_runtime_still_publishes_the_six_tools(tool):
    assert f"def {tool}(" in source("coa/packages/mcp-server/src")


@pytest.mark.parametrize(
    "text",
    ['"set-service-identity-limits"', '"disable-service-identity"', '"enable-service-identity"',
     '"callsPerMinute"', '"callsPerDay"', '"CONTROL"', '"control"', '"principal"',
     # 写开放的数据域：动作名、三个参数、条件写入、应答里的两项、表里记“何时、谁”的两个属性
     '"set-service-identity-namespaces"', '_NAMESPACES_KEYS = frozenset({"action", "name", "namespaces", "expected", "by"})',
     'ConditionExpression=condition', '"previous": expected', '"namespacesSetAt"', '"namespacesSetBy"',
     "are not what expected says"],
)
def test_coa_initializer_still_has_the_actions_the_tool_invokes(text):
    assert text in source("coa/idp/init/handler.py")


@pytest.mark.parametrize("text", ['"verifiedCallerRoleArn"', '"verifiedAt"', '"verifiedRuntimeArn"', "/runtime-endpoint/DEFAULT", '{"AWS": caller_role_arn}'])
def test_coa_policy_script_still_records_the_verification_the_tool_reads(text):
    assert text in source("coa/scripts/cn_service_runtime_policy.py")


@pytest.mark.parametrize(
    "text",
    ['"idp-init"', '"mcp-service-calls"', "mcp-svc-${identity.name}", coa.ENV_PRINCIPAL,
     coa.ENV_RATE_TABLE, coa.ENV_CALLS_PER_MINUTE, coa.ENV_CALLS_PER_DAY],
)
def test_coa_stacks_still_name_resources_the_way_the_tool_derives_them(text):
    assert text in source("coa/infra/lib")


def test_no_coa_stack_and_no_runtime_code_fixes_the_namespaces_in_a_variable_any_more():
    """本工具只按控制项判开放的数据域：COA 的栈和 runtime 的代码都不把它写进变量。"""
    assert "MCP_SERVICE_NAMESPACES" not in source("coa/infra/lib")
    assert "MCP_SERVICE_NAMESPACES" not in source("coa/packages/mcp-server/src")


def test_the_runtimes_own_role_may_write_the_counters_and_nothing_else_of_its_items():
    """开放的数据域谁能改：专用 runtime 自己不能。它的角色对计数表只有这两条，更新时只许动这四个属性。"""
    stack = source("coa/infra/lib/stacks/services/mcp-stack.ts")
    assert '"dynamodb:Attributes": ["pk", "sk", "calls", "expiresAt"]' in stack
    # 整个栈里碰 DynamoDB 的语句是六条：三条是专用 runtime 的（读控制项、写计数、读数据域记录里的名字），
    # 三条是“开放给 Agent”那个函数的。读名字的那条不碰计数表。
    assert stack.count('actions: ["dynamodb:') == 6
    assert stack.count('actions: ["dynamodb:GetItem"]') == 4 and stack.count('actions: ["dynamodb:UpdateItem"]') == 2


def test_the_console_function_may_write_the_open_set_and_its_record_and_nothing_else():
    """开放的数据域的第二个写入者：控制台“开放给 Agent”背后的函数。它只许动这六个属性——开关、验证记录、限额、计数都不在里面。"""
    stack = source("coa/infra/lib/stacks/services/mcp-stack.ts")
    start = stack.index("export const AGENT_ACCESS_WRITABLE_ATTRIBUTES")
    listed = re.findall(r'"([A-Za-z]+)"', stack[start:stack.index("];", start)])
    assert listed == ["pk", "sk", "namespaces", "namespacesSetAt", "namespacesSetBy", "namespaceOpenings"]
    assert '"dynamodb:Attributes": [...AGENT_ACCESS_WRITABLE_ATTRIBUTES]' in stack
    # 函数只经 API 进来：直接调用被拒（包装层的设置），处理函数是控制面的那一个。
    assert '"coa_control_plane.agent_access.handler.handler",\n      "deny",' in stack
    handler = source("coa/packages/control-plane/src/coa_control_plane/agent_access/handler.py")
    for attribute in ("namespaces", "namespacesSetAt", "namespacesSetBy", "namespaceOpenings"):
        assert f'"{attribute}"' in handler
    assert '"enabled"' not in handler and "verifiedRuntimeArn" not in handler and "callsPer" not in handler



def test_the_mark_of_the_console_writer_is_one_word_in_three_places_and_the_operators_way_cannot_state_it():
    """``namespacesSetBy = "console:<sub>"`` is how a change made in the console is told from one made by
    the operator's way. The function that writes it, the runtime that reads it and the initializer that
    refuses it as a stated name must mean the same prefix."""
    writer = source("coa/packages/control-plane/src/coa_control_plane/agent_access/handler.py")
    runtime = source("coa/packages/mcp-server/src/coa_mcp/service_mode.py")
    initializer = source("coa/idp/init/handler.py")
    assert '_CONSOLE_WRITER = "console:"' in writer and 'who = f"{_CONSOLE_WRITER}{sub}"' in writer
    assert '_CONSOLE_WRITER = "console:"' in runtime
    assert '_RESERVED_BY_PREFIX = "console:"' in initializer
    assert "if by.strip().lower().startswith(_RESERVED_BY_PREFIX):" in initializer


@pytest.mark.parametrize(
    "text",
    ['prefix="/api/auth"', '@router.post("/login")', 'prefix="/api/registry"', '@router.post("/import-gateway")',
     '@router.get("/records/{record_id}")', '@router.get("/import-gateway/preview")', f'WORKSPACE_HEADER = "{console.WORKSPACE_HEADER}"', "gateway_id", "target_ids",
     "refresh: bool = False", "refresh=req.refresh"],
)
def test_launchpad_console_still_has_the_endpoints_the_tool_calls(text):
    assert text in source("launchpad/backend/app/routers")


@pytest.mark.parametrize(
    ("text", "where"),
    [('GATEWAY_NAME = "launchpad-gw"', "launchpad/backend/app/services/gateway_bootstrap.py"),
     ('"launchpad-gateway-role"', "launchpad/infra/stacks"),
     ('"inlineContent": json.dumps({"tools": tools})', "launchpad/backend/app/services/registry_backend.py"),
     # 导入预览里，控制台自己的网关标 platform（register-catalog 靠它确认控制台属于哪套环境）
     ('"platform": platform,', "launchpad/backend/app/services/registry_console.py"),
     ('"gateway_id": gateway["gatewayId"],', "launchpad/backend/app/services/registry_console.py"),
     ('return {"gateways": gateways}', "launchpad/backend/app/services/registry_console.py"),
     # 带 refresh 的导入：每一项说这条记录改写了没有（register-catalog 把它记进结果）
     ('item["refreshed"] = refreshed', "launchpad/backend/app/services/registry_console.py"),
     # 读不到网关现在列出的工具：先于“一致不一致”判断，所以记录已经一致时也是失败项（wiring_fakes 照这个顺序）
     ('    if tools is None or (platform and source != "live"):\n        return record, False, (REFRESH_UNAVAILABLE_CODE,',
      "launchpad/backend/app/services/registry_console.py")],
)
def test_launchpad_still_names_the_gateway_and_stores_tools_as_the_tool_expects(text, where):
    assert text in source(where)
