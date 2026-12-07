# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Regression tests: numeric/Decimal query results must serialize.

The SSE ``done`` event serializes rows via stdlib json, which rejects Decimal.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from coa_serve.serialization import json_safe as _json_safe

pytestmark = pytest.mark.unit


class TestEmitterJsonSafe:
    def test_decimal_becomes_float(self) -> None:
        assert _json_safe(Decimal("99.9")) == 99.9

    def test_nested_containers_are_sanitized(self) -> None:
        out = _json_safe({"result": {"resultRows": [{"amt": Decimal("1.5")}, {"amt": Decimal("2")}]}})
        # Must be plain json.dumps-able (no custom encoder).
        json.dumps(out)
        assert out["result"]["resultRows"][0]["amt"] == 1.5
        assert out["result"]["resultRows"][1]["amt"] == 2.0

    def test_native_types_pass_through(self) -> None:
        val = {"a": 1, "b": "x", "c": [True, None, 3.14]}
        assert _json_safe(val) == val
