"""The gateway's seal keys (``services/coa_seal.py``; contract amendment 18): where they are
kept, which one the hub seals with, how two keys live side by side during a rotation, and
what the interceptor's bundle source loads.
"""

from __future__ import annotations

import json

import pytest
from botocore.exceptions import ClientError

from app.policy.contracts import codec
from app.policy.interceptor.bundle import (
    bundle_key,
    parse_bundle,
    pointer_key,
    seal_key_key,
)
from app.services import coa_seal
from tests.policy_fakes import FakeS3, publish_seal_keys
from tests.policy_principal.conftest import hmac_key, signer  # noqa: F401 — fixtures
from tests.policy_principal.test_interceptor import BUCKET, GW, World

T0 = 1_900_000_000


class Ctx:
    def __init__(self) -> None:
        self.s3 = FakeS3()

    def client(self, name: str):
        assert name == "s3"
        return self.s3


@pytest.fixture(autouse=True)
def _fresh_cache():
    coa_seal.reset_cache()
    yield
    coa_seal.reset_cache()


@pytest.fixture
def ctx() -> Ctx:
    return Ctx()


def _kids(ctx: Ctx) -> list[str]:
    return [k.kid for k in coa_seal.list_keys(ctx, BUCKET, GW, fresh=True)]


# ── where a key is, and what it is ────────────────────────────────────────────


def test_the_first_key_is_made_once_and_never_rewritten(ctx):
    assert coa_seal.ensure(ctx, BUCKET, GW, now=T0) is True
    (kid,) = _kids(ctx)
    body = ctx.s3.objects[(BUCKET, f"policy/gateway/{GW}/seal-keys/{kid}")]
    assert len(body) == codec.SEAL_KEY_BYTES == 32
    assert codec.SEAL_KID_RE.match(kid) and kid.startswith(f"s{T0}-")
    assert coa_seal.ensure(ctx, BUCKET, GW, now=T0 + 5) is False
    assert _kids(ctx) == [kid]
    (put,) = [c for c in ctx.s3.calls if "seal-keys/" in c["Key"]]
    assert put["IfNoneMatch"] == "*" and put["ServerSideEncryption"] == "AES256"


def test_two_keys_never_hold_the_same_bytes(ctx):
    one = coa_seal.create(ctx, BUCKET, GW, now=T0)
    two = coa_seal.create(ctx, BUCKET, GW, now=T0)
    assert one.kid != two.kid
    assert ctx.s3.objects[(BUCKET, seal_key_key(GW, one.kid))] != \
        ctx.s3.objects[(BUCKET, seal_key_key(GW, two.kid))]


def test_an_object_that_is_not_named_like_a_key_is_not_a_key(ctx):
    coa_seal.ensure(ctx, BUCKET, GW, now=T0)
    for name in ("README", "s12-zz", "S1900000000-0a1b2c3d", "s1900000000-0a1b2c3d.bak"):
        ctx.s3.objects[(BUCKET, f"policy/gateway/{GW}/seal-keys/{name}")] = b"x" * 32
    ctx.s3.objects[(BUCKET, f"policy/gateway/other-gw/seal-keys/s{T0}-0a1b2c3d")] = b"y" * 32
    assert len(_kids(ctx)) == 1


# ── which key seals; two keys side by side ────────────────────────────────────


def test_a_gateways_only_key_seals_at_once(ctx):
    coa_seal.ensure(ctx, BUCKET, GW, now=T0)
    keys = coa_seal.list_keys(ctx, BUCKET, GW)
    assert coa_seal.sealing_key(keys, T0) == keys[0]
    assert coa_seal.sealing_key([], T0) is None


def test_a_new_key_does_not_seal_until_every_interceptor_holds_it(ctx):
    old = coa_seal.create(ctx, BUCKET, GW, now=T0)
    new = coa_seal.rotate(ctx, BUCKET, GW, now=T0 + 10_000)
    keys = coa_seal.list_keys(ctx, BUCKET, GW, fresh=True)
    assert [k.kid for k in keys] == [old.kid, new.kid]
    just_before = T0 + 10_000 + coa_seal.ACTIVATE_AFTER_S - 1
    assert coa_seal.sealing_key(keys, just_before) == old
    assert coa_seal.sealing_key(keys, just_before + 1) == new
    # the window is longer than the interceptor needs to have read the bundle naming it
    from app.policy.interceptor.bundle import DEFAULT_MAX_STALE_S, DEFAULT_TTL_S
    assert coa_seal.ACTIVATE_AFTER_S > DEFAULT_TTL_S + DEFAULT_MAX_STALE_S


