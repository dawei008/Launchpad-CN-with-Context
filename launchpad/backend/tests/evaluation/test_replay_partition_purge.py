"""The purge of a job's replay memory deletes each replay partition by its own name
(``replay_memory.purge_scope``), never by prefix.

A prefix (``<agent>__replay-<16 hex>-``) is not enough: a user name may begin with
``replay-<16 hex>-`` (``services/users._USERNAME_RE`` allows 3–32 characters of
``[A-Za-z0-9._-]``), so a person's partition can lie UNDER a job's prefix. ``purge_scope``
says of itself "this is never a way to delete a person's partition".
"""

from __future__ import annotations

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID
from app.services import aws_clients, memory_backend, replay_memory, users
from app.services.strands_eval import jobs_batch, replay_partition, runtime_invoke
from tests.conftest import ws_ctx
from tests.evaluation.replay_world import INDEX, SUBSTRATE, ReplayWorld, arn
from tests.evaluation.test_replay_partition import _env, _sink

AGENT = "a" * 32
JOB = "run-one"
SID = [f"{n:064x}" for n in range(1, 4)]
WS = ws_ctx(dict(SUBSTRATE), id=DEFAULT_WORKSPACE_ID)


@pytest.fixture
def world(tmp_path, monkeypatch):
    world = ReplayWorld(tmp_path, monkeypatch)

    def client(service, ctx, cache_token=None, **cfg):
        assert service == "s3"
        return world.s3

    monkeypatch.setattr(aws_clients, "client", client)
    monkeypatch.setattr(aws_clients, "opensearch_http", lambda *_a, **_k: world.os)
    monkeypatch.setattr(replay_memory, "_later", lambda delay, fn: None)
    return world


def _names_under_the_jobs_prefix() -> list[str]:
    tag = replay_partition.run_tag(JOB)
    return [f"replay-{tag}-ab",   # 26 characters
            f"replay-{tag}-"]     # 24 characters: the partition IS the job's prefix


@pytest.mark.parametrize("name", _names_under_the_jobs_prefix())
def test_such_a_name_is_a_user_name_and_its_partition_is_not_read_as_a_replays(name):
    """The premise: the account can exist, and the shape check (rightly) does
    not take its partition for a replay's — so nothing refuses it anywhere."""
    assert users._USERNAME_RE.fullmatch(name)
    person = memory_backend.scoped_actor(AGENT, name)
    assert not replay_partition.is_replay_actor(person)
    assert person.startswith(replay_partition.replay_scope(AGENT, JOB))


@pytest.mark.parametrize("name", _names_under_the_jobs_prefix())
def test_a_jobs_purge_leaves_a_persons_memory_alone_whatever_the_person_is_called(world, name):
    person = memory_backend.scoped_actor(AGENT, name)
    # the person talks to the agent: a turn event, a snapshot, an extracted fact
    runtime_invoke.invoke_text(world, arn(AGENT), "my badge number is 7731",
                               session_id=SID[0], actor_id=person)
    # a job replays against the same agent
    spec = {"target": {"runtime_arn": arn(AGENT), "agent_id": AGENT}, "replay": True}
    session = {"session_id": SID[1], "scenario_id": "s", "prompts": ["a scenario"]}
    assert jobs_batch._replay_session(_env(world), spec, session, _sink(JOB))["status"] == "ok"
    assert world.extract() == 2
    def own_records() -> list[str]:
        return sorted(doc["text"] for doc in world.os.indices[INDEX].values()
                      if doc.get("actor_id") == person)

    objects, records = world.objects(person + "/"), own_records()
    assert objects and records

    replay_memory.purge_jobs(WS, AGENT, [JOB])

    # the replay's own partition is gone ...
    replayed = replay_partition.replay_actor(AGENT, JOB, SID[1])
    assert world.objects(replayed + "/") == []
    # ... and the person's is what it was
    assert world.objects(person + "/") == objects
    assert own_records() == records


def test_every_job_of_a_run_is_purged_not_only_the_first(world):
    """A run split into shards has one job — one prefix — per shard
    (``jobs.shard_job_id``); ``purge_jobs`` is handed all of them. A purge that used the
    first job's prefix for every job fails here."""
    shards = ["run-x-s0", "run-x-s1", "run-x-s2"]
    spec = {"target": {"runtime_arn": arn(AGENT), "agent_id": AGENT}, "replay": True}
    for shard, session_id in zip(shards, SID, strict=True):
        session = {"session_id": session_id, "scenario_id": "s", "prompts": [f"in {shard}"]}
        assert jobs_batch._replay_session(_env(world), spec, session,
                                          _sink(shard))["status"] == "ok"
    assert world.extract() == 3
    kept = "run-y"
    session = {"session_id": f"{9:064x}", "scenario_id": "s", "prompts": ["another run"]}
    jobs_batch._replay_session(_env(world), spec, session, _sink(kept))

    done = replay_memory.purge_jobs(WS, AGENT, shards)

    assert done is not None and done["records"] == 3 and done["extraction_jobs"] == 3
    for shard in shards:
        scope = replay_partition.replay_scope(AGENT, shard)
        assert (world.objects(scope), world.records(scope), world.job_rows(scope)) == ([], [], 0)
    assert world.objects(replay_partition.replay_scope(AGENT, kept))  # another run's stays


# ─── the purge by exact partition name ────────
def test_a_job_with_more_partitions_than_one_query_names_is_purged_whole(world, monkeypatch):
    """The index half of the purge names at most ``ACTOR_PAGE`` partitions per query and
    asks again until none is left. There are more partitions here than one query names, so
    a purge that asks only once fails."""
    monkeypatch.setattr(replay_memory, "ACTOR_PAGE", 2)
    spec = {"target": {"runtime_arn": arn(AGENT), "agent_id": AGENT}, "replay": True}
    sessions = [f"{n:064x}" for n in range(11, 16)]
    for session_id in sessions:
        session = {"session_id": session_id, "scenario_id": "s", "prompts": ["a scenario"]}
        assert jobs_batch._replay_session(_env(world), spec, session, _sink(JOB))["status"] == "ok"
    assert world.extract() == 5
    scope = replay_partition.replay_scope(AGENT, JOB)
    assert len(world.records(scope)) == 5 and world.job_rows(scope) == 5

    done = replay_memory.purge_jobs(WS, AGENT, [JOB])

    assert done is not None and (done["records"], done["extraction_jobs"]) == (5, 5)
    assert (world.objects(scope), world.records(scope), world.job_rows(scope)) == ([], [], 0)


def test_the_delete_stays_in_the_store_whose_partitions_were_found(world):
    """``purge_scope`` deletes "in one store": the partitions are found in the store the
    agent pins, and the delete that names them carries the same store filter. Without it a
    record another store holds under the same name would go too."""
    spec = {"target": {"runtime_arn": arn(AGENT), "agent_id": AGENT}, "replay": True}
    session = {"session_id": SID[1], "scenario_id": "s", "prompts": ["a scenario"]}
    assert jobs_batch._replay_session(_env(world), spec, session, _sink(JOB))["status"] == "ok"
    assert world.extract() == 1
    replayed = replay_partition.replay_actor(AGENT, JOB, SID[1])
    (mine,) = [doc for doc in world.os.indices[INDEX].values() if doc["actor_id"] == replayed]
    world.os.put_doc(INDEX, "rec-in-another-store", {**mine, "store_id": "another-store"})

    replay_memory.purge_jobs(WS, AGENT, [JOB])

    left = [doc["store_id"] for doc in world.os.indices[INDEX].values()
            if doc["actor_id"] == replayed]
    assert left == ["another-store"]
