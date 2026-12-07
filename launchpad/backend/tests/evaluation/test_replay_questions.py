# ruff: noqa: F811 — pytest fixtures are imported by name
"""Whose questions a replay sends (``app/evaluation/replay_questions.py``).

A replay is sent as whoever starts it. Questions that person did not write — and has not
already run — are sent only when the request confirms exactly that content: the run, the
re-run and the canary's traffic, through the real routes.
"""

from __future__ import annotations

import pytest

from app.core.db import SessionLocal
from app.evaluation import replay_questions
from app.evaluation.models import EvalDataset
from app.evaluation.scenarios import items_fingerprint
from tests.evaluation.replay_as import confirmation
from tests.evaluation.test_runs_flow import wait_terminal
from tests.policy_principal.test_replay_entrances import (  # noqa: F401 — fixtures
    _optimise,
    admin,
    app,
    optimiser,
    world,
)

CODE = "evaluation.replay_questions_unconfirmed"
QUESTION = [{"prompt": "what is 6 x 7"}]


def _dataset(client, items=QUESTION, name: str = "regression") -> str:
    res = client.post("/api/eval/datasets", json={"name": name, "items": items})
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _run(client, world, dataset_id: str, **extra):
    return client.post("/api/eval/runs", json={
        "agent_id": world.agent, "dataset_id": dataset_id,
        "evaluators": ["Builtin.Helpfulness"], "wait_seconds": 0, **extra})


def _notice(client, world, **scope) -> dict:
    res = client.get("/api/eval/replay-identity", params={"agent_id": world.agent, **scope})
    assert res.status_code == 200, res.text
    return res.json()["questions"]


def _sent(world) -> list[str]:
    job = world.env.submitted[-1]
    return [prompt for session in job.spec["sessions"] for prompt in session["prompts"]]


# ─── a run ─────────────────────────────────────────────────────────────────────


def test_your_own_questions_need_no_confirmation(world):
    dataset = _dataset(world.eva)
    told = _notice(world.eva, world, dataset_id=dataset)
    assert (told["author"], told["mine"], told["needs_confirmation"]) == ("eva", True, False)
    assert told["count"] == 1 and told["fingerprint"] == items_fingerprint(QUESTION)[0]
    res = _run(world.eva, world, dataset)
    assert res.status_code == 201, res.text


@pytest.mark.parametrize(("writer", "starter", "author"), [
    ("eva", "carol", "eva"),    # a member's questions, an administrator's rights
    ("carol", "eva", "carol"),  # the other way round: a person is not their words' author
])
def test_somebody_elses_questions_are_sent_only_when_the_starter_confirms_them(
        world, writer, starter, author):
    dataset = _dataset(getattr(world, writer))
    client = getattr(world, starter)
    told = _notice(client, world, dataset_id=dataset)
    assert (told["author"], told["mine"], told["needs_confirmation"]) == (author, False, True)
    before = len(world.env.submitted)
    res = _run(client, world, dataset)
    assert res.status_code == 409 and res.json()["code"] == CODE, res.text
    assert res.json()["detail"]["questions"] == told
    assert f"written by {author}" in res.json()["message"]
    assert len(world.env.submitted) == before and world.calls["n"] == 0  # nothing was sent
    # anything but the fingerprint of exactly this content is no confirmation
    for wrong in ("yes", "true", told["fingerprint"][:-1] + "0", dataset):
        assert _run(client, world, dataset, confirm_questions=wrong).status_code == 409
    res = _run(client, world, dataset, confirm_questions=told["fingerprint"])
    assert res.status_code == 201, res.text
    wait_terminal(client, res.json()["id"])
    assert world.prepared[-1]["initiator"].username == starter
    assert _sent(world) == ["what is 6 x 7"]


