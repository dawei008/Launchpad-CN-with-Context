"""`backend/scripts/migrate_agent_roles.py` — what it tells the operator to do can be done.

The script only reports: which agents are still on the shared execution role, and how to
move them (a re-publish). A re-publish validates the spec again, so the report also says
what to do about unpinned requirements first. That advice has to name something that
exists: a script path the report prints must be a file under `backend/scripts/`.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SHARED_ROLE = "arn:aws-cn:iam::111122223333:role/launchpad-shared-t1"


def _load():
    spec = importlib.util.spec_from_file_location(
        "backend_scripts_migrate_agent_roles", SCRIPTS / "migrate_agent_roles.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *_):
        return self

    def order_by(self, *_):
        return self

    def all(self):
        return self.rows


class _Session:
    def __init__(self, rows):
        self.rows = rows

    def query(self, *_):
        return _Query(self.rows)

    def close(self):
        pass


def _report(monkeypatch, capsys) -> str:
    """The script's output for one agent that is still on the shared role."""
    script = _load()
    agent = SimpleNamespace(
        id="a1b2c3d4e5f60718", name="orders", method="zip_runtime", resource_id="rt-1"
    )
    monkeypatch.setattr(
        script, "get_settings", lambda: SimpleNamespace(per_agent_execution_roles=True)
    )
    monkeypatch.setattr(script, "default_workspace_context", lambda: object())
    monkeypatch.setattr(script.agent_iam, "shared_role_arn", lambda workspace: SHARED_ROLE)
    monkeypatch.setattr(script, "SessionLocal", lambda: _Session([agent]))
    monkeypatch.setattr(script, "_live_role", lambda agent, workspace: SHARED_ROLE)
    assert script.main() == 0
    return capsys.readouterr().out


def test_the_report_lists_the_agent_and_how_to_move_it(monkeypatch, capsys):
    out = _report(monkeypatch, capsys)
    assert "still on the shared role: 1" in out
    assert "orders (zip_runtime)" in out
    assert "POST /api/agents/{id}/redeploy" in out


def test_every_script_the_report_names_exists(monkeypatch, capsys):
    out = _report(monkeypatch, capsys)
    named = set(re.findall(r"scripts/[A-Za-z0-9_./-]+\.py", out))
    missing = sorted(path for path in named if not (SCRIPTS.parent / path).is_file())
    assert not missing, f"the report tells the operator to run {missing}, which is not there"


def test_the_report_says_how_requirements_are_pinned(monkeypatch, capsys):
    """The re-publish it recommends is refused for an unpinned requirement, and the form
    the validator asks for is `name==version` (`schemas/requirements.assert_all_pinned`)."""
    out = _report(monkeypatch, capsys)
    assert "name==version" in out
    assert "FIRST" in out
