"""Creation-time validation of a spec against its method's declared domain.

The ONE request-boundary call every creation entry point makes before its first write —
``POST /api/agents`` and the re-publish routes (``routers.agents.republish_agent``): the method's
``MethodCapabilities`` (declared at ``register_method``) decide what its generate stage can
render, the workspace's resource map decides what the deploy can reach.
Proof: ``tests/test_creation_matrix.py`` and
``tests/test_fail_early_guard.py``.
"""

import json
import re
from typing import Any

from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.deployer.pipeline import method_capabilities
from app.models.ledger import Agent, KnowledgeBase, RegistryRecord
from app.schemas import skill_path
from app.schemas.agent import (
    GATEWAY_TOOL_UNBOUND_CODE,
    METHOD_UNSUPPORTED_CODE,
    RESOURCE_MISSING_CODE,
    AgentSpec,
    GatewayToolUnbound,
    MethodUnsupported,
    WorkspaceResourceMissing,
    validate_against_method,
)
from app.services import model_roles, registry_backend

REFERENCE_MISSING_CODE = "agent.reference_missing"
SKILL_NOT_APPROVED_CODE = "agent.skill_not_approved"
BUILTIN_UNSUPPORTED_CODE = "agent.builtin_unsupported"


def require_method_support(spec: AgentSpec, workspace: Any, db: Session) -> None:
    """422 ``agent.method_unsupported`` ``{method, field, value, supported}`` for an option
    the method cannot render; 409 ``workspace.resource_missing`` ``{resource, how_to_fix}``
    for a workspace resource the deploy needs. Makes no AWS call; the one ledger lookup is
    ``require_known_references``."""
    try:
        validate_against_method(spec, method_capabilities(spec.method), workspace)
    except MethodUnsupported as exc:
        detail = exc.detail()
        if exc.field == "tools.builtin":
            # the refusal's second code, an alias on the wire (docs/api.md)
            detail["legacy_code"] = BUILTIN_UNSUPPORTED_CODE
        raise AppError(METHOD_UNSUPPORTED_CODE, str(exc), detail, status_code=422) from exc
    except WorkspaceResourceMissing as exc:
        raise AppError(RESOURCE_MISSING_CODE, str(exc), exc.detail(), status_code=409) from exc
    except GatewayToolUnbound as exc:
        raise AppError(GATEWAY_TOOL_UNBOUND_CODE, str(exc), exc.detail(), status_code=422) from exc
    require_known_references(db, workspace, spec)


def skill_reference_missing(path: str) -> AppError:
    """422 ``agent.reference_missing`` for a skill path that is not a skill of this
    workspace the caller may attach — one answer for another bucket's path, for a
    ``skills/<name>/`` path no Registry skill record names and (under isolation,
    ``agent_access.check_pins``) for the bundle of an agent hidden from the caller, so
    none says which it was."""
    return _reference_missing(
        "skills", path, "skill", f"skills: {path!r} is not a skill of this workspace",
        "pick a skill from GET /api/registry/attachables (the approved skill records), or "
        "attach a bundle with POST /api/agent-skills/import and use the path it returns",
    )


def _require_workspace_skills(workspace: Any, spec: AgentSpec) -> None:
    """Every ``skills[]`` path is in THIS workspace's artifacts
    bucket. The spec has already refused any shape but the two the platform hands out
    (``schemas/skill_path``); a path of that shape in another bucket would have the package
    stage read that bucket with the console host's credentials."""
    bucket = (getattr(workspace, "resources", None) or {}).get("artifacts_bucket")
    for path in spec.skills:
        try:
            skill_path.in_bucket(path, bucket)
        except ValueError as exc:
            raise skill_reference_missing(path) from exc


SKILL_APPROVED = "APPROVED"
#: Who moves a skill record to APPROVED (`routers/registry.record_action`: approve / publish
#: are an administrator's, 403 `registry.approval_admin_only` for a member).
SKILL_DECIDED_BY = "administrator"

