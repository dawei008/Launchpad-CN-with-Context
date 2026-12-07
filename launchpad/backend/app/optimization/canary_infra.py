"""Runtime canary infrastructure helpers (pure, injected-client style).

The AWS-touching building blocks the canary state machine (``canary_service``)
composes — minting a candidate runtime version and pinning the stable/treatment
named endpoints. Every function takes its AWS client(s) as arguments (no
``control_client()`` factory here) so unit tests inject stubs and never touch pip /
S3 / AWS.

Topology (Model 1): one runtime, two immutable versions. ``stable`` (named endpoint)
is pinned to the live ``v_current``; ``treatment`` to the minted ``v_candidate``.
CN: there is no per-canary Gateway and no target-routing A/B test (neither exists in
``aws-cn``); Launchpad's own invoke chain splits live traffic between the two
endpoints (``optimization.routing`` → ``qualifier``). Because ``UpdateAgentRuntime``
auto-rolls DEFAULT to the new version, the stable endpoint — not DEFAULT — is what
keeps production on ``v_current``.
"""

import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from app.deployer import version_build
from app.deployer.pipeline import StageContext, method_capabilities
from app.optimization.progress_steps import step
from app.schemas.agent import AgentSpec
from app.services import agent_iam
from app.services import inbound_auth as inbound_auth_service
from app.services.agentcore import runtime as rt
from app.services.workspace import WorkspaceContext

_sleep = time.sleep  # injectable
_NOT_FOUND = {"ResourceNotFoundException", "NotFoundException"}


def _noop(_msg: str) -> None:
    pass


Log = Callable[[str], None]


def _is_conflict(exc: Exception) -> bool:
    return type(exc).__name__ == "ConflictException"


# ─── telemetry naming ────────────────────────────────────────────────────────
# A named endpoint gets its own content-log group at endpoint-create time:
# /aws/bedrock-agentcore/runtimes/{resource_id}-<ENDPOINT>.
# service.name is assumed to mirror the DEFAULT form ({runtime_name}.DEFAULT)
# as {runtime_name}.<ENDPOINT>. Per-variant online-eval
# points control→stable, treatment→treatment using these.


def endpoint_log_group(resource_id: str, endpoint_name: str) -> str:
    """Content-log group for a named runtime endpoint."""
    return f"/aws/bedrock-agentcore/runtimes/{resource_id}-{endpoint_name}"


def endpoint_service_name(runtime_name: str, endpoint_name: str) -> str:
    """span service.name for a named runtime endpoint."""
    return f"{runtime_name}.{endpoint_name}"


# ─── runtime versions ────────────────────────────────────────────────────────
def current_version(control_client: Any, runtime_id: str) -> str:
    """The runtime's live version as a string."""
    return str(rt.get_runtime(control_client, runtime_id)["agentRuntimeVersion"])


def _uploader_for(workspace: WorkspaceContext) -> Callable[[str, str, str], None]:
    def upload(local_path: str, bucket: str, key: str) -> None:
        workspace.client("s3").upload_file(local_path, bucket, key)

    return upload


def candidate_s3_key(agent_name: str, canary_id: str, role: str) -> str:
    """Deterministic key for a canary's zip: one object per canary + role.

    A uuid per mint would orphan a ~37MB object on every attempt; keyed
    this way a retried mint overwrites its own object, and cleanup knows exactly
    which keys the record owns.
    """
    return f"agents/{agent_name}/canary/{canary_id}-{role}.zip"


def delete_object_quiet(key: str, workspace: WorkspaceContext, *,
                        bucket: str | None = None,
                        s3_client: Any = None) -> None:
    """Delete one artifacts-bucket object. Raises — the caller decides whether a
    failure is fatal (cleanup records it as skipped)."""
    target = bucket or workspace.resources.get("artifacts_bucket")
    if not target:
        raise RuntimeError("artifacts_bucket missing from this workspace's resource map")
    client = s3_client or workspace.client("s3")
    client.delete_object(Bucket=target, Key=key)


# The two purposes a mint serves (the ``role`` argument, also the zip's key suffix):
# ``candidate`` = the canary's treatment version built from the edited spec; ``restore`` =
# the rollback's re-publish of production's CURRENT spec (roll-forward off a rejected
# candidate). The policy-guard gate below treats them differently.
CANDIDATE_ROLE = "candidate"
RESTORE_ROLE = "restore"


