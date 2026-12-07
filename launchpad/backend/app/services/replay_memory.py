"""What a replay left in the tested agent's memory goes when its job is over (hub side).

The worker sends every replayed session under its own partition
(``strands_eval/replay_partition.replay_actor``: ``<agent>__replay-<job tag>-<session>``).
An agent with memory files things there like for anybody it talks to — the session
snapshot and the turn events in S3, and whatever the extractor made of them in the memory
index. None of it is anybody's, and nothing reads it again once the job is scored, so the
hub deletes it when the job reaches a terminal state: :func:`purge_jobs`, called where a
job's watcher lets go of it (an evaluation run, a resumed run, a canary's traffic, a prompt
optimisation).

One job = one prefix (``replay_partition.replay_scope``), so finding its partitions needs
no list of sessions and covers the session ids a worker chose itself; each partition found
is then deleted by its own name, and only if that name is a replay partition — a person's
partition that happens to lie under a job's prefix is left alone. S3 goes first: the extractor
drops a queued message whose turn event is gone, so a turn still waiting in the queue
files nothing afterwards. A turn the Runtime was still answering when its job was stopped,
or an extraction already under way, can write after the first pass — the same delete
therefore runs again after ``SETTLE_DELAYS_S`` (in this process; a restart in between
loses the later passes, and what they would have removed stays under the agent's own
prefix until the agent is deleted). A job that cannot be purged ends its pass, so each
pass walks the jobs from another end (:func:`_pass_order`): no job is left untried
because one before it keeps failing. Fail-soft: a job's result never depends on this.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from typing import Any

from app.core import naming
from app.core.db import SessionLocal
from app.models.ledger import Agent
from app.services import aws_clients, memory_backend, memory_selfhosted, opensearch_retry, s3_sweep
from app.services.strands_eval import replay_partition
from app.services.workspace import WorkspaceContext

logger = logging.getLogger(__name__)

# Seconds after the first pass at which the same delete runs again (see the module text).
SETTLE_DELAYS_S: tuple[float, ...] = (120.0, 600.0)


def _timer(delay: float, fn: Callable[[], None]) -> None:
    timer = threading.Timer(delay, fn)
    timer.daemon = True
    timer.name = "replay-memory-settle"
    timer.start()


_later: Callable[[float, Callable[[], None]], None] = _timer  # injectable


def _store_of(agent_id: str) -> str | None:
    """The store the agent's spec pins (``None``: the workspace default, or no such row —
    an agent that is gone took its whole ``<agent>__`` prefix with it)."""
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        return memory_backend.spec_memory_id(agent.spec) if agent is not None else None
    finally:
        db.close()


# How many distinct partitions one index query names; a job has at most a few hundred.
ACTOR_PAGE = 1000
_ROUNDS = 20


def _replay_partitions(search: Any, index: str, filters: list[dict[str, Any]], scope: str,
                       ) -> tuple[list[str], set[str]]:
    """The partitions under ``scope`` that an index holds something for: (those that ARE
    replay partitions, the others). No document is returned."""
    body = {"size": 0, "query": {"bool": {"filter": filters}},
            "aggs": {"actors": {"terms": {"field": "actor_id", "size": ACTOR_PAGE}}}}
    buckets = (search.search(index, body).get("aggregations") or {}).get("actors") or {}
    actors = [str(bucket["key"]) for bucket in buckets.get("buckets") or []]
    mine = [a for a in actors if a.startswith(scope) and replay_partition.is_replay_actor(a)]
    return mine, set(actors) - set(mine)


def _delete_partitions(search: Any, index: str, filters: list[dict[str, Any]], scope: str,
                       ) -> tuple[int, set[str]]:
    """Delete, from one index, what the replay partitions under ``scope`` hold — each by
    its exact name. ``conflicts=proceed``: a record the extractor is writing at the same
    moment is skipped instead of failing the whole request (a later pass takes it).
    Returns (documents deleted, the partitions under the prefix that were left alone)."""
    deleted, others = 0, set()
    under = [*filters, {"prefix": {"actor_id": scope}}]
    for _round in range(_ROUNDS):
        mine, not_mine = _replay_partitions(search, index, under, scope)
        others |= not_mine
        if not mine:
            break
        out = search.request(
            "POST", f"/{index}/_delete_by_query",
            {"query": {"bool": {"filter": [*filters, {"terms": {"actor_id": mine}}]}}},
            {"refresh": "true", "conflicts": "proceed"},
        )
        gone = int(out.get("deleted", 0))
        deleted += gone
        if not gone:
            break  # only conflicts were left: a later pass
    return deleted, others


def purge_scope(workspace: WorkspaceContext, scope: str, store_id: str | None = None,
                ) -> dict[str, int]:
    """Delete what the replay partitions of ONE job hold in one store: their S3 objects
    (snapshots, turn events), then their long-term records and extraction-job rows.

    ``scope`` must be a ``replay_partition.replay_scope``; anything else is refused. The
    prefix only FINDS the partitions: each one is deleted by its own name, and only if that
    name is a replay partition (``replay_partition.is_replay_actor``). A user name may
    begin like a job's prefix (``replay-<16 hex>-`` and up to eight more characters still
    fit the user-name rule), so a person's partition can lie UNDER a job's prefix; it is
    never a replay partition (too short by 25 characters), so it is counted in ``left``
    and not touched — whether or not an account of that name exists."""
    if not replay_partition.is_replay_actor(scope + "0" * replay_partition.MIN_SESSION_CHARS):
        raise ValueError(f"not a replay scope: {scope!r}")
    sub = memory_selfhosted.substrate_for(workspace)
    store = store_id or sub.store_id
    root = f"{sub.prefix}/{store}/"
    s3 = workspace.client("s3")
    keys = [
        obj["Key"]
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=sub.bucket,
                                                                 Prefix=root + scope)
        for obj in page.get("Contents") or []
    ]
    mine = [key for key in keys
            if replay_partition.is_replay_actor(key[len(root):].split("/", 1)[0])]
    left = {key[len(root):].split("/", 1)[0] for key in keys} - {
        key[len(root):].split("/", 1)[0] for key in mine}
    swept = s3_sweep.delete_keys(s3, sub.bucket, mine)
    search = aws_clients.opensearch_http(
        memory_selfhosted.os_ctx(workspace), sub.endpoint,
        attempts=opensearch_retry.INTERACTIVE_ATTEMPTS,
    )
    in_store = [{"term": {"store_id": store}}]
    records, others = _delete_partitions(search, naming.memory_index(), in_store, scope)
    left |= others
    job_rows, others = _delete_partitions(
        search, naming.jobs_index(), [{"term": {"kind": "memory_extract"}}, *in_store], scope)
    left |= others
    return {"objects": len(swept.deleted), "objects_failed": len(swept.failed),
            "records": records, "extraction_jobs": job_rows, "left": len(left)}


def _pass(workspace: WorkspaceContext, agent_id: str, job_ids: list[str],
          store_id: str | None, label: str) -> dict[str, int]:
    total = {"objects": 0, "objects_failed": 0, "records": 0, "extraction_jobs": 0}
    for position, job_id in enumerate(job_ids):
        try:
            done = purge_scope(workspace, replay_partition.replay_scope(agent_id, job_id),
                               store_id)
        except Exception as exc:  # noqa: BLE001 — fail-soft, see the module text
            # a store that does not answer costs about twenty seconds per job: the jobs
            # after this one are not tried in this pass (the later passes take them)
            logger.warning(
                "replay memory of job %s (agent %s) not purged (%s): %s; %d later job(s) "
                "of this pass not tried", job_id, agent_id, label, type(exc).__name__,
                len(job_ids) - position - 1)
            break
        if done["left"]:
            logger.warning(
                "replay memory of job %s (agent %s): %d partition(s) under the job's prefix "
                "are not replay partitions (a user name can begin like it) — left untouched",
                job_id, agent_id, done["left"])
        for key in total:
            total[key] += done[key]
    if any(total.values()):
        logger.info(
            "replay memory of %d job(s) of agent %s purged (%s): %d object(s), %d record(s), "
            "%d extraction-job row(s)%s", len(job_ids), agent_id, label, total["objects"],
            total["records"], total["extraction_jobs"],
            f", {total['objects_failed']} object(s) NOT deleted" if total["objects_failed"]
            else "")
    return total


def _pass_order(jobs: list[str], number: int) -> list[str]:
    """The order pass ``number`` (0 = the first) walks the jobs in: as given, then
    backwards, then from the middle on. A pass stops at the first job it cannot purge; were
    every pass to start at the same end, a job that fails every time would keep the ones
    behind it from ever being tried."""
    if number % 3 == 1:
        return jobs[::-1]
    if number % 3 == 2:
        middle = len(jobs) // 2
        return jobs[middle:] + jobs[:middle]
    return list(jobs)


def purge_jobs(workspace: WorkspaceContext, agent_id: str | None, job_ids: Iterable[str],
               ) -> dict[str, int] | None:
    """The replay partitions of ``job_ids`` (jobs that replayed against ``agent_id``) are
    deleted now and again after ``SETTLE_DELAYS_S``. ``None`` when there is nothing to do
    (no agent, no job, no memory substrate in this workspace). Never raises."""
    jobs = [str(job_id) for job_id in job_ids if job_id]
    try:
        if not agent_id or not jobs or not memory_selfhosted.has_substrate(workspace):
            return None
        replay_partition.agent_replay_prefix(agent_id)  # a malformed id is refused up front
        store_id = _store_of(agent_id)
    except Exception as exc:  # noqa: BLE001 — fail-soft
        logger.warning("replay memory of agent %s not purged: %s", agent_id, type(exc).__name__)
        return None
    first = _pass(workspace, agent_id, _pass_order(jobs, 0), store_id, "at the end of the job")
    for number, delay in enumerate(SETTLE_DELAYS_S, start=1):
        later_order = _pass_order(jobs, number)

        def again(label: str = f"{int(delay)} s later",
                  order: list[str] = later_order) -> None:
            _pass(workspace, agent_id, order, store_id, label)

        try:
            _later(delay, again)
        except Exception as exc:  # noqa: BLE001 — fail-soft
            logger.warning("replay memory settle pass not scheduled: %s", type(exc).__name__)
    return first
