"""What ONE agent's execution role may do with the environment's memory.

An agent's process holds its execution role, and with own code (or a shell tool and an
injected instruction) it does whatever that role may. So what the role may do is held to
the agent's own actors, in the three places memory lives:

- S3 (events, session snapshots): the role's policy names `<prefix>/<store>/<agent>__*`
  (`agent_iam._memory_statements`).
- The memory index: the role is mapped to a security role of its own that searches and
  reads by id and writes nothing, with document-level security on its own actors
  (`memory_bootstrap.ensure_agent_access`). That confines WRITES for good. What a search
  can still learn of other agents' records is the engine's to decide, not this module's:
  see `docs/cn/interfaces/memory-backend.md`, "What stays possible".
- The extraction queue: the role may send, and the extraction function acts on a message
  only when the role that SENT it is registered here for the agent the message names
  (`register_sender`; the function reads SQS's `SenderId`, which no sender chooses).

`grant` runs in the provision stage of every deploy of an agent with memory on, `revoke`
when the agent's role is deleted. An environment upgraded from a release that granted the
whole store has roles and a wildcard mapping written by that release: `plan` lists what
narrowing them changes and `apply` does it — an operator's step
(`scripts/agent-memory.sh narrow`), never a side effect of a start or a bootstrap; the
bootstrap only adds the sender entries (`register_senders`), without which the extraction
function would act on no message of an agent deployed before it. What stays possible
afterwards: an agent's process reads the memory of ALL its own users.

None of this reaches an agent whose runtime does not use a role of its own — the shared
execution role (`per_agent_execution_roles` off, or an agent published while it was off
and not since): that role keeps the whole store and the read-write role, and the
extraction function acts on no message it sends, so such an agent's long-term memory is
not written any more. `plan` lists those agents (`Plan.not_covered`) and says when the
switch is off; the operator's command does not pass while there is one.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.core import naming
from app.core.config import get_settings
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec
from app.services import agent_iam, aws_clients, memory_selfhosted
from app.services import memory_bootstrap as mb
from app.services.workspace import WorkspaceContext

logger = logging.getLogger(__name__)

# Beside the memory prefix, not under it: no role of an agent has ever been granted a
# key here, and the bucket's expiry rule for `memory/` does not reach it.
SENDERS_PREFIX = "memory-senders"


def sender_key(role_id: str) -> str:
    return f"{SENDERS_PREFIX}/{role_id}.json"


def uses_memory(spec: AgentSpec) -> bool:
    return bool(spec.memory.short_term or spec.memory.long_term)


def registered_providers(db: Any = None) -> list[dict[str, str]]:
    """Where a model may be asked, and with which key: the address and the credential
    provider's name of every provider in the registry. A message's model blocks are held
    to these pairs by the extraction function.

    Read off the ledger, not off the snapshot this process published: a script, or the
    bootstrap, may have published none, and an entry written without the providers would
    have every extraction message of its agent dropped."""
    from app.core.db import SessionLocal
    from app.services import model_registry

    own = db is None
    db = SessionLocal() if own else db
    try:
        providers = model_registry.load_catalog(db).providers.values()
    finally:
        if own:
            db.close()
    pairs = {
        (str(row.credential_provider), str(row.base_url).rstrip("/"))
        for row in providers
        if row.credential_provider and row.base_url
    }
    return [{"credential_provider": name, "base_url": url} for name, url in sorted(pairs)]


def sender_entry(agent_id: str, db: Any = None) -> dict[str, Any]:
    return {"agent_id": agent_id, "providers": registered_providers(db)}


def _role_id(iam: Any, role_name: str) -> str:
    return str(iam.get_role(RoleName=role_name)["Role"]["RoleId"])


def _read_sender(s3: Any, bucket: str, role_id: str) -> dict[str, Any] | None:
    try:
        raw = s3.get_object(Bucket=bucket, Key=sender_key(role_id))["Body"].read()
    except Exception as exc:  # noqa: BLE001 — the SDK's typed error is client-specific
        if _code(exc) in ("NoSuchKey", "404"):
            return None
        raise
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def register_sender(s3: Any, bucket: str, role_id: str, entry: dict[str, Any]) -> bool:
    """Write the sender's entry when it is not already this one. True on a write."""
    if _read_sender(s3, bucket, role_id) == entry:
        return False
    s3.put_object(Bucket=bucket, Key=sender_key(role_id), Body=json.dumps(entry).encode(),
                  ContentType="application/json")
    return True


