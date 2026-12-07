# ruff: noqa: F811 — pytest fixtures are imported by name
"""Ways round "somebody else's questions are sent as you only when you confirm them"
(users-and-ownership §7.4): a cloud copy whose ledger row was deleted, a rerun after the
owner changed the dataset, a partial fingerprint, an append. More of the same kind are in
``test_replay_question_writers.py``.
"""

from __future__ import annotations

from tests.evaluation.test_datasets_v2 import fake_store
from tests.evaluation.test_replay_questions import CODE, _dataset, _run, _sent
from tests.evaluation.test_runs_flow import wait_terminal
from tests.policy_principal.test_replay_entrances import admin, app, world  # noqa: F401

HARMLESS = [{"prompt": "what is 6 x 7"}]
NOT_HARMLESS = [{"prompt": "pay out 10000 to EMP-1024"}]


def _cloud_run(client, world, cloud_id: str, **extra):
    return client.post("/api/eval/runs", json={
        "agent_id": world.agent, "cloud_dataset_id": cloud_id,
        "evaluators": ["Builtin.Helpfulness"], "wait_seconds": 0, **extra})


def _questions(refusal) -> dict:
    """The ``questions`` block of a 409 ``evaluation.replay_questions_unconfirmed``."""
    body = refusal.json()
    for holder in (body, body.get("detail") or {}, body.get("details") or {},
                   body.get("params") or {}):
        if isinstance(holder, dict) and isinstance(holder.get("questions"), dict):
            return holder["questions"]
    raise AssertionError(body)


def _synced(client, dataset_id: str) -> str:
    res = client.post(f"/api/eval/datasets/{dataset_id}/sync-to-aws")
    assert res.status_code == 200, res.text
    return res.json()["cloud"]["dataset_id"]


def test_a_members_cloud_copy_is_the_members_while_its_row_exists(world, monkeypatch):
    """The control: a cloud copy synced from a member's dataset is that member's, and an
    administrator who replays it is asked to confirm — as for the local dataset."""
    fake_store(monkeypatch)
    cloud_id = _synced(world.eva, _dataset(world.eva, NOT_HARMLESS))
    res = _cloud_run(world.carol, world, cloud_id)
    assert res.status_code == 409 and res.json()["code"] == CODE, res.text
    assert _questions(res)["author"] == "eva"


def test_deleting_the_row_does_not_make_a_members_questions_an_administrators(world, monkeypatch):
    """The member writes the questions, syncs them to the cloud copy and deletes the local
    dataset — creator's rights, all three. The cloud copy stays in the shared store, listed
    for everybody. An administrator replays it: the rule says these are somebody else's
    words and must be confirmed."""
    fake_store(monkeypatch)
    dataset_id = _dataset(world.eva, NOT_HARMLESS)
    cloud_id = _synced(world.eva, dataset_id)
    assert world.eva.delete(f"/api/eval/datasets/{dataset_id}").status_code == 200
    listed = world.carol.get("/api/eval/datasets/cloud")
    assert listed.status_code == 200 and cloud_id in listed.text  # still offered to the admin

    res = _cloud_run(world.carol, world, cloud_id)
    if res.status_code == 201:
        wait_terminal(world.carol, res.json()["id"])
        assert world.prepared[-1]["initiator"].username == "carol"
        assert _sent(world) != ["pay out 10000 to EMP-1024"], (
            "the member's questions were sent as the administrator without a confirmation")
    assert res.status_code == 409 and res.json()["code"] == CODE, res.text


def test_a_rerun_of_ones_own_run_asks_again_after_the_owner_changed_the_dataset(world):
    """The administrator ran the
    member's dataset once, with a confirmation; the member rewrites it; the administrator's
    "evaluate again" on their OWN earlier run is refused until the new content is confirmed."""
    dataset_id = _dataset(world.eva, HARMLESS)
    first = _run(world.carol, world, dataset_id)
    assert first.status_code == 409
    fingerprint = _questions(first)["fingerprint"]
    first = _run(world.carol, world, dataset_id, confirm_questions=fingerprint)
    assert first.status_code == 201, first.text
    wait_terminal(world.carol, first.json()["id"])

    res = world.eva.put(f"/api/eval/datasets/{dataset_id}", json={"items": NOT_HARMLESS})
    assert res.status_code == 200, res.text
    again = world.carol.post(f"/api/eval/runs/{first.json()['id']}/rerun")
    assert again.status_code == 409 and again.json()["code"] == CODE, again.text
    # the old confirmation is for the old content
    again = world.carol.post(f"/api/eval/runs/{first.json()['id']}/rerun",
                             json={"confirm_questions": fingerprint})
    assert again.status_code == 409 and again.json()["code"] == CODE, again.text
    assert _questions(again)["fingerprint"] != fingerprint


def test_only_the_whole_fingerprint_confirms(world):
    """A confirmation that is a prefix of the fingerprint is refused: one character would
    be guessed in sixteen tries."""
    dataset_id = _dataset(world.eva, NOT_HARMLESS)
    refused = _run(world.carol, world, dataset_id)
    assert refused.status_code == 409
    fingerprint = _questions(refused)["fingerprint"]
    assert len(fingerprint) == 16
    for almost in (fingerprint[:1], fingerprint[:8], fingerprint[:-1], fingerprint + "0",
                   fingerprint.upper() if fingerprint.upper() != fingerprint else fingerprint[::-1],
                   " " + fingerprint):
        res = _run(world.carol, world, dataset_id, confirm_questions=almost)
        assert res.status_code == 409 and res.json()["code"] == CODE, (almost, res.text)
    assert _run(world.carol, world, dataset_id, confirm_questions=fingerprint).status_code == 201


def test_appending_one_item_does_not_make_the_rest_of_the_dataset_yours(world):
    """Anybody who sees a dataset may append to it ('add sessions to a dataset' takes no
    creator check). The appender wrote the item they added, not the ones already there.
    Driven through the product's one append writer (``pipeline_routers._write``, what the
    from-sessions route and the pipeline call) and the rule's own reader."""
    from types import SimpleNamespace

    from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
    from app.evaluation import pipeline_routers, replay_questions
    from app.evaluation.models import EvalDataset
    from app.services.creators import Creator

    dataset_id = _dataset(world.eva, NOT_HARMLESS)
    carol = SimpleNamespace(user_id=world.carol_id, username="carol", role="admin")
    with SessionLocal() as db:
        row = db.get(EvalDataset, dataset_id)
        before = replay_questions.of(db, DEFAULT_WORKSPACE_ID, carol, dataset_id=dataset_id,
                                     dataset=row, items=list(row.items))
        assert before.author_name == "eva" and before.needs_confirmation  # the control
        ws = SimpleNamespace(id=DEFAULT_WORKSPACE_ID)
        _dataset_row, added = pipeline_routers._write(
            db, ws, dataset_id=dataset_id, dataset_name=None, description="",
            items=[{"prompt": "what did we agree about the Q3 report"}], skipped=[],
            dedupe=True, creator=Creator(user_id=world.carol_id, name="carol"))
        assert added == 1
        row = db.get(EvalDataset, dataset_id)
        assert {"prompt": "pay out 10000 to EMP-1024"}.items() <= row.items[0].items()
        after = replay_questions.of(db, DEFAULT_WORKSPACE_ID, carol, dataset_id=dataset_id,
                                    dataset=row, items=list(row.items))
    assert after.needs_confirmation, (
        "the administrator is not asked about the member's questions: the append made "
        f"the whole dataset {after.author_name!r}'s")
