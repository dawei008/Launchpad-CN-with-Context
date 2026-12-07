# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Tests for coa_common.download_tickets (docs/cn/interfaces/api-auth.md §7)."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from coa_common import download_tickets as tickets
from coa_common.download_tickets import DownloadAuthz
from moto import mock_aws

pytestmark = pytest.mark.unit

REGION = "cn-northwest-1"
ONTOLOGY_BUCKET = "coa-dev-ontology-artifacts-123456789012"
METRIC_BUCKET = "coa-dev-metric-osi-123456789012"
BUCKETS = {"ontology": ONTOLOGY_BUCKET, "metric": METRIC_BUCKET}
NS = "0b6f5c0e-1111-4222-8333-444455556666"
OTHER_NS = "ffffffff-1111-4222-8333-444455556666"
NOW = 1_795_000_000
PROPOSAL_KEY = f"proposals/{NS}/p-1/latest/ontology.ttl"
PROPOSAL_AUTHZ = DownloadAuthz(
    "GET", "/namespaces/{namespaceId}/proposals/{proposalId}", {"namespaceId": NS, "proposalId": "p-1"}
)
EXPORT_KEY = f"{NS}/exports/7d1f/metrics.osi.yaml"
EXPORT_AUTHZ = DownloadAuthz("GET", "/namespaces/{namespaceId}/export-osi", {"namespaceId": NS})
ALICE = {"sub": "sub-alice", "userId": "alice@example.com"}


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        for bucket in BUCKETS.values():
            client.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": REGION})
        # The artifacts bucket is versioned in the deployment.
        client.put_bucket_versioning(Bucket=ONTOLOGY_BUCKET, VersioningConfiguration={"Status": "Enabled"})
        client.put_object(Bucket=ONTOLOGY_BUCKET, Key=PROPOSAL_KEY, Body=b"@prefix ex: <http://ex/> .")
        client.put_object(Bucket=METRIC_BUCKET, Key=EXPORT_KEY, Body=b"metrics: []")
        yield client


class Authorizer:
    """Stands in for the entry's call to the authorizer Lambda."""

    def __init__(self, context: dict[str, str] | None = ALICE) -> None:
        self.context = context
        self.asked: list[DownloadAuthz] = []

    def __call__(self, authz: DownloadAuthz) -> dict[str, str] | None:
        self.asked.append(authz)
        return self.context


def mint(s3: Any, **overrides: Any) -> str:
    arguments: dict[str, Any] = {
        "bucket": ONTOLOGY_BUCKET,
        "store": "ontology",
        "key": PROPOSAL_KEY,
        "authz": PROPOSAL_AUTHZ,
        "expires_in": 3600,
        "now": NOW,
    }
    arguments.update(overrides)
    return tickets.mint_download_ticket(s3, **arguments)


def ticket_of(reference: str) -> str:
    assert reference.startswith("/files/")
    return reference[len("/files/") :]


def record_key(ticket: str) -> str:
    secret = ticket.split(".", 1)[1]
    return f"download-tickets/{hashlib.sha256(secret.encode('ascii')).hexdigest()}.json"


def keys(s3: Any, bucket: str) -> set[str]:
    return {item["Key"] for item in s3.list_objects_v2(Bucket=bucket).get("Contents", [])}


def redeem(s3: Any, ticket: str, authorize: Any = None, now: int = NOW + 10) -> tickets.RedeemedDownload:
    return tickets.redeem_download_ticket(
        s3, buckets=BUCKETS, ticket=ticket, authorize=authorize or Authorizer(), now=now
    )


def rewrite_record(s3: Any, ticket: str, bucket: str = ONTOLOGY_BUCKET, **changes: Any) -> None:
    key = record_key(ticket)
    record = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    record.update(changes)
    s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(record).encode())


# ── Mode ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("value", "expected"), [(None, False), ("presigned", False), ("entry-ticket", True)])
def test_delivery_mode(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("COA_DOWNLOAD_DELIVERY", raising=False)
    else:
        monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", value)
    assert tickets.entry_ticket_downloads() is expected


@pytest.mark.parametrize("value", ["", " ", "ticket", "Entry-Ticket", "entry-ticket ", "true", "PRESIGNED"])
def test_unknown_delivery_mode_raises(monkeypatch, value):
    monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", value)
    with pytest.raises(ValueError, match="COA_DOWNLOAD_DELIVERY"):
        tickets.entry_ticket_downloads()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/files/ontology.abc", True),
        ("https://bucket.s3.cn-northwest-1.amazonaws.com.cn/k?X-Amz-Signature=1", False),
        ("https://host/files/ontology.abc", False),
        ("files/ontology.abc", False),
        ("", False),
        (None, False),
        (7, False),
    ],
)
def test_is_download_reference(value, expected):
    assert tickets.is_download_reference(value) is expected


# ── Minting ─────────────────────────────────────────────────────────────────