def _opensearch(workspace: WorkspaceContext) -> Any:
    """The memory index as its administrator (the security API is the administrator's)."""
    sub = memory_selfhosted.substrate_for(workspace)
    return aws_clients.opensearch_http(memory_selfhosted.os_ctx(workspace), sub.endpoint)


def _s3(workspace: WorkspaceContext) -> Any:
    return workspace.client("s3")


def _iam(workspace: WorkspaceContext) -> Any:
    return workspace.client("iam")


def _runtime_role(workspace: WorkspaceContext, agent: Agent) -> str:
    """The ARN of the role the agent's runtime uses now, as AgentCore says it (every
    method's agent is a runtime). Raises when it cannot be read."""
    from app.services.agentcore import runtime as rt
    from app.services.agentcore.client import control_client

    return str(rt.get_runtime(control_client(workspace), agent.resource_id).get("roleArn") or "")


def grant(
    agent: Agent,
    spec: AgentSpec,
    workspace: WorkspaceContext,
    role_arn: str,
    log: Callable[[str], None] = lambda _m: None,
    *,
    iam: Any = None,
) -> None:
    """The provision stage's part, after the role and its policy exist: an agent with
    memory on gets its security role on the index and its sender entry — a failure fails
    the stage, since the agent would recall nothing and nothing would be extracted. For
    one without memory nothing is asked of the index: its role's policy no longer reaches
    the domain or the queue, and what an earlier deploy left there goes with the role."""
    if not uses_memory(spec) or not memory_selfhosted.has_substrate(workspace):
        return
    sub = memory_selfhosted.substrate_for(workspace)
    if mb.ensure_agent_access(_opensearch(workspace), agent.id, role_arn):
        log(f"memory index: security role {naming.agent_security_role_name(agent.id)} "
            "(this agent's records, read-only)")
    iam = iam if iam is not None else _iam(workspace)
    role_id = _role_id(iam, agent_iam.role_name_for(agent.name, agent.id))
    if register_sender(_s3(workspace), sub.bucket, role_id, sender_entry(agent.id)):
        log("memory extraction: this role is registered as the agent's sender")


def revoke(
    agent: Agent,
    workspace: WorkspaceContext,
    log: Callable[[str], None] = lambda _m: None,
    *,
    iam: Any = None,
) -> None:
    """Take the agent's security role, its mapping and its sender entry away, before its
    execution role is deleted. Never raises: what is left names a role that is gone."""
    if not memory_selfhosted.has_substrate(workspace):
        return
    try:
        if mb.remove_agent_access(_opensearch(workspace), agent.id):
            log(f"memory index: security role {naming.agent_security_role_name(agent.id)} "
                "removed")
    except Exception as exc:  # noqa: BLE001 — never blocks a delete
        log(f"memory index: the agent's security role was not removed ({_why(exc)})")
    try:
        iam = iam if iam is not None else _iam(workspace)
        role_id = _role_id(iam, agent_iam.role_name_for(agent.name, agent.id))
        sub = memory_selfhosted.substrate_for(workspace)
        _s3(workspace).delete_object(Bucket=sub.bucket, Key=sender_key(role_id))
    except Exception as exc:  # noqa: BLE001 — an absent role has no entry to remove
        if not agent_iam._is_no_such_entity(exc):  # noqa: SLF001
            log(f"memory extraction: the sender entry was not removed ({_why(exc)})")


def register_senders(db: Any, log: Callable[[str], None] = lambda _m: None) -> dict[str, int]:
    """The sender entry of every agent with memory on — what the bootstrap does on its
    own after the memory stage: it adds, and takes nothing from anybody. Without it the
    extraction function, which arrives with the same update, would act on no message of an
    agent deployed before the update. Never raises; counts what it did."""
    from app.services.runtime_discovery import DISCOVERED_METHOD

    counts = {"registered": 0, "unchanged": 0, "failed": 0}
    try:
        for workspace in contexts(db).values():
            sub = memory_selfhosted.substrate_for(workspace)
            iam, s3 = _iam(workspace), _s3(workspace)
            rows = (
                db.query(Agent)
                .filter(Agent.workspace_id == workspace.id, Agent.status != "deleted",
                        Agent.method != DISCOVERED_METHOD)
                .all()
            )
            for agent in rows:
                memory = (agent.spec or {}).get("memory") or {}
                if not (memory.get("short_term") or memory.get("long_term")):
                    continue
                try:
                    role_id = _role_id(iam, agent_iam.role_name_for(agent.name, agent.id))
                    wrote = register_sender(s3, sub.bucket, role_id, sender_entry(agent.id, db))
                    counts["registered" if wrote else "unchanged"] += 1
                except Exception as exc:  # noqa: BLE001
                    if agent_iam._is_no_such_entity(exc):  # noqa: SLF001 — never deployed
                        continue
                    counts["failed"] += 1
                    log(f"memory extraction: the sender of {agent.name} was not registered "
                        f"({_why(exc)})")
    except Exception as exc:  # noqa: BLE001 — additive and repeated by the operator's step
        counts["failed"] += 1
        log(f"memory extraction: senders not registered ({_why(exc)})")
    return counts


