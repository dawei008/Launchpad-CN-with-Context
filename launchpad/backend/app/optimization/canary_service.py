"""Independent Runtime canary orchestration: one agent, two immutable
versions behind two named endpoints.

CN: there is no per-canary Gateway, no targets and no AgentCore
target-routing A/B test (none exist in ``aws-cn``). The canary uses the
part the cn control plane offers — Runtime **versions** (``mint_candidate_version`` →
``UpdateAgentRuntime``) and **named endpoints** ``stable<id6>`` → ``v_current`` /
``treat<id6>`` → ``v_candidate`` — and the split moves into Launchpad's own invoke
chain: the local A/B row ``artifacts.abtest`` (``target`` variants = endpoint names,
``RAMP_WEIGHTS``) is what ``optimization.routing`` reads to pick a session's
``qualifier``; replay traffic is one pre-assigned ``batch_eval`` job on the evaluation
worker (``optimization.traffic``); the verdict is computed from ``eval_results`` ×
``experiment_assignments`` (``routing.ab_results``). Each arm's live sessions are
scored by a local online evaluation config pointed at that endpoint's log group.

Safety invariant: ``UpdateAgentRuntime`` auto-rolls DEFAULT to
the untested candidate, so from the moment the stable endpoint exists (the PARTIAL
setup written before the mint) until the A/B row is live, routing sends **every**
session to ``stable<id6>`` — production never lands on the candidate by accident.
The managed-Harness canary does not exist in CN.
"""

import contextlib
import copy
import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError, NotFoundError, reported_error
from app.core.secret_mask import clip, masked
from app.deployer import version_build
from app.deployer.pipeline import StageContext, refuse_deploy_in_progress
from app.evaluation import executor as eval_executor
from app.evaluation.online_evaluators import ONLINE_EVAL_DEFAULT
from app.models.ledger import Agent, SpecSnapshot
from app.optimization import canary_infra, routing, traffic
from app.optimization.capability import canary_capability
from app.optimization.models import RuntimeCanary
from app.optimization.progress_steps import detail_of, step
from app.optimization.verdict import (
    VERDICT_POLL_S,
    VERDICT_WAIT_S,
    compute_verdict,
    held_out_block,
    metric_evaluator_id,
    reason_of,
)
from app.schemas.agent import AgentSpec
from app.services import creators, eval_tokens, snapshots
from app.services.agentcore.client import control_client
from app.services.policy_enforcement import DeployPolicy
from app.services.workspace import WorkspaceContext, context_for_workspace

Progress = Callable[[str], None]
RAMP_WEIGHTS = ((90, 10), (50, 50), (1, 99))
ASYNC_ACTIONS = frozenset(
    {"setup", "traffic", "verdict", "advance", "complete", "rollback", "cleanup"}
)
# Evaluators the per-arm online configs (and the replay job) score a canary with when the
# row carries no choice of its own (no such key, or an empty list).
CANARY_EVALUATORS: tuple[str, ...] = tuple(ONLINE_EVAL_DEFAULT)
# ``gateway_id`` of a canary's setup artifact. The split is routed in Launchpad's own
# invoke chain, so the field names that instead of a gateway.
ROUTING_MODE = "invoke-chain"


logger = logging.getLogger("launchpad.canary")

_sleep = time.sleep  # injectable


def _spawn(target: Callable[[], None]) -> None:  # injectable for tests
    threading.Thread(target=target, daemon=True).start()


def _online():
    """The online-evaluation module (``create_for_owner`` /
    ``delete_for_owner``); resolved lazily so the imports never cycle."""
    from app.evaluation import online

    return online


def rt_name(control: Any, runtime_id: str) -> str:
    return control.get_agent_runtime(agentRuntimeId=runtime_id)["agentRuntimeName"]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _get(canary_id: str) -> RuntimeCanary:
    db = SessionLocal()
    try:
        row = db.get(RuntimeCanary, canary_id)
        if row is None:
            raise RuntimeError(f"runtime canary {canary_id} no longer exists")
        return row
    finally:
        db.close()


def _apply(db: Any, canary_id: str, *, disable_online: Any = None, **fields: Any) -> None:
    """Stage ``fields`` on the canary's row in the caller's session (``artifact`` merged into
    the artifacts); with ``disable_online`` (the canary's workspace) its per-arm online
    configs go DISABLED with it — a terminal transition. The caller commits."""
    row = db.get(RuntimeCanary, canary_id)
    if row is None:
        raise RuntimeError(f"runtime canary {canary_id} no longer exists")
    artifact = fields.pop("artifact", None)
    if artifact is not None:
        merged = dict(row.artifacts)
        merged.update(artifact)
        row.artifacts = merged
    for key, value in fields.items():
        setattr(row, key, value)
    if disable_online is not None:
        _online().disable_for_owner(disable_online, canary_id, db=db)


def _update(canary_id: str, *, disable_online: Any = None, **fields: Any) -> None:
    """:func:`_apply` in a commit of its own."""
    db = SessionLocal()
    try:
        _apply(db, canary_id, disable_online=disable_online, **fields)
        db.commit()
    finally:
        db.close()


def _slot(canary_id: str, *, held_by: str | None, to: str | None) -> bool:
    """Move the canary's action slot from ``held_by`` to ``to`` — a compare-and-set on
    ``running_action``; False when somebody else holds it. The slot is not the canary's
    state: ``updated_at`` stays, so a request that is refused leaves the row as it was."""
    db = SessionLocal()
    try:
        held = (RuntimeCanary.running_action.is_(None) if held_by is None
                else RuntimeCanary.running_action == held_by)
        won = db.execute(
            update(RuntimeCanary)
            .where(RuntimeCanary.id == canary_id, held)
            .values(running_action=to, updated_at=RuntimeCanary.updated_at)
            .execution_options(synchronize_session=False)
        ).rowcount
        db.commit()
        return bool(won)
    finally:
        db.close()


def _running_row(db: Any, canary_id: str) -> RuntimeCanary:
    """The canary's row for a write that moves or ends it, read under the ledger's write
    lock: the no-op UPDATE makes ``db`` the one writer, so the row is as read until ``db``
    commits. 409 ``canary.stage_not_ready`` when it is not ``running`` any more. The claim
    keeps two actions apart; this keeps an action from writing over what somebody who got
    past the claim wrote."""
    running = db.execute(
        update(RuntimeCanary)
        .where(RuntimeCanary.id == canary_id, RuntimeCanary.status == "running")
        .values(updated_at=RuntimeCanary.updated_at)
        .execution_options(synchronize_session=False)
    ).rowcount
    row = db.get(RuntimeCanary, canary_id)
    if not running:
        raise AppError(
            "canary.stage_not_ready",
            f"canary is already {row.status}" if row is not None else "the canary is gone",
            status_code=409,
        )
    return row


def run_action(
    canary_id: str,
    action: str,
    admit: Callable[[], Callable[[Progress], Any]],
) -> None:
    """Run one canary action with progress persisted on its own ledger row.

    A canary runs one action at a time. The slot is claimed first; ``admit`` — the caller's
    gates, answering the action to run — is called while it is held, so what the gates read
    is the canary the action will act on and no other action can change it in between. A
    gate that refuses gives the slot back with nothing else written."""

    def progress(message: str) -> None:
        # a coded line also stores its code + params; plain text clears them
        _update(canary_id, progress=clip(message, 300), progress_detail=detail_of(message))

    if not _claim(canary_id, action):  # of requests sent together, one wins
        raise AppError(
            "canary.action_in_flight",
            f"{_get(canary_id).running_action or 'another action'} is still running — wait "
            "for it to finish",
            status_code=409,
        )
    try:
        _refuse_system_subject(_get(canary_id), action)  # before any other write or thread
        fn = admit()
        _update(canary_id, error=None)
    except BaseException:
        _slot(canary_id, held_by=action, to=None)
        raise
    started: list[bool] = []

    def runner() -> None:
        started.append(True)
        try:
            fn(progress)
        except Exception as exc:
            _release(canary_id, action,
                     error=clip(f"{action}: {type(exc).__name__}: {exc}", 500))
        except BaseException:
            _LEAKED.add(canary_id)  # the thread ends holding the slot
            raise
        else:
            _release(canary_id, action)

    try:
        _spawn(runner)
    except BaseException:
        if not started:  # no thread: nothing will ever give the slot back
            _slot(canary_id, held_by=action, to=None)
        raise


#: Canaries whose action ended in THIS process while the row still names it: every write of
#: its release failed, or its thread was torn down. Nothing is running, so the next action
#: takes the slot over (:func:`_claim`) instead of being told to wait for a thread that will
#: never finish. A slot this process cannot vouch for — another process's, a restart's — is
#: not in here and is only ever cleared by :func:`clear_stale_running_actions`.
_LEAKED: set[str] = set()
#: the waits between the tries of a release (another writer can hold the ledger for longer
#: than one write waits for it)
RELEASE_WAITS_S = (0.5, 1.0, 2.0, 4.0)


def _claim(canary_id: str, action: str) -> bool:
    if _slot(canary_id, held_by=None, to=action):
        _LEAKED.discard(canary_id)
        return True
    if canary_id not in _LEAKED:
        return False
    won = _slot(canary_id, held_by=_get(canary_id).running_action, to=action)
    if won:
        _LEAKED.discard(canary_id)
    return won


def _release(canary_id: str, action: str, **fields: Any) -> None:
    """The end of an action: the slot goes back, with what the action leaves on the row.
    Tried again when the write fails; when none lands the slot alone is tried, and a canary
    whose row still names the action after that is remembered as leaked."""
    for wait in (*RELEASE_WAITS_S, None):
        try:
            _update(canary_id, running_action=None, progress=None, progress_detail=None,
                    **fields)
            return
        except Exception:  # noqa: BLE001 — whatever kept the write out, the slot must go back
            logger.warning("canary %s: the release of %s could not be written", canary_id,
                           action, exc_info=True)
            if wait is not None:
                _sleep(wait)
    with contextlib.suppress(Exception):
        if _slot(canary_id, held_by=action, to=None):
            return
    _LEAKED.add(canary_id)