def test_mint_returns_a_reference_and_stores_a_record_without_the_secret(s3):
    reference = mint(s3)

    assert re.fullmatch(r"/files/ontology\.[A-Za-z0-9_-]{43}", reference)
    ticket = ticket_of(reference)
    secret = ticket.split(".", 1)[1]
    stored = s3.get_object(Bucket=ONTOLOGY_BUCKET, Key=record_key(ticket))
    body = stored["Body"].read().decode()
    assert json.loads(body) == {
        "v": 1,
        "store": "ontology",
        "key": PROPOSAL_KEY,
        "exp": NOW + 3600,
        "sub": None,
        "authz": {
            "httpMethod": "GET",
            "resource": "/namespaces/{namespaceId}/proposals/{proposalId}",
            "pathParameters": {"namespaceId": NS, "proposalId": "p-1"},
        },
    }
    assert stored["ContentType"] == "application/json"
    # Listing or reading the bucket does not yield a usable ticket.
    assert secret not in body
    assert all(secret not in key for key in keys(s3, ONTOLOGY_BUCKET))


def test_each_ticket_is_different(s3):
    assert len({mint(s3) for _ in range(20)}) == 20


def test_mint_for_the_metric_store_with_a_subject(s3):
    reference = mint(
        s3,
        bucket=METRIC_BUCKET,
        store="metric",
        key=EXPORT_KEY,
        authz=EXPORT_AUTHZ,
        expires_in=900,
        subject="sub-alice",
    )
    ticket = ticket_of(reference)
    assert ticket.startswith("metric.")
    record = json.loads(s3.get_object(Bucket=METRIC_BUCKET, Key=record_key(ticket))["Body"].read())
    assert record["sub"] == "sub-alice"
    assert record["exp"] == NOW + 900


def test_mint_uses_the_clock_by_default(s3, monkeypatch):
    monkeypatch.setattr(tickets.time, "time", lambda: NOW + 0.9)
    ticket = ticket_of(mint(s3, now=None, expires_in=60))
    record = json.loads(s3.get_object(Bucket=ONTOLOGY_BUCKET, Key=record_key(ticket))["Body"].read())
    assert record["exp"] == NOW + 60


@pytest.mark.parametrize(
    "overrides",
    [
        {"store": "sources"},
        {"store": ""},
        {"key": f"ontology-uploads/{NS}/x.ttl"},
        {"key": f"download-tickets/{NS}/x.json"},
        {"key": f"proposals/{OTHER_NS}/p-1/latest/ontology.ttl"},
        {"key": f"proposals/{NS}"},
        {"key": f"proposals/{NS}/"},
        {"key": f"/proposals/{NS}/p-1/latest/ontology.ttl"},
        {"key": EXPORT_KEY},  # a metric key in the ontology store
        {"store": "metric", "bucket": METRIC_BUCKET},  # an ontology key in the metric store
        {"store": "metric", "bucket": METRIC_BUCKET, "key": f"{NS}/imports/x.yaml", "authz": EXPORT_AUTHZ},
        {"store": "metric", "bucket": METRIC_BUCKET, "key": f"{OTHER_NS}/exports/x.yaml", "authz": EXPORT_AUTHZ},
        {"authz": DownloadAuthz("GET", "/roles", {})},
        {"authz": DownloadAuthz("get", PROPOSAL_AUTHZ.resource, PROPOSAL_AUTHZ.path_parameters)},
        {"authz": DownloadAuthz("GET", "namespaces/{namespaceId}", {"namespaceId": NS})},
        {"authz": DownloadAuthz("GET", PROPOSAL_AUTHZ.resource, {"namespaceId": NS, "proposalId": 7})},
        {"expires_in": 0},
        {"expires_in": -5},
        {"expires_in": 3601},
        {"expires_in": True},
        {"expires_in": 60.5},
        {"subject": ""},
        {"subject": 7},
        {"bucket": ""},
    ],
)
def test_mint_refuses_what_the_redeemer_would_refuse(s3, overrides):
    with pytest.raises(ValueError):
        mint(s3, **overrides)
    assert not any(key.startswith("download-tickets/") for key in keys(s3, ONTOLOGY_BUCKET) | keys(s3, METRIC_BUCKET))


# ── Redeeming ───────────────────────────────────────────────────────────────


def test_valid_ticket_is_redeemed_once(s3):
    ticket = ticket_of(mint(s3))
    authorize = Authorizer()

    redeemed = redeem(s3, ticket, authorize)

    assert redeemed == tickets.RedeemedDownload(bucket=ONTOLOGY_BUCKET, key=PROPOSAL_KEY)
    assert authorize.asked == [PROPOSAL_AUTHZ], "the user is re-authorized for the operation that minted the ticket"
    assert record_key(ticket).replace(".json", ".used") in keys(s3, ONTOLOGY_BUCKET)


