# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A user's access token handed on by another application: what ``verify_delegated_token`` requires.

Tokens are signed by a throwaway provider behind a private CA (``SelfSignedIdp``), so the
signature and key checks are the library's real ones. Each refusal is checked by its
``reason``, the code a caller acts on, never by the message.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import pytest
import requests
from coa_common.auth import (
    DelegatedTokenPolicy,
    TokenRejectedError,
    build_token_authorizer,
    resolve_oidc_ca_bundle,
    verify_delegated_token,
)
from coa_common.auth.testing import (
    DELEGATED_AUDIENCE as AUDIENCE,
)
from coa_common.auth.testing import (
    DELEGATED_EMAIL as EMAIL,
)
from coa_common.auth.testing import (
    DELEGATED_SUBJECT as SUBJECT,
)
from coa_common.auth.testing import (
    DELEGATING_CLIENT as PARTY,
)
from coa_common.auth.testing import KID, SelfSignedIdp

pytestmark = pytest.mark.unit

POLICY = DelegatedTokenPolicy(audience=AUDIENCE, authorized_parties=(PARTY,))


@pytest.fixture()
def idp(tmp_path):
    server = SelfSignedIdp(tmp_path)
    yield server
    server.close()


def _claims(**overrides: Any) -> dict[str, Any]:
    """The claims of a delegated token, for a token that is signed by something else than the provider."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "aud": AUDIENCE,
        "azp": PARTY,
        "sub": SUBJECT,
        "email": EMAIL,
        "groups": ["launchpad-users"],
        "iat": now,
        "exp": now + 900,
    }
    claims.update(overrides)
    return claims


def _token(idp: SelfSignedIdp, **overrides: Any) -> str:
    """A delegated token as the login client gets it; an override of ``None`` leaves the claim out."""
    return idp.delegated_token(**overrides)


def _verifier(idp: SelfSignedIdp, monkeypatch: pytest.MonkeyPatch, audiences: Any = (AUDIENCE,)) -> Any:
    monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", idp.ca_pem)
    return build_token_authorizer(issuer=idp.issuer, client_id=list(audiences), ca_bundle=resolve_oidc_ca_bundle())


def _refused(verifier: Any, token: str, policy: DelegatedTokenPolicy = POLICY) -> str:
    with pytest.raises(TokenRejectedError) as caught:
        verify_delegated_token(verifier, token, policy)
    return caught.value.reason


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _with_header(token: str, header: dict[str, Any], signature: bytes | None = None, key: bytes | None = None) -> str:
    """``token``'s payload under another header; signed with HMAC-SHA256 over ``key`` when one is given."""
    payload = token.split(".")[1]
    signing_input = f"{_b64(json.dumps(header).encode())}.{payload}"
    if key is not None:
        signature = hmac.new(key, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature or b'')}"


class TestAccepted:
    def test_a_token_as_the_login_client_gets_it_is_accepted_and_its_claims_returned(self, idp, monkeypatch) -> None:
        claims = verify_delegated_token(_verifier(idp, monkeypatch), _token(idp), POLICY)
        assert (claims["sub"], claims["email"], claims["azp"], claims["aud"]) == (SUBJECT, EMAIL, PARTY, AUDIENCE)
        assert claims["groups"] == ["launchpad-users"]

    def test_an_audience_list_that_names_the_delegated_audience_is_accepted(self, idp, monkeypatch) -> None:
        token = _token(idp, aud=["account", AUDIENCE])
        assert verify_delegated_token(_verifier(idp, monkeypatch), token, POLICY)["sub"] == SUBJECT

    def test_a_token_without_groups_is_accepted(self, idp, monkeypatch) -> None:
        # Keycloak leaves the claim out for a user in no group.
        claims = verify_delegated_token(_verifier(idp, monkeypatch), _token(idp, groups=None), POLICY)
        assert "groups" not in claims

    def test_exactly_the_longest_lifetime_is_accepted(self, idp, monkeypatch) -> None:
        now = int(time.time())
        token = _token(idp, iat=now, exp=now + 900)
        assert verify_delegated_token(_verifier(idp, monkeypatch), token, POLICY)["exp"] == now + 900

    def test_a_token_just_past_its_expiry_is_still_inside_the_clock_tolerance(self, idp, monkeypatch) -> None:
        now = int(time.time())
        token = _token(idp, iat=now - 900 - 20, exp=now - 20)
        assert verify_delegated_token(_verifier(idp, monkeypatch), token, POLICY)["sub"] == SUBJECT


