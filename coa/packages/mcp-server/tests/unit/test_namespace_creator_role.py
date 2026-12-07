# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A holder of ``namespace-creator`` at the MCP endpoint, through the real grant resolver and the
real Cedar evaluator.

The role is a platform grant (``GLOBAL``) that permits creating a namespace and nothing else. No
tool runs for its holder in a namespace they hold no role on: not by the Cedar gate, and not by
the resolver's own emptiness check, which names the two cross-namespace roles and does not let
every holder of *a* platform role through. In a namespace they created they are its owner.
"""

from __future__ import annotations

from pathlib import Path

import coa_authorization
import pytest
from coa_mcp.auth import grant_resolver
from coa_mcp.auth.claims import CallerIdentity
from coa_mcp.auth.grant_resolver import TOOL_CEDAR_ACTION, GrantDeniedError, resolve_grant
from coa_serve.role_resolver import ResolvedProfile as ServeProfile

pytestmark = pytest.mark.unit

USER = "6f1c2a4e-0000-4000-8000-0000000c4ea7"
OWN = "1111aaaa-2222-4333-8444-555555555555"
SOMEBODY_ELSES = "99999999-2222-4333-8444-555555555555"
SEED = Path(coa_authorization.__file__).parent / "seed"
FILES = {
    "default": "default.cedar",
    "namespace-creator": "global_namespace_creator.cedar",
    "namespace-owner": "namespace_owner.cedar",
    "platform-viewer": "global_viewer.cedar",
}
CALLER = CallerIdentity(user_id=USER, agent_id=None, namespaces=[], roles=[], raw_claims={"email": "c@example.com"})


@pytest.fixture
def holds(monkeypatch: pytest.MonkeyPatch):
    """``holds(global_roles, owns)``: what the grants table says of the caller; the policies are the
    seed files of exactly the roles the resolver asks for."""

    def install(global_roles: list[str], owns: list[str]) -> None:
        def resolve_profile(user_id: str, groups: list[str], namespace: str = "", email: str = "") -> ServeProfile:
            return ServeProfile(
                user_id=user_id,
                groups=groups,
                global_roles=list(global_roles),
                resource_roles=[{"role": "namespace-owner", "resourceUID": namespace_id} for namespace_id in owns],
            )

        def load_policies(roles: list[str], resource_roles: list[dict[str, str]]) -> tuple[str, set[str]]:
            role_ids = {"default", *roles, *(r["role"] for r in resource_roles)}
            return "\n".join((SEED / FILES[role]).read_text() for role in sorted(role_ids)), role_ids

        monkeypatch.setattr("coa_serve.role_resolver.resolve_profile", resolve_profile)
        monkeypatch.setattr(grant_resolver, "_load_policies", load_policies)
        monkeypatch.setattr(grant_resolver, "_ROLES_TABLE", "roles-table")

    return install


@pytest.mark.parametrize("tool", sorted(TOOL_CEDAR_ACTION))
async def test_no_tool_runs_for_a_creator_in_a_namespace_they_hold_no_role_on(holds, tool: str) -> None:
    holds(["namespace-creator"], [])
    with pytest.raises(GrantDeniedError) as refused:
        await resolve_grant(CALLER, SOMEBODY_ELSES, cedar_action=TOOL_CEDAR_ACTION[tool])
    assert refused.value.reason == "no_grant"


async def test_the_role_does_not_pass_the_check_that_stands_when_no_action_is_evaluated(holds) -> None:
    """``cedar_action=None`` skips Cedar; the emptiness check is then the only gate."""
    holds(["namespace-creator"], [])
    with pytest.raises(GrantDeniedError) as refused:
        await resolve_grant(CALLER, SOMEBODY_ELSES)
    assert refused.value.reason == "no_grant"


async def test_a_cross_namespace_platform_role_still_passes_that_check(holds) -> None:
    """The control: the two cross-namespace roles pass the check."""
    holds(["platform-viewer"], [])
    profile = await resolve_grant(CALLER, SOMEBODY_ELSES, cedar_action=TOOL_CEDAR_ACTION["query"])
    assert profile.namespace == SOMEBODY_ELSES


@pytest.mark.parametrize("tool", sorted(TOOL_CEDAR_ACTION))
async def test_owning_one_namespace_opens_no_other_to_a_creator(holds, tool: str) -> None:
    holds(["namespace-creator"], [OWN])
    with pytest.raises(GrantDeniedError):
        await resolve_grant(CALLER, SOMEBODY_ELSES, cedar_action=TOOL_CEDAR_ACTION[tool])


@pytest.mark.parametrize("tool", sorted(TOOL_CEDAR_ACTION))
async def test_every_tool_runs_for_a_creator_in_the_namespace_they_created(holds, tool: str) -> None:
    holds(["namespace-creator"], [OWN])
    profile = await resolve_grant(CALLER, OWN, cedar_action=TOOL_CEDAR_ACTION[tool])
    assert profile.to_profile_dict()["schemaVisibility"] == {"viewSource": True, "viewOntology": True}
