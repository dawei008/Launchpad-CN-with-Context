# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The seeded ``mcp-service-reader`` role, evaluated by the real Cedar evaluator through the real grant
resolver: it carries the six tools in the granted namespace and nothing else.

The service endpoint refuses a call that names no user, so nothing resolves this role for the
service principal (the last test). The role is still seeded."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import coa_authorization
import pytest
from coa_authorization.policy_evaluator import evaluate
from coa_mcp import server
from coa_mcp.auth import grant_resolver
from coa_mcp.auth.claims import CallerIdentity
from coa_mcp.auth.grant_resolver import TOOL_CEDAR_ACTION, GrantResolutionError, resolve_grant
from coa_mcp.service_mode import ServiceConfig, ServiceRefusal
from coa_serve.role_resolver import ResolvedProfile as ServeProfile

pytestmark = pytest.mark.unit

PRINCIPAL = "6f1c2a4e-0000-4000-8000-00000000abcd"
NS = "1111aaaa-2222-4333-8444-555555555555"
OTHER_NS = "99999999-2222-4333-8444-555555555555"
ROLE = "mcp-service-reader"
AUTHORIZATION = Path(coa_authorization.__file__).parent
SEED = AUTHORIZATION / "seed"
POLICIES = (SEED / "default.cedar").read_text() + "\n" + (SEED / "namespace_mcp_service_reader.cedar").read_text()
ALLOWED = {"viewNamespace", "viewOntology", "query", "searchDocuments", "traverseGraph"}
# From default.cedar, not from this role: ``viewOwnGrants`` for every authenticated principal,
# and ``list`` for a principal that holds any role at all (this one counts).
WITHOUT_ANY_ROLE = {"viewOwnGrants"}
FROM_DEFAULT = WITHOUT_ANY_ROLE | {"list"}
CALLER = CallerIdentity(user_id=PRINCIPAL, agent_id=None, namespaces=[], roles=[], raw_claims={})


def _schema_actions() -> dict[str, list[str]]:
    schema = json.loads((AUTHORIZATION / "cedar-schema.json").read_text())
    (namespace,) = schema.values()
    return {name: spec["appliesTo"]["resourceTypes"] for name, spec in namespace["actions"].items()}


@pytest.fixture
def granted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """The principal holds the role on ``NS``; policies come from the seed files."""
    roles = [{"role": ROLE, "resourceUID": NS}]

    def resolve_profile(user_id: str, groups: list[str], namespace: str = "", email: str = "") -> ServeProfile:
        assert (user_id, groups, email) == (PRINCIPAL, [], "")
        return ServeProfile(user_id=user_id, groups=groups, resource_roles=roles)

    loaded: list[set[str]] = []

    def load_policies(global_roles: list[str], resource_roles: list[dict[str, str]]) -> tuple[str, set[str]]:
        role_ids = {"default", *global_roles, *(r["role"] for r in resource_roles)}
        loaded.append(role_ids)
        assert role_ids == {"default", ROLE}
        return POLICIES, role_ids

    monkeypatch.setattr("coa_serve.role_resolver.resolve_profile", resolve_profile)
    monkeypatch.setattr(grant_resolver, "_load_policies", load_policies)
    monkeypatch.setattr(grant_resolver, "_ROLES_TABLE", "roles-table")
    return roles


