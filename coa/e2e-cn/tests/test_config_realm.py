"""The realm of the self-hosted identity provider is one fixed name (lib/config.py): no network.

Items 2 and 9 look for the sign-in form and the token's issuer under ``<base>/idp/realms/platform``.
The name is the identity provider's own constant, not a setting of the run.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import config

BASE = "https://203.0.113.10:8443"


@pytest.fixture()
def environment(monkeypatch):
    for name in [n for n in os.environ if n.startswith("E2E_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("E2E_BASE_URL", BASE + "/")
    monkeypatch.setenv("E2E_TLS", "ignore")
    return monkeypatch


def test_the_realm_is_the_identity_providers(environment):
    cfg = config.load()
    assert config.IDP_REALM == "platform"
    assert cfg.idp_realm_url == f"{BASE}/idp/realms/platform"
    # The initializer's own constant, read from its source: the two must not drift apart.
    initializer = (Path(__file__).resolve().parents[2] / "idp" / "init" / "idp_init.py").read_text()
    assert 'REALM = "platform"' in initializer.splitlines()


@pytest.mark.parametrize("realm", ["lab", "coa", "master", "", "lab/x"])
def test_no_variable_names_another_realm(environment, realm):
    """E2E_IDP_REALM is not read: an export of it cannot point the run elsewhere."""
    reference = config.load()
    environment.setenv("E2E_IDP_REALM", realm)
    cfg = config.load()
    assert cfg.idp_realm_url == f"{BASE}/idp/realms/platform"
    assert not hasattr(cfg, "idp_realm")
    assert {**vars(cfg), "run_id": ""} == {**vars(reference), "run_id": ""}


def test_no_item_or_tool_spells_a_realm_out():
    """What is compared with the deployment comes from the one constant, not from a literal."""
    root = Path(__file__).resolve().parent.parent
    offenders = [
        f"{path.relative_to(root)}:{number}"
        for folder in ("items", "tools", "lib")
        for path in sorted((root / folder).glob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if "/idp/realms/" in line
        and "/idp/realms/master" not in line
        and "IDP_REALM" not in line
        # lib/auth.py waits for any realm path; it does not name one
        and 'r"/idp/realms/"' not in line
    ]
    assert offenders == []


def test_the_first_administrators_console_address_is_built_from_the_real_configuration(environment):
    """With the configuration as it is loaded, which has no realm field: the address a login
    name gets in the console comes from the fixed realm."""
    pytest.importorskip("playwright")  # lib/auth.py drives the browser
    from lib import auth

    environment.setenv("E2E_ADMIN_USER", "admin")
    cfg = config.load()

    assert not hasattr(cfg, "idp_realm")
    assert auth.admin_email(cfg) == "admin@platform.invalid"
