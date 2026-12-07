"""The upgrade step for what a worker older than 1.1.0 filed under the fixed actors
``launchpad-eval`` / ``launchpad-experiment-traffic`` (``services/replay_memory_retired``,
called by ``bootstrap.run_bootstrap``): every bootstrap LISTS it — counts and names, no
content — and deletes only in the one run whose environment says
``LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete`` exactly; exact names only, per workspace and
managed store, refused for a name an account has, repeatable, never a reason for the
bootstrap to fail."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import ManagedMemory, User, Workspace
from app.services import aws_clients, replay_memory_retired, s3_sweep
from app.services import bootstrap as bs
from app.services import opensearch_http as core
from app.services.strands_eval import replay_partition
from tests import accounts
from tests.conftest import ws_ctx
from tests.memory_fakes import FakeOpenSearch, FakeS3

STORE, TEAM_STORE, FOREIGN_STORE = "launchpad_memory-default", "launchpad_memory-team", "x-store"
BUCKET = "mem-bucket"
SUBSTRATE = {"memory_id": STORE, "memory_bucket": BUCKET, "memory_prefix": "memory",
             "memory_os_endpoint": "search-mem.example", "artifacts_bucket": "artifacts"}
WS = ws_ctx(dict(SUBSTRATE), id=DEFAULT_WORKSPACE_ID)
INDEX, JOBS = core.memory_index("t1"), core.jobs_index("t1")
EVAL, TRAFFIC = replay_memory_retired.RETIRED_ACTORS
AGENT = "a" * 32
REPLAY = replay_partition.replay_actor(AGENT, "run-1", "s" * 40)
# what must survive: names that merely start with, end with or contain a retired one
KEPT = [
    "launchpad-eval-2", "launchpad-evaluation", "my-launchpad-eval", "launchpad-eva",
    "LAUNCHPAD-EVAL", "launchpad-experiment-traffic-old", "default", "ada",
    f"{AGENT}__launchpad-eval", f"{AGENT}__ada", REPLAY,
]


class World:
    def __init__(self, monkeypatch) -> None:
        self.s3, self.os = FakeS3(), FakeOpenSearch()
        self.os.ensure_index(INDEX, core.memory_index_body())
        self.os.ensure_index(JOBS, core.jobs_index_body())
        self.asked: list[str] = []
        self._n = 0
        self.fetched: list[str] = []      # objects whose content was read
        self.queries: list[dict] = []     # search bodies
        get_object, search = self.s3.get_object, self.os.search
        monkeypatch.setattr(self.s3, "get_object", lambda **kw: (
            self.fetched.append(kw["Key"]), get_object(**kw))[1])
        monkeypatch.setattr(self.os, "search", lambda index, body: (
            self.queries.append(body), search(index, body))[1])

        def client(service, ctx, cache_token=None, **cfg):
            self.asked.append(service)
            assert service == "s3", f"unexpected client: {service}"
            return self.s3

        monkeypatch.setattr(aws_clients, "client", client)
        monkeypatch.setattr(aws_clients, "opensearch_http", lambda *_a, **_k: self.os)

    def leave(self, actor: str, store: str = STORE, *, sessions: int = 2) -> None:
        """What a replayed (or any) conversation leaves under ``actor`` in ``store``."""
        for n in range(sessions):
            sid = f"{n:040x}"
            base = f"memory/{store}/{actor}/session_{sid}"
            self.s3.put_object(Bucket=BUCKET, Key=f"{base}/events/2026-11-30T00-00-00_e{n}.json",
                               Body=b"{}")
            self.s3.put_object(Bucket=BUCKET, Key=f"{base}/session.json", Body=b"{}")
            self._n += 1
            self.os.put_doc(INDEX, f"rec-{self._n}", {
                "store_id": store, "actor_id": actor, "namespace": f"/facts/{actor}",
                "strategy": "semantic", "session_id": sid, "text": "a fact",
                "created_at": datetime.now(UTC).isoformat()})
            self.os.put_doc(JOBS, f"job-{self._n}", {
                "job_id": f"job-{self._n}", "kind": "memory_extract", "store_id": store,
                "actor_id": actor, "session_id": sid, "status": "COMPLETED"})
        self._n += 1
        self.os.put_doc(INDEX, f"sum-{self._n}", {
            "store_id": store, "actor_id": actor, "namespace": f"/summaries/{actor}/s",
            "strategy": "summarization", "text": "a summary",
            "created_at": datetime.now(UTC).isoformat()})

    def count(self, actor: str, store: str = STORE) -> tuple[int, int, int]:
        """(S3 objects, long-term records, extraction-job rows) of exactly ``actor``."""
        return (
            sum(1 for (_b, key) in self.s3.objects if key.startswith(f"memory/{store}/{actor}/")),
            sum(1 for d in self.os.indices[INDEX].values()
                if d.get("actor_id") == actor and d.get("store_id") == store),
            sum(1 for d in self.os.indices[JOBS].values()
                if d.get("actor_id") == actor and d.get("store_id") == store),
        )


@pytest.fixture
def world(client, monkeypatch):
    return World(monkeypatch)


@pytest.fixture
def team_store():
    db = SessionLocal()
    db.add(ManagedMemory(workspace_id=DEFAULT_WORKSPACE_ID, memory_id=TEAM_STORE))
    db.commit()
    db.close()
    yield TEAM_STORE
    db = SessionLocal()
    db.query(ManagedMemory).filter(ManagedMemory.memory_id == TEAM_STORE).delete()
    db.commit()
    db.close()


ZERO = {"objects": 0, "records": 0, "extraction_jobs": 0}
SWITCH = replay_memory_retired.SWITCH_ENV


def _retire(workspaces=(WS,), *, delete: bool = False) -> tuple[dict[str, Any], list[str]]:
    lines: list[str] = []
    return replay_memory_retired.retire(list(workspaces), lines.append, delete=delete), lines


def _holds(name: str, store: str, objects: int, sessions: int, records: int, rows: int) -> str:
    return (f"shared replay partition {name} (workspace default, store {store}) holds "
            f"{objects} object(s) in {sessions} session(s) under "
            f"s3://{BUCKET}/memory/{store}/{name}/ (turn events and session snapshots), "
            f"{records} long-term record(s), {rows} extraction-job row(s)")


def test_the_two_names_are_matched_exactly():
    assert replay_memory_retired.RETIRED_ACTORS == ("launchpad-eval",
                                                    "launchpad-experiment-traffic")
    for fn in (replay_memory_retired._delete_one, replay_memory_retired._count_one):
        source = inspect.getsource(fn)
        assert '{"term": {"actor_id": actor}}' in source and '"prefix"' not in source
        assert 'f"{sub.prefix}/{store}/{actor}/"' in source  # the directory, with its slash
        assert "wildcard" not in source and "regexp" not in source


# ─── listing: the default ────────────────────────────────────────────────────────────
def test_by_default_it_lists_what_is_there_and_deletes_nothing(world, team_store):
    world.leave(EVAL, sessions=9)          # nine sessions' leftovers
    world.leave(TRAFFIC, sessions=1)
    world.leave(EVAL, TEAM_STORE)          # a store an agent pinned
    world.leave(EVAL, FOREIGN_STORE)       # a store this workspace does not manage
    for actor in KEPT:
        world.leave(actor)
    objects, records, jobs = dict(world.s3.objects), dict(world.os.indices[INDEX]), dict(
        world.os.indices[JOBS])

    summary, lines = _retire()

    assert (dict(world.s3.objects), dict(world.os.indices[INDEX]),
            dict(world.os.indices[JOBS])) == (objects, records, jobs)
    assert world.count(EVAL) == (18, 10, 9)
    assert lines == [
        _holds("launchpad-eval", STORE, 18, 9, 10, 9)
        + " — would be deleted; nothing is deleted by this run",
        _holds("launchpad-experiment-traffic", STORE, 2, 1, 2, 1)
        + " — would be deleted; nothing is deleted by this run",
        _holds("launchpad-eval", TEAM_STORE, 4, 2, 3, 2)
        + " — would be deleted; nothing is deleted by this run",
        "shared replay partitions: 24 object(s), 15 long-term record(s) and 12 "
        "extraction-job row(s) listed above; NOTHING was deleted. To delete exactly these, "
        "run the bootstrap once with LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete in its "
        "environment",
    ]
    assert summary["mode"] == "list" and summary["deleted"] == ZERO
    assert summary["found"] == {"objects": 24, "records": 15, "extraction_jobs": 12}
    assert [(p["store"], p["actor"], p["objects"], p["sessions"], p["records"],
             p["extraction_jobs"]) for p in summary["partitions"]] == [
        (STORE, EVAL, 18, 9, 10, 9), (STORE, TRAFFIC, 2, 1, 2, 1), (TEAM_STORE, EVAL, 4, 2, 3, 2)]
    assert summary["partitions"][0]["s3_prefix"] == f"s3://{BUCKET}/memory/{STORE}/{EVAL}/"
    assert (summary["refused"], summary["failed"], summary["skipped"]) == ({}, [], [])


def test_the_listing_reads_no_content(world):
    """Counts and names: no object is fetched, and no query returns a document."""
    world.leave(EVAL, sessions=3)
    _retire()
    assert world.fetched == []
    assert world.queries and all(q["size"] == 0 for q in world.queries)
    lines = "\n".join(_retire()[1])
    assert "a fact" not in lines and "a summary" not in lines


def test_with_nothing_there_every_run_prints_one_line(world):
    world.leave("ada")
    for delete in (False, True):
        summary, lines = _retire(delete=delete)
        assert lines == ["shared replay partitions: nothing to delete"]
        assert summary["found"] == summary["deleted"] == ZERO and summary["partitions"] == []
    assert world.count("ada") == (4, 3, 2)


def test_listing_again_and_again_changes_nothing(world):
    world.leave(EVAL)
    first = _retire()
    assert _retire() == first == _retire()
    assert world.count(EVAL) == (4, 3, 2)


# ─── deleting: only when told to ─────────────────────────────────────────────────────
def test_told_to_it_prints_the_list_then_deletes_exactly_that_and_says_how_much(world,
                                                                               team_store):
    world.leave(EVAL, sessions=9)
    world.leave(TRAFFIC, sessions=1)
    world.leave(EVAL, TEAM_STORE)
    world.leave(EVAL, FOREIGN_STORE)
    for actor in KEPT:
        world.leave(actor)
    kept_before = {actor: world.count(actor) for actor in KEPT}

    summary, lines = _retire(delete=True)

    assert world.count(EVAL) == world.count(TRAFFIC) == world.count(EVAL, TEAM_STORE) == (0, 0, 0)
    assert {actor: world.count(actor) for actor in KEPT} == kept_before
    assert world.count(EVAL, FOREIGN_STORE) == (4, 3, 2)
    assert summary["mode"] == "delete"
    assert summary["found"] == summary["deleted"] == {
        "objects": 18 + 2 + 4, "records": 10 + 2 + 3, "extraction_jobs": 9 + 1 + 2}
    assert (summary["refused"], summary["failed"], summary["skipped"]) == ({}, [], [])
    # per partition: what it holds first, then what was actually deleted; then the total
    assert lines == [
        _holds("launchpad-eval", STORE, 18, 9, 10, 9) + " — deleting",
        f"shared replay partition launchpad-eval (workspace default, store {STORE}): deleted "
        "18 object(s), 10 long-term record(s), 9 extraction-job row(s)",
        _holds("launchpad-experiment-traffic", STORE, 2, 1, 2, 1) + " — deleting",
        f"shared replay partition launchpad-experiment-traffic (workspace default, store "
        f"{STORE}): deleted 2 object(s), 2 long-term record(s), 1 extraction-job row(s)",
        _holds("launchpad-eval", TEAM_STORE, 4, 2, 3, 2) + " — deleting",
        f"shared replay partition launchpad-eval (workspace default, store {TEAM_STORE}): "
        "deleted 4 object(s), 3 long-term record(s), 2 extraction-job row(s)",
        "shared replay partitions: deleted 24 object(s), 15 long-term record(s) and 12 "
        "extraction-job row(s) in all",
    ]
    assert world.fetched == []
    deletes = [r for r in world.os.requests if r["path"].endswith("/_delete_by_query")]
    assert len(deletes) == 6  # three partitions, two indexes each
    assert all(r["params"] == {"refresh": "true", "conflicts": "proceed"} for r in deletes)
    assert all({"term": {"actor_id": name}} in r["body"]["query"]["bool"]["filter"]
               for r, name in zip(deletes, [EVAL, EVAL, TRAFFIC, TRAFFIC, EVAL, EVAL],
                                  strict=True))


def test_a_second_deleting_run_finds_nothing_and_changes_nothing(world):
    world.leave(EVAL)
    world.leave("ada")
    _retire(delete=True)
    objects, records, jobs = dict(world.s3.objects), dict(world.os.indices[INDEX]), dict(
        world.os.indices[JOBS])
    for delete in (True, False, True):
        summary, lines = _retire(delete=delete)
        assert summary["deleted"] == ZERO
        assert lines == ["shared replay partitions: nothing to delete"]
    assert (dict(world.s3.objects), dict(world.os.indices[INDEX]),
            dict(world.os.indices[JOBS])) == (objects, records, jobs)
    assert world.count("ada") == (4, 3, 2)


def test_what_a_late_replay_of_the_previous_worker_filed_shows_in_the_next_listing(world):
    world.leave(EVAL)
    _retire(delete=True)
    world.leave(EVAL, sessions=1)  # a replay that was still running during the update
    summary, _lines = _retire()
    assert summary["found"] == {"objects": 2, "records": 2, "extraction_jobs": 1}
    assert world.count(EVAL) == (2, 2, 1)
    assert _retire(delete=True)[0]["deleted"] == {"objects": 2, "records": 2,
                                                  "extraction_jobs": 1}


def test_only_an_explicit_true_deletes(world):
    """`retire` itself: called without the keyword it lists, and so it does for a value
    that is merely truthy — the switch's own word, a number."""
    world.leave(EVAL)
    assert replay_memory_retired.retire([WS], lambda _line: None)["mode"] == "list"
    for not_true in ("delete", 1, "true", [True]):
        got = replay_memory_retired.retire([WS], lambda _line: None, delete=not_true)
        assert got["mode"] == "list" and got["deleted"] == ZERO
    assert world.count(EVAL) == (4, 3, 2)
    assert replay_memory_retired.retire([WS], lambda _line: None, delete=True)["deleted"] == {
        "objects": 4, "records": 3, "extraction_jobs": 2}


