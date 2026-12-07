# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The version counter that tells the authorizer its remembered roles are out of date.

The authorizer keeps the roles it resolved for a principal in memory and reads
this counter on every request; a higher number than the one it last saw drops
what it remembers (``handler._check_cache_version``).

Two things advance it. The grants and roles tables' streams do
(``stream_handler``), some seconds after any change, whoever made it. And the
code that writes or removes a grant does, here, before it answers: the person
a grant was given to, or taken from, may send their next request in the same
second, and that request must be decided on the grants as they now are.

Only a write that changed a grant advances it. A removal that removed nothing,
or a create answered from the idempotency record, changes no grant and must
not make every authorizer forget what it knows: that would be one cheap
request of a namespace owner against everybody's.

The table also holds, per principal, where the grant last written for that
principal is (``LAST_GRANT#<principal key>``): the authorizer finds a
principal's grants through an index that shows a write a little later than
the table does, and reads this right after the counter moved so that a first
grant is known before the index shows it.
"""

from __future__ import annotations

import os

import structlog
from coa_common import sync_boto_config
from coa_common.dao import DynamoDBDAO

logger = structlog.get_logger(__name__)

CACHE_VERSION_KEY = {"PK": "CACHE_VERSION", "SK": "CURRENT"}
CACHE_VERSION_ATTRIBUTE = "version"
TABLE_ENV = "CACHE_INVALIDATION_TABLE_NAME"
LAST_GRANT_PARTITION_ATTRIBUTE = "grantPartition"

# The caller is answering a request, inside its own time limit (the grants API: 10 s):
# one attempt, three seconds at most, then the stream's advance is waited for instead.
_CONNECT_TIMEOUT_SECONDS = 1
_READ_TIMEOUT_SECONDS = 2
_ATTEMPTS = 1


def last_grant_key(principal_key: str) -> dict[str, str]:
    """The item that says where the grant last written for ``principal_key`` (``User::…``) is."""
    return {"PK": f"LAST_GRANT#{principal_key}", "SK": "CURRENT"}


def advance_cache_version(*, after: str, granted: str | None = None) -> bool:
    """Advance the counter after a grant was written or removed; say whether it was advanced.

    Call it only when a grant item changed. ``granted`` is the table partition
    (``PK``) of a grant that was written, ``<resource>#<principal key>``; it is
    noted for its principal before the counter moves.

    Never raises and never undoes the write: when the counter cannot be
    advanced (no table configured for this function, DynamoDB refusing) the
    stream still advances it a few seconds later. ``after`` names the write
    for the log.
    """
    table = os.environ.get(TABLE_ENV)
    region = os.environ.get("AWS_REGION")
    if not table or not region:
        logger.warning("cache_version_not_advanced", after=after, cause="not configured")
        return False
    try:
        dao = DynamoDBDAO(
            table,
            region=region,
            config=sync_boto_config(
                read_timeout=_READ_TIMEOUT_SECONDS, connect_timeout=_CONNECT_TIMEOUT_SECONDS, max_attempts=_ATTEMPTS
            ),
        )
        if granted and "#" in granted:
            dao.update(
                last_grant_key(granted.split("#", 1)[1]),
                {LAST_GRANT_PARTITION_ATTRIBUTE: granted},
                auto_timestamp=False,
            )
        dao.atomic_increment(key=CACHE_VERSION_KEY, attribute=CACHE_VERSION_ATTRIBUTE)
    except Exception:
        logger.warning("cache_version_not_advanced", after=after, cause="write failed", exc_info=True)
        return False
    return True
