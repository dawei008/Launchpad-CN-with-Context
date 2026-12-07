# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Remove credentials from text that came back from the provider.

An upstream error body is untrusted: a gateway can echo the request's
``Authorization`` header or the key itself. Anything taken from a response and
put into an exception, a log line or a trace goes through :func:`redact` first.
"""

from __future__ import annotations

import re

REDACTED = "[redacted]"
_VALUE = r"""[^\s"',;}\]]+"""
_FIELDS = r"(?:proxy-)?authorization|x-api-key|api[-_ ]?key|token"
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # "Bearer <token>" wherever it appears.
    (re.compile(rf"(?i)\bbearer\s+{_VALUE}"), f"Bearer {REDACTED}"),
    # Header or field dumps: Authorization: ..., "x-api-key": "...", api_key=..., API Key = ...
    (
        re.compile(rf"""(?i)\b({_FIELDS})\b(["']?\s*[:=]\s*["']?)(?!\[redacted\]){_VALUE}"""),
        rf"\1\2{REDACTED}",
    ),
    # OpenAI-style keys.
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}"), REDACTED),
)


def redact(text: str, *secrets: str | None) -> str:
    """Return ``text`` with the given secret values and credential-looking tokens removed.

    ``secrets`` are exact values to remove (the configured API key). They are
    removed first, so a key in an unusual format is caught even where no pattern
    would recognise it.
    """
    for secret in secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, REDACTED)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