# What the person does next, by the state the record is in (`registry_local.TRANSITIONS`).
_SKILL_NEXT_STEP = {
    "DRAFT": "submit it for review in the Registry and ask a console administrator to "
             "approve it",
    "PENDING_APPROVAL": "it is waiting for review — ask a console administrator to approve "
                        "it in the Registry",
    "REJECTED": "a console administrator rejected it — correct the skill, submit it again "
                "and ask an administrator to approve it",
    "DEPRECATED": "a console administrator disabled it and that is final — delete the "
                  "record, register the skill again and ask an administrator to approve it",
}


def _is_skill_record(row: RegistryRecord) -> bool:
    try:
        return registry_backend.platform_record_type(row.record_type or "") == "AGENT_SKILLS"
    except ValueError:
        return False


def skill_not_approved(path: str, record: RegistryRecord) -> AppError:
    """422 ``agent.skill_not_approved {field, value, kind, skill, status, record_id,
    decided_by, how_to_fix}``: which skill, the state its Registry record is in, and who
    decides (an administrator — a member cannot approve)."""
    status = str(record.status or "").upper() or "UNKNOWN"
    next_step = _SKILL_NEXT_STEP.get(
        status, "ask a console administrator to approve it in the Registry")
    return AppError(
        SKILL_NOT_APPROVED_CODE,
        f"skills: skill {record.name!r} is {status} in the Registry, not {SKILL_APPROVED} — "
        f"an agent attaches only a skill an administrator approved; {next_step}, or take the "
        "skill off this agent",
        {"field": "skills", "value": path, "kind": "skill", "skill": record.name,
         "status": status, "record_id": record.id, "decided_by": SKILL_DECIDED_BY,
         "how_to_fix": f"{next_step}, or remove the skill from the agent and publish again"},
        status_code=422,
    )


def _approved_version(record: RegistryRecord, bucket: str | None) -> skill_path.SkillPath:
    """The bundle the APPROVED skill record names — its definition's ``path``: the version
    its last content write uploaded, which is what was approved (a content write moves the
    record to another version and back to DRAFT in one row update). ``ValueError`` when the
    record names no bundle of this workspace's bucket under its own name."""
    try:
        definition = json.loads(
            record.descriptors["agentSkills"]["skillDefinition"]["inlineContent"])
        path = definition["path"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"skill record {record.id} names no bundle") from exc
    skill = skill_path.in_bucket(path, bucket)
    if not skill.record or skill.name != record.name:
        raise ValueError(f"skill record {record.id} names a bundle that is not its own")
    return skill


