# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""API authorizer against an identity provider behind a private CA.

The provider is a real HTTPS server on ``https://127.0.0.1:<port>/idp/realms/coa``
(IP literal, port and path) whose certificate is signed by a CA created for the
test, so certificate verification is exercised end to end.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
import requests
from coa_common.auth import OIDCTokenAuthorizer
from coa_common.auth.testing import SelfSignedIdp

pytestmark = pytest.mark.unit

_METHOD_ARN = "arn:aws-cn:execute-api:cn-northwest-1:123456789012:api-id/stage/GET/namespaces"


@pytest.fixture(autouse=True)
def _reset_handler_state():
    import coa_control_plane.authorization.handler as h

    h._token_authorizer = None
    h._roles_cache.clear()
    yield
    h._token_authorizer = None


@pytest.fixture()
def idp(tmp_path):
    server = SelfSignedIdp(tmp_path)
    yield server
    server.close()


@pytest.fixture()
def authorizer_env(monkeypatch, idp):
    monkeypatch.setenv("JWKS_ISSUER", idp.issuer)
    monkeypatch.setenv("CLIENT_ID", "coa-web")
    monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
    monkeypatch.setenv("GROUP_CLAIM_NAME", "groups")
    monkeypatch.delenv("JWKS_URI", raising=False)
    monkeypatch.delenv("COA_OIDC_CA_BUNDLE_PEM", raising=False)
    monkeypatch.delenv("COA_OIDC_CA_BUNDLE_FILE", raising=False)


def _event(token: str) -> dict[str, Any]:
    return {
        "methodArn": _METHOD_ARN,
        "headers": {"Authorization": f"Bearer {token}"},
        "httpMethod": "GET",
        "resource": "/namespaces",
    }


def _effect(result: dict[str, Any]) -> str:
    return str(result["policyDocument"]["Statement"][0]["Effect"])


class TestGetTokenAuthorizer:
    def test_the_ca_from_the_environment_is_trusted(self, authorizer_env, monkeypatch, idp):
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", idp.ca_pem)
        from coa_control_plane.authorization.handler import _get_token_authorizer

        authorizer = _get_token_authorizer()
        assert isinstance(authorizer, OIDCTokenAuthorizer)
        result = authorizer.validate(f"Bearer {idp.token()}")
        assert result.email == "admin@example.com"
        assert result.groups == ["Admin"]
        assert result.claims["iss"] == idp.issuer

    def test_the_ca_from_a_file_is_trusted(self, authorizer_env, monkeypatch, idp, tmp_path):
        ca_file = tmp_path / "ca.pem"
        ca_file.write_text(idp.ca_pem)
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_FILE", str(ca_file))
        from coa_control_plane.authorization.handler import _get_token_authorizer

        assert _get_token_authorizer().validate(f"Bearer {idp.token()}").email == "admin@example.com"

    def test_without_a_ca_the_self_signed_provider_is_not_trusted(self, authorizer_env, idp):
        from coa_control_plane.authorization.handler import _get_token_authorizer

        authorizer = _get_token_authorizer()
        assert authorizer._http_kwargs == {}
        with pytest.raises(requests.exceptions.SSLError):
            authorizer.validate(f"Bearer {idp.token()}")

    def test_jwks_uri_from_the_environment_skips_discovery(self, authorizer_env, monkeypatch, idp):
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", idp.ca_pem)
        monkeypatch.setenv("JWKS_URI", idp.jwks_uri)
        from coa_control_plane.authorization.handler import _get_token_authorizer

        assert _get_token_authorizer().validate(f"Bearer {idp.token()}").email == "admin@example.com"
        assert idp.discovery_requests == 0

    def test_an_empty_jwks_uri_falls_back_to_discovery(self, authorizer_env, monkeypatch, idp):
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", idp.ca_pem)
        monkeypatch.setenv("JWKS_URI", "")
        from coa_control_plane.authorization.handler import _get_token_authorizer

        assert _get_token_authorizer().validate(f"Bearer {idp.token()}").email == "admin@example.com"
        assert idp.discovery_requests == 1


@patch("coa_control_plane.authorization.handler._check_cache_version")
class TestHandler:
    """Whole handler in dev mode (no role evaluation), so authentication alone decides."""

    @pytest.fixture(autouse=True)
    def _dev_mode(self, monkeypatch):
        for name in ("RESOURCE_ROLE_MAPPINGS_TABLE_NAME", "ROLES_TABLE_NAME", "NAMESPACES_TABLE_NAME"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("ALLOW_WITHOUT_ROLES", "true")

    def test_allows_a_token_from_the_trusted_self_signed_provider(self, _cache, authorizer_env, monkeypatch, idp):
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", idp.ca_pem)
        from coa_control_plane.authorization.handler import handler

        result = handler(_event(idp.token()), None)
        assert _effect(result) == "Allow"
        assert result["principalId"] == "admin@example.com"
        assert result["context"]["groups"] == "Admin"

    def test_a_user_in_no_group_is_authenticated_with_no_groups(self, _cache, authorizer_env, monkeypatch, idp):
        """The identity provider omits the groups claim for such a user (no ``groups: []``)."""
        import time

        import jwt
        from coa_common.auth.testing import KID

        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", idp.ca_pem)
        claims = {
            "iss": idp.issuer,
            "aud": "coa-web",
            "sub": "user-2",
            "email": "nogroup@example.com",
            "exp": int(time.time()) + 600,
        }
        token = jwt.encode(claims, idp._signing_key, algorithm="RS256", headers={"kid": KID})
        from coa_control_plane.authorization.handler import _get_token_authorizer, handler

        assert _get_token_authorizer().validate(f"Bearer {token}").groups == []
        result = handler(_event(token), None)
        assert _effect(result) == "Allow"  # dev mode: authentication alone decides
        assert result["principalId"] == "nogroup@example.com"
        assert result["context"]["groups"] == ""

    def test_denies_when_the_ca_is_not_configured(self, _cache, authorizer_env, idp):
        from coa_control_plane.authorization.handler import handler

        assert _effect(handler(_event(idp.token()), None)) == "Deny"

    def test_denies_when_the_configured_ca_is_not_a_certificate(self, _cache, authorizer_env, monkeypatch, idp):
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", "not a certificate")
        from coa_control_plane.authorization.handler import handler

        assert _effect(handler(_event(idp.token()), None)) == "Deny"

    def test_denies_when_jwks_uri_is_plain_http_to_a_public_host(self, _cache, authorizer_env, monkeypatch, idp):
        monkeypatch.setenv("JWKS_URI", "http://login.example.com/keys")
        from coa_control_plane.authorization.handler import handler

        assert _effect(handler(_event(idp.token()), None)) == "Deny"
        assert sum(idp.requests.values()) == 0

    def test_denies_a_token_signed_for_another_audience(self, _cache, authorizer_env, monkeypatch, idp):
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", idp.ca_pem)
        from coa_control_plane.authorization.handler import handler

        assert _effect(handler(_event(idp.token(aud="another-client")), None)) == "Deny"
