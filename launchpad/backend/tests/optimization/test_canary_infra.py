"""Target-based canary infra helpers: naming, versions, candidate
minting and named endpoints (CN: no per-canary gateway) — all with stubbed clients and
injected build/upload seams (no real pip / S3 / AWS)."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import app.optimization.canary_infra as infra
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec
from tests.conftest import ws_ctx

RUNTIME_ARN = (
    "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/runtime_x-abcdefghij"
)


class ConflictException(Exception):
    """Name-matched to service._is_conflict / infra._is_conflict."""


class ResourceNotFoundException(Exception):
    pass


def _workspace(monkeypatch, **resources):
    res = {
        "artifacts_bucket": "bkt",
        "execution_role_arn": "arn:role/exec",
        "gateway_role_arn": "arn:role/gw",
    }
    res.update(resources)
    return ws_ctx(res)


def _fake_pip(_cmd, **_kwargs):
    """Stands in for both subprocesses build_zip drives — the uv resolve, which
    must leave a lockfile at `-o`, and the pip install."""
    if "compile" in _cmd:
        Path(_cmd[_cmd.index("-o") + 1]).write_text(
            "probe-pkg==1.0.0 \\\n    --hash=sha256:" + "e" * 64 + "\n",
            encoding="utf-8",
        )
    return SimpleNamespace(returncode=0, stderr="")


# ─── naming helpers ──────────────────────────────────────────────────────────
def test_endpoint_naming_mirrors_default_forms():
    assert (
        infra.endpoint_log_group("res-1", "stable")
        == "/aws/bedrock-agentcore/runtimes/res-1-stable"
    )
    assert infra.endpoint_service_name("runtime_x", "treatment") == "runtime_x.treatment"


def test_current_version_stringifies():
    control = MagicMock()
    control.get_agent_runtime.return_value = {"agentRuntimeVersion": 5}
    assert infra.current_version(control, "rt-1") == "5"
    control.get_agent_runtime.assert_called_once_with(agentRuntimeId="rt-1")


# ─── candidate minting ───────────────────────────────────────────────────────
def test_mint_candidate_reads_version_from_update_and_leaves_ledger_untouched(
    monkeypatch, tmp_path
):
    workspace = _workspace(monkeypatch)
    db = SessionLocal()
    try:
        agent = Agent(
            workspace_id=DEFAULT_WORKSPACE_ID, name="mintme",
            method="zip_runtime",
            status="active",
            arn=RUNTIME_ARN,
            resource_id="mintme-abcdefghij",
            version="7",
            spec={"system_prompt": "orig", "method": "zip_runtime", "name": "mintme"},
        )
        db.add(agent)
        db.commit()
        agent_id = agent.id
    finally:
        db.close()

    control = MagicMock()
    control.get_agent_runtime.return_value = {
        "agentRuntimeVersion": "7",
        "status": "READY",
        "agentRuntimeArn": RUNTIME_ARN,
        "agentRuntimeName": "runtime_x",
    }
    control.update_agent_runtime.return_value = {
        "agentRuntimeVersion": "8",
        "status": "READY",
        "agentRuntimeArn": RUNTIME_ARN,
    }
    spec = AgentSpec(name="mintme", method="zip_runtime", system_prompt="edited prompt")
    uploads: list[tuple[str, str]] = []

    db2 = SessionLocal()
    try:
        v_current, v_candidate, s3_key = infra.mint_candidate_version(
            agent=db2.get(Agent, agent_id),
            edited_spec=spec,
            control_client=control,
            workspace=workspace,
            canary_id="can123",
            pip_runner=_fake_pip,
            uploader=lambda local, bucket, key: uploads.append((bucket, key)),
            build_root=tmp_path,
        )
    finally:
        db2.close()

    # v_candidate comes from the UpdateAgentRuntime response, not the GET
    assert (v_current, v_candidate) == ("7", "8")
    # the zip landed under a deterministic per-canary/role key the caller can
    # record — a retried mint overwrites it instead of orphaning a new object
    assert uploads == [("bkt", "agents/mintme/canary/can123-candidate.zip")]
    assert s3_key == "agents/mintme/canary/can123-candidate.zip"
    up_kwargs = control.update_agent_runtime.call_args.kwargs
    s3 = up_kwargs["agentRuntimeArtifact"]["codeConfiguration"]["code"]["s3"]
    assert s3 == {"bucket": "bkt", "prefix": uploads[0][1]}
    assert up_kwargs["roleArn"] == "arn:role/exec"
    # UpdateAgentRuntime detaches an omitted list — the candidate echoes the mounts
    assert up_kwargs["filesystemConfigurations"] == [
        {"sessionStorage": {"mountPath": "/mnt/workspace"}}
    ]

    # the ledger Agent row is never mutated — production stays on v_current
    db3 = SessionLocal()
    try:
        row = db3.get(Agent, agent_id)
        assert row.version == "7"
        assert row.status == "active"
        assert row.spec["system_prompt"] == "orig"
    finally:
        db3.close()


# ─── stable / treatment named endpoints ──────────────────────────────────────
def test_ensure_canary_endpoints_pins_and_waits_both():
    control = MagicMock()
    control.get_agent_runtime_endpoint.return_value = {"status": "READY"}
    out = infra.ensure_canary_endpoints(
        control_client=control,
        runtime_id="rt-1",
        v_current="7",
        v_candidate="8",
        stable_name="stable",
        treatment_name="treatment",
    )
    assert out == {"stable": "stable", "treatment": "treatment"}
    created = {
        c.kwargs["name"]: c.kwargs["agentRuntimeVersion"]
        for c in control.create_agent_runtime_endpoint.call_args_list
    }
    assert created == {"stable": "7", "treatment": "8"}
    waited = {
        c.kwargs["endpointName"]
        for c in control.get_agent_runtime_endpoint.call_args_list
    }
    assert waited == {"stable", "treatment"}


def test_ensure_canary_endpoints_adopts_on_conflict():
    control = MagicMock()
    control.create_agent_runtime_endpoint.side_effect = ConflictException("exists")
    control.get_agent_runtime_endpoint.return_value = {"status": "READY"}
    infra.ensure_canary_endpoints(
        control_client=control,
        runtime_id="rt-1",
        v_current="7",
        v_candidate="8",
        stable_name="stable",
        treatment_name="treatment",
    )
    updated = {
        c.kwargs["endpointName"]: c.kwargs["agentRuntimeVersion"]
        for c in control.update_agent_runtime_endpoint.call_args_list
    }
    assert updated == {"stable": "7", "treatment": "8"}


def test_promote_stable_endpoint_repoints_to_candidate():
    control = MagicMock()
    control.get_agent_runtime_endpoint.return_value = {"status": "READY", "liveVersion": "8"}
    infra.promote_stable_endpoint(
        control_client=control, runtime_id="rt-1", stable_name="stable", version="8"
    )
    kwargs = control.update_agent_runtime_endpoint.call_args.kwargs
    assert kwargs["endpointName"] == "stable"
    assert kwargs["agentRuntimeVersion"] == "8"


def test_delete_endpoint_quiet_swallows_not_found_but_reraises_real_errors():
    control = MagicMock()
    control.delete_agent_runtime_endpoint.side_effect = ResourceNotFoundException("gone")
    infra.delete_endpoint_quiet(control, runtime_id="rt-1", endpoint_name="treatment")

    control.delete_agent_runtime_endpoint.side_effect = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        infra.delete_endpoint_quiet(control, runtime_id="rt-1", endpoint_name="treatment")


# ─── qualifier passthrough on the shared target helper ───────────────────────


# ─── the DEFAULT endpoint ────────────────────────────────────────────────────
RECORDED_DEFAULT = (Path(__file__).parents[1] / "fixtures" / "seams" / "agentcore-runtime"
                    / "get_runtime_endpoint_default_ready.json")
#: the model's statuses after which DEFAULT will not get there — written out, not read from
#: the code under test
ENDPOINT_FAILURES = ("CREATE_FAILED", "DELETE_FAILED", "DELETING", "UPDATE_FAILED")


def _recorded() -> dict:
    """The DEFAULT endpoint as a real runtime answered it (settled, READY on version "7")."""
    return json.loads(RECORDED_DEFAULT.read_text(encoding="utf-8"))


def _default(*, status: str = "READY", live: str | None = "7", target: str | None = None,
             **extra) -> dict:
    """The recorded answer with other values. That an endpoint in the middle of an update
    carries a ``targetVersion`` is an assumption from the field's description — it was not
    recorded — and ``liveVersion`` is optional in the model."""
    answer = {**_recorded()["response_or_error"], "status": status, **extra}
    answer.pop("liveVersion")
    if live is not None:
        answer["liveVersion"] = live
    if target is not None:
        answer["targetVersion"] = target
    return answer


def _default_endpoint(states: list) -> MagicMock:
    """A control plane whose DEFAULT endpoint reads ``states`` in turn (the last one for
    every read after that); an exception among them is raised by that read."""
    reads = iter(states)
    last = states[-1]

    def read(**_request):
        answer = next(reads, last)
        if isinstance(answer, Exception):
            raise answer
        return answer

    control = MagicMock()
    control.get_agent_runtime_endpoint.side_effect = read
    return control


@pytest.fixture
def waiting(monkeypatch) -> list[float]:
    """The wait's clock and sleep, faked for every test of the wait: each read costs 100 s
    of a clock that ends after 50 reads, and the 51st sleep fails, so a wait that should
    have ended fails the test instead of spinning — on the real clock or without any.
    Returns the sleeps asked for."""
    slept: list[float] = []
    clock = iter(range(0, 5_000, 100))

    def sleep(seconds: float) -> None:
        assert len(slept) < 50, "the wait did not end"
        slept.append(seconds)

    monkeypatch.setattr(infra, "_sleep", sleep)
    monkeypatch.setattr(infra, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    return slept


def _client_error(code: str, operation: str = "GetAgentRuntimeEndpoint") -> Exception:
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": f"{code} for the test"}}, operation)


def test_the_recorded_default_endpoint_fits_the_sdk_model_and_the_wait():
    """The recorded answer against the SDK's own model of the operation, and the fields the
    wait depends on as the real service wrote them: a status of the model's enum, the live
    version as TEXT, the endpoint named DEFAULT — and, settled, no target version."""
    import botocore.session

    recorded = _recorded()
    answer = recorded["response_or_error"]
    output = botocore.session.get_session().get_service_model(
        "bedrock-agentcore-control").operation_model("GetAgentRuntimeEndpoint").output_shape
    assert set(answer) <= set(output.members), set(answer) - set(output.members)
    assert set(output.required_members) <= set(answer)
    assert answer["status"] in output.members["status"].enum
    assert recorded["request"]["endpointName"] == infra.DEFAULT_ENDPOINT == answer["name"]
    assert answer["status"] == "READY" and answer["liveVersion"] == "7"
    assert isinstance(answer["liveVersion"], str)
    assert "targetVersion" not in answer and "targetVersion" in recorded["absent_keys"]
    # the version UpdateAgentRuntime returns is the same text (GetAgentRuntime, same minute)
    assert recorded["runtime_at_the_same_time"]["agentRuntimeVersion"] == answer["liveVersion"]


@pytest.mark.parametrize("awaited", ["7", 7])  # the caller's version as text or as a number
def test_wait_default_serves_takes_the_recorded_answer_at_once(waiting, awaited):
    control = _default_endpoint([_recorded()["response_or_error"]])
    lines: list[str] = []
    seen = infra.wait_default_serves(control, runtime_id="rid", version=awaited,
                                     log=lines.append)
    assert control.get_agent_runtime_endpoint.call_args.kwargs == {
        "agentRuntimeId": "rid", "endpointName": "DEFAULT"}
    assert control.get_agent_runtime_endpoint.call_count == 1 and waiting == []
    assert lines == ["endpoint DEFAULT status: READY (version 7) — waiting for READY on version 7"]
    assert [(o["status"], o["live_version"], o["target_version"]) for o in seen] == [
        ("READY", "7", None)]
    assert seen[0]["seen_at"].endswith("+00:00")


def test_wait_default_serves_returns_once_default_is_ready_on_the_version(waiting):
    control = _default_endpoint([
        _default(live="2"),  # the update has not started: still the candidate, settled
        _default(status="UPDATING", live="2", target="7"),
        _default(status="UPDATING", live=None, target="7"),  # no live version: not a match
        _default(status="UPDATING", live="7", target="7"),  # on the version, not READY yet
        _default(live="7"),
    ])
    lines: list[str] = []
    seen = infra.wait_default_serves(control, runtime_id="rid", version="7", log=lines.append)
    assert control.get_agent_runtime_endpoint.call_count == 5 and waiting == [5.0] * 4
    assert lines == [
        "endpoint DEFAULT status: READY (version 2) — waiting for READY on version 7",
        "endpoint DEFAULT status: UPDATING (version 2, moving to 7) — waiting for READY "
        "on version 7",
        "endpoint DEFAULT status: UPDATING (no live version, moving to 7) — waiting for READY "
        "on version 7",
        "endpoint DEFAULT status: UPDATING (version 7) — waiting for READY on version 7",
        "endpoint DEFAULT status: READY (version 7) — waiting for READY on version 7",
    ]
    # the console words the line from these: which READY this is can be told apart
    assert [line.params for line in lines] == [
        {"status": "READY", "live_version": "2", "version": "7"},
        {"status": "UPDATING", "live_version": "2", "version": "7"},
        {"status": "UPDATING", "live_version": "—", "version": "7"},
        {"status": "UPDATING", "live_version": "7", "version": "7"},
        {"status": "READY", "live_version": "7", "version": "7"},
    ]
    assert {line.code for line in lines} == {"default_endpoint_status"}
    assert [(o["status"], o["live_version"], o["target_version"]) for o in seen] == [
        ("READY", "2", None), ("UPDATING", "2", "7"), ("UPDATING", None, "7"),
        ("UPDATING", "7", "7"), ("READY", "7", None)]


def test_wait_default_serves_reports_a_state_once_however_often_it_is_read(waiting):
    control = _default_endpoint([_default(status="UPDATING", live="2", target="7")] * 3
                                + [_default(live="7")])
    lines: list[str] = []
    seen = infra.wait_default_serves(control, runtime_id="rid", version="7", log=lines.append)
    assert control.get_agent_runtime_endpoint.call_count == 4
    assert len(lines) == 2 and len(seen) == 2


def test_wait_default_serves_does_not_take_ready_on_another_version_for_an_answer(waiting):
    control = _default_endpoint([_default(live="2")])
    with pytest.raises(TimeoutError,
                       match=r"is READY \(version 2\), not READY on version 7, after 300s"):
        infra.wait_default_serves(control, runtime_id="rid", version="7", timeout_s=300)
    # the deadline is the clock's: reads at 100 s, 200 s and 300 s after the start
    assert control.get_agent_runtime_endpoint.call_count == 3


def test_wait_default_serves_never_matches_a_missing_live_version(waiting):
    """`liveVersion` is optional in the service model: READY without it is not "on the
    version", whatever the version awaited is called."""
    control = _default_endpoint([_default(live=None)])
    with pytest.raises(TimeoutError, match=r"is READY \(no live version\)"):
        infra.wait_default_serves(control, runtime_id="rid", version="None", timeout_s=300)