# ─── the switch ──────────────────────────────────────────────────────────────────────
NOT_DELETE = ["", "Delete", "DELETE", " delete", "delete ", "delete\n", "deleted", "del",
              "yes", "true", "1", "on", "list", "'delete'"]


def test_the_switch_is_one_exact_value():
    lines: list[str] = []
    assert replay_memory_retired.SWITCH_ENV == "LAUNCHPAD_RETIRE_REPLAY_PARTITIONS"
    assert replay_memory_retired.delete_requested({SWITCH: "delete"}, lines.append) is True
    assert replay_memory_retired.delete_requested({}, lines.append) is False
    assert replay_memory_retired.delete_requested({SWITCH: ""}, lines.append) is False
    assert lines == []  # unset / empty: the default, said by the listing itself
    for value in NOT_DELETE[1:]:
        said: list[str] = []
        assert replay_memory_retired.delete_requested({SWITCH: value}, said.append) is False
        assert said == [f"shared replay partitions: {SWITCH}={value!r} is not 'delete' — "
                        "listing only, nothing is deleted"]
    # another variable that says delete is not the switch
    assert replay_memory_retired.delete_requested(
        {"RETIRE_REPLAY_PARTITIONS": "delete", SWITCH.lower(): "delete"}, lines.append) is False


