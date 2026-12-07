# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Trust for an identity provider behind a private CA (coa_common.auth.ca_trust)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from coa_common.auth import (
    OIDCTokenAuthorizer,
    build_token_authorizer,
    resolve_oidc_ca_bundle,
    validate_jwks_uri,
)
from coa_common.auth.ca_trust import ENV_CA_BUNDLE_FILE, ENV_CA_BUNDLE_PEM
from coa_common.auth.testing import SelfSignedIdp, make_ca, pem
from cryptography.hazmat.primitives import serialization

pytestmark = pytest.mark.unit


@pytest.fixture()
def idp(tmp_path):
    server = SelfSignedIdp(tmp_path)
    yield server
    server.close()


@pytest.fixture(scope="module")
def ca_pem() -> str:
    _key, cert = make_ca("resolver test CA")
    return pem(cert)


class TestResolveOidcCaBundle:
    def test_nothing_configured_returns_none(self):
        assert resolve_oidc_ca_bundle({}) is None

    @pytest.mark.parametrize("value", ["", "   ", "\n"])
    def test_blank_values_count_as_not_configured(self, value):
        assert resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: value, ENV_CA_BUNDLE_FILE: value}) is None

    def test_reads_os_environ_by_default(self, monkeypatch, ca_pem):
        monkeypatch.delenv(ENV_CA_BUNDLE_PEM, raising=False)
        monkeypatch.delenv(ENV_CA_BUNDLE_FILE, raising=False)
        assert resolve_oidc_ca_bundle() is None
        monkeypatch.setenv(ENV_CA_BUNDLE_PEM, ca_pem)
        assert resolve_oidc_ca_bundle() is not None

    def test_pem_variable_yields_a_bundle_with_the_ca_and_the_public_roots(self, ca_pem):
        path = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: ca_pem})
        assert path is not None
        bundle = Path(path).read_text()
        assert ca_pem.strip() in bundle
        public_roots = Path(requests.utils.DEFAULT_CA_BUNDLE_PATH).read_text()
        assert public_roots.strip() in bundle
        assert bundle.count("BEGIN CERTIFICATE") == public_roots.count("BEGIN CERTIFICATE") + 1

    def test_file_variable_yields_the_same_bundle(self, ca_pem, tmp_path):
        ca_file = tmp_path / "ca.pem"
        ca_file.write_text(ca_pem)
        from_file = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_FILE: str(ca_file)})
        from_pem = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: ca_pem})
        assert from_file is not None
        assert from_file == from_pem

    def test_pem_variable_wins_over_the_file_variable(self, ca_pem, tmp_path):
        path = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: ca_pem, ENV_CA_BUNDLE_FILE: str(tmp_path / "missing.pem")})
        assert path is not None

    def test_literal_backslash_n_line_breaks_are_accepted(self, ca_pem):
        flattened = ca_pem.strip().replace("\n", "\\n")
        assert "\n" not in flattened
        assert resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: flattened}) == resolve_oidc_ca_bundle(
            {ENV_CA_BUNDLE_PEM: ca_pem}
        )

    def test_the_same_ca_is_written_once(self, ca_pem):
        first = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: ca_pem})
        assert resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: ca_pem}) == first

    def test_the_bundle_is_rewritten_if_it_was_deleted(self, ca_pem):
        first = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: ca_pem})
        assert first is not None
        Path(first).unlink()
        second = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: ca_pem})
        assert second is not None
        assert Path(second).is_file()

    def test_the_bundle_is_readable_by_the_owner_only(self, ca_pem):
        path = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: ca_pem})
        assert path is not None
        assert Path(path).stat().st_mode & 0o077 == 0

    @pytest.mark.parametrize(
        "value", ["not a certificate", "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"]
    )
    def test_a_value_that_is_not_a_certificate_is_an_error(self, value):
        with pytest.raises(ValueError, match="does not contain a PEM certificate"):
            resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: value})

    def test_a_missing_file_is_an_error(self, tmp_path):
        with pytest.raises(ValueError, match="cannot read"):
            resolve_oidc_ca_bundle({ENV_CA_BUNDLE_FILE: str(tmp_path / "missing.pem")})

    def test_a_private_key_is_refused_and_not_echoed(self, ca_pem):
        key, _cert = make_ca()
        key_pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        with pytest.raises(ValueError, match="contains a private key") as excinfo:
            resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: ca_pem + key_pem})
        assert key_pem.splitlines()[1] not in str(excinfo.value)


