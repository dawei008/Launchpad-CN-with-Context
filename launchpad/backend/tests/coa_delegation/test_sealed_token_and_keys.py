"""The sealed path's token and keys: a declared peer presenting the turn's token reads no
data, the agent named to COA is the IAM caller, a container behind the live bundle catches
up, the hub's role redeems only a token signed for the hub, and the function reads for a
key only when the key id is unknown."""

from __future__ import annotations

from tests.coa_delegation.conftest import (  # noqa: F401 — fixtures
    COA_REF,
    admin,
    app,
    browser,
    carrier_on,
    data,
    make_agent,
    principal_of,
    provider,
    signed_in,
    turn,
)
from tests.coa_delegation.test_sealed_turn import (  # noqa: F401 — fixtures and helpers
    BUCKET,
    GW,
    WS,
    Interceptor,
    _principal_of_payload,
    attached,
    coa_target,
    s3,
    sealed_turn,
)
from tests.policy_principal.conftest import signer  # noqa: F401 — fixture


def test_a_declared_peer_presenting_the_turns_token_reads_no_data(
        browser, provider, admin, data, carrier_on, attached):  # noqa: F811
    user = signed_in(browser, provider, admin)
    peer = make_agent("zip_runtime", name="peer")
    agent = make_agent("harness", tools=[COA_REF, {"type": "a2a", "name": "peer",
                                                   "config": {"agent_id": peer.id}}])
    sealed_turn(agent, principal_of(user))
    token = _principal_of_payload(data)

    # the peer's own execution role presents the token of the OTHER agent's turn
    out = Interceptor(attached, carrier_on, peer).call(token)

    assert "transformedGatewayRequest" not in out, (
        "the person's COA token was written on a call made by a declared peer: "
        + str(out["transformedGatewayRequest"]["body"]["params"]["_meta"]["coa/caller-ref"]))


def test_the_refusal_says_why_and_the_turns_own_agent_still_reads(
        browser, provider, admin, data, carrier_on, attached):  # noqa: F811
    """The peer is refused as a call that carries no token of the person — nothing is opened
    for it — while the agent the token was signed for is served from the same token."""
    user = signed_in(browser, provider, admin)
    peer = make_agent("zip_runtime", name="peer")
    agent = make_agent("harness", tools=[COA_REF, {"type": "a2a", "name": "peer",
                                                   "config": {"agent_id": peer.id}}])
    sealed_turn(agent, principal_of(user))
    token = _principal_of_payload(data)

    theirs = Interceptor(attached, carrier_on, peer)
    out = theirs.call(token)
    error = out["transformedGatewayResponse"]["body"]["error"]
    assert error["data"]["reason_code"] == "coa_identity_required"
    assert "an agent called by another agent" in error["message"]
    (line,) = [row["launchpad.policy.decision"] for row in theirs.lines]
    assert (line["decision"], line["reason"]) == ("deny", "coa_identity_required:no_user_token")
    assert line["agent_id"] == peer.id

    own = Interceptor(attached, carrier_on, agent).call(token)
    sent = own["transformedGatewayRequest"]["body"]["params"]["_meta"]
    assert sent["coa/caller-ref"]["agentId"] == agent.id and sent["coa/user-token"].count(".") == 2


def test_the_agent_named_to_coa_is_the_iam_caller_not_what_the_runtime_says(
        browser, provider, admin, data, carrier_on, attached):  # noqa: F811
    """``coa/caller-ref.agentId`` is the agent this function identified from the IAM caller.
    What the runtime writes under that key — another agent's id, another person's subject —
    never reaches COA."""
    user = signed_in(browser, provider, admin)
    other = make_agent("zip_runtime", name="other")
    agent = make_agent("zip_runtime")
    sealed_turn(agent, principal_of(user))
    token = _principal_of_payload(data)

    out = Interceptor(attached, carrier_on, agent).call(token, carried={
        "coa/caller-ref": {"agentId": other.id, "userSub": "somebody-else", "entry": "api"},
        "coa/user-token": "forged.by.runtime"})
    sent = out["transformedGatewayRequest"]["body"]["params"]["_meta"]
    assert sent["coa/caller-ref"]["agentId"] == agent.id != other.id
    assert sent["coa/caller-ref"]["userSub"] != "somebody-else"
    assert sent["coa/caller-ref"].get("entry") != "api"
    assert sent["coa/user-token"] != "forged.by.runtime"


def _counting(world, fetch=None) -> list[str]:
    """Every object the interceptor's bundle source reads from now on (its keys)."""
    reads: list[str] = []
    inner = fetch or world.deps.source.fetch

    def counted(bucket, key):
        reads.append(key)
        return inner(bucket, key)

    world.deps.source.fetch = counted
    return reads


