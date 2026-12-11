# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A user's token that arrives encrypted for this service (``mcp-service-identity.md`` section 3a).

The calling console encrypts the user's access token under a KMS key whose policy lets this
runtime's role - and nobody else - decrypt, and only then hands it to its gateway. What
reaches ``params._meta["coa/user-token"]`` is then the *envelope*, and nothing between the
console's process and this one - the gateway, its interceptor, what AgentCore records of a
request - holds the token::

    lpe1 . b64url(json(context)) . b64url(KMS CiphertextBlob)

``context`` is the KMS encryption context the token was encrypted under. KMS authenticates
it (a context that differs in one character does not decrypt), it is not secret, and KMS
writes it to CloudTrail with every use - so it holds no token and no person's identifier,
only a digest of the subject:

* ``lp:use`` - what the ciphertext is; the key's policy allows no other use;
* ``lp:agt`` - the agent the envelope was made for;
* ``lp:sub`` - a digest of the user's subject (:func:`subject_digest`);
* ``lp:jti`` - the calling console's own token the envelope was made for (for the record only);
* ``lp:exp`` - when that token ends, unix seconds.

Opening one, in this order; the first that fails refuses the call:

1. the shape: three segments, canonical base64url, a context of exactly the five keys in
   its one canonical spelling, ``lp:exp`` of 1 to 12 ASCII digits;
2. ``lp:use`` is this use; ``lp:exp`` has not passed; ``lp:agt`` is the agent the calling
   gateway named in ``coa/caller-ref`` - all three before KMS is asked;
3. KMS decrypts it under that context WITH A KEY THIS RUNTIME IS CONFIGURED FOR (KMS would
   decrypt a blob of any key the role may use when no key is named: the key is named);
4. what comes out unpacks to a token.

The caller then verifies the token exactly as it verifies a clear one, and compares
``lp:sub`` with the verified subject. Nothing that is decrypted is remembered: every call
asks KMS, so a disabled key stops every call at once.

Nothing here logs an envelope, a context value, a plaintext or an exception's text.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import zlib
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

PREFIX = "lpe1"
USE = "coa-user-token/1"
CONTEXT_KEYS = frozenset({"lp:use", "lp:agt", "lp:sub", "lp:jti", "lp:exp"})
MAX_ENVELOPE_CHARS = 8192
MAX_TOKEN_CHARS = 8192
# The same tolerance the verifier gives a token's own ``exp``.
CLOCK_TOLERANCE_S = 30
# How long one request to KMS may take, and how often it is made: the call holds one of the
# instance's few places while it waits.
KMS_CONNECT_TIMEOUT_S = 2
KMS_READ_TIMEOUT_S = 3
KMS_ATTEMPTS = 2
# At most this many keys are configured: one, or two while a key is being replaced.
MAX_KEYS = 2

# What the calling console's codec puts in front of a token before it is encrypted
# (``policy/contracts/codec.py`` there: ``_TEXT``, ``_PACKED``).
_TEXT, _PACKED = 0, 1
_PACKED_HEAD_BYTES = 3
_MIN_INFLATED_BYTES = 2
_SEGMENTS = 3
# Printable ASCII without the space: nothing in a context is anything else.
_CONTEXT_VALUE = re.compile(r"[\x21-\x7e]{1,256}")
# ``[0-9]`` and not ``\d`` or ``str.isdigit``: those take digits of other scripts.
_EXPIRY = re.compile(r"[0-9]{1,12}")
KEY_ARN = re.compile(r"arn:aws[a-z-]{0,12}:kms:[a-z0-9-]{1,32}:[0-9]{12}:key/[0-9a-f-]{36}")

REASONS = frozenset(
    {
        "user_token_sealed_malformed",  # not an envelope this service knows
        "user_token_sealed_expired",  # its ``lp:exp`` has passed
        "user_token_sealed_binding",  # made for another agent, or for another user
        "user_token_sealed_invalid",  # KMS did not decrypt it: altered, another key, another context
        "user_token_sealed_unavailable",  # KMS could not be asked, or this runtime may not ask
        "user_token_not_sealed",  # a clear token where only a sealed one is taken
    }
)


