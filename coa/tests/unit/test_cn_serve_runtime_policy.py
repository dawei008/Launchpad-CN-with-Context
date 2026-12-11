# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``scripts/cn_serve_runtime_policy.py``: the resource policy of the serve runtime.

Every AWS client is a fake; nothing here reaches AWS. What the policy document does is
read by a small evaluator of its own statements (``_decision``): who is denied, who is
not, for which action.
"""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_spec = importlib.util.spec_from_file_location(
    "cn_serve_runtime_policy", Path(__file__).resolve().parents[2] / "scripts" / "cn_serve_runtime_policy.py"
)
assert _spec is not None and _spec.loader is not None
policy = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = policy  # dataclasses look the module up by name
_spec.loader.exec_module(policy)

REGION = "cn-northwest-1"
ACCOUNT = "123456789012"
RUNTIME = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa3_v3_context_manager-AbCd123456"
ENDPOINT = f"{RUNTIME}/runtime-endpoint/DEFAULT"
ROLE = f"arn:aws-cn:iam::{ACCOUNT}:role/"
ENTRY = ROLE + "coa3-v3-identity-EntryTaskDefTaskRole-1A2B3C"
DATA_LAYER = ROLE + "coa3-v3-data-layer-DataLayerApiFnServiceRole-4D5E6F"
MCP = ROLE + "coa3-v3-mcp-McpRuntimeExecutionRole-7G8H9I"
SERVICE = ROLE + "coa3-v3-mcp-ServiceLaunchpadRuntimeExecutionRole-0J1K2L"
CALLERS = sorted([ENTRY, DATA_LAYER, MCP, SERVICE])
# who must be refused: an administrator, and a role whose identity policy allows the
# invocation of every runtime of the account (a console's evaluation worker is one)
ADMIN = f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/deploy-admin/i-0123456789"
ADMIN_ROLE = ROLE + "deploy-admin"
WORKER = ROLE + "launchpad-eval-worker-v3"
OTHER = ROLE + "coa-policy-deny-test"
TARGET = ("--resource-prefix", "coa3", "--env", "v3")

INVOKE = "bedrock-agentcore:InvokeAgentRuntime"
NOT_PLAIN = [
    "bedrock-agentcore:InvokeAgentRuntimeForUser",
    "bedrock-agentcore:InvokeAgentRuntimeCommand",
    "bedrock-agentcore:InvokeAgentRuntimeCommandShell",
    "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStream",
    "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStreamForUser",
]
EXPLICIT_DENY = (
    f"User: {ADMIN} is not authorized to perform: bedrock-agentcore:InvokeAgentRuntime on resource: {RUNTIME} "
    "with an explicit deny in a resource-based policy"
)
IMPLICIT_DENY = (
    f"User: arn:aws-cn:sts::{ACCOUNT}:assumed-role/low-privilege/s is not authorized to perform: "
    f"bedrock-agentcore:InvokeAgentRuntime on resource: {RUNTIME} because no identity-based policy allows the "
    "bedrock-agentcore:InvokeAgentRuntime action"
)


class _Runaway(BaseException):
    """Not an Exception, so the code under test cannot take it for a refusal."""


class _Error(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": message}}


class _Ssm:
    def __init__(self) -> None:
        self.parameters = {
            "/coa3/serve/runtime-arn": RUNTIME,
            "/coa3/v3/serve/callers/entry": ENTRY,
            "/coa3/v3/serve/callers/data-layer": DATA_LAYER,
            "/coa3/v3/serve/callers/mcp": MCP,
            "/coa3/v3/serve/callers/mcp-service": SERVICE,
        }
        self.read: list[str] = []

    def get_parameter(self, Name: str) -> dict:  # noqa: N803
        self.read.append(Name)
        if Name not in self.parameters:
            raise _Error("ParameterNotFound")
        return {"Parameter": {"Value": self.parameters[Name]}}


def _as_the_service_returns_it(text: str, resource: str) -> str:
    """The real service keeps the document but not the order of the principals: it returns the
    list of ``Principal.AWS`` in an order of its own, and not the same on the runtime and on its
    endpoint (seen on a deployed runtime). Here: rotated, by one place on one, by two on the other."""
    document = json.loads(text)
    places = 2 if resource.endswith("/runtime-endpoint/DEFAULT") else 1
    for statement in document.get("Statement") or []:
        principal = statement.get("Principal") if isinstance(statement, dict) else None
        if isinstance(principal, dict) and isinstance(principal.get("AWS"), list):
            listed = principal["AWS"]
            principal["AWS"] = listed[places % len(listed) :] + listed[: places % len(listed)] if listed else listed
    return json.dumps(document)


class _Control:
    def __init__(self) -> None:
        #: what was put, as it was put; the service returns it reordered (``_as_the_service_returns_it``)
        self.policies: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []

    def put_resource_policy(self, resourceArn: str, policy: str) -> None:  # noqa: N803
        self.calls.append(("put", resourceArn))
        self.policies[resourceArn] = policy

    def get_resource_policy(self, resourceArn: str) -> dict:  # noqa: N803
        if resourceArn not in self.policies:
            return {}
        return {"policy": _as_the_service_returns_it(self.policies[resourceArn], resourceArn)}

    def delete_resource_policy(self, resourceArn: str) -> None:  # noqa: N803
        self.calls.append(("delete", resourceArn))
        if resourceArn not in self.policies:
            raise _Error("ResourceNotFoundException")
        del self.policies[resourceArn]


class _Runtime:
    """The data plane as one principal sees it: a list of outcomes, the last one repeating."""

    def __init__(self, *outcomes: str) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[dict] = []

    def invoke_agent_runtime(self, **kwargs: Any) -> dict:
        self.requests.append(kwargs)
        if len(self.requests) > 200:
            raise _Runaway("the probe loop did not stop")
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if outcome == "served":
            return {"statusCode": 200}
        if outcome == "denied":
            raise _Error("AccessDeniedException", EXPLICIT_DENY)
        if outcome == "implicit":
            raise _Error("AccessDeniedException", IMPLICIT_DENY)
        raise _Error(outcome)


class _Sts:
    def __init__(self, arn: str) -> None:
        self.arn = arn
        self.assumed: list[str] = []

    def get_caller_identity(self) -> dict:
        return {"Arn": self.arn}

    def assume_role(self, RoleArn: str, RoleSessionName: str) -> dict:  # noqa: N803
        self.assumed.append(RoleArn)
        return {"Credentials": {"AccessKeyId": "ASIAEXAMPLE", "SecretAccessKey": "x", "SessionToken": "y"}}


class _World:
    """Everything the script talks to, and a session factory handing it out."""

    def __init__(self, caller: str = ADMIN) -> None:
        self.ssm, self.control, self.sts = _Ssm(), _Control(), _Sts(caller)
        self.own_runtime = _Runtime("denied")
        self.assumed_runtime = _Runtime("denied")
        self.clients: list[str] = []

    def session(self, **kwargs: Any) -> Any:
        world, assumed = self, "aws_access_key_id" in kwargs

        class Session:
            def client(self, name: str) -> Any:
                world.clients.append(name)
                # a KeyError here is a client the script has no business asking for
                return {
                    "ssm": world.ssm,
                    "bedrock-agentcore-control": world.control,
                    "sts": world.sts,
                    "bedrock-agentcore": world.assumed_runtime if assumed else world.own_runtime,
                }[name]

        return Session()

    def run(self, command: str, *extra: str, timeout: str = "120") -> int:
        return policy.main(
            [command, "--region", REGION, *TARGET, "--timeout", timeout, *extra], session_factory=self.session
        )

    def documents(self) -> list[dict]:
        return [json.loads(text) for text in self.control.policies.values()]


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Time passes only by sleeping, and sleeping takes no time."""
    elapsed = [0.0]
    monkeypatch.setattr(policy.time, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
    monkeypatch.setattr(policy.time, "monotonic", lambda: elapsed[0])


def _no_session(**_kwargs: Any) -> Any:
    raise AssertionError("a session was opened")


# ── what the document does ─────────────────────────────────────────────────────


def _matches(statement: dict, principal: str, action: str) -> bool:
    actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
    if not any(fnmatch.fnmatchcase(action, pattern) for pattern in actions):
        return False
    named = statement["Principal"]
    if named != "*":
        listed = named["AWS"] if isinstance(named["AWS"], list) else [named["AWS"]]
        if principal not in listed:
            return False
    condition = statement.get("Condition")
    if condition is None:
        return True
    assert set(condition) == {"ArnNotEquals"} and set(condition["ArnNotEquals"]) == {"aws:PrincipalArn"}
    values = condition["ArnNotEquals"]["aws:PrincipalArn"]
    # a negated operator with several values: true when the key matches NONE of them
    return all(principal != value for value in (values if isinstance(values, list) else [values]))


def _decision(document: dict, principal: str, action: str) -> str:
    """``deny`` (an explicit Deny matches), ``allow`` (an Allow of this policy does) or ``silent``."""
    matching = [s["Effect"] for s in document["Statement"] if _matches(s, principal, action)]
    return "deny" if "Deny" in matching else "allow" if "Allow" in matching else "silent"


def _document() -> dict:
    return policy.policy_document(RUNTIME, [SERVICE, ENTRY, MCP, DATA_LAYER])


def test_the_document_is_four_statements_for_the_recorded_callers_in_a_stable_order() -> None:
    document = _document()
    assert [s["Sid"] for s in document["Statement"]] == [
        "AllowTheRecordedCallers",
        "DenyEveryoneElse",
        "DenyCommandsAndUserInvokeForEveryone",
        "DenyAnyOtherInvokeActionForEveryone",
    ]
    allow, others, commands, pattern = document["Statement"]
    assert allow == {
        "Sid": "AllowTheRecordedCallers",
        "Effect": "Allow",
        "Principal": {"AWS": CALLERS},
        "Action": INVOKE,
        "Resource": RUNTIME,
    }
    assert others["Condition"] == {"ArnNotEquals": {"aws:PrincipalArn": CALLERS}}
    assert others["Action"] == [INVOKE, *NOT_PLAIN] and commands["Action"] == NOT_PLAIN
    assert pattern["Action"] == "bedrock-agentcore:InvokeAgentRuntime?*"
    assert all(s["Resource"] == RUNTIME for s in document["Statement"])
    # the same callers in another order, or twice, are the same document
    assert policy.policy_document(RUNTIME, [*CALLERS, ENTRY][::-1]) == document


@pytest.mark.parametrize("caller", CALLERS)
def test_a_recorded_caller_keeps_the_plain_invocation_and_nothing_else(caller: str) -> None:
    document = _document()
    assert _decision(document, caller, INVOKE) == "allow"
    for action in [*NOT_PLAIN, "bedrock-agentcore:InvokeAgentRuntimeSomethingNew"]:
        assert _decision(document, caller, action) == "deny"


@pytest.mark.parametrize(
    "principal",
    [
        ADMIN_ROLE,
        WORKER,
        OTHER,
        f"arn:aws-cn:iam::{ACCOUNT}:root",
        ENTRY + "x",
        ROLE + "path/" + ENTRY.rsplit("/", 1)[1],
    ],
)
def test_everybody_else_is_denied_every_invocation_whatever_their_identity_policy(principal: str) -> None:
    document = _document()
    for action in [INVOKE, *NOT_PLAIN, "bedrock-agentcore:InvokeAgentRuntimeSomethingNew"]:
        assert _decision(document, principal, action) == "deny"


@pytest.mark.parametrize(
    "action",
    [
        "bedrock-agentcore:UpdateAgentRuntime",
        "bedrock-agentcore:DeleteAgentRuntime",
        "bedrock-agentcore:PutResourcePolicy",
        "bedrock-agentcore:GetAgentRuntime",
        "bedrock-agentcore:DeleteResourcePolicy",
    ],
)
def test_only_invocations_are_denied_so_whoever_deploys_keeps_the_runtime(action: str) -> None:
    for principal in (ADMIN_ROLE, ENTRY):
        assert _decision(_document(), principal, action) == "silent"


def test_without_the_pattern_the_named_actions_are_still_denied() -> None:
    document = policy.policy_document(RUNTIME, CALLERS, pattern_deny=False)
    assert len(document["Statement"]) == 3
    assert all(_decision(document, ENTRY, action) == "deny" for action in NOT_PLAIN)
    assert _decision(document, WORKER, INVOKE) == "deny"


def test_a_document_without_a_caller_is_never_made() -> None:
    with pytest.raises(policy.PolicyError, match="no caller role"):
        policy.policy_document(RUNTIME, [])


# ── which runtime, which callers ───────────────────────────────────────────────


def test_the_runtime_and_the_callers_come_from_the_stacks_parameters() -> None:
    world = _World()
    target = policy.resolve_target(world.ssm, resource_prefix="coa3", env="v3")
    assert target.runtime_arn == RUNTIME and target.resources == (RUNTIME, ENDPOINT)
    assert target.caller_arns == CALLERS
    assert dict(target.callers) == {ENTRY: "entry", DATA_LAYER: "data-layer", MCP: "mcp", SERVICE: "mcp-service"}
    assert world.ssm.read == [
        "/coa3/serve/runtime-arn",
        "/coa3/v3/serve/callers/entry",
        "/coa3/v3/serve/callers/data-layer",
        "/coa3/v3/serve/callers/mcp",
        "/coa3/v3/serve/callers/mcp-service",
    ]


@pytest.mark.parametrize("group", ["entry", "data-layer", "mcp"])
def test_a_deployment_that_has_not_recorded_every_group_gets_no_policy(
    group: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A policy that leaves a caller out refuses that caller's every query: an environment of
    an earlier release (no parameters yet), or a half-deployed one, is left as it is."""
    world = _World()
    del world.ssm.parameters[f"/coa3/v3/serve/callers/{group}"]
    for command in ("put", "verify", "show", "remove"):
        assert world.run(command) == 1
    error = capsys.readouterr().err
    assert f"/coa3/v3/serve/callers/{group}" in error and "1.0.11" in error
    assert world.control.calls == [] and world.own_runtime.requests == []


def test_a_deployment_without_a_service_identity_records_no_service_runtime_and_gets_its_policy() -> None:
    """The fourth group is written by the stack that writes `mcp`, and only where a service
    identity is configured: missing, it means there is no service runtime to admit."""
    world = _World()
    del world.ssm.parameters["/coa3/v3/serve/callers/mcp-service"]
    assert world.run("put") == 0
    assert policy.resolve_target(world.ssm, resource_prefix="coa3", env="v3").caller_arns == sorted(
        [ENTRY, DATA_LAYER, MCP]
    )
    (document, _endpoint) = world.documents()
    assert _decision(document, SERVICE, INVOKE) == "deny" and _decision(document, MCP, INVOKE) == "allow"


def test_a_service_group_that_cannot_be_read_is_not_taken_for_none(capsys: pytest.CaptureFixture[str]) -> None:
    """Only "there is no such parameter" means no service runtime. A read that was refused or
    failed says nothing, and a policy written without a caller that exists refuses its queries."""
    world = _World()
    read = world.ssm.get_parameter

    def refused(Name: str) -> dict:  # noqa: N803
        if Name.endswith("/mcp-service"):
            raise _Error("AccessDeniedException")
        return read(Name)

    world.ssm.get_parameter = refused  # type: ignore[method-assign]
    for command in ("put", "verify", "show", "remove"):
        assert world.run(command) == 1
    assert "/coa3/v3/serve/callers/mcp-service" in capsys.readouterr().err and world.control.calls == []


@pytest.mark.parametrize(
    ("runtime", "why"),
    [
        (RUNTIME.replace("coa3_v3_context_manager", "coa3_other_context_manager"), "another environment's"),
        (RUNTIME.replace("coa3_v3_context_manager", "coa3_v3_mcp_svc_launchpad"), "a service runtime"),
        (RUNTIME.replace("coa3_v3_context_manager", "coa3_v3_mcp_server"), "the MCP runtime"),
        (RUNTIME.replace("coa3_v3_context_manager", "coa3_v3_context_manager_2"), "a longer name"),
        (RUNTIME + "/runtime-endpoint/DEFAULT", "an endpoint"),
        ("", "nothing"),
        ("*", "a pattern"),
    ],
)
def test_only_this_deployments_serve_runtime_is_touched(
    runtime: str, why: str, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _World()
    world.ssm.parameters["/coa3/serve/runtime-arn"] = runtime
    for command in ("put", "verify", "show", "remove"):
        assert world.run(command) == 1, why
    assert "does not name the serve runtime coa3_v3_context_manager" in capsys.readouterr().err
    assert world.control.calls == []


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("", "empty"),
        (f"{MCP},", "empty entry"),
        (f"{MCP},,{SERVICE}", "empty entry"),
        ("*", "not one IAM role ARN"),
        (ROLE + "*", "not one IAM role ARN"),
        (f"arn:aws-cn:iam::{ACCOUNT}:root", "not one IAM role ARN"),
        (f"arn:aws-cn:iam::{ACCOUNT}:user/someone", "not one IAM role ARN"),
        (f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/x/y", "not one IAM role ARN"),
        (f"{MCP} {SERVICE}", "not one IAM role ARN"),
        (MCP.replace(ACCOUNT, "999999999999"), "another account or partition"),
        (MCP.replace("aws-cn", "aws"), "another account or partition"),
    ],
)
def test_a_callers_parameter_that_is_not_role_arns_of_this_account_stops_everything(
    value: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _World()
    world.ssm.parameters["/coa3/v3/serve/callers/mcp-service"] = value
    assert world.run("put") == 1
    assert message in capsys.readouterr().err and world.control.calls == []


def test_more_callers_than_a_deployment_has_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    world.ssm.parameters["/coa3/v3/serve/callers/mcp"] = ",".join(f"{ROLE}r{i}" for i in range(19))
    assert world.run("put") == 1 and "more than 20" in capsys.readouterr().err


def test_a_role_recorded_by_two_groups_is_one_caller() -> None:
    world = _World()
    world.ssm.parameters["/coa3/v3/serve/callers/data-layer"] = ENTRY
    target = policy.resolve_target(world.ssm, resource_prefix="coa3", env="v3")
    assert target.caller_arns == sorted([ENTRY, MCP, SERVICE])


def test_the_parameters_are_read_under_the_named_deployment_only() -> None:
    """There is no option to name another prefix, environment, runtime or caller."""
    for option in ("--ssm-prefix", "--runtime-arn", "--caller-role-arn", "--name"):
        with pytest.raises(SystemExit):
            policy.main(["show", "--region", REGION, *TARGET, option, "x"], session_factory=_no_session)
    world = _World()
    world.ssm.parameters = {name.replace("/coa3/", "/coa/"): value for name, value in world.ssm.parameters.items()}
    assert world.run("show") == 1


# ── put, verify, show, remove ──────────────────────────────────────────────────


def test_put_writes_the_document_on_the_runtime_and_on_its_endpoint(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    assert world.run("put") == 0
    assert world.control.calls == [("put", RUNTIME), ("put", ENDPOINT)]
    assert json.loads(world.control.policies[RUNTIME]) == policy.policy_document(RUNTIME, CALLERS)
    assert json.loads(world.control.policies[ENDPOINT]) == policy.policy_document(ENDPOINT, CALLERS)
    said = capsys.readouterr().out
    for arn, group in ((ENTRY, "entry"), (DATA_LAYER, "data-layer"), (MCP, "mcp"), (SERVICE, "mcp-service")):
        assert f"recorded caller ({group}): {arn}" in said
    assert "smoke tests" in said
    # no probe, and no client beyond the parameters and the control plane
    assert world.own_runtime.requests == [] and set(world.clients) == {"ssm", "bedrock-agentcore-control"}


def test_verify_compares_both_documents_then_proves_the_deny_three_times(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    world.run("put")
    assert world.run("verify") == 0
    assert len(world.own_runtime.requests) == 3
    assert {request["agentRuntimeArn"] for request in world.own_runtime.requests} == {RUNTIME}
    said = capsys.readouterr().out
    assert f"verified: {RUNTIME} refuses whoever is not a recorded caller" in said and "smoke tests" in said
    assert set(world.clients) == {"ssm", "bedrock-agentcore-control", "sts", "bedrock-agentcore"}


def test_verify_without_a_policy_sends_no_probe(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    assert world.run("verify") == 1
    assert "run `put` first" in capsys.readouterr().err and world.own_runtime.requests == []


@pytest.mark.parametrize("resource", [RUNTIME, ENDPOINT])
def test_a_policy_somebody_changed_is_found_on_either_resource(
    resource: str, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _World()
    world.run("put")
    changed = json.loads(world.control.policies[resource])
    changed["Statement"][1]["Condition"]["ArnNotEquals"]["aws:PrincipalArn"].append(WORKER)
    world.control.policies[resource] = json.dumps(changed)
    for extra in ((), ("--check-only",)):
        assert world.run("verify", *extra) == 1
    assert "not the expected document" in capsys.readouterr().err and world.own_runtime.requests == []


def test_a_caller_a_later_deployment_recorded_is_found_until_put_is_run_again(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The document on the runtime is compared with the callers recorded NOW."""
    world = _World()
    world.run("put")
    second = ROLE + "coa3-v3-mcp-ServiceSecondRuntimeExecutionRole-3M4N5O"
    world.ssm.parameters["/coa3/v3/serve/callers/mcp-service"] += f",{second}"
    assert world.run("verify", "--check-only") == 1
    assert "not the expected document for the 5 recorded callers" in capsys.readouterr().err
    assert world.run("put") == 0 and world.run("verify") == 0
    assert _decision(world.documents()[0], second, INVOKE) == "allow"


def test_the_fake_service_returns_the_principals_in_an_order_of_its_own() -> None:
    """Otherwise the tests below would compare what was put with itself, as before 1.0.11 shipped."""
    world = _World()
    world.run("put")
    returned = {
        resource: json.loads(world.control.get_resource_policy(resourceArn=resource)["policy"])
        for resource in (RUNTIME, ENDPOINT)
    }
    allowed = {resource: document["Statement"][0]["Principal"]["AWS"] for resource, document in returned.items()}
    assert allowed[RUNTIME] != CALLERS and allowed[ENDPOINT] != CALLERS and allowed[RUNTIME] != allowed[ENDPOINT]
    assert sorted(allowed[RUNTIME]) == sorted(allowed[ENDPOINT]) == CALLERS


def test_verify_accepts_the_policy_the_service_returns_reordered(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    world.run("put")
    assert world.run("verify", "--check-only") == 0
    assert capsys.readouterr().out.count(": as expected") == 2


def _changed(change: Any) -> dict:
    document = json.loads(json.dumps(_document()))
    change(document, {s["Sid"]: s for s in document["Statement"]})
    return document


_SAME = {
    "principals in another order": lambda d, s: s["AllowTheRecordedCallers"]["Principal"]["AWS"].reverse(),
    "actions in another order": lambda d, s: s["DenyEveryoneElse"]["Action"].reverse(),
    "condition values in another order": lambda d, s: s["DenyEveryoneElse"]["Condition"]["ArnNotEquals"][
        "aws:PrincipalArn"
    ].reverse(),
    "a single value as a list of one": lambda d, s: s["AllowTheRecordedCallers"].update(
        Action=[INVOKE], Resource=[RUNTIME]
    ),
    "a list of one as a single value": lambda d, s: s["DenyAnyOtherInvokeActionForEveryone"].update(
        Action="bedrock-agentcore:InvokeAgentRuntime?*"
    ),
    "a principal twice": lambda d, s: s["AllowTheRecordedCallers"]["Principal"]["AWS"].append(ENTRY),
    "statements in another order": lambda d, s: d["Statement"].reverse(),
}


@pytest.mark.parametrize("change", list(_SAME.values()), ids=list(_SAME))
def test_what_iam_reads_as_the_same_is_the_same(change: Any) -> None:
    assert policy.document_differences(_changed(change), _document()) == []


def _allowed(document: dict) -> list:
    return document["Statement"][0]["Principal"]["AWS"]


_DIFFERENT = {
    "one more caller": (
        lambda d, s: s["AllowTheRecordedCallers"]["Principal"]["AWS"].append(WORKER),
        f"AllowTheRecordedCallers.Principal.AWS: extra {WORKER}",
    ),
    "one caller fewer": (
        lambda d, s: s["AllowTheRecordedCallers"]["Principal"]["AWS"].remove(MCP),
        f"AllowTheRecordedCallers.Principal.AWS: missing {MCP}",
    ),
    "a caller replaced": (
        lambda d, s: s["AllowTheRecordedCallers"]["Principal"].update(AWS=[OTHER if a == MCP else a for a in CALLERS]),
        f"AllowTheRecordedCallers.Principal.AWS: extra {OTHER}",
    ),
    "everybody allowed": (
        lambda d, s: s["AllowTheRecordedCallers"].update(Principal="*"),
        'AllowTheRecordedCallers.Principal: "*" instead of',
    ),
    "the Deny for everyone else removed": (
        lambda d, s: d["Statement"].remove(s["DenyEveryoneElse"]),
        "statement DenyEveryoneElse: missing",
    ),
    "one more exception from the Deny": (
        lambda d, s: s["DenyEveryoneElse"]["Condition"]["ArnNotEquals"]["aws:PrincipalArn"].append(WORKER),
        f"DenyEveryoneElse.Condition.ArnNotEquals.aws:PrincipalArn: extra {WORKER}",
    ),
    "the condition's operator changed": (
        lambda d, s: s["DenyEveryoneElse"].update(Condition={"ArnNotLike": {"aws:PrincipalArn": CALLERS}}),
        "DenyEveryoneElse.Condition.ArnNotEquals: missing",
    ),
    "the condition's key changed": (
        lambda d, s: s["DenyEveryoneElse"].update(Condition={"ArnNotEquals": {"aws:SourceArn": CALLERS}}),
        "DenyEveryoneElse.Condition.ArnNotEquals.aws:PrincipalArn: missing",
    ),
    "the condition removed": (
        lambda d, s: s["DenyEveryoneElse"].pop("Condition"),
        "DenyEveryoneElse.Condition: missing",
    ),
    "a Deny turned into an Allow": (
        lambda d, s: s["DenyCommandsAndUserInvokeForEveryone"].update(Effect="Allow"),
        'DenyCommandsAndUserInvokeForEveryone.Effect: "Allow" instead of "Deny"',
    ),
    "one action fewer denied": (
        lambda d, s: s["DenyCommandsAndUserInvokeForEveryone"]["Action"].pop(),
        "DenyCommandsAndUserInvokeForEveryone.Action: missing",
    ),
    "the pattern Deny removed": (
        lambda d, s: d["Statement"].pop(),
        "statement DenyAnyOtherInvokeActionForEveryone: missing",
    ),
    "another resource": (
        lambda d, s: s["AllowTheRecordedCallers"].update(Resource=ENDPOINT),
        f"AllowTheRecordedCallers.Resource: extra {ENDPOINT}",
    ),
    "one more statement": (
        lambda d, s: d["Statement"].append({**s["AllowTheRecordedCallers"], "Sid": "AlsoAllow"}),
        "statement AlsoAllow: extra",
    ),
    "a statement without a Sid": (
        lambda d, s: d["Statement"].append({k: v for k, v in s["AllowTheRecordedCallers"].items() if k != "Sid"}),
        "statement 5: no Sid",
    ),
    "a Sid twice": (
        lambda d, s: d["Statement"].append({**s["AllowTheRecordedCallers"], "Principal": "*"}),
        "statement 5: a second AllowTheRecordedCallers",
    ),
    # a member that was added (the cases above change, remove or replace one)
    "another kind of principal beside the roles": (
        lambda d, s: s["AllowTheRecordedCallers"]["Principal"].update(Service=["lambda.amazonaws.com"]),
        "AllowTheRecordedCallers.Principal.Service: extra",
    ),
    "NotPrincipal instead of Principal": (
        lambda d, s: s["AllowTheRecordedCallers"].update(NotPrincipal=s["AllowTheRecordedCallers"].pop("Principal")),
        "AllowTheRecordedCallers.NotPrincipal: extra",
    ),
    "NotAction instead of Action on the Deny": (
        lambda d, s: s["DenyEveryoneElse"].update(NotAction=s["DenyEveryoneElse"].pop("Action")),
        "DenyEveryoneElse.NotAction: extra",
    ),
    "a second condition that narrows the Deny for everyone else": (
        lambda d, s: s["DenyEveryoneElse"]["Condition"].update(StringEquals={"aws:PrincipalTag/team": "x"}),
        "DenyEveryoneElse.Condition.StringEquals: extra",
    ),
    "a second key under the Deny's operator": (
        lambda d, s: s["DenyEveryoneElse"]["Condition"]["ArnNotEquals"].update({"aws:SourceArn": ["x"]}),
        "DenyEveryoneElse.Condition.ArnNotEquals.aws:SourceArn: extra",
    ),
    "a condition on a Deny that had none": (
        lambda d, s: s["DenyCommandsAndUserInvokeForEveryone"].update(
            Condition={"Bool": {"aws:SecureTransport": "false"}}
        ),
        "DenyCommandsAndUserInvokeForEveryone.Condition: extra",
    ),
    "another version": (lambda d, s: d.update(Version="2008-10-17"), 'Version: "2008-10-17" instead of "2012-10-17"'),
}


@pytest.mark.parametrize(("change", "said"), list(_DIFFERENT.values()), ids=list(_DIFFERENT))
def test_every_real_difference_is_found_and_named(change: Any, said: str) -> None:
    differences = policy.document_differences(_changed(change), _document())
    assert any(said in line for line in differences), differences


@pytest.mark.parametrize("found", [None, [], "x", 5])
def test_what_is_not_a_document_is_a_difference(found: Any) -> None:
    assert policy.document_differences(found, _document()) == ["not a policy document"]


def test_a_difference_stops_verify_and_says_who(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    world.run("put")
    changed = json.loads(world.control.policies[ENDPOINT])
    _allowed(changed).append(WORKER)
    _allowed(changed).remove(MCP)
    world.control.policies[ENDPOINT] = json.dumps(changed)
    assert world.run("verify") == 1
    error = capsys.readouterr().err
    assert f"the policy on {ENDPOINT} is not the expected document for the 4 recorded callers" in error
    assert f"AllowTheRecordedCallers.Principal.AWS: extra {WORKER}" in error
    assert f"AllowTheRecordedCallers.Principal.AWS: missing {MCP}" in error
    assert world.own_runtime.requests == []
    assert world.run("show") == 0
    assert f"DIFFERENT from the expected document (AllowTheRecordedCallers.Principal.AWS: extra {WORKER}" in (
        capsys.readouterr().out
    )


def test_check_only_compares_and_sends_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    world.run("put")
    assert world.run("verify", "--check-only") == 0
    assert "no probe was sent" in capsys.readouterr().out
    assert world.own_runtime.requests == [] and "sts" not in world.clients


@pytest.mark.parametrize(
    ("outcomes", "last"),
    [
        (("served",), "served"),
        (("implicit",), "refused, but not by the resource policy"),
        (("ThrottlingException",), "ThrottlingException"),
        (("denied", "denied", "served"), "served"),
    ],
)
def test_the_deny_is_not_proved_by_anything_but_three_explicit_denies_in_a_row(
    outcomes: tuple[str, ...], last: str, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _World()
    world.run("put")
    world.own_runtime = _Runtime(*outcomes)
    assert world.run("verify", timeout="60") == 1
    error = capsys.readouterr().err
    assert "The Deny is NOT proved" in error and last in error


def test_a_deny_that_takes_a_while_to_apply_is_waited_for() -> None:
    world = _World()
    world.run("put")
    world.own_runtime = _Runtime("served", "served", "denied", "served", "denied", "denied", "denied")
    assert world.run("verify") == 0
    assert len(world.own_runtime.requests) == 7


@pytest.mark.parametrize("caller", [ENTRY, f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/{MCP.rsplit('/', 1)[1]}/session"])
def test_a_recorded_caller_cannot_prove_the_deny(caller: str, capsys: pytest.CaptureFixture[str]) -> None:
    world = _World(caller=caller)
    world.run("put")
    assert world.run("verify") == 1
    assert "--deny-test-role-arn" in capsys.readouterr().err and world.own_runtime.requests == []
    # with another role to prove it as, it is proved as that role only
    assert world.run("verify", "--deny-test-role-arn", OTHER) == 0
    assert world.sts.assumed == [OTHER]
    assert len(world.assumed_runtime.requests) == 3 and world.own_runtime.requests == []
    # ... which must not be a recorded caller either
    assert world.run("verify", "--deny-test-role-arn", DATA_LAYER) == 1


def test_show_prints_the_callers_and_the_state_of_both_policies(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    assert world.run("show") == 0
    said = capsys.readouterr().out
    assert said.count("none (every role with the IAM permission can invoke the runtime)") == 2
    assert f"recorded caller (entry): {ENTRY}" in said
    world.run("put")
    capsys.readouterr()
    assert world.run("show") == 0 and capsys.readouterr().out.count("as expected") == 2
    world.control.policies[ENDPOINT] = json.dumps({"Version": "2012-10-17", "Statement": []})
    assert world.run("show") == 0
    assert capsys.readouterr().out.count("DIFFERENT from the expected document") == 1
    assert world.own_runtime.requests == []


def test_remove_deletes_both_policies_and_says_what_that_means(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    world.run("put")
    assert world.run("remove") == 0
    assert world.control.policies == {}
    assert world.control.calls[-2:] == [("delete", ENDPOINT), ("delete", RUNTIME)]
    assert "every role with the IAM permission can invoke it" in capsys.readouterr().out
    assert world.run("remove") == 0  # nothing there: said, not an error
    assert capsys.readouterr().out.count("no policy on") == 2


def test_a_delete_that_fails_is_not_taken_for_done(capsys: pytest.CaptureFixture[str]) -> None:
    world = _World()
    world.run("put")

    def refuse(resourceArn: str) -> None:  # noqa: N803
        raise _Error("AccessDeniedException")

    world.control.delete_resource_policy = refuse  # type: ignore[method-assign]
    assert world.run("remove") == 1
    assert "cannot delete the policy" in capsys.readouterr().err and len(world.control.policies) == 2


def test_the_pattern_can_be_left_out_and_then_everywhere() -> None:
    world = _World()
    assert world.run("put", "--without-pattern-deny") == 0
    assert all(len(document["Statement"]) == 3 for document in world.documents())
    assert world.run("verify", "--check-only") == 1
    assert world.run("verify", "--without-pattern-deny") == 0


# ── which deployment ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("named", "reason"),
    [
        (("--env", "v3"), "no resource prefix was given and there is no default"),
        (("--resource-prefix", "coa3"), "no environment name was given and there is no default"),
        (("--resource-prefix", "", "--env", "v3"), "no resource prefix was given and there is no default"),
    ],
)
def test_a_command_that_does_not_name_its_deployment_is_refused(
    named: tuple[str, ...], reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for command in ("put", "verify", "show", "remove"):
        assert policy.main([command, "--region", REGION, *named], session_factory=_no_session) == 2
        assert reason in capsys.readouterr().err


@pytest.mark.parametrize("command", ["put", "verify", "show", "remove"])
def test_every_command_refuses_the_frozen_live_environment(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    status = policy.main(
        [command, "--region", REGION, "--resource-prefix", "coa", "--env", "v3"], session_factory=_no_session
    )
    assert status == 2
    error = capsys.readouterr().err
    assert "refusing to run" in error and "frozen live environment" in error


def test_the_script_has_no_way_to_a_service_runtime_or_its_control_item() -> None:
    """It shares the statements and the probe with ``cn_service_runtime_policy.py`` and nothing
    that writes: no DynamoDB client, no verification record, no ``put`` of that script."""
    source = (Path(__file__).resolve().parents[2] / "scripts" / "cn_serve_runtime_policy.py").read_text()
    assert "dynamodb" not in source and "update_item" not in source
    for name in ("service.put", "service.remove", "service.verify", "service.resolve_target", "service.token_form"):
        assert name not in source