def require_approved_skills(db: Session, workspace: Any, spec: AgentSpec, *,
                            pin: bool = True) -> None:
    """An agent attaches only APPROVED Registry skills — the ONE
    judgement, asked by every request that publishes a spec (``require_known_references``
    for a creation and every re-publish; ``canary_routers.create_runtime_canary`` for a
    candidate version), whoever asks, an administrator included.

    A record's path (``skills/_v/<version>/<name>/``, or the unversioned prefix
    ``skills/<name>/``) stands for the workspace's skill record of that NAME. It is accepted
    when such a record exists and every record of that name is APPROVED:

    * no record — never registered, or deleted since — is 422 ``agent.reference_missing``
      (``kind: skill``): nothing vouches for what lies under the prefix;
    * a record in any other state — DRAFT, PENDING_APPROVAL, REJECTED, DEPRECATED, or a
      status this build does not know — is 422 ``agent.skill_not_approved``.

    **And the spec is pinned to what was approved**: the entry is REPLACED, in
    ``spec.skills``, by the path the approved record names now (``_approved_version``) —
    whatever version the request wrote. Which content an agent reads is never the
    request's to choose: a hand-written path of an earlier version, of a draft or of the
    unversioned prefix resolves to the same thing, the version approved at this publish.
    Every write of a skill's content goes to a version of its own
    (``registry_console``), so the pinned prefix does not change afterwards: a Harness
    agent, which reads its skills from S3 at session start, and a ``zip_runtime`` package
    stage, which runs after this request has answered, read what was approved here. The
    callers store and deploy the spec they passed (as with a gateway tool's
    ``gateway_url``, ``_require_gateway_ids_resolved``). An approved record that names no
    bundle of its own in this workspace's bucket is refused like a missing one.

    ``pin=False`` judges and leaves the paths as they are — for ONE caller, the runtime
    canary, whose spec is the agent's stored spec (pinned at its last publish, never a
    request's text) with a prompt edit on it: the candidate is a new version of the SAME
    runtime, runs under the role that publish derived (it may read the versions that
    spec names and no other), and is compared with the champion on the edit alone. It
    keeps the versions the champion reads; the next ordinary publish pins the ones
    approved then. Never pass ``pin=False`` for a spec a request wrote.

    The whole list is judged on every publish, not only what the request added: a skill
    that left APPROVED after it was attached (edited → DRAFT, disabled, record deleted) is
    refused at the agent's next publish; the deployed agent itself is not touched and goes
    on reading the version it was published with. Read from the ledger in the caller's
    session, so no registry backend has to be registered for the answer to be "no".

    NOT judged: ``agent-skills/<id>/<name>/`` — a bundle attached without a record (the
    create wizard's upload, ``routers/agent_skills``) has no record and no review to ask
    about. Whether that path stays is not decided here; this function only refuses to treat
    it as approved by the Registry (``docs/cn/interfaces/registry-backend.md``, "What an
    agent may attach").
    """
    parsed: list[tuple[str, skill_path.SkillPath]] = []
    for path in spec.skills:
        try:
            parsed.append((path, skill_path.parse(path)))
        except ValueError as exc:  # a spec that did not pass its validator
            raise skill_reference_missing(path) from exc
    names = {skill.name for _path, skill in parsed if skill.record}
    if not names:
        return
    records: dict[str, list[RegistryRecord]] = {}
    for row in (db.query(RegistryRecord)
                .filter(RegistryRecord.workspace_id == workspace.id,
                        RegistryRecord.name.in_(sorted(names)))
                .order_by(RegistryRecord.created_at, RegistryRecord.id).all()):
        if _is_skill_record(row):
            records.setdefault(row.name, []).append(row)
    bucket = (getattr(workspace, "resources", None) or {}).get("artifacts_bucket")
    pinned: list[str] = []
    for path, skill in parsed:
        if not skill.record:
            pinned.append(path)
            continue
        rows = records.get(skill.name)
        if not rows:
            raise skill_reference_missing(path)
        for row in rows:
            if str(row.status or "").upper() != SKILL_APPROVED:
                raise skill_not_approved(path, row)
        try:
            approved = _approved_version(rows[0], bucket).uri
        except ValueError as exc:
            raise skill_reference_missing(path) from exc
        if approved not in pinned:  # two spellings of one skill are one entry
            pinned.append(approved)
    if pin and pinned != list(spec.skills):
        spec.skills = pinned


def require_known_references(db: Session, workspace: Any, spec: AgentSpec) -> None:
    """Every ``knowledge_bases[].kb_id`` names a knowledge base of THIS workspace
    (a ledger row — the CN KB is self-hosted); a bogus id would deploy ACTIVE and fail at
    the first search. 422 ``agent.reference_missing {field, value, kind, how_to_fix}``.
    The same answer for a ``skills[]`` path outside this workspace's artifacts bucket or
    one no Registry skill record names; a record that is not APPROVED is 422
    ``agent.skill_not_approved`` (``require_approved_skills``).
    Visibility (isolated mode) is ``agent_access.check_pins``' job and answers 404 first."""
    if spec.memory.long_term:
        # long-term records are written by the extraction model: without one every turn's
        # extraction fails and the agent remembers nothing, with no word on any page
        model_roles.require("memory_extract")
    _resolve_gateway_records(db, workspace, spec)
    _require_gateway_ids_resolved(db, spec, workspace)
    _require_a2a_peers(db, workspace, spec)
    _require_workspace_skills(workspace, spec)
    require_approved_skills(db, workspace, spec)
    wanted = [ref.kb_id for ref in spec.knowledge_bases]
    if not wanted:
        return
    known = {
        row[0] for row in db.query(KnowledgeBase.kb_id)
        .filter(KnowledgeBase.workspace_id == workspace.id, KnowledgeBase.kb_id.in_(wanted))
        .all()
    }
    for kb_id in wanted:
        if kb_id not in known:
            raise AppError(
                REFERENCE_MISSING_CODE,
                f"knowledge_bases: {kb_id!r} is not a knowledge base of this workspace",
                {"field": "knowledge_bases", "value": kb_id, "kind": "knowledge_base",
                 "how_to_fix": "pick a knowledge base from GET /api/knowledge-bases/attachable, "
                               "or create it first"},
                status_code=422,
            )


