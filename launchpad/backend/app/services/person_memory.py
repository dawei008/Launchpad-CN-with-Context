"""What agents remember about ONE person, by the name the memory is filed under.

A person's memory with an agent is the actor `<agent id>__<user name>`
(`memory_backend.scoped_actor`): the events and session snapshots under that actor in S3,
and the long-term records of that actor in the memory index. The key is the user NAME, and
a name can be applied for again once its account is deleted — so the memory goes when the
account goes (`purge`, called by the Users route after the account row is gone), or the
next holder of the name is recalled the last one's preferences and reads them as their own.

Deleting is by exact actor, the way a replay partition is deleted
(`services/replay_memory.py`), never by a prefix or a suffix: `…__bob` is also how
`…__a__bob` ends. An account that is disabled keeps its memory.

`unowned` lists — and deletes nothing — the actors whose person has no account any more:
what an environment holds from accounts deleted before this existed
(`scripts/agent-memory.sh unowned`); `held` counts what one name holds, for the operator
who was told to delete it (`agent-memory.sh forget`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from app.core import naming, paging
from app.services import memory_access, memory_selfhosted
from app.services.memory_backend import decode_actor, is_replay_actor
from app.services.workspace import WorkspaceContext

logger = logging.getLogger(__name__)

# How many distinct actors (person-and-agent pairs, replays, contexts) one read of the index
# may return; more than that is an error, never a shorter list.
_ACTOR_LIMIT = 10000


@dataclass
class PersonMemory:
    """What a purge did. `failed` names the step and the error's code — never a key."""

    actors: int = 0
    objects: int = 0
    records: int = 0
    failed: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"actors": self.actors, "objects": self.objects, "records": self.records,
                "failed": list(self.failed)}


def _substrates(workspaces: Iterable[WorkspaceContext]) -> list[WorkspaceContext]:
    """One context per memory substrate: the workspaces of an environment share its bucket
    and its index."""
    seen: set[tuple[str, str, str]] = set()
    out = []
    for workspace in workspaces:
        if not memory_selfhosted.has_substrate(workspace):
            continue
        sub = memory_selfhosted.substrate_for(workspace)
        key = (sub.bucket, sub.prefix, sub.endpoint)
        if key not in seen:
            seen.add(key)
            out.append(workspace)
    return out


def _why(exc: BaseException) -> str:
    if isinstance(exc, RuntimeError) and not hasattr(exc, "status"):
        return str(exc)
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str((response.get("Error") or {}).get("Code") or "")
        if code:
            return code
    status = getattr(exc, "status", None)
    return f"HTTP {status}" if isinstance(status, int) else type(exc).__name__


def snapshot_actors(s3: Any, bucket: str, prefix: str) -> list[tuple[str, str]]:
    """`(store, actor)` of every actor that has objects under the memory prefix."""
    out: list[tuple[str, str]] = []
    root = f"{prefix.strip('/')}/"
    stores = [cp["Prefix"] for page in paging.pages(
        s3.list_objects_v2, {"Bucket": bucket, "Prefix": root, "Delimiter": "/"},
        **paging.S3_LIST) for cp in page.get("CommonPrefixes", [])]
    for store_prefix in stores:
        for page in paging.pages(
            s3.list_objects_v2, {"Bucket": bucket, "Prefix": store_prefix, "Delimiter": "/"},
            **paging.S3_LIST,
        ):
            for cp in page.get("CommonPrefixes", []):
                out.append((store_prefix[len(root):].rstrip("/"),
                            cp["Prefix"][len(store_prefix):].rstrip("/")))
    return out


def record_actors(os_http: Any) -> list[str]:
    """Every actor id that has a document in the memory index. Refuses to answer with a
    part of them: a list somebody deletes by, or reads as complete, must be whole."""
    answer = os_http.search(naming.memory_index(), {
        "size": 0, "aggs": {"actors": {"terms": {"field": "actor_id", "size": _ACTOR_LIMIT}}}})
    found = (answer.get("aggregations") or {}).get("actors") or {}
    if int(found.get("sum_other_doc_count") or 0):
        raise RuntimeError(f"more than {_ACTOR_LIMIT} actors in the memory index")
    return [str(bucket["key"]) for bucket in found.get("buckets") or []]


def is_persons(actor_id: str, username: str) -> bool:
    """The platform's partition of this person's memory with some agent: scoped, and the
    human part is exactly the name."""
    decoded = decode_actor(actor_id)
    return bool(decoded["scoped"] and decoded["agent_id"]
                and decoded["human_actor"] == username)


