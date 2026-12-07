# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Download delivery of the ontology engine: presigned GET (stock) or entry ticket.

``COA_DOWNLOAD_DELIVERY`` unset or ``presigned`` must leave every S3 call and every
returned value exactly as in v0.3.11; ``entry-ticket`` returns a download reference per
``docs/cn/interfaces/api-auth.md`` §7 and never presigns a GET.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import quote

import boto3
import httpx
import pytest
from botocore.exceptions import ClientError
from coa_common.download_tickets import DownloadAuthz, redeem_download_ticket
from coa_ontology import dynamo_store as ds
from coa_ontology.validation.routers import validate as vr
from moto import mock_aws

pytestmark = pytest.mark.unit

BUCKET = "coa-dev-ontology-artifacts-123456789012"
NS = "0b6f5c0e-1111-4222-8333-444455556666"
PROPOSAL = "prop-1"
ONTOLOGY_IRI = "http://example.org/onto#v1"
PROPOSAL_ROUTE = "/namespaces/{namespaceId}/proposals/{proposalId}"
DOWNLOAD_ROUTE = "/namespaces/{namespaceId}/ontologies/{ontologyId}/download"
PRESIGNED = "https://s3.test.local/presigned?X-Amz-Signature=abc"


class RecordingS3:
    """Records every S3 call; ``head_object`` 404s for keys that do not exist."""

    def __init__(self, existing: set[str]) -> None:
        self.existing = existing
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def head_object(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("head_object", args, kwargs))
        if kwargs["Key"] not in self.existing:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        return {"ContentLength": 1}

    def put_object(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("put_object", args, kwargs))
        return {}

    def generate_presigned_url(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append(("generate_presigned_url", args, kwargs))
        return PRESIGNED


@pytest.fixture(autouse=True)
def _bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ds, "_S3_BUCKET", BUCKET)
    monkeypatch.delenv("COA_DOWNLOAD_DELIVERY", raising=False)


def _use(monkeypatch: pytest.MonkeyPatch, s3: Any) -> None:
    monkeypatch.setattr(ds, "_get_s3", lambda: s3)


def _presign_call(key: str, expires_in: int = 3600) -> tuple[str, tuple[Any, ...], dict[str, Any]]:
    return (
        "generate_presigned_url",
        ("get_object",),
        {"Params": {"Bucket": BUCKET, "Key": key}, "ExpiresIn": expires_in},
    )


def _head_call(key: str) -> tuple[str, tuple[Any, ...], dict[str, Any]]:
    return ("head_object", (), {"Bucket": BUCKET, "Key": key})


ARTIFACT_KEY = f"proposals/{NS}/{PROPOSAL}/latest/ontology.ttl"
R2RML_KEY = f"proposals/{NS}/{PROPOSAL}/latest/r2rml.ttl"
STORED_KEY = f"proposals/{NS}/{PROPOSAL}/rev-7/ontology.ttl"
MATCHES_KEY = f"proposals/{NS}/{PROPOSAL}/latest/matches.json"
CONSTRAINTS_KEY = f"proposals/{NS}/{PROPOSAL}/latest/constraints.ttl"
DOWNLOAD_KEY = f"downloads/{NS}/{quote(ONTOLOGY_IRI, safe='')}.ttl"

# name -> (call, the key it serves)
PROPOSAL_SITES: dict[str, tuple[Any, str]] = {
    "artifact": (lambda: ds.presign_proposal_artifact(NS, PROPOSAL), ARTIFACT_KEY),
    "artifact r2rml": (lambda: ds.presign_proposal_artifact(NS, PROPOSAL, "r2rml"), R2RML_KEY),
    "artifact stored key": (lambda: ds.presign_proposal_artifact(NS, PROPOSAL, s3_key=STORED_KEY), STORED_KEY),
    "matches": (lambda: ds.presign_proposal_matches(NS, PROPOSAL), MATCHES_KEY),
    "constraints": (lambda: ds.presign_proposal_constraints(NS, PROPOSAL), CONSTRAINTS_KEY),
}