class TestSelfSignedIdentityProvider:
    """Issuer https://127.0.0.1:<port>/idp/realms/coa — IP literal, port and path."""

    def _authorizer(self, idp: SelfSignedIdp, **kwargs) -> OIDCTokenAuthorizer:
        authorizer = build_token_authorizer(issuer=idp.issuer, client_id="coa-web", **kwargs)
        assert isinstance(authorizer, OIDCTokenAuthorizer)
        return authorizer

    def test_accepted_when_the_ca_is_configured(self, idp):
        ca_bundle = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: idp.ca_pem})
        result = self._authorizer(idp, ca_bundle=ca_bundle).validate(f"Bearer {idp.token()}")
        assert result.email == "admin@example.com"
        assert result.groups == ["Admin"]
        assert result.claims["iss"] == idp.issuer
        assert idp.discovery_requests == 1

    def test_rejected_when_no_ca_is_configured(self, idp):
        with pytest.raises(requests.exceptions.SSLError):
            self._authorizer(idp).validate(f"Bearer {idp.token()}")
        assert idp.discovery_requests == 0

    def test_rejected_when_a_different_ca_is_configured(self, idp):
        _key, other = make_ca("some other CA")
        ca_bundle = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: pem(other)})
        with pytest.raises(requests.exceptions.SSLError):
            self._authorizer(idp, ca_bundle=ca_bundle).validate(f"Bearer {idp.token()}")

    def test_a_token_from_another_issuer_is_still_rejected(self, idp):
        ca_bundle = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: idp.ca_pem})
        token = idp.token(iss=f"https://127.0.0.1:{idp.port}/idp/realms/other")
        with pytest.raises(ValueError, match="Invalid token"):
            self._authorizer(idp, ca_bundle=ca_bundle).validate(f"Bearer {token}")

    def test_a_trailing_slash_on_the_configured_issuer_is_tolerated(self, idp):
        ca_bundle = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: idp.ca_pem})
        authorizer = build_token_authorizer(issuer=idp.issuer + "/", client_id="coa-web", ca_bundle=ca_bundle)
        assert authorizer.validate(f"Bearer {idp.token()}").email == "admin@example.com"

    def test_jwks_uri_override_is_used_and_discovery_is_skipped(self, idp):
        ca_bundle = resolve_oidc_ca_bundle({ENV_CA_BUNDLE_PEM: idp.ca_pem})
        authorizer = self._authorizer(idp, jwks_uri=idp.jwks_uri, ca_bundle=ca_bundle)
        assert authorizer.validate(f"Bearer {idp.token()}").email == "admin@example.com"
        assert idp.discovery_requests == 0
        assert sum(idp.requests.values()) == 1

    def test_jwks_uri_override_also_needs_the_ca(self, idp):
        with pytest.raises(requests.exceptions.SSLError):
            self._authorizer(idp, jwks_uri=idp.jwks_uri).validate(f"Bearer {idp.token()}")


class TestBehaviourWithoutACa:
    """With no CA configured the two requests are made with no ``verify`` argument."""

    def _responses(self, issuer: str) -> list[MagicMock]:
        discovery = MagicMock()
        discovery.json.return_value = {"issuer": issuer, "jwks_uri": f"{issuer}/keys"}
        jwks = MagicMock()
        jwks.json.return_value = {"keys": []}
        return [discovery, jwks]

    def test_no_verify_argument_is_passed(self):
        issuer = "https://login.example.com/tenant"
        authorizer = build_token_authorizer(issuer=issuer, ca_bundle=resolve_oidc_ca_bundle({}))
        with patch("coa_common.auth.token_authorizer.requests.get", side_effect=self._responses(issuer)) as get:
            authorizer._get_jwks()
        assert [c.args for c in get.call_args_list] == [
            (f"{issuer}/.well-known/openid-configuration",),
            (f"{issuer}/keys",),
        ]
        assert [c.kwargs for c in get.call_args_list] == [{"timeout": 30}, {"timeout": 30}]

    def test_a_configured_bundle_is_passed_to_both_requests(self, tmp_path):
        issuer = "https://198.51.100.7:8443/idp/realms/coa"
        bundle = str(tmp_path / "bundle.pem")
        authorizer = build_token_authorizer(issuer=issuer, ca_bundle=bundle)
        with patch("coa_common.auth.token_authorizer.requests.get", side_effect=self._responses(issuer)) as get:
            authorizer._get_jwks()
        assert [c.kwargs for c in get.call_args_list] == [
            {"timeout": 30, "verify": bundle},
            {"timeout": 30, "verify": bundle},
        ]


