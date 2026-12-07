# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for namespace ValidationError -> 400 message formatting."""

from __future__ import annotations

import pytest
from coa_control_plane.namespace.validation_errors import format_validation_error
from coa_control_plane_server.models.create_namespace_request_content import CreateNamespaceRequestContent
from pydantic import ValidationError

pytestmark = pytest.mark.unit


def _error(body: dict) -> str:
    with pytest.raises(ValidationError) as exc:
        CreateNamespaceRequestContent.model_validate(body)
    return format_validation_error(exc.value)


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("owner", "a@b.com<script>", "owner must be a valid email address"),
        ("displayName", "x<y", "displayName may not contain '<', '>', or control characters"),
        (
            "description",
            "x>y",
            "description may not contain '<', '>', or control characters other than tab and newline",
        ),
    ],
)
def test_pattern_failures_get_field_message(field: str, value: str, expected: str) -> None:
    assert _error({"name": "sales", "owner": "a@b.com", field: value}) == expected


def test_non_pattern_failures_keep_pydantic_message() -> None:
    message = _error({"name": "sales", "owner": "a@b.com", "displayName": "x" * 257})
    assert "at most 256 characters" in message


_NAME_RULE = (
    "name must be 3 to 64 characters: lowercase letters, digits and hyphens, starting and ending with a letter or digit"
)


@pytest.mark.parametrize(
    "name",
    [
        "Bad Name!",
        "客服工单",
        "ab",
        "a" * 65,
        "-tickets",
        "tickets-",
        "cs_tickets",
    ],
)
def test_a_refused_name_is_answered_with_the_rule(name: str) -> None:
    # The identifier is what a caller has to get right, and the generated text
    # for it is a regular expression (or a length that names no field).
    assert _error({"name": name, "owner": "a@b.com"}) == _NAME_RULE


def test_a_missing_name_is_answered_with_the_rule() -> None:
    # A caller who sends only the display name is told what else is needed.
    assert _error({"displayName": "客服工单", "owner": "a@b.com"}) == _NAME_RULE


def test_a_name_in_chinese_is_fine_as_the_display_name() -> None:
    request = CreateNamespaceRequestContent.model_validate(
        {"name": "domain-ab12cd", "displayName": "客服工单", "owner": "a@b.com"}
    )
    assert request.display_name == "客服工单"


def test_other_fields_keep_the_generated_text() -> None:
    # Only the name and the free-text fields are mapped.
    assert "regular expression" in _error({"name": "sales", "owner": "a@b.com", "clientToken": "a b"})
