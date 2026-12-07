# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Data-layer unit test configuration: independent of the caller's AWS environment."""

from __future__ import annotations

import os

# These tests assume the commercial default region: endpoints in fixtures are us-east-1
# ones and partition-dependent defaults are the stock ones. Overwrite, don't setdefault:
# a region exported by the caller's shell (a China deployment shell, a CI runner in
# another region) is exactly the problem. A test about another region sets it itself.
# The profile and config files go too, so botocore resolves nothing from the caller.
os.environ["AWS_REGION"] = "us-east-1"
os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
os.environ.pop("AWS_PROFILE", None)
os.environ.pop("AWS_DEFAULT_PROFILE", None)
os.environ["AWS_CONFIG_FILE"] = os.devnull
os.environ["AWS_SHARED_CREDENTIALS_FILE"] = os.devnull
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