class TestRefusedWithItsReason:
    def test_expired(self, idp, monkeypatch) -> None:
        now = int(time.time())
        assert _refused(_verifier(idp, monkeypatch), _token(idp, iat=now - 1000, exp=now - 100)) == "expired"

    def test_the_tolerance_is_thirty_seconds_and_no_more(self, idp, monkeypatch) -> None:
        now = int(time.time())
        assert _refused(_verifier(idp, monkeypatch), _token(idp, iat=now - 940, exp=now - 40)) == "expired"

    def test_another_audience(self, idp, monkeypatch) -> None:
        assert _refused(_verifier(idp, monkeypatch), _token(idp, aud="coa-web")) == "audience"

    def test_the_web_audience_is_refused_even_by_a_verifier_that_was_built_to_accept_it(self, idp, monkeypatch) -> None:
        # A verifier misconfigured with more audiences must not widen what "delegated" means.
        verifier = _verifier(idp, monkeypatch, audiences=("coa-web", AUDIENCE))
        assert _refused(verifier, _token(idp, aud="coa-web")) == "audience"

    def test_a_client_id_claim_does_not_stand_in_for_the_audience(self, idp, monkeypatch) -> None:
        # The base verifier accepts client_id when aud is absent (Cognito access tokens).
        token = _token(idp, aud=None, client_id=AUDIENCE)
        assert _refused(_verifier(idp, monkeypatch), token) == "audience"

    def test_an_audience_that_is_not_text(self, idp, monkeypatch) -> None:
        verifier = _verifier(idp, monkeypatch)
        assert _refused(verifier, _token(idp, aud=[{"name": AUDIENCE}])) == "audience"

    @pytest.mark.parametrize("party", ["coa-web", "other-console", "", None, ["launchpad-web"]])
    def test_another_authorized_party(self, idp, monkeypatch, party: Any) -> None:
        assert _refused(_verifier(idp, monkeypatch), _token(idp, azp=party)) == "audience"

    def test_a_second_authorized_party_is_accepted_only_when_the_policy_names_it(self, idp, monkeypatch) -> None:
        verifier = _verifier(idp, monkeypatch)
        token = _token(idp, azp="other-console")
        both = DelegatedTokenPolicy(audience=AUDIENCE, authorized_parties=(PARTY, "other-console"))
        assert verify_delegated_token(verifier, token, both)["azp"] == "other-console"
        assert _refused(verifier, token) == "audience"

    def test_a_signature_by_another_key(self, idp, monkeypatch) -> None:
        token = idp.token_signed_by_another_key(**_claims())
        assert _refused(_verifier(idp, monkeypatch), token) == "invalid"

    def test_a_changed_payload_under_the_old_signature(self, idp, monkeypatch) -> None:
        header, _, signature = _token(idp).split(".")
        forged = _b64(json.dumps(_claims(email="admin@example.com", groups=["Admin"])).encode())
        assert _refused(_verifier(idp, monkeypatch), f"{header}.{forged}.{signature}") == "invalid"

    def test_the_algorithm_swapped_to_none(self, idp, monkeypatch) -> None:
        token = _with_header(_token(idp), {"alg": "none", "typ": "JWT", "kid": KID})
        assert _refused(_verifier(idp, monkeypatch), token) == "invalid"

    def test_the_algorithm_swapped_to_hmac_with_the_public_key_as_the_secret(self, idp, monkeypatch) -> None:
        token = _with_header(_token(idp), {"alg": "HS256", "typ": "JWT", "kid": KID}, key=idp.public_key_pem)
        assert _refused(_verifier(idp, monkeypatch), token) == "invalid"

    def test_no_key_id(self, idp, monkeypatch) -> None:
        token = _with_header(_token(idp), {"alg": "RS256", "typ": "JWT"}, signature=b"x")
        assert _refused(_verifier(idp, monkeypatch), token) == "invalid"

    def test_another_issuer(self, idp, monkeypatch) -> None:
        token = _token(idp, iss="https://198.51.100.7:8443/idp/realms/coa")
        assert _refused(_verifier(idp, monkeypatch), token) == "invalid"

    def test_not_a_token_at_all(self, idp, monkeypatch) -> None:
        assert _refused(_verifier(idp, monkeypatch), "not-a-token") == "invalid"

    def test_a_longer_lifetime_than_the_identity_provider_issues(self, idp, monkeypatch) -> None:
        now = int(time.time())
        assert _refused(_verifier(idp, monkeypatch), _token(idp, iat=now, exp=now + 901)) == "claims"

    def test_the_lifetime_limit_is_the_policy_s(self, idp, monkeypatch) -> None:
        now = int(time.time())
        short = DelegatedTokenPolicy(audience=AUDIENCE, authorized_parties=(PARTY,), max_lifetime_s=300)
        verifier = _verifier(idp, monkeypatch)
        assert _refused(verifier, _token(idp, iat=now, exp=now + 301), short) == "claims"
        assert verify_delegated_token(verifier, _token(idp, iat=now, exp=now + 300), short)["sub"] == SUBJECT

    @pytest.mark.parametrize("issued_at", [None, "1700000000", 1.5, True])
    def test_no_usable_issue_time(self, idp, monkeypatch, issued_at: Any) -> None:
        assert _refused(_verifier(idp, monkeypatch), _token(idp, iat=issued_at)) == "claims"

    def test_a_time_written_as_text_is_not_a_time(self, idp, monkeypatch) -> None:
        # The signing library takes "1764500000" for a number; fifteen minutes apart, such a pair would pass.
        now = int(time.time())
        verifier = _verifier(idp, monkeypatch)
        assert _refused(verifier, _token(idp, iat=str(now), exp=now + 900)) == "claims"
        assert _refused(verifier, _token(idp, iat=now, exp=str(now + 900))) == "claims"

    def test_an_issue_time_after_the_expiry(self, idp, monkeypatch) -> None:
        # Both inside the clock tolerance, so the signing library lets the token through to our check.
        now = int(time.time())
        assert _refused(_verifier(idp, monkeypatch), _token(idp, iat=now + 20, exp=now + 10)) == "claims"

    @pytest.mark.parametrize(
        ("name", "value"),
        # (A subject that is not text never reaches this check: the signing library refuses it as invalid.)
        [("sub", None), ("sub", ""), ("sub", "  "), ("email", None), ("email", ""), ("email", "  "), ("email", 7)],
    )
    def test_no_subject_or_no_e_mail(self, idp, monkeypatch, name: str, value: Any) -> None:
        assert _refused(_verifier(idp, monkeypatch), _token(idp, **{name: value})) == "claims"


