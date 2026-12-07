# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Shared fixtures for libs/common unit tests."""

from __future__ import annotations

import os

# The deployment's metric namespace prefix (coa_common.metrics). Without it no
# metric is published, so the tests that read emitted metrics need it. Overwrite,
# don't setdefault: an inherited value would change the namespaces asserted.
os.environ["COA_METRIC_NAMESPACE_PREFIX"] = "coa-test"
