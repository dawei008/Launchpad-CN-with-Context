# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``scripts/cn_service_runtime_policy.py``: the resource policy of an MCP service runtime.

Every AWS client is a fake; nothing here reaches AWS.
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
    "cn_service_runtime_policy", Path(__file__).resolve().parents[2] / "scripts" / "cn_service_runtime_policy.py"
)
assert _spec is not None and _spec.loader is not None
policy = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = policy  # dataclasses look the module up by name
_spec.loader.exec_module(policy)

REGION = "cn-northwest-1"
ACCOUNT = "123456789012"
RUNTIME = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa3_v3_mcp_svc_launchpad-AbCd123456"
ENDPOINT = f"{RUNTIME}/runtime-endpoint/DEFAULT"
CALLER = f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-cn-northwest-1"
PRINCIPAL = "6f1c2a4e-0000-4000-8000-00000000abcd"
ADMIN = f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/deploy-admin/i-0123456789"
OTHER = f"arn:aws-cn:iam::{ACCOUNT}:role/coa-policy-deny-test"
# The deployment every command names: neither has a default (see the tests at the end).
TARGET = ("--resource-prefix", "coa3", "--env", "v3")
TABLE = "coa3-v3-mcp-service-calls"
KEY = (TABLE, f"SERVICE#{PRINCIPAL}", "CONTROL")


# The refusal as recorded in cn-northwest-1 (account id replaced), for a role with
# bedrock-agentcore:* and for the administrator user alike.
EXPLICIT_DENY = (
    f"User: arn:aws-cn:iam::{ACCOUNT}:user/operator is not authorized to perform: "
    f"bedrock-agentcore:InvokeAgentRuntime on resource: {RUNTIME} with an explicit deny in a resource-based policy"
)
# What a principal without its own permission gets: same code, no resource policy involved.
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
            "/coa3/mcp/service/launchpad/runtime-arn": RUNTIME,
            "/coa3/mcp/service/launchpad/caller-role-arn": CALLER,
            "/coa3/mcp/service/launchpad/principal": PRINCIPAL,
        }

    def get_parameter(self, Name: str) -> dict:  # noqa: N803
        if Name not in self.parameters:
            raise _Error("ParameterNotFound")
        return {"Parameter": {"Value": self.parameters[Name]}}


class _Control:
    def __init__(self) -> None:
        self.policies: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []

    def put_resource_policy(self, resourceArn: str, policy: str) -> None:  # noqa: N803
        self.calls.append(("put", resourceArn))
        self.policies[resourceArn] = policy

    def get_resource_policy(self, resourceArn: str) -> dict:  # noqa: N803
        # As measured in cn-northwest-1: no error and no `policy` when there is none.
        if resourceArn not in self.policies:
            return {}
        return {"policy": self.policies[resourceArn]}

    def delete_resource_policy(self, resourceArn: str) -> None:  # noqa: N803
        self.calls.append(("delete", resourceArn))
        if resourceArn not in self.policies:
            raise _Error("ResourceNotFoundException")
        del self.policies[resourceArn]


class _Table:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str, str], dict] = {}
        self.updates: list[dict] = []

    def update_item(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)
        key = (kwargs["TableName"], kwargs["Key"]["pk"]["S"], kwargs["Key"]["sk"]["S"])
        item = self.items.setdefault(key, {})
        names, values = kwargs["ExpressionAttributeNames"], kwargs.get("ExpressionAttributeValues", {})
        expression = kwargs["UpdateExpression"]
        if expression.startswith("REMOVE"):
            removed, _, assigned = expression[len("REMOVE ") :].partition(" SET ")
            for name in removed.split(", "):
                item.pop(names[name], None)
        else:
            assigned = expression[len("SET ") :]
        for part in assigned.split(", ") if assigned else ():
            name, value = part.split(" = ")
            item[names[name]] = values[value]

    def get_item(self, TableName: str, Key: dict, ConsistentRead: bool) -> dict:  # noqa: N803
        assert ConsistentRead is True
        item = self.items.get((TableName, Key["pk"]["S"], Key["sk"]["S"]))
        return {"Item": item} if item is not None else {}