def mint_candidate_version(
    *,
    agent: Any,
    edited_spec: AgentSpec,
    control_client: Any,
    workspace: WorkspaceContext,
    canary_id: str,
    role: str = CANDIDATE_ROLE,
    log: Log = _noop,
    pip_runner: Callable[..., Any] = subprocess.run,
    uploader: Callable[[str, str, str], None] | None = None,
    build_root: Path | None = None,
    stage_ctx: StageContext | None = None,
) -> tuple[str, str, str]:
    """Publish a candidate immutable version of ``agent``'s runtime from an
    edited spec, returning ``(v_current, v_candidate, s3_key)``.

    ``canary_id``/``role`` key the uploaded zip (see ``candidate_s3_key``); the
    caller records the returned key on the canary artifacts so cleanup can
    delete it.

    A version published here IS what a deploy of the same spec publishes: the package
    (``version_build.render`` — the method's own renderer, with the principal carrier a
    deploy of this agent renders), the zip (``version_build.build``) and every argument of
    the ``UpdateAgentRuntime`` call (``version_build.update_arguments``, with the agent's
    resolved inbound auth) come from the one place the deploy stages take them from.
    Nothing is assembled here: a package assembled anywhere else can leave the carrier
    out, and then a promoted candidate and a rollback's restore version call the Gateway
    without the asker's identity. Only two things are the canary's own: the S3 key, and
    the execution role — the candidate keeps production's.

    The zip is uploaded to a canary-scoped S3 key, then published in place via
    ``UpdateAgentRuntime`` (same ARN — a new version). ``UpdateAgentRuntime``
    auto-rolls DEFAULT to the candidate; the caller pins a stable endpoint
    to ``v_current`` so production keeps serving the current behavior.

    ``stage_ctx`` is the deploy-stage context the package is rendered in (built here when
    omitted). It is left holding what the deploy stages leave on theirs:
    ``scratch["deploy_policy"]`` and ``scratch["package"]`` — the caller records the
    package's facts (``VersionPackage.facts``) beside the version and stamps them onto the
    agent when ``complete`` / ``rollback`` makes that version production
    (``version_build.stamp_live``).

    CRITICAL: this NEVER mutates a ledger ``Agent`` row (no version / spec / status /
    ``policy_applied`` write — ``policy_stale`` cannot flip here). Versions are recorded
    only in the canary's artifacts by the caller. ``pip_runner`` / ``uploader`` /
    ``build_root`` are test seams so unit tests run no real pip, S3, or AWS.
    """
    if not method_capabilities(edited_spec.method).candidate_mint:
        # BYOC source is the member's (an image or their own zip) — the platform cannot
        # rebuild it from an edited spec; canary_capability gates it out upstream.
        raise NotImplementedError(
            f"candidate minting is not supported for the {edited_spec.method!r} method"
        )

    bucket = workspace.resources.get("artifacts_bucket")
    if not bucket:
        raise RuntimeError(
            "artifacts_bucket missing from this workspace's resource map — run its bootstrap"
        )
    # A candidate is a new *version of the same runtime*, so it keeps whatever role
    # production is already on. Swapping in the shared role would measure the
    # candidate with permissions production does not have, and a promotion would
    # inherit them. Read from the live resource rather than derived from the agent
    # name, so an agent that runs on the shared role still works.
    live = rt.get_runtime(control_client, agent.resource_id)
    role_arn = agent_iam.live_runtime_role_arn(live, workspace)
    if not role_arn:
        raise RuntimeError(
            "the runtime reports no execution role and execution_role_arn is missing "
            "from this workspace's resource map — run its bootstrap"
        )

    v_current = str(live["agentRuntimeVersion"])
    log(step("current_version", f"current production version {v_current}",
             version=v_current))

    if stage_ctx is None:
        stage_ctx = StageContext(
            agent_id=str(getattr(agent, "id", "") or ""), deployment_id="",
            job_id=canary_id, workspace=workspace, log=log,
        )
    package = version_build.render(stage_ctx, agent, edited_spec)
    stage_ctx.scratch["package"] = package

    root = build_root or Path(tempfile.gettempdir())
    zip_path, _ = version_build.build(
        package, root / f"launchpad_canary_{agent.name}", log=log, pip_runner=pip_runner,
    )
    s3_key = candidate_s3_key(agent.name, canary_id, role)
    (uploader or _uploader_for(workspace))(str(zip_path), bucket, s3_key)
    log(step("candidate_artifact",
             f"candidate artifact → s3://{bucket}/{s3_key} · {package.source}",
             bucket=bucket, key=s3_key, source=package.source))

    # Inbound auth exactly as the deploy stage resolves it for this agent (spec >
    # workspace default > IAM), read through the service
    db = stage_ctx.session()
    try:
        resolved_auth = inbound_auth_service.resolve_for_agent(agent, db)
    finally:
        db.close()
    resp = rt.update_code_runtime(
        control_client, runtime_id=agent.resource_id,
        **version_build.update_arguments(
            agent, edited_spec, workspace.resources, s3_bucket=bucket, s3_key=s3_key,
            role_arn=role_arn,
            authorizer=inbound_auth_service.authorizer_configuration(resolved_auth),
        ),
    )
    v_candidate = str(resp["agentRuntimeVersion"])
    log(step("candidate_published",
             f"UpdateAgentRuntime published candidate version {v_candidate}",
             version=v_candidate))
    rt.wait_runtime_ready(
        control_client, agent.resource_id,
        on_status=lambda s: log(step("candidate_runtime_status",
                                     f"candidate runtime status: {s}", status=str(s))),
    )
    return v_current, v_candidate, s3_key