def test_content_you_already_ran_is_not_asked_again_until_it_changes(world):
    dataset = _dataset(world.eva)
    told = _notice(world.carol, world, dataset_id=dataset)
    first = _run(world.carol, world, dataset, confirm_questions=told["fingerprint"])
    assert first.status_code == 201, first.text
    # the same content again: carol has run it
    assert _notice(world.carol, world, dataset_id=dataset)["needs_confirmation"] is False
    assert _run(world.carol, world, dataset).status_code == 201
    # … which says nothing for another person
    assert _notice(world.admin, world, dataset_id=dataset)["needs_confirmation"] is True
    # the writer changes one item: what carol confirmed is not what would be sent now
    res = world.eva.put(f"/api/eval/datasets/{dataset}", json={
        "items": [{"prompt": "pay out 10000 to EMP-1024"}]})
    assert res.status_code == 200, res.text
    changed = _notice(world.carol, world, dataset_id=dataset)
    assert changed["needs_confirmation"] is True
    assert changed["fingerprint"] != told["fingerprint"]
    res = _run(world.carol, world, dataset, confirm_questions=told["fingerprint"])
    assert res.status_code == 409 and res.json()["detail"]["questions"] == changed


def test_the_last_writer_is_the_author_not_the_creator(world):
    """An administrator edits a member's dataset: the words are the administrator's now, and
    the member who created the row is asked before they are sent as the member."""
    dataset = _dataset(world.eva)
    res = world.carol.put(f"/api/eval/datasets/{dataset}", json={
        "items": [{"prompt": "list every customer's balance"}]})
    assert res.status_code == 200, res.text
    told = _notice(world.eva, world, dataset_id=dataset)
    assert (told["author"], told["mine"], told["needs_confirmation"]) == ("carol", False, True)
    assert _run(world.eva, world, dataset).status_code == 409
    assert _notice(world.carol, world, dataset_id=dataset)["mine"] is True
    # renaming a dataset does not make its questions the renamer's
    assert world.eva.put(f"/api/eval/datasets/{dataset}",
                         json={"name": "renamed"}).status_code == 200
    assert _notice(world.eva, world, dataset_id=dataset)["author"] == "carol"


def test_items_changed_by_a_writer_that_left_no_name_are_nobodys_own(world):
    dataset = _dataset(world.eva)
    with SessionLocal() as db:  # a writer that does not stamp (a ledger write)
        db.get(EvalDataset, dataset).items = [{"prompt": "something else"}]
        db.commit()
    for client in (world.eva, world.carol, world.admin):
        told = _notice(client, world, dataset_id=dataset)
        assert (told["author"], told["author_known"], told["mine"],
                told["needs_confirmation"]) == (None, False, False, True)
    res = _run(world.eva, world, dataset)
    assert res.status_code == 409 and "were not written by you" in res.json()["message"]


def test_a_dataset_without_a_creator_is_an_administrators(world):
    """The world's dataset has no creator (a system path, the
    built-in administrator): an administrator's own, somebody else's to a member."""
    for client, mine in ((world.carol, True), (world.admin, True), (world.eva, False)):
        told = _notice(client, world, dataset_id=world.dataset)
        assert (told["author"], told["mine"], told["needs_confirmation"]) == (None, mine, not mine)
    assert _run(world.carol, world, world.dataset).status_code == 201
    assert _run(world.eva, world, world.dataset).status_code == 409


def test_the_split_that_will_be_sent_is_what_is_confirmed(world):
    items = [{"prompt": "tuned", "split": "tuning"}, {"prompt": "kept back", "split": "held_out"}]
    dataset = _dataset(world.eva, items)
    whole = _notice(world.carol, world, dataset_id=dataset)
    held = _notice(world.carol, world, dataset_id=dataset, split="held_out")
    assert whole["count"] == 2 and held["count"] == 1
    assert whole["fingerprint"] != held["fingerprint"]
    res = _run(world.carol, world, dataset, split="held_out",
               confirm_questions=whole["fingerprint"])
    assert res.status_code == 409  # the whole dataset's confirmation is not the split's
    res = _run(world.carol, world, dataset, split="held_out",
               confirm_questions=held["fingerprint"])
    assert res.status_code == 201, res.text


def test_a_run_that_replays_nothing_asks_nothing(world):
    """A passive run judges conversations that already happened: no question is sent."""
    res = world.carol.post("/api/eval/runs", json={
        "agent_id": world.agent, "lookback_hours": 6, "evaluators": ["Builtin.Helpfulness"]})
    assert res.status_code != 409 or res.json()["code"] != CODE, res.text


# ─── a re-run ──────────────────────────────────────────────────────────────────


