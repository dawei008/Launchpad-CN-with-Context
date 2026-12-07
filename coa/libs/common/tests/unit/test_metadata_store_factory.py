# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Tests for coa_common.metadata_store.factory."""

from __future__ import annotations

import pytest
from coa_common.metadata_store import (
    DynamoDBMetadataStore,
    MetadataStoreError,
    build_metadata_store_client,
)
from coa_common.metadata_store.testing import DEFAULT_METADATA_TABLE, mock_metadata_store_table

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("METADATA_STORE_TABLE_NAME", raising=False)


class TestTheOneStore:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    def test_builds_the_dynamodb_store(self, monkeypatch):
        monkeypatch.setenv("METADATA_STORE_TABLE_NAME", DEFAULT_METADATA_TABLE)
        with mock_metadata_store_table():
            client = build_metadata_store_client(region_name="us-east-1")
            assert isinstance(client, DynamoDBMetadataStore)
            project = client.create_project(name="n")
            assert client.find_asset_by_name(project_id=project.project_id, name="x") is None

    @pytest.mark.parametrize("value", ["datazone", "smus", "anything"])
    def test_no_variable_selects_another_store(self, monkeypatch, value):
        """``METADATA_STORE_BACKEND`` is not read: there is one store."""
        monkeypatch.setenv("METADATA_STORE_BACKEND", value)
        monkeypatch.setenv("METADATA_STORE_TABLE_NAME", "t")
        assert isinstance(build_metadata_store_client(region_name="us-east-1"), DynamoDBMetadataStore)

    def test_region_is_passed_on(self, monkeypatch):
        monkeypatch.setenv("METADATA_STORE_TABLE_NAME", "t")
        client = build_metadata_store_client(region_name="cn-northwest-1")
        assert isinstance(client, DynamoDBMetadataStore)
        assert client._client.meta.region_name == "cn-northwest-1"

    @pytest.mark.parametrize("table_name", [None, ""])
    def test_table_name_is_required(self, monkeypatch, table_name):
        if table_name is not None:
            monkeypatch.setenv("METADATA_STORE_TABLE_NAME", table_name)
        with pytest.raises(MetadataStoreError, match="METADATA_STORE_TABLE_NAME"):
            build_metadata_store_client()


class TestImportGeneration:
    """The factory, the store it builds and the errors that store raises come from one import of the package.

    ``packages/sources/tests/unit/api/test_sources_handler.py`` deletes every
    ``coa_common`` module from ``sys.modules`` and imports the handler again.
    A module imported before that (``database_routes``) keeps the factory and
    the error classes it imported. If that factory fetched the store class at
    call time it would get the new copy, whose ``AssetTooLargeError`` the old
    ``except AssetTooLargeError`` does not catch.
    """

    def test_factory_holds_its_own_store_class(self):
        from coa_common.metadata_store import dynamodb, exceptions, factory

        assert factory.DynamoDBMetadataStore is dynamodb.DynamoDBMetadataStore
        assert dynamodb.AssetTooLargeError is exceptions.AssetTooLargeError

    def test_errors_stay_catchable_after_the_package_is_imported_again(self, monkeypatch):
        import importlib
        import sys

        from coa_common.metadata_store import AssetTooLargeError as error_before
        from coa_common.metadata_store import build_metadata_store_client as factory_before

        saved = {name: module for name, module in sys.modules.items() if name.startswith("coa_common")}
        try:
            for name in saved:
                del sys.modules[name]
            error_after = importlib.import_module("coa_common.metadata_store").AssetTooLargeError
            assert error_after is not error_before  # the situation: two generations exist

            monkeypatch.setenv("METADATA_STORE_TABLE_NAME", DEFAULT_METADATA_TABLE)
            monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
            monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
            monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
            with mock_metadata_store_table():
                store = factory_before(region_name="us-east-1")
                project = store.create_project(name="n").project_id
                huge = [{"formName": "F", "typeIdentifier": "F", "content": "c" * 2_600_000}]
                with pytest.raises(error_before):
                    store.create_asset(project_id=project, name="DS#s:db.t", type_identifier="T", forms_input=huge)
        finally:
            for name in [n for n in sys.modules if n.startswith("coa_common")]:
                del sys.modules[name]
            sys.modules.update(saved)
