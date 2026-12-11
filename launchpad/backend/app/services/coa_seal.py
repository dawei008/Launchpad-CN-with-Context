"""The seal keys of a gateway, and the ``coa`` claim the hub seals with them (contract
amendment 18 in docs/cn/interfaces/policy-principal-contracts.md).

The person's COA access token rides INSIDE the hub's principal token, sealed
(``policy.contracts.codec.seal_token``), and only the gateway interceptor opens it: the
agent's process — platform template or somebody's own code — holds a string it cannot read.

**The key.** 32 random bytes, an object of the artifacts bucket under the gateway's bundle
prefix, ``policy/gateway/<gateway>/seal-keys/<kid>`` — the way the engine HMAC key is kept:
the bucket policy denies every reader but the interceptor's role and this environment's hub
role (``infra/stacks/base_stack.py`` ``EngineKeyReadersOnly``). It is NOT a KMS key: the
interceptor runs in private subnets behind a security group that lets HTTPS out to S3 and
nothing else (beside the policy engine on the host), so it cannot call KMS
(``services/policy_interceptor.py``; ``docs/cn/interfaces/coa-delegation.md`` §7 says what
changes when that network does). The hub seals with it (symmetric): the hub already holds
every person's refresh token, so nothing is gained by keeping the key from it.

**Rotation — two keys side by side.** A key's id says when it was made
(``s<unix seconds>-<8 hex>``); the gateway bundle lists every key in the prefix and the
interceptor loads them all, so a token sealed under either opens.

* a NEW key is not sealed with until it is ``ACTIVATE_AFTER_S`` old: by then every
  interceptor container has read the bundle that names it (bundle TTL 30 s, staleness bound
  120 s). Only the very first key of a gateway is used at once;
* an OLD key is deleted — every version — once a newer one has been the sealing key for
  ``RETIRE_AFTER_S``: longer than the longest principal token (900 s) plus the verifier's
  skew, so nothing sealed under it can still be presented;
* the hub seals only with a key the gateway's LIVE bundle names (``published_kids``): a
  key that exists in the bucket but was never published — the bundle write failed, or
  nothing wrote one — is not a key the interceptor holds, whatever its age.
  The interceptor in turn reads the live bundle once when a token names a key its
  container does not hold yet;
* ``maintain`` (the bundle reconciler, every 300 s) makes a new key when the newest is
  ``ROTATE_EVERY_S`` old and retires what is due; ``rotate`` makes one now
  (``scripts/rotate_coa_seal_key.py``). Nothing ever rewrites a key.

**Sealed for the data service first (amendment 20).** Where the attach step recorded the
data service's KMS key for the gateway (``policy_gateway_state.data_key``), what is sealed
under the gateway's key is not the token but the token already encrypted for the data
service (``services/coa_data_seal.py``): the interceptor opens its layer and finds
ciphertext. That encryption failing seals NOTHING (``SealUnavailable``) — a gateway with a
recorded key never gets the clear token sealed instead.

Nothing here logs a key or a token: lines name the gateway, a key id and a count.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import ClientError

from app.core import paging
from app.policy.contracts import codec
from app.policy.interceptor.bundle import pointer_key, seal_key_key, seal_keys_prefix

logger = logging.getLogger("launchpad.policy")

ROTATE_EVERY_S = 7 * 24 * 3600
# > the interceptor's bundle TTL (30 s) + its staleness bound (120 s): every container has
# loaded the bundle that names a key before the hub seals with it
ACTIVATE_AFTER_S = 180
# > the longest principal token (900 s) + the verifier's clock skew (60 s)
RETIRE_AFTER_S = 1200
# how long one listing of a gateway's keys is good for in this process
LIST_TTL_S = 30.0
_KID = re.compile(r"s(\d{9,11})-[0-9a-f]{8}\Z")

_LOCK = threading.Lock()
_LISTED: dict[tuple[str, str], tuple[float, list[SealKey]]] = {}
_PUBLISHED: dict[tuple[str, str], tuple[float, frozenset[str]]] = {}
_BYTES: dict[tuple[str, str, str], bytes] = {}


@dataclass(frozen=True)
class SealKey:
    kid: str
    created: int


class SealUnavailable(RuntimeError):
    """No token can be sealed for this gateway right now; ``code`` is the reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def new_kid(now: float | None = None) -> str:
    return f"s{int(time.time() if now is None else now)}-{secrets.token_hex(4)}"


def _key_of(kid: str) -> SealKey | None:
    match = _KID.match(kid)
    return SealKey(kid, int(match.group(1))) if match and codec.SEAL_KID_RE.match(kid) else None


def reset_cache() -> None:
    """Test seam / after a rotation in this process: the next read lists again."""
    with _LOCK:
        _LISTED.clear()
        _PUBLISHED.clear()
        _BYTES.clear()


