# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A DOCUMENTS source's bucket is read from its ARN in either partition."""

from __future__ import annotations

import pytest
from coa_serve.tier3.agentic.tools.document_tool import _bucket_from_source

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("arn", "bucket"),
    [
        ("arn:aws:s3:::corp-docs", "corp-docs"),
        ("arn:aws:s3:::corp-docs/prefix/key", "corp-docs"),
        ("arn:aws-cn:s3:::corp-docs", "corp-docs"),
        ("arn:aws-cn:s3:::corp-docs/prefix/key", "corp-docs"),
    ],
)
def test_bucket_is_parsed_from_the_arn(arn, bucket):
    assert _bucket_from_source({"sourceBucketArn": arn}) == bucket


def test_a_non_s3_arn_falls_through_to_the_bucket_field():
    item = {"sourceBucketArn": "arn:aws:iam::123456789012:role/x", "bucket": "fallback"}
    assert _bucket_from_source(item) == "fallback"
