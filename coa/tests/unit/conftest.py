# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Repository-level unit test configuration: independent of the caller's AWS environment.

Most tests here run the deploy scripts in a subprocess whose environment starts from
``os.environ``. The scripts take the region from ``CDK_DEFAULT_REGION``, then
``AWS_DEFAULT_REGION``, then ``AWS_REGION`` (``scripts/lib/resolve-region.sh``), and
several behaviours follow from the region's partition. A test that is about a region
passes it in the subprocess environment; everything else gets the commercial default,
whatever the caller's shell exports.
"""

from __future__ import annotations

import os

# Overwrite, don't setdefault: an exported region (a China deployment shell, a CI runner
# in another region) is exactly the problem.
os.environ["AWS_REGION"] = "us-east-1"
os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
os.environ.pop("CDK_DEFAULT_REGION", None)
os.environ.pop("AWS_PROFILE", None)
os.environ.pop("AWS_DEFAULT_PROFILE", None)
os.environ["AWS_CONFIG_FILE"] = os.devnull
os.environ["AWS_SHARED_CREDENTIALS_FILE"] = os.devnull
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"

# The deploy scripts ask platform/guard, which adds the operator's own list of frozen environments
# when there is one. The tests read the repository's empty example in its place.
os.environ["LPCOA_FROZEN_ENVIRONMENTS"] = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "platform", "guard", "frozen-environments.example.json"
)