def clear_stale_running_actions() -> list[str]:
    """Clear daemon-thread flags left by a backend restart.

    Every clear is a compare-and-set on the ``running_action`` value this sweep read — a
    claim released between the read and the write stays released, without the error."""
    db = SessionLocal()
    try:
        rows = (
            db.query(RuntimeCanary)
            .filter(RuntimeCanary.running_action.isnot(None))
            .all()
        )
        cleared: list[str] = []
        for row in rows:
            seen = row.running_action
            won = db.execute(
                update(RuntimeCanary)
                .where(RuntimeCanary.id == row.id, RuntimeCanary.running_action == seen)
                .values(
                    running_action=None,
                    progress=None,
                    error=f"{seen}: interrupted by a backend restart — retry the action",
                )
                .execution_options(synchronize_session=False)
            ).rowcount
            if won:
                cleared.append(row.id)
        db.commit()
        return cleared
    finally:
        db.close()


def _agent_meta(agent: Any, control: Any) -> dict[str, Any]:
    return {
        "id": agent.id,
        "name": agent.name,
        "arn": agent.arn,
        "resource_id": agent.resource_id,
        "runtime_name": rt_name(control, agent.resource_id),
        "canary_capability": canary_capability(agent),
    }


# ─── the operator's evaluator choice (as upstream has it) ───────────────────────────
def _evaluator_artifacts(
    online_evaluators: list[str] | None, primary_evaluator: str | None,
) -> dict[str, Any]:
    """The operator's evaluator choice as top-level artifact keys (absent when not
    given)."""
    out: dict[str, Any] = {}
    if online_evaluators:
        out["online_evaluators"] = list(online_evaluators)
    if primary_evaluator:
        out["primary_evaluator"] = primary_evaluator
    return out


def configured_evaluators(row: RuntimeCanary) -> list[str] | None:
    """The evaluator ids both arms' online evaluations (and the replay job) were created
    with, or None for a row that names none (its configs carry the
    default pair, :data:`CANARY_EVALUATORS`)."""
    artifacts = row.artifacts or {}
    chosen = artifacts.get("online_evaluators") or (artifacts.get("setup") or {}).get(
        "online_evaluators")
    return list(chosen) if chosen else None


def primary_evaluator(row: RuntimeCanary) -> str | None:
    """The evaluator that alone decides the verdict, or None (the aggregate verdict)."""
    artifacts = row.artifacts or {}
    return artifacts.get("primary_evaluator") or (artifacts.get("setup") or {}).get(
        "primary_evaluator") or None


def scoring_evaluators(row: RuntimeCanary) -> list[str]:
    """What this canary's arms are scored with: the configured list or the default pair."""
    return configured_evaluators(row) or list(CANARY_EVALUATORS)


def _setup_evaluator_keys(row: RuntimeCanary) -> dict[str, Any]:
    """What setup copies into ``artifacts.setup`` so the detail page reads one place."""
    out: dict[str, Any] = {"online_evaluators": scoring_evaluators(row)}
    primary = primary_evaluator(row)
    if primary:
        out["primary_evaluator"] = primary
    return out


def start_canary(
    agent: Any,
    edited_spec: AgentSpec,
    workspace: WorkspaceContext,
    *,
    online_evaluators: list[str] | None = None,
    primary_evaluator: str | None = None,
    design: dict[str, Any] | None = None,
    creator: creators.Creator | None = None,
) -> RuntimeCanary:
    """Create only the ledger row; setup mints the candidate version + endpoints.

    Champion and challenger are ONE agent (two versions of it): both columns carry the
    single agent id/name so ``_out`` and existing consumers keep working. The
    candidate is described by ``edited_spec`` (stored as a dump) and materialized
    at setup, never here. ``online_evaluators`` / ``primary_evaluator`` (validated by
    the router) are stored as top-level artifact keys; absent → the default pair and the
    aggregate verdict.
    """
    control = control_client(workspace)
    row = RuntimeCanary(
        workspace_id=agent.workspace_id,
        name=f"CANARY-{agent.name[:32]}",
        champion_agent_id=agent.id,
        champion_agent_name=agent.name,
        challenger_agent_id=agent.id,
        challenger_agent_name=agent.name,
        artifacts={
            "agent_meta": _agent_meta(agent, control),
            "edited_spec": edited_spec.model_dump(),
            "rounds": [],
            **_evaluator_artifacts(online_evaluators, primary_evaluator),
            # the fixed-n design (power calculation) the verdict honours
            **({"design": dict(design)} if design else {}),
        },
    )
    creators.stamp(row, creator)
    db = SessionLocal()
    try:
        db.add(row)
        db.commit()
        row_id = row.id
    finally:
        db.close()
    return _get(row_id)


def _test_name(canary_id: str) -> str:
    return f"can_{canary_id[:8]}_target"


def assert_setup_available(canary_id: str) -> None:
    """Setup must not start while another canary is still routing this agent — one
    owner per agent (``routing.active_owner``)."""
    row = _get(canary_id)
    db = SessionLocal()
    try:
        owner = routing.active_owner(db, row.champion_agent_id)
    finally:
        db.close()
    if owner is not None and owner.id != canary_id:
        raise AppError(
            "canary.agent_busy",
            f"a running {owner.kind} is already routing this agent's traffic — finish "
            "or clean it up first",
            {"owner_kind": owner.kind, "owner_id": owner.id},
            status_code=409,
        )