def held(workspaces: Iterable[WorkspaceContext], username: str) -> PersonMemory:
    """Read-only: what `purge` would delete for `username` — partitions, objects, records."""
    found = PersonMemory()
    actors: set[str] = set()
    for workspace in _substrates(workspaces):
        sub = memory_selfhosted.substrate_for(workspace)
        s3 = memory_access._s3(workspace)  # noqa: SLF001
        try:
            for store, actor in snapshot_actors(s3, sub.bucket, sub.prefix):
                if not is_persons(actor, username):
                    continue
                actors.add(actor)
                request = {"Bucket": sub.bucket, "Prefix": f"{sub.prefix}/{store}/{actor}/"}
                found.objects += sum(len(page.get("Contents", [])) for page in paging.pages(
                    s3.list_objects_v2, request, **paging.S3_LIST))
        except Exception as exc:  # noqa: BLE001
            found.failed.append(f"snapshots not listed ({_why(exc)})")
        try:
            os_http = memory_access._opensearch(workspace)  # noqa: SLF001
            theirs = [actor for actor in record_actors(os_http) if is_persons(actor, username)]
            actors.update(theirs)
            if theirs:
                answer = os_http.search(naming.memory_index(), {
                    "size": 0, "track_total_hits": True,
                    "query": {"terms": {"actor_id": theirs}}})
                found.records += int(answer["hits"]["total"]["value"])
        except Exception as exc:  # noqa: BLE001
            found.failed.append(f"records not read ({_why(exc)})")
    found.actors = len(actors)
    return found


def purge(workspaces: Iterable[WorkspaceContext], username: str) -> PersonMemory:
    """Delete what every agent of the environment remembers about `username`: the objects
    under each of the person's actors and the records of those actors. Never raises; what
    could not be deleted is in `failed`."""
    from app.deployer.teardown import delete_s3_prefix

    done = PersonMemory()
    if not username:
        return done
    actors: set[str] = set()
    for workspace in _substrates(workspaces):
        sub = memory_selfhosted.substrate_for(workspace)
        s3 = memory_access._s3(workspace)  # noqa: SLF001
        try:
            mine = [(store, actor) for store, actor in snapshot_actors(s3, sub.bucket, sub.prefix)
                    if is_persons(actor, username)]
        except Exception as exc:  # noqa: BLE001
            done.failed.append(f"snapshots not listed ({_why(exc)})")
            mine = []
        for store, actor in mine:
            actors.add(actor)
            try:
                swept = delete_s3_prefix(s3, sub.bucket, f"{sub.prefix}/{store}/{actor}/")
                done.objects += len(swept.deleted)
                if swept.failed:
                    done.failed.append(f"snapshots: {swept.summary()}")
            except Exception as exc:  # noqa: BLE001
                done.failed.append(f"snapshots not deleted ({_why(exc)})")
        try:
            os_http = memory_access._opensearch(workspace)  # noqa: SLF001
            theirs = [actor for actor in record_actors(os_http) if is_persons(actor, username)]
            actors.update(theirs)
            if theirs:
                done.records += int(os_http.delete_by_query(
                    naming.memory_index(), {"terms": {"actor_id": theirs}}))
        except Exception as exc:  # noqa: BLE001
            done.failed.append(f"records not deleted ({_why(exc)})")
    done.actors = len(actors)
    if done.failed:
        logger.warning("memory of a deleted account not fully removed: %s",
                       "; ".join(done.failed))
    return done


@dataclass
class UnownedActor:
    actor_id: str
    agent_id: str
    human: str
    agent_known: bool
    in_snapshots: bool = False
    in_records: bool = False


def unowned(workspaces: Iterable[WorkspaceContext], usernames: Iterable[str],
            agent_ids: Iterable[str]) -> list[UnownedActor]:
    """Read-only: the scoped actors whose human part is no account's user name
    (`usernames`: every account of the console, the built-in administrator's included).
    The platform's own partitions — a replay's, an A2A context's — are nobody's and are
    not listed. `agent_known` says whether the actor's agent is still in the ledger."""
    names, agents = set(usernames), set(agent_ids)
    found: dict[str, UnownedActor] = {}

    def note(actor_id: str, where: str) -> None:
        decoded = decode_actor(actor_id)
        human = str(decoded["human_actor"])
        if (not decoded["scoped"] or human in names or is_replay_actor(actor_id)
                or human.startswith("a2a__")):
            return
        row = found.setdefault(actor_id, UnownedActor(
            actor_id=actor_id, agent_id=str(decoded["agent_id"]), human=human,
            agent_known=decoded["agent_id"] in agents))
        setattr(row, where, True)

    for workspace in _substrates(workspaces):
        sub = memory_selfhosted.substrate_for(workspace)
        s3 = memory_access._s3(workspace)  # noqa: SLF001
        for _store, actor in snapshot_actors(s3, sub.bucket, sub.prefix):
            note(actor, "in_snapshots")
        for actor in record_actors(memory_access._opensearch(workspace)):  # noqa: SLF001
            note(actor, "in_records")
    return sorted(found.values(), key=lambda row: (row.human, row.actor_id))