@pytest.mark.parametrize("value", [None, *NOT_DELETE])
def test_a_bootstrap_without_the_exact_switch_deletes_nothing(world, value):
    world.leave(EVAL)
    lines: list[str] = []
    environ = {} if value is None else {SWITCH: value}
    summary = bs.retire_shared_replay_partitions(WS, lines.append, environ=environ)
    assert world.count(EVAL) == (4, 3, 2)
    assert summary["mode"] == "list" and summary["deleted"] == ZERO
    assert summary["found"] == {"objects": 4, "records": 3, "extraction_jobs": 2}
    assert "NOTHING was deleted" in lines[-1]


def test_a_bootstrap_with_the_exact_switch_deletes(world):
    world.leave(EVAL)
    lines: list[str] = []
    summary = bs.retire_shared_replay_partitions(WS, lines.append, environ={SWITCH: "delete"})
    assert world.count(EVAL) == (0, 0, 0)
    assert summary["mode"] == "delete"
    assert summary["deleted"] == {"objects": 4, "records": 3, "extraction_jobs": 2}
    assert lines[0].endswith(" — deleting") and "deleted 4 object(s)" in lines[1]


def test_the_switch_is_read_from_the_environment_of_the_run_and_nowhere_else(world,
                                                                            monkeypatch):
    """Not a setting: no yaml key, no console override and no `LAUNCHPAD_…` settings field
    can leave it on. `run_bootstrap` passes nothing, so it is this process's environment."""
    from app.core.config import Settings

    assert not [name for name in Settings.model_fields if "retire" in name]
    call = inspect.getsource(bs.run_bootstrap)
    start = call.index("retire_shared_replay_partitions(")
    assert "environ" not in call[start:call.index("\n    )\n", start)]
    world.leave(EVAL)
    monkeypatch.delenv(SWITCH, raising=False)
    assert bs.retire_shared_replay_partitions(WS, lambda _l: None)["mode"] == "list"
    assert world.count(EVAL) == (4, 3, 2)
    monkeypatch.setenv(SWITCH, "delete")
    assert bs.retire_shared_replay_partitions(WS, lambda _l: None)["mode"] == "delete"
    assert world.count(EVAL) == (0, 0, 0)


