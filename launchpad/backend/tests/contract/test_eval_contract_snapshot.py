"""The evaluation / optimization HTTP contract equals the committed snapshot of itself.

``openapi_eval_snapshot.json`` is the slice of this app's own OpenAPI under the
evaluation prefixes (``scripts/snapshot_openapi.py``): routes, query parameters and
request schemas. The console and the e2e suites read these routes, so a change to them
must be deliberate — regenerate the snapshot in the same commit as the route change::

    cd backend && uv run python ../scripts/snapshot_openapi.py \\
        --out tests/contract/openapi_eval_snapshot.json
"""

import difflib
import importlib.util
import json
from pathlib import Path

import pytest

from app.main import create_app

CONTRACT_DIR = Path(__file__).resolve().parent
SNAPSHOT = CONTRACT_DIR / "openapi_eval_snapshot.json"
SNAPSHOT_SCRIPT = CONTRACT_DIR.parents[2] / "scripts" / "snapshot_openapi.py"
REGENERATE = (
    "cd backend && uv run python ../scripts/snapshot_openapi.py "
    "--out tests/contract/openapi_eval_snapshot.json"
)


def _snapshot_module():
    spec = importlib.util.spec_from_file_location("snapshot_openapi", SNAPSHOT_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def snapshot():
    return _snapshot_module()


def _diff(expected: str, actual: str) -> str:
    return "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="committed snapshot", tofile="this app", lineterm="", n=3,
    ))


def test_eval_contract_equals_the_committed_snapshot(snapshot):
    expected = SNAPSHOT.read_text(encoding="utf-8")
    actual = snapshot.render(snapshot.eval_slice(create_app().openapi()))
    assert actual == expected, (
        f"evaluation API contract drift — if intended, regenerate with `{REGENERATE}`:\n"
        + _diff(expected, actual)
    )


def test_the_snapshot_covers_the_eval_surface(snapshot):
    """Every evaluation router with live routes is inside the slice, and nothing in the
    snapshot lies outside the prefixes — an emptied or mis-sliced snapshot fails here
    instead of comparing equal to an equally empty slice."""
    covered = {
        "/api/eval", "/api/runtime-canaries",
        "/api/observability/sessions/{session_id}/evaluate", "/api/overview/online-quality",
    }
    assert set(snapshot.PREFIXES) >= covered
    paths = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["paths"]

    def under(path: str, prefix: str) -> bool:
        return path == prefix or path.startswith(prefix + "/")

    for prefix in covered:
        assert any(under(path, prefix) for path in paths), f"no snapshot path under {prefix}"
    # the "generate an evaluation plan" wizard lives under /api/eval: its routes are in
    assert sum(under(path, "/api/eval/plan-sources") for path in paths) == 9
    stray = [p for p in paths if not any(under(p, prefix) for prefix in snapshot.PREFIXES)]
    assert not stray, stray