class TestJwksUriGuard:
    """Plain HTTP for the keys only inside a private network; never to a public host."""

    @pytest.mark.parametrize(
        "uri",
        [
            "https://login.example.com/keys",
            "https://198.51.100.7:8443/idp/realms/coa/protocol/openid-connect/certs",
            "http://localhost:8081/certs",
            "http://127.0.0.1:28081/certs",
            "http://10.0.12.34:8081/idp/realms/coa/protocol/openid-connect/certs",
            "http://172.16.5.6:8081/certs",
            "http://192.168.1.2/certs",
            "http://169.254.170.2/certs",
            "http://[fd00::1]:8081/certs",
        ],
    )
    def test_https_and_private_addresses_are_accepted(self, uri):
        validate_jwks_uri(uri, internal_domains=[])

    @pytest.mark.parametrize(
        "uri",
        [
            "http://198.51.100.7:8443/certs",
            "http://8.8.8.8/certs",
            "http://login.example.com/keys",
            "http://idp.coa.local:8081/certs",
            "http://idp/certs",
            "ftp://10.0.0.1/certs",
            "//10.0.0.1/certs",
            "http:///certs",
            "https:///certs",
            "not a url",
        ],
    )
    def test_public_or_unknown_hosts_over_http_are_refused(self, uri):
        with pytest.raises(ValueError, match="jwks_uri"):
            validate_jwks_uri(uri, internal_domains=[])

    @pytest.mark.parametrize("host", ["idp.coa.local", "IDP.COA.LOCAL.", "a.b.coa.local", "coa.local"])
    def test_names_under_a_configured_internal_domain_are_accepted(self, host):
        validate_jwks_uri(f"http://{host}:8081/certs", internal_domains=["coa.local"])

    @pytest.mark.parametrize("host", ["idp.coa.local.evil.test", "evilcoa.local", "coa.local.evil.test"])
    def test_lookalike_names_are_refused(self, host):
        with pytest.raises(ValueError, match="not a private address"):
            validate_jwks_uri(f"http://{host}:8081/certs", internal_domains=["coa.local"])

    def test_internal_domains_come_from_the_environment(self, monkeypatch):
        monkeypatch.delenv("COA_OIDC_INTERNAL_JWKS_DOMAINS", raising=False)
        with pytest.raises(ValueError):
            validate_jwks_uri("http://idp.coa.local:8081/certs")
        monkeypatch.setenv("COA_OIDC_INTERNAL_JWKS_DOMAINS", " other.internal , coa.local ")
        validate_jwks_uri("http://idp.coa.local:8081/certs")

    def test_an_empty_entry_does_not_match_everything(self):
        with pytest.raises(ValueError):
            validate_jwks_uri("http://login.example.com/keys", internal_domains=["", " ", "."])

    def test_the_authorizer_refuses_a_public_http_jwks_uri_when_it_is_built(self):
        with pytest.raises(ValueError, match="plain http"):
            build_token_authorizer(
                issuer="https://198.51.100.7:8443/idp/realms/coa",
                jwks_uri="http://login.example.com/keys",
            )

    def test_no_jwks_uri_means_no_check(self, monkeypatch):
        monkeypatch.delenv("COA_OIDC_INTERNAL_JWKS_DOMAINS", raising=False)
        authorizer = build_token_authorizer(
            issuer="https://login.example.com",
        )
        assert isinstance(authorizer, OIDCTokenAuthorizer)
