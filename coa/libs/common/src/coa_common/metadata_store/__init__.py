# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Metadata store abstraction and implementations."""

from .base import AssetResult, MetadataStoreClient, ProjectResult, SearchResult
from .catalog_reader import read_approved_catalog
from .dynamodb import DynamoDBMetadataStore
from .exceptions import (
    AssetNameConflictError,
    AssetTooLargeError,
    InvalidPageTokenError,
    MetadataStoreError,
)
from .factory import build_metadata_store_client
from .reader import read_assets_for_datasource

__all__ = [
    "AssetNameConflictError",
    "AssetResult",
    "AssetTooLargeError",
    "DynamoDBMetadataStore",
    "InvalidPageTokenError",
    "MetadataStoreClient",
    "MetadataStoreError",
    "ProjectResult",
    "SearchResult",
    "build_metadata_store_client",
    "read_approved_catalog",
    "read_assets_for_datasource",
]
