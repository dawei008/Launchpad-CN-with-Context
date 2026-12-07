# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Shared formatting for namespace request ValidationError -> API 400 message.

The Smithy-generated models report a ``@pattern`` mismatch as
``"Value error, must validate the regular expression /.../"``, which is
unreadable in the UI. Replace it with a per-field message for the
free-text fields whose patterns reject markup, and for the name.
"""

from __future__ import annotations

from pydantic import ValidationError

_PATTERN_MESSAGES: dict[str, str] = {
    "owner": "owner must be a valid email address",
    "displayName": "displayName may not contain '<', '>', or control characters",
    "description": "description may not contain '<', '>', or control characters other than tab and newline",
}

# The name is the namespace's identifier: the one field a caller has to shape.
# Its pattern, its two length bounds and its absence are answered with the whole
# rule (``NamespaceName`` in the model), whichever of them failed.
_NAME_MESSAGE = (
    "name must be 3 to 64 characters: lowercase letters, digits and hyphens, starting and ending with a letter or digit"
)
_NAME_FAILURES = frozenset({"value_error", "string_too_short", "string_too_long", "missing"})


def format_validation_error(exc: ValidationError) -> str:
    """Return a 400 message for the first Pydantic validation error."""
    errors = exc.errors()
    if not errors:
        return str(exc)

    first = errors[0]
    loc = first.get("loc", ())
    field = loc[0] if loc else None
    if field == "name" and first.get("type") in _NAME_FAILURES:
        return _NAME_MESSAGE
    if first.get("type") == "value_error" and isinstance(field, str) and field in _PATTERN_MESSAGES:
        return _PATTERN_MESSAGES[field]
    return first.get("msg", str(exc))