def test_the_keys_in_this_file_are_the_ones_the_store_builds():
    assert ds._proposal_s3_key(NS, PROPOSAL, "ontology") == ARTIFACT_KEY
    assert ds._proposal_matches_s3_key(NS, PROPOSAL) == MATCHES_KEY
    assert ds._proposal_s3_key(NS, PROPOSAL, "constraints") == CONSTRAINTS_KEY
    assert ds._ontology_download_s3_key(NS, ONTOLOGY_IRI) == DOWNLOAD_KEY


# ── Stock: nothing changes ──────────────────────────────────────────────────


@pytest.mark.parametrize("delivery", [None, "presigned"])
@pytest.mark.parametrize("site", list(PROPOSAL_SITES))
def test_stock_presigns(monkeypatch, delivery, site):
    if delivery is not None:
        monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", delivery)
    call, key = PROPOSAL_SITES[site]
    s3 = RecordingS3({key})
    _use(monkeypatch, s3)

    assert call() == PRESIGNED
    assert s3.calls == [_head_call(key), _presign_call(key)]


@pytest.mark.parametrize("delivery", [None, "presigned"])
def test_stock_ontology_download_writes_and_presigns(monkeypatch, delivery):
    if delivery is not None:
        monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", delivery)
    s3 = RecordingS3(set())
    _use(monkeypatch, s3)

    assert ds.write_and_presign_ontology_download(NS, ONTOLOGY_IRI, "@prefix ex: <http://ex/> .") == PRESIGNED
    assert s3.calls == [
        (
            "put_object",
            (),
            {
                "Bucket": BUCKET,
                "Key": DOWNLOAD_KEY,
                "Body": b"@prefix ex: <http://ex/> .",
                "ContentType": "text/turtle",
                "ContentDisposition": 'attachment; filename="ontology.ttl"',
            },
        ),
        _presign_call(DOWNLOAD_KEY),
    ]


def test_stock_validation_follows_the_presigned_url(monkeypatch):
    client = _catalog_client({"downloadUrl": PRESIGNED, "expiresInSeconds": 3600}, turtle="@prefix x: <http://x> .")
    s3 = RecordingS3(set())
    _use(monkeypatch, s3)
    with patch.object(httpx, "Client", return_value=client):
        assert vr._fetch_ontology_turtle("http://oc", ONTOLOGY_IRI, namespace=NS) == "@prefix x: <http://x> ."
    assert client.get.call_args_list[-1].args == (PRESIGNED,)
    assert s3.calls == [], "stock validation never reads S3 itself"


@pytest.mark.parametrize("delivery", [None, "presigned"])
def test_stock_validation_follows_whatever_url_it_is_given(monkeypatch, delivery):
    """Only entry-ticket delivery reads S3; a stock URL is followed even if it looks like a reference."""
    if delivery is not None:
        monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", delivery)
    odd = "/files/ontology." + "x" * 43
    client = _catalog_client({"downloadUrl": odd, "expiresInSeconds": 3600}, turtle="@prefix x: <http://x> .")
    s3 = RecordingS3(set())
    _use(monkeypatch, s3)
    with patch.object(httpx, "Client", return_value=client):
        assert vr._fetch_ontology_turtle("http://oc", ONTOLOGY_IRI, namespace=NS) == "@prefix x: <http://x> ."
    assert client.get.call_args_list[-1].args == (odd,)
    assert s3.calls == []


# ── entry-ticket ────────────────────────────────────────────────────────────


@pytest.fixture
def tickets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", "entry-ticket")


def _record(s3: RecordingS3) -> dict[str, Any]:
    puts = [kwargs for name, _args, kwargs in s3.calls if name == "put_object"]
    records = [kwargs for kwargs in puts if kwargs["Key"].startswith("download-tickets/")]
    assert len(records) == 1
    assert records[0]["Bucket"] == BUCKET
    return json.loads(records[0]["Body"])


@pytest.mark.parametrize("site", list(PROPOSAL_SITES))
def test_ticket_mode_returns_a_reference_and_never_presigns(monkeypatch, tickets, site):
    call, key = PROPOSAL_SITES[site]
    s3 = RecordingS3({key})
    _use(monkeypatch, s3)

    reference = call()

    assert reference.startswith("/files/ontology.")
    assert "generate_presigned_url" not in [name for name, _a, _k in s3.calls]
    assert s3.calls[0] == _head_call(key), "the existence check is the stock one"
    record = _record(s3)
    assert record["key"] == key
    assert record["store"] == "ontology"
    assert record["sub"] is None
    assert record["authz"] == {
        "httpMethod": "GET",
        "resource": PROPOSAL_ROUTE,
        "pathParameters": {"namespaceId": NS, "proposalId": PROPOSAL},
    }


