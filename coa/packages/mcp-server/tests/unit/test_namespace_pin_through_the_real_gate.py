# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""More tests of the namespace pin.

Two groups.

``TestEveryToolThroughTheRealGate`` joins the two halves the existing suites test apart: the
six service tools (``ServiceTools._run``) over the REAL ``CallGate``, against a table that
answers what a failing or tampered control item answers. The existing tool tests use a stub
gate, and the existing gate tests never go through a tool; a tool that stopped asking the gate
would be caught only by an assertion on the source text.

``TestWhileThePinPointsElsewhere`` records what the pin means for a call made for a USER: it
is the only thing between that user's own grants and this endpoint. It matters to anything
that repoints the pin at a real namespace, as ``coa-wiring check-pin`` does for the length
of its check.
"""

from __future__ import annotations

from typing import Any

import pytest
import structlog
from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError
from coa_mcp.service_mode import CallGate
from coa_mcp.service_tools import TOOL_NAMES, ServiceFastMCP, register_service_tools
from mcp.server.fastmcp.exceptions import ToolError

from tests.unit.test_end_user_identity import (
    OTHER_NS as USER_OTHER_NS,
)
from tests.unit.test_end_user_identity import (
    QUERY,
    _meta,
    deployment,  # noqa: F401 - fixture
    idp,  # noqa: F401 - fixture
)
from tests.unit.test_service_tools import MINIMAL, NS, OTHER_NS, PRINCIPAL, _config, a_user

pytestmark = pytest.mark.unit

RUNTIME_ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/coa_dev_mcp_svc_launchpad-AbCd123456"
SERVING = {
    "pk": {"S": f"SERVICE#{PRINCIPAL}"},
    "sk": {"S": "CONTROL"},
    "enabled": {"BOOL": True},
    "verifiedRuntimeArn": {"S": RUNTIME_ARN},
}


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "GetItem")


class _Table:
    """A DynamoDB client that answers ``get_item`` with ``answer`` (an item, ``None``, or an error to raise)."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.reads: list[dict] = []
        self.writes: list[dict] = []

    def get_item(self, **kwargs: Any) -> dict:
        self.reads.append(kwargs)
        if isinstance(self.answer, Exception):
            raise self.answer
        return {} if self.answer is None else {"Item": self.answer}

    def update_item(self, **kwargs: Any) -> dict:
        self.writes.append(kwargs)
        return {}


class _Ssm:
    def get_parameter(self, Name: str) -> dict:  # noqa: N803, ARG002 - boto3's name
        return {"Parameter": {"Value": RUNTIME_ARN}}


class _RealGateHarness:
    """The six service tools over recording stock tools and the real gate."""

    def __init__(self, answer: Any) -> None:
        self.config = _config()
        self.table = _Table(answer)
        self.stock_calls: list[tuple[str, dict]] = []
        self.tokens = 0
        self.mcp = ServiceFastMCP(self.config, name="coa", stateless_http=True)
        for name in TOOL_NAMES:
            self.mcp.add_tool(self._stock(name), name=name)
        register_service_tools(
            self.mcp,
            self.config,
            stock={name: self._stock(name) for name in TOOL_NAMES},
            gate=CallGate(self.config, self.table, ssm_client=_Ssm(), sleep=lambda _: None),
            verifier=self,  # type: ignore[arg-type]
        )

    def identify(self, meta: Any, *, sealed_only: bool = False) -> Any:
        """Stands for the verifier (every call is a verified user's; there is no service token to
        warm). ``tokens`` counts how often a call got as far as asking whose it is."""
        self.tokens += 1
        return a_user(meta)

    def _stock(self, name: str) -> Any:
        async def stock(ctx: Any, **arguments: Any) -> str:  # noqa: ARG001
            self.stock_calls.append((name, arguments))
            return "{}"

        return stock


