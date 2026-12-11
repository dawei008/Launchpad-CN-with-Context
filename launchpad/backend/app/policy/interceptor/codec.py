"""Reference wire codec for the principal token (I1), the policy session id / session key
and the engine request signature (I4).

SELF-CONTAINED: stdlib + ``cryptography`` only and no ``app`` import, so the interceptor
Lambda vendors this file verbatim and the hub imports it — both sides
then encode and check exactly the same bytes. Contract text:
docs/cn/interfaces/policy-principal-contracts.md.

Signing is injected (``Signer``: SHA-256 digest → DER ECDSA signature), so the hub plugs in
KMS ``Sign(MessageType=DIGEST, SigningAlgorithm=ECDSA_SHA_256)`` and tests plug in a local
P-256 key; verification uses only the public key (offline, no KMS call).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

TOKEN_TYP = "lp-principal+jws"
TOKEN_ALG = "ES256"
TOKEN_ISSUER = "launchpad-hub"
TOKEN_VERSION = 1
MAX_TTL_S = 900
CLOCK_SKEW_S = 60
# 6144 since 1.0.11 (amendment 20): the sealed value is the person's COA token ALREADY
# encrypted for the data service — a KMS ciphertext, 214 bytes longer than its plaintext —
# and a person in many groups has a long token. Still bounded; the interceptor, which
# verifies with this same constant, is published before the hub that mints with it.
MAX_TOKEN_CHARS = 6144
CHANNELS = frozenset({"chat", "console", "v1", "eval", "canary", "system"})
PRINCIPAL_KINDS = frozenset({"user", "system"})
PSID_RE = re.compile(r"[A-Za-z0-9-]{1,128}\Z")
_SEP = "\x1f"
# amendment 18: the claim that carries the person's COA access token, sealed — or why the
# hub had none to seal. `{"sub", "k", "v", "ref"?}` | `{"why"}`.
COA_CLAIM = "coa"
SEAL_KEY_BYTES = 32
SEAL_NONCE_BYTES = 12
SEAL_KID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,47}\Z")
COA_REASON_RE = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")
# what a sealed value may open to: COA accepts a token of at most 8192 characters
SEALED_TOKEN_MAX_CHARS = 8192
_PACKED, _TEXT = 1, 0

Signer = Callable[[bytes], bytes]  # sha256 digest -> DER-encoded ECDSA signature


class PrincipalTokenError(ValueError):
    """A token that must not be trusted; ``code`` is the stable reason the interceptor
    puts in its deny / audit row (contract §I1 "Verifier error codes")."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True)
class VerifiedToken:
    header: dict[str, Any]
    claims: dict[str, Any]


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise PrincipalTokenError("malformed", "non-base64url segment")
    try:  # a length % 4 == 1 segment is not base64 at all (binascii.Error)
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise PrincipalTokenError("malformed", "undecodable base64url segment") from None


