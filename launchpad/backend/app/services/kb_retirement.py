"""Removes what the console's knowledge bases left behind on an environment upgraded from a
release that still had them (1.0.9 and earlier).

Agents read documents through a data domain's document source now; the knowledge-base pages,
routes and backend are gone, and nothing is migrated. An upgraded environment still holds:

* a `knowledge_bases` key in the stored spec of an agent that mounted one
  (`strip_agent_specs`, at every start, before anything reads a spec);
* one ledger row per knowledge base, its documents under `kb/<kb_id>/` in the memory
  substrate's bucket and its OpenSearch index `launchpad-<env>-kb-<id>`;
* the module's shared leftovers: the `launchpad-<env>-kb-docs` index, the knowledge-base rows
  of the jobs index (they carry `kb_id`; the memory rows never do) and whatever a delete that
  never finished left under `kb/`. `kb/` is the module's own namespace in that bucket: nothing
  else ever wrote there.

`retire_storage` deletes those, workspace by workspace, in a daemon thread started with the
backend (`start`). A knowledge base's row goes only once its objects and its index are gone,
so a failure leaves the row for the next start to try again. The shared leftovers go only while
the `kb-docs` index still exists. They include the per-KB
indices no row names any more: a 1.0.9 delete removed the row first and left the index to a
`kb_cleanup` job that could fail for good. Only a name of the exact per-KB shape is taken
(`launchpad-<env>-kb-kb` + the 12 hex digits of 1.0.9's `new_kb_id`), so a memory or jobs
index, and any other name the listing returns, is never deleted. The marker goes last: on a
start after a complete pass (or on an environment that never had knowledge bases) the whole
job is one `HEAD` per workspace. Running it twice changes nothing the first run did not.

The `knowledge_bases` table itself stays in an older ledger, empty: no model maps it, so a new
ledger never has it, and leaving it costs nothing at startup.

A `kb_cleanup` job a restart of an earlier release left `queued` / `running` has no starter any
more; it is closed as `cancelled` here. What it was to delete is in the sweep above: its
objects under `kb/`, its jobs rows (they carry `kb_id`) and its index (the exact shape).

The objects are deleted the way S3 deletes in a versioned bucket (the artifacts bucket is
one): the current version gets a delete marker and the earlier versions stay in the bucket.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.orm.attributes import flag_modified

from app.core import naming
from app.core.db import SessionLocal
from app.core.errors import redacted_error
from app.models.ledger import Agent, Job, Workspace
from app.services import aws_clients, memory_selfhosted, s3_sweep
from app.services.opensearch_http import OpenSearchError
from app.services.workspace import WorkspaceContext, context_for_workspace

logger = logging.getLogger("launchpad.kb_retirement")

TABLE = "knowledge_bases"
SPEC_KEY = "knowledge_bases"
PREFIX = "kb/"
CLEANUP_JOB_TYPE = "kb_cleanup"  # the delete job of the removed module
KB_ID_HEX_DIGITS = 12  # 1.0.9's `new_kb_id`: "KB" + 6 random bytes in hex


def kb_prefix(kb_id: str) -> str:
    return f"{PREFIX}{kb_id}/"


# ── the stored specs ──────────────────────────────────────────────────────────


def strip_agent_specs() -> list[str]:
    """Remove `knowledge_bases` from every stored agent spec that has the key (deleted agents
    included: a spec is read back by the version history and the evaluation pages). Answers
    the names of the agents that mounted at least one knowledge base: their deployed runtime
    keeps its two retrieval tools until it is published again."""
    db = SessionLocal()
    mounted: list[str] = []
    try:
        for agent in db.query(Agent).all():
            spec = agent.spec
            if not isinstance(spec, dict) or SPEC_KEY not in spec:
                continue
            if spec.get(SPEC_KEY) and agent.status != "deleted":
                mounted.append(agent.name)
            agent.spec = {key: value for key, value in spec.items() if key != SPEC_KEY}
            flag_modified(agent, "spec")
        db.commit()
    finally:
        db.close()
    return sorted(mounted)


# ── the storage ───────────────────────────────────────────────────────────────


def _rows(workspace_id: str) -> list[str]:
    """The knowledge-base ids an older ledger still lists for one workspace."""
    db = SessionLocal()
    try:
        bind = db.get_bind()
        if not inspect(bind).has_table(TABLE):
            return []
        found = db.execute(
            text(f"SELECT kb_id FROM {TABLE} WHERE workspace_id = :ws"), {"ws": workspace_id}
        )
        return [str(row[0]) for row in found if row[0]]
    finally:
        db.close()


def _forget(kb_id: str) -> None:
    db = SessionLocal()
    try:
        db.execute(text(f"DELETE FROM {TABLE} WHERE kb_id = :kb"), {"kb": kb_id})
        db.commit()
    finally:
        db.close()


def unlisted_kb_indices(os_client: Any) -> list[str]:
    """This environment's per-KB indices, whether or not a ledger row still names them: the
    names `_cat/indices` lists under `launchpad-<env>-kb-kb*` that are EXACTLY the shape
    `naming.kb_index` gives a 1.0.9 knowledge base id. Nothing else is answered — not
    `kb-docs`, not the memory or jobs index, not a name with anything before or after."""
    prefix = naming.kb_index("KB")  # launchpad-<env>-kb-kb
    shape = re.compile(re.escape(prefix) + f"[0-9a-f]{{{KB_ID_HEX_DIGITS}}}")
    try:
        rows = os_client.request("GET", f"/_cat/indices/{prefix}*",
                                 params={"format": "json", "h": "index"})
    except OpenSearchError as exc:
        if exc.status == 404:  # nothing matches the pattern
            return []
        raise
    names = {str(row.get("index") or "") for row in rows if isinstance(row, dict)} \
        if isinstance(rows, list) else set()
    return sorted(name for name in names if shape.fullmatch(name))


def _default_s3(ws: WorkspaceContext) -> Any:
    return ws.client("s3")


def _default_os(ws: WorkspaceContext) -> Any:
    endpoint = memory_selfhosted.substrate_for(ws).endpoint
    return aws_clients.opensearch_http(memory_selfhosted.os_ctx(ws), endpoint)


def retire_workspace(
    ws: WorkspaceContext,
    *,
    s3: Any = None,
    opensearch: Any = None,
) -> dict[str, Any]:
    """Delete one workspace's knowledge-base storage. A step that fails is reported
    (`failed`, redacted) and left for the next start; building the clients can raise, which
    `retire_storage` reports for the workspace."""
    report: dict[str, Any] = {"workspace": ws.id, "retired": [], "unlisted": [], "failed": [],
                              "swept": False}
    if not memory_selfhosted.has_substrate(ws):
        return report
    bucket = memory_selfhosted.substrate_for(ws).bucket
    s3 = s3 if s3 is not None else _default_s3(ws)
    os_client = opensearch if opensearch is not None else _default_os(ws)
    for kb_id in _rows(ws.id):
        try:
            s3_sweep.delete_prefix(s3, bucket, kb_prefix(kb_id)).raise_for_residue()
            os_client.delete_index(naming.kb_index(kb_id))
            os_client.delete_by_query(naming.jobs_index(), {"term": {"kb_id": kb_id}})
        except Exception as exc:  # noqa: BLE001 — the row stays, the next start retries
            report["failed"].append(f"{kb_id}: {redacted_error(exc)}")
            continue
        _forget(kb_id)
        report["retired"].append(kb_id)
    if report["failed"]:
        return report  # the shared leftovers wait for every row: kb-docs is the marker
    try:
        if os_client.index_exists(naming.kb_docs_index()):
            s3_sweep.delete_prefix(s3, bucket, PREFIX).raise_for_residue()
            os_client.delete_by_query(naming.jobs_index(), {"exists": {"field": "kb_id"}})
            for name in unlisted_kb_indices(os_client):
                os_client.delete_index(name)
                report["unlisted"].append(name)
            os_client.delete_index(naming.kb_docs_index())
            report["swept"] = True
    except Exception as exc:  # noqa: BLE001 — kb-docs stays, the next start retries
        report["failed"].append(f"shared: {redacted_error(exc)}")
    return report


def close_cleanup_jobs() -> int:
    """Close the removed module's delete jobs an earlier release left in flight."""
    db = SessionLocal()
    try:
        jobs = (
            db.query(Job)
            .filter(Job.type == CLEANUP_JOB_TYPE, Job.status.in_(["queued", "running"]))
            .all()
        )
        for job in jobs:
            job.status = "cancelled"
            job.error = ("knowledge bases were removed; what this job was to delete goes with "
                         "the startup sweep")
        db.commit()
        return len(jobs)
    finally:
        db.close()