def test_the_stored_objects_hold_no_credential_token_or_secret(s3):
    """What sits under download-tickets/ cannot be redeemed or replayed by whoever reads it."""
    ticket = ticket_of(mint(s3, subject="sub-alice"))
    secret = ticket.split(".", 1)[1]
    redeem(s3, ticket)
    stored = sorted(key for key in keys(s3, ONTOLOGY_BUCKET) if key.startswith("download-tickets/"))
    assert stored == sorted([record_key(ticket), record_key(ticket).replace(".json", ".used")])
    record = json.loads(s3.get_object(Bucket=ONTOLOGY_BUCKET, Key=stored[0])["Body"].read())
    marker = json.loads(s3.get_object(Bucket=ONTOLOGY_BUCKET, Key=stored[1])["Body"].read())
    assert set(record) == {"v", "store", "key", "exp", "sub", "authz"}
    assert marker == {"usedAt": NOW + 10}
    text = json.dumps([record, marker, stored])
    for forbidden in (secret, ticket, "Bearer", "X-Amz-", "Signature", "AKIA", "ASIA", "testing", "@"):
        assert forbidden not in text


def test_replayed_ticket_is_refused(s3):
    ticket = ticket_of(mint(s3))
    redeem(s3, ticket)
    with pytest.raises(tickets.TicketUsedError) as refused:
        redeem(s3, ticket)
    assert refused.value.status == 410
    with pytest.raises(tickets.TicketUsedError):
        redeem(s3, ticket, now=NOW + 3599)


def test_replay_is_refused_on_an_unversioned_bucket_too(s3):
    ticket = ticket_of(mint(s3, bucket=METRIC_BUCKET, store="metric", key=EXPORT_KEY, authz=EXPORT_AUTHZ))
    assert redeem(s3, ticket) == tickets.RedeemedDownload(bucket=METRIC_BUCKET, key=EXPORT_KEY)
    with pytest.raises(tickets.TicketUsedError):
        redeem(s3, ticket)


def test_two_tickets_for_the_same_object_are_independent(s3):
    first, second = ticket_of(mint(s3)), ticket_of(mint(s3))
    redeem(s3, first)
    redeem(s3, second)
    with pytest.raises(tickets.TicketUsedError):
        redeem(s3, first)


@pytest.mark.parametrize("now", [NOW + 3600, NOW + 3601, NOW + 10_000_000])
def test_expired_ticket_is_refused_and_not_claimed(s3, now):
    ticket = ticket_of(mint(s3))
    authorize = Authorizer()
    with pytest.raises(tickets.TicketExpiredError) as refused:
        redeem(s3, ticket, authorize, now=now)
    assert refused.value.status == 410
    assert authorize.asked == [], "an expired ticket costs no authorizer call"
    assert not any(key.endswith(".used") for key in keys(s3, ONTOLOGY_BUCKET))


def test_ticket_is_valid_until_the_last_second(s3):
    ticket = ticket_of(mint(s3))
    assert redeem(s3, ticket, now=NOW + 3599).key == PROPOSAL_KEY


def test_redeem_uses_the_clock_by_default(s3, monkeypatch):
    ticket = ticket_of(mint(s3, expires_in=60))
    monkeypatch.setattr(tickets.time, "time", lambda: NOW + 60.2)
    with pytest.raises(tickets.TicketExpiredError):
        tickets.redeem_download_ticket(s3, buckets=BUCKETS, ticket=ticket, authorize=Authorizer())


def _tampered(ticket: str) -> dict[str, str]:
    store, secret = ticket.split(".", 1)
    flipped = ("A" if secret[0] != "A" else "B") + secret[1:]
    return {
        "one character changed": f"{store}.{flipped}",
        "case changed": f"{store}.{secret.swapcase()}",
        "truncated": f"{store}.{secret[:-1]}",
        "extended": f"{store}.{secret}A",
        "other store": f"metric.{secret}",
        "unknown store": f"sources.{secret}",
        "store upper case": f"ONTOLOGY.{secret}",
        "no store": secret,
        "empty secret": f"{store}.",
        "extra dot": f"{store}.{secret[:20]}.{secret[21:]}",
        "the record's own key": record_key(ticket),
        "hash instead of secret": f"{store}.{hashlib.sha256(secret.encode()).hexdigest()[:43]}",
        "path traversal": f"{store}.../../{PROPOSAL_KEY}",
        "slash inside": f"{store}.{secret[:20]}/{secret[21:]}",
        "with the reference prefix": f"/files/{ticket}",
        "percent-encoded": ticket.replace(".", "%2E"),
        "trailing newline": f"{ticket}\n",
        "leading space": f" {ticket}",
        "non-ascii": f"{store}.{secret[:-1]}é",
        "empty": "",
    }


