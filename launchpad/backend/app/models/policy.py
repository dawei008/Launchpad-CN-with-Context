"""Self-hosted Policy ledger tables — the Global AgentCore Policy model (policy-engines
contract ``docs/cn/interfaces/policy-engines.md``).

AgentCore Policy / Policy Engines do not exist in the China partition, so the model lives
here and the engine is self-hosted (Dogwood). The shape follows Global exactly:

* ``policy_engines`` — the PolicyEngine resource (many per workspace); carries the Dogwood
  set the hub last installed for it (``policy_set_seq`` → ``ps-<n>``, the temporal-set
  version and the install facts in ``engine_state``);
* ``policies`` — a policy belongs to ONE engine (``engine_id``) and has
  ``enforcement_mode`` ``active | log_only`` (Global ``ACTIVE | LOG_ONLY``); every edit is a
  new ``policy_versions`` row (statements are never rewritten), publishing a version copies
  it immutably to S3 (``policy/policies/<policy_id>/v<n>.cedar``) and records ``published_at``;
* ``policy_engine_attachments`` — Gateway.policyEngineConfiguration: at most one engine per
  gateway with ``mode`` ``LOG_ONLY | ENFORCE``; one engine may be attached to many gateways;
* ``policy_changes`` is the immutable operator journal and ``policy_decisions`` the
  per-decision audit (gateway and simulator rows; ``gateway_id`` on gateway rows).

Inert (never read or written by the API; the columns stay so a ledger that has them
opens): ``policies.scope`` / ``policies.agent_ids`` and the ``policy_settings`` row's
workspace mode / switches / evidence columns, which the startup migration
``services/policy_engines.migrate`` reads ONCE for a policy without an engine.

Every workspace-scoped table carries ``workspace_id`` and is listed in
``core.db.WORKSPACE_SCOPED_TABLES``; ``policy_engine_attachments`` and
``policy_gateway_attachments`` are hub-global, keyed by gateway (the engine carries the
workspace). The AWS account is not the workspace boundary.
"""

import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.masked_columns import MaskedText


def _now() -> datetime:
    return datetime.now(UTC)


def new_policy_id() -> str:
    return f"pol_{secrets.token_hex(6)}"


def new_engine_id() -> str:
    return f"pe_{secrets.token_hex(6)}"


def new_row_id() -> str:
    return secrets.token_hex(16)


POLICY_STATUSES = ("draft", "active", "retired")
ENGINE_STATUSES = ("active", "deleting", "deleted")
ENFORCEMENT_MODES = ("active", "log_only")  # a policy's; Global ACTIVE | LOG_ONLY
ATTACHMENT_MODES = ("LOG_ONLY", "ENFORCE")  # a gateway attachment's; Global's spelling
DECISIONS = ("allow", "deny", "would_deny", "error")
DECISION_SOURCES = ("gateway", "simulate", "runtime", "hub")  # the last two: on stored rows only
CHANGE_OPERATIONS = (
    "policy.create", "policy.update", "policy.publish", "policy.retire", "policy.delete",
    # the engine resource (Global PolicyEngine) and its attachments (Gateway.policyEngine…)
    "policy_engine.create", "policy_engine.update", "policy_engine.delete",
    "policy_engine.migrated",
    "gateway.attach", "gateway.detach",
    # the engine install that publish / retire runs before it commits (ok / failed)
    "engine.install",
    # the gateway bundle written after an install / attachment change (ok / failed)
    "gateway.bundle",
    # one policy's enforcement on the engine changed (active ↔ log_only)
    "policy.enforcement_mode",
    # on stored journal rows only, never written: the deploy carrier snapshot and the
    # workspace mode / switches
    "bundle.apply", "mode.set",
)