@pytest.mark.parametrize("site", list(PROPOSAL_SITES))
def test_ticket_mode_absent_artifact_is_none_and_mints_nothing(monkeypatch, tickets, site):
    call, key = PROPOSAL_SITES[site]
    s3 = RecordingS3(set())
    _use(monkeypatch, s3)
    assert call() is None
    assert s3.calls == [_head_call(key)]


@pytest.mark.parametrize("site", list(PROPOSAL_SITES))
def test_ticket_mode_other_s3_errors_still_propagate(monkeypatch, tickets, site):
    call, _key = PROPOSAL_SITES[site]
    s3 = MagicMock()
    s3.head_object.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")
    _use(monkeypatch, s3)
    with pytest.raises(ClientError):
        call()
    s3.put_object.assert_not_called()


def test_ticket_lifetime_is_the_presigned_lifetime(monkeypatch, tickets):
    import time

    s3 = RecordingS3({ARTIFACT_KEY})
    _use(monkeypatch, s3)
    before = int(time.time())
    ds.presign_proposal_artifact(NS, PROPOSAL, expires_in=600)
    assert before + 600 <= _record(s3)["exp"] <= int(time.time()) + 600


def test_ticket_mode_ontology_download_writes_the_file_then_mints(monkeypatch, tickets):
    s3 = RecordingS3(set())
    _use(monkeypatch, s3)

    reference = ds.write_and_presign_ontology_download(NS, ONTOLOGY_IRI, "@prefix ex: <http://ex/> .")

    assert reference.startswith("/files/ontology.")
    names = [name for name, _a, _k in s3.calls]
    assert names == ["put_object", "put_object"]
    assert s3.calls[0][2]["Key"] == DOWNLOAD_KEY
    assert s3.calls[0][2]["ContentDisposition"] == 'attachment; filename="ontology.ttl"'
    record = _record(s3)
    assert record["key"] == DOWNLOAD_KEY
    assert record["authz"] == {
        "httpMethod": "GET",
        "resource": DOWNLOAD_ROUTE,
        # As API Gateway delivers a path parameter: still percent-encoded.
        "pathParameters": {"namespaceId": NS, "ontologyId": "http%3A%2F%2Fexample.org%2Fonto%23v1"},
    }


def test_stored_key_of_another_namespace_is_refused_not_ticketed(monkeypatch, tickets):
    foreign = "proposals/ffffffff-1111-4222-8333-444455556666/p/latest/ontology.ttl"
    s3 = RecordingS3({foreign})
    _use(monkeypatch, s3)
    with pytest.raises(ValueError):
        ds.presign_proposal_artifact(NS, PROPOSAL, s3_key=foreign)
    assert [name for name, _a, _k in s3.calls] == ["head_object"]


@pytest.mark.parametrize("value", ["", "ticket", "Entry-Ticket"])
def test_unknown_delivery_value_fails_instead_of_guessing(monkeypatch, value):
    monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", value)
    s3 = RecordingS3({ARTIFACT_KEY})
    _use(monkeypatch, s3)
    with pytest.raises(ValueError, match="COA_DOWNLOAD_DELIVERY"):
        ds.presign_proposal_artifact(NS, PROPOSAL)
    assert [name for name, _a, _k in s3.calls] == ["head_object"]


def test_router_passes_the_reference_through_with_the_stock_expiry_field(monkeypatch, tickets):
    from coa_ontology.catalog.routers import ontologies as ont_router

    s3 = RecordingS3(set())
    _use(monkeypatch, s3)
    graph = MagicMock()
    graph.get_graph_turtle.return_value = "@prefix ex: <http://ex/> . ex:A a ex:Class ."
    with (
        patch.object(ont_router, "_graph", return_value=graph),
        patch.object(ont_router, "format_grouped_turtle", side_effect=lambda s: s),
    ):
        result = ont_router.download_ontology_file(ONTOLOGY_IRI, namespace=NS)
    assert set(result) == {"downloadUrl", "expiresInSeconds"}
    assert result["downloadUrl"].startswith("/files/ontology.")
    assert result["expiresInSeconds"] == 3600


