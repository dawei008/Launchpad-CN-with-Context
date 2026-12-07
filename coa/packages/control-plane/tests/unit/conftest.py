# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Control-plane unit test configuration."""

import os

# Required by coa_common.response (lazy check at api_response() call time).
# Set before any handler imports to ensure api_response() can return error responses.
os.environ.setdefault("ALLOWED_ORIGIN", "https://test.example.com")
# The deployment's metric namespace prefix (coa_common.metrics). Without it no
# metric is published, so the tests that read emitted metrics need it. Overwrite,
# don't setdefault: an inherited value would change the namespaces asserted.
os.environ["COA_METRIC_NAMESPACE_PREFIX"] = "coa-test"

import sys  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _authorizer_is_not_settling():
    """Every test starts, and leaves, an authorizer that saw no grant change in the last seconds.

    For a few seconds after the version counter moved the authorizer reads grants
    from the table on every request (``handler._SETTLE_SECONDS``); a test that
    moved the counter must not put the next test into those seconds.
    """
    name = "coa_control_plane.authorization.handler"

    def not_settling() -> None:
        if name in sys.modules:
            sys.modules[name]._settle_until = 0.0
            sys.modules[name]._settling_cache.clear()

    not_settling()
    yield
    not_settling()
