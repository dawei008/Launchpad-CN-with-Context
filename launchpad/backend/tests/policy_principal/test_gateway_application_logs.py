"""A gateway whose application logs AgentCore delivers records the asking person's data
token (docs/cn/interfaces/coa-delegation.md §7): the delivery is recognised by the check,
the attach step and the gateway's page; a state that could not be read is said to be
unconfirmed, never "none"; a gateway without a delivery is told nothing.

The reader runs against a logs client with the two list operations' shapes; the check, the
attach step and the page run over the harness of ``test_coa_interceptor_attach``.
"""

# ruff: noqa: F811 — fixtures imported by name are test parameters below
from __future__ import annotations

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.services import gateway_log_delivery as gld
from app.services import policy_engines, policy_gateway_state
from tests.graph.test_graph_policy_principal import (  # noqa: F401 — fixtures by name
    GW_A,
    GW_A_ARN,
    GW_B_ARN,
    cas,
    compiler,
    engine,
    engines,
    gateway,
    kms,
    s3,
    seams,
)
from tests.policy_principal.test_coa_interceptor_attach import (  # noqa: F401
    RUNTIME_ARN,
    _attach,
    _script,
    _seal_objects,
    _verify,
    _with_coa_target,
    whole,
)

WS = DEFAULT_WORKSPACE_ID
DESTINATION = "arn:aws-cn:logs:cn-northwest-1:111122223333:delivery-destination:gw-logs-dest"


class Refused(Exception):
    """An AWS refusal as botocore raises it: a code, and a text that names resources."""

    def __init__(self, code: str = "AccessDeniedException") -> None:
        super().__init__(f"not authorized to perform logs:DescribeDeliverySources on {GW_A_ARN}")
        self.response = {"Error": {"Code": code, "Message": str(self)}}


class Logs:
    """CloudWatch Logs' two list operations over what a test says is configured. Every call
    is recorded: the reader must issue nothing else."""

    def __init__(self, sources=(), deliveries=(), *, page_size: int = 50,
                 fail: dict[str, Exception] | None = None) -> None:
        self.sources, self.deliveries = list(sources), list(deliveries)
        self.page_size, self.fail, self.calls = page_size, fail or {}, []

    def _page(self, operation: str, key: str, rows: list, token: str | None) -> dict:
        self.calls.append(operation)
        if operation in self.fail:
            raise self.fail[operation]
        start = int(token or 0)
        page = {key: rows[start:start + self.page_size]}
        if start + self.page_size < len(rows):
            page["nextToken"] = str(start + self.page_size)
        return page

    def describe_delivery_sources(self, *, nextToken=None):  # noqa: N803
        return self._page("describe_delivery_sources", "deliverySources", self.sources,
                          nextToken)

    def describe_deliveries(self, *, nextToken=None):  # noqa: N803
        return self._page("describe_deliveries", "deliveries", self.deliveries, nextToken)


def source(name: str, arn: str, log_type: str = "APPLICATION_LOGS") -> dict:
    return {"name": name, "resourceArns": [arn], "service": "bedrock-agentcore",
            "logType": log_type}


def delivery(name: str, kind: str = "CWL", ident: str = "d-1") -> dict:
    return {"id": ident, "deliverySourceName": name, "deliveryDestinationType": kind,
            "deliveryDestinationArn": DESTINATION}


def delivered(*, to: str = GW_A_ARN) -> Logs:
    """A delivery of the application logs of ``to``, beside sources that record no token."""
    return Logs(
        [source("gw-traces", GW_A_ARN, "TRACES"), source("other-gw-logs", GW_B_ARN),
         source("gw-logs", to)],
        [delivery("gw-traces", "XRAY", "d-0"), delivery("gw-logs")])


@pytest.fixture
def logs(monkeypatch):
    """Put a logs client behind the reader for the rest of a test."""
    def use(client: Logs) -> Logs:
        monkeypatch.setattr(gld, "_logs_client", lambda _ctx: client)
        return client
    return use


def _read(client: Logs, **resources: str) -> dict:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gld, "_logs_client", lambda _ctx: client)
        return gld.read(object(), resources or {gld.GATEWAY: GW_A_ARN})


# ─── the reader ────────────────────────────────────────────────────────────────


def test_a_delivery_of_the_gateways_application_logs_is_recognised():
    client = delivered()
    answer = _read(client)
    assert answer == {"state": "on", "reason": None, "deliveries": [{
        "resource": "gateway", "id": "d-1", "source": "gw-logs",
        "destination_type": "CWL", "destination": "gw-logs-dest"}]}
    assert client.calls == ["describe_delivery_sources", "describe_deliveries"]


@pytest.mark.parametrize("client", [
    Logs(),
    Logs([source("gw-traces", GW_A_ARN, "TRACES")], [delivery("gw-traces", "XRAY")]),
    Logs([source("other-gw-logs", GW_B_ARN)], [delivery("other-gw-logs")]),
    # a source nothing is delivered from records nothing
    Logs([source("gw-logs", GW_A_ARN)], []),
    # … and neither does a gateway whose id only begins like this one's
    Logs([source("longer", GW_A_ARN + "x")], [delivery("longer")]),
], ids=["nothing", "traces-only", "another-gateway", "source-without-delivery", "prefix"])
def test_a_gateway_without_such_a_delivery_is_reported_off(client):
    assert _read(client) == {"state": "off", "reason": None, "deliveries": []}


