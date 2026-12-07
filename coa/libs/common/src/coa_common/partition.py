# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""AWS partition and DNS suffix for run-time code.

ARNs and service hosts differ between partitions: ``arn:aws:`` and
``amazonaws.com`` in the commercial partition, ``arn:aws-cn:`` and
``amazonaws.com.cn`` in the China partition. Run-time code that builds either
one calls these helpers instead of writing the literal, so the same image runs
in every partition. This module is the only place in Python that maps a region
to a partition; ``scripts/cn_lint.sh`` rejects new hard-coded literals elsewhere.

The CDK side uses ``cdk.Aws.PARTITION`` / ``cdk.Aws.URL_SUFFIX``; see
``docs/cn/interfaces/partition.md``.
"""

from __future__ import annotations

import os

# Region prefix -> (partition, DNS suffix). The first matching prefix wins; a
# region that matches none is in the commercial partition.
_PARTITIONS: tuple[tuple[str, str, str], ...] = (
    ("cn-", "aws-cn", "amazonaws.com.cn"),
    ("us-gov-", "aws-us-gov", "amazonaws.com"),
)
_DEFAULT_PARTITION = "aws"
_DEFAULT_DNS_SUFFIX = "amazonaws.com"


def _region(region: str | None) -> str:
    """The given region, else the one the Lambda/ECS/AgentCore runtime sets."""
    return region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""


def _key(region: str | None) -> str:
    """The region as the lookup key: lower-cased, as the TypeScript helper does."""
    return _region(region).lower()


def aws_partition(region: str | None = None) -> str:
    """The partition of ``region``: ``aws``, ``aws-cn`` or ``aws-us-gov``.

    ``region`` defaults to ``AWS_REGION``, then ``AWS_DEFAULT_REGION``. With no
    region at all the answer is ``aws``, matching the ``us-east-1`` fallback the
    services use for the region itself.
    """
    name = _key(region)
    for prefix, partition, _suffix in _PARTITIONS:
        if name.startswith(prefix):
            return partition
    return _DEFAULT_PARTITION


def aws_dns_suffix(region: str | None = None) -> str:
    """The DNS suffix of ``region``'s partition, without a leading dot."""
    name = _key(region)
    for prefix, _partition, suffix in _PARTITIONS:
        if name.startswith(prefix):
            return suffix
    return _DEFAULT_DNS_SUFFIX


def agentcore_data_plane_endpoint(region: str | None = None) -> str:
    """Base URL of the Bedrock AgentCore data plane in ``region`` (no trailing slash)."""
    name = _region(region)
    return f"https://bedrock-agentcore.{name}.{aws_dns_suffix(name)}"


def partition_of_arn(arn: str) -> str | None:
    """The partition field of ``arn``, or None when ``arn`` is not an ARN.

    Use it to rebuild an ARN in the partition of one AWS returned (for example
    the caller identity) rather than in the partition the region implies.
    """
    parts = arn.split(":")
    if len(parts) < 6 or parts[0] != "arn" or not parts[1]:
        return None
    return parts[1]
