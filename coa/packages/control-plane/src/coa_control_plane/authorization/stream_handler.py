# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""DynamoDB Streams handler that bumps the cache version counter.

Triggered by changes to Roles and ResourceRoleMappings tables.
The authorizer Lambda checks this version on each invocation and
clears its local role cache when a mismatch is detected.

The handlers that write a grant advance the counter themselves before they
answer (``cache_version.advance_cache_version``). This stream is what covers
every other writer (the deployment's seed, a write made by hand) and a handler
whose own advance failed.
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from coa_common.dao import DynamoDBDAO

from coa_control_plane.authorization.cache_version import CACHE_VERSION_ATTRIBUTE, CACHE_VERSION_KEY

logger = structlog.get_logger(__name__)


def handler(event: dict[str, Any], context: Any) -> None:  # noqa: ARG001
    """Process DynamoDB Stream records and bump the cache version counter."""
    table_name = os.environ.get("CACHE_INVALIDATION_TABLE_NAME", "")
    region = os.environ["AWS_REGION"]

    if not table_name:
        logger.error("CACHE_INVALIDATION_TABLE_NAME not set")
        return

    records = event.get("Records", [])
    if not records:
        return

    logger.info("Processing stream records", count=len(records))

    dao = DynamoDBDAO(table_name, region=region)

    dao.atomic_increment(key=CACHE_VERSION_KEY, attribute=CACHE_VERSION_ATTRIBUTE)
    logger.info("Cache version bumped")
