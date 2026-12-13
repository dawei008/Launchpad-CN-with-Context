#!/usr/bin/env python
"""Report which agents are still on the shared execution role.

    cd backend && uv run python scripts/migrate_agent_roles.py

Migration is a **re-publish**, not a hand-rolled `UpdateAgentRuntime`. Two reasons:

* `UpdateAgentRuntime` **resets fields that are omitted** from the request, so a
  partial update would silently clear `filesystemConfigurations`,
  `protocolConfiguration` or the environment. The deploy pipeline already builds the
  full, correct payload for every method.
* the provision stage is where per-agent roles are created, so re-publishing gets the
  role, its policies, and the runtime update in one already-tested path.

So this script reports, and prints the re-publish call to make. It deliberately does
not mutate anything: a re-publish rebuilds the artifact (pip / CodeBuild), which is
an operator's decision to schedule, not a script's to trigger silently.

**Order matters.** Re-publishing also re-validates the spec, so an agent whose
`requirements` are unpinned is refused. Write each of its requirements as
`name==version` first; the refusal names every entry that is not.
"""

import sys

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent
from app.services import agent_iam
from app.services.agentcore import runtime as rt
from app.services.agentcore.client import control_client
from app.services.runtime_discovery import DISCOVERED_METHOD
from app.services.workspace import WorkspaceContext, default_workspace_context


def _live_role(agent: Agent, workspace: WorkspaceContext) -> str | None:
    """The role the agent's runtime is using; None for an agent without a runtime (never
    deployed). Every method's agent is a runtime. Raises when AWS did not answer — the
    caller says so: "could not read" is not "not on the shared role"."""
    if not agent.resource_id:
        return None
    return rt.get_runtime(control_client(workspace), agent.resource_id).get("roleArn") or ""


def _why(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    code = (response.get("Error") or {}).get("Code") if isinstance(response, dict) else ""
    return str(code or type(exc).__name__)


def main() -> int:
    settings = get_settings()
    workspace = default_workspace_context()
    shared = agent_iam.shared_role_arn(workspace)
    if not settings.per_agent_execution_roles:
        print("per_agent_execution_roles is off — nothing to migrate to.")
        return 0

    db = SessionLocal()
    try:
        # Hub workspace only: the live-role read below goes through one context,
        # so an agent in another account/region would be probed with the wrong
        # client and report as unreadable. Run it per workspace when that matters.
        agents = (
            db.query(Agent)
            .filter(
                Agent.workspace_id == DEFAULT_WORKSPACE_ID,
                Agent.status != "deleted",
                Agent.method != DISCOVERED_METHOD,
            )
            .order_by(Agent.created_at)
            .all()
        )
    finally:
        db.close()

    on_shared: list[tuple[Agent, str]] = []
    unknown: list[tuple[Agent, str]] = []
    undeployed: list[Agent] = []
    migrated: list[Agent] = []
    for agent in agents:
        try:
            role = _live_role(agent, workspace)
        except Exception as exc:  # noqa: BLE001 — one agent must not end the report
            unknown.append((agent, _why(exc)))
            continue
        if role is None:
            undeployed.append(agent)
        elif shared and role == shared:
            on_shared.append((agent, role))
        else:
            migrated.append(agent)

    print(f"shared role: {shared or '(not configured)'}\n")
    print(f"already on a per-agent role: {len(migrated)}")
    for agent in migrated:
        print(f"  {agent.name} ({agent.method})")

    print(f"\nstill on the shared role: {len(on_shared)}")
    for agent, _role in on_shared:
        target = agent_iam.role_name_for(agent.name, agent.id)
        print(f"  {agent.name} ({agent.method}) → will become {target}")

    if undeployed:
        print(f"\nnever deployed (no runtime): {len(undeployed)}")
        for agent in undeployed:
            print(f"  {agent.name} ({agent.method})")

    if unknown:
        print(f"\ncould not read the live role: {len(unknown)}")
        for agent, why in unknown:
            print(f"  {agent.name} ({agent.method}) — {why}")
        print("  This is NOT a statement that these agents are off the shared role: read "
              "them again\n  (the host's role needs bedrock-agentcore:GetAgentRuntime).")

    if on_shared:
        print(
            "\nTo migrate, re-publish each one from the console (Agents → re-publish)\n"
            "or POST /api/agents/{id}/redeploy with its current spec. The provision\n"
            "stage creates the per-agent role and the deploy stage moves the runtime\n"
            "onto it, using the full update payload.\n\n"
            "Pin the agent's requirements FIRST (each one as name==version) — a\n"
            "re-publish re-validates the spec, and an unpinned requirement is refused."
        )
    return 1 if unknown else 0


if __name__ == "__main__":
    sys.exit(main())
