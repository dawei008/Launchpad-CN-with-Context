# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Metadata store exceptions."""

from coa_common.exceptions import SCLError


class MetadataStoreError(SCLError):
    """Raised when a metadata store operation fails."""

    def __init__(self, message: str) -> None:
        """Initialize with ``message`` and the METADATA_STORE_ERROR code."""
        super().__init__(message, code="METADATA_STORE_ERROR")


class InvalidPageTokenError(MetadataStoreError):
    """Raised when a caller-supplied ``next_token`` is not a token of this listing.

    Stores raise it ``from`` a botocore ``ClientError`` with code
    ``ValidationException`` and HTTP status 400 (``exc.__cause__`` is such a
    ``ClientError``).
    """


class AssetNameConflictError(MetadataStoreError):
    """Raised when an asset with the same name already exists in the project."""


class AssetTooLargeError(MetadataStoreError):
    """Raised when an asset's forms cannot be stored within the backend's size limit.

    The write is refused as a whole; nothing is truncated. ``stored_bytes`` is
    the size that broke the limit, ``limit_bytes`` that limit, ``measure`` says
    what was measured (``"after compression"`` or ``"before compression"``) and
    ``raw_bytes`` is the size before any compression; each is ``None`` when the
    backend does not report it.
    """

    def __init__(
        self,
        message: str,
        *,
        stored_bytes: int | None = None,
        limit_bytes: int | None = None,
        raw_bytes: int | None = None,
        measure: str | None = None,
    ) -> None:
        """Initialize with ``message`` and the sizes involved."""
        super().__init__(message)
        self.stored_bytes = stored_bytes
        self.limit_bytes = limit_bytes
        self.raw_bytes = raw_bytes
        self.measure = measure