@pytest.mark.parametrize("operation", ["describe_delivery_sources", "describe_deliveries"])
def test_a_read_that_is_refused_is_unknown_never_off(operation):
    client = delivered()
    client.fail[operation] = Refused()
    answer = _read(client)
    assert answer["state"] == "unknown" and answer["deliveries"] == []
    # the class and the AWS code — not the text, which names resources
    assert answer["reason"] == "Refused: AccessDeniedException"
    assert GW_A_ARN not in repr(answer)


def test_an_interface_that_is_not_there_or_never_ends_is_unknown():
    assert _read(object())["state"] == "unknown"  # no such operation on the client

    class Endless(Logs):
        def describe_delivery_sources(self, *, nextToken=None):  # noqa: N803
            self.calls.append("describe_delivery_sources")
            return {"deliverySources": [], "nextToken": "again"}

    client = Endless()
    answer = _read(client)
    assert answer["state"] == "unknown" and answer["reason"] == "RuntimeError"
    assert len(client.calls) == gld._MAX_PAGES


def test_every_page_is_read():
    filler = [source(f"s{i}", GW_B_ARN) for i in range(7)]
    client = Logs([*filler, source("gw-logs", GW_A_ARN)],
                  [*(delivery(f"s{i}", ident=f"x{i}") for i in range(7)), delivery("gw-logs")],
                  page_size=3)
    assert [row["id"] for row in _read(client)["deliveries"]] == ["d-1"]
    assert client.calls == ["describe_delivery_sources"] * 3 + ["describe_deliveries"] * 3


def test_the_data_services_runtime_is_watched_like_the_gateway():
    """AgentCore documents the request payload in a runtime's application logs; a source may
    name the runtime or an endpoint of it."""
    for arn in (RUNTIME_ARN, RUNTIME_ARN + "/runtime-endpoint/DEFAULT"):
        answer = _read(delivered(to=arn), gateway=GW_A_ARN, data_runtime=RUNTIME_ARN)
        assert [row["resource"] for row in answer["deliveries"]] == ["data_runtime"]
    both = Logs([source("gw-logs", GW_A_ARN), source("rt-logs", RUNTIME_ARN)],
                [delivery("gw-logs", "S3", "d-1"), delivery("rt-logs", "FH", "d-2")])
    answer = _read(both, gateway=GW_A_ARN, data_runtime=RUNTIME_ARN)
    assert gld.summary(answer) == {"state": "on", "resources": ["data_runtime", "gateway"],
                                   "destination_types": ["FH", "S3"]}


# ─── the check ─────────────────────────────────────────────────────────────────


def test_the_check_finds_a_gateway_whose_application_logs_are_delivered(whole, logs):
    client = logs(delivered())
    before = dict(whole["store"].objects)
    report = _verify(RUNTIME_ARN)
    assert report["ok"] is False and report["application_logs"]["state"] == "on"
    (problem,) = report["problems"]
    assert "the gateway → CWL destination 'gw-logs-dest'" in problem
    assert "the asking person's data token" in problem
    assert "delete-delivery --id" in problem and "delete-delivery-source --name" in problem
    assert report["unconfirmed"] == []
    # read-only: two list calls, nothing written anywhere
    assert client.calls == ["describe_delivery_sources", "describe_deliveries"]
    assert whole["store"].objects == before and len(whole["control"].updates) == 1


def test_the_check_watches_the_runtime_behind_the_data_target(whole, logs):
    logs(delivered(to=RUNTIME_ARN))
    report = _verify()
    assert report["ok"] is False
    assert "the data service's runtime → CWL" in report["problems"][0]


def test_the_check_says_unconfirmed_when_it_cannot_read_and_does_not_fail(whole, logs):
    logs(Logs(fail={"describe_delivery_sources": Refused()}))
    report = _verify(RUNTIME_ARN)
    assert report["ok"] is True and report["problems"] == []
    assert report["application_logs"]["state"] == "unknown"
    (line,) = report["unconfirmed"]
    assert "could NOT be confirmed (Refused: AccessDeniedException)" in line
    assert "not “no delivery”" in line and "describe-delivery-sources" in line


def test_the_check_says_nothing_about_a_gateway_without_a_delivery(whole, logs):
    logs(Logs([source("gw-traces", GW_A_ARN, "TRACES")], [delivery("gw-traces", "XRAY")]))
    report = _verify(RUNTIME_ARN)
    assert report["ok"] is True and report["problems"] == [] and report["unconfirmed"] == []
    assert report["application_logs"] == {"state": "off", "reason": None, "deliveries": []}