def _compact_json(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()


def der_to_raw(signature: bytes) -> bytes:
    """DER ECDSA (what KMS returns) → the 64-byte ``r || s`` JWS ES256 form."""
    r, s = decode_dss_signature(signature)
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def raw_to_der(signature: bytes) -> bytes:
    if len(signature) != 64:
        raise PrincipalTokenError("bad_signature", "ES256 signature must be 64 bytes")
    return encode_dss_signature(
        int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
    )


def load_public_key(spki_b64: str) -> ec.EllipticCurvePublicKey:
    """A bundle ``pubkeys`` value (base64 DER SubjectPublicKeyInfo, = KMS GetPublicKey)."""
    key = serialization.load_der_public_key(base64.b64decode(spki_b64))
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise ValueError("principal-token keys must be EC P-256")
    return key


def public_key_spki_b64(key: ec.EllipticCurvePublicKey) -> str:
    der = key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(der).decode("ascii")


def encode_token(claims: Mapping[str, Any], *, kid: str, signer: Signer) -> str:
    """Compact JWS ES256. ``claims`` must already satisfy the I1 schema — the hub's minting
    code validates before it signs; this only frames and signs."""
    header = {"alg": TOKEN_ALG, "kid": kid, "typ": TOKEN_TYP}
    signing_input = f"{b64url(_compact_json(header))}.{b64url(_compact_json(claims))}"
    digest = hashlib.sha256(signing_input.encode("ascii")).digest()
    return f"{signing_input}.{b64url(der_to_raw(signer(digest)))}"


def token_chars(claims: Mapping[str, Any], *, kid: str) -> int:
    """How long ``encode_token(claims, kid=kid, …)`` will be, without signing (an ES256
    signature is always 86 characters): what the hub asks before it signs a token that
    carries a sealed value."""
    header = {"alg": TOKEN_ALG, "kid": kid, "typ": TOKEN_TYP}
    return len(b64url(_compact_json(header))) + len(b64url(_compact_json(claims))) + 2 + 86


def decode_unverified(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Header + claims WITHOUT any trust — for diagnostics only."""
    if not isinstance(token, str) or len(token) > MAX_TOKEN_CHARS:
        raise PrincipalTokenError("malformed", "not a string or too long")
    parts = token.split(".")
    if len(parts) != 3:
        raise PrincipalTokenError("malformed", "expected three segments")
    try:
        header = json.loads(b64url_decode(parts[0]))
        claims = json.loads(b64url_decode(parts[1]))
    except PrincipalTokenError:
        raise
    except Exception as exc:
        raise PrincipalTokenError(
            "malformed", f"segment is not JSON ({type(exc).__name__})"
        ) from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise PrincipalTokenError("malformed", "segments must be JSON objects")
    return header, claims


def verify_token(
    token: str,
    pubkeys: Mapping[str, ec.EllipticCurvePublicKey],
    *,
    now: float,
    workspace_id: str,
    env: str,
    agent_id: str,
    max_ttl_s: int = MAX_TTL_S,
) -> VerifiedToken:
    """Every check of contract §I1, in this order (the first failure's code is returned):
    malformed → bad_header → unknown_kid → bad_signature → unsupported_version / bad_claims
    → not_yet_valid → expired → ttl_too_long → wrong_workspace → wrong_env →
    agent_not_in_audience. ``agent_id`` is the CALLING agent the interceptor resolved from
    the SigV4 ARN — never a claim."""
    header, claims = decode_unverified(token)
    kid = header.get("kid")
    if not isinstance(kid, str) or header != {"alg": TOKEN_ALG, "kid": kid, "typ": TOKEN_TYP}:
        raise PrincipalTokenError("bad_header")
    key = pubkeys.get(header["kid"])
    if key is None:
        raise PrincipalTokenError("unknown_kid", header["kid"][:64])
    signing_input, _, sig = token.rpartition(".")
    try:
        key.verify(
            raw_to_der(b64url_decode(sig)), signing_input.encode("ascii"),
            ec.ECDSA(hashes.SHA256()),
        )
    except InvalidSignature:
        raise PrincipalTokenError("bad_signature") from None
    _check_claims(claims)
    iat, exp = claims["iat"], claims["exp"]
    if iat > now + CLOCK_SKEW_S:
        raise PrincipalTokenError("not_yet_valid")
    if exp <= now - CLOCK_SKEW_S:
        raise PrincipalTokenError("expired")
    if exp - iat > max_ttl_s:
        raise PrincipalTokenError("ttl_too_long")
    if claims["ws"] != workspace_id:
        raise PrincipalTokenError("wrong_workspace")
    if claims["env"] != env:
        raise PrincipalTokenError("wrong_env")
    if agent_id not in claims["aud"]:
        raise PrincipalTokenError("agent_not_in_audience")
    return VerifiedToken(header=header, claims=claims)


def _check_claims(claims: Mapping[str, Any]) -> None:
    if claims.get("v") != TOKEN_VERSION:
        raise PrincipalTokenError("unsupported_version")
    required = {
        "iss": str, "ws": str, "env": str, "agt": str, "aud": list, "sid": str, "psid": str,
        "tsv": int, "jti": str, "iat": int, "exp": int, "ch": str, "p": dict,
    }
    for name, kind in required.items():
        value = claims.get(name)
        if not isinstance(value, kind) or isinstance(value, bool):
            raise PrincipalTokenError("bad_claims", f"{name} missing or not {kind.__name__}")
    if claims["iss"] != TOKEN_ISSUER:
        raise PrincipalTokenError("bad_claims", "iss")
    if "sst" in claims:
        # a renewed token: when the turn's FIRST token was issued — never after this one
        started = claims["sst"]
        if not isinstance(started, int) or isinstance(started, bool) or not 0 <= started <= \
                claims["iat"]:
            raise PrincipalTokenError("bad_claims", "sst")
    if not claims["aud"] or not all(isinstance(a, str) and a for a in claims["aud"]):
        raise PrincipalTokenError("bad_claims", "aud")
    if claims["agt"] not in claims["aud"]:
        raise PrincipalTokenError("bad_claims", "agt not in aud")
    if not PSID_RE.match(claims["psid"]):
        raise PrincipalTokenError("bad_claims", "psid")
    versions = claims.get("engine_versions")
    if "engine_versions" in claims:
        generation = claims.get("generation")
        if (not isinstance(versions, dict) or not isinstance(generation, int)
                or isinstance(generation, bool) or generation < 0):
            raise PrincipalTokenError("bad_claims", "engine_versions")
        for eid, version in versions.items():
            if (not isinstance(eid, str) or not isinstance(version, int)
                    or isinstance(version, bool) or version < 0):
                raise PrincipalTokenError("bad_claims", "engine_versions")
    if claims["ch"] not in CHANNELS:
        raise PrincipalTokenError("bad_claims", "ch")
    principal = claims["p"]
    if principal.get("kind") not in PRINCIPAL_KINDS or not isinstance(principal.get("id"), str) \
            or not principal["id"]:
        raise PrincipalTokenError("bad_claims", "p")
    if principal["kind"] == "user" and principal.get("role") not in ("admin", "member"):
        raise PrincipalTokenError("bad_claims", "p.role")
    if principal["kind"] != "user" and "role" in principal:
        raise PrincipalTokenError("bad_claims", "p.role only on users")
    if COA_CLAIM in claims:
        _check_coa_claim(claims[COA_CLAIM], principal)


def _check_coa_claim(coa: Any, principal: Mapping[str, Any]) -> None:
    """The ``coa`` claim is one of two shapes, on a USER principal only: the sealed token
    with whose it is (``sub``, ``k``, ``v``, optional ``ref``), or the reason there is none
    (``why``). Anything else is not the hub's token."""
    if not isinstance(coa, dict) or principal.get("kind") != "user":
        raise PrincipalTokenError("bad_claims", "coa")
    if set(coa) == {"why"}:
        if not isinstance(coa["why"], str) or not COA_REASON_RE.match(coa["why"]):
            raise PrincipalTokenError("bad_claims", "coa.why")
        return
    if not {"sub", "k", "v"} <= set(coa) <= {"sub", "k", "v", "ref"}:
        raise PrincipalTokenError("bad_claims", "coa")
    if not isinstance(coa["sub"], str) or not 0 < len(coa["sub"]) <= 255:
        raise PrincipalTokenError("bad_claims", "coa.sub")
    if not isinstance(coa["k"], str) or not SEAL_KID_RE.match(coa["k"]):
        raise PrincipalTokenError("bad_claims", "coa.k")
    if not isinstance(coa["v"], str) or not coa["v"] or not re.fullmatch(
            r"[A-Za-z0-9_-]+", coa["v"]):
        raise PrincipalTokenError("bad_claims", "coa.v")
    if "ref" in coa and not isinstance(coa["ref"], dict):
        raise PrincipalTokenError("bad_claims", "coa.ref")


# ── the person's COA token, sealed into the principal token (amendment 18) ────


class SealError(ValueError):
    """A sealed value that cannot be made or opened; ``code`` is the stable reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def seal_aad(claims: Mapping[str, Any], *, sub: str, kid: str) -> bytes:
    """What a sealed token is bound to besides its key: THIS principal token (``jti``), its
    workspace and agent, the person it is said to be of and the key's id. A sealed value
    copied into another token — or beside another ``sub`` — does not open."""
    return _SEP.join((str(claims["jti"]), str(claims["ws"]), str(claims["agt"]), sub,
                      kid)).encode()


def _pack(token: str) -> bytes:
    """A JWT is base64 of bytes: sealing its text and encoding that again pays for base64
    twice, and the principal token would not hold a person in ten groups. So the three
    segments are sealed as bytes, header and claims deflated — when (and only when) that
    reproduces the token exactly; anything else is sealed as the text it is."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError
        header, claims, signature = (b64url_decode(part) for part in parts)
        body = zlib.compress(len(header).to_bytes(2, "big") + header + claims, 9)
        packed = bytes([_PACKED]) + len(body).to_bytes(2, "big") + body + signature
        if _unpack(packed) == token:
            return packed
    except (PrincipalTokenError, ValueError, OverflowError):
        pass
    return bytes([_TEXT]) + token.encode()


def packed_token(token: str) -> bytes:
    """``token`` as it is sealed — and as the hub hands it to KMS when it encrypts it for
    the data service first (``services/coa_data_seal.py``; the data service unpacks it)."""
    return _pack(token)


def _unpack(packed: bytes) -> str:
    if not packed:
        raise SealError("seal_malformed")
    if packed[0] == _TEXT:
        return packed[1:].decode()
    if packed[0] != _PACKED or len(packed) < 3:
        raise SealError("seal_malformed")
    size = int.from_bytes(packed[1:3], "big")
    body, signature = packed[3:3 + size], packed[3 + size:]
    if len(body) != size:
        raise SealError("seal_malformed")
    inflater = zlib.decompressobj()
    plain = inflater.decompress(body, SEALED_TOKEN_MAX_CHARS)
    if inflater.unconsumed_tail or not inflater.eof or len(plain) < 2:
        raise SealError("seal_malformed")
    cut = 2 + int.from_bytes(plain[:2], "big")
    if cut > len(plain):
        raise SealError("seal_malformed")
    return ".".join(b64url(part) for part in (plain[2:cut], plain[cut:], signature))


def seal_token(token: str, *, key: bytes, aad: bytes, nonce: bytes | None = None) -> str:
    """``base64url(nonce ‖ AES-256-GCM(key, nonce, packed token, aad))`` — the value of
    ``coa.v``. Only the hub seals; the key is the gateway's seal key (``coa.k`` names it)."""
    if not isinstance(token, str) or not token or len(token) > SEALED_TOKEN_MAX_CHARS:
        raise SealError("seal_token_invalid")
    if len(key) != SEAL_KEY_BYTES:
        raise SealError("seal_key_invalid")
    nonce = os.urandom(SEAL_NONCE_BYTES) if nonce is None else nonce
    return b64url(nonce + AESGCM(key).encrypt(nonce, _pack(token), aad))


def open_token(sealed: str, *, key: bytes, aad: bytes) -> str:
    """The token ``seal_token`` sealed, byte for byte — or ``SealError``: ``seal_malformed``
    (not a sealed value), ``seal_unreadable`` (another key, another binding, altered)."""
    if len(key) != SEAL_KEY_BYTES:
        raise SealError("seal_key_invalid")
    try:
        raw = b64url_decode(sealed)
    except (PrincipalTokenError, TypeError):
        raise SealError("seal_malformed") from None
    if len(raw) <= SEAL_NONCE_BYTES + 16:
        raise SealError("seal_malformed")
    try:
        packed = AESGCM(key).decrypt(raw[:SEAL_NONCE_BYTES], raw[SEAL_NONCE_BYTES:], aad)
    except Exception:  # noqa: BLE001 — InvalidTag: wrong key / binding / altered bytes
        raise SealError("seal_unreadable") from None
    try:
        token = _unpack(packed)
    except SealError:
        raise
    except Exception:  # noqa: BLE001 — zlib / unicode: not what the hub seals
        raise SealError("seal_malformed") from None
    if not token or len(token) > SEALED_TOKEN_MAX_CHARS:
        raise SealError("seal_malformed")
    return token


# ── policy session id and session key (Global header charset) ─────────────────


def psid_for(workspace_id: str, runtime_session_id: str, tsv: int, generation: int = 0) -> str:
    """``hex(sha256(ws ␟ runtimeSessionId))[:64]-v<tsv>-g<gen>`` — matches Global's
    ``[A-Za-z0-9-]{1,128}``; our runtime ids may carry ``_`` so the id is hashed. A new
    temporal-set version or a hub-side generation bump (store epoch) yields a
    new policy session for the same chat session."""
    digest = hashlib.sha256(f"{workspace_id}{_SEP}{runtime_session_id}".encode()).hexdigest()
    return f"{digest}-v{int(tsv)}-g{int(generation)}"


def session_key(workspace_id: str, psid: str, principal_kind: str, principal_id: str) -> str:
    """The engine's history key (= Global's session id + caller identity binding):
    ``sha256(ws ␟ psid ␟ kind:id)`` hex. The agent is deliberately not part of it."""
    material = f"{workspace_id}{_SEP}{psid}{_SEP}{principal_kind}:{principal_id}"
    return hashlib.sha256(material.encode()).hexdigest()


def shard_for(session: str, shards: int) -> int:
    """Owner shard of a session: first 8 hex digits mod the shard count."""
    return int(session[:8], 16) % max(1, int(shards))


def decision_id(jti: str, jsonrpc_id: str | int | None, stage: str) -> str:
    """Idempotent audit row id (32 hex = ``policy_decisions.id``) — a gateway retry of the
    same call produces the same id, so the ingester dedupes."""
    return hashlib.sha256(f"{jti}{_SEP}{jsonrpc_id}{_SEP}{stage}".encode()).hexdigest()[:32]


# ── engine request signature (I4) ─────────────────────────────────────────────


def engine_signature(key: bytes, method: str, path: str, ts: str, nonce: str, body: bytes) -> str:
    """``hex(HMAC-SHA256(key, METHOD\\nPATH\\nTS\\nNONCE\\nsha256hex(body)))``."""
    message = "\n".join(
        (method.upper(), path, ts, nonce, hashlib.sha256(body).hexdigest())
    ).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def engine_signature_ok(
    key: bytes, method: str, path: str, ts: str, nonce: str, body: bytes, signature: str, *,
    now: float, skew_s: int = 60,
) -> bool:
    """Signature + timestamp window; the nonce replay cache is the server's (5 min)."""
    try:
        if abs(now - int(ts)) > skew_s:
            return False
    except (TypeError, ValueError):
        return False
    expected = engine_signature(key, method, path, ts, nonce, body)
    return hmac.compare_digest(expected, signature or "")