@pytest.mark.parametrize("case", list(_tampered("ontology." + "x" * 43)))
def test_tampered_or_malformed_ticket_is_not_found(s3, case):
    ticket = ticket_of(mint(s3))
    authorize = Authorizer()
    with pytest.raises(tickets.TicketNotFoundError) as refused:
        redeem(s3, _tampered(ticket)[case], authorize)
    assert refused.value.status == 404
    assert authorize.asked == []
    assert redeem(s3, ticket).key == PROPOSAL_KEY, "the real ticket is still good"


@pytest.mark.parametrize("ticket", [None, 7, b"ontology.x", ["ontology", "x"]])
def test_non_string_ticket_is_not_found(s3, ticket):
    with pytest.raises(tickets.TicketNotFoundError):
        redeem(s3, ticket)


def test_ticket_for_another_user_is_refused_and_stays_usable_by_its_owner(s3):
    ticket = ticket_of(mint(s3, subject="sub-alice"))
    mallory = Authorizer({"sub": "sub-mallory"})  # authorized for the namespace, but not the ticket's user

    with pytest.raises(tickets.TicketForbiddenError) as refused:
        redeem(s3, ticket, mallory)

    assert refused.value.status == 403
    assert mallory.asked == [PROPOSAL_AUTHZ]
    assert not any(key.endswith(".used") for key in keys(s3, ONTOLOGY_BUCKET)), "a refused attempt burns nothing"
    assert redeem(s3, ticket, Authorizer(ALICE)).key == PROPOSAL_KEY


@pytest.mark.parametrize("context", [{}, {"sub": ""}, {"sub": None}, {"userId": "sub-alice"}, {"sub": "SUB-ALICE"}])
def test_subject_bound_ticket_needs_exactly_that_subject(s3, context):
    ticket = ticket_of(mint(s3, subject="sub-alice"))
    with pytest.raises(tickets.TicketForbiddenError):
        redeem(s3, ticket, Authorizer(context))


def test_user_the_authorizer_denies_is_refused_and_burns_nothing(s3):
    ticket = ticket_of(mint(s3))
    with pytest.raises(tickets.TicketForbiddenError):
        redeem(s3, ticket, Authorizer(None))
    assert not any(key.endswith(".used") for key in keys(s3, ONTOLOGY_BUCKET))
    assert redeem(s3, ticket).key == PROPOSAL_KEY


def test_ticket_without_a_subject_goes_to_any_user_the_authorizer_allows(s3):
    ticket = ticket_of(mint(s3))
    assert redeem(s3, ticket, Authorizer({"sub": "sub-bob"})).key == PROPOSAL_KEY


def test_authorizer_failure_propagates_and_burns_nothing(s3):
    ticket = ticket_of(mint(s3))

    def failing(authz):
        raise RuntimeError("authorizer unavailable")

    with pytest.raises(RuntimeError, match="authorizer unavailable"):
        redeem(s3, ticket, failing)
    assert redeem(s3, ticket).key == PROPOSAL_KEY


# A record that does not say what a minter would have written is not honoured.
BAD_RECORDS: dict[str, dict[str, Any]] = {
    "object in another namespace": {"key": f"proposals/{OTHER_NS}/p-9/latest/ontology.ttl"},
    "object outside the store's prefixes": {"key": f"ontology-uploads/{NS}/secret.ttl"},
    "the ticket prefix itself": {"key": "download-tickets/x.json"},
    "metric key in the ontology store": {"key": EXPORT_KEY},
    "key not a string": {"key": ["proposals", NS]},
    "authz for another namespace": {
        "authz": {
            "httpMethod": "GET",
            "resource": PROPOSAL_AUTHZ.resource,
            "pathParameters": {"namespaceId": OTHER_NS, "proposalId": "p-1"},
        }
    },
    "authz without a namespace": {"authz": {"httpMethod": "GET", "resource": "/roles", "pathParameters": {}}},
    "authz missing": {"authz": None},
    "authz extra member": {
        "authz": {
            "httpMethod": "GET",
            "resource": PROPOSAL_AUTHZ.resource,
            "pathParameters": {"namespaceId": NS},
            "x": 1,
        }
    },
    "authz method lower case": {
        "authz": {"httpMethod": "get", "resource": PROPOSAL_AUTHZ.resource, "pathParameters": {"namespaceId": NS}}
    },
    "another store": {"store": "metric"},
    "version 2": {"v": 2},
    "version as string": {"v": "1"},
    "version true": {"v": True},
    "exp as string": {"exp": str(NOW + 3600)},
    "exp true": {"exp": True},
    "exp null": {"exp": None},
    "exp beyond the longest lifetime": {"exp": NOW + 10 + 3600 + 301},
    "sub empty": {"sub": ""},
    "sub not a string": {"sub": 7},
    "unknown member": {"admin": True},
}