A2A_PEER_KIND = "a2a_peer"
GATEWAY_RECORD_KIND = "gateway_record"


def _gateway_url_id(url: str) -> str:
    """The gateway id a Gateway MCP endpoint URL names (``https://<id>.gateway.…/mcp``)."""
    match = re.match(r"^https://([0-9a-z-]+)\.gateway\.bedrock-agentcore\.", url or "")
    return match.group(1) if match else ""


def _reference_missing(field: str, value: str, kind: str, message: str,
                       how_to_fix: str) -> AppError:
    return AppError(REFERENCE_MISSING_CODE, message,
                    {"field": field, "value": value, "kind": kind, "how_to_fix": how_to_fix},
                    status_code=422)


def _require_gateway_ids_resolved(db: Session, spec: AgentSpec, workspace: Any) -> None:
    """Resolve every Gateway ToolRef to a gateway of THIS environment and its authoritative
    URL: the workspace's own, or one an administrator adopted (`gateway_ownership`). The
    agent's execution role is granted ``InvokeGateway`` on the id a spec names, so another
    gateway of the account — another environment's — is refused before it is even read."""
    gateway_refs = [t for t in spec.tools if t.type == "gateway"]
    if not gateway_refs:
        return
    resources = getattr(workspace, "resources", None) or {}
    workspace_gateway_id = str(resources.get("gateway_id") or "")
    for tool in gateway_refs:
        gateway_id = str((tool.config or {}).get("gateway_id") or "")
        if not gateway_id:
            exc = GatewayToolUnbound(tool.name, "absent", gateway_id or None, workspace_gateway_id)
            raise AppError(GATEWAY_TOOL_UNBOUND_CODE, str(exc), exc.detail(), status_code=422)
        if gateway_id == workspace_gateway_id:
            tool.config.pop("gateway_url", None)
            if resources.get("gateway_url"):
                tool.config["gateway_url"] = str(resources["gateway_url"])
        else:
            from app.services import gateway_ownership
            from app.services.agentcore.client import control_client
            from app.services.agentcore.gateway import get_gateway

            try:
                if not gateway_ownership.is_managed(workspace, gateway_id, db):
                    raise ValueError("not a gateway of this environment")
                detail = get_gateway(control_client(workspace), gateway_id)
                arn = str(detail.get("gatewayArn") or "").split(":")
                if len(arn) < 6 or arn[3] != workspace.region or arn[4] != workspace.account_id:
                    raise ValueError("gateway account or region differs")
            except Exception as cause:
                exc = GatewayToolUnbound(tool.name, "foreign", gateway_id, workspace_gateway_id)
                raise AppError(GATEWAY_TOOL_UNBOUND_CODE, str(exc), exc.detail(),
                               status_code=422) from cause
            tool.config["gateway_url"] = detail["gatewayUrl"]


