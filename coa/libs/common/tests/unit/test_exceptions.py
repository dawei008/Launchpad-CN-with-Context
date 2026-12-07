# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for coa_common.exceptions."""

from __future__ import annotations

import pytest
from coa_common.exceptions import SCLError

pytestmark = pytest.mark.unit


class TestSCLError:
    def test_default_code(self):
        err = SCLError("boom")
        assert err.code == "INTERNAL_ERROR"
        assert str(err) == "boom"

    def test_custom_code(self):
        err = SCLError("boom", code="CUSTOM")
        assert err.code == "CUSTOM"
