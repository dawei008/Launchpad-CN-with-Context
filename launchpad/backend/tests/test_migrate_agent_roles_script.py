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


def _run(monkeypatch, capsys, agents, runtimes):
    """The script over `agents`, with AgentCore answering `runtimes` (runtime id → role
    ARN, or an exception) to the one call that reads a runtime."""
    script = _load()
    monkeypatch.setattr(
        script, "get_settings", lambda: SimpleNamespace(per_agent_execution_roles=True)
    )
    monkeypatch.setattr(script, "default_workspace_context", lambda: object())
    monkeypatch.setattr(script.agent_iam, "shared_role_arn", lambda workspace: SHARED_ROLE)
    monkeypatch.setattr(script, "SessionLocal", lambda: _Session(agents))
    monkeypatch.setattr(script, "control_client", lambda workspace: "control")

    def get_runtime(client, runtime_id):
        assert client == "control"
        answer = runtimes[runtime_id]
        if isinstance(answer, Exception):
            raise answer
        return {"roleArn": answer}

    monkeypatch.setattr(script.rt, "get_runtime", get_runtime)
    status = script.main()
    return status, capsys.readouterr().out


def _agent(name, method, resource_id):
    return SimpleNamespace(id=f"{name}-id-0123456789abcdef", name=name, method=method,
                           resource_id=resource_id)


def test_an_agent_of_every_method_is_read_through_its_runtime(monkeypatch, capsys):
    """An agent of the `harness` method is a runtime like the others: its role is read the
    same way. It once went through a module this build does not have, the import error
    was swallowed, and every such agent was reported as unreadable."""
    own = "arn:aws-cn:iam::111122223333:role/launchpad-agent-x-01234567-t1"
    status, out = _run(monkeypatch, capsys, [
        _agent("front", "harness", "rt-h"), _agent("orders", "zip_runtime", "rt-z"),
        _agent("mine", "byoc", "rt-b"),
    ], {"rt-h": SHARED_ROLE, "rt-z": own, "rt-b": own})
    assert status == 0
    assert "still on the shared role: 1" in out and "front (harness)" in out
    assert "already on a per-agent role: 2" in out
    assert "could not read" not in out


def test_a_role_that_could_not_be_read_is_said_with_its_reason_and_fails_the_run(
        monkeypatch, capsys):
    """'Could not read' is not 'not on the shared role': the run says which agent, why,
    and does not exit 0."""
    from botocore.exceptions import ClientError

    denied = ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetAgentRuntime")
    status, out = _run(monkeypatch, capsys, [
        _agent("front", "harness", "rt-h"), _agent("orders", "zip_runtime", "rt-z"),
        _agent("draft", "harness", None),
    ], {"rt-h": denied, "rt-z": RuntimeError("no answer")})
    assert status == 1
    assert "could not read the live role: 2" in out
    assert "front (harness) — AccessDeniedException" in out
    assert "orders (zip_runtime) — RuntimeError" in out
    assert "never deployed (no runtime): 1" in out and "draft (harness)" in out
    assert "NOT a statement that these agents are off the shared role" in out