def test_an_old_key_goes_only_when_nothing_sealed_under_it_can_still_be_presented(ctx):
    old = coa_seal.create(ctx, BUCKET, GW, now=T0)
    new = coa_seal.rotate(ctx, BUCKET, GW, now=T0 + 10_000)
    sealing_since = T0 + 10_000 + coa_seal.ACTIVATE_AFTER_S
    keys = coa_seal.list_keys(ctx, BUCKET, GW, fresh=True)
    assert coa_seal.retired(keys, sealing_since + coa_seal.RETIRE_AFTER_S - 1) == []
    assert coa_seal.retired(keys, sealing_since + coa_seal.RETIRE_AFTER_S) == [old]
    assert coa_seal.retired([new], T0 + 10**7) == []  # the last key is never retired
    # longer than the longest principal token plus the verifier's skew
    assert coa_seal.RETIRE_AFTER_S > codec.MAX_TTL_S + codec.CLOCK_SKEW_S


def test_the_schedule_makes_a_key_a_week_on_and_retires_the_one_before(ctx):
    coa_seal.ensure(ctx, BUCKET, GW, now=T0)
    (first,) = _kids(ctx)
    week = T0 + coa_seal.ROTATE_EVERY_S
    assert coa_seal.maintain(ctx, BUCKET, GW, now=week - 1) == {"created": None, "retired": []}
    made = coa_seal.maintain(ctx, BUCKET, GW, now=week)
    assert made["created"] and made["retired"] == [] and _kids(ctx) == [first, made["created"]]
    # both are there for the whole window …
    during = week + coa_seal.ACTIVATE_AFTER_S + coa_seal.RETIRE_AFTER_S - 1
    assert coa_seal.maintain(ctx, BUCKET, GW, now=during) == {"created": None, "retired": []}
    # … and then the first is gone, every version of it
    after = coa_seal.maintain(ctx, BUCKET, GW, now=during + 1)
    assert after == {"created": None, "retired": [first]}
    assert _kids(ctx) == [made["created"]]
    assert (BUCKET, seal_key_key(GW, first)) not in ctx.s3.objects


def test_the_schedule_leaves_a_gateway_without_keys_alone(ctx):
    assert coa_seal.maintain(ctx, BUCKET, GW, now=T0) == {"created": None, "retired": []}
    assert _kids(ctx) == []


def test_the_key_the_hub_seals_with_and_a_gateway_without_one(ctx):
    with pytest.raises(coa_seal.SealUnavailable) as none:
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert none.value.code == "seal_key_missing"
    coa_seal.ensure(ctx, BUCKET, GW)
    # a key no live bundle names is not sealed with, whatever its age
    with pytest.raises(coa_seal.SealUnavailable) as unpublished:
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert unpublished.value.code == "seal_bundle_unreadable"
    publish_seal_keys(ctx, BUCKET, GW)
    kid, material = coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert material == ctx.s3.objects[(BUCKET, seal_key_key(GW, kid))]
    ctx.s3.objects[(BUCKET, seal_key_key(GW, kid))] = b"short"
    coa_seal.reset_cache()
    with pytest.raises(coa_seal.SealUnavailable) as bad:
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert bad.value.code == "seal_key_unreadable"


def test_a_key_s3_will_not_hand_over_is_unreadable_not_an_error(ctx, monkeypatch):
    coa_seal.ensure(ctx, BUCKET, GW)
    publish_seal_keys(ctx, BUCKET, GW)
    get_object = ctx.s3.get_object

    def refused(**kw):
        if "/seal-keys/" in kw["Key"]:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetObject")
        return get_object(**kw)

    monkeypatch.setattr(ctx.s3, "get_object", refused)
    with pytest.raises(coa_seal.SealUnavailable) as bad:
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert bad.value.code == "seal_key_unreadable"
    # … and a bundle S3 will not hand over means nothing is known to be published

    def all_refused(**_kw):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetObject")

    monkeypatch.setattr(ctx.s3, "get_object", all_refused)
    coa_seal.reset_cache()
    with pytest.raises(coa_seal.SealUnavailable) as none:
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert none.value.code == "seal_bundle_unreadable"


