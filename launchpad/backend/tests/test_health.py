"""`GET /api/health` — the liveness probe the console, nginx / NLB and host-update poll,
plus the deployed build: `build: {sha, short, built_at, source}` read
from `LAUNCHPAD_BUILD_SHA`, `data/build-info.json` (host-update step 7) or the dist stamp
`frontend/dist/.launchpad-build` — every key null when none exists, so the shape is stable.

Those four are what the PROCESS was started on: read once when the app is built, never
again (the files move on at the next host update, and an update that does not restart the
backend must not make the old process report the new commit). `dist_sha` alone is read per
request: it names the bundle nginx serves from disk right now."""

import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import build_info as bi

SHA = "1b2c3d4e7f3e4c21b9d0e5f6a7b8c9d0e1f2a3b4"
BUILD_KEYS = {"sha", "short", "built_at", "source", "dist_sha"}


def test_health_returns_ok(client):
    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["version"]
    assert body["region"]
    assert set(body["build"]) == BUILD_KEYS  # additive, always present


def test_health_names_the_environment_the_backend_is(client):
    """The scripts that drive a backend over HTTP compare this with the environment they
    were told to work on before they change anything (`backend/scripts/_env_guard.py`)."""
    from app.core.config import get_settings

    body = client.get("/api/health").json()
    assert body["env_name"] == get_settings().env_name == "t1"


@pytest.fixture
def stamps(tmp_path, monkeypatch):
    """Point the three origins at a scratch dir (none exists yet) and clear the env."""
    monkeypatch.delenv("LAUNCHPAD_BUILD_SHA", raising=False)
    monkeypatch.delenv("LAUNCHPAD_BUILD_AT", raising=False)
    info = tmp_path / "data" / "build-info.json"
    stamp = tmp_path / "dist" / ".launchpad-build"
    monkeypatch.setattr(bi, "BUILD_INFO_FILE", info)
    monkeypatch.setattr(bi, "DIST_STAMP", stamp)
    return info, stamp


def _start() -> TestClient:
    """A backend process starting now: it reads its build stamp here, once."""
    return TestClient(create_app())


def _build(backend: TestClient | None = None) -> dict:
    """The `build` block of a backend started now — or of one that is already running."""
    return (backend or _start()).get("/api/health").json()["build"]


def test_without_any_stamp_every_build_key_is_null(stamps):
    assert _build() == {"sha": None, "short": None, "built_at": None, "source": None,
                              "dist_sha": None}


def test_the_build_info_file_written_by_host_update_is_served(stamps):
    info, _stamp = stamps
    info.parent.mkdir(parents=True)
    info.write_text(json.dumps({"sha": SHA, "built_at": "2026-10-17T18:40:00Z",
                                "branch": "release/stable", "dist_built_from": SHA}))
    assert _build() == {"sha": SHA, "short": SHA[:8],
                              "built_at": "2026-10-18T02:40:00+08:00",
                              "source": "file", "dist_sha": SHA}  # the shas untouched


def test_a_dist_stamp_alone_answers_with_its_mtime(stamps):
    _info, stamp = stamps
    stamp.parent.mkdir(parents=True)
    stamp.write_text(SHA + "\n")  # host-update writes the sha + newline
    build = _build()
    assert build["sha"] == SHA and build["short"] == SHA[:8] and build["source"] == "dist_stamp"
    assert build["built_at"] and build["built_at"].endswith("+08:00")


def test_the_env_override_wins_over_the_files(stamps, monkeypatch):
    info, stamp = stamps
    info.parent.mkdir(parents=True)
    info.write_text(json.dumps({"sha": "b" * 40, "built_at": "x"}))
    monkeypatch.setenv("LAUNCHPAD_BUILD_SHA", SHA.upper())  # normalised to lower-case
    monkeypatch.setenv("LAUNCHPAD_BUILD_AT", "2026-10-17T19:00:00Z")
    assert _build() == {"sha": SHA, "short": SHA[:8],
                              "built_at": "2026-10-18T03:00:00+08:00",
                              "source": "env", "dist_sha": None}


@pytest.mark.parametrize("content", ["", "not json", "{}", json.dumps({"sha": "not-a-sha"}),
                                     json.dumps(["a"]), json.dumps({"sha": "abc"})])
def test_a_malformed_or_sha_less_file_falls_through_to_the_dist_stamp(stamps, content):
    info, stamp = stamps
    info.parent.mkdir(parents=True)
    info.write_text(content)
    assert _build()["source"] is None  # nothing else exists either
    stamp.parent.mkdir(parents=True)
    stamp.write_text("deadbeef")  # the shortest sha the stamp reader accepts
    assert _build()["sha"] == "deadbeef" and _build()["source"] == "dist_stamp"


