# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A user's token sealed for this runtime (``coa_mcp.sealed_token``; ``coa_mcp.end_user``;
contract: ``docs/cn/interfaces/mcp-service-identity.md`` section 3a, "A token sealed for this runtime").

The calling console is stood in for by ``Kms.seal``: what it does is ``kms:Encrypt`` of the
packed token under the five-key context. ``Kms`` behaves as the real service was measured
to: a context that differs does not decrypt, a ``Decrypt`` that names another key than the
ciphertext's is refused - and one that names NO key is answered with whatever key made the
ciphertext, which is why the runtime's own opener must name its key.

Tokens are signed by a throwaway identity provider (``SelfSignedIdp``) as in
``test_end_user_identity.py``, so a sealed token goes through the real verifier afterwards.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
import zlib
from typing import Any

import boto3
import pytest
import structlog
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from coa_common.auth.testing import DELEGATED_SUBJECT, SelfSignedIdp
from coa_mcp import end_user, sealed_token
from coa_mcp.end_user import CALLER_REF_META_KEY, USER_TOKEN_META_KEY, EndUserVerifier
from coa_mcp.sealed_token import DecryptRefused, KmsOpener, SealedTokenError
from coa_mcp.service_mode import (
    USER_TOKEN_KEYS_ENV,
    CallGate,
    ServiceConfig,
    ServiceRefusal,
    load_service_config,
    sealed_only,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from moto import mock_aws

pytestmark = pytest.mark.unit

REGION = "cn-northwest-1"
PRINCIPAL = "6f1c2a4e-0000-4000-8000-00000000abcd"
NS = "1111aaaa-2222-4333-8444-555555555555"
SUBJECT = DELEGATED_SUBJECT
OTHER_SUBJECT = "9a8b7c6d-1111-4222-8333-444455556666"
AGENT = "agt1f3c"
OTHER_AGENT = "agt9e9e"
REF = {"agentId": AGENT, "sessionId": "ses_88a0", "turn": "t-5c1e"}
KEY = "arn:aws-cn:kms:cn-northwest-1:123456789012:key/11111111-2222-4333-8444-555555555555"
OTHER_KEY = "arn:aws-cn:kms:cn-northwest-1:123456789012:key/99999999-2222-4333-8444-555555555555"
TABLE = "coa-dev-mcp-service-calls"
RUNTIME_ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/coa_dev_mcp_svc_launchpad-AbCd123456"
# What a failing key service says, with a text no log line may repeat.
MARK = "do-not-log-this-text"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def packed(token: str) -> bytes:
    """A JWT as the calling console's codec packs it: header and claims deflated, the signature as bytes."""
    header, claims, signature = (unb64url(part) for part in token.split("."))
    body = zlib.compress(len(header).to_bytes(2, "big") + header + claims, 9)
    return bytes([1]) + len(body).to_bytes(2, "big") + body + signature


def as_text(token: str) -> bytes:
    """A token the codec could not pack: the text as it is."""
    return bytes([0]) + token.encode()


def error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": MARK}}, "Decrypt")


class Kms:
    """A key service that holds symmetric keys and answers as KMS does (see the module's text)."""

    def __init__(self, *keys: str) -> None:
        self.material = {key: os.urandom(32) for key in keys or (KEY,)}
        self.calls: list[dict[str, Any]] = []
        self.fail: dict[str, Exception] = {}  # key ARN -> what a Decrypt naming it raises
        self.answers_as: str | None = None  # the KeyId every answer names, when it lies
        self.hold: threading.Event | None = None  # a Decrypt waits for it

    def encrypt(self, key: str, plaintext: bytes, context: dict[str, str]) -> bytes:
        nonce = os.urandom(12)
        aad = json.dumps(context, sort_keys=True).encode()
        return key.rsplit("/", 1)[1].encode() + nonce + AESGCM(self.material[key]).encrypt(nonce, plaintext, aad)

    def decrypt(self, **request: Any) -> dict[str, Any]:
        self.calls.append(dict(request))
        if self.hold is not None:
            self.hold.wait(10)
        blob, named = request["CiphertextBlob"], request.get("KeyId")
        made_by = next((key for key in self.material if blob.startswith(key.rsplit("/", 1)[1].encode())), None)
        if named in self.fail:
            raise self.fail[named]
        if made_by is None:
            raise error("InvalidCiphertextException")
        if named is not None and named != made_by:
            raise error("IncorrectKeyException")
        try:
            plaintext = AESGCM(self.material[made_by]).decrypt(
                blob[36:48], blob[48:], json.dumps(request.get("EncryptionContext") or {}, sort_keys=True).encode()
            )
        except Exception:  # noqa: BLE001 - another context, altered bytes
            raise error("InvalidCiphertextException") from None
        return {"KeyId": self.answers_as or made_by, "Plaintext": plaintext, "EncryptionAlgorithm": "SYMMETRIC_DEFAULT"}

    def seal(self, token: str, *, key: str = KEY, pack: Any = packed, **changed: str) -> str:
        """The envelope the calling console makes of ``token``; ``changed`` replaces context entries."""
        context = {
            "lp:use": sealed_token.USE,
            "lp:agt": AGENT,
            "lp:sub": sealed_token.subject_digest(SUBJECT),
            "lp:jti": "jti-0001",
            "lp:exp": str(int(time.time()) + 900),
            **changed,
        }
        blob = self.encrypt(key, pack(token), context)
        spelled = json.dumps(context, separators=(",", ":"), sort_keys=True).encode()
        return ".".join((sealed_token.PREFIX, b64url(spelled), b64url(blob)))


def respelled(envelope: str, head: bytes) -> str:
    """``envelope`` with its context segment spelled another way."""
    return ".".join((sealed_token.PREFIX, b64url(head), envelope.split(".")[2]))


def context_of(envelope: str) -> dict[str, Any]:
    return json.loads(unb64url(envelope.split(".")[1]))


@pytest.fixture()
def idp(tmp_path, monkeypatch: pytest.MonkeyPatch):
    provider = SelfSignedIdp(tmp_path)
    monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", provider.ca_pem)
    yield provider
    provider.close()


def config(idp: SelfSignedIdp, *keys: str) -> ServiceConfig:
    return ServiceConfig(
        principal=PRINCIPAL,
        table_name=TABLE,
        runtime_arn_parameter="/coa/mcp/service/launchpad/runtime-arn",
        runtime_name="coa_dev_mcp_svc_launchpad",
        ca_parameter="/coa/dev/entry/ca-certificate",
        user_issuer=idp.issuer,
        user_userinfo_url=idp.userinfo_url,
        user_audience="coa-mcp-delegated",
        user_authorized_parties=("launchpad-web",),
        user_jwks_uri=idp.jwks_uri,
        user_token_keys=keys or (KEY,),
    )


class _Ssm:
    def __init__(self, value: str) -> None:
        self.value = value

    def get_parameter(self, Name: str) -> dict[str, Any]:  # noqa: N803 - boto3's spelling
        return {"Parameter": {"Value": self.value}}


def verifier(idp: SelfSignedIdp, kms: Kms, *keys: str, clock: Any = time.time) -> EndUserVerifier:
    """The verifier with the product's own opener over ``kms``."""
    settings = config(idp, *keys)
    return EndUserVerifier(
        settings,
        ssm_client=_Ssm(idp.ca_pem),
        clock=clock,
        token_opener=KmsOpener(lambda: settings.user_token_keys, kms),
    )


def meta(token: Any, *, user_sub: Any = SUBJECT, **ref: Any) -> dict[str, Any]:
    return {USER_TOKEN_META_KEY: token, CALLER_REF_META_KEY: {**REF, "userSub": user_sub, **ref}}


def refusal(subject: EndUserVerifier, sent: dict[str, Any], **kwargs: Any) -> ServiceRefusal:
    with pytest.raises(ServiceRefusal) as caught:
        subject.identify(sent, **kwargs)
    return caught.value


# ── A sealed token is that user ─────────────────────────────────────────────


class TestASealedTokenIsThatUser:
    @pytest.mark.parametrize("pack", [packed, as_text])
    def test_it_is_opened_and_verified_like_a_clear_one(self, idp, pack: Any) -> None:
        kms, token = Kms(), idp.delegated_token()
        identity = verifier(idp, kms).identify(meta(kms.seal(token, pack=pack)))
        assert (identity.user.sub, identity.user.token, identity.token_form) == (SUBJECT, token, "sealed")
        assert identity.caller_ref.agent_id == AGENT
        assert len(kms.calls) == 1

    def test_a_clear_token_says_so(self, idp) -> None:
        kms = Kms()
        identity = verifier(idp, kms).identify(meta(idp.delegated_token()))
        assert identity.token_form == "clear"
        assert kms.calls == []

    def test_what_comes_out_goes_through_every_check_of_a_clear_token(self, idp) -> None:
        """Sealing vouches for nothing: an expired token, another audience, a stranger's signature,
        another user than the caller names and a sign-in the provider ended are refused as ever."""
        kms, now = Kms(), int(time.time())
        subject = verifier(idp, kms)
        cases = {
            "user_token_expired": kms.seal(idp.delegated_token(iat=now - 1000, exp=now - 100)),
            "user_token_audience": kms.seal(idp.delegated_token(aud="coa-web")),
            "user_token_invalid": kms.seal(idp.token_signed_by_another_key(aud="coa-mcp-delegated", sub=SUBJECT)),
            "user_token_claims": kms.seal(idp.delegated_token(email=None)),
        }
        for reason, envelope in cases.items():
            assert refusal(subject, meta(envelope)).reason == reason
        assert refusal(subject, meta(kms.seal(idp.delegated_token()), user_sub=OTHER_SUBJECT)).reason == (
            "caller_ref_mismatch"
        )
        idp.inactive_subjects.add(SUBJECT)
        assert refusal(subject, meta(kms.seal(idp.delegated_token()))).reason == "user_inactive"

    def test_every_reason_of_the_module_has_a_sentence_and_a_known_code(self) -> None:
        known = {"token_malformed", "token_expired", "token_invalid", "caller_ref_mismatch", "unavailable"}
        for reason in sealed_token.REASONS:
            code, sentence = end_user._MESSAGES[reason]
            assert code in known and sentence


# ── The checks made before the key service is asked ─────────────────────────


_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def _spare_bits(segment: str) -> str:
    """The same bytes minus what it takes to end on a two-byte group, with a spare bit of the last character set."""
    raw = unb64url(segment)
    text = b64url(raw[: len(raw) - (len(raw) % 3 + 1) % 3])
    return text[:-1] + _ALPHABET[_ALPHABET.index(text[-1]) | 1]


def _shapes(envelope: str) -> dict[str, str]:
    context = context_of(envelope)
    blob = envelope.split(".")[2]

    def head(document: Any) -> str:
        return respelled(envelope, json.dumps(document, separators=(",", ":"), sort_keys=True).encode())

    canonical = json.dumps(context, separators=(",", ":"), sort_keys=True)
    return {
        "two segments": envelope.rsplit(".", 1)[0],
        "four segments": envelope + ".x",
        "an empty ciphertext": envelope.rsplit(".", 1)[0] + ".",
        "a padded segment": envelope + "=",
        "a segment that is not base64url": f"lpe1.{envelope.split('.')[1]}.{blob[:-2]}+/",
        "base64 with spare bits set": f"lpe1.{envelope.split('.')[1]}.{_spare_bits(blob)}",
        "a context that is not JSON": respelled(envelope, b"lp:use=x"),
        "a context that is not UTF-8": respelled(envelope, b'{"lp:use":"\xff"}'),
        "a context that is a list": head(sorted(context.items())),
        "a missing key": head({k: v for k, v in context.items() if k != "lp:jti"}),
        "an extra key": head({**context, "lp:aud": "x"}),
        "a value that is a number": head({**context, "lp:exp": int(context["lp:exp"])}),
        "an empty value": head({**context, "lp:jti": ""}),
        "a value with a space": head({**context, "lp:jti": "a b"}),
        "a value that is not ASCII": respelled(envelope, canonical.replace("jti-0001", "jti-é").encode()),
        "a value of 257 characters": head({**context, "lp:jti": "j" * 257}),
        "an expiry of superscript digits": respelled(
            envelope, canonical.replace(f'"{context["lp:exp"]}"', '"²²"').encode()
        ),
        "an expiry of full-width digits": respelled(
            envelope, canonical.replace(f'"{context["lp:exp"]}"', '"１２３"').encode()
        ),
        "an expiry of thirteen digits": head({**context, "lp:exp": "1" * 13}),
        "a negative expiry": head({**context, "lp:exp": "-1"}),
        "an expiry with a sign": head({**context, "lp:exp": "+" + context["lp:exp"]}),
        "a context spelled with spaces": respelled(envelope, json.dumps(context, sort_keys=True).encode()),
        "a context spelled in another order": respelled(
            envelope, json.dumps(dict(reversed(sorted(context.items()))), separators=(",", ":")).encode()
        ),
        "a context with a key twice": respelled(envelope, canonical.replace("{", '{"lp:agt":"x",', 1).encode()),
        "a context spelled with an escape": respelled(envelope, canonical.replace("lp:use", "lp:\\u0075se").encode()),
        "more characters than an envelope has": envelope + "A" * sealed_token.MAX_ENVELOPE_CHARS,
        "another prefix": "lpe2" + envelope[4:],
    }


SHAPES = sorted(_shapes(Kms().seal("a.b.c", pack=as_text)))


class TestBeforeTheKeyServiceIsAsked:
    @pytest.mark.parametrize("what", SHAPES)
    def test_an_envelope_of_another_shape_is_refused_unread(self, idp, what: str) -> None:
        """Every one is a refusal with a reason - never an exception - and costs no call."""
        kms = Kms()
        envelope = _shapes(kms.seal(idp.delegated_token()))[what]
        answer = refusal(verifier(idp, kms), meta(envelope))
        assert kms.calls == []
        if what == "another prefix":
            # not an envelope at all: verified as the clear token it is not
            assert answer.reason == "user_token_invalid"
            return
        assert answer.reason in ("user_token_sealed_malformed", "user_token_malformed"), what
        assert sum(idp.requests.values()) == 0

    @pytest.mark.parametrize("what", SHAPES)
    def test_the_parser_raises_nothing_else(self, what: str) -> None:
        if what == "more characters than an envelope has":
            pytest.skip("longer than any token the endpoint reads; refused before the parser")
        with pytest.raises(SealedTokenError) as caught:
            sealed_token.parse(_shapes(Kms().seal("a.b.c", pack=as_text))[what])
        assert caught.value.reason == "user_token_sealed_malformed"

    def test_another_use(self, idp) -> None:
        kms = Kms()
        answer = refusal(verifier(idp, kms), meta(kms.seal(idp.delegated_token(), **{"lp:use": "coa-user-token/2"})))
        assert (answer.reason, kms.calls) == ("user_token_sealed_malformed", [])

    @pytest.mark.parametrize(("past", "reason", "asked"), [(30, "user_token_sealed_expired", 0), (29, None, 1)])
    def test_past_its_time(self, idp, past: int, reason: str | None, asked: int) -> None:
        kms, now = Kms(), int(time.time())
        envelope = kms.seal(idp.delegated_token(), **{"lp:exp": str(now)})
        subject = verifier(idp, kms, clock=lambda: now + past)
        if reason is None:
            assert subject.identify(meta(envelope)).token_form == "sealed"
        else:
            assert refusal(subject, meta(envelope)).reason == reason
        assert len(kms.calls) == asked

    @pytest.mark.parametrize("named", [OTHER_AGENT, None, 7, ""])
    def test_made_for_another_agent_than_the_gateway_names(self, idp, named: Any) -> None:
        kms = Kms()
        answer = refusal(verifier(idp, kms), meta(kms.seal(idp.delegated_token()), agentId=named))
        assert (answer.reason, kms.calls) == ("user_token_sealed_binding", [])

    def test_the_order_is_shape_use_time_agent(self, idp) -> None:
        """An envelope wrong in all of them is refused for the first, and each next one once the earlier holds."""
        kms, token = Kms(), idp.delegated_token()
        subject = verifier(idp, kms)
        wrong = {"lp:use": "x", "lp:exp": "1", "lp:agt": OTHER_AGENT}
        seen = [refusal(subject, meta(kms.seal(token, **wrong) + ".x")).reason]
        seen.append(refusal(subject, meta(kms.seal(token, **wrong))).reason)
        del wrong["lp:use"]
        seen.append(refusal(subject, meta(kms.seal(token, **wrong))).reason)
        del wrong["lp:exp"]
        seen.append(refusal(subject, meta(kms.seal(token, **wrong))).reason)
        assert seen == [
            "user_token_sealed_malformed",
            "user_token_sealed_malformed",
            "user_token_sealed_expired",
            "user_token_sealed_binding",
        ]
        assert kms.calls == []


# ── What the key service and the token decide ───────────────────────────────


class TestWhatTheKeyServiceDecides:
    @pytest.mark.parametrize("key", ["lp:agt", "lp:exp", "lp:jti", "lp:sub"])
    def test_a_context_somebody_rewrote_does_not_decrypt(self, idp, key: str) -> None:
        kms = Kms()
        envelope = kms.seal(idp.delegated_token())
        context = context_of(envelope)
        changed = {
            "lp:agt": OTHER_AGENT,
            "lp:exp": str(int(context["lp:exp"]) + 86400),
            "lp:jti": "jti-0002",
            "lp:sub": sealed_token.subject_digest(OTHER_SUBJECT),
        }[key]
        rewritten = respelled(
            envelope, json.dumps({**context, key: changed}, separators=(",", ":"), sort_keys=True).encode()
        )
        answer = refusal(verifier(idp, kms), meta(rewritten, agentId=changed if key == "lp:agt" else AGENT))
        assert (answer.reason, len(kms.calls)) == ("user_token_sealed_invalid", 1)

    def test_one_user_s_token_under_another_user_s_digest(self, idp) -> None:
        """Only the calling console can make this one (KMS encrypted it): it is still not that user's call."""
        kms = Kms()
        envelope = kms.seal(idp.delegated_token(), **{"lp:sub": sealed_token.subject_digest(OTHER_SUBJECT)})
        answer = refusal(verifier(idp, kms), meta(envelope))
        assert answer.reason == "user_token_sealed_binding"
        assert str(answer).startswith("coa.identity.caller_ref_mismatch: ")
        assert idp.userinfo_requests == 0  # refused before the identity provider is asked about it

    def test_a_ciphertext_altered_by_one_byte(self, idp) -> None:
        kms = Kms()
        head, blob = kms.seal(idp.delegated_token()).split(".")[1:]
        raw = bytearray(unb64url(blob))
        raw[-1] ^= 1
        assert refusal(verifier(idp, kms), meta(f"lpe1.{head}.{b64url(bytes(raw))}")).reason == (
            "user_token_sealed_invalid"
        )

    @pytest.mark.parametrize(
        "plaintext",
        [b"", b"\x01", b"\x01\x00\x09short", b"\x02whatever", b"\x00\xff\xfe", bytes([1, 0, 3]) + b"abc" + b"sig"],
    )
    def test_a_plaintext_that_is_no_packed_token(self, idp, plaintext: bytes) -> None:
        kms = Kms()
        envelope = kms.seal("unused", pack=lambda _token: plaintext)
        answer = refusal(verifier(idp, kms), meta(envelope))
        assert answer.reason in ("user_token_sealed_invalid", "user_token_invalid")

    def test_nothing_that_was_decrypted_is_remembered(self, idp) -> None:
        """The same envelope twice is two requests - so a key that is disabled stops the next call."""
        kms = Kms()
        subject, envelope = verifier(idp, kms), kms.seal(idp.delegated_token())
        subject.identify(meta(envelope))
        subject.identify(meta(envelope))
        assert len(kms.calls) == 2
        kms.fail[KEY] = error("DisabledException")
        assert refusal(subject, meta(envelope)).reason == "user_token_sealed_unavailable"


class TestTheKeyIsNamed:
    def test_every_request_names_a_configured_key_and_the_algorithm(self, idp) -> None:
        kms = Kms()
        verifier(idp, kms).identify(meta(kms.seal(idp.delegated_token())))
        assert [(call["KeyId"], call["EncryptionAlgorithm"]) for call in kms.calls] == [(KEY, "SYMMETRIC_DEFAULT")]

    def test_a_ciphertext_of_a_key_this_runtime_is_not_configured_for(self, idp) -> None:
        """The key service would decrypt it for a request that names no key (the role may use both
        keys in this picture); the runtime names its own, so it does not open."""
        kms = Kms(KEY, OTHER_KEY)
        envelope = kms.seal(idp.delegated_token(), key=OTHER_KEY)
        assert (
            kms.decrypt(CiphertextBlob=unb64url(envelope.split(".")[2]), EncryptionContext=context_of(envelope))[
                "KeyId"
            ]
            == OTHER_KEY
        )
        kms.calls.clear()
        assert refusal(verifier(idp, kms), meta(envelope)).reason == "user_token_sealed_invalid"
        assert [call["KeyId"] for call in kms.calls] == [KEY]

    def test_an_answer_that_names_another_key_is_not_taken(self, idp) -> None:
        kms = Kms()
        kms.answers_as = OTHER_KEY
        assert refusal(verifier(idp, kms), meta(kms.seal(idp.delegated_token()))).reason == "user_token_sealed_invalid"

    @pytest.mark.parametrize("named", ["absent", None, "", 0])
    def test_an_answer_that_names_no_key_is_not_taken(self, idp, named: Any) -> None:
        """The real service always names the key it used; an answer that does not is not one
        this runtime can tell is its own key's, and is refused like one that names another."""
        kms = Kms()
        decrypt = kms.decrypt

        def unnamed(**request: Any) -> dict[str, Any]:
            answer = decrypt(**request)
            if named == "absent":
                del answer["KeyId"]
            else:
                answer["KeyId"] = named
            return answer

        kms.decrypt = unnamed  # type: ignore[method-assign]
        with structlog.testing.capture_logs() as logs:
            assert (
                refusal(verifier(idp, kms), meta(kms.seal(idp.delegated_token()))).reason == "user_token_sealed_invalid"
            )
        assert [entry["event"] for entry in logs if entry["event"].startswith("sealed_token")] == [
            "sealed_token_decrypted_by_another_key"
        ]
        assert len(kms.calls) == 1

    @pytest.mark.parametrize("held", ["absent", None, b"", "text", 7])
    def test_an_answer_without_a_plaintext_is_a_refusal_not_an_error(self, idp, held: Any) -> None:
        """An answer that names the right key and holds nothing to read ends the call as
        every unreadable ciphertext does - refused, with its reason in the audit line."""
        kms = Kms()
        decrypt = kms.decrypt

        def empty(**request: Any) -> dict[str, Any]:
            answer = decrypt(**request)
            if held == "absent":
                del answer["Plaintext"]
            else:
                answer["Plaintext"] = held
            return answer

        kms.decrypt = empty  # type: ignore[method-assign]
        with structlog.testing.capture_logs() as logs:
            assert (
                refusal(verifier(idp, kms), meta(kms.seal(idp.delegated_token()))).reason == "user_token_sealed_invalid"
            )
        assert [entry["event"] for entry in logs if entry["event"].startswith("sealed_token")] == [
            "sealed_token_decrypt_answer_empty"
        ]

    def test_two_keys_while_one_is_replaced(self, idp) -> None:
        kms = Kms(KEY, OTHER_KEY)
        subject = verifier(idp, kms, KEY, OTHER_KEY)
        for key in (KEY, OTHER_KEY):
            assert subject.identify(meta(kms.seal(idp.delegated_token(), key=key))).token_form == "sealed"
        kms.fail[KEY] = error("DisabledException")
        old = kms.seal(idp.delegated_token(), key=KEY)
        assert refusal(subject, meta(old)).reason == "user_token_sealed_unavailable"
        assert subject.identify(meta(kms.seal(idp.delegated_token(), key=OTHER_KEY))).token_form == "sealed"


FAILURES = {
    "AccessDeniedException": "user_token_sealed_unavailable",
    "DisabledException": "user_token_sealed_unavailable",
    "KMSInvalidStateException": "user_token_sealed_unavailable",
    "NotFoundException": "user_token_sealed_unavailable",
    "ThrottlingException": "user_token_sealed_unavailable",
    "KMSInternalException": "user_token_sealed_unavailable",
    "DependencyTimeoutException": "user_token_sealed_unavailable",
    "KeyUnavailableException": "user_token_sealed_unavailable",
    "InvalidCiphertextException": "user_token_sealed_invalid",
    "IncorrectKeyException": "user_token_sealed_invalid",
}


class TestTheKeyServiceFails:
    @pytest.mark.parametrize("code", sorted(FAILURES))
    def test_every_failure_is_a_refusal_with_its_kind(self, idp, code: str) -> None:
        kms = Kms()
        kms.fail[KEY] = error(code)
        with structlog.testing.capture_logs() as logs:
            answer = refusal(verifier(idp, kms), meta(kms.seal(idp.delegated_token())))
        assert answer.reason == FAILURES[code]
        assert MARK not in json.dumps(logs) and MARK not in str(answer)
        assert {"event": "sealed_token_decrypt_failed", "code": code, "log_level": "warning"} in logs
        assert sum(idp.requests.values()) == 0  # nothing was verified: there was no token to verify

    @pytest.mark.parametrize(
        "failure",
        [
            EndpointConnectionError(endpoint_url=f"https://kms.example/{MARK}"),
            ReadTimeoutError(endpoint_url=f"https://kms.example/{MARK}"),
            RuntimeError(MARK),
        ],
    )
    def test_a_key_service_that_cannot_be_reached(self, idp, failure: Exception) -> None:
        kms = Kms()
        kms.fail[KEY] = failure
        with structlog.testing.capture_logs() as logs:
            answer = refusal(verifier(idp, kms), meta(kms.seal(idp.delegated_token())))
        assert answer.reason == "user_token_sealed_unavailable"
        assert str(answer).startswith("coa.identity.unavailable: ")
        assert MARK not in json.dumps(logs)

    def test_no_key_configured(self, idp) -> None:
        kms = Kms()
        settings = config(idp)
        subject = EndUserVerifier(settings, ssm_client=_Ssm(idp.ca_pem), token_opener=KmsOpener(lambda: (), kms))
        assert refusal(subject, meta(kms.seal(idp.delegated_token()))).reason == "user_token_sealed_unavailable"
        assert kms.calls == []

    def test_the_opener_s_two_kinds_of_refusal(self) -> None:
        kms = Kms(KEY, OTHER_KEY)
        blob = kms.encrypt(OTHER_KEY, b"x", {})
        with pytest.raises(DecryptRefused) as not_ours:
            KmsOpener(lambda: (KEY,), kms)(blob, {})
        kms.fail[KEY] = error("DisabledException")
        with pytest.raises(DecryptRefused) as cannot_say:
            KmsOpener(lambda: (KEY,), kms)(blob, {})
        assert (not_ours.value.permanent, cannot_say.value.permanent) == (True, False)

    def test_the_client_it_builds_waits_a_bounded_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        built: dict[str, Any] = {}
        monkeypatch.setattr(boto3, "client", lambda service, **kwargs: built.update(service=service, **kwargs) or Kms())
        with pytest.raises(DecryptRefused):
            KmsOpener(lambda: (KEY,))(b"not a ciphertext", {})
        settings = built["config"]
        assert built["service"] == "kms"
        assert (settings.connect_timeout, settings.read_timeout, settings.retries["total_max_attempts"]) == (2, 3, 2)


# ── Which form is taken: the control item ───────────────────────────────────

# attribute value -> is a clear token refused. "Absent" is the item without the attribute.
SPELLINGS: list[tuple[Any, bool]] = [
    (None, False),
    ({"S": "either"}, False),
    ({"S": "sealed"}, True),
    ({"S": "Sealed"}, True),
    ({"S": "either "}, True),
    ({"S": "EITHER"}, True),
    ({"S": ""}, True),
    ({"NULL": True}, True),
    ({"BOOL": False}, True),
    ({"N": "0"}, True),
    ({"SS": ["either"]}, True),
]


@pytest.fixture()
def dynamodb():
    with mock_aws():
        client = boto3.client("dynamodb", region_name=REGION)
        client.create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield client


class TestWhichFormIsTaken:
    @pytest.mark.parametrize(("attribute", "refuses_clear"), SPELLINGS)
    def test_only_no_attribute_and_the_word_either_keep_a_clear_token_accepted(
        self, attribute: Any, refuses_clear: bool
    ) -> None:
        item = {"enabled": {"BOOL": True}, **({} if attribute is None else {"userTokenForm": attribute})}
        assert sealed_only(item) is refuses_clear

    @pytest.mark.parametrize(("attribute", "refuses_clear"), SPELLINGS)
    def test_the_gate_reads_it_from_the_item_at_every_call(
        self, idp, dynamodb, attribute: Any, refuses_clear: bool
    ) -> None:
        item = {
            "pk": {"S": f"SERVICE#{PRINCIPAL}"},
            "sk": {"S": "CONTROL"},
            "enabled": {"BOOL": True},
            "verifiedRuntimeArn": {"S": RUNTIME_ARN},
            "namespaces": {"SS": [NS]},
            **({} if attribute is None else {"userTokenForm": attribute}),
        }
        dynamodb.put_item(TableName=TABLE, Item=item)
        gate = CallGate(config(idp), dynamodb, ssm_client=_Ssm(RUNTIME_ARN), sleep=lambda _: None)
        assert gate.control().sealed_only is refuses_clear
        # ... and the next call reads the item again: nothing of it is remembered
        dynamodb.update_item(
            TableName=TABLE,
            Key={"pk": item["pk"], "sk": item["sk"]},
            UpdateExpression="SET userTokenForm = :form",
            ExpressionAttributeValues={":form": {"S": "either" if refuses_clear else "sealed"}},
        )
        assert gate.control().sealed_only is not refuses_clear

    def test_sealed_only_refuses_a_valid_clear_token_unread(self, idp) -> None:
        kms = Kms()
        with structlog.testing.capture_logs() as logs:
            answer = refusal(verifier(idp, kms), meta(idp.delegated_token()), sealed_only=True)
        assert answer.reason == "user_token_not_sealed"
        assert str(answer).startswith("coa.identity.token_malformed: ")
        assert kms.calls == [] and sum(idp.requests.values()) == 0
        assert {"event": "end_user_sealed_token_rejected", "reason": "user_token_not_sealed"}.items() <= logs[0].items()

    def test_sealed_only_takes_a_sealed_one_and_still_refuses_no_token(self, idp) -> None:
        kms = Kms()
        subject = verifier(idp, kms)
        assert subject.identify(meta(kms.seal(idp.delegated_token())), sealed_only=True).token_form == "sealed"
        assert refusal(subject, {CALLER_REF_META_KEY: REF}, sealed_only=True).reason == "user_token_missing"

    def test_what_starts_like_an_envelope_is_never_tried_as_a_clear_token(self, idp) -> None:
        assert refusal(verifier(idp, Kms()), meta("lpe1.not-an-envelope")).reason == "user_token_sealed_malformed"
        assert sum(idp.requests.values()) == 0


class TestTheFormBelongsToTheCall:
    def test_two_calls_at_once_each_keep_their_own(self, idp) -> None:
        """One verifier serves every call. A sealed call that is still waiting for the key service
        while a clear one is answered is still the sealed one when it returns."""
        kms = Kms()
        subject = verifier(idp, kms)
        envelope, clear = kms.seal(idp.delegated_token()), idp.delegated_token()
        kms.hold = threading.Event()
        seen: dict[str, str] = {}
        waiting = threading.Thread(target=lambda: seen.update(sealed=subject.identify(meta(envelope)).token_form))
        waiting.start()
        while not kms.calls:
            time.sleep(0.01)
        seen["clear"] = subject.identify(meta(clear)).token_form
        kms.hold.set()
        waiting.join(10)
        assert seen == {"sealed": "sealed", "clear": "clear"}
        assert not [name for name in vars(subject) if "form" in name]


# ── The keys of the configuration ───────────────────────────────────────────


def _environment(**extra: str) -> dict[str, str]:
    return {
        "MCP_SERVICE_PRINCIPAL": PRINCIPAL,
        "MCP_SERVICE_RATE_TABLE": TABLE,
        "MCP_SERVICE_RUNTIME_ARN_PARAMETER": "/coa/mcp/service/launchpad/runtime-arn",
        "MCP_SERVICE_RUNTIME_NAME": "coa_dev_mcp_svc_launchpad",
        "MCP_SERVICE_CA_PARAMETER": "/coa/dev/entry/ca-certificate",
        "MCP_SERVICE_USER_ISSUER": "https://idp.example.com/realms/platform",
        "MCP_SERVICE_USER_USERINFO_URL": "https://idp.example.com/realms/platform/protocol/openid-connect/userinfo",
        "MCP_SERVICE_USER_AUDIENCE": "coa-mcp-delegated",
        "MCP_SERVICE_USER_AUTHORIZED_PARTIES": "launchpad-web",
        **extra,
    }


class TestTheKeysOfTheConfiguration:
    def test_none_by_default(self) -> None:
        settings = load_service_config(_environment())
        assert settings is not None and settings.user_token_keys == ()

    @pytest.mark.parametrize("raw", [KEY, f"{KEY},{OTHER_KEY}", f" {KEY} , {OTHER_KEY} ", f"{KEY} {OTHER_KEY}"])
    def test_one_key_or_two(self, raw: str) -> None:
        settings = load_service_config(_environment(**{USER_TOKEN_KEYS_ENV: raw}))
        assert settings is not None and settings.user_token_keys == tuple(raw.replace(",", " ").split())

    @pytest.mark.parametrize(
        "raw",
        [
            "alias/launchpad-coa-user-token-r2",
            "arn:aws-cn:kms:cn-northwest-1:123456789012:alias/launchpad-coa-user-token-r2",
            "11111111-2222-4333-8444-555555555555",
            KEY + "x",
            KEY.replace("123456789012", "12345678901"),
            f"{KEY},{KEY}",
            f"{KEY},{OTHER_KEY},{OTHER_KEY.replace('9999', '8888')}",
            "*",
        ],
    )
    def test_anything_else_and_the_runtime_does_not_start(self, raw: str) -> None:
        """An alias can be pointed at another key, so it is not a key of the configuration."""
        with pytest.raises(ValueError, match=USER_TOKEN_KEYS_ENV) as caught:
            load_service_config(_environment(**{USER_TOKEN_KEYS_ENV: raw}))
        assert raw not in str(caught.value)


# ── Nothing of it is written anywhere ───────────────────────────────────────


def _needles(token: str, envelope: str) -> set[str]:
    """Everything a line must not hold: the token and its segments, the envelope and its segments, the
    bytes that were handed to the key service in both base64 alphabets, and a context value."""
    plaintext = packed(token)
    found = {token, envelope, *token.split("."), *envelope.split(".")[1:]}
    found |= {base64.b64encode(plaintext).decode(), b64url(plaintext), plaintext.hex()}
    found |= {context_of(envelope)["lp:sub"], context_of(envelope)["lp:jti"]}
    return {needle for needle in found if len(needle) > 6}


class TestNothingOfItIsWritten:
    def test_neither_an_accepted_nor_a_refused_envelope_reaches_a_log_line_or_an_answer(self, idp) -> None:
        kms, now = Kms(), int(time.time())
        token = idp.delegated_token()
        good = kms.seal(token)
        sent = {
            "accepted": (good, {}),
            "another agent": (good, {"agentId": OTHER_AGENT}),
            "expired": (kms.seal(token, **{"lp:exp": str(now - 100)}), {}),
            "rewritten": (respelled(good, unb64url(good.split(".")[1]).replace(b"jti-0001", b"jti-0002")), {}),
            "another user": (kms.seal(token, **{"lp:sub": sealed_token.subject_digest(OTHER_SUBJECT)}), {}),
            "an inner token past its time": (kms.seal(idp.delegated_token(iat=now - 1000, exp=now - 100)), {}),
            "malformed": (good + ".x", {}),
        }
        subject = verifier(idp, kms)
        for what, (envelope, ref) in sent.items():
            with structlog.testing.capture_logs() as logs:
                try:
                    said = repr(subject.identify(meta(envelope, **ref)))
                except ServiceRefusal as answer:
                    said = f"{answer.reason} {answer}"
            written = json.dumps(logs, default=str) + said
            hit = sorted(needle[:12] for needle in _needles(token, envelope) if needle in written)
            assert not hit, (what, len(hit))
            assert "eyJ" not in written and "lpe1." not in written, what

    def test_the_module_formats_nothing_it_was_handed(self) -> None:
        """Static: no log call and no exception of ``sealed_token`` is given a value, a context, a blob or
        a plaintext - only fixed words and an error code."""
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(sealed_token))
        handed = {"value", "context", "blob", "packed", "plaintext", "token", "answer", "head", "text", "raw", "exc"}
        offending: list[int] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                callee = node.func
                logs = (
                    isinstance(callee, ast.Attribute)
                    and isinstance(callee.value, ast.Name)
                    and callee.value.id == "logger"
                )
                raises = isinstance(callee, ast.Name) and callee.id in (
                    "SealedTokenError",
                    "DecryptRefused",
                    "ValueError",
                )
                if logs or raises:
                    names = {
                        inner.id
                        for argument in [*node.args, *(k.value for k in node.keywords)]
                        for inner in ast.walk(argument)
                        if isinstance(inner, ast.Name)
                    }
                    if names & handed:
                        offending.append(node.lineno)
            if isinstance(node, ast.JoinedStr) and any(
                isinstance(inner, ast.Name) and inner.id in handed for inner in ast.walk(node)
            ):
                offending.append(node.lineno)
        assert offending == []
