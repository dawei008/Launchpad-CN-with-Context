"""Console API for per-agent online evaluation configs (`/api/eval/online`)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import AppError
from app.evaluation import log_sources, online, privacy
from app.evaluation.online_evaluators import ONLINE_EVAL_MAX, refuse_hidden_evaluators
from app.evaluation.routers import LogSource
from app.models.ledger import Agent
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import agent_access, session_visibility
from app.services.creators import Creator
from app.services.visibility import Viewer, require_viewer

router = APIRouter(prefix="/api/eval/online", tags=["evaluation-online"])

Operator = Literal[
    "Equals", "NotEquals", "GreaterThan", "LessThan",
    "GreaterThanOrEqual", "LessThanOrEqual", "Contains", "NotContains",
]


class FilterValue(BaseModel):
    stringValue: str | None = Field(default=None, min_length=1, max_length=1024)
    doubleValue: float | None = None
    booleanValue: bool | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> FilterValue:
        given = [v for v in (self.stringValue, self.doubleValue, self.booleanValue)
                 if v is not None]
        if len(given) != 1:
            raise ValueError("exactly one of stringValue / doubleValue / booleanValue")
        return self


class FilterSpec(BaseModel):
    key: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,256}$")
    operator: Operator
    value: FilterValue

    def payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "operator": self.operator,
            "value": self.value.model_dump(exclude_none=True),
        }


class OnlineConfigCreate(BaseModel):
    # exactly one target: a platform agent, or a CloudWatch log source (
    # Global's cloudWatchLogs {logGroupNames ≤ 10, serviceNames}; the batch run's shape)
    agent_id: str | None = None
    log_source: LogSource | None = None
    mode: Literal["scores", "insights"] = "scores"
    # scores mode: 1..10 evaluators; insights mode: 1..3 insight ids (+ frequencies)
    evaluators: list[str] | None = Field(default=None, max_length=ONLINE_EVAL_MAX)
    insights: list[str] | None = Field(default=None, max_length=3)
    clustering_frequencies: list[str] = Field(default_factory=list, max_length=3)
    # None → 10 (scores, console default) / 100 (insights, AWS default)
    sampling_percentage: float | None = Field(default=None, ge=0.01, le=100.0)
    session_timeout_minutes: int = Field(default=15, ge=1, le=1440)
    filters: list[FilterSpec] = Field(default_factory=list, max_length=online.MAX_FILTERS)
    description: str | None = Field(default=None, max_length=200)
    enable_on_create: bool = True

    @model_validator(mode="after")
    def _one_analysis_kind(self) -> OnlineConfigCreate:
        if bool(self.agent_id) == bool(self.log_source):
            raise ValueError("exactly one target required: agent_id or log_source")
        if self.mode == "insights":
            if self.evaluators:
                raise ValueError("insights mode takes no evaluators")
            if not self.insights:
                raise ValueError("insights mode needs 1..3 insights")
        else:
            if self.insights or self.clustering_frequencies:
                raise ValueError("scores mode takes no insights / clustering_frequencies")
            if not self.evaluators:
                raise ValueError("scores mode needs 1..10 evaluators")
        return self


class OnlineConfigPatch(BaseModel):
    # an unknown or protected key (`agent_id`, `mode`, `config_id`,
    # a typo) is 422 `validation.invalid_request`, never silently ignored — the console's
    # `patchBody` sends only the keys below.
    model_config = ConfigDict(extra="forbid")

    description: str | None = Field(default=None, max_length=200)
    evaluators: list[str] | None = Field(default=None, min_length=1, max_length=ONLINE_EVAL_MAX)
    insights: list[str] | None = Field(default=None, min_length=1, max_length=3)
    clustering_frequencies: list[str] | None = Field(default=None, max_length=3)
    sampling_percentage: float | None = Field(default=None, ge=0.01, le=100.0)
    session_timeout_minutes: int | None = Field(default=None, ge=1, le=1440)
    filters: list[FilterSpec] | None = Field(default=None, max_length=online.MAX_FILTERS)


class ReportStart(BaseModel):
    range: Literal["1h", "6h", "24h", "7d"] = "24h"


def _agent_in(
    db: Session, ws: WorkspaceScope, agent_id: str, viewer: Viewer = Viewer.ALL
) -> Agent:
    """An active agent of this workspace the caller may see; a foreign, missing or
    isolation-hidden id answers 400 ``agent.not_active`` alike."""
    agent = agent_access.agent_in(db, ws.id, agent_id, viewer=viewer)
    if agent is None or agent.status != "active":
        raise AppError("agent.not_active", "agent must be active", status_code=400)
    return agent


@router.get("")
def list_configs(
    scope: str = Query("mine", pattern="^(mine|all)$"),
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """A member's list is the configurations THEY created by default (`scope=mine`);
    `scope=all` lists every one they may open by id — also the ones on an agent they
    created (`online.config_visible`). An administrator is listed everything either
    way."""
    configs = online.list_configs(db, ws, viewer=viewer)
    if scope == "mine" and viewer.member:
        configs = [c for c in configs
                   if c.get("created_by") and c["created_by"] == viewer.user_id]
    return {"configs": configs, "total": len(configs)}


@router.post("", status_code=201)
def create_config(
    req: OnlineConfigCreate,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    agent = _agent_in(db, ws, req.agent_id, viewer) if req.agent_id else None
    if req.log_source:  # this environment's logs only (`evaluation/log_sources.py`)
        log_sources.require_in_environment(
            db, ws.id, req.log_source.service_name, req.log_source.log_group_names,
            code="online_eval.log_source_not_in_environment")
    # a custom evaluator hidden from the caller is refused like an unknown one
    refuse_hidden_evaluators(db, ws.id, viewer, req.evaluators, code_prefix="online_eval")
    default_sampling = 100.0 if req.mode == "insights" else 10.0
    return online.create_config(
        db, ws, agent,
        log_source=req.log_source.model_dump() if req.log_source else None,
        mode=req.mode,
        evaluators=req.evaluators,
        insights=req.insights,
        clustering_frequencies=req.clustering_frequencies,
        sampling_percentage=(
            default_sampling if req.sampling_percentage is None else req.sampling_percentage
        ),
        session_timeout_minutes=req.session_timeout_minutes,
        filters=[f.payload() for f in req.filters],
        description=req.description,
        enable_on_create=req.enable_on_create,
        creator=Creator.of_request(request),
    )


@router.get("/{config_id}")
def get_config(
    config_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.get_config(db, ws, config_id, viewer=viewer)


@router.patch("/{config_id}")
def patch_config(
    config_id: str,
    req: OnlineConfigPatch,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    patch = req.model_dump(exclude_none=True)
    if "filters" in patch:
        patch["filters"] = [f.payload() for f in req.filters or []]
    return online.patch_config(db, ws, config_id, patch, viewer=viewer,
                               identity=require_identity(request))


@router.get("/{config_id}/reports")
def list_reports(
    config_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.reports(db, ws, config_id, viewer=viewer)


@router.post("/{config_id}/reports", status_code=202)
def run_report(
    config_id: str,
    req: ReportStart,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.start_report(
        db, ws, config_id, req.range, creator=Creator.of_request(request), viewer=viewer,
        reader=session_visibility.reader_of_request(request),
    )


@router.get("/{config_id}/reports/{batch_id}")
def report_detail(
    config_id: str,
    batch_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: privacy.Reader = Depends(privacy.require_reader),
) -> dict[str, Any]:
    detail = online.report_detail(db, ws, config_id, batch_id, viewer=viewer)
    # the report is an insights run: the clusters that include another member's
    # conversation keep their counts and lose their text (privacy.py)
    reader = reader.on(online.agent_of(db, ws, config_id))
    return {**detail, "insights": privacy.run_insights(detail.get("insights"), reader)}


@router.post("/{config_id}/pause")
def pause_config(
    config_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.set_execution_status(db, ws, config_id, enabled=False, viewer=viewer,
                                       identity=require_identity(request))


@router.post("/{config_id}/resume")
def resume_config(
    config_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.set_execution_status(db, ws, config_id, enabled=True, viewer=viewer,
                                       identity=require_identity(request))


@router.delete("/{config_id}")
def delete_config(
    config_id: str,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.delete_config(db, ws, config_id, viewer=viewer,
                                identity=require_identity(request))


@router.get("/{config_id}/results")
def config_results(
    config_id: str,
    range: str = Query(default="24h"),  # noqa: A002 — mirrors the observability API
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: privacy.Reader = Depends(privacy.require_reader),
) -> dict[str, Any]:
    # An insights-mode config never writes score records, so this is simply empty
    # for it; the console reads `mode` from the detail and shows REPORTS instead.
    return privacy.online_results(online.results(db, ws, config_id, range, viewer=viewer),
                                  reader.on(online.agent_of(db, ws, config_id)))
