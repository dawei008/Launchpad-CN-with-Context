"""Evaluation-plan wizard API — ``/api/eval/plan-sources/**``.

A *source* is one generation for one Agent (``app.evaluation.plan.models``): the routes
start it, report where the background task is, and — once it is ready — carry the
reviewed plan through edit, confirmation and the one-click creation of its dataset and
evaluators.

Authorization (``core/route_policy``): every write asks for the ``eval.run`` permission,
every read for what the evaluation centre's reads ask for (``eval.run`` or
``agents.deploy``); a source is its creator's and administrators'
(``app.evaluation.plan.access`` — every other caller gets 404, whatever they hold); the
Agent a generation names must be one the caller can see (``services/agent_access``) and
its seed conversations the caller's own (``services/session_visibility``; the background
task holds them to the creator's own again when it reads them). The materialization
re-resolves the caller's account, permission and workspace grant from the database
inside the claim transaction. Every route is workspace-scoped.
"""

import json as _json
import logging
from dataclasses import replace
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.db import SQLITE_MAX_INT, get_db
from app.core.display_time import DisplayTimeJSONResponse
from app.core.errors import AppError, NotFoundError
from app.evaluation.plan import access, assets, generation, prompts
from app.evaluation.plan.models import EvalAssetOperation, EvalAssetPlan, EvalPlanSource
from app.models.ledger import Workspace
from app.routers.auth import Identity, require_identity, require_permission, resolve_identity
from app.routers.auth import enabled as auth_enabled
from app.routers.workspaces import WorkspaceScope, _authorize, require_workspace
from app.services import agent_access, creators, model_roles, session_visibility
from app.services.visibility import Viewer, require_viewer

PREFIX = "/api/eval/plan-sources"
router = APIRouter(prefix=PREFIX, tags=["evaluation-plan"])
logger = logging.getLogger("launchpad.evaluation.plan")

# Ingress cap for every write under this prefix (bytes actually received, whatever
# Content-Length says): the largest legitimate body is a plan edit (PLAN_MAX_BYTES).
PLAN_BODY_MAX_BYTES = 512_000

DISCLOSURE = (
    "Creating assets publishes the SELECTED test inputs, expected responses, assertions "
    "and evaluator rubrics of this plan to the workspace Evaluation console (Evaluation "
    "data / Evaluators), where they follow the workspace's ordinary visibility rule. The "
    "draft itself and the conversations it was seeded with stay yours. Nothing is "
    "deployed, run, synced to a dataset snapshot or invoked; created assets are "
    "registered — they have not passed."
)


