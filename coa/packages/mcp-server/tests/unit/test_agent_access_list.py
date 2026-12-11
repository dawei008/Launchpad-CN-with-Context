# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A namespace opened or closed in the console, as the service runtime sees it at the next call.

One DynamoDB table (moto) between the two halves, and the real code on both sides:

* the writer is the control plane's agent-access handler (``coa_control_plane.agent_access``),
  called with the mark the authorizer leaves for an allowed write (the authorizer and the
  API-authentication wrapper in front of it are driven in the control plane's own tests);
* the reader is the real ``CallGate``, behind the real service tools, the real verifier of a
  user's token, the real stock tools and the real grant resolver, over the MCP HTTP transport.

What stands in: the identity provider (a self-signed one), the grants table and serve.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import boto3
import pytest
import structlog
from coa_authorization import agent_access as contract
from coa_control_plane.agent_access import handler as writer
from coa_mcp import server
from coa_mcp.auth.grant_resolver import GrantResolutionError
from coa_mcp.service_mode import (
    LIST_TOOL_NAME,
    NAMESPACE_NAMED_MESSAGE,
    NAMESPACE_NOT_OPEN_MESSAGE,
    NAMESPACE_REQUIRED_MESSAGE,
    NO_NAMESPACE_MESSAGE,
    CallGate,
    NamespaceNames,
    ServiceControl,
    ServiceRefusal,
    _labels,
    pinned_namespace,
)
from coa_mcp.service_tools import SERVICE_TOOL_NAMES, TOOL_NAMES, ServiceFastMCP, register_service_tools
from moto import mock_aws

from .test_end_user_identity import (
    EMAIL,
    NS,
    OTHER_NS,
    PRINCIPAL,
    QUERY,
    SUBJECT,
    _audit,
    _Deployment,
    _meta,
    _RecordingVerifier,
    idp,  # noqa: F401 - the fixture
)

pytestmark = pytest.mark.unit

REGION = "us-east-1"
NAMESPACES_TABLE = "coa-dev-namespaces"
RUNTIME_ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/coa_dev_mcp_svc_launchpad-AbCd123456"
THIRD_NS = "77777777-2222-4333-8444-555555555555"
CONTROL_KEY = {"pk": {"S": f"SERVICE#{PRINCIPAL}"}, "sk": {"S": "CONTROL"}}
NAMES = {NS: "sales", OTHER_NS: "finance", THIRD_NS: "people"}
ARGUMENTS: dict[str, dict[str, Any]] = {
    "list_metrics": {},
    "describe_schema": {},
    "query": QUERY,
    "translate_sparql": {"query": "SELECT * WHERE { ?s ?p ?o }"},
    "rag_retrieval": {"query": "returns policy"},
    "graph_traversal": {"startUri": "urn:x"},
    LIST_TOOL_NAME: {},
}


class _RuntimeParameter:
    """The stack's parameter holding the ARN of the runtime that is deployed now."""

    def get_parameter(self, Name: str) -> dict:  # noqa: N803 - boto3's name
        return {"Parameter": {"Value": RUNTIME_ARN}}


class _Opened(_Deployment):
    """The deployment of ``test_end_user_identity`` with the real gate over the table, and the seventh tool."""

    def __init__(self, provider: Any, monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
        super().__init__(provider, monkeypatch)
        self.client = client
        self.config = dataclasses.replace(self.config, data_domain_names_table=NAMESPACES_TABLE)
        monkeypatch.setattr(server, "service_config", self.config)
        self.real_gate = CallGate(self.config, client, ssm_client=_RuntimeParameter(), sleep=lambda _: None)
        self.mcp = ServiceFastMCP(self.config, name="coa", stateless_http=True)
        for name in TOOL_NAMES:
            self.mcp.add_tool(getattr(server, name), name=name)
        self.tools = register_service_tools(
            self.mcp,
            self.config,
            stock={name: getattr(server, name) for name in TOOL_NAMES},
            gate=self.real_gate,
            verifier=_RecordingVerifier(self.verifier, self.journal),  # type: ignore[arg-type]
            may_view=server._service_caller_may_view,
            names=NamespaceNames(self.config, client),
        )

    # ── the console's side: the real handler, with the authorizer's mark ────

    def change(self, method: str, namespace_id: str, *, email: str = "owner@example.com") -> dict[str, Any]:
        event = {
            "httpMethod": method,
            "resource": contract.AGENT_ACCESS_RESOURCE,
            "pathParameters": {"namespaceId": namespace_id},
            "requestContext": {
                "authorizer": {
                    contract.DECISION_KEY: contract.decision_mark(method, namespace_id),
                    "sub": "sub-owner",
                    "email": email,
                    "tokenType": "JWT",
                }
            },
        }
        response = writer.handler(event, None)
        assert response["statusCode"] == 200, response["body"]
        return json.loads(response["body"])["agentAccess"]

    def open(self, namespace_id: str) -> dict[str, Any]:
        return self.change("PUT", namespace_id)

    def close_namespace(self, namespace_id: str) -> dict[str, Any]:
        return self.change("DELETE", namespace_id)

    # ── the agent's side ────────────────────────────────────────────────────

    def ask(self, tool: str, arguments: dict[str, Any] | None = None, *, token: Any = "valid") -> tuple[bool, str]:
        """``tools/call`` with a valid token of the delegated user, with ``token`` as given, or with none."""
        if token is None:
            return self.call(tool, arguments or {})
        value = self.idp.delegated_token() if token == "valid" else token
        return self.call(tool, arguments or {}, _meta(value))

    def listed(self, **kwargs: Any) -> list[dict[str, str]]:
        is_error, text = self.ask(LIST_TOOL_NAME, **kwargs)
        assert not is_error, text
        return json.loads(text)["dataDomains"]

    def counted(self) -> int:
        """How many calls the gate has counted: the items beside the control item."""
        items = self.client.scan(TableName=self.config.table_name)["Items"]
        return sum(int(item["calls"]["N"]) for item in items if item["sk"]["S"].startswith("DAY#"))


@pytest.fixture()
def opened(idp, monkeypatch: pytest.MonkeyPatch):  # noqa: F811 - the imported fixture
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": REGION,
        "AWS_REGION": REGION,
        "AGENT_ACCESS_TABLE": "coa-dev-mcp-service-calls",
        "AGENT_ACCESS_PRINCIPAL": PRINCIPAL,
        "AGENT_ACCESS_IDENTITY": "launchpad",
        "NAMESPACES_TABLE": NAMESPACES_TABLE,
        "ALLOWED_ORIGIN": "https://console.example.com",
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        client = boto3.client("dynamodb", region_name=REGION)
        for table, hash_key, range_key in (
            ("coa-dev-mcp-service-calls", "pk", "sk"),
            (NAMESPACES_TABLE, "PK", "SK"),
        ):
            client.create_table(
                TableName=table,
                KeySchema=[
                    {"AttributeName": hash_key, "KeyType": "HASH"},
                    {"AttributeName": range_key, "KeyType": "RANGE"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": hash_key, "AttributeType": "S"},
                    {"AttributeName": range_key, "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
        # Enabled and verified, as after the deployment's wiring; nothing is open yet.
        client.put_item(
            TableName="coa-dev-mcp-service-calls",
            Item={**CONTROL_KEY, "enabled": {"BOOL": True}, "verifiedRuntimeArn": {"S": RUNTIME_ARN}},
        )
        for namespace_id, name in NAMES.items():
            client.put_item(
                TableName=NAMESPACES_TABLE,
                Item={
                    "PK": {"S": f"NS#{namespace_id}"},
                    "SK": {"S": "METADATA"},
                    "name": {"S": name},
                    "displayName": {"S": name.title()},
                    "description": {"S": f"Everything about {name}"},
                    "status": {"S": "ACTIVE"},
                },
            )
        writer._dynamodb_client = None
        running = _Opened(idp, monkeypatch, client)
        yield running
        running.close()
        writer._dynamodb_client = None


def _grant(deployment: _Opened, *namespaces: str, role: str = "data-analyst") -> None:
    deployment.grants = {
        f"email:{EMAIL}": {"resource_roles": [{"role": role, "resourceUID": namespace} for namespace in namespaces]}
    }


class TestNothingIsOpen:
    """After a deployment: the endpoint is wired and enabled, and no namespace has been opened."""

    @pytest.mark.parametrize("tool", SERVICE_TOOL_NAMES)
    @pytest.mark.parametrize("named", [None, NS])
    def test_every_tool_is_refused_and_says_what_to_do(self, opened: _Opened, tool: str, named: str | None) -> None:
        arguments = dict(ARGUMENTS[tool])
        if named and tool != LIST_TOOL_NAME:
            arguments["namespaceId"] = named
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask(tool, arguments)
        assert is_error
        assert NO_NAMESPACE_MESSAGE in text
        assert "no data domain is open to agents yet" in text
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("refused", "no_namespace_pin")
        # Nobody's grant was looked up, nothing was sent to serve, nothing was counted.
        assert opened.lookups == []
        assert opened.serve.calls == []
        assert opened.counted() == 0


class TestOpenedInTheConsole:
    def test_the_next_call_is_served_and_the_one_before_was_not(self, opened: _Opened) -> None:
        assert opened.ask("query", {**QUERY, "namespaceId": NS})[0] is True
        state = opened.open(NS)
        assert state["open"] is True
        is_error, text = opened.ask("query", {**QUERY, "namespaceId": NS})
        assert not is_error, text
        assert json.loads(text)["result"]["for"] == EMAIL
        assert opened.serve.calls[0]["payload"]["namespace"] == NS

    def test_opening_gives_nobody_a_grant(self, opened: _Opened) -> None:
        opened.open(NS)
        opened.grants = {}
        is_error, text = opened.ask("query", {**QUERY, "namespaceId": NS})
        assert is_error and "coa.identity.not_authorized" in text
        assert opened.serve.calls == []

    def test_closing_refuses_the_next_call(self, opened: _Opened) -> None:
        opened.open(NS)
        assert opened.ask("query", {**QUERY, "namespaceId": NS})[0] is False
        opened.close_namespace(NS)
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask("query", {**QUERY, "namespaceId": NS})
        assert is_error and NO_NAMESPACE_MESSAGE in text
        assert _audit(logs)[0]["reason"] == "no_namespace_pin"
        assert len(opened.serve.calls) == 1

    def test_closing_one_of_two_refuses_that_one_and_serves_the_other(self, opened: _Opened) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        opened.close_namespace(NS)
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask("query", {**QUERY, "namespaceId": NS})
        assert is_error and NAMESPACE_NOT_OPEN_MESSAGE in text
        assert LIST_TOOL_NAME in text
        assert _audit(logs)[0]["reason"] == "namespace_not_pinned"
        is_error, text = opened.ask("query", {**QUERY, "namespaceId": OTHER_NS})
        assert not is_error, text
        # With one left, a call that names none is answered with that one, and reads nothing.
        is_error, text = opened.ask("query", QUERY)
        assert not is_error, text
        assert [entry["namespaceId"] for entry in json.loads(text)["dataDomains"]] == [OTHER_NS]
        assert [call["payload"]["namespace"] for call in opened.serve.calls] == [OTHER_NS]

    def test_the_kill_switch_still_stops_everything(self, opened: _Opened) -> None:
        opened.open(NS)
        opened.client.update_item(
            TableName=opened.config.table_name,
            Key=CONTROL_KEY,
            UpdateExpression="SET enabled = :off",
            ExpressionAttributeValues={":off": {"BOOL": False}},
        )
        for tool in ("query", LIST_TOOL_NAME):
            with structlog.testing.capture_logs() as logs:
                is_error, _text = opened.ask(tool, ARGUMENTS[tool])
            assert is_error
            assert _audit(logs)[0]["reason"] == "disabled"
        assert opened.lookups == []


class TestSeveralAreOpen:
    """Several data domains open to agents, and a call that does not name one of them by its ID."""

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    def test_a_call_that_names_none_reads_nothing_and_answers_the_ones_this_user_may_use(
        self, opened: _Opened, tool: str
    ) -> None:
        _grant(opened, NS, OTHER_NS)
        for namespace in (NS, OTHER_NS, THIRD_NS):
            opened.open(namespace)
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask(tool, ARGUMENTS[tool])
        # Not a failed call: an answer the calling model can choose from.
        assert not is_error, text
        answer = json.loads(text)
        assert answer["namespaceRequired"] is True
        assert answer["dataDomains"] == opened.listed()
        assert [entry["namespaceId"] for entry in answer["dataDomains"]] == [NS, OTHER_NS]
        assert "No data was read" in answer["hint"] and "namespaceId" in answer["hint"]
        # Open but not granted: not in the answer.
        assert THIRD_NS not in text and "people" not in text
        assert opened.serve.calls == []
        line = _audit(logs)[0]
        assert (line["tool"], line["outcome"], line["reason"]) == (tool, "ok", "namespace_choice")
        assert (line["identity"], line["end_user"], line["namespace"]) == ("user", SUBJECT, None)

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    @pytest.mark.parametrize("opened_ones", [(NS, OTHER_NS, THIRD_NS), (OTHER_NS,)], ids=["several-open", "one-open"])
    def test_with_one_of_them_granted_a_call_that_names_none_reads_nothing_all_the_same(
        self, opened: _Opened, tool: str, opened_ones: tuple[str, ...]
    ) -> None:
        """The one this user may use is not read for him: the call that reads carries its ID."""
        _grant(opened, OTHER_NS)
        for namespace in opened_ones:
            opened.open(namespace)
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask(tool, ARGUMENTS[tool])
        assert not is_error, text
        answer = json.loads(text)
        assert [entry["namespaceId"] for entry in answer["dataDomains"]] == [OTHER_NS]
        assert "matchedNamespaceId" not in answer
        assert opened.serve.calls == []
        line = _audit(logs)[0]
        assert (line["outcome"], line["reason"], line["namespace"]) == ("ok", "namespace_choice", None)

    def test_with_none_of_them_granted_the_answer_is_empty_and_says_whom_to_ask(self, opened: _Opened) -> None:
        opened.grants = {}
        opened.open(NS)
        opened.open(OTHER_NS)
        is_error, text = opened.ask("rag_retrieval", ARGUMENTS["rag_retrieval"])
        assert not is_error, text
        answer = json.loads(text)
        assert (answer["namespaceRequired"], answer["dataDomains"]) == (True, [])
        assert "No data was read" in answer["hint"] and "owner of a data domain" in answer["hint"]
        assert NS not in text and OTHER_NS not in text
        assert opened.serve.calls == []

    @pytest.mark.parametrize(("value", "by"), [("finance", "name"), ("Finance", "displayName")])
    @pytest.mark.parametrize("tool", TOOL_NAMES)
    def test_the_name_of_one_this_user_may_use_reads_nothing_and_names_its_id(
        self, opened: _Opened, tool: str, value: str, by: str
    ) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask(tool, {**ARGUMENTS[tool], "namespaceId": value})
        assert not is_error, text
        answer = json.loads(text)
        assert answer["dataDomains"] == opened.listed()
        assert (answer["matchedNamespaceId"], answer["matchedBy"]) == (OTHER_NS, by)
        assert answer["hint"].startswith(f"The value given is the {'display name' if by == 'displayName' else 'name'} ")
        assert OTHER_NS in answer["hint"] and "No data was read" in answer["hint"]
        assert opened.serve.calls == []
        line = _audit(logs)[0]
        assert (line["reason"], line["namespace"], line["namespace_requested"]) == ("namespace_choice", None, value)

    def test_the_name_comes_before_a_display_name(self, opened: _Opened) -> None:
        """``sales`` is given the display name ``finance``: ``finance`` still names the data domain called so."""
        opened.client.update_item(
            TableName=NAMESPACES_TABLE,
            Key={"PK": {"S": f"NS#{NS}"}, "SK": {"S": "METADATA"}},
            UpdateExpression="SET displayName = :v",
            ExpressionAttributeValues={":v": {"S": "finance"}},
        )
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        answer = json.loads(opened.ask("query", {**QUERY, "namespaceId": "finance"})[1])
        assert (answer["matchedNamespaceId"], answer["matchedBy"]) == (OTHER_NS, "name")

    @pytest.mark.parametrize(
        "value", ["FINANCE", " finance", "finance\n", "fin", "Everything about finance", "ｆｉｎａｎｃｅ"]
    )
    def test_only_the_whole_name_matches(self, opened: _Opened, value: str) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        is_error, text = opened.ask("query", {**QUERY, "namespaceId": value})
        assert not is_error, text
        answer = json.loads(text)
        assert [entry["namespaceId"] for entry in answer["dataDomains"]] == [NS, OTHER_NS]
        assert "matchedNamespaceId" not in answer
        assert opened.serve.calls == []

    def test_two_with_the_same_display_name_match_neither(self, opened: _Opened) -> None:
        opened.client.update_item(
            TableName=NAMESPACES_TABLE,
            Key={"PK": {"S": f"NS#{NS}"}, "SK": {"S": "METADATA"}},
            UpdateExpression="SET displayName = :v",
            ExpressionAttributeValues={":v": {"S": "Finance"}},
        )
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        answer = json.loads(opened.ask("query", {**QUERY, "namespaceId": "Finance"})[1])
        assert "matchedNamespaceId" not in answer

    def test_a_name_known_only_from_its_own_record_is_taken_too(self, opened: _Opened) -> None:
        """Opened by an operator: no name recorded with the opening, only the namespace's own record."""
        _grant(opened, NS, OTHER_NS)
        opened.client.update_item(
            TableName=opened.config.table_name,
            Key=CONTROL_KEY,
            UpdateExpression="SET namespaces = :n",
            ExpressionAttributeValues={":n": {"SS": [NS, OTHER_NS]}},
        )
        is_error, text = opened.ask("query", {**QUERY, "namespaceId": "finance"})
        assert not is_error, text
        assert json.loads(text)["matchedNamespaceId"] == OTHER_NS
        assert opened.serve.calls == []

    def test_the_name_of_one_that_is_open_and_not_granted_is_answered_like_a_name_of_nothing(
        self, opened: _Opened
    ) -> None:
        """Trying names does not tell which data domains exist or are open: the answer is the same list."""
        _grant(opened, NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        answers = []
        for value in ("finance", "Finance", "no-such-domain", "people"):
            with structlog.testing.capture_logs() as logs:
                is_error, text = opened.ask("query", {**QUERY, "namespaceId": value})
            assert not is_error, text
            assert OTHER_NS not in text and "finance" not in text.lower()
            assert _audit(logs)[0]["reason"] == "namespace_choice"
            answers.append(text)
        assert len(set(answers)) == 1
        assert opened.serve.calls == []

    @pytest.mark.parametrize("value", ["no-such-domain", "people", "Retail sales"])
    def test_a_value_that_names_none_of_them_answers_the_ones_this_user_may_use(
        self, opened: _Opened, value: str
    ) -> None:
        """``people`` is a data domain that is not open to agents: it is not said to exist."""
        _grant(opened, NS, OTHER_NS, THIRD_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        is_error, text = opened.ask("rag_retrieval", {**ARGUMENTS["rag_retrieval"], "namespaceId": value})
        assert not is_error, text
        answer = json.loads(text)
        assert [entry["namespaceId"] for entry in answer["dataDomains"]] == [NS, OTHER_NS]
        assert THIRD_NS not in text
        assert opened.serve.calls == []

    def test_an_id_that_is_not_open_is_refused_before_the_token_is_looked_at(self, opened: _Opened) -> None:
        _grant(opened, NS, OTHER_NS, THIRD_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        for value in (THIRD_NS, NS.upper(), "AAAAAAAA-2222-4333-8444-555555555555"):
            with structlog.testing.capture_logs() as logs:
                is_error, text = opened.ask("query", {**QUERY, "namespaceId": value})
            assert is_error
            assert NAMESPACE_NOT_OPEN_MESSAGE in text
            (line,) = _audit(logs)
            assert (line["reason"], line["identity"]) == ("namespace_not_pinned", None)
        assert opened.lookups == [] and "identify" not in opened.journal
        assert opened.counted() == 0

    def test_without_a_token_nothing_is_listed(self, opened: _Opened) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        for arguments in (ARGUMENTS["rag_retrieval"], {**ARGUMENTS["rag_retrieval"], "namespaceId": "finance"}):
            with structlog.testing.capture_logs() as logs:
                is_error, text = opened.ask("rag_retrieval", arguments, token=None)
            assert is_error and "coa.identity.no_user" in text
            assert NS not in text and OTHER_NS not in text and "Finance" not in text
            assert _audit(logs)[0]["reason"] == "user_token_missing"
        assert opened.lookups == []

    @pytest.mark.parametrize("token", ["", "not-a-token"])
    def test_with_a_token_that_is_refused_nothing_is_listed(self, opened: _Opened, token: str) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        for arguments in (ARGUMENTS["rag_retrieval"], {**ARGUMENTS["rag_retrieval"], "namespaceId": "finance"}):
            with structlog.testing.capture_logs() as logs:
                is_error, text = opened.ask("rag_retrieval", arguments, token=token)
            assert is_error and "coa.identity." in text
            assert NS not in text and OTHER_NS not in text and "Finance" not in text
            line = _audit(logs)[0]
            assert (line["outcome"], line["identity"]) == ("refused", None)
        assert opened.lookups == [] and opened.serve.calls == []

    def test_the_value_a_call_gave_is_on_its_audit_line_printable_and_clipped(self, opened: _Opened) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        value = "fin\x00ance\x1b[31m" + "x" * 300
        with structlog.testing.capture_logs() as logs:
            assert not opened.ask("query", {**QUERY, "namespaceId": value})[0]
        line = _audit(logs)[0]
        assert line["namespace"] is None
        assert line["namespace_requested"] == ("finance[31m" + "x" * 300)[:128]
        # A call that named a pinned ID, or nothing, has no such value.
        with structlog.testing.capture_logs() as logs:
            opened.ask("query", {**QUERY, "namespaceId": NS})
            opened.ask("query", QUERY)
        assert [line["namespace_requested"] for line in _audit(logs)] == [None, None]

    def test_a_value_of_only_unprintable_characters_is_no_value_on_the_audit_line(self, opened: _Opened) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        with structlog.testing.capture_logs() as logs:
            assert not opened.ask("query", {**QUERY, "namespaceId": "\n\t\x00\u200b"})[0]
        assert _audit(logs)[0]["namespace_requested"] is None

    def test_a_uuid_that_is_the_name_of_an_open_one_is_not_told_apart_before_the_token(self, opened: _Opened) -> None:
        """Before the token nothing says whether a value shaped like an ID is the name of an open data domain."""
        named_like_an_id = "aaaaaaaa-2222-4333-8444-555555555555"
        opened.client.update_item(
            TableName=NAMESPACES_TABLE,
            Key={"PK": {"S": f"NS#{NS}"}, "SK": {"S": "METADATA"}},
            UpdateExpression="SET displayName = :v",
            ExpressionAttributeValues={":v": {"S": named_like_an_id}},
        )
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        answers = []
        for value in (named_like_an_id, THIRD_NS):
            is_error, text = opened.ask("query", {**QUERY, "namespaceId": value}, token=None)
            assert is_error and NAMESPACE_NOT_OPEN_MESSAGE in text and NAMESPACE_NAMED_MESSAGE not in text
            answers.append(text)
        assert len(set(answers)) == 1

    def test_a_grant_that_cannot_be_read_fails_the_call(self, opened: _Opened, monkeypatch: pytest.MonkeyPatch) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)

        async def unreadable(namespace_id: str, cedar_action: str | None) -> Any:
            raise GrantResolutionError("the grants table did not answer")

        monkeypatch.setattr(server, "_resolve_service_caller", unreadable)
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask("rag_retrieval", ARGUMENTS["rag_retrieval"])
        assert is_error and "could not be read" in text
        assert "grants table" not in text and NS not in text
        assert (_audit(logs)[0]["outcome"], _audit(logs)[0]["reason"]) == ("error", "GrantResolutionError")

    def test_an_endpoint_that_cannot_ask_the_grant_resolver_refuses_as_before(self, opened: _Opened) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        # A fresh registration over the stock tools, without ``may_view``.
        opened.mcp.remove_tool(LIST_TOOL_NAME)
        register_service_tools(
            opened.mcp,
            opened.config,
            stock={name: getattr(server, name) for name in TOOL_NAMES},
            gate=opened.real_gate,
            verifier=_RecordingVerifier(opened.verifier, opened.journal),  # type: ignore[arg-type]
        )
        for arguments, message in (
            (QUERY, NAMESPACE_REQUIRED_MESSAGE),
            ({**QUERY, "namespaceId": "finance"}, NAMESPACE_NAMED_MESSAGE),
        ):
            with structlog.testing.capture_logs() as logs:
                is_error, text = opened.ask("query", arguments)
            assert is_error and message in text
            assert _audit(logs)[0]["identity"] is None
        assert opened.lookups == [] and opened.serve.calls == []

    def test_every_tool_says_what_namespaceId_takes(self, opened: _Opened) -> None:
        import asyncio

        tools = {tool.name: tool for tool in asyncio.run(opened.mcp.list_tools())}
        for name in TOOL_NAMES:
            described = tools[name].description or ""
            assert (
                f"namespaceId: The ID of the data domain: the namespaceId that {LIST_TOOL_NAME} gives" in described
            ), name
            assert "Data is read\n                only with an ID." in described, name
            assert "given a data domain's name, nothing is read" in described, name

    def test_naming_one_of_them_is_served(self, opened: _Opened) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        for namespace in (NS, OTHER_NS):
            is_error, text = opened.ask("query", {**QUERY, "namespaceId": namespace})
            assert not is_error, text
        assert [call["payload"]["namespace"] for call in opened.serve.calls] == [NS, OTHER_NS]


class TestOnlyACallWithTheIdReads:
    """Whatever judges a call by its arguments (a tool policy on the gateway) sees the ID of the data domain read."""

    VALUES = [None, "", "finance", "Finance", "sales", "people", "no-such-domain", NS, OTHER_NS, THIRD_NS]

    @pytest.mark.parametrize("granted", [(NS,), (NS, OTHER_NS), ()], ids=["one", "two", "none"])
    @pytest.mark.parametrize("opened_ones", [(NS,), (NS, OTHER_NS)], ids=["one-open", "two-open"])
    def test_every_call_that_reads_data_carries_the_id_of_what_it_reads(
        self, opened: _Opened, granted: tuple[str, ...], opened_ones: tuple[str, ...]
    ) -> None:
        reads: list[tuple[str, str]] = []

        def recording(name: str, stock: Any) -> Any:
            async def read(ctx: Any, *, namespaceId: str, **arguments: Any) -> Any:  # noqa: N803 - the tool's name
                reads.append((name, namespaceId))
                return await stock(ctx, namespaceId=namespaceId, **arguments)

            return read

        opened.tools._stock = {name: recording(name, stock) for name, stock in opened.tools._stock.items()}
        _grant(opened, *granted)
        for namespace in opened_ones:
            opened.open(namespace)
        for tool in TOOL_NAMES:
            for value in self.VALUES:
                arguments = dict(ARGUMENTS[tool])
                if value is not None:
                    arguments["namespaceId"] = value
                before = len(reads)
                opened.ask(tool, arguments)
                read = reads[before:]
                # A stock tool ran only for a call that gave a pinned namespace ID, and ran on that one.
                assert read == ([(tool, value)] if value in opened_ones else []), (tool, value, read)
        assert reads, "no call read anything: the check above proved nothing"


class TestTheListOfDataDomains:
    def test_it_lists_what_is_open_and_granted_with_the_names_it_was_opened_under(self, opened: _Opened) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask(LIST_TOOL_NAME)
        assert not is_error, text
        answer = json.loads(text)
        assert answer["dataDomains"] == [
            {
                "namespaceId": NS,
                "name": "sales",
                "displayName": "Sales",
                "description": "Everything about sales",
            },
            {
                "namespaceId": OTHER_NS,
                "name": "finance",
                "displayName": "Finance",
                "description": "Everything about finance",
            },
        ]
        assert "namespaceId" in answer["hint"]
        (line,) = _audit(logs)
        assert (line["tool"], line["outcome"], line["identity"]) == (LIST_TOOL_NAME, "ok", "user")
        assert (line["end_user"], line["end_user_email"], line["namespace"]) == (SUBJECT, EMAIL, None)
        # One question per open namespace, for the verified user.
        assert [lookup["email"] for lookup in opened.lookups] == [EMAIL, EMAIL]

    def test_open_but_not_granted_is_left_out(self, opened: _Opened) -> None:
        _grant(opened, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        assert [entry["namespaceId"] for entry in opened.listed()] == [OTHER_NS]

    def test_granted_but_not_open_is_left_out(self, opened: _Opened) -> None:
        _grant(opened, NS, OTHER_NS, THIRD_NS)
        opened.open(OTHER_NS)
        assert [entry["namespaceId"] for entry in opened.listed()] == [OTHER_NS]
        # Only the open one was asked about.
        assert len(opened.lookups) == 1

    def test_a_role_that_may_not_view_the_namespace_does_not_list_it(self, opened: _Opened) -> None:
        """A grant is held, but the policies do not allow ``viewNamespace`` to it there."""
        opened.grants = {f"email:{EMAIL}": {"resource_roles": [{"role": "no-such-role", "resourceUID": NS}]}}
        opened.open(NS)
        assert opened.listed() == []

    def test_a_platform_administrator_sees_every_open_one_and_no_other(self, opened: _Opened) -> None:
        opened.grants = {f"email:{EMAIL}": {"global_roles": ["platform-admin"]}}
        opened.open(NS)
        opened.open(THIRD_NS)
        assert [entry["namespaceId"] for entry in opened.listed()] == sorted([NS, THIRD_NS])

    def test_nothing_granted_is_an_empty_list_and_says_whom_to_ask(self, opened: _Opened) -> None:
        opened.grants = {}
        opened.open(NS)
        is_error, text = opened.ask(LIST_TOOL_NAME)
        assert not is_error, text
        answer = json.loads(text)
        assert answer["dataDomains"] == []
        assert "owner of a data domain" in answer["hint"]
        # The id of the open namespace is not given to somebody who may not view it.
        assert NS not in text

    def test_a_namespace_opened_by_an_operator_is_listed_with_its_name(self, opened: _Opened) -> None:
        """Opened with the initializer's action, not in the console: no record of the opening, and the
        name is the namespace's own (1.0.9 listed such a one by its id alone)."""
        _grant(opened, NS)
        opened.client.update_item(
            TableName=opened.config.table_name,
            Key=CONTROL_KEY,
            UpdateExpression="SET namespaces = :n",
            ExpressionAttributeValues={":n": {"SS": [NS]}},
        )
        assert opened.listed() == [
            {"namespaceId": NS, "name": "sales", "displayName": "Sales", "description": "Everything about sales"}
        ]

    @pytest.mark.parametrize("held_by", ["email", "group"])
    def test_a_grant_through_a_group_lists_what_a_grant_to_the_person_lists(self, opened: _Opened, held_by) -> None:
        opened.open(NS)
        opened.client.update_item(
            TableName=opened.config.table_name,
            Key=CONTROL_KEY,
            UpdateExpression="ADD namespaces :n SET namespacesSetBy = :by",
            ExpressionAttributeValues={":n": {"SS": [OTHER_NS]}, ":by": {"S": "operator"}},
        )
        key = f"email:{EMAIL}" if held_by == "email" else "group:launchpad-users"
        opened.grants = {key: {"resource_roles": [{"role": "data-analyst", "resourceUID": n} for n in (NS, OTHER_NS)]}}

        assert {entry["namespaceId"]: entry.get("displayName") for entry in opened.listed()} == {
            NS: "Sales",
            OTHER_NS: "Finance",
        }

    def test_a_namespace_renamed_after_it_was_opened_is_listed_under_its_name_now(self, opened: _Opened) -> None:
        _grant(opened, NS)
        opened.open(NS)
        opened.client.update_item(
            TableName=NAMESPACES_TABLE,
            Key={"PK": {"S": f"NS#{NS}"}, "SK": {"S": "METADATA"}},
            UpdateExpression="SET displayName = :d",
            ExpressionAttributeValues={":d": {"S": "Sales (2027)"}},
        )
        assert opened.listed()[0]["displayName"] == "Sales (2027)"

    def test_a_name_that_cannot_be_read_falls_back_to_the_one_recorded_at_the_opening(self, opened: _Opened) -> None:
        _grant(opened, NS)
        opened.open(NS)
        opened.client.delete_table(TableName=NAMESPACES_TABLE)

        assert opened.listed() == [
            {"namespaceId": NS, "name": "sales", "displayName": "Sales", "description": "Everything about sales"}
        ]

    def test_without_a_token_it_is_refused_like_every_other_tool(self, opened: _Opened) -> None:
        opened.open(NS)
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask(LIST_TOOL_NAME, token=None)
        assert is_error and "coa.identity.no_user" in text
        assert NS not in text and "sales" not in text
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"], line["identity"]) == ("refused", "user_token_missing", None)
        assert opened.lookups == []

    def test_a_token_that_does_not_verify_is_refused(self, opened: _Opened) -> None:
        opened.open(NS)
        expired = opened.idp.delegated_token(exp=1_000_000_000)
        another_audience = opened.idp.delegated_token(aud="coa-console")
        for token in (expired, another_audience, "not-a-token"):
            with structlog.testing.capture_logs() as logs:
                is_error, text = opened.ask(LIST_TOOL_NAME, token=token)
            assert is_error, token
            assert NS not in text and "sales" not in text
            assert _audit(logs)[0]["outcome"] == "refused"
        assert opened.lookups == []

    def test_a_grant_that_cannot_be_read_fails_the_call_instead_of_shortening_the_list(
        self, opened: _Opened, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.open(OTHER_NS)
        real = server._resolve_service_caller

        async def flaky(namespace_id: str, cedar_action: str | None) -> Any:
            if namespace_id == OTHER_NS:
                raise GrantResolutionError("the grants table did not answer")
            return await real(namespace_id, cedar_action)

        monkeypatch.setattr(server, "_resolve_service_caller", flaky)
        with structlog.testing.capture_logs() as logs:
            is_error, text = opened.ask(LIST_TOOL_NAME)
        assert is_error
        assert "could not be read" in text
        assert NS not in text and "grants table" not in text
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("error", "GrantResolutionError")

    def test_it_is_counted_like_every_other_call(self, opened: _Opened) -> None:
        opened.open(NS)
        assert opened.counted() == 0
        opened.listed()
        assert opened.counted() == 1
        opened.ask(LIST_TOOL_NAME, token=None)
        # Counted before it is known for whom the call is, as for every tool.
        assert opened.counted() == 2

    def test_it_takes_no_argument(self, opened: _Opened) -> None:
        opened.open(NS)
        is_error, text = opened.ask(LIST_TOOL_NAME, {"namespaceId": NS})
        assert is_error and "Unknown argument" in text
        is_error, text = opened.ask(LIST_TOOL_NAME, {"principal": "somebody-else"})
        assert is_error and "Unknown argument" in text

    def test_the_tool_is_published_with_no_arguments_and_tells_a_model_when_to_call_it(self, opened: _Opened) -> None:
        import asyncio

        tools = {tool.name: tool for tool in asyncio.run(opened.mcp.list_tools())}
        assert sorted(tools) == sorted(SERVICE_TOOL_NAMES)
        published = tools[LIST_TOOL_NAME]
        assert published.inputSchema["properties"] == {}
        assert "required" not in published.inputSchema
        assert "FIRST" in published.description
        assert "namespaceRequired" in published.description

    def test_an_endpoint_that_cannot_ask_the_grant_resolver_lists_nothing(self, opened: _Opened) -> None:
        """The list is only as good as the question behind it. Built without a way to ask
        whether the user may view a namespace, the tool refuses: it never falls back to
        everything that is open."""
        _grant(opened, NS)
        opened.open(NS)
        opened.mcp.remove_tool(LIST_TOOL_NAME)
        register_service_tools(
            opened.mcp,
            opened.config,
            stock={name: getattr(server, name) for name in TOOL_NAMES},
            gate=opened.real_gate,
            verifier=_RecordingVerifier(opened.verifier, opened.journal),  # type: ignore[arg-type]
        )
        is_error, text = opened.ask(LIST_TOOL_NAME)
        assert is_error, text
        assert NS not in text and "dataDomains" not in text


class TestTheSentences:
    def test_each_keeps_its_first_clause_and_adds_what_to_do(self) -> None:
        assert NO_NAMESPACE_MESSAGE.startswith("This service endpoint serves no namespace")
        assert NAMESPACE_NOT_OPEN_MESSAGE.startswith("This service endpoint does not serve the requested namespace")
        assert NAMESPACE_REQUIRED_MESSAGE.startswith("namespaceId is required")
        for sentence in (NAMESPACE_NOT_OPEN_MESSAGE, NAMESPACE_REQUIRED_MESSAGE):
            assert LIST_TOOL_NAME in sentence

    def test_the_reasons_are_what_they_were(self) -> None:
        one = ServiceControl(namespaces=(NS,), calls_per_minute=1, calls_per_day=1)
        two = ServiceControl(namespaces=(NS, OTHER_NS), calls_per_minute=1, calls_per_day=1)
        assert pinned_namespace(one, None) == NS
        assert pinned_namespace(one, "") == NS
        assert pinned_namespace(two, OTHER_NS) == OTHER_NS
        with pytest.raises(ServiceRefusal) as required:
            pinned_namespace(two, None)
        assert required.value.reason == "namespace_required"
        with pytest.raises(ServiceRefusal) as not_open:
            pinned_namespace(one, OTHER_NS)
        assert not_open.value.reason == "namespace_not_pinned"


class TestAValueThatIsNotAnOpenDataDomainsId:
    """Closed to agents, and not granted to this user, are mended by different people: neither is said for the other."""

    LABELS = {NS: {"name": "retail", "displayName": "Retail sales"}}

    def _control(self, labels=None) -> ServiceControl:
        return ServiceControl(namespaces=(NS,), calls_per_minute=1, calls_per_day=1, labels=labels or self.LABELS)

    @pytest.mark.parametrize("value", ["retail", "Retail sales"])
    def test_the_name_of_an_open_data_domain_is_told_to_be_a_name(self, value) -> None:
        with pytest.raises(ServiceRefusal) as refused:
            pinned_namespace(self._control(), value)
        assert refused.value.reason == "namespace_not_pinned"
        assert str(refused.value) == NAMESPACE_NAMED_MESSAGE
        assert "is the name of a data domain that is open to agents, not its namespaceId" in str(refused.value)
        assert "this user has not been granted it" in str(refused.value)
        assert "not open to agents (" not in str(refused.value)

    @pytest.mark.parametrize("value", [OTHER_NS, "Retail", "retail ", "no-such-domain"])
    def test_any_other_value_is_not_said_to_be_closed_and_not_said_to_be_ungranted(self, value) -> None:
        with pytest.raises(ServiceRefusal) as refused:
            pinned_namespace(self._control(), value)
        assert refused.value.reason == "namespace_not_pinned"
        assert str(refused.value) == NAMESPACE_NOT_OPEN_MESSAGE
        said = str(refused.value)
        assert "that data domain is not open to agents" not in said
        assert "either not open to agents" in said and "or not granted to this user" in said

    def test_the_name_recorded_for_a_data_domain_that_is_no_longer_open_says_nothing_about_it(self) -> None:
        # The record of a closed data domain may linger in the item; its name is not confirmed.
        control = self._control({NS: {"name": "retail"}, OTHER_NS: {"name": "payroll"}})
        with pytest.raises(ServiceRefusal) as refused:
            pinned_namespace(control, "payroll")
        assert str(refused.value) == NAMESPACE_NOT_OPEN_MESSAGE

    def test_neither_sentence_names_a_data_domain_or_an_id(self) -> None:
        for sentence in (NAMESPACE_NAMED_MESSAGE, NAMESPACE_NOT_OPEN_MESSAGE):
            assert NS not in sentence and "retail" not in sentence.lower()
            assert sentence.startswith("This service endpoint does not serve the requested namespace")
            assert LIST_TOOL_NAME in sentence


class TestTheRecordedNames:
    """``namespaceOpenings`` is a record: read leniently, never able to add or remove a namespace."""

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            {"S": "not a map"},
            {"M": {NS: {"S": "not a map"}}},
            {"M": {NS: {"M": {}}}},
            {"M": {NS: {"M": {"name": {"N": "7"}}}}},
            {"M": {NS: {"M": {"name": {"S": "   "}}}}},
            {"L": []},
        ],
    )
    def test_anything_unreadable_is_no_name(self, raw: Any) -> None:
        control = {} if raw is None else {"namespaceOpenings": raw}
        assert _labels(control, (NS,)) == {}

    def test_a_name_recorded_for_a_namespace_that_is_not_open_is_not_carried(self) -> None:
        control = {"namespaceOpenings": {"M": {OTHER_NS: {"M": {"name": {"S": "finance"}}}}}}
        assert _labels(control, (NS,)) == {}

    def test_names_are_cut_to_a_length(self) -> None:
        control = {
            "namespacesSetBy": {"S": "console:sub-owner"},
            "namespaceOpenings": {
                "M": {NS: {"M": {"name": {"S": "n" * 500}, "description": {"S": "d" * 5000}, "by": {"S": "x"}}}}
            },
        }
        label = _labels(control, (NS,))[NS]
        assert (len(label["name"]), len(label["description"])) == (64, 300)
        assert "by" not in label

    @pytest.mark.parametrize(
        "last_writer",
        [None, {"S": "arn:aws-cn:sts::111122223333:assumed-role/Admin/operator"}, {"S": "Console:x"}, {"N": "1"}],
    )
    def test_names_recorded_in_the_console_are_not_used_after_a_change_by_another_way(self, last_writer) -> None:
        """The records are the console's. Once the open set was last written by anything else,
        none of them is known to describe a namespace as it was opened."""
        control = {"namespaceOpenings": {"M": {NS: {"M": {"name": {"S": "sales"}}}}}}
        if last_writer is not None:
            control["namespacesSetBy"] = last_writer
        assert _labels(control, (NS,)) == {}

    def test_after_an_operator_rewrote_the_list_the_namespace_is_listed_by_its_own_name(self, opened: _Opened) -> None:
        """Opened in the console under the name "sales"; an operator takes it out and puts it back.
        The record of the console opening is still in the item; the list does not use it."""
        _grant(opened, NS)
        opened.open(NS)
        assert opened.listed()[0]["name"] == "sales"
        for namespaces in ([OTHER_NS], [NS]):
            opened.client.update_item(
                TableName=opened.config.table_name,
                Key=CONTROL_KEY,
                UpdateExpression="SET namespaces = :n, namespacesSetBy = :by, namespacesSetAt = :at",
                ExpressionAttributeValues={
                    ":n": {"SS": namespaces},
                    ":by": {"S": "operator"},
                    ":at": {"N": "1767312000"},
                },
            )
        # The names are the namespace's own, not the console's record of the opening.
        assert opened.listed() == [
            {"namespaceId": NS, "name": "sales", "displayName": "Sales", "description": "Everything about sales"}
        ]
        # ... and the handler agrees with the runtime about the same item
        assert opened.change("PUT", NS)["openedVia"] == "OPERATOR"

    def test_a_record_cannot_open_a_namespace(self, opened: _Opened) -> None:
        """Names recorded for two namespaces, one of them open: the other is neither served nor listed."""
        _grant(opened, NS, OTHER_NS)
        opened.open(NS)
        opened.client.update_item(
            TableName=opened.config.table_name,
            Key=CONTROL_KEY,
            UpdateExpression="SET namespaceOpenings.#other = :record",
            ExpressionAttributeNames={"#other": OTHER_NS},
            ExpressionAttributeValues={
                ":record": {"M": {"by": {"S": "x"}, "at": {"N": "1"}, "name": {"S": "finance"}}}
            },
        )
        assert [entry["namespaceId"] for entry in opened.listed()] == [NS]
        is_error, text = opened.ask("query", {**QUERY, "namespaceId": OTHER_NS})
        assert is_error and NAMESPACE_NOT_OPEN_MESSAGE in text
