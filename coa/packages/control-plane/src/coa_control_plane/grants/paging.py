# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Paging of the namespace and platform grant listings.

``maxResults`` is the page size; ``nextToken`` is an opaque base64-encoded DynamoDB LastEvaluatedKey. The caller checks
a decoded key against the partition it lists (``coa_common.pagination.check_start_key``).
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

from coa_common.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE


def page_size(query_params: dict[str, Any]) -> int | str:
    """The requested page size, or the message of a 400 when it is not an integer in range."""
    raw_max = query_params.get("maxResults")
    try:
        max_results = int(raw_max) if raw_max is not None else DEFAULT_PAGE_SIZE
    except (TypeError, ValueError):
        return "maxResults must be an integer"
    if max_results < 1 or max_results > MAX_PAGE_SIZE:
        return f"maxResults must be between 1 and {MAX_PAGE_SIZE}"
    return max_results


def decode_next_token(token: str) -> dict[str, Any]:
    """Decode a pagination token, raising ValueError with a specific reason."""
    try:
        raw = base64.b64decode(token, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("not valid base64") from exc
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("not valid JSON") from exc
    if not isinstance(decoded, dict):
        raise ValueError("must decode to a key object")
    return decoded


def encode_next_token(key: dict[str, Any]) -> str:
    """The nextToken that resumes a listing after ``key``."""
    return base64.b64encode(json.dumps(key).encode()).decode()
