# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A namespace's number of data sources, as the API returns it."""

from __future__ import annotations

from decimal import Decimal
from typing import Any


def source_count_of(item: dict[str, Any]) -> int:
    """The ``sourceCount`` of a namespaces-table item as an ``int``.

    The table returns its numbers as ``Decimal``, and the response serializer
    writes what it does not know as text: passed on as it is, the count leaves
    the API as ``"3"``. Anything that is not a whole count (absent, text, a
    fraction, negative) is 0, the value of a namespace without a source.
    """
    count = item.get("sourceCount")
    if isinstance(count, bool) or not isinstance(count, (int, Decimal)):
        return 0
    if count < 0 or count != int(count):
        return 0
    return int(count)