# ── the claim ─────────────────────────────────────────────────────────────────


def test_the_claim_opens_only_inside_the_claims_it_was_sealed_for(ctx):
    coa_seal.ensure(ctx, BUCKET, GW)
    publish_seal_keys(ctx, BUCKET, GW)
    key = coa_seal.key_for_sealing(ctx, BUCKET, GW)
    claims = {"jti": "j" * 32, "ws": "ws_1", "agt": "ag_1"}
    claim = coa_seal.sealed_claim(claims, token="a.b.c", sub="sub-ada", key=key,
                                  ref={"sessionId": "ses_1", "turn": "t1", "entry": "console",
                                       "agentId": "ignored", "noUserReason": "ignored"})
    assert set(claim) == {"sub", "k", "v", "ref"} and claim["k"] == key[0]
    assert claim["ref"] == {"sessionId": "ses_1", "turn": "t1", "entry": "console"}
    opened = codec.open_token(claim["v"], key=key[1],
                              aad=codec.seal_aad(claims, sub="sub-ada", kid=key[0]))
    assert opened == "a.b.c"
    for other in ({**claims, "jti": "k" * 32}, {**claims, "ws": "ws_2"},
                  {**claims, "agt": "ag_2"}):
        with pytest.raises(codec.SealError):
            codec.open_token(claim["v"], key=key[1],
                             aad=codec.seal_aad(other, sub="sub-ada", kid=key[0]))
    with pytest.raises(codec.SealError):  # … nor beside another person's subject
        codec.open_token(claim["v"], key=key[1],
                         aad=codec.seal_aad(claims, sub="sub-bob", kid=key[0]))
    assert coa_seal.reason_claim("builtin_admin") == {"why": "builtin_admin"}


# ── what the interceptor loads ────────────────────────────────────────────────


def _with_seal(world: World, kids: list[str]) -> None:
    """The hub's next bundle version, naming ``kids``."""
    world.bundle["seal"] = {"keys": kids}
    world.bundle["version"] += 1
    world.publish(world.bundle)


def test_the_bundle_names_the_keys_and_the_source_loads_them(signer, hmac_key):  # noqa: F811
    world = World(signer, hmac_key)
    world.objects[(BUCKET, seal_key_key(GW, "s1900000000-0a1b2c3d"))] = b"A" * 32
    world.objects[(BUCKET, seal_key_key(GW, "s1900000500-0a1b2c3d"))] = b"B" * 32
    _with_seal(world, ["s1900000000-0a1b2c3d", "s1900000500-0a1b2c3d"])
    world.source.refresh(force=True)
    bundle, _key = world.source.get()
    assert bundle.seal_keys == {"s1900000000-0a1b2c3d": b"A" * 32,
                                "s1900000500-0a1b2c3d": b"B" * 32}
    assert "AAAA" not in json.dumps(bundle.raw)  # the bundle itself holds no key


def test_a_bundle_without_the_block_is_the_bundle_it_was(signer, hmac_key):  # noqa: F811
    world = World(signer, hmac_key)
    bundle, _key = world.source.get()
    assert bundle.seal_kids == () and bundle.seal_keys == {}


def test_a_key_that_cannot_be_read_does_not_cost_the_bundle_and_is_asked_again(
        signer, hmac_key):  # noqa: F811
    world = World(signer, hmac_key)
    _with_seal(world, ["s1900000000-0a1b2c3d", "s1900000500-0a1b2c3d"])
    world.objects[(BUCKET, seal_key_key(GW, "s1900000000-0a1b2c3d"))] = b"A" * 32
    world.objects[(BUCKET, seal_key_key(GW, "s1900000500-0a1b2c3d"))] = b"too short"
    world.source.refresh(force=True)
    bundle, _key = world.source.get()
    assert set(bundle.seal_keys) == {"s1900000000-0a1b2c3d"}  # the bundle loaded all the same
    assert world.source.last_error is None
    # the object is right now; the SAME bundle version is confirmed and the key is read
    world.objects[(BUCKET, seal_key_key(GW, "s1900000500-0a1b2c3d"))] = b"B" * 32
    world.source.refresh()
    bundle, _key = world.source.get()
    assert set(bundle.seal_keys) == {"s1900000000-0a1b2c3d", "s1900000500-0a1b2c3d"}