class SealedTokenError(Exception):
    """An envelope that is not opened; ``reason`` is one of :data:`REASONS`."""

    def __init__(self, reason: str) -> None:
        """``reason`` is the audit reason."""
        super().__init__(reason)
        self.reason = reason


class DecryptRefused(Exception):  # noqa: N818 - an outcome of the key service, see ``permanent``
    """KMS did not hand out the plaintext. ``permanent``: the ciphertext is not one of this key under this context."""

    def __init__(self, *, permanent: bool) -> None:
        """``permanent``: asking again cannot help."""
        super().__init__("permanent" if permanent else "unavailable")
        self.permanent = permanent


def is_sealed(value: str) -> bool:
    """Whether ``value`` claims to be an envelope (a JWT never starts like this)."""
    return value.startswith(PREFIX + ".")


def subject_digest(sub: str) -> str:
    """What stands for a subject in the context (the context is written to CloudTrail)."""
    return _b64url(hashlib.sha256(sub.encode()).digest()[:16])


def key_arns(raw: str) -> tuple[str, ...]:
    """The KMS keys of ``MCP_SERVICE_USER_TOKEN_KEYS``: none, one, or two while a key is replaced.

    Each is a key's ARN and nothing else - not an alias (an alias can be pointed at another
    key), not a bare id. Raises ``ValueError``: a runtime with a malformed setting does not start.
    """
    keys = tuple(part.strip() for part in raw.replace(",", " ").split() if part.strip())
    if len(keys) > MAX_KEYS or len(set(keys)) != len(keys):
        raise ValueError(f"at most {MAX_KEYS} different keys may be configured")
    for key in keys:
        if not KEY_ARN.fullmatch(key):
            raise ValueError("a configured key is not a KMS key ARN")
    return keys


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _segment(text: str) -> bytes:
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise SealedTokenError("user_token_sealed_malformed") from None
    if not text or _b64url(raw) != text:  # canonical: one spelling per value
        raise SealedTokenError("user_token_sealed_malformed")
    return raw


def canonical_context(context: Mapping[str, str]) -> bytes:
    """The one spelling of a context: keys sorted, no space, ASCII."""
    return json.dumps(dict(context), separators=(",", ":"), sort_keys=True).encode()


def _unpack(packed: bytes) -> str:
    """The token the calling console packed: the text as it is, or a JWT's three segments as bytes."""
    try:
        if packed[:1] == bytes([_TEXT]):
            return packed[1:].decode()
        if packed[:1] != bytes([_PACKED]) or len(packed) < _PACKED_HEAD_BYTES:
            raise ValueError
        size = int.from_bytes(packed[1:_PACKED_HEAD_BYTES], "big")
        body, signature = packed[_PACKED_HEAD_BYTES : _PACKED_HEAD_BYTES + size], packed[_PACKED_HEAD_BYTES + size :]
        inflater = zlib.decompressobj()
        plain = inflater.decompress(body, MAX_TOKEN_CHARS)
        if len(body) != size or inflater.unconsumed_tail or not inflater.eof or len(plain) < _MIN_INFLATED_BYTES:
            raise ValueError
        cut = _MIN_INFLATED_BYTES + int.from_bytes(plain[:_MIN_INFLATED_BYTES], "big")
        if cut > len(plain):
            raise ValueError
        return ".".join(_b64url(part) for part in (plain[_MIN_INFLATED_BYTES:cut], plain[cut:], signature))
    except (ValueError, zlib.error):  # UnicodeDecodeError is a ValueError
        raise SealedTokenError("user_token_sealed_invalid") from None


def parse(value: str) -> tuple[dict[str, str], bytes]:
    """``(context, ciphertext)`` of an envelope - its shape only. Raises nothing but :class:`SealedTokenError`."""
    parts = value.split(".")
    if len(value) > MAX_ENVELOPE_CHARS or len(parts) != _SEGMENTS or parts[0] != PREFIX:
        raise SealedTokenError("user_token_sealed_malformed")
    head = _segment(parts[1])
    try:
        context = json.loads(head)
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        raise SealedTokenError("user_token_sealed_malformed") from None
    if (
        not isinstance(context, dict)
        or set(context) != CONTEXT_KEYS
        or not all(isinstance(v, str) and _CONTEXT_VALUE.fullmatch(v) for v in context.values())
        or not _EXPIRY.fullmatch(context["lp:exp"])
        # Spelled the one way: no space, no repeated key, no other order, no escape. KMS goes
        # by the parsed context; whoever compares envelopes as text must be able to as well.
        or canonical_context(context) != head
    ):
        raise SealedTokenError("user_token_sealed_malformed")
    return context, _segment(parts[2])