# What the table may answer instead of a control item that names the pin, and the reason on the audit line.
NOT_SERVING: list[tuple[str, Any, str]] = [
    ("no item", None, "disabled"),
    ("not enabled", {**SERVING, "enabled": {"BOOL": False}, "namespaces": {"SS": [NS]}}, "disabled"),
    ("no pin", SERVING, "no_namespace_pin"),
    ("pin is a string", {**SERVING, "namespaces": {"S": NS}}, "bad_namespace_pin"),
    ("pin is a list", {**SERVING, "namespaces": {"L": [{"S": NS}]}}, "bad_namespace_pin"),
    ("pin is a wildcard", {**SERVING, "namespaces": {"SS": ["*"]}}, "bad_namespace_pin"),
    ("pin has an extra type", {**SERVING, "namespaces": {"SS": [NS], "S": NS}}, "bad_namespace_pin"),
    ("pin is empty", {**SERVING, "namespaces": {"SS": []}}, "bad_namespace_pin"),
    ("pin is null", {**SERVING, "namespaces": {"NULL": True}}, "bad_namespace_pin"),
    ("throttled", _client_error("ProvisionedThroughputExceededException"), "limiter_unavailable"),
    ("access denied", _client_error("AccessDeniedException"), "limiter_unavailable"),
    ("read timeout", ReadTimeoutError(endpoint_url="https://dynamodb"), "limiter_unavailable"),
    ("connect timeout", ConnectTimeoutError(endpoint_url="https://dynamodb"), "limiter_unavailable"),
]


class TestEveryToolThroughTheRealGate:
    @pytest.mark.parametrize("tool", TOOL_NAMES)
    @pytest.mark.parametrize(
        ("answer", "reason"), [(a, r) for _, a, r in NOT_SERVING], ids=[n for n, _, _ in NOT_SERVING]
    )
    @pytest.mark.parametrize("requested", [None, NS, OTHER_NS])
    async def test_a_control_item_that_does_not_say_which_namespace_refuses_every_tool(
        self, tool: str, answer: Any, reason: str, requested: str | None
    ) -> None:
        harness = _RealGateHarness(answer)
        arguments = dict(MINIMAL[tool]) if requested is None else {**MINIMAL[tool], "namespaceId": requested}
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError):
            await harness.mcp.call_tool(tool, arguments)
        assert harness.stock_calls == []
        assert harness.tokens == 0
        assert harness.table.writes == []  # refused before it is counted
        lines = [entry for entry in logs if entry["event"] == "mcp_service_call"]
        assert [(line["tool"], line["outcome"], line["reason"]) for line in lines] == [(tool, "refused", reason)]
        assert all(read["ConsistentRead"] is True for read in harness.table.reads)

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    async def test_an_error_nobody_expected_in_the_read_serves_nothing_either(self, tool: str) -> None:
        """Not a ``ClientError`` and not a ``BotoCoreError``: the call fails, it is not carried out."""
        harness = _RealGateHarness(RuntimeError("unexpected"))
        with pytest.raises(ToolError):
            await harness.mcp.call_tool(tool, dict(MINIMAL[tool]))
        assert harness.stock_calls == []
        assert harness.table.writes == []

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    async def test_each_call_reads_the_item_once_and_is_carried_out_in_the_namespace_that_read_named(
        self, tool: str
    ) -> None:
        harness = _RealGateHarness({**SERVING, "namespaces": {"SS": [NS]}})
        await harness.mcp.call_tool(tool, dict(MINIMAL[tool]))
        assert len(harness.table.reads) == 1
        # The pin changes while nothing is in flight: the next call reads again, and only once.
        harness.table.answer = {**SERVING, "namespaces": {"SS": [OTHER_NS]}}
        await harness.mcp.call_tool(tool, dict(MINIMAL[tool]))
        assert len(harness.table.reads) == 2
        assert [call[1]["namespaceId"] for call in harness.stock_calls] == [NS, OTHER_NS]
        with pytest.raises(ToolError, match="does not serve the requested namespace"):
            await harness.mcp.call_tool(tool, {**MINIMAL[tool], "namespaceId": NS})
        assert len(harness.stock_calls) == 2