def test_a_garbage_env_sha_is_ignored_not_served(stamps, monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_BUILD_SHA", "$(whoami)")
    assert _build()["sha"] is None


# `dist_sha` is the commit the SERVED console bundle was built from — what an open
# tab compares its own build sha with to offer a reload. It is NOT `sha` (the commit the host
# runs): host-update keeps dist/ when frontend/ did not change, so after a backend-only update
# `sha` moves and the bundle does not — comparing with `sha` would nag forever and a reload
# would not clear it.
OLD = "c" * 40


def test_dist_sha_is_the_commit_the_kept_dist_was_built_from(stamps):
    info, stamp = stamps
    info.parent.mkdir(parents=True)
    info.write_text(json.dumps({"sha": SHA, "built_at": "x", "dist_built_from": OLD}))
    stamp.parent.mkdir(parents=True)
    stamp.write_text(OLD + "\n")
    build = _build()
    assert (build["sha"], build["dist_sha"]) == (SHA, OLD)


def test_the_dist_stamp_wins_over_the_recorded_dist_built_from(stamps):
    # the stamp is what dist/ on disk was built from (rewritten by every build); the file
    # is the last update's record of it
    info, stamp = stamps
    info.parent.mkdir(parents=True)
    info.write_text(json.dumps({"sha": SHA, "dist_built_from": OLD}))
    stamp.parent.mkdir(parents=True)
    stamp.write_text(SHA + "\n")
    assert _build()["dist_sha"] == SHA


def test_without_a_stamp_dist_sha_falls_back_to_dist_built_from(stamps):
    info, _stamp = stamps
    info.parent.mkdir(parents=True)
    info.write_text(json.dumps({"sha": SHA, "dist_built_from": OLD}))
    assert _build()["dist_sha"] == OLD
    info.write_text(json.dumps({"sha": SHA, "dist_built_from": "$(id)"}))
    assert _build()["dist_sha"] is None  # a garbage value is never served


def test_the_env_override_does_not_name_the_served_bundle(stamps, monkeypatch):
    _info, stamp = stamps
    monkeypatch.setenv("LAUNCHPAD_BUILD_SHA", SHA)
    assert _build()["dist_sha"] is None
    stamp.parent.mkdir(parents=True)
    stamp.write_text(OLD)
    assert _build()["dist_sha"] == OLD


# The build a process reports is the one it was STARTED on. host-update.sh rewrites
# data/build-info.json on every update, also on one that ends without restarting the backend
# (--no-restart, a job in flight, a COA-only update): read per request, the old process would
# then answer with the new commit and nobody could tell from the console that it still runs
# the old code.
NEW = "d" * 40


def _info(path, sha: str, built_at: str, dist: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sha": sha, "built_at": built_at,
                                "dist_built_from": dist or sha}))


def test_a_running_backend_keeps_reporting_the_build_it_was_started_on(stamps):
    info, _stamp = stamps
    _info(info, SHA, "2026-10-17T18:40:00Z")
    backend = _start()
    started = _build(backend)
    assert (started["sha"], started["short"], started["source"]) == (SHA, SHA[:8], "file")
    # an update moved the checkout and rewrote the file; this process was not restarted
    _info(info, NEW, "2026-12-01T10:00:00Z")
    now = _build(backend)
    assert {k: now[k] for k in ("sha", "short", "built_at", "source")} == \
        {k: started[k] for k in ("sha", "short", "built_at", "source")}
    # the restarted backend is the one that reports the new commit
    assert _build()["sha"] == NEW


def test_a_backend_started_without_a_stamp_does_not_pick_one_up_later(stamps):
    info, stamp = stamps
    backend = _start()
    _info(info, NEW, "2026-12-01T10:00:00Z")
    stamp.parent.mkdir(parents=True)
    stamp.write_text(NEW + "\n")
    build = _build(backend)
    assert (build["sha"], build["short"], build["built_at"], build["source"]) == \
        (None, None, None, None)


def test_a_running_backend_ignores_a_later_env_override(stamps, monkeypatch):
    info, _stamp = stamps
    _info(info, SHA, "2026-10-17T18:40:00Z")
    backend = _start()
    monkeypatch.setenv("LAUNCHPAD_BUILD_SHA", NEW)
    assert (_build(backend)["sha"], _build(backend)["source"]) == (SHA, "file")


def test_dist_sha_follows_the_bundle_on_disk_while_the_backend_keeps_running(stamps):
    """What nginx serves NOW: a rebuilt dist/ is offered to open tabs
    without a backend restart, and the commit the process runs stays the one it started on."""
    info, stamp = stamps
    _info(info, SHA, "2026-10-17T18:40:00Z", dist=OLD)
    stamp.parent.mkdir(parents=True)
    stamp.write_text(OLD + "\n")
    backend = _start()
    assert (_build(backend)["sha"], _build(backend)["dist_sha"]) == (SHA, OLD)
    stamp.write_text(NEW + "\n")                        # dist/ rebuilt
    assert (_build(backend)["sha"], _build(backend)["dist_sha"]) == (SHA, NEW)
    stamp.unlink()                                       # no stamp: the file's record of it
    _info(info, NEW, "2026-12-01T10:00:00Z", dist=SHA)
    assert (_build(backend)["sha"], _build(backend)["dist_sha"]) == (SHA, SHA)