# ── Minted here, redeemed by the entry (moto) ───────────────────────────────


@pytest.fixture
def real_s3(monkeypatch: pytest.MonkeyPatch, tickets: None):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        client = boto3.client("s3", region_name="cn-northwest-1")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "cn-northwest-1"})
        client.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        _use(monkeypatch, client)
        yield client


def _redeem(s3: Any, reference: str, asked: list[DownloadAuthz]) -> Any:
    def authorize(authz: DownloadAuthz) -> dict[str, str]:
        asked.append(authz)
        return {"sub": "sub-alice"}

    return redeem_download_ticket(
        s3, buckets={"ontology": BUCKET}, ticket=reference.removeprefix("/files/"), authorize=authorize
    )


def test_proposal_references_redeem_to_their_objects(real_s3):
    for key in (ARTIFACT_KEY, MATCHES_KEY, CONSTRAINTS_KEY):
        real_s3.put_object(Bucket=BUCKET, Key=key, Body=b"x")
    for site, key in (("artifact", ARTIFACT_KEY), ("matches", MATCHES_KEY), ("constraints", CONSTRAINTS_KEY)):
        asked: list[DownloadAuthz] = []
        redeemed = _redeem(real_s3, PROPOSAL_SITES[site][0](), asked)
        assert (redeemed.bucket, redeemed.key) == (BUCKET, key)
        assert asked == [DownloadAuthz("GET", PROPOSAL_ROUTE, {"namespaceId": NS, "proposalId": PROPOSAL})]


def test_ontology_download_reference_redeems_to_the_written_turtle(real_s3):
    reference = ds.write_and_presign_ontology_download(NS, ONTOLOGY_IRI, "@prefix ex: <http://ex/> .")
    redeemed = _redeem(real_s3, reference, [])
    body = real_s3.get_object(Bucket=redeemed.bucket, Key=redeemed.key)
    assert body["Body"].read() == b"@prefix ex: <http://ex/> ."
    assert body["ContentType"] == "text/turtle"
    assert body["ContentDisposition"] == 'attachment; filename="ontology.ttl"'


# ── The validation router reads its own service's download ──────────────────


def _catalog_client(download_payload: dict[str, Any], turtle: str | None = None) -> MagicMock:
    meta = MagicMock()
    meta.json.return_value = {"ontology_type": "induced"}
    download = MagicMock()
    download.json.return_value = download_payload
    download.text = json.dumps(download_payload)
    fetched = MagicMock()
    fetched.text = turtle

    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)

    def get(url: str, **kwargs: Any) -> MagicMock:
        if url.endswith("/download"):
            return download
        if url.startswith("http://oc/ontologies/"):
            return meta
        if turtle is not None and url == download_payload.get("downloadUrl"):
            return fetched
        raise AssertionError(f"unexpected GET {url}")

    client.get.side_effect = get
    return client


def test_ticket_mode_validation_reads_the_object_instead_of_following_the_reference(real_s3):
    reference = ds.write_and_presign_ontology_download(NS, ONTOLOGY_IRI, "@prefix x: <http://x> .")
    client = _catalog_client({"downloadUrl": reference, "expiresInSeconds": 3600})
    with patch.object(httpx, "Client", return_value=client):
        assert vr._fetch_ontology_turtle("http://oc", ONTOLOGY_IRI, namespace=NS) == "@prefix x: <http://x> ."
    assert all(not str(call.args[0]).startswith("/files/") for call in client.get.call_args_list)


def test_ticket_mode_validation_fails_clearly_when_the_object_is_missing(real_s3):
    client = _catalog_client({"downloadUrl": "/files/ontology." + "x" * 43, "expiresInSeconds": 3600})
    with patch.object(httpx, "Client", return_value=client), pytest.raises(ValueError, match="download"):
        vr._fetch_ontology_turtle("http://oc", ONTOLOGY_IRI, namespace=NS)