def _current_round(
    row: RuntimeCanary,
    *,
    create: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    setup = row.artifacts.get("setup") or {}
    ramp_stage = int(setup.get("ramp_stage", 0))
    rounds = copy.deepcopy(row.artifacts.get("rounds") or [])
    current = next(
        (entry for entry in rounds if entry.get("ramp_stage") == ramp_stage),
        None,
    )
    if current is None and create:
        current = {
            "ramp_stage": ramp_stage,
            "weights": dict(setup.get("weights") or {}),
            "traffic_attempts": [],
        }
        rounds.append(current)
    return rounds, current


def metric_sample_count(metrics: list[dict[str, Any]]) -> int:
    """Aggregate sample count used only as a monotonic fresh-evidence marker."""
    total = 0
    for metric in metrics:
        total += int((metric.get("control") or {}).get("sampleSize") or 0)
        total += sum(
            int(variant.get("sampleSize") or 0)
            for variant in metric.get("variants", [])
        )
    return total


def evaluator_sample_count(metrics: list[dict[str, Any]], evaluator: str) -> int:
    """:func:`metric_sample_count` of the one metric that belongs to ``evaluator``."""
    return metric_sample_count([
        m for m in metrics if metric_evaluator_id(m) == evaluator])


def stage_not_ready_reason(row: RuntimeCanary, action: str) -> str | None:
    setup = row.artifacts.get("setup")
    if action == "cleanup":
        return None
    if row.status != "running":
        return f"canary is already {row.status}"
    if routing.released(row):
        return RELEASED_REASON
    if action == "setup":
        return "canary setup is already complete" if setup else None
    # rollback is the safety valve — allowed for ANY running canary, even one whose
    # setup only partially completed (act_rollback tolerates a partial artifact and
    # always rolls production forward off any minted candidate).
    if action == "rollback":
        return None
    if not setup:
        return "run canary setup first"
    if rollback_began(row):
        return ROLLBACK_BEGAN_REASON

    _, current = _current_round(row)
    attempts = (current or {}).get("traffic_attempts") or []
    if action == "traffic":
        return None
    if action == "verdict":
        return None if attempts else "send traffic at the current weights first"
    if action in {"advance", "complete"}:
        if current is None or current.get("verdict") is None:
            return "record a verdict at the current weights first"
        ramp_stage = int(setup.get("ramp_stage", 0))
        if action == "advance" and ramp_stage >= len(RAMP_WEIGHTS) - 1:
            return "the final 1/99 stage must be completed, not advanced"
        if action == "complete" and ramp_stage != len(RAMP_WEIGHTS) - 1:
            return "reach the final 1/99 stage first"
    return None


def assert_verdict_allows(
    row: RuntimeCanary,
    *,
    allow_non_significant: bool,
    terminal: bool = False,
) -> None:
    """Enforce the treatment/tie/control ramp policy.

    A **significant** ``control-wins`` is terminal —
    ``compute_verdict`` only emits ``control-wins`` when BOTH arms carry ``min_arm_n``
    scored records, so a 32-vs-4 round cannot end the ramp. ``insufficient-data``
    (no evidence at all) stays blocked. ``insufficient-n`` (evidence, but an arm below the
    bar) is weak evidence like a tie: the operator may ``advance`` through it with the
    explicit override — the next stage gives the starved arm the samples this one could
    not. A **non-significant** ``control-wins``
    (``significant: false`` — statistically indistinguishable from a tie) is the same weak
    evidence and may ``advance`` with ``allow_non_significant: true``, symmetric with a
    non-significant ``treatment-wins``; a verdict without ``significant`` stays
    terminal (conservative).

    ``terminal=True`` is the ``complete`` policy: promoting to 100 % must not rest on an
    arm the bar declares unusable, so ``insufficient-n`` is blocked there even with
    ``allow_non_significant`` — the 409 tells the operator which arm is short and to send
    a ``traffic`` round with ``sessions_per_arm`` at the bar — and **any** ``control-wins``
    (significant or not) is blocked: the current version wins, there is nothing to
    promote. A canary ``complete`` under override additionally requires both arms at
    the bar.
    """
    _, current = _current_round(row)
    verdict = (current or {}).get("verdict") or {}
    outcome = verdict.get("verdict")
    significant = verdict.get("significant")
    if outcome == "judge-mismatch":  # the arms were judged by different models
        raise AppError(
            "canary.verdict_blocked",
            f"{outcome} cannot advance: {verdict.get('reason') or 'mixed judges'}",
            {"verdict": verdict},
            status_code=409,
        )
    if outcome == "insufficient-data":
        raise AppError(
            "canary.verdict_blocked",
            f"{outcome} cannot advance; send more traffic or roll back",
            {"verdict": verdict},
            status_code=409,
        )
    if outcome == "control-wins" and terminal:
        raise AppError(
            "canary.verdict_blocked",
            "control-wins cannot complete: the current version wins, there is nothing to "
            "promote — roll back",
            {"verdict": verdict, "terminal": True},
            status_code=409,
        )
    if outcome == "control-wins" and significant is not False:
        raise AppError(
            "canary.verdict_blocked",
            f"{outcome} cannot advance; send more traffic or roll back",
            {"verdict": verdict},
            status_code=409,
        )
    if terminal and outcome == "insufficient-n":
        arms = verdict.get("arms_n") or {}
        min_arm_n = verdict.get("min_arm_n") or get_settings().verdict_min_arm_n
        raise AppError(
            "canary.verdict_blocked",
            "insufficient-n cannot complete: promoting to production needs both arms at "
            f"the per-arm bar — send a traffic round with sessions_per_arm ≥ {min_arm_n} "
            f"(control has {arms.get('control', '?')}, "
            f"treatment has {arms.get('treatment', '?')})",
            {"verdict": verdict, "terminal": True},
            status_code=409,
        )
    # a non-significant control-wins reaches here only for `advance`
    needs_override = outcome in {"tie", "insufficient-n"} or significant is False
    if outcome != "treatment-wins" and not needs_override:
        raise AppError(
            "canary.verdict_blocked",
            "the current verdict does not allow advancing",
            {"verdict": verdict},
            status_code=409,
        )
    if needs_override and not allow_non_significant:
        raise AppError(
            "canary.override_required",
            "tie, insufficient-n or non-significant evidence (including a non-significant "
            "control-wins) requires explicit operator override",
            {"verdict": verdict},
            status_code=409,
        )


CLEANUP_DECISION_CODE = "canary.cleanup_requires_decision"
RELEASED_REASON = ("this canary no longer routes anything and its cleanup did not finish — "
                   "run the cleanup again")


def refuse_cleanup_before_decision(row: RuntimeCanary) -> None:
    """409 ``canary.cleanup_requires_decision`` for the cleanup of a RUNNING
    canary whose setup may have rolled DEFAULT — production — to the untested candidate.
    Setup's mint (``UpdateAgentRuntime``) auto-rolls DEFAULT; only the A/B pinning keeps live
    traffic on the stable endpoint, and cleanup rolls nothing forward, so cleaning up before
    a ``complete`` / ``rollback`` would silently leave production on the candidate.

    * no setup artifact (setup never reached the mint) → allowed;
    * ``v_candidate`` recorded (the mint ran) → refused;
    * a partial setup without ``v_candidate`` (setup failed — the mint may or may not have
      run): the runtime's LIVE version is read; equal to ``setup.v_current`` (DEFAULT never
      moved) → allowed; different, or unreadable → refused.

    * a rollback began (the split is ``STOPPED``): the decision is made, and what is left
      to refuse is handing production to the candidate — :func:`_default_for_release`;
    * a cleanup already released it (``routing.released``) and did not finish → allowed.

    Terminal canaries always clean up. Rollback stays available on every running canary.
    """
    if row.status != "running" or routing.released(row):
        return
    setup = (row.artifacts or {}).get("setup") or {}
    if not setup:
        return
    if rollback_began(row):
        _default_for_release(row, setup)
        return
    if setup.get("v_candidate"):
        raise AppError(
            CLEANUP_DECISION_CODE,
            "this canary is still running: complete or roll it back before cleanup — setup "
            "already moved production's DEFAULT endpoint to the candidate, and cleanup would "
            "leave production on it",
            {"canary_id": row.id, "state": "live", "v_current": setup.get("v_current"),
             "v_candidate": setup.get("v_candidate")},
            status_code=409,
        )
    live: str | None = None
    try:
        live = canary_infra.current_version(
            control_client(context_for_workspace(row.workspace_id)), setup.get("runtime_id"))
    except Exception:  # noqa: BLE001 — unknown is not "unmoved"
        live = None
    if live is not None and str(live) == str(setup.get("v_current")):
        return  # the mint never ran: DEFAULT still serves v_current
    raise AppError(
        CLEANUP_DECISION_CODE,
        "this canary's setup did not finish and production's DEFAULT endpoint may serve the "
        "candidate (live version "
        f"{live or 'unknown'}, v_current {setup.get('v_current')}): roll it back before cleanup",
        {"canary_id": row.id, "state": "partial_setup", "v_current": setup.get("v_current"),
         "live_version": live},
        status_code=409,
    )


def _default_for_release(row: RuntimeCanary, setup: dict[str, Any]) -> dict[str, Any]:
    """Cleaning up a canary whose rollback began is what takes its sessions off the stable
    endpoint and hands them to DEFAULT. Returns what DEFAULT says of itself when that is
    safe: READY on the agent's ledger version — a re-publish beside the rollback that
    finished — and never the rejected candidate. Otherwise 409, with the canary and its
    routing kept:

    * the agent has a deploy job → ``agent.deploy_in_progress``: DEFAULT is about to move;
    * DEFAULT is READY on the restore version this rollback published →
      ``canary.cleanup_requires_decision`` with ``retry: rollback``: the retry finishes at
      once and records that version, a cleanup would leave the ledger on the one before;
    * anything else — the candidate, an update under way or failed, a version nobody here
      published, a read that fails → ``canary.cleanup_requires_decision``."""
    db = SessionLocal()
    try:
        refuse_deploy_in_progress(db, row.champion_agent_id, then="clean the canary up")
        agent = db.get(Agent, row.champion_agent_id)
        ledger = None if agent is None or agent.version is None else str(agent.version)
    finally:
        db.close()
    default = canary_infra.default_endpoint_state(
        control_client(context_for_workspace(row.workspace_id)), setup.get("runtime_id"))
    candidate = str(setup.get("v_candidate"))
    restore = ((row.artifacts or {}).get("restore_pending") or {}).get("version")
    released_on = sorted({ledger} - {None, candidate})
    ready_on = default.get("live_version") if default.get("status") == "READY" else None
    if ready_on is not None and ready_on in released_on:
        return default
    detail = {"canary_id": row.id, "state": "rollback_began", "default_endpoint": default,
              "released_on": released_on, "restore_version": restore,
              "v_candidate": setup.get("v_candidate")}
    if ready_on is not None and restore is not None and ready_on == str(restore) != candidate:
        raise AppError(
            CLEANUP_DECISION_CODE,
            f"production's DEFAULT endpoint is READY on version {restore}, the restore "
            "version this canary's rollback published — retry the rollback: it finishes at "
            "once and records that version",
            {**detail, "retry": "rollback"},
            status_code=409,
        )
    raise AppError(
        CLEANUP_DECISION_CODE,
        "this canary's rollback did not finish, and production's DEFAULT endpoint is not "
        "READY on the version a re-publish of the agent made — every session stays on the "
        "stable endpoint. Retry the rollback, or re-publish the agent and clean up once "
        "DEFAULT serves that version",
        detail,
        status_code=409,
    )


def locked_verdict(row: RuntimeCanary) -> dict[str, Any]:
    """The verdict a ``complete`` acts on — the current round's ``verdict`` /
    ``significant`` and whether it needed the operator override (the
    :func:`assert_verdict_allows` rule: a tie, an ``insufficient-n`` or a non-significant
    result). Recorded on ``artifacts.complete`` so the console words the promotion by it."""
    _, current = _current_round(row)
    verdict = (current or {}).get("verdict") or {}
    outcome = verdict.get("verdict")
    significant = verdict.get("significant")
    return {"verdict": outcome, "significant": significant,
            "override": outcome in {"tie", "insufficient-n"} or significant is False}


def _create_variant_eval(
    *,
    workspace: WorkspaceContext,
    agent: Agent,
    eval_name: str,
    resource_id: str,
    runtime_name: str,
    endpoint: str,
    progress: Progress,
    role: str,
    evaluators: list[str] | None = None,
) -> dict[str, Any]:
    """Per-variant local online eval scoped to the variant's named-endpoint telemetry
    (``online.create_for_owner``; sampling 100 %, 2-minute sessions). ``evaluators``
    is the canary's configured list; None → the default pair."""
    progress(step("creating_online_config", f"creating {role} online evaluation config…",
                  role=role))
    config = _online().create_for_owner(
        workspace, agent,
        name=eval_name,
        evaluators=list(evaluators or CANARY_EVALUATORS),
        log_group=canary_infra.endpoint_log_group(resource_id, endpoint),
        service_name=canary_infra.endpoint_service_name(runtime_name, endpoint),
        sampling=100.0,
        timeout=2,
    )
    return {
        "online_eval_id": getattr(config, "config_id", None),
        "online_eval_arn": getattr(config, "config_arn", None),
    }


#: The canary actions that publish or change the champion's LIVE version — `complete`
#: (production = candidate) and `rollback` (a roll-forward mint) — refused with the shared
#: `409 agent.deploy_in_progress` while a deploy job owns the agent (agents.md §1.2).
#: `setup` / `traffic` / `verdict` / `advance` / `cleanup` act on the split only.
PUBLISH_ACTIONS = frozenset({"complete", "rollback"})


def refuse_publish_during_deploy(row: RuntimeCanary, action: str) -> None:
    """A canary `complete` / `rollback` is a publish of the champion's live
    version like a redeploy — while the agent's deploy job is `queued` / `running` it is
    the shared `409 agent.deploy_in_progress {job_id, stage, job_status}` and writes
    nothing. Called by the action route (a plain 409 before the 202) and again inside the
    action itself (the thread's own belt against a job that landed in between)."""
    if action not in PUBLISH_ACTIONS:
        return
    db = SessionLocal()
    try:
        refuse_deploy_in_progress(db, row.champion_agent_id, then=f"{action} the canary")
    finally:
        db.close()


def stale_base(row: RuntimeCanary, agent: Agent) -> tuple[str | None, str | None] | None:
    """``(setup_version, current_version)`` when the champion's ledger version moved since
    this canary's setup (a redeploy that finished in between — refused on the route,
    but a finished job or an out-of-band publish can still
    leave it), else ``None``. A setup that recorded no ledger version
    is never stale by this rule."""
    setup = (row.artifacts or {}).get("setup") or {}
    if "agent_version" not in setup:
        return None
    recorded, current = setup.get("agent_version"), agent.version
    if (recorded is None and current is None) or str(recorded) == str(current):
        return None
    return (str(recorded) if recorded is not None else None,
            str(current) if current is not None else None)


def _ledger_spec_never_deployed(db: Any, row: RuntimeCanary, agent: Agent) -> bool:
    """The ledger's spec is not the one this canary was set up on, and the agent's newest
    publish holds exactly it and never deployed (its snapshot carries no version): a
    re-publish beside this canary that did not finish and did not put the ledger back. A
    spec changed by anything else — a knowledge base that was deleted — is not this, and a
    canary whose setup recorded no digest is never judged by it."""
    recorded = ((row.artifacts or {}).get("setup") or {}).get("agent_spec_sha256")
    if recorded is None or recorded == _spec_digest(agent.spec):
        return False
    newest = db.scalars(
        select(SpecSnapshot).where(SpecSnapshot.agent_id == agent.id)
        .order_by(SpecSnapshot.seq.desc()).limit(1)).first()
    return (newest is not None and newest.aws_version is None
            and _spec_digest(newest.spec) == _spec_digest(agent.spec))


def refuse_stale_base(row: RuntimeCanary, action: str) -> None:
    """`complete` would set the agent's spec / version to a candidate built
    on a base that is no longer production, `rollback` would mint off a spec the canary
    never saw — both are `409 canary.stale_base {setup_version, current_version}` once the
    champion's version moved since setup. Nothing written; the operator settles the canary
    with `cleanup` and starts a new one on the current version. Route pre-flight and the
    action thread both call it."""
    if action not in PUBLISH_ACTIONS:
        return
    db = SessionLocal()
    try:
        agent = db.get(Agent, row.champion_agent_id)
        if agent is None:
            return
        moved = stale_base(row, agent)
        undeployed = (moved is None and action == "rollback"
                      and _ledger_spec_never_deployed(db, row, agent))
    finally:
        db.close()
    if undeployed:
        raise AppError(
            "canary.stale_base",
            "the agent's recorded configuration is one a re-publish wrote and never deployed "
            "— a rollback would publish it as the version it restores. Re-publish the agent "
            "until it succeeds, then clean this canary up",
            {"reason": "undeployed_spec", "action": action},
            status_code=409,
        )
    if moved is None:
        return
    setup_version, current_version = moved
    raise AppError(
        "canary.stale_base",
        f"the agent was re-published since this canary was set up (version "
        f"{setup_version} → {current_version}) — the candidate no longer applies to "
        f"production; clean this canary up and start a new one",
        {"setup_version": setup_version, "current_version": current_version,
         "action": action},
        status_code=409,
    )


def _refuse_system_subject(row: RuntimeCanary, action: str) -> None:
    """A canary whose champion or challenger is a system-managed preset never
    mints, promotes, rolls back or cleans up — refused before AWS is touched."""
    from app.system_agents.service import refuse_system_agent_id

    refuse_system_agent_id(row.champion_agent_id, action)
    refuse_system_agent_id(row.challenger_agent_id, action)
    meta_id = (row.artifacts or {}).get("agent_meta", {}).get("id")
    if meta_id:
        refuse_system_agent_id(meta_id, action)


# ─── the local A/B row ───────────────────────────────────────────────────────
def _ab_row_at(abtest: dict[str, Any] | None, status: str) -> dict[str, Any]:
    """A copy of a local A/B row at ``status`` (RUNNING | PAUSED | STOPPED), stamped when
    that is a change; ``{}`` for a canary without a row (partial setup)."""
    if not abtest or abtest.get("execution_status") == status:
        return dict(abtest or {})
    return {**abtest, "execution_status": status, "status_changed_at": _now()}


def set_ab_execution_status(canary_id: str, status: str) -> dict[str, Any]:
    """Flip the canary's local A/B row; returns the row (``{}`` when there is none)."""
    current = _get(canary_id).artifacts.get("abtest") or {}
    abtest = _ab_row_at(current, status)
    if abtest != current:
        _update(canary_id, artifact={"abtest": abtest})
    return abtest


ROLLBACK_BEGAN_REASON = ("a rollback of this canary began and did not finish — production "
                         "is held on the stable endpoint; retry the rollback")


def rollback_began(row: RuntimeCanary) -> bool:
    """A running canary whose split is STOPPED: a rollback stopped it and has not recorded
    its restore version (still building, failed, interrupted by a restart). Nothing else
    stops the split of a running canary — `complete` ends it in its terminal commit."""
    abtest = (row.artifacts or {}).get("abtest") or {}
    return row.status == "running" and abtest.get("execution_status") == routing.STOPPED


def _owner(row: RuntimeCanary) -> routing.OwnerRef:
    owner = routing.owner_from_canary(row)
    if owner is None or owner.execution_status != routing.RUNNING:
        raise RuntimeError("the canary's A/B test is not running — run setup first")
    return owner


def ab_metrics(row: RuntimeCanary, sessions: set[str] | None = None,
               ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``(GetABTest-shaped result, normalized metrics)`` from ``eval_results`` ×
    assignments — the local twin of ``get_ab_test`` + ``normalize_ab_results``;
    ``sessions`` restricts it to a subset (the held-out scenarios)."""
    owner = routing.owner_from_canary(row)
    if owner is None:
        return {"executionStatus": None, "results": {"evaluatorMetrics": []}}, []
    db = SessionLocal()
    try:
        result = routing.ab_results(db, owner, sessions=sessions)
    finally:
        db.close()
    return result, routing.normalize_ab_results(result)


# ─── actions ─────────────────────────────────────────────────────────────────
def _mint_stage_ctx(
    agent: Agent, canary_id: str, workspace: WorkspaceContext, progress: Progress,
) -> StageContext:
    """The deploy-stage context a mint computes its deploy-time policy context in;
    it is left on ``scratch["deploy_policy"]`` the way the deploy stages share it."""
    return StageContext(
        agent_id=agent.id, deployment_id="", job_id=canary_id, workspace=workspace,
        log=progress,
    )


def _minted_narrowing(stage_ctx: StageContext) -> dict[str, Any] | None:
    """The ``as_dict`` snapshot of the deploy-time policy context a mint computed (None when
    the mint did not compute one — a stubbed mint, or a row without one)."""
    policy = stage_ctx.scratch.get("deploy_policy")
    return policy.as_dict() if isinstance(policy, DeployPolicy) else None


def _minted_package(stage_ctx: StageContext) -> dict[str, Any] | None:
    """What the package of a minted version carries (``VersionPackage.facts``: the
    attachment contract, the principal carrier), read off the package the mint built —
    recorded beside the version and stamped onto the agent when the version becomes
    production. None when the mint built none (a stubbed mint)."""
    package = stage_ctx.scratch.get("package")
    return dict(package.facts) if isinstance(package, version_build.VersionPackage) else None


def _mark_minted_version_applied(
    db: Any, agent: Agent, snapshot: dict[str, Any] | None,
    package: dict[str, Any] | None, *, canary_id: str,
) -> None:
    """Production now serves a version this canary minted (``complete`` → the candidate,
    ``rollback`` → the restore): say on the row what THAT version is, exactly as the deploy
    stage does for the version it publishes (``version_build.stamp_live`` — the attachment
    contract, ``policy_applied``, the ``bundle.apply`` journal row). ``package`` is what
    the mint recorded of the package it built. A version without that record is read as a
    version a canary published without the carrier, whatever the mint decided: the row
    then says the live version carries none, and the agent reads as due a re-publish.
    With neither a snapshot nor a record the row is left untouched. Commits."""
    if snapshot is None and package is None:
        db.commit()
        return
    version_build.stamp_live(
        db, agent, package or {},
        DeployPolicy.from_snapshot(snapshot) if snapshot is not None else None,
        job_id=canary_id, operator="canary",
    )


def act_setup(canary_id: str, progress: Progress) -> dict[str, Any]:
    """Mint the candidate version, stand up the stable/treatment named endpoints and
    their per-arm online evals, and open the local 90/10 A/B row."""
    row = _get(canary_id)
    _refuse_system_subject(row, "setup")
    meta = row.artifacts["agent_meta"]
    spec = AgentSpec(**row.artifacts["edited_spec"])
    db = SessionLocal()
    try:
        agent = db.get(Agent, meta["id"])
        if agent is None or agent.status == "deleted":
            raise RuntimeError("the agent behind this canary no longer exists")
    finally:
        db.close()

    workspace = context_for_workspace(row.workspace_id)
    control = control_client(workspace)
    runtime_id = meta["resource_id"]
    stable = f"stable{canary_id[:6]}"
    treatment = f"treat{canary_id[:6]}"

    # (1) Read the LIVE production version BEFORE the mint — UpdateAgentRuntime
    # auto-rolls DEFAULT to the candidate, so v_current must be captured first.
    progress(step("reading_current_version", "reading current production runtime version…"))
    v_current = canary_infra.current_version(control, runtime_id)

    # (2) Stable endpoint pinned to v_current, READY — created BEFORE the mint so the
    # invoke chain can serve v_current via this endpoint the moment DEFAULT rolls to
    # the (untested) candidate.
    canary_infra.ensure_endpoint_ready(
        control, runtime_id=runtime_id, endpoint_name=stable,
        version=v_current, log=progress,
    )

    # (3) Persist a PARTIAL setup NOW. routing.owner_from_canary's "provisioning form"
    # (stable endpoint present, no A/B row yet) pins every session to v_current
    # during the setup window and on any partial failure below — production never
    # lands on the untested candidate, and rollback stays available.
    partial = {
        "runtime_id": runtime_id,
        "stable_endpoint": stable,
        "v_current": v_current,
        # the ledger version the candidate was built on — `complete` / `rollback`
        # refuse once the champion moved past it (`refuse_stale_base`); and the ledger's
        # spec, so that a rollback can tell a spec a failed re-publish left
        "agent_version": agent.version,
        "agent_spec_sha256": _spec_digest(agent.spec),
        "gateway_id": ROUTING_MODE,
    }
    _update(canary_id, stage="setup", artifact={"setup": partial})

    # (4) Mint the candidate (DEFAULT auto-rolls to it; routing keeps live traffic on
    # the stable endpoint until the A/B row goes live).
    progress(step("minting_candidate", "minting candidate runtime version…"))
    mint_ctx = _mint_stage_ctx(agent, canary_id, workspace, progress)
    _, v_candidate, candidate_key = canary_infra.mint_candidate_version(
        agent=agent, edited_spec=spec, control_client=control, workspace=workspace,
        log=progress, canary_id=canary_id, role=canary_infra.CANDIDATE_ROLE,
        stage_ctx=mint_ctx,
    )

    # (5) Treatment endpoint pinned to the candidate, READY.
    canary_infra.ensure_endpoint_ready(
        control, runtime_id=runtime_id, endpoint_name=treatment,
        version=v_candidate, log=progress,
    )

    evaluators = scoring_evaluators(row)
    control_eval = _create_variant_eval(
        workspace=workspace, agent=agent, eval_name=f"can_{canary_id[:8]}_oec",
        resource_id=meta["resource_id"], runtime_name=meta["runtime_name"],
        endpoint=stable, progress=progress, role="control", evaluators=evaluators,
    )
    treatment_eval = _create_variant_eval(
        workspace=workspace, agent=agent, eval_name=f"can_{canary_id[:8]}_oet",
        resource_id=meta["resource_id"], runtime_name=meta["runtime_name"],
        endpoint=treatment, progress=progress, role="treatment", evaluators=evaluators,
    )

    test_name = _test_name(canary_id)
    control_weight, treatment_weight = RAMP_WEIGHTS[0]
    variants = routing.target_variants(stable, treatment, control_weight, treatment_weight)
    progress(step("opening_ab_test",
                  f"opening the local A/B test at {control_weight}/{treatment_weight}…",
                  control=control_weight, treatment=treatment_weight))
    abtest = {
        "ab_test_id": f"local_{canary_id}",
        "name": test_name,
        "variants": variants,
        "execution_status": routing.RUNNING,
        "created_at": _now(),
    }

    # Finalize by merging the live keys onto the partial setup persisted at (3), so
    # the "provisioning" route (stable endpoint only) becomes the live split
    # atomically. ``champion``/``challenger`` here mean the control/treatment
    # ENDPOINTS — the key names are preserved so traffic/verdict/advance/cleanup and
    # the console read them unchanged (``target_name`` = endpoint name).
    result = {
        **partial,
        "test_name": test_name,
        "ab_test_id": abtest["ab_test_id"],
        "champion": {"target_name": stable, **control_eval},
        "challenger": {"target_name": treatment, **treatment_eval},
        "ramp_stage": 0,
        "weights": routing.weights_of(variants),
        "v_candidate": v_candidate,
        # the zip behind v_candidate — cleanup owns it (unless it is still live)
        "candidate_s3_key": candidate_key,
        "treatment_endpoint": treatment,
        # the deploy-time policy context the candidate was minted with (the
        # principal carrier) — `complete` snapshots it onto the agent as `policy_applied`
        "deploy_policy": _minted_narrowing(mint_ctx),
        # what the candidate's package carries, read off the package — stamped onto the
        # agent with the policy context when `complete` makes the candidate production
        "package": _minted_package(mint_ctx),
        # the evaluators both arms are scored with (+ the primary), copied here
        # so the detail page reads one place (the default pair on a row without a choice)
        **_setup_evaluator_keys(row),
    }
    _update(canary_id, stage="setup", artifact={"setup": result, "abtest": abtest,
                                               "rounds": []})
    return result


def held_out_sessions(sessions: list[dict[str, Any]], held_out: set[str]) -> list[str]:
    """The job's sessions that replay a held-out scenario (a cycled pass ``label#2``
    keeps its scenario's split)."""
    if not held_out:
        return []
    return [str(s["session_id"]) for s in sessions
            if str(s.get("scenario_id") or "").split("#", 1)[0] in held_out]


def act_traffic(
    canary_id: str,
    prompts: list[str | list[str]],
    dataset_info: dict[str, str],
    progress: Progress,
    scenario_ids: list[str] | None = None,
    sessions_per_arm: int | None = None,
    held_out_scenarios: set[str] | None = None,
    initiator: Any = None,
) -> dict[str, Any]:
    """Replay the dataset as ONE pre-assigned ``batch_eval`` job: every session gets its
    arm (and therefore its endpoint ``qualifier``) here, the worker only executes.

    ``initiator`` (``eval_tokens.Initiator``) is whoever asked for this round of traffic —
    the canary's creator or an administrator, taken from their session by the route: the
    sessions are sent as that person, on the ``canary`` channel.

    ``sessions_per_arm`` (optional) keeps cycling the dataset inside this
    one job until every arm holds at least that many sessions, capped at
    ``SESSIONS_PER_ARM_CAP_FACTOR`` × the dataset (a 90/10 split simply cannot feed the
    treatment ten sessions from nine prompts; the cap makes that visible instead of
    looping). The dataset is always replayed at least once in full.
    """
    row = _get(canary_id)
    workspace = context_for_workspace(row.workspace_id)
    owner = _owner(row)
    _, metrics = ab_metrics(row)
    baseline_n = metric_sample_count(metrics)
    primary = primary_evaluator(row)
    primary_baseline_n = evaluator_sample_count(metrics, primary) if primary else None
    labels = list(scenario_ids or [])
    items = [
        (labels[index] if index < len(labels) else f"item_{index + 1}", prompt)
        for index, prompt in enumerate(prompts)
    ]
    planned_items = _cycle_items(items, sessions_per_arm)
    _require_sendable(row, workspace, initiator)  # before any session is assigned an arm
    executor = eval_executor.select_executor(get_settings(), job_type="batch_eval")
    eval_executor.assert_executor_ready(executor, workspace)  # worker probed now
    # the replay job scores with the canary's configured evaluators — in CN the replay is
    # what feeds the verdict, so the choice has to reach it, not only the online configs
    job, assigned = traffic.plan(
        workspace, row.artifacts.get("agent_meta") or {}, planned_items, owner,
        evaluators=scoring_evaluators(row), initiator=initiator,
    )
    if sessions_per_arm:
        assigned = _trim_to_arm_target(owner, job, assigned, len(items), sessions_per_arm)
        progress(step(
            "replaying_sessions",
            f"replaying {len(job.spec['sessions'])} sessions (target ≥{sessions_per_arm} "
            f"per arm, cap {len(planned_items)})…",
            sessions=len(job.spec["sessions"]), per_arm=sessions_per_arm,
            cap=len(planned_items)))
    extra = {"sessions_per_arm": sessions_per_arm,
             "planned_sessions": len(job.spec["sessions"])} if sessions_per_arm else {}
    # ALL scenarios are replayed; the held-out ones are remembered for the report
    held = held_out_sessions(list((getattr(job, "spec", None) or {}).get("sessions") or []),
                             held_out_scenarios or set())
    if held:
        extra["held_out_sessions"] = held
    try:
        _prepare_canary_tokens(workspace, row, job, canary_id, initiator)
    except Exception:
        # nothing was dispatched: the arms this round was planned for are not kept
        traffic.discard_plan(owner, job)
        raise
    try:
        result = traffic.run(workspace, owner, job, assigned, executor=executor,
                             progress=progress)
    except traffic.ReplayJobFailed as exc:
        # the sessions that DID complete are evidence for this stage — record
        # the attempt (flagged with the worker's error) before surfacing the failure; a job
        # with nothing completed leaves the round untouched.
        if int(exc.result.get("sent") or 0) > 0:
            _record_traffic_attempt(canary_id, row, {**exc.result, **extra}, dataset_info,
                                    baseline_n, error=clip(str(exc), 500),
                                    primary_baseline_n=primary_baseline_n)
        raise
    return _record_traffic_attempt(canary_id, row, {**result, **extra}, dataset_info,
                                   baseline_n, primary_baseline_n=primary_baseline_n)


def _require_sendable(row: RuntimeCanary, workspace: WorkspaceContext,
                      initiator: Any) -> None:
    """``eval_tokens.require_sendable`` for the canary's agent: somebody starts the round,
    may act in the environment, and can be carried to COA if the agent reads data there."""
    db = SessionLocal()
    try:
        agent = db.get(Agent, row.champion_agent_id)
    finally:
        db.close()
    if agent is None:
        raise NotFoundError("agent.not_found", "the canary's agent is gone")
    eval_tokens.require_sendable(agent, workspace, initiator)


def _prepare_canary_tokens(workspace: WorkspaceContext, row: RuntimeCanary, job: Any,
                           canary_id: str, initiator: Any) -> None:
    """I9 v3: canary traffic is sent as whoever started the round (``ch: canary``) — the
    job gets that person's credential before it is dispatched. Raises
    ``eval_tokens.ReplayRefused`` when it cannot be; the round is then not dispatched."""
    db = SessionLocal()
    try:
        agent = db.get(Agent, row.champion_agent_id)
    finally:
        db.close()
    if agent is None:
        raise NotFoundError("agent.not_found", "the canary's agent is gone")
    eval_tokens.prepare(workspace, agent, job, initiator=initiator,
                        channel=eval_tokens.CHANNEL_CANARY,
                        owner_kind=eval_tokens.OWNER_CANARY, owner_id=canary_id)


# Hard cap on how far ``sessions_per_arm`` may cycle one dataset within a single round.
SESSIONS_PER_ARM_CAP_FACTOR = 3


def _cycle_items(
    items: list[tuple[str, str | list[str]]], sessions_per_arm: int | None,
) -> list[tuple[str, str]]:
    """The dataset once, then repeated (labels suffixed ``#2``, ``#3``…) up to the cap
    when a per-arm target is set — enough candidates for :func:`_trim_to_arm_target`."""
    if not sessions_per_arm or not items:
        return list(items)
    cap = len(items) * SESSIONS_PER_ARM_CAP_FACTOR
    out = list(items)
    pass_no = 2
    while len(out) < cap:
        out.extend((f"{label}#{pass_no}", prompt) for label, prompt in items)
        pass_no += 1
    return out[:cap]


def _trim_to_arm_target(
    owner: routing.OwnerRef, job: Any, assigned: dict[str, Any], dataset_size: int,
    sessions_per_arm: int,
) -> dict[str, Any]:
    """Keep the first full dataset pass plus, in order, as many extra pre-assigned
    sessions as it takes for every arm to reach ``sessions_per_arm`` (or the cap); the
    surplus assignment rows are dropped the way the worker's ``reconcile`` drops
    never-invoked sessions."""
    sessions = list(job.spec.get("sessions") or [])
    counts: dict[str, int] = {}
    keep: list[dict[str, Any]] = []
    for index, session in enumerate(sessions):
        arm = str(session.get("arm") or "")
        if index >= dataset_size and all(
            counts.get(a.name, 0) >= sessions_per_arm for a in owner.arms
        ):
            break
        keep.append(session)
        counts[arm] = counts.get(arm, 0) + 1
    kept_ids = {s["session_id"] for s in keep}
    surplus = [s["session_id"] for s in sessions if s["session_id"] not in kept_ids]
    if surplus:
        routing.reconcile(owner, [], planned=surplus)
    job.spec["sessions"] = keep
    return {sid: a for sid, a in assigned.items() if sid in kept_ids}


def _record_traffic_attempt(
    canary_id: str, row: RuntimeCanary, result: dict[str, Any], dataset_info: dict[str, str],
    baseline_n: int, *, error: str | None = None, primary_baseline_n: int | None = None,
) -> dict[str, Any]:
    primary = primary_evaluator(row)
    attempt = {
        **result,
        **dataset_info,
        "baseline_n": baseline_n,
        # the primary's own fresh-evidence marker: the verdict waits for IT to score this
        # stage's traffic, not just for any evaluator to (None when the row has no primary)
        **({"primary_baseline_n": primary_baseline_n} if primary else {}),
        "completed_at": _now(),
    }
    if error:
        attempt["error"] = error
    rounds, current = _current_round(row, create=True)
    assert current is not None
    current.setdefault("traffic_attempts", []).append(attempt)
    current.pop("verdict", None)
    _update(canary_id, stage="traffic", artifact={"rounds": rounds})
    return attempt


def _scoring_keys(
    configured: list[str] | None, metrics: list[dict[str, Any]],
) -> dict[str, Any]:
    """``evaluators`` (what the verdict was configured to read) and ``unscored`` (the
    configured ones with no comparable score on both arms) — absent without a configured list."""
    if not configured:
        return {}
    scored = {
        metric_evaluator_id(m) for m in metrics
        if (m.get("control") or {}).get("mean") is not None
        and any(v.get("mean") is not None for v in m.get("variants") or [])
    }
    return {
        "evaluators": list(configured),
        "unscored": [e for e in configured if e not in scored],
    }


def act_verdict(canary_id: str, progress: Progress) -> dict[str, Any]:
    """Wait for fresh current-stage evidence, then decide.

    with a primary evaluator the wait also needs the PRIMARY's own sample count
    to have grown past the marker the traffic attempt recorded (``primary_baseline_n``) —
    another evaluator scoring this stage's traffic is not evidence the primary can decide
    on; an attempt that recorded no such marker falls back to the aggregate marker.
    The verdict itself comes from :func:`verdict.compute_verdict` with the
    primary, whose per-arm bar (``verdict_min_arm_n``) then applies to the primary's arms."""
    row = _get(canary_id)
    rounds, current = _current_round(row)
    if current is None or not current.get("traffic_attempts"):
        raise RuntimeError("current ramp stage has no traffic attempt")
    attempt = current["traffic_attempts"][-1]
    baseline_n = int(attempt.get("baseline_n", 0))
    primary = primary_evaluator(row)
    design = (row.artifacts or {}).get("design")
    if design and design.get("decision"):
        # the fixed-n test ran once; later rounds read the decision, never re-test
        stored = {**design["decision"], "frozen": True, "recorded_at": _now()}
        current["verdict"] = stored
        _update(canary_id, stage="verdict", artifact={"rounds": rounds})
        return stored
    primary_baseline = attempt.get("primary_baseline_n") if primary else None
    deadline = datetime.now(UTC).timestamp() + VERDICT_WAIT_S
    metrics: list[dict[str, Any]] = []
    sample_n = 0
    primary_fresh = True
    result: dict[str, Any] = {}
    while True:
        result, metrics = ab_metrics(row)
        sample_n = metric_sample_count(metrics)
        primary_fresh = primary_baseline is None or (
            evaluator_sample_count(metrics, primary or "") > int(primary_baseline))
        if sample_n > baseline_n and primary_fresh:
            break
        if datetime.now(UTC).timestamp() >= deadline:
            break
        progress(step(
            "aggregating_evidence",
            f"aggregating current-stage evidence · n {sample_n}/{baseline_n + 1} "
            f"· status {result.get('executionStatus', '?')}",
            n=sample_n, needed=baseline_n + 1,
            status=str(result.get("executionStatus", "?"))))
        _sleep(VERDICT_POLL_S)

    verdict = compute_verdict(metrics, primary=primary, design=design)
    if sample_n <= baseline_n:
        verdict = {
            "verdict": "insufficient-data",
            **reason_of(
                "no_new_samples", "no new evaluator samples arrived after current-stage traffic"),
            "n": sample_n,
            **({"primary": primary} if primary else {}),
        }
    elif not primary_fresh and verdict.get("verdict") != "insufficient-data":
        # the primary would still decide on the previous stage's evidence only
        verdict = {
            "verdict": "insufficient-data",
            **reason_of(
                "no_new_primary_samples",
                "no new primary evaluator samples arrived after current-stage traffic",
                primary=primary),
            "n": evaluator_sample_count(metrics, primary or ""),
            "primary": primary,
        }
    stored = {
        "metrics": metrics,
        **verdict,
        **_scoring_keys(configured_evaluators(row), metrics),
        "baseline_n": baseline_n,
        "recorded_at": _now(),
    }
    held = {sid for rnd in rounds for attempt in rnd.get("traffic_attempts") or []
            for sid in attempt.get("held_out_sessions") or []}
    if held:
        # the held-out scenarios' result, reported next to the verdict (not deciding)
        _, held_metrics = ab_metrics(row, sessions=held)
        block = held_out_block(held_metrics, primary)
        if block is not None:
            stored["held_out"] = block
    current["verdict"] = stored
    artifact: dict[str, Any] = {"rounds": rounds}
    if design and stored.get("decided_at_n"):
        # freeze the fixed-n decision (without the bulky metrics)
        artifact["design"] = {**design, "decision": {
            k: v for k, v in stored.items() if k not in ("metrics", "recorded_at")}}
    _update(canary_id, stage="verdict", artifact=artifact)
    return stored


def act_advance(
    canary_id: str,
    progress: Progress,
    *,
    allow_non_significant: bool,
) -> dict[str, Any]:
    row = _get(canary_id)
    assert_verdict_allows(row, allow_non_significant=allow_non_significant)
    setup = copy.deepcopy(row.artifacts["setup"])
    abtest = dict(row.artifacts.get("abtest") or {})
    next_stage = int(setup["ramp_stage"]) + 1
    control_weight, treatment_weight = RAMP_WEIGHTS[next_stage]
    variants = routing.reweight(
        abtest.get("variants") or routing.target_variants(
            setup["champion"]["target_name"], setup["challenger"]["target_name"]),
        control_weight=control_weight, treatment_weight=treatment_weight,
    )
    progress(step("shifting_traffic",
                  f"shifting live traffic to {control_weight}/{treatment_weight}…",
                  control=control_weight, treatment=treatment_weight))
    db = SessionLocal()
    try:
        # only the weights and the stage, on the row as it is at this write: a split that
        # was stopped or moved since the read above is not written back
        fresh = _running_row(db, canary_id)
        if rollback_began(fresh):
            raise AppError("canary.stage_not_ready", ROLLBACK_BEGAN_REASON, status_code=409)
        setup = copy.deepcopy(fresh.artifacts["setup"])
        if int(setup["ramp_stage"]) != next_stage - 1:
            raise AppError("canary.stage_not_ready",
                           "the canary moved to another stage while this advance ran",
                           status_code=409)
        abtest = {**(fresh.artifacts.get("abtest") or {}), "variants": variants}
        setup.update(ramp_stage=next_stage, weights=routing.weights_of(variants))
        _apply(db, canary_id, stage="ramp", artifact={"setup": setup, "abtest": abtest})
        db.commit()
    finally:
        db.close()
    return {"ramp_stage": next_stage, "weights": setup["weights"]}


def act_complete(
    canary_id: str,
    progress: Progress,
    *,
    allow_non_significant: bool,
) -> dict[str, Any]:
    """Promote (DEFAULT is production truth): record production = candidate in
    the ledger and end the split, in one commit.

    Setup's mint already auto-rolled the runtime's DEFAULT endpoint to the candidate
    version, so once routing stops naming endpoints production (invoked direct-ARN via
    DEFAULT) serves the candidate — no stable endpoint repoint. The ledger's version, its
    snapshot, the STOPPED A/B row and ``completed`` are written together: a promotion that
    fails leaves the split as it was, and one that succeeds never leaves a ledger that
    says candidate beside a canary that still splits. Endpoint teardown happens in cleanup.
    """
    row = _get(canary_id)
    _refuse_system_subject(row, "complete")
    refuse_publish_during_deploy(row, "complete")  # before the A/B stop
    refuse_stale_base(row, "complete")  # the base must still be production
    if rollback_began(row):  # the route's answer again, under the thread's own read
        raise AppError("canary.stage_not_ready", ROLLBACK_BEGAN_REASON, status_code=409)
    assert_verdict_allows(
        row, allow_non_significant=allow_non_significant, terminal=True
    )
    decided = locked_verdict(row)  # before anything is written
    setup = row.artifacts["setup"]
    meta = row.artifacts["agent_meta"]
    stopped = _ab_row_at(row.artifacts.get("abtest"), routing.STOPPED)
    result = {
        "winner": "challenger",
        "promoted_version": setup["v_candidate"],
        "ab_test_status": stopped.get("execution_status"),
        "completed_at": _now(),
        "completed_at_stage": int(setup.get("ramp_stage", 0)),
        # additive: the verdict promoted on and whether the override carried it
        **decided,
    }
    progress(step("recording_promotion",
                  "recording promotion in the ledger (production = candidate)…"))
    db = SessionLocal()
    try:
        # the check above again, where it cannot go stale before the commit
        if rollback_began(_running_row(db, canary_id)):
            raise AppError("canary.stage_not_ready", ROLLBACK_BEGAN_REASON, status_code=409)
        agent = db.get(Agent, meta["id"])
        if agent is None or agent.status == "deleted":
            raise RuntimeError("the agent behind this canary no longer exists")
        agent.spec = copy.deepcopy(row.artifacts["edited_spec"])
        agent.version = setup["v_candidate"]
        # a canary win is a publish like any other (no deployment row, though): the
        # promoted spec joins the snapshot history, stamped with the version it made
        # live (upstream #277); `_mark_minted_version_applied` commits it below
        snap = snapshots.record_snapshot(
            db, agent, actor=_canary_actor(row), note=snapshots.NOTE_CANARY_PROMOTED
        )
        snap.aws_version = str(setup["v_candidate"])
        # The split ends where the ledger starts saying candidate — the same commit. Until
        # it lands routing splits as before; from it on nothing is named and DEFAULT serves.
        _apply(
            db, canary_id, status="completed", stage="complete",
            artifact={"complete": result, **({"abtest": stopped} if stopped else {})},
            # the experiment is over — its arm configs stop judging traffic
            disable_online=context_for_workspace(row.workspace_id),
        )
        # the live version is the candidate — its policy context (the carrier) is
        # what `policy_applied` / `policy_stale` must describe from now on (commits)
        _mark_minted_version_applied(  # `policy_narrowing`: the key a stored row may carry instead
            db, agent, setup.get("deploy_policy") or setup.get("policy_narrowing"),
            setup.get("package"), canary_id=canary_id,
        )
    finally:
        db.close()
    return result


def _spec_digest(spec: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(spec, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _restore_awaited(row: RuntimeCanary, agent: Agent, control: Any) -> dict[str, Any] | None:
    """The restore version an earlier attempt of this rollback published and did not see
    DEFAULT arrive on (``artifacts.restore_pending``), while it still is the build of the
    ledger's spec and the runtime's newest version (a re-publish beside the rollback that
    published and then failed moved the runtime past it). None: this attempt publishes."""
    pending = (row.artifacts or {}).get("restore_pending") or {}
    if pending.get("spec_sha256") != _spec_digest(agent.spec):
        return None
    if canary_infra.current_version(control, agent.resource_id) != str(pending["version"]):
        return None
    return pending


def _canary_actor(row: RuntimeCanary) -> creators.Creator | None:
    """Who a canary's ledger publish is attributed to: the canary's creator (the
    action thread carries no request identity); None falls back to the agent's."""
    if row.created_by is None and row.created_by_name is None:
        return None
    return creators.Creator(user_id=row.created_by, name=row.created_by_name)


def act_rollback(canary_id: str, progress: Progress) -> dict[str, Any]:
    """Rollback (roll-forward): take everybody off the candidate, re-publish the
    agent's CURRENT (unchanged) spec so DEFAULT rolls forward off the rejected candidate
    back to v_current behavior, and only then let DEFAULT serve.

    Setup's mint auto-rolled DEFAULT to the rejected candidate, so DEFAULT must not serve
    until it is READY on the restore version. Stopping the split does not release
    production: a running canary with a STOPPED split sends every session — the ones that
    were on the candidate too — to the stable endpoint (``routing.owner_from_canary``).
    That holds through the build, a build that fails and a backend restart, because it is
    the ledger row that says so. Re-publishing the unchanged ledger spec mints a new
    version whose behavior == v_current; the commit that records it (ledger version,
    snapshot, ``rolled_back``) is the one that ends routing, so DEFAULT — and
    ``current_version`` — is production truth from that commit on.

    A publish starts DEFAULT's move again, so an attempt that published and did not see
    DEFAULT arrive leaves the version on the row (``artifacts.restore_pending``) and the
    next attempt waits for that one. It publishes again only when the ledger's spec is no
    longer the one that was built, when the runtime's newest version is no longer that one,
    or when the wait ended on anything but its deadline (an endpoint that failed does not
    become READY by being waited for).
    """
    row = _get(canary_id)
    _refuse_system_subject(row, "rollback")
    refuse_publish_during_deploy(row, "rollback")  # before the A/B stop / mint
    refuse_stale_base(row, "rollback")  # the base must still be production
    meta = row.artifacts["agent_meta"]
    workspace = context_for_workspace(row.workspace_id)
    control = control_client(workspace)
    db = SessionLocal()
    try:
        agent = db.get(Agent, meta["id"])
        if agent is None or agent.status == "deleted":
            raise RuntimeError("the agent behind this canary no longer exists")
        current_spec = AgentSpec(**agent.spec)
    finally:
        db.close()

    # The decision is made and everything that can refuse it has: nobody is served the
    # rejected candidate from here on, and the experiment is over — its arm configs stop
    # judging (with the split stopped the control arm's would otherwise judge
    # all of production). A partial setup (failed mid-way) has no A/B row yet and is on the
    # stable endpoint already; the roll-forward below runs either way, so DEFAULT is
    # restored to v_current whether or not the candidate was ever minted.
    stopped = _ab_row_at(row.artifacts.get("abtest"), routing.STOPPED)
    if stopped:
        if not rollback_began(row):
            progress(step("stopping_ab_test", "stopping the Runtime canary A/B test…"))
        # written on a retry as well: a row an earlier build stopped still has its configs on
        _update(canary_id, artifact={"abtest": stopped}, disable_online=workspace)

    pending = _restore_awaited(row, agent, control)
    if pending is None:
        # mint_candidate_version doubles as a generic "build this spec into a new
        # runtime version" helper — re-publishing v_current's unchanged spec rolls
        # DEFAULT off the rejected candidate back to current behavior.
        progress(step("rolling_forward",
                      "rolling production forward off the rejected candidate…"))
        mint_ctx = _mint_stage_ctx(agent, canary_id, workspace, progress)
        _, minted, minted_key = canary_infra.mint_candidate_version(
            agent=agent, edited_spec=current_spec, control_client=control,
            workspace=workspace, log=progress, canary_id=canary_id,
            role=canary_infra.RESTORE_ROLE, stage_ctx=mint_ctx,
        )
        pending = {"version": minted, "s3_key": minted_key,
                   "spec_sha256": _spec_digest(agent.spec),
                   "deploy_policy": _minted_narrowing(mint_ctx),
                   "package": _minted_package(mint_ctx), "published_at": _now()}
        _update(canary_id, artifact={"restore_pending": pending})
    v_restored, restored_key = pending["version"], pending["s3_key"]
    # The runtime is READY; what production is handed to is its DEFAULT endpoint, which
    # moves to the new version in an update of its own. Not there yet → the rollback fails
    # here, still on the stable endpoint, and is retried.
    default_seen: list[dict[str, Any]] = []
    try:
        canary_infra.wait_default_serves(
            control, runtime_id=agent.resource_id, version=v_restored, log=progress,
            observed=default_seen)
    except Exception as exc:
        # the error text names the last state only; what DEFAULT was seen doing before the
        # wait gave up is kept for whoever looks into it (a slow DEFAULT above all) — a
        # note that cannot be written must not replace the wait's own error
        note: dict[str, Any] = {"default_endpoint_seen": default_seen}
        last = default_seen[-1] if default_seen else {}
        settled_elsewhere = (last.get("status") == "READY" and last.get("target_version") is None
                             and last.get("live_version") != str(v_restored))
        # Waiting again only helps while DEFAULT can still arrive: not after a failure, and
        # not when it reads READY on another version without naming one it is moving to
        if not isinstance(exc, TimeoutError) or settled_elsewhere:
            note["restore_pending"] = None  # the retry publishes again
        with contextlib.suppress(Exception):
            _update(canary_id, artifact=note)
        raise
    result = {
        "winner": "champion",
        "restored_version": v_restored,
        "restored_s3_key": restored_key,
        # what DEFAULT was seen doing before production was handed to it (status, live and
        # target version, when) — the progress line is gone once the action ends; a wait
        # that failed left its own under `artifacts.default_endpoint_seen`
        "default_endpoint": default_seen,
        "ab_test_status": stopped.get("execution_status"),
        "rolled_back_at": _now(),
    }
    db = SessionLocal()
    try:
        # DEFAULT serves the restore version: `rolled_back` ends routing in the commit that
        # records it. A failure here leaves the canary running and on the stable endpoint,
        # with a ledger version that did not move — the rollback can be retried. Written
        # only onto a canary that is still running (never over a promotion).
        _running_row(db, canary_id)
        _apply(
            db, canary_id, status="rolled_back", stage="rollback",
            artifact={"rollback": result, "restore_pending": None},
            disable_online=workspace,
        )
        fresh = db.get(Agent, meta["id"])
        if fresh is None:
            db.commit()
        else:
            fresh.version = v_restored
            if fresh.status == "failed":
                # a re-publish beside this rollback failed inside its deploy stage; DEFAULT
                # was just seen READY on the restored version, which is a verified live one
                fresh.status, fresh.error = "active", None
            # The roll-forward is a publish that changes
            # the live version — it records its own snapshot row like the promote does
            # (architecture.md "Spec snapshots"), stamped with the version it made live;
            # `_mark_minted_version_applied` commits it below
            snap = snapshots.record_snapshot(
                db, fresh, actor=_canary_actor(row), note=snapshots.NOTE_CANARY_ROLLED_BACK
            )
            snap.aws_version = str(v_restored)
            # the restored version is the package it was minted as
            _mark_minted_version_applied(
                db, fresh, pending["deploy_policy"], pending.get("package"),
                canary_id=canary_id,
            )
    finally:
        db.close()
    return result


def _owned_resources(row: RuntimeCanary) -> tuple[list[str], list[str]]:
    """``(endpoint names, online-eval config ids)`` this canary stands up."""
    setup = row.artifacts.get("setup") or {}
    endpoints = [
        name for name in (setup.get("stable_endpoint"), setup.get("treatment_endpoint"))
        if name
    ]
    online_eval_ids = sorted({
        target["online_eval_id"]
        for target in (setup.get("champion") or {}, setup.get("challenger") or {})
        if target.get("online_eval_id")
    })
    return endpoints, online_eval_ids


def _cleanup_candidate_objects(
    row: RuntimeCanary,
    control: Any,
    workspace: WorkspaceContext,
    progress: Progress,
) -> list[dict[str, str]]:
    """Delete the zips this canary uploaded, except the one behind the version
    production is running.

    Both mints (candidate at setup, restore at rollback) leave a ~37MB object in
    the artifacts bucket, and the canary owns them. AWS does not
    document whether a published runtime version keeps reading its S3 artifact,
    so the live version's object is always kept — deleting only superseded
    objects is safe either way. Live is the runtime's newest version and the one
    DEFAULT serves: DEFAULT can still be on a version while a newer one is being
    rolled out. A row that recorded no keys has nothing to delete
    and is reported as such.
    """
    setup = row.artifacts.get("setup") or {}
    rollback = row.artifacts.get("rollback") or {}
    pending = row.artifacts.get("restore_pending") or {}  # a rollback that did not finish
    owned = [
        (setup.get("candidate_s3_key"), str(setup.get("v_candidate") or "")),
        (rollback.get("restored_s3_key") or pending.get("s3_key"),
         str(rollback.get("restored_version") or pending.get("version") or "")),
    ]
    owned = [(key, version) for key, version in owned if key]
    if not owned:
        return []
    runtime_id = setup.get("runtime_id")
    live: set[str] = set()
    try:
        if runtime_id:
            live.add(canary_infra.current_version(control, runtime_id))
            default = canary_infra.default_endpoint_state(control, runtime_id)
            if "error" in default:
                raise RuntimeError(f"endpoint DEFAULT could not be read ({default['error']})")
            live.add(str(default.get("live_version")))
    except Exception as exc:  # unknown live version → keep every object
        return [{
            "category": f"s3:{key}",
            "status": "skipped",
            "detail": "live version unknown: "
                      + reported_error(exc, "canary cleanup: reading the live version failed"),
        } for key, _ in owned]

    results: list[dict[str, str]] = []
    for key, version in owned:
        if version and version in live:
            results.append({
                "category": f"s3:{key}",
                "status": "skipped",
                "detail": f"artifact of the live version {version}",
            })
            continue
        try:
            progress(step("deleting_artifact", f"deleting candidate artifact s3://…/{key}",
                          key=key))
            canary_infra.delete_object_quiet(key, workspace)
            results.append({"category": f"s3:{key}", "status": "deleted", "detail": ""})
        except Exception as exc:
            results.append({
                "category": f"s3:{key}",
                "status": "skipped",
                "detail": reported_error(exc, f"canary cleanup: delete of {key} failed"),
            })
    return results


def act_cleanup(
    canary_id: str,
    progress: Progress,
) -> list[dict[str, str]]:
    """Tear down this canary's split: stop the A/B row, delete BOTH named endpoints
    (and wait, bounded, until they stop being listed), the per-arm
    online-eval configs, the session assignments and the superseded zips.
    Production is invoked via the runtime's DEFAULT endpoint, so neither the stable nor
    the treatment endpoint is needed post-canary.

    A canary that is still ``running`` may be routing: every session of a begun rollback,
    or of a setup that stopped half-way, goes to its stable endpoint. So the FIRST write
    releases it (``routing.RELEASED_KEY``) — from that commit the invoke chain names no
    endpoint — and only then are the endpoints deleted. For a begun rollback the release is
    decided here, on a read of DEFAULT made for it (:func:`_default_for_release`; refused →
    nothing was touched), and that reading, with the restore version that was awaited, is
    kept as ``artifacts.rollback_abandoned``. A cleanup that fails after the release leaves
    a canary that routes nothing and accepts the cleanup again."""
    row = _get(canary_id)
    setup = row.artifacts.get("setup") or {}
    workspace = context_for_workspace(row.workspace_id)
    control = control_client(workspace)
    if row.status == "running" and not routing.released(row):
        release: dict[str, Any] = {routing.RELEASED_KEY: _now()}
        if rollback_began(row):
            release["rollback_abandoned"] = {
                "at": release[routing.RELEASED_KEY],
                "restore_version": (row.artifacts.get("restore_pending") or {}).get("version"),
                "default_endpoint": _default_for_release(row, setup),
            }
        _update(canary_id, artifact=release)
    endpoint_names, online_eval_ids = _owned_resources(row)
    progress(step("tearing_down",
                  "tearing down the canary's A/B test, online evals and endpoints…"))
    results: list[dict[str, str]] = []
    abtest = row.artifacts.get("abtest") or {}
    if abtest.get("ab_test_id"):
        set_ab_execution_status(canary_id, routing.STOPPED)
        results.append({"category": f"abtest:{abtest['ab_test_id']}", "status": "deleted",
                        "detail": "local A/B row STOPPED"})
    if online_eval_ids:
        try:
            _online().delete_for_owner(workspace, canary_id)
            results.extend({"category": f"online-eval:{config_id}", "status": "deleted",
                            "detail": ""} for config_id in online_eval_ids)
        except Exception as exc:  # noqa: BLE001 — per-category tolerance
            # a config it could not delete is DISABLED by the `cleaned` write
            reason = reported_error(
                exc, f"canary cleanup: delete of the online configs of {canary_id} failed")
            results.extend({"category": f"online-eval:{config_id}", "status": "skipped",
                            "detail": f"{reason} (kept, DISABLED)"}
                           for config_id in online_eval_ids)
    runtime_id = setup.get("runtime_id")
    deleted_endpoints: list[str] = []
    for endpoint_name in endpoint_names:
        if not runtime_id:
            continue
        try:
            canary_infra.delete_endpoint_quiet(
                control,
                runtime_id=runtime_id,
                endpoint_name=endpoint_name,
                log=progress,
            )
            results.append(
                {"category": f"endpoint:{endpoint_name}", "status": "deleted", "detail": ""}
            )
            deleted_endpoints.append(endpoint_name)
        except Exception as exc:
            results.append({
                "category": f"endpoint:{endpoint_name}",
                "status": "skipped",
                "detail": reported_error(
                    exc, f"canary cleanup: delete of endpoint {endpoint_name} failed"),
            })
    # the deletes above are accepted, not finished — wait (bounded; this runs
    # on the action's background thread) until the names stop being listed, so `cleaned`
    # means gone. Whatever is still listed at the deadline is recorded, not hidden.
    endpoints_pending: list[str] = []
    if runtime_id and deleted_endpoints:
        timeout_s = get_settings().canary_cleanup_endpoints_gone_timeout_s
        progress(step(
            "waiting_endpoints_gone",
            f"waiting up to {timeout_s}s for {', '.join(deleted_endpoints)} to disappear…",
            timeout_s=timeout_s, endpoints=list(deleted_endpoints)))
        endpoints_pending = canary_infra.wait_endpoints_gone(
            control,
            runtime_id=runtime_id,
            endpoint_names=deleted_endpoints,
            timeout_s=timeout_s,
            log=progress,
        )
        gone = [name for name in deleted_endpoints if name not in endpoints_pending]
        detail = f"{', '.join(gone)} gone" if gone else ""
        if endpoints_pending:
            detail += (f"{'; ' if detail else ''}still listed after {timeout_s}s: "
                       f"{', '.join(endpoints_pending)} (DELETING is eventually consistent)")
        results.append({"category": "endpoints-gone",
                        "status": "skipped" if endpoints_pending else "deleted",
                        "detail": detail})
    dropped = routing.delete_assignments(canary_id)
    results.append({"category": "assignments", "status": "deleted",
                    "detail": f"{dropped} session assignment(s)"})
    results.extend(_cleanup_candidate_objects(row, control, workspace, progress))
    # every step's `detail` may quote an exception; `artifacts` is plain JSON (code reads
    # the ids in it back), so the record for people is masked here, where it is written
    results = masked(results)
    artifact: dict[str, Any] = {"cleanup": results}
    if endpoints_pending:
        artifact["endpoints_pending"] = endpoints_pending
    _update(
        canary_id,
        status="cleaned",
        stage="cleanup",
        artifact=artifact,
        disable_online=workspace,  # whatever the teardown left stops judging
    )
    return results


# ─── reading a cleanup's outcome ─────────────────────────────────────────────────
def cleanup_blockers(results: list[dict[str, str]]) -> list[dict[str, str]]:
    """The cleanup results that leave a canary-owned resource behind. ``skipped`` is
    never success; the exceptions are a candidate zip kept because it backs the live
    version (``s3:`` — not a dependency of anything, removed once the agent is gone) and
    the ``endpoints-gone`` wait marker."""
    return [r for r in results
            if r.get("status") == "skipped"
            and not str(r.get("category", "")).startswith("s3:")
            and r.get("category") != "endpoints-gone"]