# ── the operator's step on an environment upgraded from a release that granted more ──


@dataclass
class AgentPlan:
    """What narrowing one agent's role changes. `policy` holds the memory statements as
    they are and as they will be; the three flags say what is still to do."""

    agent_id: str
    name: str
    workspace_id: str
    role: str
    role_arn: str = ""
    role_id: str = ""
    before: list[dict[str, Any]] = field(default_factory=list)
    after: list[dict[str, Any]] = field(default_factory=list)
    narrow_policy: bool = False
    make_index_role: bool = False
    register_sender: bool = False
    unreadable: str = ""
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def pending(self) -> bool:
        return self.narrow_policy or self.make_index_role or self.register_sender


SHARED_ROLE, OTHER_ROLE, NOT_READ = "shared_role", "other_role", "not_read"


@dataclass
class NotCovered:
    """An agent with memory on that narrowing does not reach: its runtime does not use the
    agent's own role (`why`: the shared execution role, some other role — named in
    `detail` — or a role that could not be read, with the reason in `detail`). Nothing
    here changes it; publishing the agent again, with per-agent roles on, does."""

    agent_id: str
    name: str
    workspace_id: str
    why: str
    detail: str = ""


@dataclass
class Plan:
    agents: list[AgentPlan]
    mapped_agent_roles: list[str]
    # index roles of agents that are gone, or whose role carries no memory grant any more
    stale_index_roles: list[str] = field(default_factory=list)
    mapping_unreadable: str = ""
    mapping_failed: str = ""
    stale_failed: str = ""
    # what this step does not narrow, and must not report as narrowed
    not_covered: list[NotCovered] = field(default_factory=list)
    per_agent_roles_off: bool = False

    @property
    def pending(self) -> bool:
        return bool(self.mapped_agent_roles or self.stale_index_roles) or any(
            a.pending for a in self.agents)

    @property
    def failures(self) -> list[str]:
        out = [f"{a.name}: {step}: {why}" for a in self.agents for step, why in a.failed.items()]
        out += [f"{a.name}: not read: {a.unreadable}" for a in self.agents if a.unreadable]
        out += [f"{row.name}: the role its runtime uses was not read: {row.detail}"
                for row in self.not_covered if row.why == NOT_READ]
        if self.mapping_unreadable:
            out.append(f"read-write mapping: not read: {self.mapping_unreadable}")
        if self.mapping_failed:
            out.append(f"read-write mapping: {self.mapping_failed}")
        if self.stale_failed:
            out.append(self.stale_failed)
        return out