def _as_next_version(fetch):
    """``fetch`` of a world built now, served as bundle version 2 (the helper always builds
    version 1; a bundle that names a new key is a NEW version, and only a pointer that moved
    forward is followed)."""
    import json

    from app.policy.interceptor.bundle import bundle_key, pointer, pointer_key

    def served(bucket, key):
        if key == pointer_key(GW):
            return json.dumps(pointer(GW, 2, "t")).encode()
        if key == bundle_key(GW, 2):
            raw = json.loads(fetch(bucket, bundle_key(GW, 1)))
            return json.dumps(raw | {"version": 2}).encode()
        return fetch(bucket, key)

    return served


def _later(world, seconds: float) -> None:
    """Move the bundle source's clock forward (the handler's own clock is untouched)."""
    clock = world.deps.source.clock
    world.deps.source.clock = lambda: clock() + seconds


def test_a_container_behind_the_live_bundle_catches_up_instead_of_refusing(
        browser, provider, admin, data, carrier_on, attached):  # noqa: F811
    """The hub seals only with a key the live bundle names; a container whose cached bundle
    is from before that key was published reads the live bundle once and opens the token.
    A key the live bundle does not name either stays a refusal."""
    import time

    from app.services import coa_seal
    from tests.policy_fakes import publish_seal_keys

    user = signed_in(browser, provider, admin)
    agent = make_agent("zip_runtime")
    behind = Interceptor(attached, carrier_on, agent)  # its bundle names the first key only
    sealed_turn(agent, principal_of(user))
    first = _principal_of_payload(data)
    assert "transformedGatewayRequest" in behind.call(first)  # the bundle is loaded and fresh

    # a rotation: a second key, published, old enough to be sealed with
    second_key = coa_seal.create(WS, BUCKET, GW, now=time.time() - 2 * coa_seal.ACTIVATE_AFTER_S)
    publish_seal_keys(WS, BUCKET, GW)
    sealed_turn(agent, principal_of(user))
    token = _principal_of_payload(data)
    assert token != first

    # the live bundle is not readable from this container: the key stays unknown, refused
    refused = behind.call(token)
    assert "transformedGatewayRequest" not in refused
    assert behind.lines[-1]["launchpad.policy.decision"]["reason"] == (
        "coa_identity_required:sealed_token_unreadable")

    # the live bundle names the key — and for the bundle's time to live the miss is
    # remembered: no read, still refused
    live = Interceptor(attached, carrier_on, agent)
    reads = _counting(behind, _as_next_version(live.deps.source.fetch))
    assert "transformedGatewayRequest" not in behind.call(token) and reads == []
    # past it: one read, and the person's call goes through
    _later(behind, behind.deps.source.ttl_s + 1)
    sent = behind.call(token)["transformedGatewayRequest"]["body"]["params"]["_meta"]
    assert sent["coa/user-token"].count(".") == 2
    assert sent["coa/caller-ref"]["agentId"] == agent.id
    assert second_key.kid in behind.deps.source.get()[0].seal_keys


def test_the_hubs_role_redeems_only_a_token_signed_for_the_hub(
        browser, provider, admin, data, carrier_on, attached):  # noqa: F811
    """No exception for the hub's own role: presenting an AGENT's turn token under it is the
    same as a peer presenting it. (The console's own tool call carries a token signed for
    ``hub`` and is served — ``test_sealed_turn``.)"""
    user = signed_in(browser, provider, admin)
    agent = make_agent("zip_runtime")
    sealed_turn(agent, principal_of(user))
    token = _principal_of_payload(data)
    world = Interceptor(attached, carrier_on, agent)
    hub_role = "arn:aws-cn:iam::111122223333:role/launchpad-cn-ops-cn-northwest-1-t1"

    out = world.call(token, arn=hub_role)
    assert "transformedGatewayRequest" not in out
    line = world.lines[-1]["launchpad.policy.decision"]
    assert (line["decision"], line["reason"]) == ("deny", "coa_identity_required:no_user_token")
    # the agent itself is served from the same token
    assert "transformedGatewayRequest" in world.call(token)


def _second_key_turn(browser, provider, admin, data, attached, agent):  # noqa: F811
    """A turn whose token is sealed under a key published AFTER the first one: ``(token of
    the first key, token of the second key, the second key)``."""
    import time

    from app.services import coa_seal
    from tests.policy_fakes import publish_seal_keys

    user = signed_in(browser, provider, admin)
    sealed_turn(agent, principal_of(user))
    first = _principal_of_payload(data)
    second_key = coa_seal.create(WS, BUCKET, GW, now=time.time() - 2 * coa_seal.ACTIVATE_AFTER_S)
    publish_seal_keys(WS, BUCKET, GW)
    sealed_turn(agent, principal_of(user))
    return first, _principal_of_payload(data), second_key


