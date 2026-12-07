"""Which commit this backend runs, and which one the served console was built from.

``GET /api/health`` carries ``build: {sha, short, built_at, source}`` so an operator — or a
demo video's ``recorded_version`` check — can read the build sha off the console instead of
ssh-ing to the host. Those four say what THIS PROCESS was started on: :func:`started_build`
reads them once, when the app is built (``app.main.create_app``), and the route serves that
answer for the life of the process. ``scripts/host-update.sh`` rewrites
``data/build-info.json`` on every update, also on one that ends without restarting the
backend (``--no-restart``, a job in flight, an update that only changed COA): read per
request, the old process would report the new commit while still running the old code.
The information comes, in order, from:

1. ``LAUNCHPAD_BUILD_SHA`` (+ optional ``LAUNCHPAD_BUILD_AT``) in the environment — a
   container / CI override;
2. ``data/build-info.json`` ``{"sha", "built_at", …}`` — written by ``scripts/host-update.sh``
   step 7 on every update (the commit the host was fast-forwarded to, and when);
3. ``frontend/dist/.launchpad-build`` — the dist stamp every build writes (the
   commit ``dist/`` was built from); ``built_at`` is then the stamp's mtime;
4. nothing: every key is null (a dev checkout that never built the console).

``dist_sha`` is a different fact: the commit the SERVED console bundle was built
from — the dist stamp, else ``dist_built_from`` in ``data/build-info.json``, else null (never
the env / HEAD sha). An open tab compares it with the sha its bundle was built with to offer
a reload; ``sha`` is not that, since host-update keeps ``dist/`` when ``frontend/`` did not
change and ``sha`` then moves without the bundle. nginx serves ``dist/`` from disk, so this
one is about the disk as it is NOW: :func:`served_dist_sha` reads it on every request (the
files are a few bytes and the console probes every 30 s).

Pure file / env reads — no git subprocess, at start or on a health probe.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import DATA_DIR, REPO_ROOT

BUILD_INFO_FILE = DATA_DIR / "build-info.json"
DIST_STAMP = REPO_ROOT / "frontend" / "dist" / ".launchpad-build"
SHORT_LEN = 8
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")


def _clean_sha(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    return text if _SHA_RE.match(text) else None


def _iso(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _mtime_iso(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat(timespec="seconds")
    except OSError:
        return None


def _payload() -> dict[str, Any]:
    try:
        payload = json.loads(BUILD_INFO_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = None
    return payload if isinstance(payload, dict) else {}


def _stamp_sha() -> str | None:
    try:
        return _clean_sha(DIST_STAMP.read_text(encoding="utf-8"))
    except OSError:
        return None


def started_build() -> dict[str, Any]:
    """``{sha, short, built_at, source}`` as the stamps stand at this moment — ``source``
    names which of the origins answered (``env`` | ``file`` | ``dist_stamp`` | None); every
    key is null when none did. Called ONCE, when the process starts: the answer is then the
    commit this process runs. The paths are the module's ``BUILD_INFO_FILE`` / ``DIST_STAMP``
    at call time (a test points them at a scratch dir)."""
    sha = _clean_sha(os.environ.get("LAUNCHPAD_BUILD_SHA"))
    if sha:
        return _out(sha, _iso(os.environ.get("LAUNCHPAD_BUILD_AT")), "env")
    payload = _payload()
    sha = _clean_sha(payload.get("sha"))
    if sha:
        return _out(sha, _iso(payload.get("built_at")), "file")
    sha = _stamp_sha()
    if sha:
        return _out(sha, _mtime_iso(DIST_STAMP), "dist_stamp")
    return _out(None, None, None)


def served_dist_sha() -> str | None:
    """The commit the console bundle on disk was built from, read now: the dist stamp, else
    the last update's record of it (``dist_built_from``), else None."""
    return _stamp_sha() or _clean_sha(_payload().get("dist_built_from"))


def _out(sha: str | None, built_at: str | None, source: str | None) -> dict[str, Any]:
    return {"sha": sha, "short": sha[:SHORT_LEN] if sha else None, "built_at": built_at,
            "source": source}