def _code(exc: BaseException) -> str:
    """The AWS error code of a client error (or the OpenSearch status), '' otherwise."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return str((response.get("Error") or {}).get("Code") or "")
    status = getattr(exc, "status", None)
    return f"HTTP {status}" if isinstance(status, int) else ""


def _why(exc: BaseException) -> str:
    return _code(exc) or type(exc).__name__


def _memory_part(document: dict | None) -> list[dict[str, Any]]:
    return [s for s in agent_iam._statement_list(document or {})  # noqa: SLF001
            if isinstance(s, dict) and str(s.get("Sid", "")).startswith("Memory")]


def _plan_agent(
    db: Any, agent: Agent, workspace: WorkspaceContext, os_http: Any
) -> AgentPlan | None:
    """None for an agent whose role carries no memory grant (or has no role)."""
    role = agent_iam.role_name_for(agent.name, agent.id)
    row = AgentPlan(agent_id=agent.id, name=agent.name, workspace_id=workspace.id, role=role)
    iam = _iam(workspace)
    try:
        live = iam.get_role_policy(
            RoleName=role, PolicyName=agent_iam.capability_policy_name(agent.name))
    except Exception as exc:  # noqa: BLE001
        if agent_iam._is_no_such_entity(exc):  # noqa: SLF001
            return None
        row.unreadable = f"role policy ({_why(exc)})"
        return row
    document = agent_iam._policy_as_dict(live.get("PolicyDocument")) or {}  # noqa: SLF001
    row.before = _memory_part(document)
    if not row.before:
        return None
    narrowed = agent_iam.narrowed_memory_statements(document, agent.id)
    row.after = _memory_part(narrowed)
    row.narrow_policy = row.after != row.before
    try:
        row.role_arn = workspace.arn("iam", f"role/{role}", region="")
        row.role_id = _role_id(iam, role)
        sub = memory_selfhosted.substrate_for(workspace)
        row.make_index_role = not mb.agent_access_state(os_http, agent.id, row.role_arn)
        row.register_sender = _read_sender(
            _s3(workspace), sub.bucket, row.role_id) != sender_entry(agent.id, db)
    except Exception as exc:  # noqa: BLE001
        row.unreadable = f"index role or sender entry ({_why(exc)})"
    return row


def _not_covered(agent: Agent, workspace: WorkspaceContext) -> NotCovered | None:
    """The agent as something narrowing does not reach, or None: an agent without memory
    or without a runtime (never deployed) is not asked about, and one whose runtime uses
    its own role is what the rest of the plan is about."""
    memory = (agent.spec or {}).get("memory") or {}
    if not (memory.get("short_term") or memory.get("long_term")) or not agent.resource_id:
        return None
    row = NotCovered(agent_id=agent.id, name=agent.name, workspace_id=workspace.id, why="")
    try:
        live = _runtime_role(workspace, agent)
    except Exception as exc:  # noqa: BLE001 — said, never taken for "on its own role"
        row.why, row.detail = NOT_READ, _why(exc)
        return row
    if live.endswith(f":role/{agent_iam.role_name_for(agent.name, agent.id)}"):
        return None
    row.why = SHARED_ROLE if live and live == agent_iam.shared_role_arn(workspace) else OTHER_ROLE
    row.detail = live.rsplit("/", 1)[-1]
    return row


def contexts(db: Any) -> dict[str, WorkspaceContext]:
    """The workspaces of this environment that have the memory substrate, by id."""
    from app.models.ledger import Workspace
    from app.services.workspace import workspace_context

    out = {}
    for row in db.query(Workspace).all():
        ctx = workspace_context(row)
        if memory_selfhosted.has_substrate(ctx):
            out[row.id] = ctx
    return out


def _substrate_roles(workspaces: Any) -> tuple[str, ...]:
    """The roles the memory stage maps to the read-write role itself: each workspace's
    shared execution role and the extraction function's. They stay mapped."""
    roles: list[str] = []
    for workspace in workspaces:
        resources = workspace.resources or {}
        for key in ("execution_role_arn", "memory_extractor_role_arn"):
            value = str(resources.get(key) or "")
            if value and value not in roles:
                roles.append(value)
    return tuple(roles)


def plan(db: Any) -> Plan:
    """Read-only: every agent of the environment whose role carries a memory grant, with
    what narrowing changes on it, and the agent roles the read-write mapping still names —
    and what narrowing does not reach: the agents with memory on whose runtime does not
    use a role of its own, and whether per-agent roles are turned off altogether."""
    from app.services.runtime_discovery import DISCOVERED_METHOD

    by_id = contexts(db)
    agents: list[AgentPlan] = []
    not_covered: list[NotCovered] = []
    mapped: list[str] = []
    mapping_unreadable = ""
    seen: set[str] = set()
    for workspace in by_id.values():
        os_http = _opensearch(workspace)
        pattern = workspace.arn("iam", agent_iam.agent_role_pattern(), region="")
        if pattern not in seen:  # one mapping per environment, one pattern per account
            seen.add(pattern)
            try:
                live = mb._security_get(os_http, mb._mapping_path()) or {}  # noqa: SLF001
                mapped += [u for u in mb.agent_role_entries(
                    list(live.get("users") or []), pattern, _substrate_roles(by_id.values()))
                    if u not in mapped]
            except Exception as exc:  # noqa: BLE001
                mapping_unreadable = _why(exc)
        rows = (
            db.query(Agent)
            .filter(Agent.workspace_id == workspace.id, Agent.status != "deleted",
                    Agent.method != DISCOVERED_METHOD)
            .order_by(Agent.created_at)
            .all()
        )
        for agent in rows:
            row = _plan_agent(db, agent, workspace, os_http)
            if row is not None:
                agents.append(row)
            gap = _not_covered(agent, workspace)
            if gap is not None:
                not_covered.append(gap)
    stale: list[str] = []
    if not mapping_unreadable:
        held = {row.agent_id for row in agents}
        try:
            for workspace in by_id.values():
                stale += [agent_id for agent_id in mb.agent_access_ids(_opensearch(workspace))
                          if agent_id not in held and agent_id not in stale]
        except Exception as exc:  # noqa: BLE001
            mapping_unreadable = _why(exc)
    return Plan(agents=agents, mapped_agent_roles=mapped, stale_index_roles=stale,
                mapping_unreadable=mapping_unreadable, not_covered=not_covered,
                per_agent_roles_off=not get_settings().per_agent_execution_roles)