# ─── the DEFAULT endpoint ────────────────────────────────────────────────────
DEFAULT_ENDPOINT = "DEFAULT"
#: the endpoint statuses (service model `AgentRuntimeEndpointStatus`) after which DEFAULT
#: will not come to serve the awaited version on its own; `CREATING` / `UPDATING` are waited
#: through, `READY` is the answer once the live version matches
DEFAULT_ENDPOINT_FAILURES = frozenset(
    {"CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED", "DELETING"})
#: read errors that are an answer: the runtime or its endpoint is gone, the caller may not
#: read it or has no credentials, the request is wrong. Any other error the SDK or the
#: network raises (throttling, a 5xx, a dropped connection — after the SDK's own retries) is
#: waited through until the deadline: failing the rollback on one of those would throw away
#: a finished build. An error that is neither (a bug) is not caught at all.
DEFAULT_READ_FAILURES = frozenset(
    _NOT_FOUND | {"AccessDeniedException", "AccessDenied", "ValidationException",
                  "ParamValidationError", "NoCredentialsError"})


def _error_name(exc: Exception) -> str:
    """The AWS error code of a client error (the modelled class name, else `Error.Code`),
    the exception's class name for anything else."""
    code = ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code")
    name = type(exc).__name__
    return str(code) if code and name == "ClientError" else name


def default_endpoint_state(control_client: Any, runtime_id: str) -> dict[str, Any]:
    """What DEFAULT says of itself now — ``{status, live_version, target_version}``, or
    ``{error}`` (the error's name) when it cannot be read. Never raises: it is a record."""
    try:
        detail = rt.get_runtime_endpoint(
            control_client, runtime_id=runtime_id, endpoint_name=DEFAULT_ENDPOINT)
    except Exception as exc:  # noqa: BLE001 — recorded, not acted on
        return {"error": _error_name(exc)}
    status, live, target = (detail.get(key) for key in
                            ("status", "liveVersion", "targetVersion"))
    return {key: None if value is None else str(value) for key, value in
            (("status", status), ("live_version", live), ("target_version", target))}


