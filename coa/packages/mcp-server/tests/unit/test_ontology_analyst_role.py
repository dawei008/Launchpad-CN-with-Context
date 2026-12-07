# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A person holding the seeded ``ontology-analyst`` role, through the real grant resolver and the
real Cedar evaluator: all six tools run for them and the ontology is shown, where ``data-analyst``
is refused ``describe_schema`` and gets the other two tools' schema fields emptied."""

from __future__ import annotations

from pathlib import Path

import coa_authorization
import pytest
from coa_mcp import server
from coa_mcp.auth import grant_resolver
from coa_mcp.auth.claims import CallerIdentity
from coa_mcp.auth.grant_resolver import TOOL_CEDAR_ACTION, GrantDeniedError, resolve_grant
from coa_serve.role_resolver import ResolvedProfile as ServeProfile

pytestmark = pytest.mark.unit

USER = "6f1c2a4e-0000-4000-8000-00000000beef"
GROUP = "launchpad-users"
NS = "1111aaaa-2222-4333-8444-555555555555"
OTHER_NS = "99999999-2222-4333-8444-555555555555"
SEED = Path(coa_authorization.__file__).parent / "seed"
FILES = {"ontology-analyst": "namespace_ontology_analyst.cedar", "data-analyst": "namespace_data_analyst.cedar"}
CALLER = CallerIdentity(
    user_id=USER, agent_id=None, namespaces=[], roles=[], raw_claims={"email": "a@example.com", "groups": [GROUP]}
)
SPARQL = "SELECT ?c WHERE { ?c a <http://example.com/x#Customer> }"


@pytest.fixture
def holds(monkeypatch: pytest.MonkeyPatch):
    """``holds(role)``: the user's group holds ``role`` on ``NS``; the policies are the seed files of
    exactly the roles the resolver asks for."""

    def install(role: str) -> None:
        def resolve_profile(user_id: str, groups: list[str], namespace: str = "", email: str = "") -> ServeProfile:
            return ServeProfile(user_id=user_id, groups=groups, resource_roles=[{"role": role, "resourceUID": NS}])

        def load_policies(global_roles: list[str], resource_roles: list[dict[str, str]]) -> tuple[str, set[str]]:
            role_ids = {"default", *global_roles, *(r["role"] for r in resource_roles)}
            assert role_ids == {"default", role}
            text = "\n".join((SEED / name).read_text() for name in ("default.cedar", FILES[role]))
            return text, role_ids

        monkeypatch.setattr("coa_serve.role_resolver.resolve_profile", resolve_profile)
        monkeypatch.setattr(grant_resolver, "_load_policies", load_policies)
        monkeypatch.setattr(grant_resolver, "_ROLES_TABLE", "roles-table")

    return install


class TestAllSixToolsRunForAnOntologyAnalyst:
    def test_the_tool_map_is_the_one_this_test_was_written_against(self) -> None:
        assert TOOL_CEDAR_ACTION == {
            "list_metrics": "viewNamespace",
            "describe_schema": "viewOntology",
            "query": "query",
            "translate_sparql": "query",
            "rag_retrieval": "searchDocuments",
            "graph_traversal": "traverseGraph",
        }

    @pytest.mark.parametrize("tool", sorted(TOOL_CEDAR_ACTION))
    async def test_each_tool_is_allowed_in_the_granted_namespace(self, holds, tool: str) -> None:
        holds("ontology-analyst")
        profile = await resolve_grant(CALLER, NS, cedar_action=TOOL_CEDAR_ACTION[tool])
        # The ontology is in view; generated SQL, source tables and metric SQL are not.
        assert profile.to_profile_dict()["schemaVisibility"] == {"viewSource": False, "viewOntology": True}

    @pytest.mark.parametrize("tool", sorted(TOOL_CEDAR_ACTION))
    async def test_each_tool_is_denied_in_another_namespace(self, holds, tool: str) -> None:
        holds("ontology-analyst")
        with pytest.raises(GrantDeniedError):
            await resolve_grant(CALLER, OTHER_NS, cedar_action=TOOL_CEDAR_ACTION[tool])

    async def test_describe_schema_is_the_tool_the_plain_analyst_is_refused(self, holds) -> None:
        """The control: the same call with ``data-analyst`` is refused, so the pass above is the role's doing."""
        holds("data-analyst")
        with pytest.raises(GrantDeniedError) as caught:
            await resolve_grant(CALLER, NS, cedar_action=TOOL_CEDAR_ACTION["describe_schema"])
        assert caught.value.reason == "action_denied"


class TestTheOntologyIsShownNotEmptied:
    @pytest.mark.parametrize(
        ("role", "shown"),
        [("ontology-analyst", True), ("data-analyst", False)],
    )
    async def test_translate_sparql_and_graph_traversal_keep_their_schema_fields(
        self, holds, role: str, shown: bool
    ) -> None:
        holds(role)
        for_sparql = (
            await resolve_grant(CALLER, NS, cedar_action=TOOL_CEDAR_ACTION["translate_sparql"])
        ).to_profile_dict()
        for_graph = (
            await resolve_grant(CALLER, NS, cedar_action=TOOL_CEDAR_ACTION["graph_traversal"])
        ).to_profile_dict()

        translated = server._suppress_schema_unless_viewer(
            {"sparqlQuery": SPARQL, "confidence": {"score": 1.0}},
            for_sparql,
            NS,
            server._TRANSLATE_SPARQL_SCHEMA_KEYS,
            "translate_sparql",
        )
        traversed = server._suppress_schema_unless_viewer(
            {"entities": [{"uri": "x#Customer"}], "relationships": [{"predicate": "x#placed"}]},
            for_graph,
            NS,
            server._GRAPH_TRAVERSAL_SCHEMA_KEYS,
            "graph_traversal",
        )
        assert translated["sparqlQuery"] == (SPARQL if shown else "")
        assert bool(traversed["entities"]) is shown
        assert bool(traversed["relationships"]) is shown
        assert translated["confidence"] == {"score": 1.0}
