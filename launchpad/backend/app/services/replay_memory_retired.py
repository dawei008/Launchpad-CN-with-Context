"""Upgrade step: what the shared replay partitions hold.

An evaluation worker older than 1.1.0 sends every replayed turn — of every agent, every
evaluation run, every canary's traffic — with ``actor_id = "launchpad-eval"``, and the
runtime template files a turn's memory under that actor as is. An agent with memory that
such a worker replayed therefore has, in ONE partition per store shared by all of them:
turn events and session snapshots in S3, and the facts, preferences and summaries the
extractor made of them. ``launchpad-experiment-traffic`` is the name canary traffic was
meant to use (a job key no worker reads, so nothing is expected under it; it is treated
the same way in case a deployment differs).

Those partitions are nobody's: no person's turn is filed there, the agent purge
(``<agent id>__``) does not reach them, and a replay uses a partition of its own
(``strands_eval/replay_partition``) and never reads them. ``retire`` deals with them, per
workspace and per store the workspace manages:

* **It lists; it deletes only when told to, that one time.** Every bootstrap counts what
  the two partitions hold — objects, sessions, long-term records, extraction-job rows; no
  object is read and no document is returned — and prints one line per partition that
  holds something (one line in all when nothing does). Nothing is deleted unless the
  process environment carries ``LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete``, exactly: unset,
  empty, ``Delete``, ``DELETE``, ``yes``, a value with a space — anything else lists only
  (and a value that is set but is not ``delete`` is named in a line, so a typo is seen).
  The switch is read from the environment of the bootstrap process and is deliberately not
  a setting: no ``launchpad.yaml`` key and no console override turns it on. The host's env
  file WOULD — ``scripts/host-update.sh`` loads ``/etc/launchpad/env`` with ``set -a`` and
  hands its environment to the bootstrap step, so a line there would make every update
  delete. The bootstrap runs as the checkout owner and cannot read that root-only file, so
  ``host-update.sh`` refuses to run while the file sets the variable; the switch is given
  once, in front of the command. A run that deletes prints the same list first, then what
  it actually deleted.
* **exact names only.** The S3 prefix is ``<memory prefix>/<store>/<name>/`` (the
  partition's own directory — the trailing slash keeps ``<name>-something`` out), the
  memory-index and extraction-job rows are matched by ``term`` on ``actor_id``. No pattern,
  no prefix on the name.
* **refused for a name an account has.** The memory pages show a person the unscoped
  partition that IS their user name; if an account is called ``launchpad-eval`` the
  partition cannot be told from theirs by name, so nothing under that name is deleted
  whatever the switch says, and its line says so (an operator decides by hand).
* **repeatable.** A second deleting run finds nothing. A replay still running on a worker
  older than 1.1.0 while the console is updated can file a few more turns there;
  the next listing shows them.
* **never fails the bootstrap.** A store that cannot be reached is reported.

Called by ``services/bootstrap.run_bootstrap`` after the evaluation-worker stage (the
current worker is in place by then). Nothing here runs at request time.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from sqlalchemy import func, or_, select

from app.core import naming
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.models.ledger import User
from app.services import (
    aws_clients,
    memory_ownership,
    memory_selfhosted,
    opensearch_retry,
    s3_sweep,
)
from app.services.workspace import WorkspaceContext

# The two fixed actors of the shared replay partitions — matched exactly, never as a pattern.
RETIRED_ACTORS: tuple[str, ...] = ("launchpad-eval", "launchpad-experiment-traffic")


# The one-run switch — read from the environment of the bootstrap process, never a setting.
SWITCH_ENV = "LAUNCHPAD_RETIRE_REPLAY_PARTITIONS"
SWITCH_DELETE = "delete"


def delete_requested(environ: Mapping[str, str], log: Callable[[str], None] = print) -> bool:
    """Whether this run was told to delete: ``environ[SWITCH_ENV]`` is exactly ``delete``.
    Unset or empty lists silently; any other value lists too, and is named in one line."""
    value = environ.get(SWITCH_ENV)
    if value == SWITCH_DELETE:
        return True
    if value:
        log(f"shared replay partitions: {SWITCH_ENV}={value!r} is not "
            f"{SWITCH_DELETE!r} — listing only, nothing is deleted")
    return False


def accounts_named(names: Iterable[str]) -> dict[str, str]:
    """``{name: who}`` for every retired name an account carries — a ``users`` row
    (compared the way user names are unique: case-insensitively) or the built-in
    administrator."""
    wanted = {name.lower(): name for name in names}
    taken: dict[str, str] = {}
    builtin = str(get_settings().auth_username or "")
    if builtin.lower() in wanted:
        taken[wanted[builtin.lower()]] = "the built-in administrator"
    db = SessionLocal()
    try:
        rows = db.execute(
            select(User.id, User.username).where(or_(
                User.username_key.in_(list(wanted)),
                func.lower(User.username).in_(list(wanted)),
            ))
        ).all()
    finally:
        db.close()
    for user_id, username in rows:
        taken[wanted[str(username).lower()]] = f"account {username} (users.id {user_id})"
    return taken


def _stores(workspace: WorkspaceContext) -> list[str]:
    db = SessionLocal()
    try:
        return sorted(memory_ownership.managed_ids(db, workspace))
    finally:
        db.close()


def _count_one(workspace: WorkspaceContext, sub: memory_selfhosted.MemorySubstrate,
               search: Any, store: str, actor: str) -> dict[str, Any]:
    """What one exact partition of one store holds — counts and names, nothing read: the S3
    keys are listed (never fetched) and the two index queries return no document."""
    prefix = f"{sub.prefix}/{store}/{actor}/"
    keys = [
        obj["Key"]
        for page in workspace.client("s3").get_paginator("list_objects_v2").paginate(
            Bucket=sub.bucket, Prefix=prefix)
        for obj in page.get("Contents") or []
    ]
    exact = [{"term": {"store_id": store}}, {"term": {"actor_id": actor}}]

    def count(index: str, filters: list[dict[str, Any]]) -> int:
        body = {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": filters}}}
        return int(search.search(index, body)["hits"]["total"]["value"])

    return {
        "workspace": workspace.id, "store": store, "actor": actor,
        "s3_prefix": f"s3://{sub.bucket}/{prefix}",
        "objects": len(keys),
        "sessions": len({key[len(prefix):].split("/", 1)[0] for key in keys}),
        "records": count(naming.memory_index(), exact),
        "extraction_jobs": count(naming.jobs_index(),
                                 [{"term": {"kind": "memory_extract"}}, *exact]),
    }


def _delete_one(workspace: WorkspaceContext, sub: memory_selfhosted.MemorySubstrate,
                search: Any, store: str, actor: str) -> dict[str, int]:
    """One exact partition of one store: the S3 directory, then the two indexes."""
    swept = s3_sweep.delete_prefix(workspace.client("s3"), sub.bucket,
                                   f"{sub.prefix}/{store}/{actor}/")
    exact = [{"term": {"store_id": store}}, {"term": {"actor_id": actor}}]

    def delete(index: str, filters: list[dict[str, Any]]) -> int:
        # `conflicts=proceed`: a record the extractor is writing at the same moment is
        # skipped instead of failing the request — the next listing shows it
        out = search.request("POST", f"/{index}/_delete_by_query",
                             {"query": {"bool": {"filter": filters}}},
                             {"refresh": "true", "conflicts": "proceed"})
        return int(out.get("deleted", 0))

    records = delete(naming.memory_index(), exact)
    job_rows = delete(naming.jobs_index(), [{"term": {"kind": "memory_extract"}}, *exact])
    return {"objects": len(swept.deleted), "objects_failed": len(swept.failed),
            "records": records, "extraction_jobs": job_rows}


def _holds(found: Mapping[str, Any]) -> str:
    return (f"{found['objects']} object(s) in {found['sessions']} session(s) under "
            f"{found['s3_prefix']} (turn events and session snapshots), {found['records']} "
            f"long-term record(s), {found['extraction_jobs']} extraction-job row(s)")


def retire(workspaces: Iterable[WorkspaceContext], log: Callable[[str], None] = print,
           *, delete: bool = False) -> dict[str, Any]:
    """List what the shared replay partitions of ``workspaces`` hold and — only with
    ``delete=True`` (``delete_requested``) — delete it. Returns ``{mode: "list" | "delete",
    partitions: [{workspace, store, actor, s3_prefix, objects, sessions, records,
    extraction_jobs}] (those that hold something), found / deleted: {objects, records,
    extraction_jobs}, refused: {name: who}, failed: [...], skipped: [...]}``. One line per
    partition that holds something, one line in all when none does. Never raises."""
    counters = ("objects", "records", "extraction_jobs")
    found = dict.fromkeys(counters, 0)
    deleted = dict.fromkeys(counters, 0)
    partitions: list[dict[str, Any]] = []
    failed: list[str] = []
    skipped: list[str] = []
    mode = "delete" if delete is True else "list"

    def summary(refused: dict[str, str]) -> dict[str, Any]:
        return {"mode": mode, "partitions": partitions, "found": found, "deleted": deleted,
                "refused": refused, "failed": failed, "skipped": skipped}

    try:
        refused = accounts_named(RETIRED_ACTORS)
    except Exception as exc:  # noqa: BLE001 — cannot tell whose the names are: touch nothing
        failed.append("accounts")
        log("shared replay partitions: not listed and nothing deleted — the accounts "
            f"could not be read ({type(exc).__name__}); run the bootstrap again")
        return summary({})
    for workspace in workspaces:
        if not memory_selfhosted.has_substrate(workspace):
            skipped.append(workspace.id)
            continue
        try:
            sub = memory_selfhosted.substrate_for(workspace)
            search = aws_clients.opensearch_http(
                memory_selfhosted.os_ctx(workspace), sub.endpoint,
                attempts=opensearch_retry.INTERACTIVE_ATTEMPTS,
            )
            stores = _stores(workspace)
        except Exception as exc:  # noqa: BLE001 — report, go on with the next workspace
            failed.append(workspace.id)
            log(f"shared replay partitions of workspace {workspace.id}: not listed and "
                f"nothing deleted ({type(exc).__name__}) — run the bootstrap again")
            continue
        for store in stores:
            for actor in RETIRED_ACTORS:
                where = f"{actor} (workspace {workspace.id}, store {store})"
                try:
                    held = _count_one(workspace, sub, search, store, actor)
                except Exception as exc:  # noqa: BLE001 — report, go on
                    failed.append(where)
                    log(f"shared replay partition {where}: could not be listed "
                        f"({type(exc).__name__}) — nothing deleted; run the bootstrap again")
                    continue
                if not any(held[key] for key in counters):
                    continue
                partitions.append(held)
                for key in counters:
                    found[key] += held[key]
                if actor in refused:
                    log(f"shared replay partition {where} holds {_holds(held)} — NOT to be "
                        f"deleted: {refused[actor]} has this name, and a person's own "
                        "unscoped partition is the one named like them; it cannot be told "
                        "from the replays' by name. Decide by hand")
                    continue
                if mode == "list":
                    log(f"shared replay partition {where} holds {_holds(held)} — would be "
                        "deleted; nothing is deleted by this run")
                    continue
                log(f"shared replay partition {where} holds {_holds(held)} — deleting")
                try:
                    done = _delete_one(workspace, sub, search, store, actor)
                except Exception as exc:  # noqa: BLE001 — report, go on
                    failed.append(where)
                    log(f"shared replay partition {where} NOT fully deleted "
                        f"({type(exc).__name__}) — run the bootstrap again")
                    continue
                if done["objects_failed"]:
                    failed.append(where)
                log(f"shared replay partition {where}: deleted {done['objects']} "
                    f"object(s), {done['records']} long-term record(s), "
                    f"{done['extraction_jobs']} extraction-job row(s)"
                    + (f"; {done['objects_failed']} object(s) NOT deleted"
                       if done["objects_failed"] else ""))
                for key in counters:
                    deleted[key] += done[key]
    if not partitions:
        if not failed:
            log("shared replay partitions: nothing to delete")
    elif mode == "list":
        log(f"shared replay partitions: {found['objects']} object(s), {found['records']} "
            f"long-term record(s) and {found['extraction_jobs']} extraction-job row(s) "
            "listed above; NOTHING was deleted. To delete exactly these, run the bootstrap "
            f"once with {SWITCH_ENV}={SWITCH_DELETE} in its environment")
    else:
        log(f"shared replay partitions: deleted {deleted['objects']} object(s), "
            f"{deleted['records']} long-term record(s) and {deleted['extraction_jobs']} "
            "extraction-job row(s) in all")
    return summary(refused)