def list_keys(ctx: Any, bucket: str, gateway_id: str, *, fresh: bool = False) -> list[SealKey]:
    """Every seal key of the gateway, oldest first (an object whose name is not a key id is
    not a key). One LIST per ``LIST_TTL_S`` and process."""
    slot = (bucket, gateway_id)
    now = time.monotonic()
    if not fresh:
        with _LOCK:
            held = _LISTED.get(slot)
        if held is not None and now - held[0] < LIST_TTL_S:
            return list(held[1])
    prefix = seal_keys_prefix(gateway_id)
    s3 = ctx.client("s3")
    found: list[SealKey] = []
    request = {"Bucket": bucket, "Prefix": prefix}
    for page in paging.pages(s3.list_objects_v2, request, **paging.S3_LIST):
        for item in page.get("Contents") or []:
            key = _key_of(str(item.get("Key") or "")[len(prefix):])
            if key is not None:
                found.append(key)
    found.sort(key=lambda k: (k.created, k.kid))
    with _LOCK:
        _LISTED[slot] = (now, list(found))
    return found


def published_kids(ctx: Any, bucket: str, gateway_id: str, *,
                   fresh: bool = False) -> frozenset[str]:
    """The key ids the gateway's LIVE bundle names (``seal.keys`` of the bundle the pointer
    names now) — the only keys an interceptor container holds or can come to hold. One read
    of the pointer and the bundle per ``LIST_TTL_S`` and process. Raises ``SealUnavailable``
    (``seal_bundle_unreadable``) when there is no live bundle or it cannot be read: then
    nothing can be said to be published, and nothing is sealed."""
    slot = (bucket, gateway_id)
    now = time.monotonic()
    if not fresh:
        with _LOCK:
            held = _PUBLISHED.get(slot)
        if held is not None and now - held[0] < LIST_TTL_S:
            return held[1]
    s3 = ctx.client("s3")
    try:
        current = json.loads(s3.get_object(Bucket=bucket,
                                           Key=pointer_key(gateway_id))["Body"].read())
        live = json.loads(s3.get_object(Bucket=bucket, Key=str(current["key"]))["Body"].read())
        named = (live.get("seal") or {}).get("keys") or []
        kids = frozenset(kid for kid in named if isinstance(kid, str))
    except Exception:  # noqa: BLE001 — unreadable, absent, not a bundle: nothing is published
        raise SealUnavailable("seal_bundle_unreadable") from None
    with _LOCK:
        _PUBLISHED[slot] = (now, kids)
    return kids


def sealing_key(keys: list[SealKey], now: float | None = None) -> SealKey | None:
    """The key the hub seals with: the newest one old enough for every interceptor container
    to hold it — or, while none is, the oldest (a gateway's first key is used at once)."""
    if not keys:
        return None
    wall = time.time() if now is None else now
    ready = [k for k in keys if wall - k.created >= ACTIVATE_AFTER_S]
    return ready[-1] if ready else keys[0]


def retired(keys: list[SealKey], now: float | None = None) -> list[SealKey]:
    """The keys nothing can be presented under any more: older than a key that has been the
    sealing key for ``RETIRE_AFTER_S``."""
    wall = time.time() if now is None else now
    settled = [k for k in keys if wall - k.created >= ACTIVATE_AFTER_S + RETIRE_AFTER_S]
    if not settled:
        return []
    newest_settled = settled[-1]
    return [k for k in keys if (k.created, k.kid) < (newest_settled.created, newest_settled.kid)]


def create(ctx: Any, bucket: str, gateway_id: str, *, now: float | None = None) -> SealKey:
    """A new key object (never rewritten: ``IfNoneMatch``)."""
    key = _key_of(new_kid(now))
    assert key is not None
    ctx.client("s3").put_object(
        Bucket=bucket, Key=seal_key_key(gateway_id, key.kid),
        Body=secrets.token_bytes(codec.SEAL_KEY_BYTES), ContentType="application/octet-stream",
        IfNoneMatch="*", ServerSideEncryption="AES256")
    reset_cache()
    logger.info("coa seal: gateway %s has a new seal key %s", gateway_id, key.kid)
    return key


def _delete(ctx: Any, bucket: str, gateway_id: str, key: SealKey) -> None:
    """The object and every earlier version of it (the bucket is versioned)."""
    s3 = ctx.client("s3")
    name = seal_key_key(gateway_id, key.kid)
    page = s3.list_object_versions(Bucket=bucket, Prefix=name)
    versions = [v for kind in ("Versions", "DeleteMarkers") for v in page.get(kind) or []
                if v.get("Key") == name]
    for version in versions:
        s3.delete_object(Bucket=bucket, Key=name, VersionId=version["VersionId"])
    if not versions:
        s3.delete_object(Bucket=bucket, Key=name)