def test_wait_default_serves_reads_once_even_without_time(waiting):
    control = _default_endpoint([_default(live="7")])
    infra.wait_default_serves(control, runtime_id="rid", version="7", timeout_s=0)
    assert control.get_agent_runtime_endpoint.call_count == 1


@pytest.mark.parametrize("status", ENDPOINT_FAILURES)
def test_wait_default_serves_raises_when_the_endpoint_will_not_get_there(waiting, status):
    control = _default_endpoint([
        _default(status="UPDATING", live="2", target="7"),
        _default(status=status, live="2", failureReason="image pull"),
    ])
    with pytest.raises(RuntimeError, match=f"DEFAULT on rid entered {status}: image pull"):
        infra.wait_default_serves(control, runtime_id="rid", version="7")
    assert control.get_agent_runtime_endpoint.call_count == 2


def test_wait_default_serves_waits_through_a_read_that_fails_for_a_while(waiting):
    """A throttled or failing read is not an answer about DEFAULT: failing the rollback on
    it would throw away a finished build. (The SDK has already retried by then.)"""
    from botocore.exceptions import EndpointConnectionError

    control = _default_endpoint([
        _client_error("ThrottlingException"), _client_error("InternalServerException"),
        ConnectionError("connection reset"),
        # how the SDK itself reports a connection it could not make
        EndpointConnectionError(endpoint_url="https://bedrock-agentcore-control.invalid"),
        _default(live="7")])
    lines: list[str] = []
    seen = infra.wait_default_serves(control, runtime_id="rid", version="7", log=lines.append)
    assert control.get_agent_runtime_endpoint.call_count == 5 and waiting == [5.0] * 4
    # each kind of failed read is said once, on the page and in what the wait returns
    assert [(o["status"], o.get("error"), o["live_version"]) for o in seen] == [
        ("ThrottlingException", "ThrottlingException", None),
        ("InternalServerException", "InternalServerException", None),
        ("ConnectionError", "ConnectionError", None),
        ("EndpointConnectionError", "EndpointConnectionError", None), ("READY", None, "7")]
    assert lines[0] == ("endpoint DEFAULT could not be read (ThrottlingException) — waiting "
                        "for READY on version 7")
    assert lines[0].params == {"status": "ThrottlingException", "live_version": "—",
                               "version": "7"}
    assert len(lines) == 5


