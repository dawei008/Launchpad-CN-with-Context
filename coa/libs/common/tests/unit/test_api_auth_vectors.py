# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The shared test vectors of docs/cn/interfaces/api-auth.md, run against the reference code.

``libs/common/tests/data/api_auth_vectors.json`` is also consumed by the entry's tests
(the entry is outside the uv workspace and re-implements the encoder, the record rule
and the redemption order). A change to the file must keep both consumers green.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import boto3
import pytest
from coa_common import api_auth_wrapper as wrapper
from coa_common import download_tickets as tickets
from moto import mock_aws

pytestmark = pytest.mark.unit

VECTORS = json.loads((Path(__file__).parent.parent / "data" / "api_auth_vectors.json").read_text(encoding="utf-8"))
CONTEXT = VECTORS["context_header"]
RECORDS = VECTORS["ticket_records"]
HEADERS = VECTORS["download_response_headers"]
BUCKETS = {"ontology": "vectors-ontology-bucket", "metric": "vectors-metric-bucket"}


def test_the_limits_in_the_file_are_the_code_s():
    assert CONTEXT["header"] == wrapper.CONTEXT_HEADER
    assert CONTEXT["max_value_bytes"] == wrapper.MAX_HEADER_VALUE_BYTES
    assert CONTEXT["max_envelope_bytes"] == wrapper.MAX_ENVELOPE_BYTES


@pytest.mark.parametrize("vector", CONTEXT["valid"], ids=lambda v: v["name"])
def test_valid_context_header(vector):
    assert wrapper.decode_authorizer_context(vector["value"]) == vector["envelope"]
    encoded = wrapper.encode_authorizer_context(vector["envelope"])
    if vector["encoder_must_produce"]:
        assert encoded == vector["value"]
    else:
        assert wrapper.decode_authorizer_context(encoded) == vector["envelope"]
    assert len(vector["value"].encode("utf-8")) <= CONTEXT["max_value_bytes"]


@pytest.mark.parametrize("vector", CONTEXT["invalid"], ids=lambda v: v["name"])
def test_invalid_context_header(vector):
    with pytest.raises(wrapper.AuthorizerContextError):
        wrapper.decode_authorizer_context(vector["value"])


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    with mock_aws():
        client = boto3.client("s3", region_name="cn-northwest-1")
        for bucket in BUCKETS.values():
            client.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "cn-northwest-1"})
        yield client


def _objects(s3: Any, bucket: str) -> set[str]:
    return {item["Key"] for item in s3.list_objects_v2(Bucket=bucket).get("Contents", [])}


@pytest.mark.parametrize("case", RECORDS["cases"], ids=lambda c: c["name"])
def test_ticket_record(s3, case):
    bucket = BUCKETS[case["ticket_store"]]
    body = (
        base64.b64decode(case["record_base64"])
        if "record_base64" in case
        else json.dumps(case["record"]).encode("utf-8")
    )
    s3.put_object(Bucket=bucket, Key=RECORDS["record_object_key"], Body=body)
    asked: list[tickets.DownloadAuthz] = []

    def authorize(authz: tickets.DownloadAuthz) -> dict[str, Any] | None:
        asked.append(authz)
        return case["authorizer"].get("context", {}) if case["authorizer"]["allow"] else None

    expect = case["expect"]
    status, key = 200, None
    try:
        key = tickets.redeem_download_ticket(
            s3,
            buckets=BUCKETS,
            ticket=f"{case['ticket_store']}.{RECORDS['secret']}",
            authorize=authorize,
            now=RECORDS["now"],
        ).key
    except tickets.DownloadTicketError as refused:
        status = refused.status

    assert status == expect["status"]
    claimed = RECORDS["claim_object_key"] in _objects(s3, bucket)
    assert claimed is (status == 200), "claimed exactly when the download is served"
    assert bool(asked) is expect.get("authorizer_asked", status in (200, 403))
    if status == 200:
        assert key == expect["key"]
    if "authorizer_request" in expect:
        request = expect["authorizer_request"]
        assert asked == [tickets.DownloadAuthz(request["httpMethod"], request["resource"], request["pathParameters"])]
        # The path the entry puts into the authorizer event and methodArn (contract §7.3 step 4).
        path = request["resource"]
        for name, value in request["pathParameters"].items():
            path = path.replace("{" + name + "}", value)
        assert path == request["path"] and "{" not in path


def test_the_record_and_claim_keys_are_the_hash_of_the_secret():
    import hashlib

    digest = hashlib.sha256(RECORDS["secret"].encode("ascii")).hexdigest()
    assert RECORDS["record_object_key"] == f"download-tickets/{digest}.json"
    assert RECORDS["claim_object_key"] == f"download-tickets/{digest}.used"


@pytest.mark.parametrize("vector", HEADERS["content_type"], ids=lambda v: repr(v["stored_content_type"]))
def test_download_response_headers(vector):
    assert tickets.download_response_headers(vector["stored_content_type"]) == {
        "Content-Type": vector["content_type"],
        **HEADERS["fixed"],
    }
