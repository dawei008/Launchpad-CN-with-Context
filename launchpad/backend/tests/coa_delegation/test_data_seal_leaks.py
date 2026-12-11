"""Leak walks with the data service's key recorded (contract amendment 20; review rule 13).

``test_guard.py`` walks real turns and searches everything the hub writes or answers for
the turn's credentials. With a key recorded there is one more thing in the hub's hands — the
plaintext it hands to KMS, and the ciphertext KMS hands back, which is what the gateway and
the data service's runtime may record — so these walks search for all of it, in every
spelling a log line would give bytes: the token and its segments, the packed bytes, the
envelope and its segments, the ciphertext.

The mutant this file exists for: a line in ``coa_data_seal`` that logs the bytes handed to
KMS as base64. A search for the token's own segments does not find them in that line.
"""

# ruff: noqa: F811 — the `plane` fixture is imported by name and is a test parameter below
from __future__ import annotations

import base64
import json
import logging

from botocore.exceptions import ClientError

from app.policy.contracts import codec
from app.services import coa_data_seal
from tests.coa_delegation.conftest import DATA_KEY, Interceptor, make_agent, signed_in
from tests.coa_delegation.test_guard import (  # noqa: F401 — `plane` is a fixture
    RESOURCES,
    SID,
    assert_absent,
    ledger_dump,
    logs_of,
    packed_forms,
    plane,
    principal_tokens,
)
from tests.conftest import set_default_resources

MARK = "do-not-log-this-text"


def envelope_needles(kms, envelopes: list[str]) -> dict[str, str]:
    """What only exists because of the envelope: KMS's ciphertexts, the plaintexts KMS was
    handed, the envelopes the interceptor would write and their segments."""
    found: dict[str, str] = {}
    for n, blob in enumerate(kms.blobs):
        found |= {f"ciphertext {n}, base64": base64.b64encode(blob).decode(),
                  f"ciphertext {n}, base64url": codec.b64url(blob),
                  f"ciphertext {n}, hex": blob.hex()}
    for n, request in enumerate(kms.requests):
        plaintext = request["Plaintext"]
        found |= {f"plaintext {n}, base64": base64.b64encode(plaintext).decode(),
                  f"plaintext {n}, base64url": codec.b64url(plaintext),
                  f"plaintext {n}, hex": plaintext.hex(),
                  f"plaintext {n}, as Python prints bytes": repr(plaintext)[2:-1]}
    for n, envelope in enumerate(envelopes):
        _prefix, head, blob = envelope.split(".")
        found |= {f"envelope {n}": envelope, f"envelope {n}'s context": head,
                  f"envelope {n}'s ciphertext": blob}
    return found


