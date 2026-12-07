"""The entry against the vectors both halves of the API authentication share
(``libs/common/tests/data/api_auth_vectors.json``).

The backend half's tests consume the same file (``libs/common/tests/unit/test_api_auth_vectors.py``). The entry
re-implements the header encoding and the ticket rules - its image has no ``coa_common`` - so this is what keeps
the two from drifting apart.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from coa_common import api_auth_wrapper, download_tickets
from coa_entry import downloads, envelope
from coa_entry.api_auth import CONTEXT_HEADER

from .conftest import DOWNLOAD_BUCKETS, WorldFactory
from .fakes_iam import allow, deny
from .rawhttp import raw_request
from .test_api_auth import request_bytes

VECTORS = json.loads(
    (Path(__file__).resolve().parents[2] / "libs/common/tests/data/api_auth_vectors.json").read_text(encoding="utf-8")
)
CONTEXT = VECTORS["context_header"]
TICKETS = VECTORS["ticket_records"]
RESPONSE_HEADERS = VECTORS["download_response_headers"]


def _encode(vector_envelope: dict[str, Any]) -> str:
    route = vector_envelope["route"]
    return envelope.encode_envelope(
        envelope.build_envelope(
            principal_id=vector_envelope["principalId"],
            context=vector_envelope["context"],
            http_method=route["httpMethod"],
            resource=route["resource"],
            path_parameters=route["pathParameters"],
            integration_latency_ms=vector_envelope.get("integrationLatency"),
        )
    )


def test_the_vectors_are_the_ones_the_contract_describes() -> None:
    assert CONTEXT["header"] == CONTEXT_HEADER
    assert (CONTEXT["max_value_bytes"], CONTEXT["max_envelope_bytes"]) == (
        envelope.MAX_HEADER_VALUE_BYTES,
        envelope.MAX_ENVELOPE_BYTES,
    )
    assert len(CONTEXT["valid"]) >= 4 and len(CONTEXT["invalid"]) >= 39 and len(TICKETS["cases"]) >= 84


@pytest.mark.parametrize("vector", CONTEXT["valid"], ids=[vector["name"] for vector in CONTEXT["valid"]])
def test_the_entrys_encoder_produces_the_shared_header_values(vector: dict[str, Any]) -> None:
    value = _encode(vector["envelope"])
    if vector.get("encoder_must_produce", True):
        assert value == vector["value"]  # byte for byte
    else:
        # Compressed: any zlib stream that inflates to the same JSON is acceptable.
        assert value.startswith("v1z.") and len(value) <= CONTEXT["max_value_bytes"]
    # Whatever the entry sends, the wrapper's own decoder gives the envelope back.
    assert api_auth_wrapper.decode_authorizer_context(value) == vector["envelope"]
    assert api_auth_wrapper.decode_authorizer_context(vector["value"]) == vector["envelope"]


def test_the_entrys_encoder_and_the_wrappers_encoder_agree_on_every_valid_envelope() -> None:
    for vector in CONTEXT["valid"]:
        if vector.get("encoder_must_produce", True):
            assert _encode(vector["envelope"]) == api_auth_wrapper.encode_authorizer_context(vector["envelope"])


def test_the_entry_never_produces_a_value_the_wrapper_refuses() -> None:
    """The invalid vectors are the wrapper's refusals; the encoder must not be able to emit one of them."""
    refused = {vector["value"] for vector in CONTEXT["invalid"]}
    for vector in CONTEXT["valid"]:
        assert _encode(vector["envelope"]) not in refused
    # ...and the kinds of envelope behind those refusals are not built at all.
    route = {"http_method": "GET", "resource": "/namespaces", "path_parameters": {}}
    for principal, context in (
        ("", {"userId": "a"}),
        (None, {"userId": "a"}),
        ("alice", {"canViewSource": True}),
        ("alice", {"count": 1}),
        ("alice", {"principalId": "alice"}),
        ("alice", None),
        ("alice", ["userId"]),
    ):
        with pytest.raises(envelope.ContextNotStringsError):
            envelope.build_envelope(principal_id=principal, context=context, **route)  # type: ignore[arg-type]
    huge = {"principalId": "alice", "context": {"blob": "x" * 70000}, "route": {}}
    with pytest.raises(envelope.ContextTooLargeError):
        envelope.encode_envelope(huge)


def test_the_route_method_is_upper_case_and_latency_a_non_negative_integer() -> None:
    built = envelope.build_envelope(
        principal_id="alice",
        context={},
        http_method="get",
        resource="/namespaces",
        path_parameters={},
        integration_latency_ms=-5,
    )
    assert built["route"]["httpMethod"] == "GET" and built["integrationLatency"] == 0
    assert api_auth_wrapper.decode_authorizer_context(envelope.encode_envelope(built)) == built