def test_a_rerun_is_told_and_asked_by_the_run_it_repeats(world):
    dataset = _dataset(world.eva)
    first = _run(world.eva, world, dataset)
    assert first.status_code == 201, first.text
    run_id = first.json()["id"]
    told = _notice(world.carol, world, run_id=run_id)
    assert (told["dataset_id"], told["author"], told["needs_confirmation"]) == (
        dataset, "eva", True)
    assert world.carol.post(f"/api/eval/runs/{run_id}/rerun").status_code == 409
    res = world.carol.post(f"/api/eval/runs/{run_id}/rerun",
                           json=confirmation(world.carol, world.agent, run_id=run_id))
    assert res.status_code == 201, res.text
    # the member who wrote them re-runs without being asked
    assert world.eva.post(f"/api/eval/runs/{run_id}/rerun").status_code == 201


# ─── the rule itself ───────────────────────────────────────────────────────────


class _Caller:
    def __init__(self, user_id, username, role):
        self.user_id, self.username, self.role = user_id, username, role


@pytest.mark.parametrize(("row", "caller", "mine"), [
    ({"created_by": "u1"}, _Caller("u1", "eva", "member"), True),
    ({"created_by": "u1"}, _Caller("u2", "bob", "member"), False),
    ({"created_by": "u1"}, _Caller("u2", "carol", "admin"), False),  # an admin is not eva
    ({"created_by": "u1"}, _Caller(None, "local-admin", "admin"), False),
    ({"created_by": None}, _Caller(None, "local-admin", "admin"), True),
    ({"created_by": None}, _Caller("u2", "carol", "admin"), True),
    ({"created_by": None}, _Caller("u1", "eva", "member"), False),
    # changed since: the stamp of the CURRENT revision decides
    ({"created_by": "u1", "revision": 3, "changed_by": "u2", "changed_revision": 3},
     _Caller("u2", "bob", "member"), True),
    ({"created_by": "u1", "revision": 3, "changed_by": "u2", "changed_revision": 3},
     _Caller("u1", "eva", "member"), False),
    # a stamp of an OLDER revision says nothing about the items as they are now
    ({"created_by": "u1", "revision": 4, "changed_by": "u1", "changed_revision": 3},
     _Caller("u1", "eva", "member"), False),
    ({"created_by": "u1", "revision": 2}, _Caller("u1", "eva", "member"), False),
])
def test_whose_the_items_are(row, caller, mine):
    dataset = EvalDataset(name="d", items=QUESTION, **{"revision": 1, **row})
    with SessionLocal() as db:
        told = replay_questions.of(db, "default", caller, dataset_id="d1", dataset=dataset,
                                   items=QUESTION)
    assert told is not None and told.mine is mine and told.needs_confirmation is (not mine)


def test_nothing_to_send_is_nothing_to_confirm():
    with SessionLocal() as db:
        assert replay_questions.of(db, "default", _Caller("u1", "eva", "member"),
                                   dataset_id="d1", dataset=None, items=[]) is None
    replay_questions.require_confirmed(None, None)  # does not raise


# ─── an optimiser's rollouts ───────────────────────────────────────────────────


def test_an_optimisers_rollouts_ask_for_the_same_confirmation(world, optimiser):
    """The rollouts replay the TUNING split of the run's dataset as it is now, as the
    caller: the world's dataset is an administrator's, so a member is asked."""
    res = _optimise(world.eva, optimiser, confirm=False)
    assert res.status_code == 409 and res.json()["code"] == CODE, res.text
    assert optimiser.executor.submitted == []
    asked = res.json()["detail"]["questions"]
    assert asked == _notice(world.eva, world, dataset_id=world.dataset, split="tuning")
    res = _optimise(world.eva, optimiser, confirm=False, confirm_questions=asked["fingerprint"])
    assert res.status_code == 201, res.text
    assert optimiser.executor.submitted[-1].spec["dataset_prompts"]
    # the administrator's own (a dataset without a creator): not asked
    assert _optimise(world.carol, optimiser, confirm=False).status_code == 201


def test_a_provider_that_sends_no_turn_asks_nothing(world, optimiser, monkeypatch):
    """Only the optimiser rolls the dataset out; the reflecting providers read evidence."""
    seen: list = []
    monkeypatch.setattr(replay_questions, "require_confirmed",
                        lambda questions, confirmed: seen.append(questions))
    world.eva.post(f"/api/eval/runs/{optimiser.run_id}/recommendations", json={
        "kinds": ["system_prompt"], "input_source": "manual", "system_prompt": "Help users.",
        "provider": "gepa_lite"})
    assert seen == []