def open_sealed(
    value: str,
    *,
    decrypt: Callable[[bytes, Mapping[str, str]], bytes],
    now: float,
    agent_id: str | None,
) -> tuple[str, dict[str, str]]:
    """``(the token, the context it was sealed under)``, or :class:`SealedTokenError`.

    ``decrypt`` is asked only for an envelope of this use, still alive, made for ``agent_id``.
    """
    context, blob = parse(value)
    if context["lp:use"] != USE:
        raise SealedTokenError("user_token_sealed_malformed")
    if now >= int(context["lp:exp"]) + CLOCK_TOLERANCE_S:
        raise SealedTokenError("user_token_sealed_expired")
    if agent_id is None or context["lp:agt"] != agent_id:
        raise SealedTokenError("user_token_sealed_binding")
    try:
        packed = decrypt(blob, context)
    except DecryptRefused as refused:
        reason = "user_token_sealed_invalid" if refused.permanent else "user_token_sealed_unavailable"
        raise SealedTokenError(reason) from None
    token = _unpack(packed)
    if not token or len(token) > MAX_TOKEN_CHARS:
        raise SealedTokenError("user_token_sealed_invalid")
    return token, context


# What KMS says when the ciphertext is not one of the named key under this context.
_NOT_OURS = frozenset({"InvalidCiphertextException", "IncorrectKeyException"})


class KmsOpener:
    """``kms:Decrypt`` with the keys this runtime is configured for, each named in the request.

    KMS reads the key off a symmetric ciphertext when the request names none and decrypts
    with any key the caller may use; this runtime decrypts with ITS keys only, so every
    request carries ``KeyId`` and an answer that names another key is not taken.
    """

    def __init__(self, keys: Callable[[], Sequence[str]], client: Any | None = None) -> None:
        """``keys`` is read at every call; ``client`` exists for tests."""
        self._keys = keys
        self._client = client

    def _kms(self) -> Any:
        if self._client is None:
            import boto3  # noqa: PLC0415 - only a runtime with a key configured needs it
            from botocore.config import Config  # noqa: PLC0415

            self._client = boto3.client(
                "kms",
                config=Config(
                    connect_timeout=KMS_CONNECT_TIMEOUT_S,
                    read_timeout=KMS_READ_TIMEOUT_S,
                    retries={"total_max_attempts": KMS_ATTEMPTS, "mode": "standard"},
                ),
            )
        return self._client

    def __call__(self, blob: bytes, context: Mapping[str, str]) -> bytes:
        """The plaintext of ``blob`` under ``context``, or :class:`DecryptRefused`."""
        keys = list(self._keys())
        if not keys:
            logger.error("sealed_token_no_key_configured")
            raise DecryptRefused(permanent=False)
        temporary = False
        for key in keys:
            try:
                answer = self._kms().decrypt(
                    CiphertextBlob=blob,
                    EncryptionContext=dict(context),
                    KeyId=key,
                    EncryptionAlgorithm="SYMMETRIC_DEFAULT",
                )
            except Exception as exc:  # noqa: BLE001 - classified by its code; its text is never logged
                code = (
                    str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")) or type(exc).__name__
                )
                logger.warning("sealed_token_decrypt_failed", code=code[:64])
                if code not in _NOT_OURS:
                    temporary = True
                continue
            if answer.get("KeyId") != key:
                logger.error("sealed_token_decrypted_by_another_key")
                continue
            plaintext = answer.get("Plaintext")
            if not isinstance(plaintext, bytes | bytearray) or not plaintext:
                # an answer for this key that holds nothing to read: a refusal with a reason,
                # like any other ciphertext this runtime cannot open - not an exception
                logger.error("sealed_token_decrypt_answer_empty")
                continue
            return bytes(plaintext)
        raise DecryptRefused(permanent=not temporary)