class TestNotARefusal:
    def test_keys_that_cannot_be_fetched_are_an_error_of_another_type(self, idp, monkeypatch) -> None:
        verifier = _verifier(idp, monkeypatch)
        token = _token(idp)
        idp.close()
        with pytest.raises(requests.RequestException):
            verify_delegated_token(verifier, token, POLICY)


class TestPolicy:
    @pytest.mark.parametrize(
        "arguments",
        [
            {"audience": "", "authorized_parties": (PARTY,)},
            {"audience": AUDIENCE, "authorized_parties": ()},
            {"audience": AUDIENCE, "authorized_parties": ("",)},
            {"audience": AUDIENCE, "authorized_parties": (PARTY,), "max_lifetime_s": 0},
        ],
    )
    def test_a_policy_that_would_accept_anything_cannot_be_built(self, arguments: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            DelegatedTokenPolicy(**arguments)


class TestReasonsOfTheBaseVerifier:
    """``verify_claims`` itself: each refusal says why, and is a ``ValueError``."""

    def test_reasons(self, idp, monkeypatch) -> None:
        verifier = _verifier(idp, monkeypatch)
        now = int(time.time())
        cases = {
            "expired": f"Bearer {_token(idp, iat=now - 1000, exp=now - 100)}",
            "audience": f"Bearer {_token(idp, aud='coa-web')}",
            "invalid": f"Bearer {idp.token_signed_by_another_key(**_claims())}",
            "malformed": _token(idp),  # no "Bearer " prefix
        }
        for reason, header in cases.items():
            with pytest.raises(ValueError) as caught:
                verifier.verify_claims(header)
            assert isinstance(caught.value, TokenRejectedError), reason
            assert caught.value.reason == reason
        with pytest.raises(TokenRejectedError) as caught:
            verifier.verify_claims("Bearer ")
        assert caught.value.reason == "malformed"