def test_a_key_already_held_is_not_read_again(signer, hmac_key):  # noqa: F811
    world = World(signer, hmac_key)
    world.objects[(BUCKET, seal_key_key(GW, "s1900000000-0a1b2c3d"))] = b"A" * 32
    _with_seal(world, ["s1900000000-0a1b2c3d"])
    world.source.refresh(force=True)
    reads: list[str] = []
    inner = world.source.fetch

    def counting(bucket: str, key: str) -> bytes:
        reads.append(key)
        return inner(bucket, key)

    world.source.fetch = counting
    world.objects[(BUCKET, seal_key_key(GW, "s1900000500-0a1b2c3d"))] = b"B" * 32
    _with_seal(world, ["s1900000000-0a1b2c3d", "s1900000500-0a1b2c3d"])
    world.source.refresh()
    assert seal_key_key(GW, "s1900000500-0a1b2c3d") in reads
    assert seal_key_key(GW, "s1900000000-0a1b2c3d") not in reads


@pytest.mark.parametrize("keys", [
    "s1900000000-0a1b2c3d", ["UPPER"], ["a", "a"], [7], ["x" * 49], {"k": 1},
    [f"s19000000{i:02d}-0a1b2c3d" for i in range(9)],
])
def test_a_bundle_that_names_keys_wrongly_is_not_a_bundle(signer, hmac_key, keys):  # noqa: F811
    world = World(signer, hmac_key)
    raw = json.loads(world.objects[(BUCKET, bundle_key(GW, json.loads(
        world.objects[(BUCKET, pointer_key(GW))])["version"]))])
    raw["seal"] = {"keys": keys}
    with pytest.raises(Exception) as refused:
        parse_bundle(raw, expect_gateway_id=GW)
    assert getattr(refused.value, "code", "") == "bundle_invalid"


# ── only what the live bundle names ─────────────────────────────


def test_the_hub_seals_only_with_a_key_the_live_bundle_names(ctx):
    """A key in the bucket that no published bundle names — its bundle write failed, or
    nothing wrote one — is not a key the interceptor holds, however old it is."""
    import time

    old = coa_seal.create(ctx, BUCKET, GW, now=time.time() - 3 * coa_seal.ACTIVATE_AFTER_S)
    assert publish_seal_keys(ctx, BUCKET, GW) == [old.kid]
    new = coa_seal.create(ctx, BUCKET, GW, now=time.time() - 2 * coa_seal.ACTIVATE_AFTER_S)
    coa_seal.reset_cache()
    # by age alone the new key would be the one to seal with
    assert coa_seal.sealing_key(coa_seal.list_keys(ctx, BUCKET, GW, fresh=True)).kid == new.kid
    assert coa_seal.key_for_sealing(ctx, BUCKET, GW)[0] == old.kid
    # published: now it is
    assert publish_seal_keys(ctx, BUCKET, GW) == [old.kid, new.kid]
    assert coa_seal.key_for_sealing(ctx, BUCKET, GW)[0] == new.kid


def test_a_live_bundle_that_names_no_key_of_the_bucket_seals_nothing(ctx):
    import json

    from app.policy.interceptor.bundle import bundle_key

    coa_seal.ensure(ctx, BUCKET, GW)
    publish_seal_keys(ctx, BUCKET, GW)
    ctx.s3.put_object(Bucket=BUCKET, Key=bundle_key(GW, 1),
                      Body=json.dumps({"attachment": None}).encode())  # a bundle without `seal`
    coa_seal.reset_cache()
    with pytest.raises(coa_seal.SealUnavailable) as none:
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert none.value.code == "seal_key_unpublished"


# ── "none" is never said from memory (the seconds after the attach step) ──────────


def _made_by_another_process(ctx: Ctx, *, published: bool = True) -> str:
    """A key, and the live bundle that names it, written straight to the bucket — as the
    attach step's process writes them: THIS process's memory is not told."""
    kid = coa_seal.new_kid()
    ctx.s3.put_object(Bucket=BUCKET, Key=seal_key_key(GW, kid), Body=bytes(codec.SEAL_KEY_BYTES))
    if published:
        _publish_from_another_process(ctx, [kid])
    return kid


