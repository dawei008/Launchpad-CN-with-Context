# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Test helper: a moto-backed metadata table.

Imported only from tests; ``moto`` is a development dependency and is never
available (or needed) in a deployed Lambda.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import boto3
from moto import mock_aws

from .dynamodb import table_definition

DEFAULT_METADATA_TABLE = "test-metadata-store"


@contextmanager
def mock_metadata_store_table(table_name: str = DEFAULT_METADATA_TABLE, region: str = "us-east-1") -> Iterator[Any]:
    """Yield a moto-backed metadata table (boto3 ``Table`` resource).

    The caller sets fake AWS credentials and, to route the factory to it,
    ``METADATA_STORE_TABLE_NAME``.
    """
    with mock_aws():
        yield boto3.resource("dynamodb", region_name=region).create_table(**table_definition(table_name))
