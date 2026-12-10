"""What an environment upgraded from 1.0.9 loses of the console's knowledge bases at the first
start of 1.0.10 (`services/kb_retirement.py`): the `knowledge_bases` key of the stored specs,
every knowledge base's objects and index, the module's shared leftovers and its unfinished
cleanup jobs. Memory's objects, indices and job rows next to them are never touched, a failure
is retried at the next start, and a second pass changes nothing."""

from __future__ import annotations

import fnmatch

import pytest
from sqlalchemy import inspect, text

from app.core import naming
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent, Job
from app.schemas.agent import AgentSpec
from app.services import kb_retirement
from app.services import opensearch_http as core
from app.services.opensearch_http import OpenSearchError
from tests.conftest import ws_ctx
from tests.memory_fakes import FakeOpenSearch, FakeS3
from tests.test_memory_selfhosted import BUCKET, SUBSTRATE

# the table as release 1.0.9 created it (`models/ledger.KnowledgeBase` of that release)
DDL_1_0_9 = """
CREATE TABLE knowledge_bases (
    kb_id VARCHAR(32) NOT NULL PRIMARY KEY,
    workspace_id VARCHAR(32) NOT NULL,
    name VARCHAR(100) NOT NULL,
    description VARCHAR(1000) NOT NULL,
    status VARCHAR(16) NOT NULL,
    failure_reasons JSON NOT NULL,
    data_sources JSON NOT NULL,
    created_by VARCHAR(32),
    created_by_name VARCHAR(64),
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL
)
"""

MEMORY_KEY = "memory/launchpad_memory-default/actor/events/1.json"


@pytest.fixture
def old_ledger():
    """An upgraded ledger: the 1.0.9 table with two knowledge bases of the default workspace
    and one of another workspace. Dropped afterwards (no model maps it any more, so the
    suite's table wipe would not)."""
    db = SessionLocal()
    try:
        db.execute(text(DDL_1_0_9))
        for kb_id, ws in (("KBAAA", DEFAULT_WORKSPACE_ID), ("KBBBB", DEFAULT_WORKSPACE_ID),
                          ("KBOTHER", "ws-other")):
            db.execute(text(
                "INSERT INTO knowledge_bases VALUES (:kb, :ws, :kb, '', 'ACTIVE', '[]', '[]', "
                "NULL, NULL, '2026-12-01 00:00:00', '2026-12-01 00:00:00')"
            ), {"kb": kb_id, "ws": ws})
        db.commit()
        yield
    finally:
        db.execute(text("DROP TABLE IF EXISTS knowledge_bases"))
        db.commit()
        db.close()


def _rows() -> list[str]:
    db = SessionLocal()
    try:
        return sorted(r[0] for r in db.execute(text("SELECT kb_id FROM knowledge_bases")))
    finally:
        db.close()


@pytest.fixture
def storage():
    s3, os_ = FakeS3(), FakeOpenSearch()
    for key in ("kb/KBAAA/DS1/a.md", "kb/KBAAA/DS1/_text/b.pdf.txt", "kb/KBBBB/DS2/c.txt",
                "kb/KBGONE/DS9/left-by-an-unfinished-delete.md", MEMORY_KEY):
        s3.put_object(Bucket=BUCKET, Key=key, Body=b"x")
    s3.put_object(Bucket="another-bucket", Key="kb/KBAAA/DS1/a.md", Body=b"x")
    for kb_id in ("KBAAA", "KBBBB"):
        os_.ensure_index(naming.kb_index(kb_id), {})
        os_.put_doc(naming.kb_index(kb_id), "c1", {"kb_id": kb_id, "text": "chunk"})
    os_.ensure_index(naming.kb_docs_index(), {})
    os_.ensure_index(naming.memory_index(), core.memory_index_body())
    os_.put_doc(naming.memory_index(), "m1", {"actor_id": "a__b", "content": "remembered"})
    os_.ensure_index(naming.jobs_index(), core.jobs_index_body())
    os_.put_doc(naming.jobs_index(), "j-kb", {"kind": "kb_ingest", "kb_id": "KBAAA"})
    os_.put_doc(naming.jobs_index(), "j-gone", {"kind": "kb_ingest_doc", "kb_id": "KBGONE"})
    os_.put_doc(naming.jobs_index(), "j-mem", {"kind": "memory_extract", "store_id": "s"})
    return s3, os_


def _keys(s3: FakeS3) -> list[tuple[str, str]]:
    return sorted(s3.objects)


def _ws():
    return ws_ctx(SUBSTRATE, region="cn-northwest-1", id=DEFAULT_WORKSPACE_ID)


