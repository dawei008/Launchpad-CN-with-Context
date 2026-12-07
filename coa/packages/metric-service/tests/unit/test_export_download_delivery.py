# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Download delivery of the OSI export: presigned GET (stock) or entry ticket.

``COA_DOWNLOAD_DELIVERY`` unset or ``presigned`` must leave the S3 calls and the response
exactly as in v0.3.11; ``entry-ticket`` returns a download reference per
``docs/cn/interfaces/api-auth.md`` §7 and never presigns a GET.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import MagicMock, patch

import boto3
import pytest
from coa_common.download_tickets import DownloadAuthz, TicketForbiddenError, redeem_download_ticket
from coa_metrics.api import export_osi
from coa_metrics.neptune_client import MetricDefinition, MetricDialect
from moto import mock_aws

pytestmark = pytest.mark.unit

BUCKET = "coa-dev-metric-osi-123456789012"
NS = "0b6f5c0e-1111-4222-8333-444455556666"
PRESIGNED = "https://s3.example.com/download?X-Amz-Signature=abc"
EXPORT_KEY_RE = re.compile(rf"{NS}/exports/[0-9a-f-]{{36}}/metrics\.osi\.yaml")


def _event(authorizer: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/export-osi",
        "pathParameters": {"namespaceId": NS},
        "queryStringParameters": {"format": "s3"},
        "requestContext": {
            "authorizer": {"email": "alice@example.com", "sub": "sub-alice"} if authorizer is None else authorizer
        },
    }


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OSI_BUCKET_NAME", BUCKET)
    monkeypatch.delenv("COA_DOWNLOAD_DELIVERY", raising=False)
    neptune = MagicMock()
    neptune.get_metrics_bulk.return_value = [
        MetricDefinition(
            name="revenue",
            description="Total revenue",
            expression_dialects=[MetricDialect(dialect="POSTGRESQL", expression="SELECT SUM(x) FROM t")],
            data_source_id="ds-1",
            source_table="orders",
        )
    ]
    with patch.object(export_osi, "_get_neptune", return_value=neptune):
        yield


def _mock_s3() -> MagicMock:
    s3 = MagicMock()
    s3.put_object.return_value = {}
    s3.generate_presigned_url.return_value = PRESIGNED
    return s3


# ── Stock: nothing changes ──────────────────────────────────────────────────


@pytest.mark.parametrize("delivery", [None, "presigned"])
def test_stock_export_writes_and_presigns(monkeypatch, delivery):
    if delivery is not None:
        monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", delivery)
    s3 = _mock_s3()
    with patch.object(export_osi, "_get_s3_client", return_value=s3):
        response = export_osi.handler(_event(), None)

    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"downloadUrl": PRESIGNED, "expiresIn": 900}
    # The complete S3 conversation of v0.3.11: one write, one presign, nothing else.
    assert [call[0] for call in s3.method_calls] == ["put_object", "generate_presigned_url"]
    put = s3.put_object.call_args
    assert put.args == ()
    assert set(put.kwargs) == {"Bucket", "Key", "Body", "ContentType"}
    assert put.kwargs["Bucket"] == BUCKET
    assert EXPORT_KEY_RE.fullmatch(put.kwargs["Key"])
    assert put.kwargs["ContentType"] == "application/x-yaml"
    s3.generate_presigned_url.assert_called_once_with(
        "get_object", Params={"Bucket": BUCKET, "Key": put.kwargs["Key"]}, ExpiresIn=900
    )


def test_stock_helper_keeps_its_two_argument_form(monkeypatch):
    s3 = _mock_s3()
    with patch.object(export_osi, "_get_s3_client", return_value=s3):
        assert export_osi._write_to_s3(NS, "metrics: []") == {"downloadUrl": PRESIGNED, "expiresIn": 900}


# ── entry-ticket ────────────────────────────────────────────────────────────


@pytest.fixture
def tickets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", "entry-ticket")