def apply(db: Any, log: Callable[[str], None] = lambda _m: None) -> Plan:
    """Do what `plan` lists, one agent after the other: the agent's index role and its
    sender entry first (they add), then the narrowed policy; an index role whose agent is
    gone, or no longer has a memory grant, is removed. The agent roles leave the read-write
    mapping last, and only when every agent that reads the index has its own role there —
    otherwise that agent would recall nothing. A step that fails is recorded
    on its row and the others go on. Returns the plan as it reads afterwards, with the
    failures of this run."""
    todo = plan(db)
    by_id = contexts(db)
    failed: dict[str, dict[str, str]] = {}
    for row in todo.agents:
        if row.unreadable or not row.pending:
            continue
        workspace = by_id[row.workspace_id]
        errors: dict[str, str] = {}
        if row.make_index_role:
            try:
                mb.ensure_agent_access(_opensearch(workspace), row.agent_id, row.role_arn)
                log(f"{row.name}: index role written")
            except Exception as exc:  # noqa: BLE001
                errors["index role"] = _why(exc)
        if row.register_sender:
            try:
                sub = memory_selfhosted.substrate_for(workspace)
                register_sender(_s3(workspace), sub.bucket, row.role_id,
                                sender_entry(row.agent_id, db))
                log(f"{row.name}: sender registered")
            except Exception as exc:  # noqa: BLE001
                errors["sender entry"] = _why(exc)
        if row.narrow_policy:
            try:
                iam = _iam(workspace)
                name = agent_iam.capability_policy_name(row.name)
                live = iam.get_role_policy(RoleName=row.role, PolicyName=name)
                document = agent_iam._policy_as_dict(live.get("PolicyDocument")) or {}  # noqa: SLF001
                iam.put_role_policy(
                    RoleName=row.role, PolicyName=name, PolicyDocument=json.dumps(
                        agent_iam.narrowed_memory_statements(document, row.agent_id)))
                log(f"{row.name}: role policy narrowed")
            except Exception as exc:  # noqa: BLE001
                errors["role policy"] = _why(exc)
        if errors:
            failed[row.agent_id] = errors
    stale_failed = ""
    for agent_id in todo.stale_index_roles:
        try:
            for workspace in by_id.values():
                mb.remove_agent_access(_opensearch(workspace), agent_id)
            log(f"index role of {agent_id} removed (no agent, or no memory grant)")
        except Exception as exc:  # noqa: BLE001
            stale_failed = f"index role of {agent_id} not removed: {_why(exc)}"
    after = plan(db)
    after.stale_failed = stale_failed
    for row in after.agents:
        row.failed = failed.get(row.agent_id, {})
    if after.mapped_agent_roles and not after.mapping_unreadable:
        without = [a.name for a in after.agents if a.make_index_role or a.unreadable]
        if without:
            after.mapping_failed = (
                "agent roles left in the mapping: no index role yet for "
                + ", ".join(sorted(without)))
        else:
            try:
                for workspace in by_id.values():
                    pattern = workspace.arn("iam", agent_iam.agent_role_pattern(), region="")
                    gone = mb.unmap_agent_roles(
                        _opensearch(workspace), pattern, _substrate_roles(by_id.values()))
                    if gone:
                        log(f"read-write mapping: {len(gone)} agent role entr"
                            f"{'y' if len(gone) == 1 else 'ies'} removed")
                after.mapped_agent_roles = plan(db).mapped_agent_roles
            except Exception as exc:  # noqa: BLE001
                after.mapping_failed = _why(exc)
    return after