def test_every_knowledge_base_and_the_leftovers_go_and_memory_stays(old_ledger, storage):
    s3, os_ = storage
    report = kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    assert report == {"workspace": DEFAULT_WORKSPACE_ID, "retired": ["KBAAA", "KBBBB"],
                      "unlisted": [], "failed": [], "swept": True}
    # S3: the whole `kb/` namespace of the substrate bucket, nothing else
    assert _keys(s3) == [("another-bucket", "kb/KBAAA/DS1/a.md"), (BUCKET, MEMORY_KEY)]
    # OpenSearch: the per-KB indices and kb-docs go; memory and jobs stay, the memory job row too
    assert sorted(os_.indices) == sorted([naming.memory_index(), naming.jobs_index()])
    assert list(os_.indices[naming.jobs_index()]) == ["j-mem"]
    assert list(os_.indices[naming.memory_index()]) == ["m1"]
    # the ledger: this workspace's rows are gone, the table and the other workspace's row stay
    assert _rows() == ["KBOTHER"]
    assert inspect(SessionLocal().get_bind()).has_table("knowledge_bases")


def test_a_second_pass_changes_nothing_and_reads_one_index(old_ledger, storage):
    s3, os_ = storage
    kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    before = (_keys(s3), {k: dict(v) for k, v in os_.indices.items()}, _rows())
    calls: list[str] = []
    for name in ("delete_index", "delete_by_query", "index_exists"):
        real = getattr(os_, name)
        setattr(os_, name, lambda *a, _real=real, _name=name, **k: (calls.append(_name),
                                                                    _real(*a, **k))[1])
    again = kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    assert again == {"workspace": DEFAULT_WORKSPACE_ID, "retired": [], "unlisted": [],
                     "failed": [], "swept": False}
    assert (_keys(s3), {k: dict(v) for k, v in os_.indices.items()}, _rows()) == before
    assert calls == ["index_exists"]


def test_a_failed_index_delete_keeps_the_row_and_the_marker_for_the_next_start(
    old_ledger, storage,
):
    s3, os_ = storage
    real = os_.delete_index

    def refuse_one(name):
        if name == naming.kb_index("KBBBB"):
            raise OpenSearchError(503, '{"error": "the raw body, never repeated"}')
        return real(name)

    os_.delete_index = refuse_one
    report = kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    assert report["retired"] == ["KBAAA"] and report["swept"] is False
    assert report["failed"] == ["KBBBB: OpenSearchError: HTTP 503"]
    assert _rows() == ["KBBBB", "KBOTHER"]
    assert naming.kb_docs_index() in os_.indices  # the shared sweep waits for every row
    assert (BUCKET, "kb/KBGONE/DS9/left-by-an-unfinished-delete.md") in s3.objects
    os_.delete_index = real
    report = kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    assert report["retired"] == ["KBBBB"] and report["swept"] is True and report["failed"] == []
    assert _rows() == ["KBOTHER"]
    assert not any(key.startswith("kb/") for bucket, key in s3.objects if bucket == BUCKET)


def test_a_fresh_ledger_and_a_workspace_without_memory_are_left_alone(storage):
    s3, os_ = storage
    os_.delete_index(naming.kb_docs_index())
    assert not inspect(SessionLocal().get_bind()).has_table("knowledge_bases")
    report = kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    assert report == {"workspace": DEFAULT_WORKSPACE_ID, "retired": [], "unlisted": [],
                      "failed": [], "swept": False}
    bare = ws_ctx({"artifacts_bucket": BUCKET}, region="cn-northwest-1", id="bare")
    assert kb_retirement.retire_workspace(bare, s3=s3, opensearch=os_)["retired"] == []
    assert (BUCKET, "kb/KBAAA/DS1/a.md") in s3.objects


def _agent(name: str, spec: dict, status: str = "active") -> str:
    db = SessionLocal()
    try:
        row = Agent(name=name, method="zip_runtime", status=status,
                    workspace_id=DEFAULT_WORKSPACE_ID, spec=spec)
        db.add(row)
        db.commit()
        return row.id
    finally:
        db.close()


def _spec_of(agent_id: str) -> dict:
    db = SessionLocal()
    try:
        return dict(db.get(Agent, agent_id).spec)
    finally:
        db.close()