@pytest.mark.parametrize("case", list(BAD_RECORDS))
def test_record_a_minter_would_not_write_is_not_found(s3, case):
    ticket = ticket_of(mint(s3))
    rewrite_record(s3, ticket, **BAD_RECORDS[case])
    authorize = Authorizer()
    with pytest.raises(tickets.TicketNotFoundError):
        redeem(s3, ticket, authorize)
    assert authorize.asked == []
    assert not any(key.endswith(".used") for key in keys(s3, ONTOLOGY_BUCKET))


# ── Only the operations that hand out downloads, only their own objects ──────────────

PROPOSAL_ROUTE = "/namespaces/{namespaceId}/proposals/{proposalId}"
DOWNLOAD_ROUTE = "/namespaces/{namespaceId}/ontologies/{ontologyId}/download"
EXPORT_ROUTE = "/namespaces/{namespaceId}/export-osi"
ENCODED_IRI = "http%3A%2F%2Fexample.org%2Fonto%23v1"
DOWNLOAD_KEY = f"downloads/{NS}/{ENCODED_IRI}.ttl"
REVISION_KEY = f"proposals/{NS}/p-1/revisions/0f0e/r2rml.ttl"
MATCHES_KEY = f"proposals/{NS}/p-1/latest/matches.json"

# (store, key, method, resource, path parameters) that a minter writes.
GOOD_TARGETS = {
    "proposal artifact": ("ontology", PROPOSAL_KEY, "GET", PROPOSAL_ROUTE, {"namespaceId": NS, "proposalId": "p-1"}),
    "proposal revision": ("ontology", REVISION_KEY, "GET", PROPOSAL_ROUTE, {"namespaceId": NS, "proposalId": "p-1"}),
    "proposal matches": ("ontology", MATCHES_KEY, "GET", PROPOSAL_ROUTE, {"namespaceId": NS, "proposalId": "p-1"}),
    "ontology download": (
        "ontology",
        DOWNLOAD_KEY,
        "GET",
        DOWNLOAD_ROUTE,
        {"namespaceId": NS, "ontologyId": ENCODED_IRI},
    ),
    "osi export": ("metric", EXPORT_KEY, "GET", EXPORT_ROUTE, {"namespaceId": NS}),
}

