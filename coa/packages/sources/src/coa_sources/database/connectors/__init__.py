# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Connector framework for structured data source metadata discovery."""

from coa_control_plane_server.models.source_sub_type import SourceSubType

from .base import (
    ConnectionCheck,
    ConnectionTestResult,
    MetadataConnector,
)
from .glue_catalog import GlueCatalogConnector
from .jdbc import JdbcConnector

__all__ = [
    "ConnectionCheck",
    "ConnectionTestResult",
    "GlueCatalogConnector",
    "JdbcConnector",
    "MetadataConnector",
    "get_connector",
]

CONNECTOR_REGISTRY: dict[str, type[MetadataConnector]] = {
    SourceSubType.GLUE_DATABASE: GlueCatalogConnector,
    SourceSubType.JDBC_DATABASE: JdbcConnector,
}


def get_connector(source_type: str) -> MetadataConnector:
    """Return a connector instance for the given source type."""
    cls = CONNECTOR_REGISTRY.get(source_type)
    if not cls:
        raise ValueError(f"Unsupported source type: {source_type}")
    return cls()
