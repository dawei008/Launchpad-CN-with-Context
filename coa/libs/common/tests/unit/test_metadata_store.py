# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Tests for coa_common.metadata_store."""

import pytest
from coa_common.metadata_store import MetadataStoreClient

# ---------------------------------------------------------------------------
# Abstract base class contract
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestMetadataStoreClientIsAbstract:
    def test_cannot_instantiate(self):
        with pytest.raises(TypeError):
            MetadataStoreClient()  # type: ignore[abstract]
