# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Abstract base for metadata store operations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ProjectResult:
    """Result of a project creation or retrieval."""

    project_id: str
    name: str


@dataclass(frozen=True)
class AssetResult:
    """Result of a data asset creation or retrieval."""

    asset_id: str
    name: str
    project_id: str
    forms_output: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class SearchResult:
    """Result of an asset search."""

    items: list[AssetResult]
    next_token: str | None = None


class MetadataStoreClient(ABC):
    """Abstract interface for metadata store operations.

    The implementation is :class:`DynamoDBMetadataStore`.
    """

    #: Page size :meth:`find_asset_by_name` asks for.
    _FIND_BY_NAME_PAGE_SIZE = 50

    @abstractmethod
    def create_project(self, *, name: str, description: str = "") -> ProjectResult:
        """Create a project.

        Raises:
            MetadataStoreError: on failure.
        """

    @abstractmethod
    def delete_project(self, *, project_id: str) -> None:
        """Delete a project.

        Raises:
            MetadataStoreError: on failure.
        """

    @abstractmethod
    def create_asset(
        self,
        *,
        project_id: str,
        name: str,
        type_identifier: str,
        description: str = "",
        forms_input: list[dict[str, str]] | None = None,
    ) -> AssetResult:
        """Create a data asset inside a project.

        Raises:
            MetadataStoreError: on failure.
        """

    @abstractmethod
    def create_asset_revision(
        self,
        *,
        asset_id: str,
        name: str,
        description: str = "",
        forms_input: list[dict[str, str]] | None = None,
    ) -> AssetResult:
        """Create a new revision of an existing asset.

        Raises:
            MetadataStoreError: on failure.
        """

    @abstractmethod
    def delete_asset(self, *, asset_id: str) -> None:
        """Delete a data asset.

        Raises:
            MetadataStoreError: on failure.
        """

    @abstractmethod
    def search_assets(
        self,
        *,
        project_id: str,
        search_text: str,
        max_results: int = 50,
        next_token: str | None = None,
        include_forms: bool = False,
        search_in_attributes: list[str] | None = None,
    ) -> SearchResult:
        """Search for assets within a project.

        When *include_forms* is True, implementations should request that the
        backend inline each asset's form data so that callers can avoid a
        per-asset ``get_asset_forms`` round-trip.  The form data is populated
        in :pyattr:`AssetResult.forms_output` only when requested.

        *search_in_attributes* narrows which asset attributes the backend
        matches *search_text* against.

        Raises:
            MetadataStoreError: on failure.
        """

    @abstractmethod
    def get_asset_forms(self, *, asset_id: str) -> dict[str, Any]:
        """Retrieve a data asset with its form content.

        Returns the full API response dict including formsOutput.

        Raises:
            MetadataStoreError: on failure or if not found.
        """

    @abstractmethod
    def create_project_membership(
        self, *, project_id: str, user_identifier: str, designation: str = "PROJECT_CONTRIBUTOR"
    ) -> None:
        """Add a user as a project member.

        Transient conflicts and throttling are retried with backoff; a conflict
        or error that persists is raised. Not idempotent on an existing
        membership — re-adding an already-present member may raise, since the
        backend does not document a distinct "already a member" success.

        Raises:
            MetadataStoreError: on failure.
        """

    def delete_project_cascade(self, *, project_id: str) -> None:
        """Delete a project together with every asset and membership in it.

        Used by namespace teardown, which is retried: a project that does not
        exist (any more) is success, and a call interrupted half-way can be
        repeated until nothing is left.

        Not abstract so that existing subclasses stay instantiable; a backend
        used for namespace teardown must override it.

        Raises:
            MetadataStoreError: on failure.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement delete_project_cascade")

    def find_asset_by_name(self, *, project_id: str, name: str, max_pages: int = 20) -> AssetResult | None:
        """Look an asset up by its exact name, or ``None`` when it does not exist.

        The default pages :meth:`search_assets` restricted to the name
        attribute and compares names exactly; a backend with a direct lookup
        overrides it. ``max_pages`` bounds the default; reaching it returns
        ``None``.

        Raises:
            MetadataStoreError: If the lookup itself fails. An absent asset is
                ``None``; a failed lookup is an error, so a caller never reads
                "not found" out of a broken search.
        """
        token: str | None = None
        for _ in range(max_pages):
            result = self.search_assets(
                project_id=project_id,
                search_text=name,
                max_results=self._FIND_BY_NAME_PAGE_SIZE,
                next_token=token,
                search_in_attributes=["name"],
            )
            for item in result.items:
                if item.name == name:
                    return item
            token = result.next_token
            if not token:
                return None
        return None