def test_ticket_mode_returns_a_reference_and_never_presigns(tickets):
    s3 = _mock_s3()
    with patch.object(export_osi, "_get_s3_client", return_value=s3):
        response = export_osi.handler(_event(), None)

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert set(body) == {"downloadUrl", "expiresIn"}
    assert re.fullmatch(r"/files/metric\.[A-Za-z0-9_-]{43}", body["downloadUrl"])
    assert body["expiresIn"] == 900
    s3.generate_presigned_url.assert_not_called()
    export_put, record_put = s3.put_object.call_args_list
    assert EXPORT_KEY_RE.fullmatch(export_put.kwargs["Key"])
    assert record_put.kwargs["Bucket"] == BUCKET
    assert record_put.kwargs["Key"].startswith("download-tickets/")
    record = json.loads(record_put.kwargs["Body"])
    assert record["store"] == "metric"
    assert record["key"] == export_put.kwargs["Key"]
    assert record["sub"] == "sub-alice", "bound to the caller the authorizer identified"
    import time

    # The ticket lives as long as the response says (expiresIn 900), not longer.
    assert abs(record["exp"] - int(time.time()) - 900) <= 2
    assert record["authz"] == {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/export-osi",
        "pathParameters": {"namespaceId": NS},
    }


@pytest.mark.parametrize(
    "request_context",
    [{}, {"authorizer": {}}, {"authorizer": {"email": "a@example.com"}}, {"authorizer": None}, None],
)
def test_ticket_without_a_known_subject_is_unbound(tickets, request_context):
    # A direct invocation (MCP, deletion pipeline) has no authorizer subject.
    event = _event()
    if request_context is None:
        del event["requestContext"]
    else:
        event["requestContext"] = request_context
    s3 = _mock_s3()
    with patch.object(export_osi, "_get_s3_client", return_value=s3):
        response = export_osi.handler(event, None)
    assert response["statusCode"] == 200
    assert json.loads(s3.put_object.call_args_list[1].kwargs["Body"])["sub"] is None


def test_ticket_mode_failure_to_mint_is_the_stock_500(tickets):
    s3 = _mock_s3()
    s3.put_object.side_effect = [{}, RuntimeError("s3 down")]
    with patch.object(export_osi, "_get_s3_client", return_value=s3):
        response = export_osi.handler(_event(), None)
    assert response["statusCode"] == 500
    assert json.loads(response["body"]) == {"message": "Failed to write export to S3"}


@pytest.mark.parametrize("value", ["", "ticket", "Entry-Ticket"])
def test_unknown_delivery_value_fails_instead_of_guessing(monkeypatch, value):
    monkeypatch.setenv("COA_DOWNLOAD_DELIVERY", value)
    s3 = _mock_s3()
    with patch.object(export_osi, "_get_s3_client", return_value=s3):
        response = export_osi.handler(_event(), None)
    assert response["statusCode"] == 500
    s3.generate_presigned_url.assert_not_called()


def test_inline_export_is_untouched_by_the_mode(tickets):
    event = _event()
    event["queryStringParameters"] = {"format": "inline"}
    s3 = _mock_s3()
    with patch.object(export_osi, "_get_s3_client", return_value=s3):
        response = export_osi.handler(event, None)
    assert "content" in json.loads(response["body"])
    assert s3.method_calls == []


def test_reference_redeems_to_the_export_for_its_user_only(monkeypatch, tickets):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        s3 = boto3.client("s3", region_name="cn-northwest-1")
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "cn-northwest-1"})
        with patch.object(export_osi, "_get_s3_client", return_value=s3):
            body = json.loads(export_osi.handler(_event(), None)["body"])
        ticket = body["downloadUrl"].removeprefix("/files/")
        asked: list[DownloadAuthz] = []

        def authorize_as(subject: str):
            def authorize(authz: DownloadAuthz) -> dict[str, str]:
                asked.append(authz)
                return {"sub": subject}

            return authorize

        with pytest.raises(TicketForbiddenError):
            redeem_download_ticket(s3, buckets={"metric": BUCKET}, ticket=ticket, authorize=authorize_as("sub-bob"))
        redeemed = redeem_download_ticket(
            s3, buckets={"metric": BUCKET}, ticket=ticket, authorize=authorize_as("sub-alice")
        )

        assert asked[-1] == DownloadAuthz("GET", "/namespaces/{namespaceId}/export-osi", {"namespaceId": NS})
        assert EXPORT_KEY_RE.fullmatch(redeemed.key)
        assert b"revenue" in s3.get_object(Bucket=redeemed.bucket, Key=redeemed.key)["Body"].read()
