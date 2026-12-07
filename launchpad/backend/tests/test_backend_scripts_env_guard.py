"""`backend/scripts/` — no script reaches a deployment it was not told about.

The scripts act on a real environment. The ones that drive a backend over HTTP name the
environment they expect (`LAUNCHPAD_E2E_ENV_NAME`) and ask the backend which one it is
(`GET /api/health` → `env_name`) before anything else; the eval workbench names the
environment whose host it reads. Both use the lists of `launchpad/scripts/env_guard.py`.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str):
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(f"backend_scripts_{name}", SCRIPTS / name)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(SCRIPTS))


@pytest.fixture
def guard():
    return _load("_env_guard.py")


class Backend:
    """A stand-in `httpx.Client`: records what was asked."""

    base_url = "https://console.example.org"

    def __init__(self, health=None, status_code=200, error=None):
        self.health, self.status_code, self.error = health, status_code, error
        self.calls: list[str] = []

    def get(self, path):
        self.calls.append(path)
        if self.error:
            raise self.error
        return SimpleNamespace(status_code=self.status_code, json=lambda: self.health)


def test_the_guard_is_the_one_every_other_entry_point_uses(guard):
    top = Path(__file__).resolve().parents[2] / "scripts" / "env_guard.py"
    assert Path(guard.env_guard.__file__) == top
    assert guard.env_guard.FROZEN_ENV_NAMES == {"", "default"}


def test_a_backend_of_the_expected_environment_is_accepted(guard):
    backend = Backend({"status": "ok", "env_name": "v3"})
    assert guard.require_backend_environment(backend, {"LAUNCHPAD_E2E_ENV_NAME": "v3"}) == "v3"
    assert backend.calls == ["/api/health"]


@pytest.mark.parametrize("environ,reason", [
    ({}, "LAUNCHPAD_E2E_ENV_NAME is empty"),
    ({"LAUNCHPAD_E2E_ENV_NAME": ""}, "LAUNCHPAD_E2E_ENV_NAME is empty"),
    ({"LAUNCHPAD_E2E_ENV_NAME": "default"}, "frozen environment"),
    ({"LAUNCHPAD_E2E_ENV_NAME": "kb"}, "reserved"),
])
def test_no_run_without_a_named_environment_and_the_backend_is_not_even_asked(
    guard, environ, reason,
):
    backend = Backend({"status": "ok", "env_name": "v3"})
    with pytest.raises(SystemExit, match=reason):
        guard.require_backend_environment(backend, environ)
    assert backend.calls == []


@pytest.mark.parametrize("backend,reason", [
    (Backend({"status": "ok", "env_name": "n1"}), "serves environment 'n1', not 'v3'"),
    # a backend whose health answer names no environment
    (Backend({"status": "ok"}), "serves environment None, not 'v3'"),
    (Backend({"status": "ok", "env_name": ""}), "serves environment '', not 'v3'"),
    (Backend(None, status_code=502), "serves environment None, not 'v3'"),
    (Backend(error=ConnectionError("refused")), "cannot read /api/health"),
])
def test_a_backend_of_another_environment_is_refused(guard, backend, reason):
    with pytest.raises(SystemExit, match=reason):
        guard.require_backend_environment(backend, {"LAUNCHPAD_E2E_ENV_NAME": "v3"})


def test_the_shared_e2e_client_asks_before_it_authenticates(monkeypatch):
    """Every `e2e_*.py` script gets its client here: the environment is checked first, so a
    wrong target is refused before a login, let alone a deploy."""
    client_module = _load("_e2e_client.py")
    asked: list[str] = []

    class Client:
        base_url = "https://console.example.org"

        def __init__(self, **kwargs):
            pass

        def get(self, path):
            asked.append(path)
            return SimpleNamespace(status_code=200, json=lambda: {"status": "ok"})

        def post(self, *a, **kw):
            pytest.fail("logged in to a backend of another environment")

    monkeypatch.setattr(client_module.httpx, "Client", Client)
    monkeypatch.setenv("LAUNCHPAD_E2E_ENV_NAME", "v3")
    with pytest.raises(SystemExit, match="serves environment None"):
        client_module.e2e_client("https://console.example.org")
    assert asked == ["/api/health"]
    monkeypatch.delenv("LAUNCHPAD_E2E_ENV_NAME")
    asked.clear()
    with pytest.raises(SystemExit, match="LAUNCHPAD_E2E_ENV_NAME is empty"):
        client_module.e2e_client("https://console.example.org")
    assert asked == []


def test_every_script_that_talks_to_a_backend_goes_through_the_check():
    """A script either imports `app` (it then runs as one named environment — the settings
    refuse to load without one) or reaches its backend through the checked client / the
    check itself. A new script with its own unchecked HTTP client fails here."""
    unchecked = []
    for path in sorted(SCRIPTS.glob("*.py")):
        if path.name.startswith("_"):
            continue
        text = path.read_text(encoding="utf-8")
        talks_http = "httpx." in text or "requests." in text or "--base-url" in text
        checked = "e2e_client(" in text or "require_backend_environment(" in text
        if talks_http and not checked:
            unchecked.append(path.name)
    assert unchecked == []


def test_the_eval_workbench_names_the_environment_whose_host_it_reads(guard, monkeypatch):
    sys.path.insert(0, str(SCRIPTS))
    try:
        from evalwb import fetch
    finally:
        sys.path.remove(str(SCRIPTS))
    monkeypatch.setitem(sys.modules, "_env_guard", guard)
    assert fetch.host_stack("v3") == "launchpad-cn-ec2-v3"
    for frozen in ("", "default"):
        with pytest.raises(ValueError):
            fetch.host_stack(frozen)


@pytest.mark.parametrize("argv,reason", [
    (["--run", "abc"], "--env is empty"),
    (["--run", "abc", "--env", "default"], "frozen environment"),
    (["--corpus", "corpus.json"], "--env is empty"),
])
def test_the_eval_workbench_refuses_before_any_aws_session(monkeypatch, capsys, argv, reason):
    workbench = _load("eval_workbench.py")
    sys.path.insert(0, str(SCRIPTS))
    try:
        from evalwb import fetch
        monkeypatch.setattr(fetch, "cn_session",
                            lambda *a, **kw: pytest.fail("AWS session opened for a refused run"))
        assert workbench.main(argv) == 2
    finally:
        if str(SCRIPTS) in sys.path:
            sys.path.remove(str(SCRIPTS))
    assert reason in capsys.readouterr().err