def _resolve_gateway_records(db: Session, workspace: Any, spec: AgentSpec) -> None:
    """Record-only refs: ``config.record_id`` must be an MCP registry record of
    THIS workspace whose server URL is the workspace Gateway's endpoint; the stored spec is then
    normalised with ``config.gateway_id`` so ``agent_iam`` and the renderer agree."""
    resources = getattr(workspace, "resources", None) or {}
    workspace_gateway_id = str(resources.get("gateway_id") or "")
    pending = [t for t in spec.tools
               if t.type == "gateway" and not (t.config or {}).get("gateway_id")]
    if not pending:
        return
    wanted = [str(t.config["record_id"]) for t in pending]
    rows = {row.id: row for row in db.query(RegistryRecord)
            .filter(RegistryRecord.workspace_id == workspace.id, RegistryRecord.id.in_(wanted))
            .all()}
    for tool in pending:
        record_id = str(tool.config["record_id"])
        row = rows.get(record_id)
        if row is None:
            raise _reference_missing(
                "tools.gateway.record_id", record_id, GATEWAY_RECORD_KIND,
                f"gateway tool {tool.name!r}: record {record_id!r} is not a registry record of "
                "this workspace",
                "pick the server from GET /api/registry/attachables "
                "(mcp_servers[].record_id)")
        url = ""
        try:
            mcp = (row.descriptors or {}).get("mcp") or {}
            server = json.loads(mcp["server"]["inlineContent"])
            url = str((server.get("remotes") or [{}])[0].get("url") or "")
        except (KeyError, TypeError, ValueError, IndexError):
            url = ""
        gateway_id = _gateway_url_id(url)
        if not gateway_id:
            exc = GatewayToolUnbound(tool.name, "foreign", _gateway_url_id(url) or url or None,
                                     workspace_gateway_id)
            raise AppError(GATEWAY_TOOL_UNBOUND_CODE, str(exc), exc.detail(), status_code=422)
        tool.config["gateway_id"] = gateway_id  # checked against AWS before any write


def _arn_account(arn: str) -> tuple[str, str]:
    parts = arn.split(":")
    return (parts[1], parts[4]) if len(parts) >= 6 else ("", "")


def _require_a2a_peers(db: Session, workspace: Any, spec: AgentSpec) -> None:
    """An ``a2a`` ToolRef is bound to an ACTIVE A2A server agent of THIS
    workspace — ``config.record_id`` is an APPROVED A2A registry record of the workspace, the
    agent owning that record (``Agent.registry_record_id``, the attachables chain) is active with
    ``protocol: a2a``, and ``config.runtime_arn`` is exactly that agent's Runtime ARN in this
    account and partition. Otherwise the consumer's role would be granted ``InvokeAgentRuntime``
    on an arbitrary runtime (any 12-digit account) while the hub's token audience
    (``principal_mint._peer_ids``) names something else."""
    refs = [t for t in spec.tools if t.type == "a2a"]
    if not refs:
        return
    account = str(getattr(workspace, "account_id", "") or "")
    region = str(getattr(workspace, "region", "") or "")
    partition = "aws-cn" if region.startswith("cn-") else "aws"
    record_ids = [str((t.config or {}).get("record_id") or "") for t in refs]
    records = {row.id: row for row in db.query(RegistryRecord)
               .filter(RegistryRecord.workspace_id == workspace.id,
                       RegistryRecord.id.in_(record_ids)).all()}
    owners = {}
    for row in (db.query(Agent)
                .filter(Agent.workspace_id == workspace.id,
                        Agent.registry_record_id.in_(record_ids), Agent.status != "deleted")
                .order_by(Agent.updated_at.desc()).all()):
        owners.setdefault(row.registry_record_id or "", row)
    how = "pick the peer from GET /api/registry/attachables (agents[] with attachable: true)"
    for tool in refs:
        record_id = str((tool.config or {}).get("record_id") or "")
        arn = str((tool.config or {}).get("runtime_arn") or "")
        field = "tools.a2a"
        record = records.get(record_id)
        if record is None or str(record.status).upper() != "APPROVED":
            raise _reference_missing(field, record_id, A2A_PEER_KIND,
                                     f"a2a peer {tool.name!r}: record {record_id!r} is not an "
                                     "APPROVED A2A record of this workspace", how)
        agent = owners.get(record_id)
        if agent is None or agent.status != "active" or not agent.arn \
                or (agent.spec or {}).get("protocol") != "a2a":
            raise _reference_missing(field, record_id, A2A_PEER_KIND,
                                     f"a2a peer {tool.name!r}: no active A2A server agent of "
                                     "this workspace owns record {record_id!r}".replace(
                                         "{record_id!r}", repr(record_id)), how)
        arn_partition, arn_account = _arn_account(arn)
        if arn != agent.arn or arn_account != account or arn_partition != partition:
            raise _reference_missing(field, arn, A2A_PEER_KIND,
                                     f"a2a peer {tool.name!r}: config.runtime_arn is not the "
                                     f"peer's Runtime ARN in this workspace ({agent.arn})", how)