def test_a_key_the_read_did_not_bring_is_not_read_for_on_every_call(
        browser, provider, admin, data, carrier_on, attached):  # noqa: F811
    """A published key this container cannot get (its object gone, a permission): the first
    call reads once and is refused; the calls after it are refused WITHOUT reading until the
    bundle's time to live is over — not three or four S3 reads per call."""
    agent = make_agent("zip_runtime")
    behind = Interceptor(attached, carrier_on, agent)
    first, token, _key = _second_key_turn(browser, provider, admin, data, attached, agent)
    assert "transformedGatewayRequest" in behind.call(first)  # loaded, fresh
    reads = _counting(behind)

    assert "transformedGatewayRequest" not in behind.call(token)
    once = len(reads)
    assert once >= 1 and any(key.endswith("current.json") for key in reads)
    for _ in range(5):
        assert "transformedGatewayRequest" not in behind.call(token)
    assert len(reads) == once, reads[once:]
    assert behind.lines[-1]["launchpad.policy.decision"]["reason"] == (
        "coa_identity_required:sealed_token_unreadable")
    # the first key's token is served all along: the miss is that key id's, nobody else's
    assert "transformedGatewayRequest" in behind.call(first)
    # after the time to live it asks again — once
    _later(behind, behind.deps.source.ttl_s + 1)
    assert "transformedGatewayRequest" not in behind.call(token)
    assert once < len(reads) <= 2 * once + 2


def test_the_read_for_a_key_does_not_follow_a_pointer_that_moved_backwards(
        browser, provider, admin, data, carrier_on, attached):  # noqa: F811
    """The read is the ordinary one, not the forced one of an engine set mismatch: an older
    bundle behind the pointer is not loaded for it."""
    import json

    from app.policy.interceptor.bundle import bundle_key, pointer, pointer_key

    agent = make_agent("zip_runtime")
    behind = Interceptor(attached, carrier_on, agent)
    first, token, _key = _second_key_turn(browser, provider, admin, data, attached, agent)
    assert "transformedGatewayRequest" in behind.call(first)
    loaded = behind.deps.source.get()[0]
    inner = behind.deps.source.fetch
    older = json.dumps(pointer(GW, loaded.version - 1, "t")).encode()
    asked: list[str] = []

    def backwards(bucket, key):
        asked.append(key)
        return older if key == pointer_key(GW) else inner(bucket, key)

    behind.deps.source.fetch = backwards
    assert "transformedGatewayRequest" not in behind.call(token)
    assert pointer_key(GW) in asked and bundle_key(GW, loaded.version - 1) not in asked
    assert behind.deps.source.get()[0].version == loaded.version
    assert behind.deps.source.last_error == "pointer_behind_loaded"
    assert "transformedGatewayRequest" in behind.call(first)


def test_only_an_unknown_key_id_makes_the_function_read(
        browser, provider, admin, data, carrier_on, attached):  # noqa: F811
    """A sealed value that does not open under a key the container HOLDS — another binding,
    altered bytes, the wrong key bytes — is refused and nothing is read for it."""
    user = signed_in(browser, provider, admin)
    agent = make_agent("zip_runtime")
    world = Interceptor(attached, carrier_on, agent)
    sealed_turn(agent, principal_of(user))
    token = _principal_of_payload(data)
    assert "transformedGatewayRequest" in world.call(token)
    bundle = world.deps.source.get()[0]
    (kid,) = bundle.seal_keys
    bundle.seal_keys[kid] = bytes(32)  # the container holds the key id with other bytes
    reads = _counting(world)

    assert "transformedGatewayRequest" not in world.call(token)
    assert world.lines[-1]["launchpad.policy.decision"]["reason"] == (
        "coa_identity_required:sealed_token_unreadable")
    assert reads == []



def test_a_miss_is_that_key_ids_and_no_other_keys(
        browser, provider, admin, data, carrier_on, attached):  # noqa: F811
    """One key this container could not get does not stop it reading for ANOTHER key it
    does not hold yet: the remembered miss is per key id."""
    import time

    from app.services import coa_seal
    from tests.policy_fakes import publish_seal_keys

    agent = make_agent("zip_runtime")
    behind = Interceptor(attached, carrier_on, agent)
    first, second, _key = _second_key_turn(browser, provider, admin, data, attached, agent)
    assert "transformedGatewayRequest" in behind.call(first)
    assert "transformedGatewayRequest" not in behind.call(second)  # a miss, remembered

    # a third key, published in a new bundle version, sealed with at once
    third_key = coa_seal.create(WS, BUCKET, GW, now=time.time() - coa_seal.ACTIVATE_AFTER_S - 20)
    publish_seal_keys(WS, BUCKET, GW)
    sealed_turn(agent, principal_of(signed_in(browser, provider, admin)))
    third = _principal_of_payload(data)
    live = Interceptor(attached, carrier_on, agent)
    behind.deps.source.fetch = _as_next_version(live.deps.source.fetch)

    sent = behind.call(third)["transformedGatewayRequest"]["body"]["params"]["_meta"]
    assert sent["coa/user-token"].count(".") == 2
    assert third_key.kid in behind.deps.source.get()[0].seal_keys
