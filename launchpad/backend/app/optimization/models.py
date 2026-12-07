"""Optimization ledger — Runtime canaries (stage artifacts persist so the loop survives
restarts), the config bundles the optimizer writes, and the sticky arm assignments."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.masked_columns import MaskedText

RUNTIME_CANARY_STAGES = [
    "setup", "traffic", "verdict", "ramp", "complete", "rollback", "cleanup",
]


def _id() -> str:
    return uuid.uuid4().hex[:12]


def _now() -> datetime:
    return datetime.now(UTC)


class Experiment(Base):
    """A configuration-bundle experiment row (recommend → … → promote → cleanup).

    No route, stage machine or console surface reads or writes these rows, and
    ``routing`` ignores them.
    The table and this model stay so a ledger that has the table keeps loading (no
    migration); ``main.create_app`` logs how many rows it holds.
    """

    __tablename__ = "experiments"

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    name: Mapped[str] = mapped_column(String(64))
    agent_id: Mapped[str] = mapped_column(String(32), index=True)
    agent_name: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="running")
    # running | ready (verdict done) | promoted | cleaned | failed
    stage: Mapped[str] = mapped_column(String(16), default="recommend")
    # furthest stage the user has completed/unlocked (stepwise actions)
    artifacts: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # per-stage results keyed by stage name (+ agent_meta snapshot)
    running_action: Mapped[str | None] = mapped_column(String(24), default=None)
    # stage action currently executing on a background thread, None when idle
    progress: Mapped[str | None] = mapped_column(Text, default=None)
    # free-form progress line for the UI while running_action is set
    error: Mapped[str | None] = mapped_column(MaskedText, default=None)
    # The creating console principal (`app.services.creators`): `users.id` (NULL for
    # the config admin / auth-disabled operator and system paths) and
    # the username at creation, display only. Server-set, never from a payload.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


#: `RuntimeCanary.status` values under which the canary still routes traffic to (or holds
#: versions of) its champion / challenger: `DELETE /api/agents/{id}` answers
#: 409 `agent.in_use` for either agent while one exists. `completed`,
#: `rolled_back` and `cleaned` are terminal and never block.
CANARY_BLOCKING_STATUSES: frozenset[str] = frozenset({"running"})


class RuntimeCanary(Base):
    __tablename__ = "runtime_canaries"

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    name: Mapped[str] = mapped_column(String(96))
    champion_agent_id: Mapped[str] = mapped_column(String(32), index=True)
    champion_agent_name: Mapped[str] = mapped_column(String(64))
    challenger_agent_id: Mapped[str] = mapped_column(String(32), index=True)
    challenger_agent_name: Mapped[str] = mapped_column(String(64))
    # Never set and not projected by the API (an experiment → canary hand-off).
    # The column stays so a ledger that has it loads (no migration).
    source_experiment_id: Mapped[str | None] = mapped_column(
        String(16), default=None, index=True
    )
    status: Mapped[str] = mapped_column(String(16), default="running")
    # running | completed | rolled_back | cleaned (CANARY_BLOCKING_STATUSES names the
    # non-terminal ones — an agent they route to cannot be deleted)
    stage: Mapped[str] = mapped_column(String(16), default="setup")
    artifacts: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    running_action: Mapped[str | None] = mapped_column(String(24), default=None)
    # the line the running action reports: coded steps, and whatever a shared deployer
    # helper writes through the canary's `log` — the same lines a deploy puts into
    # `Job.log`, so it is masked the same way
    progress: Mapped[str | None] = mapped_column(MaskedText, default=None)
    # the running line's stable ``{code, params}`` (``progress_steps``) — the
    # console words it; NULL for a plain-text line or no action running
    progress_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    error: Mapped[str | None] = mapped_column(MaskedText, default=None)
    # The creating console principal (`app.services.creators`): `users.id` (NULL for
    # the config admin / auth-disabled operator and system paths) and
    # the username at creation, display only. Server-set, never from a payload.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


# ── CN additive tables ──────────────────────────────────────────────────────────


def _bundle_id() -> str:
    return "bndl_" + uuid.uuid4().hex[:12]


class ConfigBundle(Base):
    """An immutable configuration bundle version (the Global ``ConfigurationBundle``,
    locally): ``components.configuration = {system_prompt, tools: {name: {description}}}``
    mirrored to ``s3://<artifacts>/bundles/<agent_id>/<id>/v<version>.json``, which the
    runtime's ``_config_bundle()`` reads through the request-baggage pointer.
    One row per (id, version); the optimizer writes them, routing points arms at them."""

    __tablename__ = "config_bundles"

    id: Mapped[str] = mapped_column(String(20), primary_key=True, default=_bundle_id)
    version: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    agent_id: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(64))
    components: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    s3_key: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ExperimentAssignment(Base):
    """Which arm a session belongs to — the backend's routing truth.

    Written before a replay job is dispatched (the worker only executes what it is
    told) and by the live invoke chain's sticky routing; read by the verdict."""

    __tablename__ = "experiment_assignments"
    __table_args__ = (
        Index(
            "uq_experiment_assignments_owner_session", "owner_id", "session_id", unique=True
        ),
    )

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    owner_kind: Mapped[str] = mapped_column(String(12))  # canary (a stored row may say experiment)
    owner_id: Mapped[str] = mapped_column(String(16), index=True)
    session_id: Mapped[str] = mapped_column(String(256))
    arm: Mapped[str] = mapped_column(String(4))  # C|T1
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
