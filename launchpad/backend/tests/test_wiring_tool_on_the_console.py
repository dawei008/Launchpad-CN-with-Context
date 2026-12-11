"""The wiring tool's console client (``integration/scripts/coa_wiring/console.py``) against this
backend, not a stand-in: sign in as the built-in administrator, read the import preview, import
the platform gateway's target and read the record back, as ``coa-wiring register-catalog``
does after an installation or upgrade. Only AWS is stubbed (the same control plane and
``tools/list`` stand-ins as ``test_registry_import_gateway.py``).

1.0.11's candidate stopped at that step on every real console: the client looked for the session
cookie among those a request to ``/`` carries, and the backend scopes it to ``/api``. The
client's own tests used a hand-written console that set ``Path=/``; this test has no copy of the
cookie to drift.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import BUILTIN_ADMIN_USERNAME, get_settings
from app.main import create_app
from app.services import mcp_client, registry_console
from app.services import registry_backend as reg
from app.services.registry_local import LocalRegistryBackend

from .conftest import adopt_gateway, set_default_resources
from .test_registry_import_gateway import (
    LIVE_TOOLS,
    OTHER,
    PLATFORM,
    PLATFORM_URL,
    TARGETS,
    _control,
)

_SCRIPTS = Path(__file__).resolve().parents[3] / "integration" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from coa_wiring.console import ConsoleClient, ConsoleError, record_tools  # noqa: E402

PASSWORD = "synthetic-break-glass-0002"  # noqa: S105 - the test's own built-in administrator
BASE = "https://console.test"


@pytest.fixture
def console(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", BUILTIN_ADMIN_USERNAME)
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", PASSWORD)
    get_settings.cache_clear()
    http = TestClient(create_app(), base_url=BASE)
    reg.set_backend(LocalRegistryBackend())
    set_default_resources(
        {"gateway_url": PLATFORM_URL, "gateway_id": "gw-1", "artifacts_bucket": "bkt"}
    )
    adopt_gateway("gw-2")
    control = _control([OTHER, PLATFORM], TARGETS)
    monkeypatch.setattr(registry_console, "control_client", lambda _ws: control)
    monkeypatch.setattr(mcp_client, "tools_list", lambda _ws: list(LIVE_TOOLS))

    def transport(
        method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ):
        # The client's own jar decides which cookies go: the test client keeps none of its own.
        http.cookies.clear()
        answer = http.request(method, url, headers=headers, content=body)
        return answer.status_code, list(answer.headers.multi_items()), answer.text

    yield ConsoleClient(BASE + "/", "default", transport)
    get_settings.cache_clear()


def test_the_wiring_tool_signs_in_imports_and_reads_the_record_on_the_real_console(console):
    console.login(BUILTIN_ADMIN_USERNAME, PASSWORD)
    assert console.platform_gateway_ids() == ["gw-1"]
    imported = console.import_gateway("gw-1", ["tgt0000002"])
    (item,) = [entry for entry in imported["results"] if entry.get("target_id") == "tgt0000002"]
    assert not item.get("error") and item["status"] == "APPROVED" and item["record_id"]
    record = console.record(str(item["record_id"]))
    assert record["status"] == "APPROVED"
    assert [tool["name"] for tool in record_tools(record) or []] == ["weather___forecast"]
    with pytest.raises(ConsoleError, match="HTTP 404"):
        console.record("no-such-record")


def test_a_wrong_password_is_the_consoles_refusal(console):
    with pytest.raises(ConsoleError, match="HTTP 401"):
        console.login(BUILTIN_ADMIN_USERNAME, "not-the-password")