def retire_storage(
    *,
    clients: Callable[[WorkspaceContext], tuple[Any, Any]] | None = None,
) -> list[dict[str, Any]]:
    """`retire_workspace` for every workspace of the ledger. `clients(ws) -> (s3, opensearch)`
    replaces the funnel (tests)."""
    db = SessionLocal()
    try:
        workspace_ids = [row.id for row in db.query(Workspace).all()]
    finally:
        db.close()
    reports = []
    for workspace_id in workspace_ids:
        try:
            ws = context_for_workspace(workspace_id)
        except Exception as exc:  # noqa: BLE001 — one broken row never stops the others
            reports.append({"workspace": workspace_id, "retired": [], "unlisted": [],
                            "swept": False, "failed": [f"workspace: {redacted_error(exc)}"]})
            continue
        try:
            s3, opensearch = clients(ws) if clients is not None else (None, None)
            reports.append(retire_workspace(ws, s3=s3, opensearch=opensearch))
        except Exception as exc:  # noqa: BLE001 — e.g. a client that cannot be built
            reports.append({"workspace": workspace_id, "retired": [], "unlisted": [],
                            "swept": False, "failed": [f"workspace: {redacted_error(exc)}"]})
    return reports


def _log(reports: list[dict[str, Any]]) -> None:
    for report in reports:
        if report["retired"] or report["swept"]:
            logger.warning(
                "knowledge bases removed: workspace %s — %d knowledge base(s) deleted%s%s",
                report["workspace"], len(report["retired"]),
                f", {len(report['unlisted'])} index(es) no ledger row named"
                if report["unlisted"] else "",
                ", leftovers under kb/ swept" if report["swept"] else "",
            )
        for line in report["failed"]:
            logger.warning(
                "knowledge bases removed: workspace %s — not deleted yet, retried at the "
                "next start: %s", report["workspace"], line,
            )


def _spawn(target: Callable[[], None]) -> threading.Thread:
    thread = threading.Thread(target=target, name="kb-retirement", daemon=True)
    thread.start()
    return thread


_SPAWN = _spawn  # the one thread starter of this module; the test suite replaces it


def _run() -> None:
    try:
        _log(retire_storage())
    except Exception as exc:  # noqa: BLE001 — a background sweep never takes the host down
        logger.warning("knowledge bases removed: the storage sweep stopped: %s",
                       redacted_error(exc))


def start() -> threading.Thread | None:
    """At backend start: the stored specs and the in-flight jobs in the request path's
    ledger, the storage in a daemon thread (it waits on S3 and OpenSearch)."""
    mounted = strip_agent_specs()
    if mounted:
        logger.warning(
            "knowledge bases removed: %d agent(s) mounted one and keep its two retrieval "
            "tools until they are published again: %s", len(mounted), ", ".join(mounted),
        )
    closed = close_cleanup_jobs()
    if closed:
        logger.info("knowledge bases removed: %d unfinished cleanup job(s) closed", closed)
    return _SPAWN(_run)