def test_the_key_leaves_every_stored_spec_and_the_mounting_agents_are_named():
    base = {"method": "zip_runtime", "system_prompt": "p"}
    kb = [{"kb_id": "KBAAA", "name": "hr", "description": "the handbook"}]
    mounted = _agent("mounted", {**base, "name": "mounted", "knowledge_bases": kb})
    empty = _agent("empty", {**base, "name": "empty", "knowledge_bases": []})
    gone = _agent("gone", {**base, "name": "gone", "knowledge_bases": kb}, status="deleted")
    plain = _agent("plain", {**base, "name": "plain"})
    assert kb_retirement.strip_agent_specs() == ["mounted"]
    for agent_id in (mounted, empty, gone, plain):
        spec = _spec_of(agent_id)
        assert "knowledge_bases" not in spec, spec
        assert spec["system_prompt"] == "p"
        AgentSpec.model_validate(spec)  # still reads
    assert kb_retirement.strip_agent_specs() == []


def test_a_stored_spec_that_still_mounts_one_reads_as_before():
    """Until the first start strips it (and for a snapshot, which keeps it), a stored spec
    with knowledge bases parses, the key ignored: the request model refuses it, the stored
    one does not, and nothing renders from it."""
    spec = AgentSpec.model_validate({
        "name": "old", "method": "harness", "system_prompt": "p",
        "knowledge_bases": [{"kb_id": "KBAAA", "name": "hr", "description": ""}],
    })
    assert spec.system_prompt == "p"
    assert "knowledge_bases" not in spec.model_dump()


def test_unfinished_cleanup_jobs_of_the_removed_module_are_closed():
    db = SessionLocal()
    try:
        for kind, status in (("kb_cleanup", "queued"), ("kb_cleanup", "running"),
                             ("kb_cleanup", "succeeded"), ("deploy_agent", "queued")):
            db.add(Job(type=kind, status=status, workspace_id=DEFAULT_WORKSPACE_ID))
        db.commit()
    finally:
        db.close()
    assert kb_retirement.close_cleanup_jobs() == 2
    db = SessionLocal()
    try:
        states = sorted((j.type, j.status) for j in db.query(Job).all())
    finally:
        db.close()
    assert states == [("deploy_agent", "queued"), ("kb_cleanup", "cancelled"),
                      ("kb_cleanup", "cancelled"), ("kb_cleanup", "succeeded")]
    assert kb_retirement.close_cleanup_jobs() == 0


def test_the_start_strips_closes_and_hands_the_storage_to_one_thread(monkeypatch):
    spawned: list[object] = []
    monkeypatch.setattr(kb_retirement, "_SPAWN", spawned.append)
    agent_id = _agent("mounted", {"name": "mounted", "method": "zip_runtime",
                                  "system_prompt": "p",
                                  "knowledge_bases": [{"kb_id": "K", "name": "n"}]})
    kb_retirement.start()
    assert spawned == [kb_retirement._run]
    assert "knowledge_bases" not in _spec_of(agent_id)


def test_every_workspace_is_swept_with_its_own_clients(old_ledger, storage, monkeypatch):
    from tests.conftest import set_default_resources

    set_default_resources(SUBSTRATE)
    s3, os_ = storage
    seen: list[str] = []

    def clients(ws):
        seen.append(ws.id)
        return s3, os_

    reports = kb_retirement.retire_storage(clients=clients)
    assert seen == [DEFAULT_WORKSPACE_ID]
    assert reports[0]["retired"] == ["KBAAA", "KBBBB"] and reports[0]["swept"] is True


class CatOpenSearch(FakeOpenSearch):
    """`GET /_cat/indices/<pattern>?format=json` the way OpenSearch answers it (a wildcard
    that matches nothing is an empty list), over the fake's indices."""

    def request(self, method, path, body=None, params=None):
        if method == "GET" and path.startswith("/_cat/indices/"):
            pattern = path.rsplit("/", 1)[1]
            return [{"index": name} for name in sorted(self.indices)
                    if fnmatch.fnmatchcase(name, pattern)]
        return super().request(method, path, body, params)


ORPHAN_IDS = ("KB0A1B2C3D4E5F", "KBFFFFFFFFFFFF")  # 1.0.9 ids whose rows a delete removed
# names an orphan sweep must never take: memory and jobs, the marker until its turn, other
# environments, and every look-alike of the per-KB shape
KEPT = (
    "launchpad-t1-memory", "launchpad-t1-jobs", "launchpad-t1-memory-kb-kb0a1b2c3d4e5f",
    "launchpad-t1-kb-memory", "launchpad-t1-kb-kb0a1b2c3d4e5", "launchpad-t1-kb-kb0a1b2c3d4e5f0",
    "launchpad-t1-kb-kb0a1b2c3d4e5f-memory", "launchpad-t1-kb-kbzzzzzzzzzzzz",
    "launchpad-t1-kb-kb0A1B2C3D4E5F", "launchpad-t10-kb-kb0a1b2c3d4e5f",
    "launchpad-kbx-kb-kb0a1b2c3d4e5f", "launchpad-kb-kb0a1b2c3d4e5f", "launchpad-kb-memory",
)