def test_host_update_hands_its_own_environment_to_the_bootstrap_step():
    """How the switch reaches step 10 without a new parameter: `host-update.sh` runs the
    bootstrap through `as_owner_env`, which keeps the caller's environment (`runuser -m`),
    so `LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete host-update.sh …` deletes in that run and
    a plain run lists. The script names the variable in one place only — the refusal of an
    env file that sets it — and never assigns, exports or unsets it."""
    script = (Path(__file__).resolve().parents[2] / "scripts" / "host-update.sh").read_text(
        encoding="utf-8")
    assert ('(cd backend && as_owner_env "$UV" run --frozen python ../scripts/bootstrap.py '
            "--skip-cdk)") in script
    helper = script[script.index("as_owner_env() {"):]
    helper = helper[:helper.index("\n}\n")]
    assert 'runuser -u "$OWNER" -m -- "$@"' in helper and 'then "$@"' in helper
    assert "env -i" not in script
    code = [line for line in script.splitlines()
            if SWITCH in line and not line.lstrip().startswith("#")]
    assert len(code) == 2 and "grep -Eq" in code[0] and code[1].lstrip().startswith("die ")
    # ... and that refusal comes before the file is loaded
    assert script.index(code[0]) < script.index('  . "$ENV_FILE"')


# ─── refusals and failures ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("username", ["launchpad-eval", "Launchpad-Eval"])
def test_a_name_an_account_has_is_never_deleted_and_said(world, username):
    """The memory pages show a person the unscoped partition named like them: with such an
    account the partition cannot be told from theirs by name — whatever the switch says."""
    user_id = accounts.first_sign_in(username)
    try:
        world.leave(EVAL)
        world.leave(TRAFFIC)
        summary, lines = _retire(delete=True)
        assert world.count(EVAL) == (4, 3, 2)          # untouched
        assert world.count(TRAFFIC) == (0, 0, 0)       # the other name is not affected
        assert summary["refused"] == {EVAL: f"account {username} (users.id {user_id})"}
        assert summary["deleted"] == {"objects": 4, "records": 3, "extraction_jobs": 2}
        assert lines[0] == (
            _holds("launchpad-eval", STORE, 4, 2, 3, 2)
            + f" — NOT to be deleted: account {username} (users.id {user_id}) has this name, "
            "and a person's own unscoped partition is the one named like them; it cannot be "
            "told from the replays' by name. Decide by hand")
        # the listing says the same, and does not offer to delete it
        _summary, listing = _retire()
        assert listing[0] == lines[0]
    finally:
        db = SessionLocal()
        db.query(User).filter(User.id == user_id).delete()
        db.commit()
        db.close()
    # the account gone, the next deleting run takes it
    assert _retire(delete=True)[0]["deleted"] == {"objects": 4, "records": 3,
                                                  "extraction_jobs": 2}