class TestWhileThePinPointsElsewhere:
    """``check-pin`` (integration/scripts/coa_wiring/steps.py) repoints the pin at a second, real namespace.

    That state is safe as far as the SERVICE PRINCIPAL goes: it holds no grant there. A call
    made for a user is decided by the user's own grant, and an administrator's global role
    counts in every namespace: for them the pin is the only lock.
    """

    def test_an_administrator_who_names_no_namespace_is_served_from_wherever_the_pin_points(
        self,
        deployment: Any,  # noqa: F811
    ) -> None:
        deployment.grants = {"group:Admin": {"global_roles": ["platform-admin"]}}
        admin = _meta(deployment.idp.delegated_token(groups=["Admin"]))
        # The state check-pin leaves between its second write and its restore (and for good,
        # when the restore fails or the process is stopped): the pin names the other namespace.
        deployment.gate.namespaces = (USER_OTHER_NS,)
        with structlog.testing.capture_logs() as logs:
            is_error, text = deployment.call("query", QUERY, admin)  # as the gateway target calls: no namespaceId
        assert not is_error, text
        assert deployment.serve.calls[-1]["payload"]["namespace"] == USER_OTHER_NS
        (line,) = [entry for entry in logs if entry["event"] == "mcp_service_call"]
        assert (line["outcome"], line["identity"], line["namespace"]) == ("ok", "user", USER_OTHER_NS)

    def test_so_is_a_member_who_holds_a_grant_of_their_own_there(self, deployment: Any) -> None:  # noqa: F811
        from tests.unit.test_end_user_identity import EMAIL

        deployment.grants = {
            f"email:{EMAIL}": {"resource_roles": [{"role": "data-analyst", "resourceUID": USER_OTHER_NS}]}
        }
        deployment.gate.namespaces = (USER_OTHER_NS,)
        is_error, text = deployment.call("query", QUERY, _meta(deployment.idp.delegated_token()))
        assert not is_error, text
        assert deployment.serve.calls[-1]["payload"]["namespace"] == USER_OTHER_NS


# ── What the gate holds beyond the pin itself ────────────────────────────────────────────────


class TestTheGatesOwnClients:
    """``_GATE_CLIENT_CONFIG``: the table and the parameter are asked with short time-outs, and a time-out refuses."""

    def test_the_configuration_is_two_seconds_to_connect_three_to_read_and_one_retry(self) -> None:
        from coa_mcp import service_mode

        config = service_mode._GATE_CLIENT_CONFIG  # noqa: SLF001
        assert (config.connect_timeout, config.read_timeout) == (2, 3)
        assert config.retries == {"mode": "standard", "max_attempts": 2}

    def test_the_clients_the_gate_builds_itself_are_built_with_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_mcp import service_mode

        built: list[tuple[str, Any]] = []

        class _Client(_Table):
            def get_parameter(self, Name: str) -> dict:  # noqa: N803, ARG002 - boto3's name
                return {"Parameter": {"Value": RUNTIME_ARN}}

        def client(service: str, **kwargs: Any) -> Any:
            built.append((service, kwargs.get("config")))
            return _Client({**SERVING, "namespaces": {"SS": [NS]}})

        monkeypatch.setattr(service_mode.boto3, "client", client)
        assert CallGate(_config()).control().namespaces == (NS,)
        assert built == [
            ("dynamodb", service_mode._GATE_CLIENT_CONFIG),  # noqa: SLF001
            ("ssm", service_mode._GATE_CLIENT_CONFIG),  # noqa: SLF001
        ]

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    @pytest.mark.parametrize("where", ["control", "minute", "day"])
    async def test_a_time_out_at_any_step_of_the_gate_refuses_the_call(self, tool: str, where: str) -> None:
        """Shorter time-outs mean more of them: each one must still end in a refusal, never in a call carried out."""
        harness = _RealGateHarness({**SERVING, "namespaces": {"SS": [NS]}})
        timeout = ReadTimeoutError(endpoint_url="https://dynamodb")
        if where == "control":
            harness.table.answer = timeout
        else:
            nth = {"minute": 1, "day": 2}[where]

            def update_item(**kwargs: Any) -> dict:
                harness.table.writes.append(kwargs)
                if len(harness.table.writes) == nth:
                    raise timeout
                return {}

            harness.table.update_item = update_item  # type: ignore[method-assign]
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError):
            await harness.mcp.call_tool(tool, dict(MINIMAL[tool]))
        assert harness.stock_calls == []
        assert harness.tokens == 0
        (line,) = [entry for entry in logs if entry["event"] == "mcp_service_call"]
        assert (line["outcome"], line["reason"]) == ("refused", "limiter_unavailable")

    async def test_a_time_out_reading_the_deployed_runtime_refuses_too(self) -> None:
        class _SlowSsm:
            def get_parameter(self, Name: str) -> dict:  # noqa: N803, ARG002 - boto3's name
                raise ReadTimeoutError(endpoint_url="https://ssm")

        config = _config()
        table = _Table({**SERVING, "namespaces": {"SS": [NS]}})
        gate = CallGate(config, table, ssm_client=_SlowSsm(), sleep=lambda _: None)
        with pytest.raises(Exception, match="temporarily unavailable"):
            gate.control()
        assert table.writes == []


