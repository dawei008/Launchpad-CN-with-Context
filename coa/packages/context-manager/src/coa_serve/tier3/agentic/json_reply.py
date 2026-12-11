# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The JSON object in a model's reply (the planner's and the decomposer's)."""

from __future__ import annotations

import json
from typing import Any


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract and parse the first JSON object from ``text``.

    Handles a bare JSON object, one wrapped in ```` ```json ```` fences, or one
    embedded in surrounding prose by slicing from the first ``{`` to the last
    ``}``. Returns ``None`` on any parse failure.
    """
    if not text:
        return None
    candidate = text.strip()
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        pass
    # Fall back to slicing the outermost braces out of surrounding prose/fences.
    first = candidate.find("{")
    last = candidate.rfind("}")
    if first == -1 or last == -1 or last <= first:
        return None
    try:
        parsed = json.loads(candidate[first : last + 1])
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None
