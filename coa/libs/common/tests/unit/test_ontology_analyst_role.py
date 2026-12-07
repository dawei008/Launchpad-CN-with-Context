# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The seeded ``ontology-analyst`` role against the real Cedar evaluator and the real schema:
it is ``data-analyst`` plus ``viewOntology`` and nothing else, on every resource type."""

from __future__ import annotations

import json
from pathlib import Path

import coa_authorization
import pytest
from coa_authorization.policy_evaluator import evaluate, load_seed_policy

pytestmark = pytest.mark.unit

NS = "1111aaaa-2222-4333-8444-555555555555"
OTHER_NS = "99999999-2222-4333-8444-555555555555"
DEFAULT = load_seed_policy("default")
ROLE_FILES = {"ontology-analyst": "namespace_ontology_analyst", "data-analyst": "namespace_data_analyst"}
WRITE_PREFIXES = ("manage", "delete", "set", "grant")


def _schema_actions() -> dict[str, list[str]]:
    schema = json.loads((Path(coa_authorization.__file__).parent / "cedar-schema.json").read_text())
    (namespace,) = schema.values()
    return {name: spec["appliesTo"]["resourceTypes"] for name, spec in namespace["actions"].items()}


def _passing(role: str, namespace: str = NS, *, held_on: str = NS) -> set[tuple[str, str]]:
    """Every (action, resource type) of the schema the role allows on a resource of ``namespace``."""
    policies = DEFAULT + "\n" + load_seed_policy(ROLE_FILES[role])
    return {
        (action, resource_type)
        for action, resource_types in _schema_actions().items()
        for resource_type in resource_types
        if evaluate(
            policies=policies,
            user_id="u-1",
            action=action,
            resource_type=resource_type,
            # A namespace is its own id; a child resource names its namespace.
            resource_id=namespace if resource_type == "Namespace" else "child-1",
            global_roles=[],
            resource_roles=[{"role": role, "resourceUID": held_on}],
            resource_attrs={"namespace": namespace},
        ).allowed
    }


class TestTheRoleIsTheAnalystPlusTheOntology:
    def test_the_schema_is_the_one_this_test_was_written_against(self) -> None:
        actions = _schema_actions()
        assert len(actions) >= 17
        assert {"viewOntology", "viewSource", "grantPermissions", "manageRoles"} <= set(actions)

    def test_it_allows_everything_the_analyst_is_allowed(self) -> None:
        analyst = _passing("data-analyst")
        assert analyst, "the comparison is empty: the analyst's policy allowed nothing"
        assert analyst <= _passing("ontology-analyst")

    def test_what_it_adds_is_view_ontology_and_only_that(self) -> None:
        added = _passing("ontology-analyst") - _passing("data-analyst")
        assert {action for action, _ in added} == {"viewOntology"}
        # On every resource type the action applies to: the namespace's schema, ontologies, proposals.
        assert {resource_type for _, resource_type in added} == set(_schema_actions()["viewOntology"])

    def test_it_is_read_only_and_cannot_change_who_may_do_what(self) -> None:
        actions = {action for action, _ in _passing("ontology-analyst")}
        assert not any(action.startswith(WRITE_PREFIXES) for action in actions)
        assert actions.isdisjoint({"grantPermissions", "manageRoles", "manageNamespace", "deleteNamespace"})

    def test_it_does_not_show_the_source_schema(self) -> None:
        assert "viewSource" not in {action for action, _ in _passing("ontology-analyst")}

    def test_on_another_namespace_it_gives_what_the_analyst_gets_there(self) -> None:
        """Nothing of the role itself: only what the default policy gives any role holder."""
        elsewhere = _passing("ontology-analyst", OTHER_NS)
        assert elsewhere == _passing("data-analyst", OTHER_NS)
        assert "viewOntology" not in {action for action, _ in elsewhere}

    def test_the_policy_names_no_other_role(self) -> None:
        text = load_seed_policy("namespace_ontology_analyst")
        assert text.count('"role": "ontology-analyst"') == text.count("permit (") == 8
        assert "forbid" not in text
