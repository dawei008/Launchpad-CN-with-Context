"""Platform ledger — every agent, deployment and background job lives here.

The ledger is the source of truth for what the platform created; AWS-side
resources are always reachable from a row (arn / resource id).
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.masked_columns import MaskedString, MaskedText


def _id() -> str:
    return uuid.uuid4().hex


def _now() -> datetime:
    return datetime.now(UTC)


class Workspace(Base):
    """One (account, region) environment with its own AgentCore resource map.

    The row — not ``Settings`` — is authoritative for where work lands. The
    ``default`` row is seeded from settings at startup (see
    ``app.core.db._seed_default_workspace``) and its id is reserved.
    """

    __tablename__ = "workspaces"
    # One workspace per (account, region): every region-scoped resource name
    # Launchpad provisions (launchpad-gw, launchpad_memory, ...) stays
    # collision-free without a per-workspace name discriminator.
    __table_args__ = (
        UniqueConstraint("account_id", "region", name="uq_workspaces_account_region"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # slug
    name: Mapped[str] = mapped_column(String(64))
    account_id: Mapped[str] = mapped_column(String(16))
    region: Mapped[str] = mapped_column(String(32))
    # NULL means the hub's own ambient credentials (same-account workspace).
    role_arn: Mapped[str | None] = mapped_column(String(256), default=None)
    external_id: Mapped[str | None] = mapped_column(String(128), default=None)
    bootstrap_status: Mapped[str] = mapped_column(String(16), default="registered")
    # registered | bootstrapping | ready | failed
    resources: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Operator-owned workspace policy blob (vs `resources`, which bootstrap owns).
    # Unused in this build (inbound auth is AWS_IAM-only,
    # so there is no per-workspace default to store here); kept for a
    # future operator-owned workspace policy. Unlike `resources`, this is
    # ledger-authoritative for EVERY workspace including `default` (the startup
    # mirror leaves it alone).
    settings: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class UserWorkspace(Base):
    """Binary grant: a member may operate in this workspace.

    Admins bypass grants entirely — the built-in admin is config-driven and has
    no ``users`` row, so it can never own one of these.
    """

    __tablename__ = "user_workspaces"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    # uniqueness among non-deleted rows is enforced in the API layer, so a
    # deleted agent's name can be reused
    name: Mapped[str] = mapped_column(String(64), index=True)
    method: Mapped[str] = mapped_column(String(24))  # harness|zip_runtime|container|byoc
    status: Mapped[str] = mapped_column(String(24), default="draft")
    # draft | deploying | active | failed | deleted
    spec: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    resource_id: Mapped[str | None] = mapped_column(String(128), default=None)
    arn: Mapped[str | None] = mapped_column(String(256), default=None)
    registry_record_id: Mapped[str | None] = mapped_column(String(64), default=None)
    version: Mapped[str | None] = mapped_column(String(16), default=None)
    # Server-owned: the runtime version whose packaged entrypoint acknowledges
    # native attachments. Never copied from AgentSpec or an import descriptor.
    attachment_version: Mapped[str | None] = mapped_column(String(16), default=None)
    # The creating console principal (`app.services.creators`, upstream #263 shape):
    # `created_by` is its `users.id` — the ownership key the creator-or-admin gate on
    # redeploy / delete checks — NULL for the config admin / auth-disabled operator, for
    # a system preset and a discovered runtime (no human creator), and for a row whose
    # `owner` user name matched no `users` row. `created_by_name` is
    # the username at creation, display only. Server-set, never from `AgentSpec`.
    # (`core.db._migrate_creator_columns` copies an `owner` user name column into
    # these two and drops it.)
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    # read by every member who sees the agent, written from exceptions and tool output:
    # masked where it is set and where it is bound (core/masked_columns.py)
    error: Mapped[str | None] = mapped_column(MaskedText, default=None)

    # Server-owned system identity. NULL for every ordinary agent; a preset key
    # (``app.system_agents.presets``) for a platform-managed preset the console
    # installed on an administrator's explicit request. Never read from a client
    # payload — ``AgentSpec`` has no such field — and never editable through the
    # ordinary lifecycle routes, which refuse rows that carry it.
    system_key: Mapped[str | None] = mapped_column(String(64), index=True, default=None)
    # Inbound auth actually deployed onto the Runtime — snapshotted by the
    # deploy stage. AWS_IAM-only in this build: every
    # deploy writes "iam". A stored "jwt" is read back as IAM-equivalent
    # (`parse_inbound_auth`), never as a mode this build can serve.
    # NULL reads as IAM too.
    inbound_auth_mode: Mapped[str | None] = mapped_column(String(8), default=None)
    # Always written NULL (there is no JWT config to snapshot). Nothing reads
    # a JWT config blob a stored row carries (discovery url,
    # allowed clients/audience/scopes, custom claims — no secrets live here).
    inbound_auth_config: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # Snapshot of the deploy-time policy narrowing the live version carries:
    # {stamp, mode, applied, patterns[], removed[], unenforceable[], gateway_dropped,
    # coverage, policy_versions{}, applied_at, job_id}. NULL before the first deploy under
    # the policy module. `policy_stale` is DERIVED from it on read
    # (services/policy_enforcement.is_stale) — never stored.
    policy_applied: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    __table_args__ = (
        # One live preset per (workspace, key). Partial so a deleted (uninstalled)
        # preset does not block a later reinstall, and so ordinary rows (NULL key)
        # are never compared. Two concurrent installs race into this index; the
        # loser's INSERT fails and the install handler re-reads the winner.
        Index(
            "uq_agents_workspace_system_key",
            "workspace_id",
            "system_key",
            unique=True,
            sqlite_where=text("system_key IS NOT NULL AND status != 'deleted'"),
        ),
    )


class RegistryRecord(Base):
    """One local Agent Registry record. The CN partition has no Agent Registry
    service, so the ledger *is* the registry here — the one place the "AWS is the source
    of truth" rule inverts, acceptable because a record has no runtime state.

    ``record_type`` holds the platform descriptor type (``A2A`` / ``MCP`` /
    ``AGENT_SKILLS`` / ``CUSTOM``); ``descriptors`` is the platform descriptor tree the
    builders in ``services/registry_backend.py`` produce, stored as-is. ``search_text``
    is the flattened descriptor text FTS indexes (tool names, SKILL.md body, card skills);
    ``services/registry_local.py`` derives it on every write.
    """

    __tablename__ = "registry_records"
    __table_args__ = (
        # GA uniqueness, kept: one (name, recordVersion) per workspace. A unique INDEX
        # rather than a table constraint so `tests/test_ledger_migration.py` can drop the
        # `workspace_id` column in its upgrade rehearsal (SQLite cannot drop a column that
        # a table constraint names).
        Index(
            "uq_registry_records_ws_name_version",
            "workspace_id",
            "name",
            "record_version",
            unique=True,
        ),
        Index("ix_registry_records_ws_type_status", "workspace_id", "record_type", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    record_type: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(64), index=True)
    description: Mapped[str] = mapped_column(String(500), default="")
    record_version: Mapped[str] = mapped_column(String(32))
    # DRAFT | PENDING_APPROVAL | APPROVED | REJECTED | DEPRECATED
    status: Mapped[str] = mapped_column(String(24), default="DRAFT")
    status_reason: Mapped[str | None] = mapped_column(MaskedString(500), default=None)
    descriptors: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    tags: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    search_text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    decided_by: Mapped[str | None] = mapped_column(String(96), default=None)
    # Who registered the record (`app.services.creators`): `created_by` is the
    # creating principal's `users.id` — NULL for the config admin / auth-disabled operator,
    # gateway imports and platform defaults (a row without a creator is an administrator's, as
    # everywhere); the A2A record a deploy registers carries its agent's creator — and
    # `created_by_name` the username, display only.
    # Reads stay shared (users-and-ownership.md §7); PUT / reimport / DELETE are
    # creator-or-admin (§8).
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)


class ManagedMemory(Base):
    """A memory store this workspace manages.

    The workspace's AWS account can hold memories the platform never created
    (another team's, another tool's), and the account boundary is not the
    workspace boundary: a memory is *managed* only when its id is the
    workspace's bootstrap memory (resource map) or a row here names it. Rows are
    written only by the server — when the console creates a memory, or when an
    administrator explicitly adopts an existing one — never from a client
    payload. Only a managed memory can be pinned by an agent spec, read back
    for an agent, or edited / deleted through ``/api/memory/resources``.
    AWS keeps the resource itself; the ledger holds the id and who brought it in.
    """

    __tablename__ = "managed_memories"
    __table_args__ = (
        Index("uq_managed_memories_workspace_memory", "workspace_id", "memory_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    memory_id: Mapped[str] = mapped_column(String(128), index=True)
    # created (`POST /api/memory/resources`) | adopted (administrator adopted an existing one)
    origin: Mapped[str] = mapped_column(String(16), default="created")
    # Who brought it in (`app.services.creators`): `created_by` is the creator's
    # `users.id` — NULL for the config admin / auth-disabled operator, for an
    # adopted memory (it pre-existed, so the adopter is not its owner) and for a row
    # whose stored user name matched no `users` row. `created_by_name` is
    # the creating (or adopting) principal's username, display only.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ManagedGateway(Base):
    """A gateway of the account an administrator brought into this workspace
    (`services/gateway_ownership.py`) — the gateways' counterpart of `ManagedMemory`.

    The account can hold gateways of other environments and other tools, and the account
    boundary is not the workspace boundary: a gateway is this workspace's only when it is
    the one its bootstrap recorded (resource map) or a row here names it. Rows are written
    only by the server, when an administrator adopts a gateway — never from a member's
    request, and never as a tag on the cloud resource (every environment of the account
    would read it). AWS keeps the resource; the ledger holds the id and who adopted it.
    """

    __tablename__ = "managed_gateways"
    __table_args__ = (
        Index("uq_managed_gateways_workspace_gateway", "workspace_id", "gateway_id",
              unique=True),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    gateway_id: Mapped[str] = mapped_column(String(128), index=True)
    # the adopting administrator's name, display only: an adopted gateway pre-existed, so
    # it has no owner among the members (`created_by` stays NULL, an administrator's)
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ResourceCreator(Base):
    """Who created an AWS-only resource through the console (upstream #261).

    A resource with no ledger row of its own keeps its creator here, keyed on
    (workspace, kind, resource id). Written only by the server right after the
    console's create call succeeds and removed by the console's delete; a resource
    created outside the console has no row (its creator reads as unknown), and one
    deleted outside it leaves a harmless orphan that the workspace purge clears.
    `created_by` is the `users.id` (not a FK), `created_by_name` the display name.
    In the CN build every such kind (evaluators) is ledger-backed, so
    the table holds no rows today — kept with upstream's API for parity (`services/
    creators.py`).
    """

    __tablename__ = "resource_creators"
    __table_args__ = (
        Index(
            "uq_resource_creators_workspace_kind_resource",
            "workspace_id",
            "kind",
            "resource_id",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # evaluator
    resource_id: Mapped[str] = mapped_column(String(128))
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


# --- CN memory/KB ---
class MemoryStore(Base):
    """A self-hosted memory store: one row per store the console created or
    materialized by editing the workspace's default (`launchpad_memory-<workspace>`),
    which otherwise exists implicitly (default store synthesized). Data lives
    in S3 (`memory/<memory_id>/`) and OpenSearch (`store_id` filter); this row holds
    the console-facing identifiers and settings only."""

    __tablename__ = "memory_stores"
    __table_args__ = (
        Index("uq_memory_stores_workspace_memory", "workspace_id", "memory_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    memory_id: Mapped[str] = mapped_column(String(128), index=True)
    name: Mapped[str] = mapped_column(String(48))
    description: Mapped[str] = mapped_column(String(4096), default="")
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    event_expiry_days: Mapped[int] = mapped_column(default=30)
    strategies: Mapped[list[str]] = mapped_column(JSON, default=list)
    namespace_keys: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    # merge strategy v2 knobs — recall half-life, per-actor caps, soft
    # TTL, rolling-summary interval (`opensearch_http.MERGE_SETTINGS_DEFAULTS`); NULL /
    # missing keys read as the defaults.
    merge_settings: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # The creating console principal (`app.services.creators`): `users.id` (NULL for the
    # config admin / auth-disabled operator and the materialized default store)
    # + the username at creation, display only. Mirrors the `managed_memories` row
    # the console registers for the same store.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


# --- end CN memory/KB ---


class User(Base):
    """A console account of someone who signs in through the identity provider.

    A row is created, `pending`, the first time an identity signs in; an administrator
    approves it in the Users console. The provider only says who the person is
    (`idp_issuer` + `idp_subject`): role, permissions, status, validity and workspace
    grants live here and are re-read on every guarded request, so a demotion, a disable
    or an expiry takes effect without waiting for the session cookie to lapse. There is
    no password column — the provider owns the credential.

    The built-in admin is **not** stored here — it stays config-driven
    (`auth_username`/`auth_password`) so a bad row can never lock the console.
    """

    __tablename__ = "users"
    __table_args__ = (
        # one console account per identity; `sub` is only unique within its issuer
        UniqueConstraint("idp_issuer", "idp_subject", name="uq_users_idp_identity"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    # derived from the provider's user name on the first sign-in (services/users.py)
    username: Mapped[str] = mapped_column(String(64))
    # lowercase mirror; carries the uniqueness constraint
    username_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # lowercased; refreshed from the ID token on every sign-in
    email: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    # The identity this account belongs to: the token's `iss` and `sub`. `sub` never
    # changes at the provider, an e-mail address or a user name can.
    idp_issuer: Mapped[str] = mapped_column(String(255))
    idp_subject: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16), default="member")  # member | admin
    # Where the `admin` role comes from. NULL: an administrator of the console gave it (or
    # the account is a member). `idp_group`: the identity provider's administrators' group
    # — the provider decides it at every sign-in and every directory check, so the console
    # refuses to change this account's role or validity by hand (`services/provider_roles.py`).
    role_source: Mapped[str | None] = mapped_column(String(16), default=None)
    # The administrator's explicit permission choices for this member ({key: bool}).
    # None and any missing key mean the key's DEFAULT (users.PERMISSION_DEFAULTS: off
    # for everything that creates or changes resources), never "granted". Inert for
    # admins (role short-circuits in auth). Keys: auth.AGENT_PERMISSIONS.
    permissions: Mapped[dict[str, bool] | None] = mapped_column(JSON, default=None)
    # pending accounts await admin approval and cannot hold a session; the
    # validity window below only starts once they are approved
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # pending | active | disabled
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )  # None = never expires (admin-granted)
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    login_count: Mapped[int] = mapped_column(default=0)
    # Carried in the session cookie and bumped whenever every session of the account
    # must end at once: the provider reports the identity's session ended (back-channel
    # logout), or an administrator disables the account.
    session_epoch: Mapped[int] = mapped_column(default=0, server_default="0")
    # The latest authentication of this person the provider has reported to the console:
    # the largest `auth_time` (the PROVIDER's clock, whole seconds) of an ID token accepted
    # at a sign-in or at the confirmation of a `/v1` access credential. A confirmation
    # must bring a strictly later one — an authentication the console has already seen is
    # not the password entered again (`services/users.claim_authentication`).
    idp_auth_time: Mapped[int | None] = mapped_column(Integer, default=None)
    # When the identity provider last said this account is in its administrators' group
    # (an ID token that lists it, or the directory): `services/provider_roles.py`. Only
    # read for an account whose role the group gave (`role_source`).
    role_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class OidcSession(Base):
    """What the provider's logout needs from one console sign-in, kept server-side.

    The provider's end-session endpoint skips its confirmation page only when it is
    handed the ID token of the session being ended, and a turn that calls COA for the
    user needs the sign-in's refresh token. Both stay here, never in the browser: the
    browser holds an opaque handle (`routers.auth.OIDC_SESSION_COOKIE`) whose SHA-256 is
    this row's key. Rows are deleted at sign-out, when the account's
    sessions are ended, with the account, and once `expires_at` has passed.
    """

    __tablename__ = "oidc_sessions"

    handle_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    id_token: Mapped[str] = mapped_column(Text)
    # The refresh token of this sign-in, encrypted (`services/coa_delegation.py`): what a
    # turn trades for the short-lived access token handed to COA on the user's behalf.
    # NULL when the provider issued none, or once the provider refused it.
    refresh_token: Mapped[str | None] = mapped_column(Text, default=None)
    # the provider's session id (`sid`): a back-channel logout token may name only it
    idp_session_id: Mapped[str | None] = mapped_column(String(255), index=True, default=None)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ApiCredential(Base):
    """A person's access credential for the public ``/v1`` API (``services/api_access.py``).

    An opaque random string the program sends as ``Authorization: Bearer``; only its
    SHA-256 is here. It stands for the ACCOUNT that confirmed it, in one environment, and
    is its own kept sign-in: it carries its own copy of the refresh token of the console
    sign-in it was confirmed from (encrypted like ``oidc_sessions.refresh_token``) and
    keeps that copy fresh by itself, so it outlives the eight-hour console session without
    lengthening it. It ends with whatever ends the account's sessions (``session_epoch``),
    at ``expires_at`` and after ``Settings.api_access_idle_seconds`` without a use.
    Rows are deleted, never disabled: a dead credential leaves nothing to revive.
    """

    __tablename__ = "api_credentials"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # sha256
    prefix: Mapped[str] = mapped_column(String(16))  # display only, e.g. lpat_ab12…
    # what the person (console) or the program (pairing) called it; display only
    name: Mapped[str] = mapped_column(String(64))
    origin: Mapped[str] = mapped_column(String(16))  # console | pairing
    # what the paired program said about itself and where its request came from; display
    client_host: Mapped[str | None] = mapped_column(String(128), default=None)
    requested_from: Mapped[str | None] = mapped_column(String(64), default=None)
    # `users.session_epoch` when it was confirmed: any other value means the account's
    # sessions were ended since (sign-out, the provider's notice, a disabled account)
    session_epoch: Mapped[int] = mapped_column(Integer, default=0)
    refresh_token: Mapped[str | None] = mapped_column(Text, default=None)
    idp_session_id: Mapped[str | None] = mapped_column(String(255), index=True, default=None)
    # when the kept refresh token was last traded (a turn, or the keep-alive pass)
    refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ApiCredentialNotice(Base):
    """What the owner of an access credential reads after an ADMINISTRATOR ended it
    (``services/api_access.delete_credential``): which credential, who ended it, when.

    A credential's row is deleted when it ends, so without this its owner's list would
    lose a line and their program would begin to fail with nothing to say why. Not a credential
    and nothing of one: the name and the display prefix its owner knew it by, no hash, no
    token. Read by its owner only, forgotten after ``api_access.NOTICE_DAYS`` and with the
    account.
    """

    __tablename__ = "api_credential_notices"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(64))
    prefix: Mapped[str] = mapped_column(String(16))
    # the administrator's user name at the time; display only
    ended_by: Mapped[str] = mapped_column(String(64))
    ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ApiPairing(Base):
    """One request of a program to be given an access credential (``services/api_access``).

    The program holds the device code (its SHA-256 is the lookup key here) and shows the
    person the short user code; a signed-in person confirms the user code in the console,
    and the next poll with the device code is handed the credential — once. A confirmed
    row carries what the credential will be made from until then. Ten minutes at most.
    """

    __tablename__ = "api_pairings"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    device_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_code: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    client_name: Mapped[str] = mapped_column(String(64))
    client_host: Mapped[str | None] = mapped_column(String(128), default=None)
    requested_from: Mapped[str | None] = mapped_column(String(64), default=None)
    # pairing: a program polls with the device code; console: the console page asked for
    # itself and collects in the browser
    origin: Mapped[str] = mapped_column(String(16), default="pairing")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # pending | approved | denied
    user_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    # the environment the person confirmed it for. Deliberately not `workspace_id`: a
    # pairing is not a workspace's data (`core.db.WORKSPACE_SCOPED_TABLES`) — it has no
    # environment until it is confirmed and is gone ten minutes after it was opened
    approved_workspace: Mapped[str | None] = mapped_column(String(32), default=None)
    session_epoch: Mapped[int] = mapped_column(Integer, default=0)
    refresh_token: Mapped[str | None] = mapped_column(Text, default=None)
    idp_session_id: Mapped[str | None] = mapped_column(String(255), default=None)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # When a signed-in person first looked this pairing up by its user code (a request
    # the console page made for itself: when it was made). A pairing nobody has looked at
    # is the first to make room when too many are open (`api_access.start_pairing`).
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # The ONE confirmation under way for this pairing: the SHA-256 of what the confirming
    # browser's cookie holds (the authorization request's `state` and `nonce`, the account,
    # the environment, the moment it was asked). Set when a person presses confirm and is
    # sent to the provider; the provider's answer is accepted only for that request and
    # spends it. Starting again replaces it, so an earlier request's answer is refused.
    confirm_hash: Mapped[str | None] = mapped_column(String(64), default=None)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class PendingRevocation(Base):
    """A refresh token the console forgot and the provider has not been told about yet
    (``services/token_revocation.py``).

    Written in the SAME transaction that forgets the sign-in, so a process that stops
    between the commit and the request to the provider leaves the row for the next pass;
    deleted once the provider answered. The token stays encrypted as it was kept. A row
    the provider could not be asked about for longer than a refresh token can live there
    is given up — logged — and deleted.

    ``held``: the console still keeps another record of the same provider session
    (``idp_session_id``) — revoking now would end that one too — so the token waits here
    and is released when the last record of that session goes (``users.forget_kept``).
    """

    __tablename__ = "pending_revocations"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    refresh_token: Mapped[str] = mapped_column(Text)
    idp_session_id: Mapped[str | None] = mapped_column(String(255), index=True, default=None)
    held: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)


class Deployment(Base):
    __tablename__ = "deployments"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    job_id: Mapped[str | None] = mapped_column(String(32), default=None)
    status: Mapped[str] = mapped_column(String(24), default="running")
    # running | succeeded | failed
    stages: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    # [{name, status: pending|running|succeeded|skipped|failed|cancelled|interrupted, detail,
    #   started_at, ended_at}] — `interrupted`: the stage's subprocess was
    #   stopped with the service; the job stays `running` and resumes from that stage
    # Immutable ECR digest of the container image this deployment runs. Recorded so
    # the console can say exactly what is deployed and a resumed job re-uses the
    # same image rather than whatever the mutable tag points at by then. None for
    # zip/harness methods and for a container deployment that recorded no digest.
    image_digest: Mapped[str | None] = mapped_column(String(80), default=None)
    # the model-registry catalog version the `generate` stage rendered from and
    # the resolved descriptor of `spec.model_id` at that moment (`schemas.agent.
    # model_descriptor`; None for an id outside the catalog). The agent view compares the
    # stored descriptor with today's to raise the Redeploy hint — a new unrelated model does
    # not. None on a row whose deployment recorded neither.
    catalog_version: Mapped[int | None] = mapped_column(Integer, default=None)
    model_descriptor: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class SpecSnapshot(Base):
    """The full agent spec of one publish (`app.services.snapshots`; upstream #277).

    `deployer.pipeline.create_deployment` writes one per create / redeploy / promotion;
    the Runtime-canary promote changes `Agent.spec` without a deployment and writes its
    own, and a startup backfill gives an agent without a snapshot a `baseline`.
    Rows are append-only except for the success stamp in `_finish`, which fills
    `aws_version` and replaces `spec` with the spec as deployed (a deploy stage may
    rewrite it mid-job). The evaluation scorecards (`evaluation/scorecard.py`) read
    `seq` as the agent version a run evaluated.

    CN: the rollback route of upstream #277 is not ported (a redeploy publishes any
    spec); the table and its reads are, as the version ledger of upstream #289–#295.
    """

    __tablename__ = "spec_snapshots"
    __table_args__ = (UniqueConstraint("agent_id", "seq", name="uq_spec_snapshots_agent_seq"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    seq: Mapped[int]  # 1, 2, … per agent
    spec: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # the AWS version the publish left live; NULL until the deploy succeeds (and for
    # good when it failed)
    aws_version: Mapped[str | None] = mapped_column(String(16), default=None)
    # NULL for the canary snapshots and the startup baseline
    deployment_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    # Who published (`app.services.creators`): `users.id` and the username (display).
    # Not a FK. Falls back to the agent's creator when the path has no actor.
    created_by: Mapped[str | None] = mapped_column(String(32), default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    note: Mapped[str | None] = mapped_column(Text, default=None)  # "baseline", …
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ReplaySession(Base):
    """One Runtime session a replay the platform ran sent its turns in — an evaluation run's
    scenario, a round of canary traffic, an optimiser's rollout — and WHO started that
    replay (`services/replay_sessions.py`). A replay acts as its initiator, so what it said
    and what the agent answered is that person's to read, like a conversation they opened:
    the initiator and an administrator, nobody else (
    `services/session_visibility.py` folds these rows into the one conversation predicate).

    Written by `eval_tokens.prepare` BEFORE the job is dispatched — there is no moment at
    which a replayed session exists and nobody is recorded for it. `created_by` is the
    initiator's `users.id`; NULL (the built-in administrator, a replay without a
    recorded initiator) is an administrator's. Rows go with their agent's purge."""

    __tablename__ = "replay_sessions"

    session_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    agent_id: Mapped[str] = mapped_column(String(64), index=True)
    job_id: Mapped[str] = mapped_column(String(128), index=True)
    owner_kind: Mapped[str] = mapped_column(String(16))  # eval_run | canary | optimize
    owner_id: Mapped[str] = mapped_column(String(64), index=True)
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    session_id: Mapped[str] = mapped_column(String(80), index=True)
    actor_id: Mapped[str] = mapped_column(String(64), default="river")
    turns: Mapped[int] = mapped_column(default=0)
    runtime_version: Mapped[str | None] = mapped_column(String(16), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    # Set when the console explicitly ended the AgentCore Runtime session
    # (StopRuntimeSession). The row stays so the transcript remains replayable;
    # only new turns must go to a fresh session id.
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    # Which entrance opened the session: ``console`` (Chat playground) or
    # ``public_api`` (``POST /v1/agents/{id}/invoke[-stream]``). Without a row the
    # /v1 sessions would never be listed.
    source: Mapped[str] = mapped_column(String(16), default="console")
    # The durable claim of the console turn running
    # server-side for this session — its number (= ``turns`` once claimed at ``meta``),
    # when it started and the token that fences release. NULL when nothing runs; a claim
    # found at startup belongs to a dead process and is finalized from the event log.
    active_turn: Mapped[int | None] = mapped_column(default=None)
    active_turn_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    active_turn_token: Mapped[str | None] = mapped_column(String(32), default=None)
    # The account that OPENED the session — its `users.id`
    # (NULL for the config admin / auth-disabled operator and for a session whose
    # opener was not recorded) and username, display only. A `/v1` session records the account
    # behind the
    # access credential. Members list — and continue — their own sessions
    # (`services/session_visibility.py`), administrators every session; the actor stays
    # `actor_id`.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)


class ChatTurnEvent(Base):
    """One SSE event of one console chat turn. ``seq`` starts at 1
    per turn and is assigned by the turn's single producer, so ``(agent_id, session_id,
    turn, seq)`` is unique and ordered; heartbeats are never recorded, and the single-use
    as_user authorization ``url`` is dropped from the stored ``auth_required`` frame
    exactly as the history row drops it."""

    __tablename__ = "chat_turn_events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    session_id: Mapped[str] = mapped_column(String(80), index=True)
    turn: Mapped[int] = mapped_column(default=0)
    seq: Mapped[int] = mapped_column(default=0)
    # meta | tool | tool_input | tool_result | delta | auth_required | policy_denied |
    # policy_decision |
    # truncated | complete | done | error (whatever the wire carried)
    event: Mapped[str] = mapped_column(String(24))
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (
        UniqueConstraint("agent_id", "session_id", "turn", "seq", name="uq_chat_turn_events_seq"),
    )


class ChatMessage(Base):
    """One rendered thread item of a console chat session (user turn, agent
    answer, tool call, error) — the Chat playground's reload-safe history.
    Integer autoincrement pk doubles as the replay order."""

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # carried on the row itself, not only via the agent: two queries match on a
    # bare session_id (routers/chat.py, services/observability.py)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    session_id: Mapped[str] = mapped_column(String(80), index=True)
    role: Mapped[str] = mapped_column(String(16))  # user|agent|tool|auth|policy|error
    text: Mapped[str] = mapped_column(Text, default="")
    name: Mapped[str | None] = mapped_column(String(80), default=None)  # tool name
    attachments: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, default=None)
    # additive: on a `tool` row, the bounded call summary the runtime streamed —
    # `{id, input (≤ 512 chars), result_summary (≤ 256 chars), status}`; NULL for a row
    # whose runtime streamed no summary. Never the full output.
    tool_call: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # an `agent` row whose answer the runtime closed at the model's token
    # limit (the SSE `truncated: true` marker) — replayed as the bubble's inline notice
    # and as the transcript turn's badge
    # (server default too: a row inserted by column list, as the upgrade tests insert
    # theirs, names no value for it)
    truncated: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # the empty `agent` row of a turn that rendered nothing (a reasoning-only
    # `end_turn`) — replayed as the console's placeholder, counted by observability
    empty_turn: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # the `agent` row of a turn its sender stopped ("stop generating") — what had
    # streamed, or an empty row when nothing had; replayed with the "stopped" note
    stopped: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class IdentityProvider(Base):
    """Ledger row for a Connection: an AgentCore Identity credential provider
    created through Launchpad.

    Identifiers only — the client secret / API key goes straight to the token
    vault and is never stored or logged here. AWS stays the source of truth: the
    list endpoint reconciles against ``List*CredentialProviders`` and a row the
    vault no longer has surfaces as ``missing``.
    """

    __tablename__ = "identity_providers"
    __table_args__ = (
        # Provider names are unique per token vault = per (account, region) = per
        # workspace. An index rather than a table constraint so the ledger migration
        # test can drop workspace_id.
        Index(
            "uq_identity_providers_ws_kind_name",
            "workspace_id",
            "kind",
            "name",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    name: Mapped[str] = mapped_column(String(128), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # oauth2 | api_key
    vendor: Mapped[str] = mapped_column(String(32), default="")  # CustomOauth2 | ... | ""
    arn: Mapped[str] = mapped_column(String(512), default="")
    # OAuth2 only: the redirect URI the operator registers at the IdP
    callback_url: Mapped[str | None] = mapped_column(String(1024), default=None)
    # The creating console principal (`app.services.creators`): `users.id` (NULL for the
    # config admin / auth-disabled operator and for a row whose stored user name matched
    # no `users` row) + the
    # username at creation, display only.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # OAuth2 only: the (non-secret) client id, for display
    client_id: Mapped[str | None] = mapped_column(String(256), default=None)
    # OAuth2 only: the scope range the operator allows agents/targets to request
    scopes: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    # the console template the Connection was created from (e.g. "github")
    template: Mapped[str | None] = mapped_column(String(32), default=None)
    description: Mapped[str | None] = mapped_column(String(200), default=None)


class UserTokenRevocation(Base):
    """A member's pending 3LO re-consent request for one Connection.

    The service models no token-revocation operation, so "revoke" is deferred
    force-reauth: the next invoke for this (provider, user) passes
    ``forceAuthentication``.

    The row stays in force until the user completes a NEW
    consent for the Connection (``oauth_sessions.complete``): every invoke in
    between sends ``forceAuthentication``, so a turn that happened not to call
    the tool cannot silently cancel the revocation.
    """

    __tablename__ = "user_token_revocations"
    __table_args__ = (
        Index(
            "uq_user_token_revocations_ws_provider_user",
            "workspace_id",
            "provider",
            "user_id",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    provider: Mapped[str] = mapped_column(String(128))
    user_id: Mapped[str] = mapped_column(String(128))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class OauthPendingSession(Base):
    """One in-flight 3LO consent session awaiting ``CompleteResourceTokenAuth``.
    The user id comes from this row, never from the browser.
    """

    __tablename__ = "oauth_pending_sessions"
    __table_args__ = (
        Index(
            "uq_oauth_pending_sessions_session_uri",
            "workspace_id",
            "session_uri",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    session_uri: Mapped[str] = mapped_column(String(512), index=True)
    provider: Mapped[str] = mapped_column(String(128))
    user_id: Mapped[str] = mapped_column(String(128))
    agent_id: Mapped[str] = mapped_column(String(32), default="")
    tool: Mapped[str] = mapped_column(String(80), default="")
    # Always "iam": every Runtime inbound is AWS_IAM-only in this build. The
    # column tells a vault user keyed on an inbound JWT from one keyed on
    # the bare user id, which a JWT-inbound Runtime would need.
    caller_kind: Mapped[str] = mapped_column(String(16), default="iam")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class UserGrant(Base):
    """One user's as_user (3LO) grant state for one Connection on one agent.

    The token itself lives in the AgentCore token vault, keyed by (workload
    identity, user id, provider) — so a grant is per agent: each runtime has its
    own workload identity. The vault exposes no read of "is a token bound", so
    this row is derived progress the platform observes on its own legs:
    ``pending`` when an ``auth_required`` ask was forwarded, ``authorized`` when
    ``CompleteResourceTokenAuth`` succeeded, ``revoked`` when the user revoked
    the Connection (``user_token_revocations``). Token expiry stays with the
    vault: an expired binding simply asks again and the row goes ``pending``.
    """

    __tablename__ = "user_grants"
    __table_args__ = (
        Index(
            "uq_user_grants_ws_user_provider_agent",
            "workspace_id",
            "user_id",
            "provider",
            "agent_id",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    user_id: Mapped[str] = mapped_column(String(128))
    provider: Mapped[str] = mapped_column(String(128))
    agent_id: Mapped[str] = mapped_column(String(32), default="")
    tool: Mapped[str] = mapped_column(String(80), default="")
    scopes: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    authorized_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    # the environment a resumed job re-runs against; never re-derived from settings
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    type: Mapped[str] = mapped_column(String(32))  # deploy_agent | delete_agent | ...
    status: Mapped[str] = mapped_column(String(16), default="queued")
    # queued | running | succeeded | failed
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # A job's record is read by every member (`GET /api/jobs/{id}`) and its text is often
    # not this backend's own — a build tool's output, an AWS error, a library's exception.
    # The two columns mask known secret values themselves (core/masked_columns.py), so no
    # job kind has to remember; what a job keeps in `payload` is masked by its writer.
    log: Mapped[str] = mapped_column(MaskedText, default="")  # JSONL, one event per line
    error: Mapped[str | None] = mapped_column(MaskedText, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class AgentNameClaim(Base):
    """Live agent names of a workspace, claimed atomically by every creation path.

    ``agents.name`` is only API-checked for uniqueness (a deleted agent's name is
    reusable), so two concurrent creations could both pass the holder query. The
    composite primary key makes the claim an INSERT that exactly one writer wins;
    the row is released when the agent is deleted. An agent without a claim row
    is still caught by the holder query. The unique column is
    ``claim_key`` = ``<workspace_id>:<name>``.
    """

    __tablename__ = "agent_name_claims"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    name: Mapped[str] = mapped_column(String(64))
    # ``<workspace_id>:<name>`` — the single unique column that IS the atomic claim
    # (a composite index over workspace_id would tie the scoped column to the claim
    # and break the ledger upgrade round trip).
    claim_key: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    agent_id: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    @staticmethod
    def key_for(workspace_id: str, name: str) -> str:
        return f"{workspace_id}:{name}"


class Channel(Base):
    """A chat channel in front of ONE Agent of one environment (``services/channels.py``):
    a bot in a chat application (Feishu) answers with that Agent as the person who asked.
    An administrator registers it; the channel's own process holds the channel key (its
    SHA-256 is here). The key stands for the channel, never for a person: alone it opens
    a binding request and collects a confirmed one, and invokes nothing."""

    __tablename__ = "channels"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    kind: Mapped[str] = mapped_column(String(16))  # feishu
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    agent_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(64))  # what the binding page calls it
    # the chat application's id of the bot, and the organization whose members may write
    # to it. A sender is `<app_id>:<tenant_key>:<sender id>`; nothing is opened, collected
    # or invoked for a sender of another application or organization. The organization is
    # set by an operator (`channels.set_tenant`); until then the channel binds nobody.
    app_id: Mapped[str] = mapped_column(String(64))
    tenant_key: Mapped[str | None] = mapped_column(String(64), default=None)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # sha256
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | ended
    created_by: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ChannelPairing(Base):
    """What a channel said when it opened a binding request (the ``api_pairings`` row of
    the same id, ``origin = channel``): which channel, and for which sender of the chat
    application. Carries the number the confirming person is shown after the password and
    sends back in that chat, and how many wrong numbers were handed in."""

    __tablename__ = "channel_pairings"

    pairing_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(32), index=True)
    subject: Mapped[str] = mapped_column(String(200))  # <app>:<organization>:<sender id>
    echo: Mapped[str | None] = mapped_column(String(16), default=None)
    echo_misses: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ChannelBinding(Base):
    """The access credential (``api_credentials.id``) an account confirmed for one sender
    of one channel. A credential with a row here works only together with that channel's
    key, for that sender, on that channel's Agent. One sender holds one binding of a
    channel, and one account is bound to one sender of a channel: a new confirmation ends
    the earlier ones. The row goes with its credential (``users.forget_kept``); what
    stays is ``channel_binding_events``."""

    __tablename__ = "channel_bindings"
    __table_args__ = (
        UniqueConstraint("channel_id", "subject", name="uq_channel_binding_sender"),
        UniqueConstraint("channel_id", "user_id", name="uq_channel_binding_account"),
    )

    credential_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(32), index=True)
    subject: Mapped[str] = mapped_column(String(200), index=True)
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ChannelBindingEvent(Base):
    """The record of who was bound to whom: one row when an account is bound to a sender
    of a channel, one when that binding ends, with why. Append-only: no code updates or
    deletes a row, and it outlives the credential, the channel and the account, so that
    "which sender held this account's access last week" can be answered afterwards.
    Deliberately without a ``workspace_id`` column (``environment`` instead): it is not
    deleted with an environment (``core.db.WORKSPACE_SCOPED_TABLES``)."""

    __tablename__ = "channel_binding_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    event: Mapped[str] = mapped_column(String(16))  # bound | ended
    # ended: one of the fixed words the code gives (`expired`, `signed_out`,
    # `channel_ended`, …) — never text from outside
    why: Mapped[str | None] = mapped_column(String(48), default=None)
    channel_id: Mapped[str] = mapped_column(String(32), index=True)
    channel_kind: Mapped[str] = mapped_column(String(16))
    channel_name: Mapped[str] = mapped_column(String(64))
    environment: Mapped[str] = mapped_column(String(32))
    agent_id: Mapped[str] = mapped_column(String(64))
    subject: Mapped[str] = mapped_column(String(200), index=True)  # the WHOLE sender id
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    username: Mapped[str] = mapped_column(String(64))
    credential_id: Mapped[str] = mapped_column(String(32), index=True)
