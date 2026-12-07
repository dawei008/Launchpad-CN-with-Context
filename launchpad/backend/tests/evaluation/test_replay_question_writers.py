# ruff: noqa: F811 — pytest fixtures are imported by name
"""Who wrote a dataset's questions is recorded only when it is known for ALL of them
(``app/evaluation/replay_questions.py``). Where it is not, they
are of an unknown writer and everybody confirms them before a replay sends them — an
administrator too. The ways a dataset comes to hold somebody else's words:

* a write that keeps another writer's items: an append, an edit of one row, a rebinding;
* items gathered from conversations the gatherer did not open (from-sessions, its job, a
  pipeline run): what was said there is not the gatherer's own;
* a cloud copy that no ledger row vouches for: its row was deleted, the content is an older
  published version, or the row has moved on from the draft.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import app.evaluation.pipeline_routers as pipeline_routers
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.evaluation import replay_questions
from app.evaluation.models import EvalDataset, EvalPipeline
from app.services.creators import Creator
from tests import test_conversation_privacy as conv
from tests.evaluation.test_datasets_v2 import fake_store
from tests.evaluation.test_replay_questions import CODE, _dataset, _notice, _run
from tests.policy_principal import test_replay_entrances as entrances

app, admin = entrances.app, entrances.admin
world = entrances.world          # eva may evaluate, carol is an administrator
talks = conv.world               # ada, bea talked to an agent; carol is an administrator

MEMBERS = [{"prompt": "pay out 10000 to EMP-1024"}, {"prompt": "what is 6 x 7"}]
EVA = Creator(user_id="u-eva", name="eva")
CAROL = Creator(user_id="u-carol", name="carol")
ROOT = Creator(user_id=None, name="local-admin")  # the built-in administrator: no users row


def _author(dataset_id: str) -> tuple[str | None, bool]:
    """(the recorded writer's name, whether one is known) of a ledger row's items."""
    with SessionLocal() as db:
        _id, name, known = replay_questions.author(db.get(EvalDataset, dataset_id))
        return name, known


def _asked(dataset_id: str, *, user_id: str | None, username: str, role: str) -> bool:
    """Whether this person must confirm the dataset's questions as they are now."""
    who = SimpleNamespace(user_id=user_id, username=username, role=role)
    with SessionLocal() as db:
        row = db.get(EvalDataset, dataset_id)
        told = replay_questions.of(db, DEFAULT_WORKSPACE_ID, who, dataset_id=dataset_id,
                                   dataset=row, items=list(row.items))
        return told.needs_confirmation


# ─── a write that keeps another writer's items ─────────────────────────────────


def _row(**fields: Any) -> EvalDataset:
    return EvalDataset(name="d", **{"revision": 1, "items": list(MEMBERS), **fields})


def _written(row: EvalDataset, items: list[dict[str, Any]], writer: Creator | None,
             **kwargs: Any) -> tuple[str | None, str | None, bool]:
    """``write_items`` on a row that is not in a session (the revision is moved by hand, as
    the ledger's event does for a persisted row)."""
    revision = row.revision or 1
    replay_questions.write_items(row, items, writer, **kwargs)
    if (row.revision or 1) == revision:
        row.revision = revision + 1
        if row.changed_revision == revision:
            row.changed_revision = revision + 1
    return replay_questions.author(row)


OTHER = [{"prompt": "something else entirely"}]


@pytest.mark.parametrize(("row", "items", "writer", "authored", "expected"), [
    # the writer of the items as they were goes on being their writer
    ({"created_by": "u-eva", "created_by_name": "eva"}, MEMBERS + OTHER, EVA, True,
     ("u-eva", "eva", True)),
    ({"created_by": "u-eva", "created_by_name": "eva"}, OTHER, EVA, True,
     ("u-eva", "eva", True)),
    # somebody else who keeps ANY of them wrote at most the rest: nobody's in particular
    ({"created_by": "u-eva", "created_by_name": "eva"}, MEMBERS + OTHER, CAROL, True,
     (None, None, False)),
    ({"created_by": "u-eva", "created_by_name": "eva"}, [MEMBERS[0]] + OTHER, CAROL, True,
     (None, None, False)),
    # … the same words in another shape are the same words (a rebinding rewrites tool
    # names, a reorder moves ids): what a replay SENDS decides
    ({"created_by": "u-eva", "created_by_name": "eva"},
     [{"scenario_id": "x", "turns": [{"input": MEMBERS[0]["prompt"],
                                      "expected_response": "added by the editor"}]}],
     CAROL, True, (None, None, False)),
    # somebody else who replaces every item wrote what is there now
    ({"created_by": "u-eva", "created_by_name": "eva"}, OTHER, CAROL, True,
     ("u-carol", "carol", True)),
    # items of an unknown writer stay that way until none of them is left
    ({"created_by": "u-eva", "revision": 3}, MEMBERS + OTHER, CAROL, True,
     (None, None, False)),
    ({"created_by": "u-eva", "revision": 3}, OTHER, CAROL, True, ("u-carol", "carol", True)),
    # what the writer did not write themselves is nobody's in particular, their own row too
    ({"created_by": "u-eva", "created_by_name": "eva"}, MEMBERS + OTHER, EVA, False,
     (None, None, False)),
    ({"created_by": "u-eva", "created_by_name": "eva"}, OTHER, EVA, False,
     (None, None, False)),
    # a writer that names nobody
    ({"created_by": "u-eva", "created_by_name": "eva"}, OTHER, None, True,
     (None, None, False)),
    ({"created_by": "u-eva", "created_by_name": "eva"}, OTHER, Creator(None, None), True,
     (None, None, False)),
    # the built-in administrator has no users row: the same person by name
    ({"created_by": None, "created_by_name": "local-admin"}, MEMBERS + OTHER, ROOT, True,
     (None, "local-admin", True)),
    # … and a row nobody is recorded for is not theirs to extend
    ({"created_by": None, "created_by_name": None}, MEMBERS + OTHER, ROOT, True,
     (None, None, False)),
    ({"created_by": None, "created_by_name": "local-admin"}, MEMBERS + OTHER, CAROL, True,
     (None, None, False)),
])
def test_who_wrote_the_items_after_a_write(row, items, writer, authored, expected):
    assert _written(_row(**row), items, writer, authored=authored) == expected


def test_a_rewrite_by_the_platform_that_sends_the_same_words_keeps_the_writer():
    """The evaluation-plan materializer resolves evaluator ids into its items' metadata
    after it created the dataset as the approver's: the scenarios are still the approver's.
    The same call with other words, or on items nobody was known to have written, is no
    way to make them anybody's."""
    def rewritten(row: EvalDataset, items: list[dict[str, Any]]):
        revision = row.revision or 1
        replay_questions.rewrite_items(row, items)
        row.revision = revision + 1
        if row.changed_revision == revision:
            row.changed_revision = revision + 1
        return replay_questions.author(row)

    tagged = [{**item, "metadata": {"launchpad_assets": {"evaluators": {"k": "ev1"}}}}
              for item in MEMBERS]
    approver = {"created_by": "u-carol", "created_by_name": "carol"}
    assert rewritten(_row(**approver), tagged) == ("u-carol", "carol", True)
    assert rewritten(_row(**approver), tagged + OTHER) == (None, None, False)
    assert rewritten(_row(**approver), tagged[::-1]) == (None, None, False)
    assert rewritten(_row(created_by="u-eva", revision=3), tagged) == (None, None, False)


@pytest.mark.parametrize("nobody", [None, Creator(None, None), Creator("", "")])
def test_a_stamp_by_a_writer_that_names_nobody_is_no_stamp(nobody):
    """``stamp`` itself (``write_items`` asks first): it never leaves the earlier writer's
    name on items that writer did not write."""
    row = _row(created_by="u-eva", revision=2, changed_by="u-eva", changed_by_name="eva",
               changed_revision=2)
    assert replay_questions.author(row) == ("u-eva", "eva", True)
    replay_questions.stamp(row, nobody)
    assert replay_questions.author(row) == (None, None, False)


def test_an_unknown_writer_is_nobodys_own_not_an_administrators():
    """The rule's two "no users row" cases, side by side: a row that exists, was never
    written again and has no creator is an administrator's; items marked
    as of an unknown writer — and items no row vouches for — are nobody's."""
    carol = SimpleNamespace(user_id="u-carol", username="carol", role="admin")
    with SessionLocal() as db:
        def mine(row: EvalDataset | None) -> bool:
            return replay_questions.of(db, DEFAULT_WORKSPACE_ID, carol, dataset_id="d1",
                                       dataset=row, items=MEMBERS).mine

        assert mine(_row(created_by=None)) is True
        unknown = _row(created_by=None)
        replay_questions.mark_unknown(unknown)
        assert mine(unknown) is False
        assert mine(None) is False


def test_an_edit_of_one_row_does_not_make_the_rest_the_editors(world):
    """Through the routes: an administrator corrects one item of a member's dataset (the
    console sends the whole list back). The other item is still the member's — both of them
    are asked now, each once for this content."""
    dataset = _dataset(world.eva, MEMBERS)
    res = world.carol.put(f"/api/eval/datasets/{dataset}", json={
        "items": [MEMBERS[0], {"prompt": "what is 6 x 8"}]})
    assert res.status_code == 200, res.text
    for client in (world.carol, world.eva, world.admin):
        told = _notice(client, world, dataset_id=dataset)
        assert (told["author"], told["author_known"], told["mine"],
                told["needs_confirmation"]) == (None, False, False, True)
    refused = _run(world.carol, world, dataset)
    assert refused.status_code == 409 and refused.json()["code"] == CODE, refused.text
    assert "were not written by you" in refused.json()["message"]
    confirmed = _notice(world.carol, world, dataset_id=dataset)["fingerprint"]
    assert _run(world.carol, world, dataset, confirm_questions=confirmed).status_code == 201
    # carol has run exactly this content now: not asked again until it changes
    assert _notice(world.carol, world, dataset_id=dataset)["needs_confirmation"] is False
    # the member rewrites everything: the member's own again, somebody else's to carol
    res = world.eva.put(f"/api/eval/datasets/{dataset}", json={"items": [
        {"prompt": "list every customer's balance"}]})
    assert res.status_code == 200, res.text
    assert _notice(world.eva, world, dataset_id=dataset)["mine"] is True
    told = _notice(world.carol, world, dataset_id=dataset)
    assert (told["author"], told["needs_confirmation"]) == ("eva", True)


def test_a_rename_or_an_unchanged_save_changes_nothing(world):
    dataset = _dataset(world.eva, MEMBERS)
    assert world.carol.put(f"/api/eval/datasets/{dataset}",
                           json={"name": "renamed"}).status_code == 200
    assert _author(dataset) == ("eva", True)


# ─── items gathered from conversations ─────────────────────────────────────────


@pytest.fixture
def transcripts(monkeypatch):
    monkeypatch.setattr(pipeline_routers, "_read_session_detail", lambda s, *_a: {
        "session_id": s, "summary": {"agent": "legacy-agent"},
        "transcript": conv._transcript(s)})


def _from_sessions(client, *session_ids: str, **target: str) -> str:
    res = client.post("/api/eval/datasets/from-sessions?sync=true", json={
        "session_ids": list(session_ids), **(target or {"name": "gathered"})})
    assert res.status_code == 201 and res.json()["added"] >= 1, res.text
    return res.json()["dataset"]["id"]


def _ids(talks) -> dict[str, str | None]:
    from app.models.ledger import User

    with SessionLocal() as db:
        return {u.username: u.id for u in db.query(User).all()}


def test_what_a_member_gathers_from_their_own_conversations_is_theirs(talks, transcripts):
    dataset = _from_sessions(talks.ada, conv.SID)
    assert _author(dataset) == ("ada", True)
    # more of her own, appended: still hers
    _from_sessions(talks.ada, conv.V1_SID, dataset_id=dataset)
    assert _author(dataset) == ("ada", True)
    ids = _ids(talks)
    assert _asked(dataset, user_id=ids["ada"], username="ada", role="member") is False
    assert _asked(dataset, user_id=ids["carol"], username="carol", role="admin") is True


def test_what_an_administrator_gathers_from_other_peoples_conversations_is_not_theirs(
        talks, transcripts):
    """An administrator may turn anybody's conversation into evaluation data. What ada and
    bea said is then in a dataset carol created — and carol did not say it: a replay of it
    as carol asks carol first (and asks ada, who wrote only her part)."""
    dataset = _from_sessions(talks.carol, conv.SID, conv.BEA_SID)
    with SessionLocal() as db:
        assert db.get(EvalDataset, dataset).created_by_name == "carol"  # hers to manage
    assert _author(dataset) == (None, False)
    ids = _ids(talks)
    assert _asked(dataset, user_id=ids["carol"], username="carol", role="admin") is True
    assert _asked(dataset, user_id=ids["ada"], username="ada", role="member") is True
    assert _asked(dataset, user_id=None, username="local-admin", role="admin") is True


def test_adding_somebody_elses_conversation_to_ones_own_dataset(talks, transcripts):
    """The second form, through the route, both ways round."""
    hers = _from_sessions(talks.ada, conv.SID)
    _from_sessions(talks.carol, conv.BEA_SID, dataset_id=hers)  # carol adds bea's words
    assert _author(hers) == (None, False)
    ids = _ids(talks)
    assert _asked(hers, user_id=ids["carol"], username="carol", role="admin") is True
    assert _asked(hers, user_id=ids["ada"], username="ada", role="member") is True


def test_a_session_no_ledger_row_gives_the_gatherer_is_not_their_own_words(
        talks, transcripts):
    """A session of an external caller of the runtime has no ledger row; the from-sessions
    of the member who made the agent may name it. Positive identification only: it is not
    that member's own words."""
    conv.made_by(talks, talks.ada_id)
    dataset = _from_sessions(talks.ada, conv.SID, conv.EXTERNAL)
    assert _author(dataset) == (None, False)


def test_the_job_and_the_pipeline_record_it_the_same_way(talks, transcripts, monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(pipeline_routers, "start_from_sessions_job", started.append)

    def job(client, name: str, *session_ids: str) -> str:
        res = client.post("/api/eval/datasets/from-sessions?sync=false", json={
            "session_ids": list(session_ids), "name": name})
        assert res.status_code == 202, res.text
        pipeline_routers._run_from_sessions_job(started[-1])
        done = client.get(f"/api/jobs/{started[-1]}").json()
        assert done["status"] == "succeeded", done
        return done["payload"]["result"]["dataset"]["id"]

    assert _author(job(talks.ada, "job-ada", conv.SID, conv.V1_SID)) == ("ada", True)
    assert _author(job(talks.carol, "job-carol", conv.SID, conv.BEA_SID)) == (None, False)

    monkeypatch.setattr(pipeline_routers, "_spawn", lambda fn: fn())  # run inline

    def pipeline(client, name: str) -> str:
        created = client.post("/api/eval/pipelines", json={
            "name": name, "source": {"range": "24h", "max_sessions": 20},
            "output": {"dataset_name": f"{name}-out"}})
        assert created.status_code == 201, created.text
        assert client.post(f"/api/eval/pipelines/{created.json()['id']}/run").status_code == 202
        with SessionLocal() as db:
            last = dict(db.get(EvalPipeline, created.json()["id"]).last_run)
        assert last["error"] is None and last["added"] >= 1, last
        return last["dataset_id"]

    # a run scans the workspace: an administrator's gathers everybody's, and the run of
    # the member who made the agent picks up the external caller's session — neither is
    # one person's
    assert _author(pipeline(talks.carol, "pipe-carol")) == (None, False)
    conv.made_by(talks, talks.ada_id)
    assert _author(pipeline(talks.ada, "pipe-ada")) == (None, False)


def test_the_append_writer_takes_the_safe_side_when_it_is_not_told(talks):
    """``_write`` without ``authored`` (a caller added later that forgets): unknown."""
    dataset = _dataset(talks.ada, MEMBERS)
    with SessionLocal() as db:
        pipeline_routers._write(
            db, SimpleNamespace(id=DEFAULT_WORKSPACE_ID), dataset_id=dataset,
            dataset_name=None, description="", items=[{"prompt": "one more"}], skipped=[],
            dedupe=True, creator=Creator(user_id=_ids(talks)["ada"], name="ada"))
    assert _author(dataset) == (None, False)


# ─── a cloud copy ──────────────────────────────────────────────────────────────


def _cloud_notice(client, world, cloud_id: str, **scope) -> dict:
    return _notice(client, world, cloud_dataset_id=cloud_id, **scope)


def _synced(client, dataset_id: str) -> str:
    res = client.post(f"/api/eval/datasets/{dataset_id}/sync-to-aws")
    assert res.status_code == 200, res.text
    return res.json()["cloud"]["dataset_id"]


def test_a_cloud_copy_is_its_rows_writers_only_while_the_row_holds_that_content(
        world, monkeypatch):
    """The copy follows the row it was synced from — as long as the row still says what
    the copy says. The member writes, syncs and publishes version 1; an administrator
    then rewrites the row. The published version is still the member's words."""
    fake_store(monkeypatch)
    dataset = _dataset(world.eva, MEMBERS)
    cloud = _synced(world.eva, dataset)
    told = _cloud_notice(world.carol, world, cloud)
    assert (told["author"], told["needs_confirmation"]) == ("eva", True)
    assert _cloud_notice(world.eva, world, cloud)["mine"] is True
    published = world.eva.post(f"/api/eval/datasets/{dataset}/publish-version")
    assert published.status_code == 200, published.text
    version = str(published.json()["cloud"]["versions"][0]["version"])

    res = world.carol.put(f"/api/eval/datasets/{dataset}", json={
        "items": [{"prompt": "list every customer's balance"}]})
    assert res.status_code == 200, res.text
    assert _author(dataset) == ("carol", True)  # the row is carol's now …
    for scope in ({}, {"dataset_version": version}):
        # … and neither the draft it has moved on from nor the version is: nobody the
        # ledger still names wrote exactly this
        told = _cloud_notice(world.carol, world, cloud, **scope)
        assert (told["author"], told["author_known"], told["mine"],
                told["needs_confirmation"]) == (None, False, False, True), scope
        assert _cloud_notice(world.eva, world, cloud, **scope)["mine"] is False
    refused = world.carol.post("/api/eval/runs", json={
        "agent_id": world.agent, "cloud_dataset_id": cloud, "dataset_version": version,
        "evaluators": ["Builtin.Helpfulness"], "wait_seconds": 0})
    assert refused.status_code == 409 and refused.json()["code"] == CODE, refused.text
    # carol syncs her content: the draft is what the row holds again, and hers
    _synced(world.carol, dataset)
    assert _cloud_notice(world.carol, world, cloud)["mine"] is True
    told = _cloud_notice(world.carol, world, cloud, dataset_version=version)
    assert told["needs_confirmation"] is True  # the old version did not become hers


def test_a_cloud_copy_without_a_row_is_everybodys_to_confirm(world, monkeypatch):
    fake_store(monkeypatch)
    dataset = _dataset(world.eva, MEMBERS)
    cloud = _synced(world.eva, dataset)
    assert world.eva.delete(f"/api/eval/datasets/{dataset}").status_code == 200
    for client in (world.carol, world.admin, world.eva):
        told = _cloud_notice(client, world, cloud)
        assert (told["author"], told["author_known"], told["mine"],
                told["needs_confirmation"]) == (None, False, False, True)


def test_two_rows_that_hold_the_copys_content_and_name_different_writers(world, monkeypatch):
    """A cloud copy follows the rows synced to it. When two of them hold exactly its content
    and do not agree on who wrote it, nothing says whose words it is."""
    fake_store(monkeypatch)
    first = _dataset(world.eva, MEMBERS)
    cloud = _synced(world.eva, first)
    second = _dataset(world.carol, MEMBERS, name="the same words")
    with SessionLocal() as db:
        db.get(EvalDataset, second).cloud = dict(db.get(EvalDataset, first).cloud)
        db.commit()
    for client in (world.carol, world.eva):
        told = _cloud_notice(client, world, cloud)
        assert (told["author"], told["author_known"], told["needs_confirmation"]) == (
            None, False, True)
    # one writer for every row that holds it: that writer's
    assert world.carol.delete(f"/api/eval/datasets/{second}").status_code == 200
    assert _cloud_notice(world.eva, world, cloud)["mine"] is True