@pytest.fixture
def unlisted_storage(storage):
    """`storage` on a fake that answers `_cat/indices`, with the indices of two knowledge
    bases a 1.0.9 delete left (no ledger row names them) and every look-alike in `KEPT`."""
    s3, plain = storage
    os_ = CatOpenSearch()
    os_.indices, os_.bodies = plain.indices, plain.bodies
    for kb_id in ORPHAN_IDS:
        os_.ensure_index(naming.kb_index(kb_id), {})
        os_.put_doc(naming.kb_index(kb_id), "c1", {"kb_id": kb_id, "text": "a document chunk"})
    for name in KEPT:
        if name not in os_.indices:  # memory and jobs keep their own rows
            os_.ensure_index(name, {})
            os_.put_doc(name, "d1", {"text": "not a knowledge base's"})
    return s3, os_


def test_indices_no_ledger_row_names_are_deleted_by_their_exact_shape(old_ledger,
                                                                     unlisted_storage):
    s3, os_ = unlisted_storage
    assert kb_retirement.unlisted_kb_indices(os_) == sorted(
        [naming.kb_index(kb) for kb in ORPHAN_IDS])
    report = kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    assert report["retired"] == ["KBAAA", "KBBBB"] and report["swept"] is True
    assert report["unlisted"] == ["launchpad-t1-kb-kb0a1b2c3d4e5f",
                                  "launchpad-t1-kb-kbffffffffffff"]
    # everything else is where it was, documents included
    assert set(os_.indices) == {naming.memory_index(), naming.jobs_index(), *KEPT}
    assert list(os_.indices[naming.memory_index()]) == ["m1"]
    assert list(os_.indices[naming.jobs_index()]) == ["j-mem"]
    for name in KEPT:
        if name not in (naming.memory_index(), naming.jobs_index()):
            assert list(os_.indices[name]) == ["d1"], name
    # the marker is gone, so the next start lists nothing and deletes nothing
    listed = len([r for r in os_.requests if r["path"].startswith("/_cat/")])
    again = kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    assert again["unlisted"] == [] and again["swept"] is False
    assert len([r for r in os_.requests if r["path"].startswith("/_cat/")]) == listed


def test_a_failed_listing_keeps_the_marker_and_the_next_start_takes_them(old_ledger,
                                                                         unlisted_storage):
    s3, os_ = unlisted_storage
    real = os_.request

    def refuse_listing(method, path, body=None, params=None):
        if path.startswith("/_cat/"):
            raise OpenSearchError(503, "busy")
        return real(method, path, body, params)

    os_.request = refuse_listing
    report = kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    assert report["swept"] is False and report["failed"] == ["shared: OpenSearchError: HTTP 503"]
    assert naming.kb_docs_index() in os_.indices
    assert naming.kb_index(ORPHAN_IDS[0]) in os_.indices
    os_.request = real
    report = kb_retirement.retire_workspace(_ws(), s3=s3, opensearch=os_)
    assert report["swept"] is True and len(report["unlisted"]) == 2
    assert naming.kb_docs_index() not in os_.indices


def test_a_cleanup_job_closed_at_the_start_says_where_its_storage_goes():
    db = SessionLocal()
    try:
        db.add(Job(type="kb_cleanup", status="queued", workspace_id=DEFAULT_WORKSPACE_ID))
        db.commit()
    finally:
        db.close()
    kb_retirement.close_cleanup_jobs()
    db = SessionLocal()
    try:
        (job,) = db.query(Job).filter_by(type="kb_cleanup").all()
        assert job.status == "cancelled" and "startup sweep" in job.error
    finally:
        db.close()


def test_a_workspace_whose_clients_cannot_be_built_is_reported_and_the_next_one_runs(
    old_ledger, storage, monkeypatch,
):
    from tests.conftest import set_default_resources

    set_default_resources(SUBSTRATE)

    def clients(ws):
        raise RuntimeError("no credentials for this workspace")

    reports = kb_retirement.retire_storage(clients=clients)
    assert reports[0]["workspace"] == DEFAULT_WORKSPACE_ID
    (failed,) = reports[0]["failed"]
    assert failed.startswith("workspace: RuntimeError")
    assert reports[0]["retired"] == [] and reports[0]["swept"] is False
