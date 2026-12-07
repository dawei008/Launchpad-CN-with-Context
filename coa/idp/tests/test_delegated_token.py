# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The access token of the Launchpad login client, against COA's own verifier (``coa_common.auth``).

The token is built here with the claims the initializer makes the identity provider issue for that
client (audience and lifetime are the initializer's constants), signed by a throwaway provider behind
a private CA. What the real provider issues is checked by the local gate
(``idp/scripts/verify_oidc.py``, ``check_login_client``); these tests pin what the verifier does with it.
"""

from __future__ import annotations

import time
from typing import Any

import idp_init
import pytest
from coa_common.auth import build_token_authorizer, resolve_oidc_ca_bundle
from coa_common.auth.testing import SelfSignedIdp

PUBLIC_CLIENT = idp_init.DEFAULT_CLIENT_ID
USER_EMAIL = "analyst@example.com"
USER_SUBJECT = "3f0c2b7e-6f1d-4a57-9f0e-0f6f0c1d2e3a"


@pytest.fixture()
def idp(tmp_path):
    server = SelfSignedIdp(tmp_path)
    yield server
    server.close()


def _delegated_token(idp: SelfSignedIdp, **overrides: Any) -> str:
    """An access token as the Launchpad client's refresh grant returns it."""
    spec = idp_init.launchpad_login_client("https://198.51.100.9:8443")
    now = int(time.time())
    claims: dict[str, Any] = {
        "aud": spec.audience,
        "azp": spec.client_id,
        "typ": "Bearer",
        "sub": USER_SUBJECT,
        "email": USER_EMAIL,
        "email_verified": True,
        "preferred_username": USER_EMAIL,
        "groups": ["launchpad-users"],
        "scope": "openid email profile",
        "iat": now,
        "exp": now + spec.access_token_lifespan_s,
    }
    claims.update(overrides)
    return idp.token(**claims)


def _verifier(idp: SelfSignedIdp, audiences: Any, **kwargs: Any) -> Any:
    return build_token_authorizer(
        issuer=idp.issuer,
        client_id=audiences,
        group_claim_name=idp_init.GROUP_CLAIM,
        ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_PEM": idp.ca_pem}),
        **kwargs,
    )


def test_the_token_is_what_the_initializer_declares():
    spec = idp_init.launchpad_login_client("https://198.51.100.9:8443")
    assert spec.audience == idp_init.DELEGATED_AUDIENCE == "coa-mcp-delegated"
    assert spec.access_token_lifespan_s == 15 * 60
    assert spec.groups is True
    # Neither of the audiences COA's verifiers accept today.
    assert spec.audience not in (PUBLIC_CLIENT, idp_init.SERVICE_AUDIENCE)


def test_a_verifier_that_lists_the_delegated_audience_accepts_it_as_that_user(idp):
    verifier = _verifier(idp, [PUBLIC_CLIENT, idp_init.DELEGATED_AUDIENCE])

    result = verifier.validate(f"Bearer {_delegated_token(idp)}")

    # The principal is the e-mail, as for a person's own MCP client: the same
    # grants apply, and what is recorded is that person, not a service.
    assert result.principal_id == USER_EMAIL
    assert result.email == USER_EMAIL
    assert result.sub == USER_SUBJECT
    assert result.groups == ["launchpad-users"]


@pytest.mark.parametrize(
    ("configured_for", "audiences", "kwargs"),
    [
        ("the entry, the REST authorizer and the MCP runtime", PUBLIC_CLIENT, {}),
        ("the same, ID tokens only", PUBLIC_CLIENT, {"require_id_token": True}),
        ("a serve runtime with a service identity", [PUBLIC_CLIENT, idp_init.SERVICE_AUDIENCE], {}),
    ],
)
def test_every_verifier_as_it_is_configured_today_refuses_it(idp, configured_for, audiences, kwargs):
    verifier = _verifier(idp, audiences, **kwargs)
    with pytest.raises(ValueError, match="audience mismatch"):
        verifier.validate(f"Bearer {_delegated_token(idp)}")


def test_it_is_refused_once_its_fifteen_minutes_are_over(idp):
    verifier = _verifier(idp, [PUBLIC_CLIENT, idp_init.DELEGATED_AUDIENCE])
    issued = int(time.time()) - idp_init.LOGIN_ACCESS_TOKEN_LIFESPAN_S - 60
    expired = _delegated_token(idp, iat=issued, exp=issued + idp_init.LOGIN_ACCESS_TOKEN_LIFESPAN_S)
    with pytest.raises(ValueError, match="expired"):
        verifier.validate(f"Bearer {expired}")


def test_the_login_clients_id_token_is_not_a_coa_token(idp):
    """Its audience is the login client: no verifier of COA lists that, with or without the delegated audience."""
    id_token = _delegated_token(idp, aud=idp_init.LAUNCHPAD_CLIENT_ID)
    for audiences in (PUBLIC_CLIENT, [PUBLIC_CLIENT, idp_init.DELEGATED_AUDIENCE]):
        with pytest.raises(ValueError, match="audience mismatch"):
            _verifier(idp, audiences).validate(f"Bearer {id_token}")


def test_a_token_of_the_web_application_does_not_pass_where_only_the_delegated_audience_is_listed(idp):
    web_token = idp.token()
    with pytest.raises(ValueError, match="audience mismatch"):
        _verifier(idp, idp_init.DELEGATED_AUDIENCE).validate(f"Bearer {web_token}")