def ensure(ctx: Any, bucket: str, gateway_id: str, *, now: float | None = None) -> bool:
    """The gateway's first key, when it has none; True when this call made it."""
    if list_keys(ctx, bucket, gateway_id, fresh=True):
        return False
    create(ctx, bucket, gateway_id, now=now)
    return True


def maintain(ctx: Any, bucket: str, gateway_id: str, *,
             now: float | None = None) -> dict[str, Any]:
    """One pass of the schedule for a gateway that HAS keys (one without is left alone: its
    first key is made where the interceptor is set up — the bootstrap stage, the attach
    step): a new key when the newest is ``ROTATE_EVERY_S`` old, and the keys nothing can be
    presented under any more deleted. Returns ``{"created": kid | None, "retired": [kid]}``."""
    wall = time.time() if now is None else now
    keys = list_keys(ctx, bucket, gateway_id, fresh=True)
    out: dict[str, Any] = {"created": None, "retired": []}
    if not keys:
        return out
    if wall - keys[-1].created >= ROTATE_EVERY_S:
        made = create(ctx, bucket, gateway_id, now=wall)
        out["created"] = made.kid
        keys = sorted({*keys, made}, key=lambda k: (k.created, k.kid))
    # past this point nothing raises: the caller must learn of a key this pass made, to take
    # it back if the bundle that would name it is not written. What could
    # not be retired now is retired by a later pass
    try:
        for key in retired(keys, wall):
            _delete(ctx, bucket, gateway_id, key)
            out["retired"].append(key.kid)
            logger.info("coa seal: gateway %s retired seal key %s", gateway_id, key.kid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("coa seal: gateway %s — an old seal key could not be retired (%s); "
                       "left to the next pass", gateway_id, type(exc).__name__)
    if out["retired"]:
        reset_cache()
    return out


def rotate(ctx: Any, bucket: str, gateway_id: str, *, now: float | None = None) -> SealKey:
    """A new key now (an operator's rotation). It is sealed with once it is
    ``ACTIVATE_AFTER_S`` old; the one before it goes ``RETIRE_AFTER_S`` after that."""
    return create(ctx, bucket, gateway_id, now=now)


def discard(ctx: Any, bucket: str, gateway_id: str, key: SealKey | str) -> None:
    """Take back a key just made — a rotation whose bundle could not be written: the hub
    must never come to seal with a key the interceptor was not told of."""
    made = _key_of(key) if isinstance(key, str) else key
    if made is None:
        return
    _delete(ctx, bucket, gateway_id, made)
    reset_cache()
    logger.warning("coa seal: gateway %s — seal key %s taken back", gateway_id, made.kid)


def bundle_kids(ctx: Any, bucket: str, gateway_id: str) -> list[str]:
    """The key ids the gateway bundle names (what the interceptor loads), oldest first."""
    return [k.kid for k in list_keys(ctx, bucket, gateway_id, fresh=True)]


def _held(slot: tuple[str, str]) -> bool:
    """Is a listing of this gateway's keys, or of what its live bundle names, being served
    from this process's memory right now?"""
    now = time.monotonic()
    with _LOCK:
        return any(held is not None and now - held[0] < LIST_TTL_S
                   for held in (_LISTED.get(slot), _PUBLISHED.get(slot)))


def _chosen(ctx: Any, bucket: str, gateway_id: str, *, fresh: bool) -> SealKey:
    try:
        keys = list_keys(ctx, bucket, gateway_id, fresh=fresh)
    except ClientError:
        raise SealUnavailable("seal_key_unreadable") from None
    if not keys:
        raise SealUnavailable("seal_key_missing")
    # only what the live bundle names: a key in the bucket no bundle names is not one the
    # interceptor holds
    named = published_kids(ctx, bucket, gateway_id, fresh=fresh)
    chosen = sealing_key([key for key in keys if key.kid in named])
    if chosen is None:
        raise SealUnavailable("seal_key_unpublished")
    return chosen


def key_for_sealing(ctx: Any, bucket: str, gateway_id: str) -> tuple[str, bytes]:
    """``(kid, key bytes)`` to seal with now. Raises ``SealUnavailable``: ``seal_key_missing``
    (the gateway has none), ``seal_key_unpublished`` (none the live bundle names) or
    ``seal_key_unreadable`` (S3 would not hand it over).

    "None" is never said from memory: the first key of a gateway and the bundle that names
    it are made by ANOTHER process (the attach step, the bootstrap stage), so a listing this
    process took just before is empty for up to ``LIST_TTL_S`` after the gateway reads
    "attached" — and every data call of those seconds would be refused, ``seal_unavailable``.
    Before refusing, the bucket and the live bundle are
    read again; the key is still chosen among what the live bundle names."""
    remembered = _held((bucket, gateway_id))
    try:
        chosen = _chosen(ctx, bucket, gateway_id, fresh=False)
    except SealUnavailable as unavailable:
        if not remembered or unavailable.code not in ("seal_key_missing",
                                                      "seal_key_unpublished"):
            raise
        chosen = _chosen(ctx, bucket, gateway_id, fresh=True)
    slot = (bucket, gateway_id, chosen.kid)
    with _LOCK:
        held = _BYTES.get(slot)
    if held is None:
        try:
            held = ctx.client("s3").get_object(
                Bucket=bucket, Key=seal_key_key(gateway_id, chosen.kid))["Body"].read()
        except ClientError:
            reset_cache()  # perhaps retired by another process: list again next time
            raise SealUnavailable("seal_key_unreadable") from None
        if len(held) != codec.SEAL_KEY_BYTES:
            raise SealUnavailable("seal_key_unreadable")
        with _LOCK:
            _BYTES[slot] = held
    return chosen.kid, held


def sealed_claim(claims: dict[str, Any], *, token: str, sub: str, ref: dict[str, Any],
                 key: tuple[str, bytes], data_key: str | None = None,
                 data_key_required: bool = False) -> dict[str, Any]:
    """The ``coa`` claim that carries ``token`` — for THESE claims: the sealed value is bound
    to their ``jti`` / ``ws`` / ``agt`` and to ``sub``.

    ``data_key`` — the ARN the attach step recorded for the gateway — : ``token`` is first
    encrypted for the data service under it, and the envelope is what is sealed. Raises
    ``SealUnavailable`` when that cannot be done; the clear token is then NOT sealed.

    ``data_key_required`` — this environment encrypts for the data service and the gateway
    has no key (``GatewaySeal``): nothing is sealed (``data_key_missing``). The clear token
    is sealed only where no key is required and none is recorded."""
    kid, material = key
    if not data_key and data_key_required:
        raise SealUnavailable("data_key_missing")
    if data_key:
        from app.services import coa_data_seal

        try:
            token = coa_data_seal.seal(token, claims=claims, sub=sub, key_arn=data_key)
        except coa_data_seal.SealFailed as failed:
            raise SealUnavailable(failed.code) from None
    sealed = codec.seal_token(token, key=material, aad=codec.seal_aad(claims, sub=sub, kid=kid))
    out: dict[str, Any] = {"sub": sub, "k": kid, "v": sealed}
    shown = {name: ref[name] for name in ("sessionId", "turn", "entry") if ref.get(name)}
    if shown:
        out["ref"] = shown
    return out


@dataclass(frozen=True)
class GatewaySeal:
    """Where the seal keys of one workspace's gateway are: what a delegation needs to seal
    a token for the calls an agent of that workspace makes."""

    ctx: Any
    bucket: str
    gateway_id: str
    # the data service's KMS key recorded for the gateway (its ARN), or None: read with
    # "attached", from the same row
    data_key: str | None = None
    # no key for THIS gateway while another gateway of the hub has one: the environment
    # encrypts for the data service, and a clear token is not sealed for a gateway that
    # merely came to read "attached" another way (a policy engine attached in the console
    # to a gateway made anew). Nothing is sealed until the attach step records the key.
    data_key_required: bool = False

    def key(self) -> tuple[str, bytes]:
        return key_for_sealing(self.ctx, self.bucket, self.gateway_id)


def for_workspace(workspace: Any) -> GatewaySeal | None:
    """The SEALED path of a workspace — its gateway's interceptor is, by the hub's ledger,
    verified attached (``policy_gateway_state``: written by the attach step after its
    read-back) — or ``None``: no interceptor there, so nothing would open a sealed token,
    no person's token is traded and nobody reads data through that gateway
    (``coa_delegation.REASON_INTERCEPTOR_MISSING``). An agent's code has no say in it —
    where the interceptor is attached it discards whatever the runtime carries."""
    from app.core.db import SessionLocal
    from app.services import policy_gateway_state

    resources = getattr(workspace, "resources", None) or {}
    gateway_id = str(resources.get("gateway_id") or "")
    bucket = str(resources.get("artifacts_bucket") or "")
    if not gateway_id or not bucket:
        return None
    db = SessionLocal()
    try:
        attached = policy_gateway_state.gateway_interceptor_attached(db, gateway_id)
        data_key = policy_gateway_state.data_key(db, gateway_id) if attached else None
        required = bool(attached and not data_key
                        and policy_gateway_state.gateways_with_data_key(db))
    finally:
        db.close()
    return GatewaySeal(ctx=workspace, bucket=bucket, gateway_id=gateway_id, data_key=data_key,
                       data_key_required=required) if attached else None


def reason_claim(why: str) -> dict[str, Any]:
    """The ``coa`` claim of a person's turn the hub had no token to seal for."""
    return {"why": why}
