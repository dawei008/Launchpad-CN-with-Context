# ruff: noqa: F811  — pytest fixtures are imported by name from the world modules
"""Fault-injected walks over the RUNTIME CANARY graph (testing.md §6.9): the
cleanup's AWS seams — the endpoint delete, the live-version read, the candidate-zip delete and
the endpoints-gone wait — serve the recorded shapes mid-walk."""

from __future__ import annotations

import uuid

import pytest

from tests.graph import faults
from tests.graph._fault_axis import axis_params, run_axis_cell
from tests.graph.executor import GRAPHS
from tests.graph.fault_seams import CanaryFaults, make_client_dict
from tests.model.test_canary_state_machine import seams  # noqa: F401 — fixture by name
from tests.test_visibility import _dataset, ada, admin, app, bob  # noqa: F401 — fixtures by name


@pytest.fixture
def make_world(admin, ada, bob, seams):
    clients, ada_id = make_client_dict(admin, ada, bob)
    return lambda: CanaryFaults(clients, ada_id, seams,
                                _dataset(None, name=f"g-fcanary-ds-{uuid.uuid4().hex[:6]}"))


@pytest.mark.parametrize(("family", "seed"), faults.params())
def test_runtime_canary_fault_walk(make_world, family, seed):
    faults.run_fault_walk(make_world, CanaryFaults, GRAPHS["runtime_canary"], family, seed)


@pytest.mark.parametrize(("edge_id", "shape"), axis_params(CanaryFaults, "runtime_canary"))
def test_runtime_canary_refusal_seam_axis(make_world, edge_id, shape):
    run_axis_cell(make_world, "runtime_canary", edge_id, shape)


RAMP_TO_FINAL = ("traffic", "verdict", "advance", "traffic_s1", "verdict_s1", "advance_s1",
                 "traffic_s2", "verdict_s2")


@pytest.mark.parametrize(("path", "cleanup", "delete_reached"), [
    # a finished rollback moved DEFAULT to the restore version: the candidate zip is superseded
    (("seed_running", "setup", "rollback"), "cleanup_rolled_back", True),
    # a re-publish beside a begun rollback moved DEFAULT to the version it made
    (("seed_running", "setup", "rollback_build_fails", "cleanup_after_republish"),
     "cleanup_again", True),
    # `complete` keeps DEFAULT on the candidate: its zip is the live version's and is kept
    (("seed_running", "setup", *RAMP_TO_FINAL, "complete_final"), "cleanup_completed", False),
], ids=["rolled_back", "republished", "completed"])
def test_the_candidate_zip_delete_follows_the_version_production_runs(
        make_world, path, cleanup, delete_reached):
    """The minimal sequences of a soak's 20 fault walks: the cleanup deletes the
    candidate zip — and so meets a fault served at that delete — exactly when production no
    longer runs the candidate. Which version that is follows the walk's steps
    (``Seams.new_runtime``); the seeded fault walks are not in the gate, this is."""
    world = make_world()
    graph = GRAPHS["runtime_canary"]
    for edge_id in path:
        world.step(graph.edge(edge_id))
    shape = faults.with_at(faults.SHAPES["s3_access_denied"], "candidate_object")
    world.fault_step(graph.edge(cleanup), shape, expected_dst="cleaned")
    assert ("DeleteObject" in world.seam_calls) is delete_reached, world.seam_calls
