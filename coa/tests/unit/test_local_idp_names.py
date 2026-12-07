# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The names of the identity provider that runs on a developer's machine.

``idp/scripts/run_local.sh`` starts Keycloak, PostgreSQL and the JWKS proxy in containers named after
one prefix, and builds the Keycloak image under that prefix. Two more scripts start their own Keycloak
from the same image and do not build it: they name the image the first one builds. So the three agree
on one default, and it says what the thing is.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
RUN_LOCAL = REPO / "coa" / "idp" / "scripts" / "run_local.sh"
USERS_OF_THE_IMAGE = (
    REPO / "launchpad" / "tests" / "e2e" / "oidc-local" / "env.sh",
    REPO / "launchpad" / "tests" / "e2e" / "oidc-local" / "README.md",
    REPO / "coa" / "e2e-cn" / "tests" / "console_local" / "env.sh",
    REPO / "coa" / "e2e-cn" / "RUNBOOK.md",
)
DEFAULT = "coa-idp-local"


def test_the_local_identity_provider_is_named_for_what_it_is():
    text = RUN_LOCAL.read_text(encoding="utf-8")
    assert re.search(r'^GATE_NAME="\$\{IDP_GATE_NAME:-([a-z0-9-]+)\}"$', text, re.M).group(1) == DEFAULT
    assert 'KC_IMAGE="$GATE_NAME-keycloak:local"' in text
    assert '-subj "/CN=coa local gate CA"' in text


def test_the_scripts_that_only_use_the_image_name_the_one_that_is_built():
    image = f"{DEFAULT}-keycloak:local"
    for path in USERS_OF_THE_IMAGE:
        named = set(re.findall(r"(?<![a-z0-9])[a-z0-9][a-z0-9-]*-keycloak:local", path.read_text(encoding="utf-8")))
        assert named == {image}, f"{path.relative_to(REPO)} names {sorted(named)}"


def test_the_readme_names_the_containers_the_script_makes():
    readme = (REPO / "coa" / "idp" / "README.md").read_text(encoding="utf-8")
    for suffix in ("pg", "kc", "jwks", "pgdata"):
        assert f"`{DEFAULT}-{suffix}`" in readme