def wait_default_serves(
    control_client: Any,
    *,
    runtime_id: str,
    version: int | str,
    timeout_s: float = 600.0,
    interval_s: float = 5.0,
    log: Log = _noop,
    observed: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Wait until the runtime's DEFAULT endpoint is READY **on** ``version``; returns what
    was seen on the way — ``[{seen_at, status, live_version, target_version}]``, one entry per
    change (a read that failed is an entry with ``error``), the last one READY on
    ``version``. A caller that wants the entries of a wait that FAILS hands in ``observed``.

    ``UpdateAgentRuntime`` moves DEFAULT to the version it publishes, but DEFAULT is an
    endpoint with a status of its own (``UPDATING`` → ``READY``): the runtime reading READY
    does not by itself say DEFAULT has left the version before. A rollback hands
    production back to DEFAULT, so it waits for the endpoint itself.

    The read is ``GetAgentRuntimeEndpoint(endpointName="DEFAULT")``. Settled, it answers
    ``status: "READY"`` and ``liveVersion`` — a string, the same text ``UpdateAgentRuntime``
    returned as ``agentRuntimeVersion`` — and no ``targetVersion`` key (recorded on a real
    runtime: ``tests/fixtures/seams/agentcore-runtime/get_runtime_endpoint_default_ready
    .json``). ``liveVersion`` and ``targetVersion`` are optional in the service model, so a
    missing ``liveVersion`` is "not there yet", never a match; only READY ends the wait,
    whatever the versions say.

    RuntimeError when the endpoint failed or is going away (``DEFAULT_ENDPOINT_FAILURES``);
    the read's own error when it is an answer (``DEFAULT_READ_FAILURES``); TimeoutError when
    DEFAULT is not READY on ``version`` at the deadline — including a read that kept
    failing until then."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    observed = [] if observed is None else observed
    seen: tuple[Any, Any, Any] | None = None

    def note(status: Any, live: Any, target: Any, text: str, **extra: Any) -> None:
        observed.append({
            "seen_at": datetime.now(UTC).isoformat(), "status": status,
            "live_version": None if live is None else str(live),
            "target_version": None if target is None else str(target), **extra})
        log(step("default_endpoint_status",
                 f"endpoint {DEFAULT_ENDPOINT} {text} — waiting for READY on version {version}",
                 status=str(status), live_version="—" if live is None else str(live),
                 version=str(version)))

    while True:
        try:
            detail = rt.get_runtime_endpoint(
                control_client, runtime_id=runtime_id, endpoint_name=DEFAULT_ENDPOINT)
        except (ClientError, BotoCoreError, ConnectionError) as exc:
            name = _error_name(exc)
            if name in DEFAULT_READ_FAILURES:
                raise
            if seen != (name, None, None):  # said once, like a state
                seen = (name, None, None)
                note(name, None, None, f"could not be read ({name})", error=name)
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"endpoint {DEFAULT_ENDPOINT} on {runtime_id} could not be read "
                    f"({name}) and was not seen READY on version {version} "
                    f"after {timeout_s:g}s") from exc
            _sleep(interval_s)
            continue
        status, live, target = (detail.get(key) for key in
                                ("status", "liveVersion", "targetVersion"))
        where = f"version {live}" if live is not None else "no live version"
        if target is not None and str(target) != str(live):
            where += f", moving to {target}"
        if (status, live, target) != seen:
            seen = (status, live, target)
            note(status, live, target, f"status: {status} ({where})")
        if status == "READY" and live is not None and str(live) == str(version):
            return observed
        if status in DEFAULT_ENDPOINT_FAILURES:
            reason = detail.get("failureReason", "no failureReason provided")
            raise RuntimeError(
                f"endpoint {DEFAULT_ENDPOINT} on {runtime_id} entered {status}: {reason}")
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"endpoint {DEFAULT_ENDPOINT} on {runtime_id} is {status} ({where}), "
                f"not READY on version {version}, after {timeout_s:g}s")
        _sleep(interval_s)


# ─── stable / treatment named endpoints ──────────────────────────────────────
def _ensure_endpoint(
    control_client: Any,
    *,
    runtime_id: str,
    endpoint_name: str,
    version: int | str,
    log: Log,
) -> None:
    """Create the endpoint pinned to ``version``; on retry adopt+re-point it."""
    log(step("pinning_endpoint", f"pinning endpoint {endpoint_name} → version {version}…",
             endpoint=endpoint_name, version=str(version)))
    try:
        rt.create_runtime_endpoint(
            control_client, runtime_id=runtime_id,
            endpoint_name=endpoint_name, version=version,
        )
    except Exception as exc:
        if not _is_conflict(exc):
            raise
        # already exists (idempotent retry) — re-point at the intended version
        rt.update_runtime_endpoint(
            control_client, runtime_id=runtime_id,
            endpoint_name=endpoint_name, version=version,
        )


def ensure_endpoint_ready(
    control_client: Any,
    *,
    runtime_id: str,
    endpoint_name: str,
    version: int | str,
    log: Log = _noop,
) -> dict[str, Any]:
    """Ensure ONE named endpoint is pinned to ``version`` and READY.

    Idempotent (re-points an existing endpoint on retry). Setup uses this to
    stand up the stable endpoint (→ v_current) BEFORE the candidate mint and the
    treatment endpoint (→ v_candidate) after it, so production is never routed to
    the untested candidate during the setup window.
    """
    _ensure_endpoint(
        control_client, runtime_id=runtime_id,
        endpoint_name=endpoint_name, version=version, log=log,
    )
    return rt.wait_endpoint_ready(
        control_client, runtime_id=runtime_id, endpoint_name=endpoint_name,
        on_status=lambda s: log(step("endpoint_status", f"endpoint {endpoint_name} status: {s}",
                                     endpoint=endpoint_name, status=str(s))),
    )