def _publish_from_another_process(ctx: Ctx, kids: list[str]) -> None:
    ctx.s3.put_object(Bucket=BUCKET, Key=bundle_key(GW, 1),
                      Body=json.dumps({"seal": {"keys": kids}}).encode())
    ctx.s3.put_object(Bucket=BUCKET, Key=pointer_key(GW),
                      Body=json.dumps({"key": bundle_key(GW, 1)}).encode())


def _listings(ctx: Ctx, monkeypatch) -> list[str]:
    seen: list[str] = []
    real = ctx.s3.list_objects_v2
    monkeypatch.setattr(ctx.s3, "list_objects_v2",
                        lambda **kwargs: seen.append(kwargs["Prefix"]) or real(**kwargs))
    return seen


def test_a_first_key_another_process_just_made_is_sealed_with_at_once(ctx):
    """The reconciler's pass listed the (empty) prefix; the attach step then made the
    gateway's first key and published it, in its own process. The hub does not refuse the
    next thirty seconds of data calls on the strength of that listing."""
    coa_seal.maintain(ctx, BUCKET, GW)  # the listing this process remembers: no key
    kid = _made_by_another_process(ctx)
    assert coa_seal.key_for_sealing(ctx, BUCKET, GW)[0] == kid


def test_a_bundle_another_process_just_published_is_read_before_refusing(ctx):
    kid = _made_by_another_process(ctx, published=False)
    _publish_from_another_process(ctx, [])  # a live bundle that names no key yet
    with pytest.raises(coa_seal.SealUnavailable) as none:
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert none.value.code == "seal_key_unpublished"  # and that answer is remembered
    _publish_from_another_process(ctx, [kid])
    assert coa_seal.key_for_sealing(ctx, BUCKET, GW)[0] == kid


def test_looking_again_still_seals_only_with_what_the_live_bundle_names(ctx):
    coa_seal.maintain(ctx, BUCKET, GW)
    _made_by_another_process(ctx, published=False)  # in the bucket, named by no bundle
    with pytest.raises(coa_seal.SealUnavailable) as none:
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert none.value.code == "seal_bundle_unreadable"
    _publish_from_another_process(ctx, ["s1900000000-00000000"])  # a bundle naming another key
    with pytest.raises(coa_seal.SealUnavailable) as none:
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert none.value.code == "seal_key_unpublished"


def test_a_gateway_without_a_key_costs_one_listing_per_refusal(ctx, monkeypatch):
    """Looking again is for an answer taken from memory; one just read is not read twice,
    and a gateway that really has no key is refused each time after ONE listing."""
    seen = _listings(ctx, monkeypatch)
    for asked in (1, 2, 3):
        with pytest.raises(coa_seal.SealUnavailable) as none:
            coa_seal.key_for_sealing(ctx, BUCKET, GW)
        assert none.value.code == "seal_key_missing" and len(seen) == asked


def test_a_key_that_is_there_is_still_listed_once_per_ttl(ctx, monkeypatch):
    coa_seal.ensure(ctx, BUCKET, GW)
    publish_seal_keys(ctx, BUCKET, GW)
    seen = _listings(ctx, monkeypatch)
    for _ in range(5):
        coa_seal.key_for_sealing(ctx, BUCKET, GW)
    assert len(seen) == 1


def test_the_schedule_reports_a_key_it_made_even_when_retiring_fails(ctx, monkeypatch):
    """The caller takes a new key back when the bundle that would name it is not written —
    so a failure AFTER the key was made must not hide that it was made."""
    coa_seal.create(ctx, BUCKET, GW, now=T0)
    coa_seal.create(ctx, BUCKET, GW, now=T0 + coa_seal.ROTATE_EVERY_S)

    def failing(*_a, **_k):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DeleteObject")

    monkeypatch.setattr(coa_seal, "_delete", failing)
    due = T0 + 2 * coa_seal.ROTATE_EVERY_S + coa_seal.ACTIVATE_AFTER_S + coa_seal.RETIRE_AFTER_S
    done = coa_seal.maintain(ctx, BUCKET, GW, now=due)
    assert done["created"] is not None and done["retired"] == []
    assert done["created"] in _kids(ctx)