def _record_bytes(case: dict[str, Any]) -> bytes:
    if "record_base64" in case:
        return base64.b64decode(case["record_base64"])
    return json.dumps(case["record"], separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize("case", TICKETS["cases"], ids=[case["name"] for case in TICKETS["cases"]])
def test_a_record_is_a_ticket_for_the_entry_exactly_when_it_is_one_for_the_reference(case: dict[str, Any]) -> None:
    """The eight rules, as a pure function: same verdict as the vectors and as ``coa_common.download_tickets``."""
    body, store, now = _record_bytes(case), case["ticket_store"], TICKETS["now"]
    record = downloads.parse_record(body, store, now)
    status = case["expect"]["status"]
    if status == 404:
        assert record is None
    else:
        assert record is not None
        assert (now >= record.expires_at) == (status == 410)
    if status == 200:
        assert record is not None and record.key == case["expect"]["key"]
    # The reference implementation's verdict on the same bytes.
    try:
        reference = download_tickets._parse_record(json.loads(body.decode("utf-8")), store)  # noqa: SLF001
    except Exception:  # noqa: BLE001 - any refusal of the reference
        reference = None
    if reference is not None and reference[1] > now + 3900:
        reference = None  # the reference applies the lifetime bound in the caller
    assert (record is None) == (reference is None)
    if record is not None and reference is not None:
        assert (record.key, record.expires_at, record.subject) == reference[:3]
        assert (record.http_method, record.resource, dict(record.path_parameters)) == tuple(reference[3])


def test_object_keys_of_record_and_claim_are_the_shared_ones() -> None:
    assert downloads.record_key(TICKETS["secret"]) == TICKETS["record_object_key"]
    assert downloads.claim_key(TICKETS["secret"]) == TICKETS["claim_object_key"]
    assert downloads.record_key(TICKETS["secret"]) == download_tickets._record_key(TICKETS["secret"])  # noqa: SLF001


@pytest.mark.parametrize("case", TICKETS["cases"], ids=[case["name"] for case in TICKETS["cases"]])
async def test_redeeming_each_shared_case_through_the_entry(
    moto_aws: None, make_world: WorldFactory, case: dict[str, Any]
) -> None:
    """How the vectors say to run a case: put the record, redeem at ``now``, compare with ``expect``."""
    world = await make_world(iam=True, clock=lambda: TICKETS["now"])
    bucket = DOWNLOAD_BUCKETS[case["ticket_store"]]
    world.s3.put_object(Bucket=bucket, Key=TICKETS["record_object_key"], Body=_record_bytes(case))
    expect = case["expect"]
    content = b"@prefix : <http://example.org/> .\n" * 3
    if expect["status"] == 200:
        world.s3.put_object(Bucket=bucket, Key=expect["key"], Body=content, ContentType="text/turtle")
    answer = case["authorizer"]
    world.authorizer.decide = lambda event: (
        {**allow(event), "context": answer.get("context", {})} if answer["allow"] else deny(event)
    )

    ticket = f"{case['ticket_store']}.{TICKETS['secret']}"
    status, headers, body = await raw_request(
        world.port, request_bytes("GET", f"/files/{ticket}", "Authorization: Bearer alice")
    )
    assert status == expect["status"], body
    asked = expect.get("authorizer_asked", expect["status"] in (200, 403))
    assert bool(world.authorizer.events) == asked
    claimed = "Contents" in world.s3.list_objects_v2(Bucket=bucket, Prefix=TICKETS["claim_object_key"])
    assert claimed == expect.get("claimed", expect["status"] == 200)
    if expect["status"] == 200:
        assert body == content and headers["content-length"] == str(len(content))
    else:
        assert (
            json.loads(body)
            == {
                403: {"message": "Forbidden"},
                404: {"message": "Not found"},
                410: {"message": "Download link expired or already used"},
            }[expect["status"]]
        )
    if "authorizer_request" in expect:
        (event,) = world.authorizer.events
        for name, value in expect["authorizer_request"].items():
            assert event[name] == value
        assert event["queryStringParameters"] is None
        assert event["headers"] == {"Authorization": "Bearer alice"}
        assert event["methodArn"].endswith(f"/GET{expect['authorizer_request']['path']}")


@pytest.mark.parametrize(
    "vector",
    RESPONSE_HEADERS["content_type"],
    ids=[repr(v["stored_content_type"]) for v in RESPONSE_HEADERS["content_type"]],
)
def test_response_headers_of_a_download_are_the_shared_ones(vector: dict[str, Any]) -> None:
    headers = downloads.download_response_headers(vector["stored_content_type"], 123)
    assert headers == {**RESPONSE_HEADERS["fixed"], "Content-Type": vector["content_type"], "Content-Length": "123"}
    reference = download_tickets.download_response_headers(vector["stored_content_type"])
    assert {name: value for name, value in headers.items() if name != "Content-Length"} == reference
