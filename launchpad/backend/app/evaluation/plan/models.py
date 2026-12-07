"""Ledger rows of the "generate an evaluation plan" wizard (Evaluation group).

* ``eval_plan_sources`` — one generation for one Agent: who asked, for which Agent, what
  they said it must do well and must never do, the conversations they offered as seeds,
  the generated test scenarios and evaluator suggestions (``content``), the snapshot of
  the Agent's runtime tool names those are validated against (``catalog``), and the state
  of the background generation itself (``status`` / ``stage`` / ``error`` / ``log``).
  ``content`` is immutable once the row is ``ready``; a second generation is a new row.
* ``eval_asset_plans`` — the reviewed plan revisions of one source (append-only
  ``revision`` per source), each bound to the source's ``revision`` + ``content_hash``.
* ``eval_asset_operations`` — the durable materialization of exactly one approved plan
  revision (``UNIQUE(plan_id)``).

Ownership is the platform's creator rule (``app.services.creators``): ``created_by`` is
the ``users.id`` of the person who started the generation (NULL for the built-in
administrator / the auth-disabled operator); who may read and work on a row is
``app.evaluation.plan.access``.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.masked_columns import MaskedJSON, MaskedText
from app.models.ledger import _id, _now


class EvalPlanSource(Base):
    __tablename__ = "eval_plan_sources"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    # The Agent the plan is generated for, and its name / creation method at that moment
    # (display; the row outlives a renamed or deleted Agent).
    agent_id: Mapped[str] = mapped_column(String(32), index=True)
    agent_name: Mapped[str] = mapped_column(String(64), default="")
    agent_method: Mapped[str] = mapped_column(String(24), default="")
    # The creating console principal (``app.services.creators``): server-set, never from
    # a payload. NULL = the built-in administrator / the auth-disabled operator.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    # What the person typed on the wizard's first step: {should_do, must_not, language}.
    requirements: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # The conversations offered as seeds: [{session_id, turns}] — identifiers and counts
    # only. Their text is read from the ledger when the generation runs and is never
    # copied onto this row.
    seed_sessions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    # The ordinal of this generation among the generations for the same Agent in the
    # workspace (1, 2, …): what a plan names as ``source_revision`` and what the drafted
    # dataset / evaluator names carry, so a second generation does not collide.
    revision: Mapped[int] = mapped_column(default=1)
    # The validated source content (``app.evaluation.plan.source.SourceContent``): the
    # Agent facts the plan rules read, ``golden_tests`` (the generated test scenarios) and
    # ``evaluator_recommendations``. Empty until the generation succeeds.
    content: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    # {fetched_at, method, names[], patterns[], open} — the Agent's runtime tool names at
    # generation time (``app.evaluation.plan.tool_catalog.snapshot``).
    catalog: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # queued | generating | ready | failed
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    # collect | generate | validate | draft — where the background task is (or stopped)
    stage: Mapped[str] = mapped_column(String(16), default="collect")
    # model calls made for this row (1, or 2 when the first answer did not validate)
    attempts: Mapped[int] = mapped_column(default=0)
    # the model the generation used (the ``agent_default`` role at that moment)
    model_id: Mapped[str | None] = mapped_column(String(128), default=None)
    error: Mapped[str | None] = mapped_column(MaskedText, default=None)
    # {code, errors[]} — the validation messages of the last answer when it was refused
    error_detail: Mapped[dict[str, Any] | None] = mapped_column(MaskedJSON, default=None)
    log: Mapped[str] = mapped_column(MaskedText, default="")  # JSONL events
    # fences the one background task that may write the outcome
    worker_token: Mapped[str | None] = mapped_column(String(32), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class EvalAssetPlan(Base):
    """One revision of the reviewed evaluation-assets plan of a source.

    A plan names the source revision + content hash it was prepared for, is itself
    versioned (append-only ``revision`` per source) and hashed, and is what a
    materialization names exactly. A plan is ``draft`` until an operation claims it
    (``approved``); older drafts become ``superseded`` when a newer revision is written.
    Content is the validated ``app.evaluation.plan.contract.EvaluationPlan`` dict (or, for
    an invalid member edit, the raw object kept for display with its
    ``validation_errors``).
    """

    __tablename__ = "eval_asset_plans"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    source_id: Mapped[str] = mapped_column(ForeignKey("eval_plan_sources.id"), index=True)
    source_revision: Mapped[int] = mapped_column(default=1)
    source_content_hash: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(default=1)
    origin: Mapped[str] = mapped_column(String(16))  # platform | member
    content: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64))
    validation_errors: Mapped[list[str]] = mapped_column(MaskedJSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)
    # draft | invalid | approved | superseded
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        UniqueConstraint("source_id", "revision", name="uq_eval_asset_plans_revision"),
    )


class EvalAssetOperation(Base):
    """The durable materialization of exactly one approved plan revision.

    Inserted (committed) BEFORE any AWS write with the exact plan hash, the approver,
    the target account/region and a per-resource intent list (``resources``: kind, key,
    name, stable client token, the exact request once composed, the ids/ARNs/digests read
    back, status and safe error). A worker claims it with a lease token and re-checks
    that token plus the approver's current authorization before every mutation; a lost
    response or restart resumes from the persisted intents (same token, same request) —
    never a fresh create, never an adoption by name. ``UNIQUE(plan_id)``: a second
    approval of the same plan returns this row.
    """

    __tablename__ = "eval_asset_operations"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    source_id: Mapped[str] = mapped_column(ForeignKey("eval_plan_sources.id"), index=True)
    plan_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    plan_revision: Mapped[int] = mapped_column(default=1)
    plan_hash: Mapped[str] = mapped_column(String(64))
    source_revision: Mapped[int] = mapped_column(default=1)
    approved_by: Mapped[str] = mapped_column(String(64))
    approver_user_id: Mapped[str | None] = mapped_column(String(32), default=None)
    account_id: Mapped[str] = mapped_column(String(16))
    region: Mapped[str] = mapped_column(String(32))
    # The workspace identity every mutation is fenced on: {account_id, region, role_arn,
    # external_id, execution_role_arn, execution_role_id?} as read at approval. A
    # later change of the workspace row stops the worker/cleanup before any effect.
    pinned: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # queued | running | succeeded | partial | failed | cleaning | cleaned
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    worker_token: Mapped[str | None] = mapped_column(String(32), default=None)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    attempts: Mapped[int] = mapped_column(default=0)
    # [{kind, key, name, status, client_token, request, result, error, ...}]
    resources: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    dataset_id: Mapped[str | None] = mapped_column(String(16), default=None)
    error: Mapped[str | None] = mapped_column(MaskedText, default=None)
    log: Mapped[str] = mapped_column(MaskedText, default="")  # JSONL events
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
