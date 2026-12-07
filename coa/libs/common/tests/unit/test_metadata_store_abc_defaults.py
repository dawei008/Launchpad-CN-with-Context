# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The non-abstract members of MetadataStoreClient."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from coa_common.metadata_store import (
    AssetNameConflictError,
    AssetTooLargeError,
    InvalidPageTokenError,
    MetadataStoreClient,
    MetadataStoreError,
)
from coa_common.metadata_store.base import AssetResult, ProjectResult, SearchResult

pytestmark = pytest.mark.unit


class _AbstractOnlyStore(MetadataStoreClient):
    """A subclass that defines only the abstract methods."""

    def __init__(self, pages: list[SearchResult] | None = None) -> None:
        self.pages = pages or []
        self.calls: list[dict[str, Any]] = []

    def create_project(self, *, name: str, description: str = "") -> ProjectResult:
        return ProjectResult(project_id="p", name=name)

    def delete_project(self, *, project_id: str) -> None:
        return None

    def create_asset(self, **kwargs: Any) -> AssetResult:
        return AssetResult(asset_id="a", name=kwargs["name"], project_id=kwargs["project_id"])

    def create_asset_revision(self, **kwargs: Any) -> AssetResult:
        return AssetResult(asset_id=kwargs["asset_id"], name=kwargs["name"], project_id="")

    def delete_asset(self, *, asset_id: str) -> None:
        return None

    def search_assets(self, **kwargs: Any) -> SearchResult:
        self.calls.append(kwargs)
        return self.pages[len(self.calls) - 1]

    def get_asset_forms(self, *, asset_id: str) -> dict[str, Any]:
        return {"formsOutput": []}

    def create_project_membership(self, **kwargs: Any) -> None:
        return None


def _asset(name: str) -> AssetResult:
    return AssetResult(asset_id=f"id-{name}", name=name, project_id="p")


class TestAbcDefaults:
    def test_a_subclass_with_only_the_abstract_methods_is_instantiable(self):
        """The other members are not abstract: a store or test double that defines only the abstract methods works."""
        assert isinstance(_AbstractOnlyStore(), MetadataStoreClient)

    def test_cascade_delete_must_be_implemented_to_be_used(self):
        with pytest.raises(NotImplementedError, match="_AbstractOnlyStore"):
            _AbstractOnlyStore().delete_project_cascade(project_id="p")

    def test_default_find_pages_a_name_restricted_search_and_matches_exactly(self):
        store = _AbstractOnlyStore(
            [
                SearchResult(items=[_asset("DS#s:db.order_items")], next_token="t1"),
                SearchResult(items=[_asset("DS#s:db.orders")], next_token="t2"),
            ]
        )

        found = store.find_asset_by_name(project_id="p", name="DS#s:db.orders")

        assert found == _asset("DS#s:db.orders")
        assert store.calls == [
            {
                "project_id": "p",
                "search_text": "DS#s:db.orders",
                "max_results": 50,
                "next_token": token,
                "search_in_attributes": ["name"],
            }
            for token in (None, "t1")
        ]

    def test_default_find_returns_none_when_the_listing_ends(self):
        store = _AbstractOnlyStore([SearchResult(items=[_asset("DS#s:db.order_items")], next_token=None)])
        assert store.find_asset_by_name(project_id="p", name="DS#s:db.orders") is None

    def test_default_find_stops_at_max_pages(self):
        store = _AbstractOnlyStore([SearchResult(items=[], next_token="more")] * 3)
        assert store.find_asset_by_name(project_id="p", name="x", max_pages=3) is None
        assert len(store.calls) == 3

    def test_default_find_lets_a_failed_search_raise(self):
        store = _AbstractOnlyStore()
        with (
            patch.object(store, "search_assets", side_effect=MetadataStoreError("search down")),
            pytest.raises(MetadataStoreError, match="search down"),
        ):
            store.find_asset_by_name(project_id="p", name="x")

    @pytest.mark.parametrize("error", [InvalidPageTokenError, AssetNameConflictError, AssetTooLargeError])
    def test_new_errors_are_metadata_store_errors(self, error):
        """Callers that catch MetadataStoreError keep catching them."""
        exc = error("x")
        assert isinstance(exc, MetadataStoreError)
        assert exc.code == "METADATA_STORE_ERROR"
