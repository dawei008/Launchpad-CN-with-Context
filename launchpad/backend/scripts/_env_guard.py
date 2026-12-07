"""The environment guard of `backend/scripts/` — the one in `launchpad/scripts/env_guard.py`.

These scripts act on a real deployment, and the account holds a frozen environment next
to the named ones, so none of them may reach a target it was not told about:

* a script that imports `app.*` runs as one environment — `Settings.env_name` has no
  default and refuses a frozen name, so it cannot even start without a named one;
* a script that drives a running backend over HTTP names the environment it expects
  (`LAUNCHPAD_E2E_ENV_NAME`) and `require_backend_environment` checks, before the first
  mutating call, that the backend at that address says it IS that environment
  (`GET /api/health` → `env_name`). A backend that does not say — the frozen one — is
  refused.

The module is loaded by path: `backend/scripts` and `launchpad/scripts` are both importable
as `scripts`, so a plain import would depend on `sys.path` order.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

_GUARD = Path(__file__).resolve().parents[2] / "scripts" / "env_guard.py"
_spec = importlib.util.spec_from_file_location("launchpad_env_guard", _GUARD)
assert _spec and _spec.loader
env_guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(env_guard)

FrozenEnvironmentError = env_guard.FrozenEnvironmentError
require_env_name = env_guard.require_env_name

E2E_ENV_VAR = "LAUNCHPAD_E2E_ENV_NAME"


def expected_environment(environ: Any = None) -> str:
    """The environment the operator says this run targets, or `SystemExit`."""
    source = os.environ if environ is None else environ
    try:
        return require_env_name(source.get(E2E_ENV_VAR), source=E2E_ENV_VAR)
    except FrozenEnvironmentError as exc:
        raise SystemExit(f"e2e target: {exc}") from None


def require_backend_environment(client: Any, environ: Any = None) -> str:
    """The name of the environment the backend behind `client` serves — which must be the
    one `LAUNCHPAD_E2E_ENV_NAME` names — or `SystemExit` before anything is changed.

    `client` is an `httpx.Client` (or anything with `.get(path)` and `.base_url`).
    """
    wanted = expected_environment(environ)
    try:
        response = client.get("/api/health")
        served = response.json().get("env_name") if response.status_code == 200 else None
    except Exception as exc:  # unreachable, not JSON: nothing may be assumed about it
        raise SystemExit(
            f"e2e target: cannot read /api/health of {client.base_url} "
            f"({type(exc).__name__}); refusing to continue"
        ) from None
    if served != wanted:
        raise SystemExit(
            f"e2e target: {client.base_url} serves environment {served!r}, not {wanted!r} "
            f"({E2E_ENV_VAR}); refusing to continue. A backend that reports no environment "
            "name is not one of this repository's"
        )
    return wanted