def test_an_account_with_the_name_and_an_empty_partition_is_not_mentioned(world):
    user_id = accounts.first_sign_in("launchpad-eval")
    try:
        summary, lines = _retire()
        assert lines == ["shared replay partitions: nothing to delete"]
        assert list(summary["refused"]) == [EVAL]
    finally:
        db = SessionLocal()
        db.query(User).filter(User.id == user_id).delete()
        db.commit()
        db.close()


def test_the_builtin_administrators_name_counts_as_an_account(world, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", TRAFFIC)
    get_settings.cache_clear()
    try:
        world.leave(TRAFFIC)
        summary, _lines = _retire(delete=True)
        assert summary["refused"] == {TRAFFIC: "the built-in administrator"}
        assert world.count(TRAFFIC) == (4, 3, 2)
    finally:
        monkeypatch.delenv("LAUNCHPAD_AUTH_USERNAME")
        get_settings.cache_clear()


def test_accounts_that_cannot_be_read_touch_nothing(world, monkeypatch):
    world.leave(EVAL)

    def boom(_names):
        raise RuntimeError("ledger locked")

    monkeypatch.setattr(replay_memory_retired, "accounts_named", boom)
    summary, lines = _retire(delete=True)
    assert world.count(EVAL) == (4, 3, 2) and world.asked == []
    assert summary["failed"] == ["accounts"]
    assert lines == ["shared replay partitions: not listed and nothing deleted — the accounts "
                     "could not be read (RuntimeError); run the bootstrap again"]


def test_a_store_that_cannot_be_reached_is_reported_and_the_rest_goes_on(world, monkeypatch,
                                                                        team_store):
    world.leave(EVAL)
    world.leave(EVAL, TEAM_STORE)
    real = s3_sweep.delete_prefix

    def flaky(s3, bucket, prefix):
        if f"/{STORE}/" in prefix:
            raise RuntimeError("AccessDenied")
        return real(s3, bucket, prefix)

    monkeypatch.setattr(s3_sweep, "delete_prefix", flaky)
    summary, lines = _retire(delete=True)
    assert world.count(EVAL) == (4, 3, 2) and world.count(EVAL, TEAM_STORE) == (0, 0, 0)
    assert summary["failed"] == [f"launchpad-eval (workspace default, store {STORE})"]
    assert [line for line in lines if "NOT" in line] == [
        f"shared replay partition launchpad-eval (workspace default, store {STORE}) NOT fully "
        "deleted (RuntimeError) — run the bootstrap again"]


def test_a_partition_that_cannot_be_counted_is_not_deleted(world, monkeypatch):
    world.leave(EVAL)
    world.leave(TRAFFIC)
    real = replay_memory_retired._count_one

    def flaky(workspace, sub, search, store, actor):
        if actor == EVAL:
            raise RuntimeError("search timed out")
        return real(workspace, sub, search, store, actor)

    monkeypatch.setattr(replay_memory_retired, "_count_one", flaky)
    summary, lines = _retire(delete=True)
    assert world.count(EVAL) == (4, 3, 2) and world.count(TRAFFIC) == (0, 0, 0)
    assert summary["failed"] == [f"launchpad-eval (workspace default, store {STORE})"]
    assert lines[0] == (
        f"shared replay partition launchpad-eval (workspace default, store {STORE}): could not "
        "be listed (RuntimeError) — nothing deleted; run the bootstrap again")


def test_a_workspace_whose_stores_cannot_be_read_is_reported_and_the_rest_goes_on(
        world, monkeypatch):
    world.leave(EVAL)
    real = replay_memory_retired._stores

    def flaky(workspace):
        if workspace.id == "ws-down":
            raise RuntimeError("ledger locked")
        return real(workspace)

    monkeypatch.setattr(replay_memory_retired, "_stores", flaky)
    down = ws_ctx({**SUBSTRATE, "memory_id": STORE}, id="ws-down")
    summary, lines = _retire([down, WS])
    assert summary["failed"] == ["ws-down"]
    assert lines[0] == ("shared replay partitions of workspace ws-down: not listed and nothing "
                        "deleted (RuntimeError) — run the bootstrap again")
    assert any("workspace default" in line and "would be deleted" in line for line in lines)


def test_a_workspace_without_memory_is_skipped(world):
    bare = ws_ctx({}, id="ws-bare")
    summary, lines = _retire([bare, WS])
    assert summary["skipped"] == ["ws-bare"]
    assert lines == ["shared replay partitions: nothing to delete"]


def test_the_bootstrap_step_covers_every_workspace_row(world, monkeypatch):
    db = SessionLocal()
    db.add(Workspace(id="ws-two", name="two", account_id="222233334444", region="cn-north-1",
                     resources={**SUBSTRATE, "memory_id": "launchpad_memory-ws-two"}))
    db.commit()
    db.close()
    try:
        world.leave(EVAL)
        world.leave(EVAL, "launchpad_memory-ws-two")
        lines: list[str] = []
        listed = bs.retire_shared_replay_partitions(WS, lines.append, environ={})
        assert listed["found"] == {"objects": 8, "records": 6, "extraction_jobs": 4}
        assert any("workspace ws-two, store launchpad_memory-ws-two" in line for line in lines)
        summary = bs.retire_shared_replay_partitions(WS, lines.append,
                                                     environ={SWITCH: "delete"})
        assert world.count(EVAL) == world.count(EVAL, "launchpad_memory-ws-two") == (0, 0, 0)
        assert summary["deleted"] == {"objects": 8, "records": 6, "extraction_jobs": 4}
    finally:
        db = SessionLocal()
        db.query(Workspace).filter(Workspace.id == "ws-two").delete()
        db.commit()
        db.close()


def test_the_bootstrap_step_says_when_only_the_hubs_workspace_is_covered(world, monkeypatch):
    def boom(_workspace_id):
        raise RuntimeError("no such workspace")

    monkeypatch.setattr("app.services.workspace.context_for_workspace", boom)
    db = SessionLocal()
    db.add(Workspace(id="ws-two", name="two", account_id="222233334444", region="cn-north-1",
                     resources={}))
    db.commit()
    db.close()
    try:
        lines: list[str] = []
        bs.retire_shared_replay_partitions(WS, lines.append, environ={})
        assert lines == [
            "shared replay partitions: the other workspaces could not be read (RuntimeError) "
            f"— only {WS.id} is covered by this run",
            "shared replay partitions: nothing to delete"]
    finally:
        db = SessionLocal()
        db.query(Workspace).filter(Workspace.id == "ws-two").delete()
        db.commit()
        db.close()


def test_run_bootstrap_runs_the_step_after_the_worker_of_this_release_is_in_place():
    """The worker stage republishes the worker synchronously; an older
    worker could otherwise file more turns after a delete."""
    source = inspect.getsource(bs.run_bootstrap)
    worker = source.index("ensure_eval_worker(config")
    retire = source.index("retire_shared_replay_partitions(")
    assert worker < retire
    assert '"retired_replay_partitions": retired_replays' in source