def test_wait_default_serves_times_out_on_a_read_that_never_answers(waiting):
    control = _default_endpoint([_default(status="UPDATING", live="2", target="7"),
                                 _client_error("ThrottlingException")])
    seen: list[dict] = []
    with pytest.raises(TimeoutError, match=r"could not be read \(ThrottlingException\) and "
                                           r"was not seen READY on version 7 after 300s"):
        infra.wait_default_serves(control, runtime_id="rid", version="7", timeout_s=300,
                                  observed=seen)
    assert control.get_agent_runtime_endpoint.call_count == 3
    # the caller's list holds what a failed wait saw: the return value never arrives
    assert [(o["status"], o["live_version"], o["target_version"]) for o in seen] == [
        ("UPDATING", "2", "7"), ("ThrottlingException", None, None)]


@pytest.mark.parametrize("error", [TypeError("a bug, not an answer about DEFAULT"),
                                   FileNotFoundError("not the network either")])
def test_wait_default_serves_does_not_catch_what_is_not_the_sdks_or_the_networks(waiting, error):
    control = _default_endpoint([error])
    with pytest.raises(type(error)):
        infra.wait_default_serves(control, runtime_id="rid", version="7")
    assert control.get_agent_runtime_endpoint.call_count == 1 and waiting == []


