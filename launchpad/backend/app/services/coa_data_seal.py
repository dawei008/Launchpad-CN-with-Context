"""The person's COA token encrypted for the DATA SERVICE before it is sealed for the gateway
(contract amendment 20 in docs/cn/interfaces/policy-principal-contracts.md; the data service's
side is coa/docs/cn/interfaces/mcp-service-identity.md, section 3a).

The hub seals the token for the gateway's interceptor (``coa_seal``), the interceptor opens
that layer and writes what it finds onto the call. Until 1.0.11 what it found was the token
itself, and whatever records the request on the way — the gateway's application log, the
data service runtime's, where an operator has AgentCore deliver them — held a usable token.
So the hub first encrypts the token under a KMS key that only the data service's runtime
role may decrypt with, and what it seals for the gateway is that ciphertext, the *envelope*.
The interceptor carries it unread; the data service has KMS open it and then verifies the
token as before. Nothing between this process and that one holds the token.

The envelope — three canonical base64url segments, so the gateway layer's packer stores the
ciphertext as bytes::

    lpe1 . b64url(json(context)) . b64url(KMS CiphertextBlob)

``context`` is the KMS encryption context: authenticated by KMS, not secret, written to
CloudTrail with every use — so it holds a digest of the person's subject, never the subject::

    lp:use  coa-user-token/1                    the one use the key's policy allows
    lp:agt  the agent the principal token is signed for
    lp:sub  a digest of the person's subject
    lp:jti  the principal token this envelope was made for
    lp:exp  that principal token's expiry (unix seconds)

**The key is named by its ARN, and KMS's answer must name the same key.** The ARN is what
the attach step recorded for the gateway (``policy_gateway_state.data_key``), never an
alias: an alias can be pointed at another key by somebody who could not touch this one.

**Once a key is recorded for a gateway the token is never sealed without it.** KMS not
answering, refusing, answering for another key, a token too large to encrypt: nothing is
sealed (``SealFailed``) and the turn's data calls are refused, ``seal_unavailable``. The
clear token is not sealed instead.

Nothing here logs a token, a plaintext, an envelope or a part of one: a line names the
key's last characters and KMS's error code.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from typing import Any

from app.policy.contracts import codec

logger = logging.getLogger("launchpad.policy")

PREFIX = "lpe1"
USE = "coa-user-token/1"
# kms:Encrypt takes 4096 bytes of plaintext under a symmetric key
MAX_PLAINTEXT_BYTES = 4096
KEY_ARN = re.compile(
    r"arn:(?P<partition>aws[a-z-]{0,12}):kms:(?P<region>[a-z0-9-]{1,32}):"
    r"(?P<account>[0-9]{12}):key/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
PROBE_BYTES = 64


class SealFailed(RuntimeError):
    """The token is not encrypted for the data service; ``code`` says why. Never carries
    anything of the token or of what KMS said beyond its error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def key_problem(arn: str, ctx: Any = None) -> str | None:
    """Why ``arn`` is not a key this hub may record — or ``None``. A key's ARN of this
    workspace's partition, region and account, and nothing else (no alias, no bare id)."""
    match = KEY_ARN.match(arn or "")
    if match is None:
        return "not the ARN of a KMS key (arn:<partition>:kms:<region>:<account>:key/<id>)"
    if ctx is not None:
        for what, mine in (("partition", getattr(ctx, "partition", None)),
                           ("region", getattr(ctx, "region", None)),
                           ("account", getattr(ctx, "account_id", None))):
            if mine and match.group(what) != str(mine):
                return f"a key of another {what} than this environment's"
    return None


def shown(arn: str) -> str:
    """The key in a log line or a report: its last twelve characters."""
    return "…" + arn[-12:] if arn else "none"


def subject_digest(sub: str) -> str:
    """What stands for the person in the context: CloudTrail shows the context."""
    return codec.b64url(hashlib.sha256(sub.encode()).digest()[:16])


def context(claims: dict[str, Any], *, sub: str) -> dict[str, str]:
    """The encryption context of the envelope for THESE principal-token claims."""
    return {"lp:use": USE, "lp:agt": str(claims["agt"]), "lp:sub": subject_digest(sub),
            "lp:jti": str(claims["jti"]), "lp:exp": str(int(claims["exp"]))}


def _kms() -> Any:
    """The KMS client of the console host ITSELF: the key's policy lets that one role
    encrypt, so the hub's own identity is the subject here whatever workspace the gateway
    belongs to (a workspace's assumed role would be refused)."""
    from app.services import aws_clients
    from app.services.workspace import default_workspace_context

    return aws_clients.principal_kms_client(default_workspace_context())


def _encrypt(kms: Any, key_arn: str, plaintext: bytes, bound: dict[str, str]) -> bytes:
    """``kms:Encrypt`` under exactly ``key_arn`` — or ``SealFailed``. ``kms`` None: the
    hub's own client, built here so that failing to build it is the same refusal."""
    if key_problem(key_arn) is not None:
        raise SealFailed("data_key_invalid")
    try:
        answer = (kms or _kms()).encrypt(
            KeyId=key_arn, Plaintext=plaintext, EncryptionContext=bound,
            EncryptionAlgorithm="SYMMETRIC_DEFAULT")
    except Exception as exc:  # noqa: BLE001 — denied, disabled, throttled, unreachable
        code = (str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))
                or type(exc).__name__)
        # the code and the key's tail: never the exception, whose request holds the plaintext
        logger.error("coa data seal: KMS did not encrypt under key %s (%s)",
                     shown(key_arn), code)
        # `from None`: the request the exception belongs to holds the plaintext
        raise SealFailed("data_key_unavailable") from None
    if answer.get("KeyId") != key_arn:
        # KMS encrypted — under another key than the one recorded for this gateway
        logger.error("coa data seal: KMS answered for another key than %s", shown(key_arn))
        raise SealFailed("data_key_mismatch")
    blob = answer.get("CiphertextBlob")
    if not isinstance(blob, bytes | bytearray) or not blob:
        raise SealFailed("data_key_unavailable")
    return bytes(blob)


def seal(token: str, *, claims: dict[str, Any], sub: str, key_arn: str,
         kms: Any = None) -> str:
    """The envelope of ``token`` for THESE claims and this person, under ``key_arn``.
    Raises ``SealFailed``; never returns anything but an envelope."""
    plaintext = codec.packed_token(token)
    if len(plaintext) > MAX_PLAINTEXT_BYTES:
        raise SealFailed("token_too_large")
    bound = context(claims, sub=sub)
    blob = _encrypt(kms, key_arn, plaintext, bound)
    head = json.dumps(bound, separators=(",", ":"), sort_keys=True).encode()
    return ".".join((PREFIX, codec.b64url(head), codec.b64url(blob)))


def probe(key_arn: str, *, kms: Any = None) -> None:
    """Can this hub encrypt under ``key_arn`` now? One ``kms:Encrypt`` of random bytes for
    the real use — the key's policy allows no other — under a context whose expiry is 0:
    what comes back is thrown away, and an envelope made of it would be one that expired
    in 1970 and holds no token. Raises ``SealFailed``."""
    bound = {"lp:use": USE, "lp:agt": "probe", "lp:sub": subject_digest("probe"),
             "lp:jti": "probe", "lp:exp": "0"}
    _encrypt(kms, key_arn, secrets.token_bytes(PROBE_BYTES), bound)
