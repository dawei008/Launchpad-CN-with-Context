# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Builds the metadata store of the deployment.

There is one store: :class:`DynamoDBMetadataStore` on the table named by
``METADATA_STORE_TABLE_NAME``. Nothing selects another.
"""

from __future__ import annotations

import os

from .base import MetadataStoreClient

# Imported here, not inside the function: a factory object must build the store
# class of its own import generation, so that the errors the store raises are
# the classes a caller imported alongside this factory. (A deferred import
# resolves against ``sys.modules`` at call time and can return a newer copy of
# the module if something re-imported the package in between.)
from .dynamodb import DynamoDBMetadataStore
from .exceptions import MetadataStoreError

TABLE_NAME_ENV = "METADATA_STORE_TABLE_NAME"


def build_metadata_store_client(*, region_name: str | None = None) -> MetadataStoreClient:
    """Build the metadata store client.

    Args:
        region_name: Region of the table; ``None`` leaves it to the SDK's own
            resolution. Access is IAM on the table.

    Raises:
        MetadataStoreError: If ``METADATA_STORE_TABLE_NAME`` is not set.
    """
    table_name = os.environ.get(TABLE_NAME_ENV, "")
    if not table_name:
        raise MetadataStoreError(f"{TABLE_NAME_ENV} is not set")
    return DynamoDBMetadataStore(table_name=table_name, region_name=region_name)