def ensure_canary_endpoints(
    *,
    control_client: Any,
    runtime_id: str,
    v_current: int | str,
    v_candidate: int | str,
    stable_name: str,
    treatment_name: str,
    log: Log = _noop,
) -> dict[str, str]:
    """Ensure stable→v_current and treatment→v_candidate endpoints are READY.

    Idempotent: an existing endpoint (a retried setup) is re-pointed at the
    intended version rather than failing. Returns the two endpoint names.
    """
    ensure_endpoint_ready(
        control_client, runtime_id=runtime_id,
        endpoint_name=stable_name, version=v_current, log=log,
    )
    ensure_endpoint_ready(
        control_client, runtime_id=runtime_id,
        endpoint_name=treatment_name, version=v_candidate, log=log,
    )
    return {"stable": stable_name, "treatment": treatment_name}


def promote_stable_endpoint(
    *,
    control_client: Any,
    runtime_id: str,
    stable_name: str,
    version: int | str,
    log: Log = _noop,
) -> dict[str, Any]:
    """The promote cutover: re-point the stable endpoint at the candidate
    version and wait until READY. Production (invoked via the stable endpoint)
    then serves the candidate."""
    log(step("promoting_stable_endpoint",
             f"promoting stable endpoint {stable_name} → version {version}…",
             endpoint=stable_name, version=str(version)))
    rt.update_runtime_endpoint(
        control_client, runtime_id=runtime_id,
        endpoint_name=stable_name, version=version,
    )
    return rt.wait_endpoint_ready(
        control_client, runtime_id=runtime_id, endpoint_name=stable_name,
        on_status=lambda s: log(step("stable_endpoint_status", f"stable endpoint status: {s}",
                                     status=str(s))),
    )


def wait_endpoints_gone(
    control_client: Any,
    *,
    runtime_id: str,
    endpoint_names: list[str],
    timeout_s: float,
    interval_s: float = 5.0,
    log: Log = _noop,
) -> list[str]:
    """Poll ListAgentRuntimeEndpoints until none of ``endpoint_names`` is
    listed — `DeleteAgentRuntimeEndpoint` is accepted at once but the endpoint stays
    listed as DELETING for 1–2 min, so a consumer reading AWS right after `cleanup` would
    see a transient inconsistency. Returns the names still listed at the deadline (``[]`` when
    all are gone). Never raises: a runtime that is itself gone means nothing is listed;
    any other listing error ends the wait with every remaining name reported pending."""
    pending = list(endpoint_names)
    deadline = time.monotonic() + max(0.0, timeout_s)
    polls = 0
    while pending:
        try:
            listed = {
                str(e.get("name") or "")
                for e in rt.list_runtime_endpoints(control_client, runtime_id)
            }
        except Exception as exc:  # noqa: BLE001 — the wait reports, it never fails cleanup
            if type(exc).__name__ in _NOT_FOUND:
                log(step("runtime_gone", f"runtime {runtime_id} is gone — its endpoints with it",
                         runtime=runtime_id))
                return []
            log(step("endpoint_listing_failed",
                     f"endpoint listing failed ({type(exc).__name__}) — "
                     f"{', '.join(pending)} left as pending",
                     error=type(exc).__name__, endpoints=list(pending)))
            return pending
        polls += 1
        pending = [name for name in pending if name in listed]
        if not pending or time.monotonic() >= deadline:
            break
        log(step("endpoints_still_listed",
                 f"endpoint(s) still listed: {', '.join(pending)} — poll {polls}, "
                 f"waiting {interval_s:g}s",
                 endpoints=list(pending), poll=polls, interval_s=interval_s))
        _sleep(interval_s)
    return pending


def delete_endpoint_quiet(
    control_client: Any,
    *,
    runtime_id: str,
    endpoint_name: str,
    log: Log = _noop,
) -> None:
    """Delete a named endpoint, swallowing a not-found (already gone) error so
    cleanup is retryable."""
    try:
        rt.delete_runtime_endpoint(
            control_client, runtime_id=runtime_id, endpoint_name=endpoint_name
        )
    except Exception as exc:
        if type(exc).__name__ not in _NOT_FOUND:
            raise
        log(step("endpoint_already_gone", f"endpoint {endpoint_name} already gone",
                 endpoint=endpoint_name))