def test_the_command_exits_1_on_a_delivery_and_0_with_a_line_when_unconfirmed(
        whole, logs, capsys):
    mod = _script()
    logs(delivered())
    assert mod._verify(GW_A, RUNTIME_ARN) == 1
    assert "NOT WHOLE: AgentCore delivers application logs" in capsys.readouterr().err
    logs(Logs(fail={"describe_delivery_sources": Refused()}))
    assert mod._verify(GW_A, RUNTIME_ARN) == 0
    err = capsys.readouterr().err
    assert "NOT CONFIRMED: whether AgentCore delivers application logs" in err
    assert "NOT WHOLE" not in err
    logs(Logs())
    assert mod._verify(GW_A, RUNTIME_ARN) == 0
    # nothing about the logs; the one line left is about the data service's key, which this
    # gateway was not given (tests/coa_delegation/test_data_seal_attach.py)
    err = capsys.readouterr().err
    assert "NOT WHOLE" not in err and "NOT CONFIRMED" not in err
    assert err.splitlines() == [line for line in err.splitlines()
                                if line.startswith("NOT SEALED FOR THE DATA SERVICE: ")]


# ─── the attach step ───────────────────────────────────────────────────────────


def _ledger_attached() -> bool:
    with SessionLocal() as db:
        return policy_gateway_state.gateway_interceptor_attached(db, GW_A)


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_the_attach_step_refuses_a_gateway_whose_application_logs_are_delivered(
        seams, logs, apply):
    """Attaching is what puts a person's token on the gateway's calls: refused before a
    key, a bundle or the gateway is touched — and the dry run says so first."""
    control, store = seams["control"], seams["cas"]
    logs(delivered())
    before = dict(store.objects)
    with pytest.raises(AppError) as refused:
        _attach(apply=apply)
    assert refused.value.code == "gateway.coa_interceptor_not_ready"
    assert "the asking person's data token" in refused.value.message
    assert "this step changed nothing" in refused.value.message
    assert control.updates == [] and store.objects == before and not _ledger_attached()


def test_the_attach_step_goes_on_and_says_unconfirmed_when_it_cannot_read(seams, logs):
    """A refused read is not a reason to stop an environment whose logs are off."""
    logs(Logs(fail={"describe_delivery_sources": Refused()}))
    lines: list[str] = []
    report = _attach(apply=True, lines=lines)
    assert report["action"] == "updated" and _ledger_attached()
    assert report["application_logs"]["state"] == "unknown"
    assert sum("could NOT be confirmed" in line for line in lines) == 1


def test_the_attach_step_says_nothing_of_logs_on_a_gateway_without_a_delivery(seams, logs):
    logs(Logs())
    lines: list[str] = []
    report = _attach(apply=True, lines=lines)
    assert report["action"] == "updated" and report["application_logs"]["state"] == "off"
    assert not any("confirmed" in line or "application logs" in line for line in lines)


def test_the_attach_step_watches_the_runtime_once_the_data_target_is_wired(
        seams, logs, monkeypatch):
    _with_coa_target(seams["control"], monkeypatch)
    logs(delivered(to=RUNTIME_ARN))
    with pytest.raises(AppError) as refused:
        _attach(apply=True)
    assert "the data service's runtime" in refused.value.message
    assert not _ledger_attached() and not _seal_objects(seams["cas"])


# ─── the gateway's page ────────────────────────────────────────────────────────


def _page() -> dict:
    with SessionLocal() as db:
        return policy_engines.attachment_view(db, GW_A, workspace_id=WS)["data_identity"]


def test_the_gateways_page_is_told_the_state_and_no_name(seams, logs, monkeypatch):
    # a gateway without the data target carries no person's token: nothing is read for it
    client = logs(delivered())
    assert "application_logs" not in _page() and client.calls == []
    _with_coa_target(seams["control"], monkeypatch)
    view = _page()["application_logs"]
    assert view == {"state": "on", "resources": ["gateway"], "destination_types": ["CWL"]}
    logs(Logs(fail={"describe_deliveries": Refused()}))
    # the sources are read first: a delivery is asked for only where a source names the
    # gateway, so this read is refused at the second call
    assert _page()["application_logs"]["state"] == "off"
    logs(Logs([source("gw-logs", GW_A_ARN)], fail={"describe_deliveries": Refused()}))
    assert _page()["application_logs"] == {"state": "unknown", "resources": [],
                                           "destination_types": []}
    logs(Logs())
    assert _page()["application_logs"] == {"state": "off", "resources": [],
                                           "destination_types": []}


def test_the_suite_reads_no_real_log_configuration(seams, monkeypatch):
    """Without a test's own client the reader answers "off" from the suite's stand-in."""
    _with_coa_target(seams["control"], monkeypatch)
    assert _page()["application_logs"]["state"] == "off"


def test_the_console_hosts_role_may_issue_the_two_reads():
    """The check runs as the console host's role: were the two list actions not among its
    statements, every check on a host would say "not confirmed"."""
    from tests.consistency import iam_policy_eval as ev
    from tests.consistency import test_workspace_permissions as host

    statements = host._statements()
    for action in ("logs:DescribeDeliverySources", "logs:DescribeDeliveries"):
        verdict = ev.evaluate(statements, action, "*")
        assert verdict.allowed, f"{action}: {verdict.text}"