class TestTheRoleCarriesTheSixTools:
    def test_the_role_covers_exactly_the_actions_the_tools_are_gated_on(self) -> None:
        assert set(TOOL_CEDAR_ACTION.values()) == ALLOWED

    @pytest.mark.parametrize("tool", sorted(TOOL_CEDAR_ACTION))
    async def test_each_tool_is_allowed_in_the_granted_namespace(self, granted: list, tool: str) -> None:
        profile = await resolve_grant(CALLER, NS, cedar_action=TOOL_CEDAR_ACTION[tool])
        assert profile.global_roles == []
        # SPARQL and graph output are shown; generated SQL, source tables and metric SQL are withheld.
        assert profile.to_profile_dict()["schemaVisibility"] == {"viewSource": False, "viewOntology": True}

    @pytest.mark.parametrize("tool", sorted(TOOL_CEDAR_ACTION))
    async def test_each_tool_is_denied_in_another_namespace(self, granted: list, tool: str) -> None:
        with pytest.raises(GrantResolutionError):
            await resolve_grant(CALLER, OTHER_NS, cedar_action=TOOL_CEDAR_ACTION[tool])

    @pytest.mark.parametrize("tool", sorted(TOOL_CEDAR_ACTION))
    async def test_the_role_does_not_answer_a_call_for_nobody_through_the_server(
        self, monkeypatch: pytest.MonkeyPatch, granted: list, tool: str
    ) -> None:
        """The role is still seeded and the resolver still honours a grant
        of it (the tests above); the service endpoint does not resolve it, because a call that names
        no user is refused before any grant is read."""
        config = ServiceConfig(
            principal=PRINCIPAL,
            table_name="t",
            runtime_arn_parameter="/p",
            runtime_name="r",
            ca_parameter="/ca",
            user_issuer="https://192.0.2.10/realms/x",
            user_userinfo_url="https://192.0.2.10/realms/x/userinfo",
            user_audience="coa-mcp-delegated",
            user_authorized_parties=("launchpad-web",),
        )
        looked_up: list[Any] = []

        async def recording(caller: CallerIdentity, namespace_id: str, *, cedar_action: str | None) -> Any:
            looked_up.append(caller.user_id)
            return await resolve_grant(caller, namespace_id, cedar_action=cedar_action)

        monkeypatch.setattr(server, "service_config", config)
        monkeypatch.setattr(server, "resolve_grant", recording)
        with pytest.raises(ServiceRefusal) as caught:
            await server._resolve_caller_and_profile(NS, None, cedar_action=TOOL_CEDAR_ACTION[tool])
        assert caught.value.reason == "user_token_missing"
        assert looked_up == []  # the grant was not even looked up


class TestTheRoleCarriesNothingElse:
    def _allowed(self, action: str, resource_type: str, resource_id: str, attrs: dict[str, Any]) -> bool:
        return evaluate(
            policies=POLICIES,
            user_id=PRINCIPAL,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            global_roles=[],
            resource_roles=[{"role": ROLE, "resourceUID": NS}],
            resource_attrs=attrs,
        ).allowed

    def test_on_the_granted_namespace_only_the_five_actions_pass(self) -> None:
        actions = _schema_actions()
        assert len(actions) >= 17
        passing = {action for action in actions if self._allowed(action, "Namespace", NS, {"namespace": NS})}
        assert passing == ALLOWED | FROM_DEFAULT

    def test_no_write_or_source_view_on_any_resource_type_of_the_namespace(self) -> None:
        passing = {
            (action, resource_type)
            for action, resource_types in _schema_actions().items()
            for resource_type in resource_types
            if self._allowed(action, resource_type, "child-1", {"namespace": NS})
        }
        assert {action for action, _ in passing} <= ALLOWED | FROM_DEFAULT
        assert not any(action.startswith(("manage", "delete", "set", "grant")) for action, _ in passing)
        assert not any(action in {"viewSource", "readMetric", "translateQuery"} for action, _ in passing)

    def test_nothing_but_what_default_gives_a_role_holder_passes_on_another_namespace(self) -> None:
        passing = {
            action
            for action in _schema_actions()
            if self._allowed(action, "Namespace", OTHER_NS, {"namespace": OTHER_NS})
        }
        assert passing == FROM_DEFAULT

    def test_without_the_grant_the_policy_text_allows_nothing_more_than_default(self) -> None:
        passing = {
            action
            for action in _schema_actions()
            if evaluate(
                policies=POLICIES,
                user_id=PRINCIPAL,
                action=action,
                resource_type="Namespace",
                resource_id=NS,
                global_roles=[],
                resource_roles=[],
                resource_attrs={"namespace": NS},
            ).allowed
        }
        assert passing == WITHOUT_ANY_ROLE

    def test_it_is_no_more_than_the_existing_read_only_role_and_differs_from_the_analyst_by_the_ontology_view(
        self,
    ) -> None:
        """What a human granted this role would get: less than ``platform-viewer`` has everywhere."""
        import re

        def actions(name: str) -> set[str]:
            code = "\n".join(
                line for line in (SEED / f"{name}.cedar").read_text().splitlines() if not line.lstrip().startswith("//")
            )
            return set(re.findall(r'Action::"([A-Za-z]+)"', code))

        reader = actions("namespace_mcp_service_reader")
        assert reader == ALLOWED
        assert reader < actions("global_viewer")
        assert reader < actions("namespace_data_steward")
        analyst = actions("namespace_data_analyst")
        assert reader - analyst == {"viewOntology"}
        assert analyst - reader == {"list", "readMetric", "translateQuery"}

    def test_the_role_text_has_only_permits_scoped_to_the_role(self) -> None:
        text = (SEED / "namespace_mcp_service_reader.cedar").read_text()
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))
        assert code.count("permit (") == len(ALLOWED)
        assert code.count(f'"role": "{ROLE}"') == len(ALLOWED)
        assert "forbid" not in code
        assert text.isascii()
