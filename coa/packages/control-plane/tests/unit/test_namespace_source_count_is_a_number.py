# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The number of data sources of a namespace leaves the API as a JSON number.

The namespaces table returns its numbers as ``Decimal`` and the response
serializer writes whatever it does not know as text, so a count would go out as
``"3"``. A reader that takes a count only when it is a number takes none: the
workbench would show "0 data sources" and a dash in every row.

The other tests of these handlers stand the table in with plain ``int``, which
the table never returns. These use what it does return.
"""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from coa_common.dao import PaginatedResult

NS_ID = "11111111-1111-4111-8111-111111111111"

# One item as the table returns it: every number a Decimal.
ITEM = {
    "PK": f"NS#{NS_ID}",
    "SK": "METADATA",
    "namespaceId": NS_ID,
    "name": "sales",
    "displayName": "Sales",
    "owner": "bob@example.com",
    "status": "ACTIVE",
    "sourceCount": Decimal("3"),
    "createdAt": "2026-05-01T10:00:00Z",
    "updatedAt": "2026-05-01T10:00:00Z",
}

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def env_vars(monkeypatch):
    monkeypatch.setenv("NAMESPACES_TABLE", "test-namespaces")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("ALLOWED_ORIGIN", "*")
    monkeypatch.setenv("RESOURCE_PREFIX", "coa-dev-")


def _count_in(body: str, *path: str):
    value = json.loads(body)
    for key in path:
        value = value[key]
    return value["sourceCount"]


def _is_the_number(count, expected: int) -> bool:
    return type(count) is int and count == expected


def test_the_list_gives_a_number():
    from coa_control_plane.namespace import list_handler

    event = {
        "httpMethod": "GET",
        "queryStringParameters": None,
        "requestContext": {"authorizer": {"userId": "admin", "globalRoles": "platform-admin", "groups": ""}},
    }
    with patch("coa_control_plane.namespace.list_handler.DynamoDBDAO") as dao_cls:
        namespaces, mappings = MagicMock(), MagicMock()
        dao_cls.side_effect = [namespaces, mappings]
        namespaces.scan.return_value = PaginatedResult(items=[ITEM, {**ITEM, "sourceCount": Decimal("0")}])
        response = list_handler.handler(event, None)

    assert response["statusCode"] == 200
    rows = json.loads(response["body"])["namespaces"]
    assert [row["sourceCount"] for row in rows] == [3, 0]
    assert all(type(row["sourceCount"]) is int for row in rows)


def test_one_namespace_gives_a_number():
    from coa_control_plane.namespace import get_handler

    get_handler._ns_dao = None
    with (
        patch("coa_control_plane.namespace.get_handler._get_ns_dao") as get_dao,
        patch(
            "coa_control_plane.namespace.get_handler.resolve_vkg_health_with_reason",
            return_value=("HEALTHY", None),
        ),
    ):
        get_dao.return_value.get.return_value = ITEM
        response = get_handler.handler({"pathParameters": {"namespaceId": NS_ID}}, None)

    assert response["statusCode"] == 200
    assert _is_the_number(_count_in(response["body"], "namespace"), 3)


def test_an_update_gives_a_number():
    from coa_control_plane.namespace import update_handler

    event = {
        "pathParameters": {"namespaceId": NS_ID},
        "httpMethod": "PUT",
        "resource": "/namespaces/{namespaceId}",
        "body": json.dumps({"displayName": "New Name"}),
    }
    with patch("coa_control_plane.namespace.update_handler._get_ns_dao") as get_dao:
        get_dao.return_value.get.side_effect = [ITEM, {**ITEM, "displayName": "New Name"}]
        response = update_handler.handler(event, None)

    assert response["statusCode"] == 200
    assert _is_the_number(_count_in(response["body"], "namespace"), 3)


def test_a_status_change_gives_a_number():
    from coa_control_plane.namespace import update_status_handler

    event = {
        "pathParameters": {"namespaceId": NS_ID},
        "body": json.dumps({"status": "ARCHIVED"}),
        "httpMethod": "PATCH",
        "resource": "/namespaces/{namespaceId}/status",
    }
    with patch("coa_control_plane.namespace.update_status_handler._get_ns_dao") as get_dao:
        get_dao.return_value.get.side_effect = [ITEM, {**ITEM, "status": "ARCHIVED"}]
        response = update_status_handler.handler(event, None)

    assert response["statusCode"] == 200
    assert _is_the_number(_count_in(response["body"], "namespace"), 3)


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (Decimal("3"), 3),
        (3, 3),
        (Decimal("0"), 0),
        (None, 0),
        ("3", 0),
        (Decimal("2.5"), 0),
        (Decimal("-1"), 0),
        (True, 0),
    ],
    ids=["decimal", "int", "zero", "absent", "text", "fraction", "negative", "bool"],
)
def test_what_is_not_a_whole_count_is_zero(stored, expected):
    from coa_control_plane.namespace.source_count import source_count_of

    item = {} if stored is None else {"sourceCount": stored}
    assert _is_the_number(source_count_of(item), expected)