class _Runtime:
    """The data plane as one principal sees it: a list of outcomes, the last one repeating."""

    def __init__(self, *outcomes: str) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[dict] = []

    def invoke_agent_runtime(self, **kwargs: Any) -> dict:
        self.requests.append(kwargs)
        # A loop that never ends is a failure of the code under test, not a hang of the suite.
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
        self.ssm, self.control, self.table, self.sts = _Ssm(), _Control(), _Table(), _Sts(caller)
        self.own_runtime = _Runtime("denied")
        self.assumed_runtime = _Runtime("denied")
        self.sessions: list[dict] = []

    def session(self, **kwargs: Any) -> Any:
        self.sessions.append(kwargs)
        world, assumed = self, "aws_access_key_id" in kwargs

        class Session:
            def client(self, name: str) -> Any:
                return {
                    "ssm": world.ssm,
                    "bedrock-agentcore-control": world.control,
                    "dynamodb": world.table,
                    "sts": world.sts,
                    "bedrock-agentcore": world.assumed_runtime if assumed else world.own_runtime,
                }[name]

        return Session()

    def run(self, command: str, *extra: str, timeout: str = "120") -> int:
        return policy.main(
            [command, "--name", "launchpad", "--region", REGION, *TARGET, "--timeout", timeout, *extra],
            session_factory=self.session,
        )


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Time passes only by sleeping, and sleeping takes no time."""
    elapsed = [0.0]
    monkeypatch.setattr(policy.time, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
    monkeypatch.setattr(policy.time, "monotonic", lambda: elapsed[0])


def _not_verified(table: Any) -> bool:
    """No verification is recorded and nothing is enabled (``put`` leaves an item without either)."""
    return all("verifiedRuntimeArn" not in item and "enabled" not in item for item in table.items.values())


def _target() -> Any:
    return policy.Target(
        name="launchpad", runtime_arn=RUNTIME, caller_role_arn=CALLER, principal=PRINCIPAL, table=TABLE
    )


INVOKE = "bedrock-agentcore:InvokeAgentRuntime"
COMMANDS = [
    "bedrock-agentcore:InvokeAgentRuntimeForUser",
    "bedrock-agentcore:InvokeAgentRuntimeCommand",
    "bedrock-agentcore:InvokeAgentRuntimeCommandShell",
    "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStream",
    "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStreamForUser",
]
PATTERN = "bedrock-agentcore:InvokeAgentRuntime?*"
# An invoke action that does not exist today: what the pattern is for.
FUTURE = "bedrock-agentcore:InvokeAgentRuntimeWithSomethingNew"


def _decision(document: dict, principal_arn: str, action: str) -> str:
    """How IAM decides one request against this resource policy alone, for a principal of the same account.

    An explicit Deny that applies wins; else an Allow that names the principal allows; else
    the policy says nothing ("none": the principal's own identity policy would decide).
    Only what these documents use is evaluated: ``Principal`` "*" or one ARN, and
    ``ArnNotEquals`` on ``aws:PrincipalArn``.
    """

    def applies(statement: dict) -> bool:
        actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        # IAM's action matching: `*` any run of characters, `?` exactly one, names case-insensitive.
        if not any(fnmatch.fnmatchcase(action.lower(), pattern.lower()) for pattern in actions):
            return False
        principal = statement["Principal"]
        if principal != "*" and principal != {"AWS": principal_arn}:
            return False
        condition = statement.get("Condition")
        if condition is None:
            return True
        assert list(condition) == ["ArnNotEquals"], condition
        ((key, value),) = condition["ArnNotEquals"].items()
        assert key == "aws:PrincipalArn"
        return principal_arn != value

    matching = [statement["Effect"] for statement in document["Statement"] if applies(statement)]
    return "deny" if "Deny" in matching else "allow" if "Allow" in matching else "none"


class TestDocument:
    def test_the_document(self) -> None:
        document = policy.policy_document(RUNTIME, CALLER)
        assert document["Statement"] == [
            {
                "Sid": "AllowTheServiceCaller",
                "Effect": "Allow",
                "Principal": {"AWS": CALLER},
                "Action": INVOKE,
                "Resource": RUNTIME,
            },
            {
                "Sid": "DenyEveryoneElse",
                "Effect": "Deny",
                "Principal": "*",
                "Action": [INVOKE, *COMMANDS],
                "Resource": RUNTIME,
                "Condition": {"ArnNotEquals": {"aws:PrincipalArn": CALLER}},
            },
            {
                "Sid": "DenyCommandsAndUserInvokeForEveryone",
                "Effect": "Deny",
                "Principal": "*",
                "Action": COMMANDS,
                "Resource": RUNTIME,
            },
            {
                "Sid": "DenyAnyOtherInvokeActionForEveryone",
                "Effect": "Deny",
                "Principal": "*",
                "Action": PATTERN,
                "Resource": RUNTIME,
            },
        ]
        text = json.dumps(document)
        assert "bedrock-agentcore:*" not in text
        assert not any(word in text for word in ("Update", "Delete", "PutResourcePolicy"))

    @pytest.mark.parametrize("resource", [RUNTIME, ENDPOINT])
    def test_no_allow_statement_names_any_action_but_a_plain_invoke(self, resource: str) -> None:
        """In one account an Allow here is a grant by itself: a command action in it is a shell for the caller."""
        allows = [s for s in policy.policy_document(resource, CALLER)["Statement"] if s["Effect"] == "Allow"]
        assert len(allows) == 1
        assert allows[0]["Action"] == INVOKE
        assert allows[0]["Principal"] == {"AWS": CALLER}
        assert "Command" not in json.dumps(allows)
        assert "ForUser" not in json.dumps(allows)
        assert "*" not in json.dumps(allows)

    @pytest.mark.parametrize("resource", [RUNTIME, ENDPOINT])
    def test_decisions_for_the_caller_role_and_for_everyone_else(self, resource: str) -> None:
        document = policy.policy_document(resource, CALLER)
        administrator = f"arn:aws-cn:iam::{ACCOUNT}:user/administrator"
        wildcard_role = f"arn:aws-cn:iam::{ACCOUNT}:role/has-bedrock-agentcore-star"
        runtime_role = f"arn:aws-cn:iam::{ACCOUNT}:role/coa3-v3-mcp-ServiceLaunchpadRuntimeExecutionRole"
        # The caller: a plain invoke, and nothing else.
        assert _decision(document, CALLER, INVOKE) == "allow"
        for action in COMMANDS:
            assert _decision(document, CALLER, action) == "deny"
        # Everyone else: every invoke action is denied, whatever their own permissions.
        for principal in (administrator, wildcard_role, runtime_role, OTHER):
            for action in (INVOKE, *COMMANDS, FUTURE):
                assert _decision(document, principal, action) == "deny"
        # An invoke action AWS adds later is closed for the caller too, before the list is updated.
        assert _decision(document, CALLER, FUTURE) == "deny"
        # The pattern does not reach the plain invoke, or actions that are not invocations.
        assert _decision(document, CALLER, INVOKE.upper().replace("BEDROCK-AGENTCORE", "bedrock-agentcore")) == "allow"
        # Managing the runtime and this policy is not this document's business.
        for action in (
            "bedrock-agentcore:UpdateAgentRuntime",
            "bedrock-agentcore:DeleteAgentRuntime",
            "bedrock-agentcore:GetAgentRuntime",
            "bedrock-agentcore:PutResourcePolicy",
            "bedrock-agentcore:DeleteResourcePolicy",
        ):
            assert _decision(document, administrator, action) == "none"
            assert _decision(document, CALLER, action) == "none"

    def test_the_action_lists_are_the_invoke_actions_of_the_service_authorization_reference(self) -> None:
        """Source: Service Authorization Reference, Amazon Bedrock AgentCore.

        The actions on resource types ``runtime`` / ``runtime-endpoint`` whose name starts with
        ``InvokeAgentRuntime`` are these six. When AWS adds one, add it here and to
        ``FORBIDDEN_ACTIONS`` (and decide whether the caller needs it): until then only the
        pattern statement stands between it and a role with a wildcard permission.
        """
        invoke_actions_in_the_reference = {
            "bedrock-agentcore:InvokeAgentRuntime",
            "bedrock-agentcore:InvokeAgentRuntimeForUser",
            "bedrock-agentcore:InvokeAgentRuntimeCommand",
            "bedrock-agentcore:InvokeAgentRuntimeCommandShell",
            "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStream",
            "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStreamForUser",
        }
        assert policy.ALLOWED_ACTION == INVOKE
        assert list(policy.FORBIDDEN_ACTIONS) == COMMANDS
        assert {policy.ALLOWED_ACTION, *policy.FORBIDDEN_ACTIONS} == invoke_actions_in_the_reference
        assert set(policy.INVOKE_ACTIONS) == invoke_actions_in_the_reference
        assert policy.ALLOWED_ACTION not in policy.FORBIDDEN_ACTIONS
        assert policy.PATTERN_DENY == PATTERN
        # Every forbidden name is also caught by the pattern; the allowed one is not.
        assert all(fnmatch.fnmatchcase(action, PATTERN) for action in policy.FORBIDDEN_ACTIONS)
        assert not fnmatch.fnmatchcase(policy.ALLOWED_ACTION, PATTERN)

    @pytest.mark.parametrize("resource", [RUNTIME, ENDPOINT])
    def test_without_the_pattern_statement_the_named_actions_are_still_denied_and_a_future_one_is_not(
        self, resource: str
    ) -> None:
        """What `--without-pattern-deny` gives up, and only that."""
        document = policy.policy_document(resource, CALLER, pattern_deny=False)
        assert [s["Sid"] for s in document["Statement"]] == [
            "AllowTheServiceCaller",
            "DenyEveryoneElse",
            "DenyCommandsAndUserInvokeForEveryone",
        ]
        administrator = f"arn:aws-cn:iam::{ACCOUNT}:user/administrator"
        assert _decision(document, CALLER, INVOKE) == "allow"
        for action in COMMANDS:
            assert _decision(document, CALLER, action) == "deny"
            assert _decision(document, administrator, action) == "deny"
        assert _decision(document, administrator, INVOKE) == "deny"
        assert _decision(document, administrator, FUTURE) == "none"
        assert _decision(policy.policy_document(resource, CALLER), administrator, FUTURE) == "deny"


class TestTarget:
    def test_put_writes_the_document_on_the_runtime_and_on_the_endpoint_and_enables_nothing(self, capsys) -> None:
        world = _World()
        assert world.run("put") == 0
        assert world.control.calls == [("put", RUNTIME), ("put", ENDPOINT)]
        assert json.loads(world.control.policies[RUNTIME]) == policy.policy_document(RUNTIME, CALLER)
        assert json.loads(world.control.policies[ENDPOINT]) == policy.policy_document(ENDPOINT, CALLER)
        assert _not_verified(world.table)
        output = capsys.readouterr().out
        assert CALLER in output
        assert "Nothing is enabled yet" in output

    @pytest.mark.parametrize(
        "runtime_arn",
        [
            f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa3_v3_mcp_server-AbCd123456",
            f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa3_v3_context_manager-AbCd123456",
            f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/launchpad_gateway_runtime-AbCd123456",
            f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa3_v3_mcp_svc_other-AbCd123456",
            f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa3_v3_mcp_svc_launchpad2-AbCd123456",
            f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/*",
            f"{RUNTIME}/runtime-endpoint/DEFAULT",
            "",
        ],
    )
    @pytest.mark.parametrize("command", ["put", "verify", "show", "remove"])
    def test_any_runtime_that_is_not_this_service_runtime_is_refused_untouched(
        self, command: str, runtime_arn: str, capsys
    ) -> None:
        world = _World()
        world.ssm.parameters["/coa3/mcp/service/launchpad/runtime-arn"] = runtime_arn
        assert world.run(command) == 1
        assert world.control.calls == []
        assert world.table.updates == []
        assert world.own_runtime.requests == []
        assert "refusing to touch it" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "role",
        [
            f"arn:aws-cn:iam::{ACCOUNT}:role/*",
            f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-*",
            f"arn:aws-cn:iam::{ACCOUNT}:root",
            f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/launchpad-gateway-role/session",
            "*",
        ],
    )
    def test_a_caller_parameter_that_is_not_one_role_is_refused(self, role: str) -> None:
        world = _World()
        world.ssm.parameters["/coa3/mcp/service/launchpad/caller-role-arn"] = role
        assert world.run("put") == 1
        assert world.control.calls == []

    def test_no_deployed_runtime_is_an_error_that_says_so(self, capsys) -> None:
        world = _World()
        del world.ssm.parameters["/coa3/mcp/service/launchpad/runtime-arn"]
        assert world.run("put") == 1
        assert "is a service runtime deployed" in capsys.readouterr().err

    @pytest.mark.parametrize("name", ["Launchpad", "launch-pad", "a", "../x", "x" * 17])
    def test_a_name_outside_the_pattern_is_refused(self, name: str) -> None:
        world = _World()
        assert policy.main(["put", "--name", name, "--region", REGION, *TARGET], session_factory=world.session) == 1
        assert world.control.calls == []

    def test_prefix_and_environment_select_the_parameters_the_runtime_name_and_the_table(self) -> None:
        world = _World()
        arn = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/acmex_prod_mcp_svc_launchpad-Zz1"
        world.ssm.parameters = {
            "/acmex/mcp/service/launchpad/runtime-arn": arn,
            "/acmex/mcp/service/launchpad/caller-role-arn": CALLER,
            "/acmex/mcp/service/launchpad/principal": PRINCIPAL,
        }
        world.control.policies = {
            arn: json.dumps(policy.policy_document(arn, CALLER)),
            f"{arn}/runtime-endpoint/DEFAULT": json.dumps(
                policy.policy_document(f"{arn}/runtime-endpoint/DEFAULT", CALLER)
            ),
        }
        assert world.run("verify", "--resource-prefix", "acmex", "--env", "prod") == 0
        ((table, _, _),) = world.table.items
        assert table == "acmex-prod-mcp-service-calls"


class TestVerify:
    def _put(self, world: _World) -> None:
        assert world.run("put") == 0

    def test_verified_when_both_documents_match_and_another_principal_is_refused_three_times(self, capsys) -> None:
        world = _World()
        self._put(world)
        assert world.run("verify") == 0
        assert len(world.own_runtime.requests) == 3
        request = world.own_runtime.requests[0]
        assert request["agentRuntimeArn"] == RUNTIME
        assert request["qualifier"] == "DEFAULT"
        assert request["contentType"] == "application/json"
        sessions = [r["runtimeSessionId"] for r in world.own_runtime.requests]
        assert all(len(session) >= 33 for session in sessions)
        assert len(set(sessions)) == 3
        assert json.loads(request["payload"])["method"] == "tools/list"
        item = world.table.items[KEY]
        assert item["verifiedRuntimeArn"] == {"S": RUNTIME}
        assert item["verifiedCallerRoleArn"] == {"S": CALLER}
        assert int(item["verifiedAt"]["N"]) > 0
        # Verifying is not enabling.
        assert "enabled" not in item
        assert "enable-service-identity" in capsys.readouterr().out

    def test_verification_keeps_what_else_the_control_item_holds(self) -> None:
        world = _World()
        self._put(world)
        world.table.items[KEY] = {"enabled": {"BOOL": False}, "callsPerDay": {"N": "7200"}}
        assert world.run("verify") == 0
        assert world.table.items[KEY]["enabled"] == {"BOOL": False}
        assert world.table.items[KEY]["callsPerDay"] == {"N": "7200"}

    @pytest.mark.parametrize("missing", [RUNTIME, ENDPOINT])
    def test_a_missing_policy_on_either_resource_fails(self, missing: str, capsys) -> None:
        world = _World()
        self._put(world)
        del world.control.policies[missing]
        assert world.run("verify") == 1
        assert _not_verified(world.table)
        assert world.own_runtime.requests == []
        assert "run `put` first" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "tamper",
        [
            lambda d: d["Statement"].pop(1),
            lambda d: d["Statement"][0]["Principal"].update(AWS=OTHER),
            lambda d: d["Statement"][0].update(Principal="*"),
            lambda d: d["Statement"][1]["Condition"]["ArnNotEquals"].update({"aws:PrincipalArn": [CALLER, OTHER]}),
            lambda d: d["Statement"][1].update(Action=["bedrock-agentcore:InvokeAgentRuntime"]),
            lambda d: d["Statement"].append({"Effect": "Allow", "Principal": "*", "Action": "*", "Resource": "*"}),
            # An Allow that carries the command actions.
            lambda d: d["Statement"][0].update(Action=[INVOKE, *COMMANDS]),
            lambda d: d["Statement"][0].update(Action=[INVOKE, "bedrock-agentcore:InvokeAgentRuntimeCommandShell"]),
            lambda d: d["Statement"].pop(2),
            lambda d: d["Statement"][2].update(Condition={"ArnNotEquals": {"aws:PrincipalArn": CALLER}}),
            lambda d: d["Statement"][2].update(Action=COMMANDS[:2]),
            # A document without the WebSocket actions and without the pattern statement.
            lambda d: (d["Statement"].pop(3), d["Statement"][2].update(Action=COMMANDS[:3])),
            lambda d: d["Statement"].pop(3),
            lambda d: d["Statement"][3].update(Action="bedrock-agentcore:InvokeAgentRuntime*"),
            lambda d: d["Statement"][1].update(Action=[INVOKE, *COMMANDS[:3]]),
        ],
    )
    @pytest.mark.parametrize("resource", [RUNTIME, ENDPOINT])
    def test_a_policy_that_differs_from_the_expected_document_fails(self, resource: str, tamper: Any) -> None:
        world = _World()
        self._put(world)
        document = json.loads(world.control.policies[resource])
        tamper(document)
        world.control.policies[resource] = json.dumps(document)
        assert world.run("verify") == 1
        assert _not_verified(world.table)

    @pytest.mark.parametrize(
        "outcome",
        [
            "served",
            "implicit",
            "AccessDenied",
            "ThrottlingException",
            "ValidationException",
            "ResourceNotFoundException",
        ],
    )
    def test_anything_but_an_access_denial_is_not_a_proof(self, outcome: str, capsys) -> None:
        world = _World()
        self._put(world)
        world.own_runtime = _Runtime(outcome)
        assert world.run("verify") == 1
        assert _not_verified(world.table)
        assert "NOT verified" in capsys.readouterr().err

    def test_a_refusal_for_lack_of_permission_is_not_a_proof_and_says_what_to_do(self, capsys) -> None:
        """An implicit deny carries the same error code; only the message tells them apart."""
        world = _World()
        self._put(world)
        world.own_runtime = _Runtime("implicit")
        assert world.run("verify") == 1
        assert _not_verified(world.table)
        output = capsys.readouterr()
        assert "refused, but not by the resource policy" in output.out
        assert "use a principal that is allowed by identity policy" in output.out
        assert "NOT verified" in output.err

    def test_the_recorded_refusal_text_counts_and_nothing_weaker_does(self) -> None:
        def denied(message: str, code: str = "AccessDeniedException") -> bool:
            class Runtime:
                def invoke_agent_runtime(self, **_: Any) -> None:
                    raise _Error(code, message)

            return policy._is_denied(Runtime(), RUNTIME)[0]

        assert EXPLICIT_DENY.endswith("with an explicit deny in a resource-based policy")
        assert denied(EXPLICIT_DENY) is True
        assert denied(IMPLICIT_DENY) is False
        assert denied("") is False
        assert denied(EXPLICIT_DENY.replace("resource-based", "identity-based")) is False
        assert denied(EXPLICIT_DENY.replace("an explicit deny", "no allow")) is False
        assert denied(EXPLICIT_DENY, code="AccessDenied") is False
        assert denied(EXPLICIT_DENY, code="ValidationException") is False

    def test_put_withdraws_an_earlier_verification_and_keeps_the_rest(self) -> None:
        """A policy written again - for a new caller role, say - has not been verified."""
        world = _World()
        self._put(world)
        assert world.run("verify") == 0
        world.table.items[KEY]["enabled"] = {"BOOL": True}
        world.table.items[KEY]["callsPerDay"] = {"N": "50000"}
        order: list[str] = []
        real_update, real_put = world.table.update_item, world.control.put_resource_policy
        world.table.update_item = lambda **kw: (order.append("control"), real_update(**kw))[1]
        world.control.put_resource_policy = lambda **kw: (order.append("put"), real_put(**kw))[1]
        assert world.run("put") == 0
        assert order == ["control", "put", "put"]
        assert world.table.items[KEY] == {"enabled": {"BOOL": True}, "callsPerDay": {"N": "50000"}}

    def test_check_only_compares_the_documents_and_does_nothing_else(self, capsys) -> None:
        world = _World()
        self._put(world)
        before = (dict(world.control.policies), repr(world.table.items), len(world.table.updates))
        assert world.run("verify", "--check-only") == 0
        assert "no probe was sent and nothing was recorded" in capsys.readouterr().out
        assert world.own_runtime.requests == []
        assert (dict(world.control.policies), repr(world.table.items), len(world.table.updates)) == before
        # A policy removed or changed by hand after go-live: exit status 1.
        document = json.loads(world.control.policies[RUNTIME])
        document["Statement"].pop(1)
        world.control.policies[RUNTIME] = json.dumps(document)
        assert world.run("verify", "--check-only") == 1
        del world.control.policies[ENDPOINT]
        world.control.policies[RUNTIME] = json.dumps(policy.policy_document(RUNTIME, CALLER))
        assert world.run("verify", "--check-only") == 1
        assert world.own_runtime.requests == []
        assert len(world.table.updates) == before[2]

    def test_the_deny_may_take_a_while_to_apply_but_must_then_hold_three_times_in_a_row(self) -> None:
        target, control, table = _target(), _Control(), _Table()
        policy.put(target, control, table, lambda _: None)
        clock = [0.0]
        waits: list[float] = []

        def sleep(seconds: float) -> None:
            waits.append(seconds)
            clock[0] += seconds

        runtime = _Runtime("served", "served", "denied", "served", "denied")
        policy.verify(target, control, table, {ADMIN: runtime}, lambda _: None, sleep=sleep, clock=lambda: clock[0])
        # served, served, denied, served (streak reset), denied x3
        assert len(runtime.requests) == 7
        assert waits == [10.0] * 6
        assert table.items[KEY]["verifiedRuntimeArn"] == {"S": RUNTIME}

    def test_still_served_at_the_deadline_fails(self) -> None:
        target, control, table = _target(), _Control(), _Table()
        policy.put(target, control, table, lambda _: None)
        clock = [0.0]
        runtime = _Runtime("denied", "denied", "served")
        with pytest.raises(policy.PolicyError, match="NOT verified"):
            policy.verify(
                target,
                control,
                table,
                {ADMIN: runtime},
                lambda _: None,
                sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                clock=lambda: clock[0],
                timeout_s=40,
            )
        assert _not_verified(table)

    def test_the_allowed_role_cannot_be_the_proof(self, capsys) -> None:
        world = _World(caller=f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/launchpad-gateway-role-cn-northwest-1/s")
        self._put(world)
        assert world.run("verify") == 1
        assert world.own_runtime.requests == []
        assert _not_verified(world.table)
        assert "--deny-test-role-arn" in capsys.readouterr().err
        with pytest.raises(policy.PolicyError, match="allowed role itself"):
            policy.verify(_target(), world.control, world.table, {CALLER: _Runtime("served")}, lambda _: None)
        with pytest.raises(policy.PolicyError, match="no principal"):
            policy.verify(_target(), world.control, world.table, {}, lambda _: None)

    def test_as_the_allowed_role_the_deny_is_proved_with_the_given_role_only(self) -> None:
        world = _World(caller=f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/launchpad-gateway-role-cn-northwest-1/s")
        self._put(world)
        assert world.run("verify", "--deny-test-role-arn", OTHER) == 0
        assert world.sts.assumed == [OTHER]
        assert world.own_runtime.requests == []
        assert len(world.assumed_runtime.requests) == 3
        assert world.sessions[-1]["aws_session_token"] == "y"  # noqa: S105

    def test_with_a_given_role_both_principals_must_be_refused(self) -> None:
        world = _World()
        self._put(world)
        world.assumed_runtime = _Runtime("served")
        assert world.run("verify", "--deny-test-role-arn", OTHER) == 1
        assert len(world.own_runtime.requests) == 3
        assert _not_verified(world.table)

    def test_role_arn_of(self) -> None:
        assert policy.role_arn_of(ADMIN) == f"arn:aws-cn:iam::{ACCOUNT}:role/deploy-admin"
        assert policy.role_arn_of(CALLER) == CALLER


class TestWithoutThePatternStatement:
    """`--without-pattern-deny`: for a region whose service refuses a wildcard in the action."""

    def test_put_verify_and_show_agree_when_all_three_are_given_the_flag(self, capsys) -> None:
        world = _World()
        assert world.run("put", "--without-pattern-deny") == 0
        document = json.loads(world.control.policies[RUNTIME])
        assert len(document["Statement"]) == 3
        assert "?" not in world.control.policies[RUNTIME]
        assert world.run("verify", "--without-pattern-deny") == 0
        assert world.table.items[KEY]["verifiedRuntimeArn"] == {"S": RUNTIME}
        capsys.readouterr()
        assert world.run("show", "--without-pattern-deny") == 0
        assert capsys.readouterr().out.count("as expected") == 2

    def test_a_policy_put_without_the_statement_does_not_verify_as_the_full_document(self) -> None:
        world = _World()
        assert world.run("put", "--without-pattern-deny") == 0
        assert world.run("verify") == 1
        assert world.run("verify", "--check-only") == 1
        assert _not_verified(world.table)

    def test_a_full_policy_does_not_verify_as_the_reduced_document(self) -> None:
        world = _World()
        assert world.run("put") == 0
        assert world.run("verify", "--without-pattern-deny") == 1
        assert _not_verified(world.table)


class TestShowAndRemove:
    def test_show_reports_policies_and_control_item_and_changes_nothing(self, capsys) -> None:
        world = _World()
        assert world.run("show") == 0
        output = capsys.readouterr().out
        assert output.count(": none") == 3
        assert world.run("put") == 0
        assert world.run("verify") == 0
        document = json.loads(world.control.policies[ENDPOINT])
        document["Statement"].pop(1)
        world.control.policies[ENDPOINT] = json.dumps(document)
        capsys.readouterr()
        before = (dict(world.control.policies), repr(world.table.items))
        assert world.run("show") == 0
        output = capsys.readouterr().out
        assert f"policy on {RUNTIME}: as expected" in output
        assert f"policy on {ENDPOINT}: DIFFERENT" in output
        assert f"verifiedRuntimeArn={RUNTIME}" in output
        assert (dict(world.control.policies), repr(world.table.items)) == before

    def test_show_says_when_the_verified_runtime_is_not_the_deployed_one(self, capsys) -> None:
        world = _World()
        world.table.items[KEY] = {"enabled": {"BOOL": True}, "verifiedRuntimeArn": {"S": RUNTIME + "old"}}
        assert world.run("show") == 0
        assert "not the deployed one" in capsys.readouterr().out

    def test_show_says_which_namespaces_the_runtime_serves_and_who_set_them(self, capsys) -> None:
        world = _World()
        world.table.items[KEY] = {
            "enabled": {"BOOL": True},
            "verifiedRuntimeArn": {"S": RUNTIME},
            "namespaces": {"SS": ["ns-b", "ns-a"]},
            "namespacesSetAt": {"N": "1795947330"},
            "namespacesSetBy": {"S": "arn:aws-cn:sts::123456789012:assumed-role/Admin/operator"},
        }
        before = repr(world.table.items)
        assert world.run("show") == 0
        output = capsys.readouterr().out
        assert "namespaces: ns-a, ns-b\n" in output
        assert (
            "namespaces set at 2026-11-29T10:15:30Z by arn:aws-cn:sts::123456789012:assumed-role/Admin/operator"
            in output
        )
        assert repr(world.table.items) == before

    def test_show_says_when_no_namespace_is_set_and_that_the_runtime_then_refuses(self, capsys) -> None:
        world = _World()
        world.table.items[KEY] = {"enabled": {"BOOL": True}, "verifiedRuntimeArn": {"S": RUNTIME}}
        assert world.run("show") == 0
        output = capsys.readouterr().out
        assert "namespaces: none (the runtime refuses every tool call" in output
        assert "set-service-identity-namespaces" in output

    @pytest.mark.parametrize("edited", [{"S": "ns-a"}, {"L": [{"S": "ns-a"}]}, {"SS": []}, {"NULL": True}])
    def test_show_says_when_the_pin_is_not_a_set_of_ids(self, capsys, edited: dict) -> None:
        world = _World()
        world.table.items[KEY] = {"enabled": {"BOOL": True}, "verifiedRuntimeArn": {"S": RUNTIME}, "namespaces": edited}
        assert world.run("show") == 0
        assert "namespaces: NOT a set of namespace ids" in capsys.readouterr().out

    def test_no_command_of_this_script_writes_the_pin(self) -> None:
        """put, verify and remove write the verification and the switch; the pin has one writer, the initializer."""
        source = Path(policy.__file__).read_text()
        show_start, show_end = source.index("def show("), source.index("def remove(")
        # The attribute is named, as a string, where `show` reads it and nowhere else.
        named = [at for at in range(len(source)) if source.startswith('"namespaces', at)]
        assert named and all(show_start < at < show_end for at in named)
        assert "update_item" not in source[show_start:show_end]

    def test_remove_withdraws_the_verification_before_it_deletes_the_policies(self) -> None:
        world = _World()
        assert world.run("put") == 0
        assert world.run("verify") == 0
        world.table.items[KEY]["enabled"] = {"BOOL": True}
        world.table.items[KEY]["callsPerDay"] = {"N": "7200"}
        order: list[str] = []
        real_update, real_delete = world.table.update_item, world.control.delete_resource_policy
        world.table.update_item = lambda **kw: (order.append("control"), real_update(**kw))[1]
        world.control.delete_resource_policy = lambda **kw: (order.append("delete"), real_delete(**kw))[1]
        assert world.run("remove") == 0
        assert order == ["control", "delete", "delete"]
        assert world.control.policies == {}
        assert world.table.items[KEY] == {"enabled": {"BOOL": False}, "callsPerDay": {"N": "7200"}}

    def test_remove_without_policies_still_disables(self) -> None:
        world = _World()
        assert world.run("remove") == 0
        assert world.table.items[KEY] == {"enabled": {"BOOL": False}}


# ── Which deployment ─────────────────────────────────────────────────────────
# The script writes and deletes the policy that decides who may call a service runtime.
# Aimed at another deployment, `put` withdraws that deployment's verification and `remove`
# its policy: its runtime then refuses every call. So no command has a default deployment,
# and a frozen live environment is refused before a session is opened.


def _no_session(**_kwargs: Any) -> Any:
    raise AssertionError("a session was opened")


@pytest.mark.parametrize("command", ["put", "verify", "show", "remove"])
@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ((), "no resource prefix was given and there is no default"),
        (("--env", "v3"), "no resource prefix was given and there is no default"),
        (("--resource-prefix", "coa3"), "no environment name was given and there is no default"),
        (("--resource-prefix", "", "--env", "v3"), "no resource prefix was given and there is no default"),
    ],
)
def test_every_command_needs_the_prefix_and_the_environment(
    command: str, target: tuple[str, ...], reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    status = policy.main([command, "--name", "launchpad", "--region", REGION, *target], session_factory=_no_session)

    assert status == 2
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize("command", ["put", "verify", "show", "remove"])
@pytest.mark.parametrize(("prefix", "env"), [("coa", "dev"), ("COA", "dev"), ("coa", "v3")])
def test_every_command_refuses_the_frozen_live_environment(
    command: str, prefix: str, env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    status = policy.main(
        [command, "--name", "launchpad", "--region", REGION, "--resource-prefix", prefix, "--env", env],
        session_factory=_no_session,
    )

    assert status == 2
    error = capsys.readouterr().err
    assert "refusing to run" in error
    assert "frozen live environment" in error


def test_verify_check_only_refuses_the_frozen_live_environment_too(capsys: pytest.CaptureFixture[str]) -> None:
    status = policy.main(
        [
            "verify",
            "--check-only",
            "--name",
            "launchpad",
            "--region",
            REGION,
            "--resource-prefix",
            "coa",
            "--env",
            "v3",
        ],
        session_factory=_no_session,
    )

    assert status == 2
    assert "frozen live environment" in capsys.readouterr().err


def test_the_ssm_prefix_cannot_be_pointed_at_another_deployment() -> None:
    """The parameters are read under /<resource prefix> only: there is no option to read another deployment's."""
    with pytest.raises(SystemExit):
        policy.main(
            ["show", "--name", "launchpad", "--region", REGION, *TARGET, "--ssm-prefix", "/coa"],
            session_factory=_no_session,
        )


def test_the_parameters_are_read_under_the_named_prefix() -> None:
    world = _World()
    del world.ssm.parameters["/coa3/mcp/service/launchpad/runtime-arn"]
    world.ssm.parameters["/coa/mcp/service/launchpad/runtime-arn"] = RUNTIME

    assert world.run("show") == 1


# ── Which form of a user's token the runtime takes ──────────────────────────


def _enabled(world: _World, **attributes: Any) -> dict:
    """A verified, enabled, pinned control item, plus ``attributes``."""
    world.table.items[KEY] = {
        "enabled": {"BOOL": True},
        "verifiedRuntimeArn": {"S": RUNTIME},
        "verifiedCallerRoleArn": {"S": CALLER},
        "namespaces": {"SS": ["1111aaaa-2222-4333-8444-555555555555"]},
        "callsPerDay": {"N": "7200"},
        **attributes,
    }
    return dict(world.table.items[KEY])


class TestTokenForm:
    @pytest.mark.parametrize(("form", "before"), [("sealed", {}), ("either", {"userTokenForm": {"S": "sealed"}})])
    def test_it_writes_the_form_reads_it_back_and_leaves_the_rest_of_the_item(
        self, form: str, before: dict, capsys
    ) -> None:
        world = _World()
        kept = _enabled(world, **before)
        assert world.run("token-form", "--form", form) == 0
        item = world.table.items[KEY]
        assert item["userTokenForm"] == {"S": form}
        assert int(item["userTokenFormSetAt"]["N"]) > 0
        assert {k: v for k, v in item.items() if not k.startswith("userTokenForm")} == {
            k: v for k, v in kept.items() if not k.startswith("userTokenForm")
        }
        (update,) = world.table.updates
        assert update["ConditionExpression"] == "attribute_exists(#pk)"
        assert sorted(update["ExpressionAttributeNames"].values()) == ["pk", "userTokenForm", "userTokenFormSetAt"]
        out = capsys.readouterr().out
        assert f"user token form now: {form}: " in out

    def test_what_it_says_about_each_form(self, capsys) -> None:
        world = _World()
        _enabled(world)
        world.run("token-form", "--form", "sealed")
        sealed = capsys.readouterr().out
        assert "user token form before: not set: a clear user token is still verified" in sealed
        assert "is refused (user_token_not_sealed): the calling console must be sealing" in sealed
        world.run("token-form", "--form", "either")
        either = capsys.readouterr().out
        assert "where AgentCore records requests, it records that token" in either

    def test_an_item_that_already_says_so_is_not_written(self) -> None:
        world = _World()
        _enabled(world, userTokenForm={"S": "sealed"})
        assert world.run("token-form", "--form", "sealed") == 0
        assert world.table.updates == []

    def test_no_control_item_and_nothing_is_written(self, capsys) -> None:
        """An identity nobody verified has no item, and this command does not make one."""
        world = _World()
        assert world.run("token-form", "--form", "sealed") == 1
        assert world.table.updates == [] and KEY not in world.table.items
        assert "has no control item" in capsys.readouterr().err

    def test_the_form_must_be_named(self, capsys) -> None:
        world = _World()
        _enabled(world)
        assert world.run("token-form") == 1
        assert world.table.updates == []
        assert "--form sealed or --form either" in capsys.readouterr().err

    def test_a_word_that_is_not_one_of_the_two_is_not_taken(self) -> None:
        world = _World()
        _enabled(world)
        with pytest.raises(SystemExit):
            world.run("token-form", "--form", "Sealed")
        assert world.table.updates == []

    def test_a_write_that_does_not_read_back_fails(self, capsys) -> None:
        world = _World()
        _enabled(world)
        world.table.update_item = lambda **kwargs: None  # accepted, and nothing changed
        assert world.run("token-form", "--form", "sealed") == 1
        assert "does not read back as sealed" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("held", "status"),
        [
            ({"userTokenForm": {"S": "sealed"}}, 0),
            ({}, 1),
            ({"userTokenForm": {"S": "either"}}, 1),
            ({"userTokenForm": {"S": "Sealed"}}, 1),
            ({"userTokenForm": {"S": "sealed "}}, 1),
            ({"userTokenForm": {"BOOL": True}}, 1),
        ],
    )
    def test_check_only_compares_and_writes_nothing(self, held: dict, status: int, capsys) -> None:
        """The gate of an upgrade: sealed means the word ``sealed``, nothing that merely reads as it."""
        world = _World()
        _enabled(world, **held)
        assert world.run("token-form", "--form", "sealed", "--check-only") == status
        assert world.table.updates == []
        captured = capsys.readouterr()
        assert ("nothing was written" in captured.out) is (status == 0)
        assert ("does not say userTokenForm = sealed" in captured.err) is (status == 1)

    @pytest.mark.parametrize(
        ("held", "said"),
        [
            ({}, "user token form: not set: a clear user token is still verified"),
            ({"userTokenForm": {"S": "either"}}, "user token form: either: a clear user token is still verified"),
            ({"userTokenForm": {"S": "sealed"}}, "user token form: sealed: only a user token sealed for this runtime"),
            ({"userTokenForm": {"S": "Sealed"}}, "user token form: NOT one of the two words"),
            ({"userTokenForm": {"NULL": True}}, "the runtime reads it as sealed only"),
        ],
    )
    def test_show_says_what_the_runtime_makes_of_it(self, held: dict, said: str, capsys) -> None:
        world = _World()
        world.run("put")
        _enabled(world, **held)
        capsys.readouterr()
        assert world.run("show") == 0
        assert said in capsys.readouterr().out

    def test_the_other_commands_leave_it_as_it_is(self) -> None:
        """Putting the policy again, verifying and removing are about who may call, not about the token."""
        world = _World()
        _enabled(world, userTokenForm={"S": "sealed"}, userTokenFormSetAt={"N": "1795947330"})
        for command in ("put", "verify", "remove"):
            assert world.run(command) == 0
            item = world.table.items[KEY]
            assert (item["userTokenForm"], item["userTokenFormSetAt"]) == ({"S": "sealed"}, {"N": "1795947330"}), (
                command
            )
