# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Tests for coa_common.partition."""

import pytest
from coa_common.partition import (
    agentcore_data_plane_endpoint,
    aws_dns_suffix,
    aws_partition,
    partition_of_arn,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("region", "partition", "suffix"),
    [
        ("us-east-1", "aws", "amazonaws.com"),
        ("eu-west-1", "aws", "amazonaws.com"),
        ("ap-northeast-1", "aws", "amazonaws.com"),
        ("us-gov-west-1", "aws-us-gov", "amazonaws.com"),
        ("cn-northwest-1", "aws-cn", "amazonaws.com.cn"),
        ("cn-north-1", "aws-cn", "amazonaws.com.cn"),
    ],
)
def test_partition_and_suffix_for_region(region, partition, suffix):
    assert aws_partition(region) == partition
    assert aws_dns_suffix(region) == suffix


@pytest.mark.parametrize("region", ["CN-NORTHWEST-1", "Cn-North-1"])
def test_region_case_does_not_matter(region):
    assert aws_partition(region) == "aws-cn"
    assert aws_dns_suffix(region) == "amazonaws.com.cn"
    assert aws_partition("US-GOV-WEST-1") == "aws-us-gov"


def test_region_defaults_to_the_environment(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    assert aws_partition() == "aws-cn"
    assert aws_dns_suffix() == "amazonaws.com.cn"


def test_aws_default_region_is_the_second_choice(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "cn-north-1")
    assert aws_partition() == "aws-cn"


def test_no_region_anywhere_is_the_commercial_partition(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    assert aws_partition() == "aws"
    assert aws_dns_suffix() == "amazonaws.com"


def test_empty_region_falls_back_to_the_environment(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
    assert aws_partition("") == "aws-cn"


def test_agentcore_endpoint_is_unchanged_in_the_commercial_partition():
    assert agentcore_data_plane_endpoint("us-east-1") == "https://bedrock-agentcore.us-east-1.amazonaws.com"


def test_agentcore_endpoint_uses_the_china_suffix():
    assert (
        agentcore_data_plane_endpoint("cn-northwest-1") == "https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn"
    )


@pytest.mark.parametrize(
    ("arn", "expected"),
    [
        ("arn:aws:sts::123456789012:assumed-role/R/s", "aws"),
        ("arn:aws-cn:iam::123456789012:role/R", "aws-cn"),
        ("arn:aws-us-gov:s3:::bucket", "aws-us-gov"),
        ("not-an-arn", None),
        ("", None),
        ("arn::iam::123456789012:role/R", None),
    ],
)
def test_partition_of_arn(arn, expected):
    assert partition_of_arn(arn) == expected
