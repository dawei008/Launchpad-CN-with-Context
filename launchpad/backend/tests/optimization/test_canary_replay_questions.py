# ruff: noqa: F811 — pytest fixtures are imported by name
"""A canary's traffic sends a dataset's questions as whoever presses "send traffic":
somebody else's questions need that person's confirmation of exactly this content,
through the real action route."""

from __future__ import annotations

from tests.evaluation.replay_as import confirmation
from tests.model.test_canary_state_machine import (  # noqa: F401 — fixtures
    _active_agent,
    _agent,
    _new_canary,
    seams,
    world,
)
from tests.test_visibility import _dataset, ada, admin, app, bob  # noqa: F401 — fixtures

CODE = "evaluation.replay_questions_unconfirmed"


def test_traffic_with_somebody_elses_dataset_needs_the_senders_confirmation(world):
    clients, ada_id, _seams, admins_dataset = world
    agent = _agent(_active_agent("traffic-questions", created_by=ada_id))
    canary_id = _new_canary(agent, ada_id)
    url = f"/api/runtime-canaries/{canary_id}/action"
    assert clients["ada"].post(url, json={"action": "setup"}).status_code == 202
    # ada created the canary; the dataset has no creator (an administrator's)
    res = clients["ada"].post(url, json={"action": "traffic", "dataset_id": admins_dataset})
    assert res.status_code == 409 and res.json()["code"] == CODE, res.text
    asked = res.json()["detail"]["questions"]
    assert (asked["mine"], asked["needs_confirmation"]) == (False, True)
    wrong = clients["ada"].post(url, json={
        "action": "traffic", "dataset_id": admins_dataset, "confirm_questions": "f" * 16})
    assert wrong.status_code == 409
    res = clients["ada"].post(url, json={
        "action": "traffic", "dataset_id": admins_dataset,
        "confirm_questions": asked["fingerprint"]})
    assert res.status_code == 202, res.text


def test_traffic_with_the_senders_own_dataset_asks_nothing(world):
    clients, ada_id, _seams, _admins_dataset = world
    agent = _agent(_active_agent("traffic-own", created_by=ada_id))
    canary_id = _new_canary(agent, ada_id)
    url = f"/api/runtime-canaries/{canary_id}/action"
    assert clients["ada"].post(url, json={"action": "setup"}).status_code == 202
    own = _dataset(ada_id, name="adas-own")
    assert confirmation(clients["ada"], agent.id, dataset_id=own) == {}
    res = clients["ada"].post(url, json={"action": "traffic", "dataset_id": own})
    assert res.status_code == 202, res.text
    # an administrator who sends ada's questions for her is asked
    canary_2 = _new_canary(_agent(_active_agent("traffic-admin", created_by=ada_id)), ada_id)
    url_2 = f"/api/runtime-canaries/{canary_2}/action"
    assert clients["admin"].post(url_2, json={"action": "setup"}).status_code == 202
    res = clients["admin"].post(url_2, json={"action": "traffic", "dataset_id": own})
    assert res.status_code == 409 and res.json()["code"] == CODE, res.text