def test_a_chat_turn_sealed_for_the_data_service_leaves_nothing_of_it_anywhere(
        browser, provider, admin, plane, carrier_on, attached, data_key, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    set_default_resources(RESOURCES)
    agent = make_agent()
    answers = []
    for prompt in ("What is the revenue by region?", "And last month?"):
        res = browser.post(f"/api/chat/{agent.id}", json={"prompt": prompt, "session_id": SID})
        assert res.status_code == 200, res.text
        answers.append(res.text)
    for path in (f"/api/chat/{agent.id}/history?session_id={SID}",
                 f"/api/chat/{agent.id}/sessions", "/api/auth/status", "/api/agents",
                 f"/api/agents/{agent.id}"):
        res = browser.get(path)
        assert res.status_code == 200, (path, res.text)
        answers.append(res.text)

    assert len(plane.calls) == 2 and len(data_key.requests) == 2
    principals = principal_tokens(plane.calls)
    gate = Interceptor(attached, carrier_on, agent)
    envelopes = []
    for call, principal, token in zip(plane.calls, principals, provider.access_tokens,
                                      strict=True):
        opened = gate.call(principal)["transformedGatewayRequest"]["body"]["params"]["_meta"]
        envelope = opened["coa/user-token"]
        envelopes.append(envelope)
        # the interceptor wrote an envelope, and the data service's half opens it to the token
        assert envelope.startswith("lpe1.") and data_key.opened(envelope)[0] == token
        # the Runtime request: the principal token in its one slot, and outside that slot
        # nothing of the token, of what KMS was handed or of what it handed back
        payload = json.loads(call["payload"])
        rest = {key: value for key, value in call.items() if key != "payload"}
        outside = {**payload, "launchpad": {k: v for k, v in payload["launchpad"].items()
                                            if k != "principal"}}
        for what, needle in envelope_needles(data_key, [envelope]).items():
            assert needle not in repr(rest) + json.dumps(outside), f"{what} is in the request"
        # … and the envelope itself is not readable in the request at all: it is sealed
        assert envelope not in call["payload"].decode()
        assert envelope.split(".")[2] not in call["payload"].decode()

    logs = logs_of(caplog)
    assert "sealed for the gateway" in logs
    haystacks = {"logs": logs, "ledger": ledger_dump(), "answers": "\n".join(answers),
                 "cookies": repr(dict(browser.cookies))}
    assert_absent(provider, principals, **haystacks)
    for what, needle in envelope_needles(data_key, envelopes).items():
        for where, text in haystacks.items():
            assert needle not in text, f"{what} reached {where}"
    # the needles are the values this walk really handled
    needles = envelope_needles(data_key, envelopes)
    assert len(needles) == 2 * 3 + 2 * 4 + 2 * 3 and all(len(n) > 40 for n in needles.values())
    assert data_key.requests[0]["Plaintext"] == codec.packed_token(provider.access_tokens[0])
    assert user.id


def test_a_turn_whose_key_does_not_answer_leaks_nothing_and_says_why_by_a_code(
        browser, provider, admin, plane, carrier_on, attached, data_key, caplog):
    caplog.set_level(logging.DEBUG)
    signed_in(browser, provider, admin)
    set_default_resources(RESOURCES)
    agent = make_agent()
    data_key.fail = ClientError({"Error": {"Code": "DisabledException", "Message": MARK}},
                                "Encrypt")
    res = browser.post(f"/api/chat/{agent.id}", json={"prompt": "revenue?", "session_id": SID})
    assert res.status_code == 200 and len(plane.calls) == 1
    principals = principal_tokens(plane.calls)
    assert codec.decode_unverified(principals[0])[1]["coa"] == {"why": "seal_unavailable"}
    logs = logs_of(caplog)
    assert "KMS did not encrypt under key …555555555555 (DisabledException)" in logs
    assert MARK not in logs + res.text and DATA_KEY not in logs + res.text
    haystacks = {"logs": logs, "ledger": ledger_dump(), "answers": res.text,
                 "request": plane.calls[0]["payload"].decode()}
    assert_absent(provider, **haystacks)
    for what, needle in envelope_needles(data_key, []).items():
        for where, text in haystacks.items():
            assert needle not in text, f"{what} reached {where}"


def _a_token_whose_segments_are_not_in_its_packed_bytes() -> str:
    """A JWT shaped like a provider's: claims long enough to be deflated, a signature of
    bytes, and — by padding the claims — a packed form in which the signature does not
    start on a base64 boundary (where its own base64 would show through by coincidence)."""
    header = codec.b64url(b'{"alg":"RS256","typ":"JWT","kid":"k"}')
    signature = bytes(range(256))
    for pad in range(3):
        claims = codec.b64url(json.dumps({
            "sub": "sub-ada", "groups": [f"team-{n:02d}-analysts" for n in range(12)],
            "pad": "x" * pad}).encode())
        token = ".".join((header, claims, codec.b64url(signature)))
        packed = codec.packed_token(token)
        if packed[0] == codec._PACKED and (len(packed) - len(signature)) % 3:
            return token
    raise AssertionError("no such token")


def test_the_search_finds_a_line_that_holds_the_bytes_handed_to_kms():
    """The search is worth what it finds. A line that holds the plaintext of the KMS request
    — in any spelling of bytes — holds neither of the token's own segments, which is why a
    search for the segments alone passes over it; the packed forms find it."""
    token = _a_token_whose_segments_are_not_in_its_packed_bytes()
    plaintext = codec.packed_token(token)
    lines = {"base64": base64.b64encode(plaintext).decode(),
             "base64url": codec.b64url(plaintext), "hex": plaintext.hex(),
             "repr": repr(plaintext)}
    needles = packed_forms(token, "t")
    for spelling, line in lines.items():
        assert token.split(".")[1] not in line and token.split(".")[2] not in line, spelling
        assert [what for what, needle in needles.items() if needle in line], spelling
    assert coa_data_seal.MAX_PLAINTEXT_BYTES == 4096