def _sdk_error(name: str) -> Exception:
    """An error the SDK raises before any request leaves (no AWS error code)."""
    from botocore import exceptions

    if name == "ParamValidationError":
        return exceptions.ParamValidationError(report="agentRuntimeId does not match")
    return exceptions.NoCredentialsError()


@pytest.mark.parametrize("error", [
    _client_error("ResourceNotFoundException"), _client_error("AccessDeniedException"),
    _client_error("AccessDenied"), _client_error("ValidationException"),
    _sdk_error("ParamValidationError"), _sdk_error("NoCredentialsError"),
], ids=lambda e: infra._error_name(e))
def test_wait_default_serves_does_not_wait_on_a_read_error_that_is_an_answer(waiting, error):
    """The runtime or its endpoint is gone, the role may not read it or has no credentials,
    the request is wrong: ten minutes of retries would not change that."""
    control = _default_endpoint([error])
    with pytest.raises(type(error)) as raised:
        infra.wait_default_serves(control, runtime_id="rid", version="7")
    assert raised.value is error
    assert control.get_agent_runtime_endpoint.call_count == 1 and waiting == []


def test_the_waits_statuses_are_the_service_models():
    """Every status the wait names exists in the SDK's own model of the endpoint, and the
    model has no status the wait would not know what to do with."""
    import botocore.session

    model = botocore.session.get_session().get_service_model("bedrock-agentcore-control")
    output = model.operation_model("GetAgentRuntimeEndpoint").output_shape
    statuses = set(output.members["status"].enum)
    assert infra.DEFAULT_ENDPOINT_FAILURES == set(ENDPOINT_FAILURES)
    assert statuses - set(ENDPOINT_FAILURES) == {"READY", "CREATING", "UPDATING"}, (
        "the SDK's model of an endpoint's status changed (an SDK upgrade?): decide for each "
        "new status whether `wait_default_serves` waits through it or fails on it")
    assert {"status", "liveVersion", "targetVersion", "failureReason", "name"} <= set(
        output.members)
    assert "status" in output.required_members
    assert not {"liveVersion", "targetVersion"} & set(output.required_members)
    assert output.members["liveVersion"].type_name == "string"
    request = model.operation_model("GetAgentRuntimeEndpoint").input_shape
    assert set(request.required_members) == {"agentRuntimeId", "endpointName"}
    errors = {e.name for e in model.operation_model("GetAgentRuntimeEndpoint").error_shapes}
    # the operation's own modelled errors among the ones that are an answer; the rest of the
    # set are an older name, a bare code and two errors the SDK raises before any request
    assert infra.DEFAULT_READ_FAILURES & errors == {
        "ResourceNotFoundException", "AccessDeniedException", "ValidationException"}
    assert infra.DEFAULT_READ_FAILURES - errors == {
        "NotFoundException", "AccessDenied", "ParamValidationError", "NoCredentialsError"}
    waited_through = errors - infra.DEFAULT_READ_FAILURES
    assert {"ThrottlingException", "InternalServerException"} <= waited_through