class PolicyEngine(Base):
    """Global's PolicyEngine: a named container of policies (many per workspace), attached
    to gateways through ``PolicyEngineAttachment``. Holds the Dogwood set the hub last
    installed for it — set id on the engine = this row's ``id``, set version ``ps-<seq>``."""

    __tablename__ = "policy_engines"
    __table_args__ = (
        Index("uq_policy_engines_workspace_name", "workspace_id", "name", unique=True),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_engine_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(48))
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | deleting
    created_by: Mapped[str | None] = mapped_column(String(64), default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    # the last set the engine accepted (I5 install): `ps-<policy_set_seq>`, the temporal-set
    # version (bumped only when the temporal items change — the engine then invalidates open
    # temporal sessions, and every new token's psid embeds it) and the digest it was bumped for
    policy_set_seq: Mapped[int] = mapped_column(Integer, default=0)
    temporal_set_version: Mapped[int] = mapped_column(Integer, default=0)
    temporal_digest: Mapped[str] = mapped_column(String(64), default="")
    # the last SUCCESSFUL install's facts (counts, governed actions, set digest) — what every
    # attached gateway's bundle is composed from; `bundle_pending` while a bundle write after
    # it has not succeeded yet. NULL = never installed.
    engine_state: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class Policy(Base):
    """One named Cedar policy of a policy engine (``engine_id``; ``workspace_id`` = the
    engine's). Statements live in ``PolicyVersion``; ``active_version`` / ``draft_version``
    point at the live and the editable one. Names are unique per engine."""

    __tablename__ = "policies"
    __table_args__ = (
        Index("uq_policies_engine_name", "engine_id", "name", unique=True),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_policy_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    # NULL only on a row the startup migration has not visited yet (never through the API)
    engine_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    name: Mapped[str] = mapped_column(String(48))
    description: Mapped[str] = mapped_column(Text, default="")
    # INERT: never read or written
    scope: Mapped[str] = mapped_column(String(16), default="workspace")
    agent_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft|active|retired
    # Global `enforcementMode`: `active` decides, `log_only` records what it would decide
    enforcement_mode: Mapped[str] = mapped_column(String(16), default="active")
    active_version: Mapped[int | None] = mapped_column(Integer, default=None)
    draft_version: Mapped[int | None] = mapped_column(Integer, default=None)
    created_by: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class PolicyVersion(Base):
    """An immutable statement set. ``published_at`` + ``s3_key`` are set exactly once."""

    __tablename__ = "policy_versions"
    __table_args__ = (
        UniqueConstraint("policy_id", "version", name="uq_policy_versions_policy_version"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_row_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    policy_id: Mapped[str] = mapped_column(String(32), index=True)
    version: Mapped[int] = mapped_column(Integer)
    statement: Mapped[str] = mapped_column(Text)
    # `stateless` | `temporal` (the compiler's classification on install) and the
    # statement language (`cedar`, or `dogwood` once rewritten / authored in it)
    kind: Mapped[str] = mapped_column(String(16), default="stateless")
    dialect: Mapped[str] = mapped_column(String(16), default="cedar")
    schema_digest: Mapped[str] = mapped_column(String(64))
    validation: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    authored_by: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    published_by: Mapped[str | None] = mapped_column(String(64), default=None)
    s3_key: Mapped[str | None] = mapped_column(String(256), default=None)


class PolicySettings(Base):
    """INERT: a per-workspace mode, switches, evidence window and engine-set state.
    The startup migration (``services/policy_engines.migrate``) reads a row ONCE, to give a
    policy without an engine its engine; nothing else reads or writes the table, and a
    fresh ledger never gets a row."""

    __tablename__ = "policy_settings"
    __table_args__ = (
        # One row per workspace. A named unique index (not `unique=True`) so the
        # workspace-column upgrade path can drop it with the other `uq_*_workspace_*`
        # indexes (tests/test_workspaces.py) before re-adding the column.
        Index("uq_policy_settings_workspace", "workspace_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_row_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    mode: Mapped[str] = mapped_column(String(16), default="log_only")  # off|log_only|enforce
    # Fixed to "closed"; the column exists so the posture is
    # auditable and can become a setting without a migration.
    invoke_fail_mode: Mapped[str] = mapped_column(String(16), default="closed")
    runtime_guard: Mapped[bool] = mapped_column(default=False)
    # Per-user principal + Gateway interceptor (contract policy-principal-contracts.md): the
    # workspace half of the switch; inert unless `Settings.policy_gateway_interceptor` too.
    gateway_interceptor: Mapped[bool] = mapped_column(default=False)
    # whether a publish / retire installs this workspace's ACTIVE set on the
    # policy engine (compile → I5 install). Off by default and independent of the interceptor
    # half above: a workspace whose engine set is installed by hand keeps
    # it until an operator turns this on — a hub publish would replace it.
    engine_publish: Mapped[bool] = mapped_column(default=False)
    # the last set the engine accepted (I5 install) — `ps-<policy_set_seq>`, the
    # temporal-set version (bumped only when the temporal items change: the engine then
    # invalidates open temporal sessions, and every new token's psid embeds it) and the digest
    # it was bumped for
    policy_set_seq: Mapped[int] = mapped_column(Integer, default=0)
    temporal_set_version: Mapped[int] = mapped_column(Integer, default=0)
    temporal_digest: Mapped[str] = mapped_column(String(64), default="")
    # this workspace's last SUCCESSFUL engine install — what its block of the
    # gateway bundle (I3 `workspaces.<ws>`) is composed from — plus `bundle_pending` while the
    # bundle write after it has not succeeded yet. NULL = never installed by the hub.
    engine_state: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    evidence_window: Mapped[str] = mapped_column(String(8), default="24h")
    updated_by: Mapped[str | None] = mapped_column(String(64), default=None)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class PolicyChange(Base):
    """Immutable operator journal (Global's ``PolicyChange`` minus the AWS fields)."""

    __tablename__ = "policy_changes"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_row_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    # the engine the change belongs to; NULL on a row the startup migration has not visited
    engine_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    policy_id: Mapped[str | None] = mapped_column(String(32), default=None)
    version: Mapped[int | None] = mapped_column(Integer, default=None)
    operation: Mapped[str] = mapped_column(String(32))
    operator: Mapped[str | None] = mapped_column(String(64), default=None)
    status: Mapped[str] = mapped_column(String(16), default="succeeded")  # succeeded|failed
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    requested: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    override_reason: Mapped[str | None] = mapped_column(MaskedText, default=None)
    error: Mapped[str | None] = mapped_column(MaskedText, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, index=True
    )


class PolicyDecision(Base):
    """One authorization decision (hub invoke gate, runtime guard, or simulator)."""

    __tablename__ = "policy_decisions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_row_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    request_id: Mapped[str | None] = mapped_column(String(64), default=None)
    source: Mapped[str] = mapped_column(String(16), default="hub")  # hub|runtime|simulate|gateway
    channel: Mapped[str] = mapped_column(String(16), default="chat")  # chat|v1|system|runtime
    # user|agent|system; a stored row may say `api_key`, which nothing writes
    principal_kind: Mapped[str] = mapped_column(String(16))
    principal_id: Mapped[str] = mapped_column(String(64))
    principal_label: Mapped[str | None] = mapped_column(String(120), default=None)
    action: Mapped[str] = mapped_column(String(16))  # invoke|call_tool|list_tool
    resource_kind: Mapped[str] = mapped_column(String(16))  # agent|tool
    resource_id: Mapped[str] = mapped_column(String(160))
    agent_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    session_id: Mapped[str | None] = mapped_column(String(128), default=None)
    decision: Mapped[str] = mapped_column(String(16))  # allow|deny|would_deny|error
    mode: Mapped[str] = mapped_column(String(16))
    policy_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    policy_versions: Mapped[dict[str, int]] = mapped_column(JSON, default=dict)
    bundle_version: Mapped[int | None] = mapped_column(Integer, default=None)
    reason: Mapped[str | None] = mapped_column(MaskedText, default=None)
    latency_ms: Mapped[float | None] = mapped_column(default=None)
    # the Gateway whose interceptor decided (source `gateway`: always set by the ingest; the
    # migration back-fills a row without one from its workspace's gateway; NULL on other sources)
    gateway_id: Mapped[str | None] = mapped_column(String(128), index=True, default=None)
    # the engine whose set decided (the gateway's attachment at decision time; the simulator's
    # engine); NULL on a row the migration could not attribute
    engine_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    # source `gateway` only; NULL on every other source
    stage: Mapped[str | None] = mapped_column(String(8), default=None)  # invoke|a|bt|final
    session_psid: Mapped[str | None] = mapped_column(String(128), default=None)
    event_seq: Mapped[int | None] = mapped_column(Integer, default=None)
    store_epoch: Mapped[str | None] = mapped_column(String(32), default=None)
    input_keys: Mapped[list[str] | None] = mapped_column(JSON, default=None)  # names only
    # when the hub's ingest wrote a `gateway` row (`created_at` is the interceptor's
    # own decision time), so the ingest lag is auditable after the fact; NULL on every other
    # source. Set by the ingest path only.
    ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # source `gateway`: the `ch` of the principal token the call carried (chat | console | v1
    # | eval | canary | system; NULL without a token) and, for a replay the platform ran
    # (eval | canary), the job whose turn it was — the principal is the job's initiator
    token_channel: Mapped[str | None] = mapped_column(String(16), default=None)
    replay_job: Mapped[str | None] = mapped_column(String(128), default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, index=True
    )


class PolicyEngineAttachment(Base):
    """Global's ``Gateway.policyEngineConfiguration``: the ONE engine a gateway's interceptor
    decides with and the gateway-level mode (``LOG_ONLY`` records, ``ENFORCE`` denies). No
    row = the gateway is unguarded (its interceptor is detached). Hub-global, keyed by
    gateway; the engine carries the workspace."""

    __tablename__ = "policy_engine_attachments"

    gateway_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    engine_id: Mapped[str] = mapped_column(String(32), index=True)
    mode: Mapped[str] = mapped_column(String(16), default="LOG_ONLY")  # LOG_ONLY | ENFORCE
    attached_by: Mapped[str | None] = mapped_column(String(64), default=None)
    attached_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class PolicyGatewayAttachment(Base):
    """Whether Launchpad's policy interceptor Lambda is attached to a gateway, as last
    VERIFIED by ``gateway_bootstrap.set_interceptor``'s read-back (attach or detach) —
    distinct from ``PolicyEngineAttachment`` (which engine, which mode): this is the
    AWS-side fact the attach / detach service proves. Hub-global, keyed by gateway; no row =
    not attached."""

    __tablename__ = "policy_gateway_attachments"

    gateway_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    interceptor_arn: Mapped[str | None] = mapped_column(String(256), default=None)
    attached: Mapped[bool] = mapped_column(default=False)
    attached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    detached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Amendment 20: the ARN of the data service's KMS key a person's COA token is encrypted
    # under before it is sealed for this gateway (``services/coa_data_seal.py``), as the
    # attach step recorded it after a probe. Once set the hub never seals the clear token
    # for this gateway again; only ``policy_gateway_state.forget_data_key`` clears it.
    data_key_arn: Mapped[str | None] = mapped_column(String(256), default=None)
    data_key_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class PolicyRuntimeSession(Base):
    """With the principal carrier on, the
    AgentCore Runtime session a turn runs in is derived from (the caller's session id, the
    principal) — ``principal_mint.runtime_session_id`` — so two principals never share a
    runtime process (the token is held per process). This row remembers each derived id under
    the caller's session so the hub can still find it: ending a chat session stops every one,
    the Chat trace rail reads their spans. ``principal`` = ``<kind>:<id>``."""

    __tablename__ = "policy_runtime_sessions"

    agent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    principal: Mapped[str] = mapped_column(String(200), primary_key=True)
    runtime_session_id: Mapped[str] = mapped_column(String(128), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class EvalTokenFile(Base):
    """Contract I9 v3: one replay job — an evaluation run's, a canary's traffic, an
    optimiser's rollouts — whose credential the hub keeps in
    ``evaluations/<job_id>/tokens.json``: the turns the worker sends are the INITIATOR's.
    Holds what a refresh re-issues from — the principal token's claim set (``claims``: who,
    which agent, which policy session; never a token or a signature), whether the job also
    needs the initiator's COA token (``needs_coa``) — so the refresh survives a hub restart
    (``reconcile_run`` re-attaches to a worker that kept running), and why the credential
    ended before the job did (``ended``). ``version`` is 3 on a row the hub writes. A
    row without it names no initiator (its token is the system's)
    and is never refreshed. The row and the object go together:
    ``services/eval_tokens.discard`` deletes both at the job's terminal state."""

    __tablename__ = "eval_token_files"

    job_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    owner_kind: Mapped[str] = mapped_column(String(16))  # eval_run | canary | optimize
    owner_id: Mapped[str] = mapped_column(String(64), index=True)
    agent_id: Mapped[str] = mapped_column(String(64))
    method: Mapped[str | None] = mapped_column(String(24), default=None)
    channel: Mapped[str] = mapped_column(String(16))
    principal: Mapped[dict[str, Any]] = mapped_column(JSON)
    tsv: Mapped[int] = mapped_column(Integer, default=0)
    session_ids: Mapped[list[str]] = mapped_column(JSON)
    written_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    version: Mapped[int] = mapped_column(Integer, default=0)
    claims: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    needs_coa: Mapped[bool] = mapped_column(Boolean, default=False)
    ended: Mapped[str | None] = mapped_column(String(96), default=None)