# The same shape, each wrong in one way.
FORGED_TARGETS = {
    # A victim's object behind an operation every signed-in user may call.
    "system-health with the victim namespace": ("ontology", PROPOSAL_KEY, "GET", "/system-health", {"namespaceId": NS}),
    "namespaces list": ("ontology", PROPOSAL_KEY, "GET", "/namespaces", {"namespaceId": NS}),
    "roles": ("ontology", PROPOSAL_KEY, "GET", "/roles", {"namespaceId": NS}),
    "the namespace itself": ("ontology", PROPOSAL_KEY, "GET", "/namespaces/{namespaceId}", {"namespaceId": NS}),
    "proposals list": ("ontology", PROPOSAL_KEY, "GET", "/namespaces/{namespaceId}/proposals", {"namespaceId": NS}),
    "another read in the namespace": (
        "ontology",
        PROPOSAL_KEY,
        "GET",
        "/namespaces/{namespaceId}/ontologies",
        {"namespaceId": NS},
    ),
    "template with a trailing slash": (
        "ontology",
        PROPOSAL_KEY,
        "GET",
        PROPOSAL_ROUTE + "/",
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "template in another case": (
        "ontology",
        PROPOSAL_KEY,
        "GET",
        PROPOSAL_ROUTE.upper(),
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "allowed template, other method": (
        "ontology",
        PROPOSAL_KEY,
        "POST",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    # Each allowed operation with the wrong namespace in the key.
    "proposal: key in another namespace": (
        "ontology",
        f"proposals/{OTHER_NS}/p-1/latest/ontology.ttl",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "download: key in another namespace": (
        "ontology",
        f"downloads/{OTHER_NS}/{ENCODED_IRI}.ttl",
        "GET",
        DOWNLOAD_ROUTE,
        {"namespaceId": NS, "ontologyId": ENCODED_IRI},
    ),
    "export: key in another namespace": (
        "metric",
        f"{OTHER_NS}/exports/7d1f/metrics.osi.yaml",
        "GET",
        EXPORT_ROUTE,
        {"namespaceId": NS},
    ),
    # The right namespace, someone else's proposal or ontology.
    "proposal: key of another proposal": (
        "ontology",
        f"proposals/{NS}/p-2/latest/ontology.ttl",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "download: key of another ontology": (
        "ontology",
        f"downloads/{NS}/urn%3Aother.ttl",
        "GET",
        DOWNLOAD_ROUTE,
        {"namespaceId": NS, "ontologyId": ENCODED_IRI},
    ),
    "download: id not percent-encoded in the parameter": (
        "ontology",
        DOWNLOAD_KEY,
        "GET",
        DOWNLOAD_ROUTE,
        {"namespaceId": NS, "ontologyId": "http://example.org/onto#v1"},
    ),
    # An allowed operation paired with another operation's object.
    "proposal operation, download object": (
        "ontology",
        DOWNLOAD_KEY,
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": ENCODED_IRI},
    ),
    "download operation, proposal object": (
        "ontology",
        PROPOSAL_KEY,
        "GET",
        DOWNLOAD_ROUTE,
        {"namespaceId": NS, "ontologyId": "p-1"},
    ),
    "export operation in the ontology store": ("ontology", PROPOSAL_KEY, "GET", EXPORT_ROUTE, {"namespaceId": NS}),
    "proposal operation in the metric store": (
        "metric",
        EXPORT_KEY,
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "7d1f"},
    ),
    # Path parameters: exactly the operation's.
    "proposal: parameter missing": ("ontology", PROPOSAL_KEY, "GET", PROPOSAL_ROUTE, {"namespaceId": NS}),
    "proposal: extra parameter": (
        "ontology",
        PROPOSAL_KEY,
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1", "ontologyId": "x"},
    ),
    "download: parameter missing": ("ontology", DOWNLOAD_KEY, "GET", DOWNLOAD_ROUTE, {"namespaceId": NS}),
    "export: extra parameter": ("metric", EXPORT_KEY, "GET", EXPORT_ROUTE, {"namespaceId": NS, "name": "revenue"}),
    "export: no parameters": ("metric", EXPORT_KEY, "GET", EXPORT_ROUTE, {}),
    # Objects the operation does not hand out.
    "proposal: an upload, not an artifact": (
        "ontology",
        f"ontology-uploads/{NS}/p-1/latest/ontology.ttl",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "proposal: too shallow": (
        "ontology",
        f"proposals/{NS}/p-1/ontology.ttl",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "proposal: too deep": (
        "ontology",
        f"proposals/{NS}/p-1/revisions/a/b/ontology.ttl",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "proposal: other file type": (
        "ontology",
        f"proposals/{NS}/p-1/latest/ontology.html",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "download: nested": (
        "ontology",
        f"downloads/{NS}/a/{ENCODED_IRI}.ttl",
        "GET",
        DOWNLOAD_ROUTE,
        {"namespaceId": NS, "ontologyId": ENCODED_IRI},
    ),
    "export: an import": ("metric", f"{NS}/imports/7d1f/metrics.osi.yaml", "GET", EXPORT_ROUTE, {"namespaceId": NS}),
    "export: other file": ("metric", f"{NS}/exports/7d1f/other.yaml", "GET", EXPORT_ROUTE, {"namespaceId": NS}),
    # Keys a URL-building redeemer could normalise into something else.
    "dot-dot segment": (
        "ontology",
        f"proposals/{NS}/../{OTHER_NS}/ontology.ttl",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": ".."},
    ),
    "dot segment": (
        "ontology",
        f"proposals/{NS}/p-1/./ontology.ttl",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "empty segment": (
        "ontology",
        f"proposals/{NS}/p-1//ontology.ttl",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "control character": (
        "ontology",
        f"proposals/{NS}/p-1/latest/onto\nlogy.ttl",
        "GET",
        PROPOSAL_ROUTE,
        {"namespaceId": NS, "proposalId": "p-1"},
    ),
    "NUL": (
        "metric",
        f"{NS}/exports/7d\x001f/metrics.osi.yaml",
        "GET",
        EXPORT_ROUTE,
        {"namespaceId": NS},
    ),
}


def _put_forged_record(s3: Any, store: str, key: str, method: str, resource: str, parameters: dict[str, str]) -> str:
    """Write a record by hand, as someone with write access to the prefix could, and return its ticket."""
    secret = "f" * 43
    record = {
        "v": 1,
        "store": store,
        "key": key,
        "exp": NOW + 3600,
        "sub": None,
        "authz": {"httpMethod": method, "resource": resource, "pathParameters": parameters},
    }
    ticket = f"{store}.{secret}"
    s3.put_object(Bucket=BUCKETS[store], Key=record_key(ticket), Body=json.dumps(record).encode())
    return ticket


@pytest.mark.parametrize("case", list(GOOD_TARGETS))
def test_every_minting_operation_mints_and_redeems(s3, case):
    store, key, method, resource, parameters = GOOD_TARGETS[case]
    s3.put_object(Bucket=BUCKETS[store], Key=key, Body=b"x")
    authz = DownloadAuthz(method, resource, parameters)
    ticket = ticket_of(mint(s3, bucket=BUCKETS[store], store=store, key=key, authz=authz))
    authorize = Authorizer()
    assert redeem(s3, ticket, authorize) == tickets.RedeemedDownload(bucket=BUCKETS[store], key=key)
    assert authorize.asked == [authz]


@pytest.mark.parametrize("case", list(FORGED_TARGETS))
def test_forged_record_is_not_a_ticket(s3, case):
    store, key, method, resource, parameters = FORGED_TARGETS[case]
    s3.put_object(Bucket=BUCKETS[store], Key=key, Body=b"victim data")
    ticket = _put_forged_record(s3, store, key, method, resource, parameters)
    authorize = Authorizer()  # would allow anything it is asked
    with pytest.raises(tickets.TicketNotFoundError):
        redeem(s3, ticket, authorize)
    assert authorize.asked == [], "the authorizer is never asked about an operation off the list"
    assert not any(k.endswith(".used") for k in keys(s3, BUCKETS[store]))


@pytest.mark.parametrize("case", list(FORGED_TARGETS))
def test_minter_cannot_write_such_a_record_either(s3, case):
    store, key, method, resource, parameters = FORGED_TARGETS[case]
    with pytest.raises(ValueError):
        mint(s3, bucket=BUCKETS[store], store=store, key=key, authz=DownloadAuthz(method, resource, parameters))
    assert not any(k.startswith("download-tickets/") for k in keys(s3, BUCKETS[store]))


def test_authz_helpers_build_what_api_gateway_would_deliver():
    assert tickets.proposal_authz(NS, "p-1") == DownloadAuthz(
        "GET", PROPOSAL_ROUTE, {"namespaceId": NS, "proposalId": "p-1"}
    )
    assert tickets.ontology_download_authz(NS, "http://example.org/onto#v1") == DownloadAuthz(
        "GET", DOWNLOAD_ROUTE, {"namespaceId": NS, "ontologyId": ENCODED_IRI}
    )
    assert tickets.osi_export_authz(NS) == DownloadAuthz("GET", EXPORT_ROUTE, {"namespaceId": NS})
    # Every parameter is one percent-encoded segment, the namespace included.
    assert tickets.osi_export_authz("a/b c").path_parameters == {"namespaceId": "a%2Fb%20c"}
    assert tickets.proposal_authz("ns", "p/1").path_parameters == {"namespaceId": "ns", "proposalId": "p%2F1"}


def test_an_id_that_needs_encoding_binds_through_its_encoded_form(s3):
    # The key holds the raw proposal id, the parameter its percent-encoded form.
    key = f"proposals/{NS}/p 1+x/latest/ontology.ttl"
    s3.put_object(Bucket=ONTOLOGY_BUCKET, Key=key, Body=b"x")
    ticket = ticket_of(mint(s3, key=key, authz=tickets.proposal_authz(NS, "p 1+x")))
    assert redeem(s3, ticket).key == key
    with pytest.raises(ValueError):
        mint(s3, key=key, authz=DownloadAuthz("GET", PROPOSAL_ROUTE, {"namespaceId": NS, "proposalId": "p 1+x"}))


@pytest.mark.parametrize("member", ["v", "store", "key", "exp", "sub", "authz"])
def test_record_with_a_member_missing_is_not_found(s3, member):
    ticket = ticket_of(mint(s3))
    key = record_key(ticket)
    record = json.loads(s3.get_object(Bucket=ONTOLOGY_BUCKET, Key=key)["Body"].read())
    del record[member]
    s3.put_object(Bucket=ONTOLOGY_BUCKET, Key=key, Body=json.dumps(record).encode())
    with pytest.raises(tickets.TicketNotFoundError):
        redeem(s3, ticket)


@pytest.mark.parametrize("body", [b"", b"not json", b"[1, 2]", b'"text"', b"\xff\xfe", b"null"])
def test_record_that_is_not_a_json_object_is_not_found(s3, body):
    ticket = ticket_of(mint(s3))
    s3.put_object(Bucket=ONTOLOGY_BUCKET, Key=record_key(ticket), Body=body)
    with pytest.raises(tickets.TicketNotFoundError):
        redeem(s3, ticket)


def test_oversized_record_is_not_read_whole(s3):
    ticket = ticket_of(mint(s3))
    s3.put_object(Bucket=ONTOLOGY_BUCKET, Key=record_key(ticket), Body=b'{"v": 1, "pad": "' + b"x" * 100_000 + b'"}')
    with pytest.raises(tickets.TicketNotFoundError):
        redeem(s3, ticket)


def test_a_record_with_a_lifetime_at_the_cap_is_accepted(s3):
    ticket = ticket_of(mint(s3))
    rewrite_record(s3, ticket, exp=NOW + 10 + 3600 + 300)
    assert redeem(s3, ticket).key == PROPOSAL_KEY


def test_ticket_minted_in_one_store_is_not_found_in_the_other_even_in_one_bucket(s3):
    # Both stores mapped to one bucket: the record's own ``store`` still has to match the ticket's.
    ticket = ticket_of(mint(s3))
    other = "metric." + ticket.split(".", 1)[1]
    with pytest.raises(tickets.TicketNotFoundError):
        tickets.redeem_download_ticket(
            s3,
            buckets={"ontology": ONTOLOGY_BUCKET, "metric": ONTOLOGY_BUCKET},
            ticket=other,
            authorize=Authorizer(),
            now=NOW + 10,
        )


@pytest.mark.parametrize("buckets", [{}, {"metric": METRIC_BUCKET}, {"ontology": ""}, {"ontology": None}])
def test_store_without_a_configured_bucket_is_unavailable(s3, buckets):
    ticket = ticket_of(mint(s3))
    with pytest.raises(tickets.DownloadStoreUnavailableError) as refused:
        tickets.redeem_download_ticket(s3, buckets=buckets, ticket=ticket, authorize=Authorizer(), now=NOW + 10)
    assert refused.value.status == 503


class FailingS3:
    """An S3 client whose named operation fails with the given error code."""

    def __init__(self, real: Any, operation: str, code: str, status: int) -> None:
        self._real, self._operation, self._code, self._status = real, operation, code, status

    def __getattr__(self, name: str) -> Any:
        if name != self._operation:
            return getattr(self._real, name)

        def fail(**kwargs: Any) -> Any:
            raise ClientError(
                {"Error": {"Code": self._code, "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": self._status}},
                name,
            )

        return fail


def test_permission_error_reading_the_record_is_not_reported_as_a_bad_ticket(s3):
    ticket = ticket_of(mint(s3))
    with pytest.raises(ClientError):
        redeem(FailingS3(s3, "get_object", "AccessDenied", 403), ticket)


def test_permission_error_on_the_claim_is_not_reported_as_a_used_ticket(s3):
    ticket = ticket_of(mint(s3))
    with pytest.raises(ClientError):
        redeem(FailingS3(s3, "put_object", "AccessDenied", 403), ticket)
    assert redeem(s3, ticket).key == PROPOSAL_KEY


@pytest.mark.parametrize(("code", "status"), [("PreconditionFailed", 412), ("ConditionalRequestConflict", 409)])
def test_a_lost_claim_race_is_a_used_ticket(s3, code, status):
    ticket = ticket_of(mint(s3))
    with pytest.raises(tickets.TicketUsedError):
        redeem(FailingS3(s3, "put_object", code, status), ticket)


def test_the_claim_is_a_create_only_write(s3):
    ticket = ticket_of(mint(s3))
    seen: list[dict[str, Any]] = []
    real_put = s3.put_object

    class Recording:
        def __getattr__(self, name: str) -> Any:
            if name != "put_object":
                return getattr(s3, name)

            def put(**kwargs: Any) -> Any:
                seen.append(kwargs)
                return real_put(**kwargs)

            return put

    redeem(Recording(), ticket)
    assert len(seen) == 1
    assert seen[0]["IfNoneMatch"] == "*"
    assert seen[0]["Bucket"] == ONTOLOGY_BUCKET
    assert seen[0]["Key"] == record_key(ticket).replace(".json", ".used")


def test_refusals_do_not_say_why(s3):
    assert tickets.TicketNotFoundError().message == "Not found"
    assert tickets.TicketExpiredError().message == tickets.TicketUsedError().message
    assert tickets.TicketForbiddenError().message == "Forbidden"


# ── What a redeemed download is served with ─────────────────────────────────

FIXED_HEADERS = {
    "Content-Disposition": "attachment",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'",
    "Cache-Control": "no-store",
}


@pytest.mark.parametrize(
    ("stored", "served"),
    [
        ("text/turtle", "text/turtle"),
        ("application/json", "application/json"),
        ("application/x-yaml", "application/x-yaml"),
        ("Text/Turtle", "text/turtle"),
        ("text/turtle; charset=utf-8", "text/turtle"),
        (" application/json ;charset=UTF-8", "application/json"),
        # Whatever an uploader chose for a proposal artifact:
        ("text/html", "application/octet-stream"),
        ("text/html; charset=utf-8", "application/octet-stream"),
        ("application/xhtml+xml", "application/octet-stream"),
        ("image/svg+xml", "application/octet-stream"),
        ("text/javascript", "application/octet-stream"),
        ("application/pdf", "application/octet-stream"),
        ("text/plain", "application/octet-stream"),
        ("text/turtle, text/html", "application/octet-stream"),
        ("text/turtle\r\nSet-Cookie: x=1", "application/octet-stream"),
        ("text/turtlex", "application/octet-stream"),
        ("binary/octet-stream", "application/octet-stream"),
        ("", "application/octet-stream"),
        (None, "application/octet-stream"),
        (7, "application/octet-stream"),
        (["text/turtle"], "application/octet-stream"),
    ],
)
def test_download_is_served_as_an_attachment_of_an_allowed_type(stored, served):
    headers = tickets.download_response_headers(stored)
    assert headers == {"Content-Type": served, **FIXED_HEADERS}


def test_no_stored_header_value_reaches_the_response():
    hostile = 'text/html; x="</script>"\r\nContent-Disposition: inline'
    for value in tickets.download_response_headers(hostile).values():
        assert "html" not in value and "inline" not in value and "\r" not in value and "\n" not in value