class TestTheLineAboutAChangedPin:
    """``service_namespace_pin_changed``: a record. What is kept for it is not a cache and decides nothing."""

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    async def test_through_a_tool_the_call_follows_the_item_and_the_line_says_from_what_to_what(
        self, tool: str
    ) -> None:
        harness = _RealGateHarness({**SERVING, "namespaces": {"SS": [NS]}})
        await harness.mcp.call_tool(tool, dict(MINIMAL[tool]))
        harness.table.answer = {**SERVING, "namespaces": {"SS": [OTHER_NS]}}
        with structlog.testing.capture_logs() as logs:
            await harness.mcp.call_tool(tool, dict(MINIMAL[tool]))
        (changed,) = [entry for entry in logs if entry["event"] == "service_namespace_pin_changed"]
        # Ids and the principal, which the audit line carries anyway; nothing of the request, nothing of a user.
        assert changed == {
            "event": "service_namespace_pin_changed",
            "log_level": "warning",
            "principal": PRINCIPAL,
            "previous": [NS],
            "current": [OTHER_NS],
        }
        assert [call[1]["namespaceId"] for call in harness.stock_calls] == [NS, OTHER_NS]
        # The table goes away: the pin this process remembers for its log line serves nothing.
        harness.table.answer = ReadTimeoutError(endpoint_url="https://dynamodb")
        with pytest.raises(ToolError):
            await harness.mcp.call_tool(tool, dict(MINIMAL[tool]))
        harness.table.answer = SERVING  # the pin taken away
        with pytest.raises(ToolError, match="serves no namespace"):
            await harness.mcp.call_tool(tool, {**MINIMAL[tool], "namespaceId": OTHER_NS})
        assert len(harness.stock_calls) == 2

    def test_a_process_that_reads_one_pin_only_never_writes_the_line(self) -> None:
        """The limit of this record: a change shows only in a process that outlives it.

        Where every call is a session of its own (a gateway without MCP sessions; the service runtime
        ends an idle session after 60 s), each process reads the pin once or a few times and has
        nothing to compare with. The pin a call was served under is still on its audit line (``namespace``).
        """
        with structlog.testing.capture_logs() as logs:
            for pin in ([NS], [OTHER_NS], [NS, OTHER_NS]):  # three processes, one after another
                table = _Table({**SERVING, "namespaces": {"SS": pin}})
                gate = CallGate(_config(), table, ssm_client=_Ssm(), sleep=lambda _: None)
                assert gate.control().namespaces == tuple(sorted(pin))
        assert logs == []