class PlanBodyCap:
    """Pure ASGI middleware: refuse a plan request body above the cap while it is still
    being received — before FastAPI/Pydantic ever parse it, and without trusting a
    missing or lying Content-Length."""

    def __init__(self, app, max_bytes: int = PLAN_BODY_MAX_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith(PREFIX) \
                or scope.get("method") not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return
        received = 0
        tripped = False
        started = False

        async def capped_receive():
            nonlocal received, tripped
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    tripped = True
                    # the app sees a disconnect and stops reading; its own reaction
                    # (a 400) is swallowed below in favour of the 413
                    return {"type": "http.disconnect"}
            return message

        async def capped_send(message):
            nonlocal started
            if tripped:
                return
            started = True
            await send(message)

        try:
            await self.app(scope, capped_receive, capped_send)
        except Exception:
            if not tripped:
                raise
        if tripped and not started:
            body = _json.dumps({
                "code": "eval_plan.request_too_large",
                "message": f"request body exceeds {self.max_bytes} bytes",
                "detail": {"max_bytes": self.max_bytes},
            }).encode()
            await send({"type": "http.response.start", "status": 413,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})


def _caller(request: Request) -> Identity:
    """The resolved caller. With the login gate off every request is the fixed
    ``river`` operator (parity with the Chat playground's actor), so display names and
    approver stamps agree with the rest of the console."""
    identity = require_identity(request)
    return identity if auth_enabled() else replace(identity, username="river")


def _source(db: Session, ws: WorkspaceScope, request: Request, source_id: str) -> EvalPlanSource:
    return access.require_source(db, ws.id, _caller(request), source_id)


def source_out(row: EvalPlanSource, *, counts: dict[str, int] | None = None) -> dict[str, Any]:
    content = row.content if isinstance(row.content, dict) else {}
    detail = row.error_detail if isinstance(row.error_detail, dict) else {}
    from app.evaluation.plan import validation_codes

    return {
        "id": row.id,
        "agent_id": row.agent_id,
        "agent_name": row.agent_name,
        "agent_method": row.agent_method,
        "created_by": row.created_by,
        "created_by_name": row.created_by_name,
        "requirements": row.requirements or {},
        "seed_sessions": row.seed_sessions or [],
        "revision": row.revision,
        "content_hash": row.content_hash or None,
        "status": row.status,
        "stage": row.stage,
        "stages": list(generation.STAGES),
        "attempts": row.attempts,
        "max_attempts": generation.MAX_ATTEMPTS,
        "model_id": row.model_id,
        "error": row.error,
        "error_code": detail.get("code"),
        "error_details": validation_codes.details(detail.get("errors")),
        # what the platform repaired in the answer by itself (dropped tool names, …)
        "notes": list(detail.get("notes") or []),
        "summary": content.get("summary") or "",
        "golden_tests": len(content.get("golden_tests") or []),
        "evaluator_recommendations": len(content.get("evaluator_recommendations") or []),
        "tool_catalog": {
            "open": bool((row.catalog or {}).get("open")),
            "names": len((row.catalog or {}).get("names") or []),
            "patterns": len((row.catalog or {}).get("patterns") or []),
        } if row.catalog else None,
        **({"plans": counts.get("plans", 0), "operations": counts.get("operations", 0)}
           if counts is not None else {}),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


class RequirementText(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=1, max_length=32)
    # what the Agent must do well / must never do — optional, strongly recommended
    should_do: str = Field(default="", max_length=prompts.MAX_REQUIREMENT_CHARS)
    must_not: str = Field(default="", max_length=prompts.MAX_REQUIREMENT_CHARS)
    # the language the scenarios are written in (the console's language)
    language: str = Field(default=prompts.DEFAULT_LANGUAGE, pattern=r"^(zh|en)$")
    # the caller's own conversations with this Agent, offered as seeds
    session_ids: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=generation.MAX_SEED_SESSIONS)


@router.get("")
def list_plan_sources(
    request: Request,
    agent_id: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=SQLITE_MAX_INT),
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The caller's generations in this workspace (an administrator: everyone's), newest
    first. Ledger-only."""
    identity = _caller(request)
    query = db.query(EvalPlanSource).filter(EvalPlanSource.workspace_id == ws.id)
    mine = access.user_clause(identity)
    if mine is not None:
        query = query.filter(mine)
    if agent_id:
        query = query.filter(EvalPlanSource.agent_id == agent_id)
    total = query.count()
    rows = query.order_by(EvalPlanSource.created_at.desc()).offset(offset).limit(limit).all()
    ids = [r.id for r in rows]
    plans: dict[str, int] = {}
    operations: dict[str, int] = {}
    if ids:
        for (sid,) in db.query(EvalAssetPlan.source_id).filter(
                EvalAssetPlan.source_id.in_(ids)).all():
            plans[sid] = plans.get(sid, 0) + 1
        for sid, status in db.query(EvalAssetOperation.source_id,
                                    EvalAssetOperation.status).filter(
                EvalAssetOperation.source_id.in_(ids)).all():
            if status != "cleaned":
                operations[sid] = operations.get(sid, 0) + 1
    return {
        "sources": [source_out(r, counts={"plans": plans.get(r.id, 0),
                                          "operations": operations.get(r.id, 0)})
                    for r in rows],
        "total": total,
    }


@router.post("", status_code=202)
def start_plan_source(
    req: RequirementText,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Start one generation for an Agent the caller can see: 202 with the queued source;
    a background task writes its progress onto the row (``GET …/{source_id}``). Nothing
    is created in the workspace."""
    require_permission(request, assets.PERMISSION)  # belt and braces with ROUTE_POLICY
    identity = _caller(request)
    agent = agent_access.agent_in(db, ws.id, req.agent_id, viewer=viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    if agent.system_key:
        raise AppError("eval_plan.system_agent",
                       "an evaluation plan is generated for an Agent of your own, not for a "
                       "platform preset", {"agent_id": agent.id}, status_code=422)
    model_roles.require("agent_default")  # the model that writes the plan
    seeds = generation.seed_rows(
        db, ws.id, agent.id, req.session_ids,
        session_visibility.reader_of_request(request),
    )
    row = generation.start(
        db, workspace_id=ws.id, agent=agent, creator=creators.Creator.of(identity),
        should_do=req.should_do, must_not=req.must_not, language=req.language, seeds=seeds,
    )
    generation.start_async(row.id)
    logger.info("evaluation plan %s: generation queued for agent %s", row.id, agent.id)
    return {"source": source_out(row)}


@router.get("/{source_id}")
def get_plan_source(
    source_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """One generation: where the background task is, why it failed, what it produced.
    Ledger-only."""
    return {"source": source_out(_source(db, ws, request, source_id))}


@router.post("/{source_id}/generate", status_code=202)
def restart_plan_source(
    source_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Start a FAILED generation again on the same row (same Agent, requirements, seeds)."""
    require_permission(request, assets.PERMISSION)
    model_roles.require("agent_default")
    row = generation.restart(db, _source(db, ws, request, source_id))
    generation.start_async(row.id)
    return {"source": source_out(row)}


@router.delete("/{source_id}")
def delete_plan_source(
    source_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Discard a generation and its plan drafts. Refused while it is being generated and
    once assets were created from it (clean those up first — the operation is the record
    of what was created)."""
    require_permission(request, assets.PERMISSION)
    row = _source(db, ws, request, source_id)
    if row.status in generation.ACTIVE:
        raise AppError("eval_plan.generation_in_progress",
                       "the plan is still being generated", {"source_id": row.id},
                       status_code=409)
    kept = [op.id for op in assets.operations_of(db, row.id) if op.status != "cleaned"]
    if kept:
        raise AppError("eval_plan.source_in_use",
                       "assets were created from this plan — clean them up before "
                       "discarding it", {"operation_ids": kept}, status_code=409)
    db.query(EvalAssetOperation).filter(EvalAssetOperation.source_id == row.id).delete()
    db.query(EvalAssetPlan).filter(EvalAssetPlan.source_id == row.id).delete()
    db.delete(row)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# the reviewed evaluation-assets plan and its materialization
# ---------------------------------------------------------------------------


class PlanEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: dict[str, Any]


class PlanMaterialize(BaseModel):
    plan_revision: int = Field(ge=1, le=SQLITE_MAX_INT)
    plan_hash: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    # the person saw the disclosure: selected test content / rubrics become workspace
    # resources (the draft and the seed conversations do not)
    acknowledge_disclosure: bool


def _plan_state(db: Session, row: EvalPlanSource, *, admin: bool) -> dict[str, Any]:
    ops = {op.plan_id: op for op in assets.operations_of(db, row.id)}
    plans = assets.plans_of(db, row.id)
    content = row.content if isinstance(row.content, dict) else {}
    return {
        "source": source_out(row),
        # the generated test scenarios: what a blocked one is re-drafted from
        "golden_tests": list(content.get("golden_tests") or []),
        "plans": [assets.plan_out(p, ops.get(p.id)) for p in plans],
        "operations": [assets.operation_out(op, admin=admin) for op in ops.values()],
        "disclosure": DISCLOSURE,
    }


@router.get("/{source_id}/plan")
def get_evaluation_plan(
    source_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Ledger-only: every plan revision of the source and the recorded materialization
    operations (no AWS read, no AWS write)."""
    return _plan_state(db, _source(db, ws, request, source_id),
                       admin=_caller(request).is_admin)


@router.post("/{source_id}/plan/prepare", status_code=201)
def prepare_evaluation_plan(
    source_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Draft a fresh platform plan revision from the source (discarding the edits of the
    current draft). No resource side effects."""
    require_permission(request, assets.PERMISSION)
    identity = _caller(request)
    row = _source(db, ws, request, source_id)
    plan = assets.prepare_plan(db, row, created_by=identity.username)
    return {"plan": assets.plan_out(plan, None), **_plan_state(db, row, admin=identity.is_admin)}


@router.put("/{source_id}/plan")
def edit_evaluation_plan(
    source_id: str,
    req: PlanEdit,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """An edit is a NEW plan revision (draft or invalid with its errors)."""
    require_permission(request, assets.PERMISSION)
    identity = _caller(request)
    row = _source(db, ws, request, source_id)
    plan = assets.edit_plan(db, row, req.content, created_by=identity.username)
    return {"plan": assets.plan_out(plan, None), **_plan_state(db, row, admin=identity.is_admin)}


@router.post("/{source_id}/plan/materialize")
def materialize_evaluation_plan(
    source_id: str,
    req: PlanMaterialize,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> Any:
    """Claim exactly one plan revision/hash for materialization. 202 when this call
    created the operation (worker launched), 200 with the recorded operation for a
    repeated / concurrent request. Creates a local Dataset, local evaluator rows and —
    only with ``eval_code_evaluators_enabled`` — one Lambda + role per code evaluator;
    never deploys, runs, publishes or invokes anything."""
    require_permission(request, assets.PERMISSION)  # belt and braces with ROUTE_POLICY
    identity = _caller(request)
    if not req.acknowledge_disclosure:
        raise AppError("eval_plan.disclosure_required",
                       "acknowledge that the selected test content becomes a workspace "
                       "resource in the Evaluation console", status_code=422)
    row = _source(db, ws, request, source_id)
    # fresh re-resolution of the caller and the workspace grant at the claim boundary
    if auth_enabled():
        fresh = resolve_identity(request, db=db)
        if fresh is None or fresh.user_id != identity.user_id \
                or fresh.username != identity.username:
            raise AppError("auth.required", "Authentication required", status_code=401)
        if not assets.may_materialize(fresh):
            raise assets.permission_error()
    ws_row = db.get(Workspace, ws.id)
    if ws_row is None:
        raise AppError("workspace.not_found", "workspace not found", status_code=404)
    _authorize(db, identity, ws_row)

    def recheck(session: Session) -> Identity:
        # re-resolved from the database INSIDE the claim transaction: a permission
        # revocation, disablement or grant removal between the route check and the
        # claim is honoured
        fresh = resolve_identity(request, db=session) if auth_enabled() else _caller(request)
        if fresh is None:
            raise AppError("auth.required", "Authentication required", status_code=401)
        if not assets.may_materialize(fresh):
            raise assets.permission_error()
        fresh_ws = session.get(Workspace, ws.id)
        if fresh_ws is None:
            raise AppError("workspace.not_found", "workspace not found", status_code=404)
        _authorize(session, fresh, fresh_ws)
        return fresh if auth_enabled() else replace(fresh, username="river")

    outcome = assets.approve_plan(
        db, row, ws_row, plan_revision=req.plan_revision, plan_hash=req.plan_hash,
        approved_by=identity.username, approver_user_id=identity.user_id, recheck=recheck,
        approver_is_admin=identity.is_admin,  # the judges' visibility gate
    )
    if outcome.started or (
        outcome.operation.status in ("queued", "running")
        and assets.live_worker(outcome.operation.id) is None
    ):
        assets.start_async(outcome.operation.id)
    return DisplayTimeJSONResponse(
        status_code=202 if outcome.started else 200,
        content={"operation": assets.operation_out(outcome.operation,
                                                   admin=_caller(request).is_admin),
                 "started": outcome.started},
    )


@router.get("/{source_id}/plan/operations/{operation_id}")
def get_evaluation_operation(
    source_id: str,
    operation_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Ledger-only status (no AWS call, no mutation)."""
    row = _source(db, ws, request, source_id)
    return {"operation": assets.operation_out(assets.owned_operation(db, row, operation_id),
                                              admin=_caller(request).is_admin)}


@router.post("/{source_id}/plan/operations/{operation_id}/retry")
def retry_evaluation_operation(
    source_id: str,
    operation_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Explicit, bounded retry of a partial/failed operation: resumes the persisted
    intents (same tokens/requests); never a fresh create."""
    require_permission(request, assets.PERMISSION)
    row = _source(db, ws, request, source_id)
    op = assets.owned_operation(db, row, operation_id)
    started = assets.retry_operation(db, op)
    db.expire_all()
    return {"operation": assets.operation_out(assets.owned_operation(db, row, operation_id),
                                              admin=_caller(request).is_admin),
            "started": started}


@router.delete("/{source_id}/plan/operations/{operation_id}/assets")
def cleanup_evaluation_operation(
    source_id: str,
    operation_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Delete exactly the artifacts the operation created (evaluator rows and, when a
    code chain was built, the Lambda with its role/log group). The local Dataset stays."""
    require_permission(request, assets.PERMISSION)
    row = _source(db, ws, request, source_id)
    op = assets.owned_operation(db, row, operation_id)
    op = assets.cleanup_operation(db, op, ws.context)
    return {"operation": assets.operation_out(op, admin=_caller(request).is_admin)}
