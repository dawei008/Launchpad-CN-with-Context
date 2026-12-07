# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The metadata-store contract, as an executable suite.

Every test states something a v0.3.11 caller relies on (the caller is named in
the docstring). The suite is run against ``DynamoDBMetadataStore`` on moto by
``test_metadata_store_contract.py``.

Behaviour beyond what callers rely on (name uniqueness, idempotent deletes,
strong consistency) is tested in the store's own test module, and listed in
``docs/cn/interfaces/metadata-store.md``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from botocore.exceptions import ClientError
from coa_common.metadata_store import MetadataStoreClient, MetadataStoreError
from coa_common.metadata_store.base import AssetResult

FORM_NAME = "CoaTableMetadata"
ASSET_TYPE = "CoaRelationalTable"
#: packages/sources/src/coa_sources/api/contract.py: PAGINATION_TOKEN_MAX_LENGTH.
PAGINATION_TOKEN_MAX_LENGTH = 8192
SOURCE_A = "11111111-aaaa-4aaa-8aaa-aaaa11111111"
SOURCE_B = "22222222-bbbb-4bbb-8bbb-bbbb22222222"


def forms(payload: dict[str, Any]) -> list[dict[str, str]]:
    """``formsInput`` in the shape ``coa_common.table_forms.build_forms_input`` produces."""
    return [{"formName": FORM_NAME, "content": json.dumps(payload), "typeIdentifier": FORM_NAME}]


def form_content(forms_output: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """Parse the table form the way every caller does (``formName`` then ``content``)."""
    for form in forms_output or []:
        if form.get("formName") == FORM_NAME:
            return dict(json.loads(form["content"]))
    return None


def is_search_validation_error(exc: BaseException) -> bool:
    """Copy of ``coa_sources.api.database_routes._is_search_validation_error``.

    The sources API answers 400 instead of 500 exactly when this is true. The
    real function is exercised against the DynamoDB store in
    ``packages/sources/tests/unit/api/test_metadata_store_dynamodb_backend.py``.
    """
    cause = exc if isinstance(exc, ClientError) else exc.__cause__
    if not isinstance(cause, ClientError):
        return False
    if cause.response.get("Error", {}).get("Code") == "ValidationException":
        return True
    return cause.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 400


def list_all(
    store: MetadataStoreClient,
    project_id: str,
    search_text: str,
    *,
    page_size: int = 50,
    include_forms: bool = False,
    max_pages: int = 200,
) -> list[AssetResult]:
    """Page a search to the end, as every caller's loop does."""
    items: list[AssetResult] = []
    token: str | None = None
    for _ in range(max_pages):
        result = store.search_assets(
            project_id=project_id,
            search_text=search_text,
            max_results=page_size,
            next_token=token,
            include_forms=include_forms,
        )
        assert len(result.items) <= page_size
        items.extend(result.items)
        token = result.next_token
        if not token:
            return items
    raise AssertionError("listing did not terminate")


def names_with_prefix(items: list[AssetResult], prefix: str) -> list[str]:
    """The re-filter every caller applies to a search page."""
    return sorted(i.name for i in items if i.name.startswith(prefix))


class MetadataStoreContract:
    """Mixin: subclasses provide ``store`` and ``store_factory`` fixtures."""

    @pytest.fixture
    def store(self) -> MetadataStoreClient:  # pragma: no cover - overridden
        raise NotImplementedError

    @pytest.fixture
    def store_factory(self) -> Callable[[], MetadataStoreClient]:  # pragma: no cover - overridden
        """Build another client on the same backing data (a second Lambda invocation)."""
        raise NotImplementedError

    @pytest.fixture
    def project(self, store: MetadataStoreClient) -> str:
        return store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000001").project_id

    @staticmethod
    def _asset(
        store: MetadataStoreClient,
        project_id: str,
        name: str,
        payload: dict[str, Any] | None = None,
        description: str = "a table",
    ) -> AssetResult:
        return store.create_asset(
            project_id=project_id,
            name=name,
            type_identifier=ASSET_TYPE,
            description=description,
            forms_input=forms(payload if payload is not None else {"tableId": name}),
        )

    # -- op 1: create_project ---------------------------------------------

    def test_create_project_returns_id_and_name(self, store: MetadataStoreClient) -> None:
        """namespace/service.py:85 stores ``project_id`` as ``dataZoneProjectId``."""
        result = store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000002", description="Namespace: sales")
        assert result.project_id
        assert isinstance(result.project_id, str)
        assert result.name == "aaaaaaaa-0000-4000-8000-aaaa00000002"

    def test_projects_get_distinct_ids(self, store: MetadataStoreClient) -> None:
        """One project per namespace; ids key everything else."""
        first = store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000003")
        second = store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000004")
        assert first.project_id != second.project_id

    # -- op 2: delete_project (rollback) ----------------------------------

    def test_delete_project_removes_an_empty_project(self, store: MetadataStoreClient, project: str) -> None:
        """namespace/service.py:247: rollback of a half-created namespace (project, maybe a member, no assets)."""
        store.create_project_membership(project_id=project, user_identifier="arn:aws:iam::123456789012:role/access")
        store.delete_project(project_id=project)
        with pytest.raises(MetadataStoreError):
            self._asset(store, project, f"DS#{SOURCE_A}:db.t")

    def test_delete_project_refuses_a_project_that_owns_assets(self, store: MetadataStoreClient, project: str) -> None:
        """namespace/cleanup.py: without the forced variant, a project with assets is not deleted."""
        asset = self._asset(store, project, f"DS#{SOURCE_A}:db.t")
        with pytest.raises(MetadataStoreError):
            store.delete_project(project_id=project)
        assert store.get_asset_forms(asset_id=asset.asset_id)["formsOutput"]

    # -- op 3: delete_project_cascade (namespace teardown) -----------------

    def test_cascade_delete_removes_the_project_and_its_assets(self, store: MetadataStoreClient, project: str) -> None:
        """namespace/cleanup.py:65-71: teardown owns the asset lifecycle."""
        store.create_project_membership(project_id=project, user_identifier="arn:aws:iam::123456789012:role/access")
        assets = [self._asset(store, project, f"DS#{SOURCE_A}:db.t{i}") for i in range(7)]
        other = store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000005").project_id
        survivor = self._asset(store, other, f"DS#{SOURCE_A}:db.t0")

        store.delete_project_cascade(project_id=project)

        for asset in assets:
            with pytest.raises(MetadataStoreError):
                store.get_asset_forms(asset_id=asset.asset_id)
        with pytest.raises(MetadataStoreError):
            self._asset(store, project, f"DS#{SOURCE_A}:db.new")
        # Another namespace's project is untouched.
        assert store.get_asset_forms(asset_id=survivor.asset_id)["formsOutput"]
        assert names_with_prefix(list_all(store, other, f"DS#{SOURCE_A}"), f"DS#{SOURCE_A}:") == [
            f"DS#{SOURCE_A}:db.t0"
        ]

    def test_cascade_delete_of_a_missing_project_is_success(self, store: MetadataStoreClient) -> None:
        """namespace/cleanup.py:73: "not found" is success, the step is retried by Step Functions."""
        store.delete_project_cascade(project_id="does-not-exist")

    def test_cascade_delete_can_be_repeated(self, store: MetadataStoreClient, project: str) -> None:
        """A retried DeletePlatform step runs the delete again."""
        self._asset(store, project, f"DS#{SOURCE_A}:db.t")
        store.delete_project_cascade(project_id=project)
        store.delete_project_cascade(project_id=project)

    # -- op 4: create_project_membership ----------------------------------

    def test_create_project_membership_succeeds(self, store: MetadataStoreClient, project: str) -> None:
        """namespace/service.py:364: creation fails if this raises; nothing reads the membership."""
        store.create_project_membership(
            project_id=project,
            user_identifier="arn:aws:iam::123456789012:role/coa-dev-dz-project-access",
            designation="PROJECT_OWNER",
        )

    # -- op 5: create_asset ------------------------------------------------

    def test_create_asset_returns_id_name_and_project(self, store: MetadataStoreClient, project: str) -> None:
        """metadata_writer.py:156."""
        name = f"DS#{SOURCE_A}:sales.orders"
        asset = self._asset(store, project, name)
        assert asset.asset_id
        assert asset.name == name
        assert asset.project_id == project

    def test_assets_get_distinct_ids(self, store: MetadataStoreClient, project: str) -> None:
        """Asset ids key revisions, reads and deletes."""
        first = self._asset(store, project, f"DS#{SOURCE_A}:sales.orders")
        second = self._asset(store, project, f"DS#{SOURCE_A}:sales.order_items")
        assert first.asset_id != second.asset_id

    def test_create_asset_in_a_missing_project_fails(self, store: MetadataStoreClient) -> None:
        """A scan that outlives its namespace must not leave assets behind."""
        with pytest.raises(MetadataStoreError):
            self._asset(store, "does-not-exist", f"DS#{SOURCE_A}:db.t")

    def test_description_is_cut_to_2048_characters(self, store: MetadataStoreClient, project: str) -> None:
        """smus.py:158-162: a long generated description must not fail the write."""
        asset = self._asset(store, project, f"DS#{SOURCE_A}:db.t", description="d" * 5000)
        assert store.get_asset_forms(asset_id=asset.asset_id)["description"] == "d" * 2048

    def test_asset_names_keep_their_exact_characters(self, store: MetadataStoreClient, project: str) -> None:
        """Names carry ``#``, ``:``, ``.``, case and non-ASCII table names (deserialize keys on them)."""
        name = f"DS#{SOURCE_A}:Sales_DB.订单 Table-1"
        asset = self._asset(store, project, name, {"tableId": "x"})
        assert asset.name == name
        found = store.find_asset_by_name(project_id=project, name=name)
        assert found is not None
        assert found.asset_id == asset.asset_id

    @pytest.mark.parametrize("length", [257, 1000])
    def test_asset_name_over_256_characters_is_refused(
        self, store: MetadataStoreClient, project: str, length: int
    ) -> None:
        """DataZone's limit (API reference). Nothing may be stored on one backend that the other would refuse."""
        with pytest.raises(MetadataStoreError):
            self._asset(store, project, f"DS#{SOURCE_A}:".ljust(length, "n"))

    def test_asset_name_of_256_characters_is_accepted(self, store: MetadataStoreClient, project: str) -> None:
        """The longest name both backends take, here with non-ASCII characters."""
        name = f"DS#{SOURCE_A}:".ljust(256, "表")
        asset = self._asset(store, project, name)
        found = store.find_asset_by_name(project_id=project, name=name)
        assert found is not None
        assert found.asset_id == asset.asset_id

    # -- op 8: get_asset_forms --------------------------------------------

    def test_get_asset_forms_returns_the_form_as_written(self, store: MetadataStoreClient, project: str) -> None:
        """reader.py:189-197 and four other readers take ``formsOutput[i].formName`` / ``.content``."""
        payload = {"tableId": "sales.orders", "columns": json.dumps([{"name": "id", "description": '标识 "id"'}])}
        asset = self._asset(store, project, f"DS#{SOURCE_A}:sales.orders", payload)

        detail = store.get_asset_forms(asset_id=asset.asset_id)

        assert isinstance(detail["formsOutput"], list)
        assert form_content(detail["formsOutput"]) == payload
        # The content is the exact string that was written, not a re-serialization.
        assert detail["formsOutput"][0]["content"] == forms(payload)[0]["content"]

    def test_get_asset_forms_of_a_missing_asset_raises(self, store: MetadataStoreClient, project: str) -> None:
        """bulk_review/worker.py:172 and reader.py:182 treat the exception as "skip this asset"."""
        with pytest.raises(MetadataStoreError):
            store.get_asset_forms(asset_id="does-not-exist")

    # -- op 6: create_asset_revision --------------------------------------

    def test_revision_replaces_the_whole_form_and_is_read_back_at_once(
        self, store: MetadataStoreClient, project: str
    ) -> None:
        """review_logic.py:17: the table is one atomic write; database_routes reads it right after."""
        name = f"DS#{SOURCE_A}:sales.orders"
        asset = self._asset(store, project, name, {"reviewStatus": "PENDING_REVIEW", "columns": "[1, 2, 3]"})

        revised = store.create_asset_revision(
            asset_id=asset.asset_id,
            name=name,
            description="approved",
            forms_input=forms({"reviewStatus": "APPROVED"}),
        )

        assert revised.asset_id == asset.asset_id
        assert revised.name == name
        detail = store.get_asset_forms(asset_id=asset.asset_id)
        assert form_content(detail["formsOutput"]) == {"reviewStatus": "APPROVED"}
        assert detail["description"] == "approved"

    def test_revisions_can_be_repeated(self, store: MetadataStoreClient, project: str) -> None:
        """Review, edit and key-validation routes each write a revision of the same asset."""
        name = f"DS#{SOURCE_A}:sales.orders"
        asset = self._asset(store, project, name)
        for i in range(5):
            store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"n": i}))
        assert form_content(store.get_asset_forms(asset_id=asset.asset_id)["formsOutput"]) == {"n": 4}

    def test_revision_of_a_missing_asset_raises(self, store: MetadataStoreClient, project: str) -> None:
        """bulk_review/worker.py:265: a failed write is reported, not dropped."""
        with pytest.raises(MetadataStoreError):
            store.create_asset_revision(asset_id="does-not-exist", name="n", forms_input=forms({}))

    def test_revision_does_not_create_a_second_asset(self, store: MetadataStoreClient, project: str) -> None:
        """metadata_writer.py:120-161 revises existing assets on a re-scan; the list must not grow."""
        name = f"DS#{SOURCE_A}:sales.orders"
        asset = self._asset(store, project, name)
        store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"n": 1}))
        listed = [i for i in list_all(store, project, f"DS#{SOURCE_A}") if i.name == name]
        assert [i.asset_id for i in listed] == [asset.asset_id]

    # -- op 7: delete_asset ------------------------------------------------

    def test_deleted_asset_is_gone_from_reads_and_listings(self, store: MetadataStoreClient, project: str) -> None:
        """sources_handler.py:842 and bulk_review/worker.py:541."""
        keep = self._asset(store, project, f"DS#{SOURCE_A}:db.keep")
        drop = self._asset(store, project, f"DS#{SOURCE_A}:db.drop")

        store.delete_asset(asset_id=drop.asset_id)

        with pytest.raises(MetadataStoreError):
            store.get_asset_forms(asset_id=drop.asset_id)
        assert store.find_asset_by_name(project_id=project, name=f"DS#{SOURCE_A}:db.drop") is None
        assert names_with_prefix(list_all(store, project, f"DS#{SOURCE_A}"), f"DS#{SOURCE_A}:") == [
            f"DS#{SOURCE_A}:db.keep"
        ]
        assert store.get_asset_forms(asset_id=keep.asset_id)["formsOutput"]

    def test_a_deleted_name_can_be_created_again(self, store: MetadataStoreClient, project: str) -> None:
        """bulk_review/worker.py:605-620: a rejected re-scan removes a table that a later scan re-adds."""
        name = f"DS#{SOURCE_A}:db.t"
        first = self._asset(store, project, name, {"n": 1})
        store.delete_asset(asset_id=first.asset_id)
        second = self._asset(store, project, name, {"n": 2})
        assert second.asset_id != first.asset_id
        assert form_content(store.get_asset_forms(asset_id=second.asset_id)["formsOutput"]) == {"n": 2}

    def test_listing_then_deleting_everything_leaves_nothing(self, store: MetadataStoreClient, project: str) -> None:
        """sources_handler.py:781-813: collect every id of a source, then delete from the list."""
        for i in range(60):
            self._asset(store, project, f"DS#{SOURCE_A}:db.t{i:03d}")
        other = self._asset(store, project, f"DS#{SOURCE_B}:db.t")

        ids = [i.asset_id for i in list_all(store, project, f"DS#{SOURCE_A}") if i.name.startswith(f"DS#{SOURCE_A}:")]
        assert len(ids) == 60
        for asset_id in ids:
            store.delete_asset(asset_id=asset_id)

        assert names_with_prefix(list_all(store, project, f"DS#{SOURCE_A}"), f"DS#{SOURCE_A}:") == []
        assert store.get_asset_forms(asset_id=other.asset_id)["formsOutput"]

    # -- op 9: search_assets ----------------------------------------------

    def test_listing_a_source_returns_every_asset_across_pages(self, store: MetadataStoreClient, project: str) -> None:
        """metadata_writer.py:58-89: the fully paged map is authoritative for create-or-revise."""
        expected = sorted(f"DS#{SOURCE_A}:db.t{i:03d}" for i in range(125))
        for name in expected:
            self._asset(store, project, name)

        items = list_all(store, project, f"DS#{SOURCE_A}")

        assert names_with_prefix(items, f"DS#{SOURCE_A}:") == expected
        mine = [i for i in items if i.name.startswith(f"DS#{SOURCE_A}:")]
        assert len({i.asset_id for i in mine}) == 125
        assert all(i.project_id == project for i in mine)

    def test_small_pages_still_reach_every_asset(self, store: MetadataStoreClient, project: str) -> None:
        """database_routes.py:1494-1498: the list route accepts maxResults from 1."""
        expected = sorted(f"DS#{SOURCE_A}:db.t{i}" for i in range(7))
        for name in expected:
            self._asset(store, project, name)
        for page_size in (1, 3, 7, 8):
            items = list_all(store, project, f"DS#{SOURCE_A}", page_size=page_size)
            assert names_with_prefix(items, f"DS#{SOURCE_A}:") == expected

    def test_listing_never_returns_another_projects_assets(self, store: MetadataStoreClient, project: str) -> None:
        """Namespaces are isolated by project."""
        other = store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000006").project_id
        self._asset(store, project, f"DS#{SOURCE_A}:db.mine")
        self._asset(store, other, f"DS#{SOURCE_A}:db.theirs")

        items = list_all(store, project, f"DS#{SOURCE_A}")

        assert [i.name for i in items] == [f"DS#{SOURCE_A}:db.mine"]

    def test_callers_prefix_filter_separates_sources(self, store: MetadataStoreClient, project: str) -> None:
        """Every caller keeps only ``DS#<id>:`` names; a longer source id sharing the prefix is not mixed in."""
        self._asset(store, project, f"DS#{SOURCE_A}:db.a")
        self._asset(store, project, f"DS#{SOURCE_A}x:db.ax")
        self._asset(store, project, f"DS#{SOURCE_B}:db.b")

        items = list_all(store, project, f"DS#{SOURCE_A}")

        assert names_with_prefix(items, f"DS#{SOURCE_A}:") == [f"DS#{SOURCE_A}:db.a"]

    def test_listing_an_unknown_source_is_empty_not_an_error(self, store: MetadataStoreClient, project: str) -> None:
        """metadata_writer.py: a fresh source yields an empty map and every table is a create."""
        self._asset(store, project, f"DS#{SOURCE_B}:db.b")
        result = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=50)
        assert names_with_prefix(result.items, f"DS#{SOURCE_A}:") == []

    def test_forms_are_inlined_only_on_request(self, store: MetadataStoreClient, project: str) -> None:
        """database_routes.py:1516-1523 lists with ``include_forms=True``; other callers do not pay for forms."""
        self._asset(store, project, f"DS#{SOURCE_A}:db.t1", {"tableId": "db.t1"})
        self._asset(store, project, f"DS#{SOURCE_A}:db.t2", {"tableId": "db.t2"})

        with_forms = list_all(store, project, f"DS#{SOURCE_A}", include_forms=True)
        without = list_all(store, project, f"DS#{SOURCE_A}")

        assert {i.name: form_content(i.forms_output) for i in with_forms} == {
            f"DS#{SOURCE_A}:db.t1": {"tableId": "db.t1"},
            f"DS#{SOURCE_A}:db.t2": {"tableId": "db.t2"},
        }
        assert all(i.forms_output is None for i in without)

    def test_inlined_forms_show_the_latest_revision(self, store: MetadataStoreClient, project: str) -> None:
        """The table list shows review status straight after a review."""
        name = f"DS#{SOURCE_A}:db.t1"
        asset = self._asset(store, project, name, {"reviewStatus": "PENDING_REVIEW"})
        store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"reviewStatus": "APPROVED"}))
        items = list_all(store, project, f"DS#{SOURCE_A}", include_forms=True)
        assert [form_content(i.forms_output) for i in items if i.name == name] == [{"reviewStatus": "APPROVED"}]

    def test_searching_a_full_name_returns_that_asset(self, store: MetadataStoreClient, project: str) -> None:
        """database_routes.py:1434-1446: the unrestricted fallback of ``_find_table_asset``, first page only."""
        wanted = self._asset(store, project, f"DS#{SOURCE_A}:sales.orders")
        self._asset(store, project, f"DS#{SOURCE_A}:sales.order_items")

        result = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}:sales.orders", max_results=50)

        assert wanted.asset_id in [i.asset_id for i in result.items if i.name == f"DS#{SOURCE_A}:sales.orders"]

    @pytest.mark.parametrize("max_results", [0, 51, 1000])
    def test_page_size_outside_1_to_50_is_refused(
        self, store: MetadataStoreClient, project: str, max_results: int
    ) -> None:
        """DataZone's ``maxResults`` range; database_routes.py:1494-1498 reduces larger requests to 50 itself."""
        with pytest.raises(MetadataStoreError):
            store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=max_results)

    def test_search_text_over_512_characters_is_refused(self, store: MetadataStoreClient, project: str) -> None:
        """DataZone's ``searchText`` limit; asset names (the longest search text used) are at most 256."""
        with pytest.raises(MetadataStoreError):
            store.search_assets(project_id=project, search_text="s" * 513, max_results=50)

    def test_page_token_is_an_opaque_string_within_the_api_limit(
        self, store: MetadataStoreClient, project: str
    ) -> None:
        """database_routes.py:1486-1489: the token goes to the browser and comes back as a query parameter."""
        for i in range(3):
            self._asset(store, project, f"DS#{SOURCE_A}:{'d' * 90}.{'t' * 120}{i}")
        result = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=2)
        assert isinstance(result.next_token, str)
        assert 0 < len(result.next_token) <= PAGINATION_TOKEN_MAX_LENGTH

    def test_page_token_works_in_a_later_invocation(
        self, store: MetadataStoreClient, store_factory: Callable[[], MetadataStoreClient], project: str
    ) -> None:
        """bulk_review/worker.py:206-236 carries the token to a continuation Lambda invocation."""
        expected = sorted(f"DS#{SOURCE_A}:db.t{i:02d}" for i in range(12))
        for name in expected:
            self._asset(store, project, name)

        first = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=5)
        assert first.next_token
        later = store_factory()
        rest: list[AssetResult] = []
        token: str | None = first.next_token
        while token:
            page = later.search_assets(
                project_id=project, search_text=f"DS#{SOURCE_A}", max_results=5, next_token=token
            )
            rest.extend(page.items)
            token = page.next_token

        assert names_with_prefix([*first.items, *rest], f"DS#{SOURCE_A}:") == expected

    @pytest.mark.parametrize(
        "token",
        [
            "not-a-token",
            "eyJvZmZzZXQiOjI1fQ==",  # base64 of {"offset":25}
            "eyJQSyI6ICJhIiwgIlNLIjogImIifQ",  # base64url of {"PK": "a", "SK": "b"}
            "W10=",  # base64 of []
            "x" * 5000,
        ],
    )
    def test_invalid_page_token_is_a_validation_error(
        self, store: MetadataStoreClient, project: str, token: str
    ) -> None:
        """database_routes.py:1453-1465, 1528-1529: a refused caller token must become HTTP 400, not 500."""
        self._asset(store, project, f"DS#{SOURCE_A}:db.t")
        with pytest.raises(MetadataStoreError) as excinfo:
            store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=50, next_token=token)
        assert is_search_validation_error(excinfo.value)

    # -- op 10: find_asset_by_name ----------------------------------------

    def test_find_asset_by_name_is_exact(self, store: MetadataStoreClient, project: str) -> None:
        """smus.py:307-347: ``orders`` must not resolve to ``order_items`` or ``orders_archive``."""
        orders = self._asset(store, project, f"DS#{SOURCE_A}:sales.orders")
        self._asset(store, project, f"DS#{SOURCE_A}:sales.order_items")
        self._asset(store, project, f"DS#{SOURCE_A}:sales.orders_archive")
        self._asset(store, project, f"DS#{SOURCE_B}:sales.orders")

        found = store.find_asset_by_name(project_id=project, name=f"DS#{SOURCE_A}:sales.orders")

        assert found is not None
        assert found.asset_id == orders.asset_id
        assert found.name == f"DS#{SOURCE_A}:sales.orders"
        assert found.project_id == project

    def test_find_asset_by_name_returns_none_when_absent(self, store: MetadataStoreClient, project: str) -> None:
        """table_enricher.py:632-637 and metadata_writer.py:216 treat ``None`` as "no such asset"."""
        self._asset(store, project, f"DS#{SOURCE_A}:sales.orders_archive")
        assert store.find_asset_by_name(project_id=project, name=f"DS#{SOURCE_A}:sales.orders") is None
        assert store.find_asset_by_name(project_id=project, name=f"DS#{SOURCE_A}:sales") is None

    def test_find_asset_by_name_is_scoped_to_the_project(self, store: MetadataStoreClient, project: str) -> None:
        """Two namespaces can register the same source id and table."""
        other = store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000007").project_id
        self._asset(store, other, f"DS#{SOURCE_A}:sales.orders")
        assert store.find_asset_by_name(project_id=project, name=f"DS#{SOURCE_A}:sales.orders") is None

    def test_found_asset_id_reads_and_revises_the_asset(self, store: MetadataStoreClient, project: str) -> None:
        """database_routes: find by name, read the form, write a revision — the round trip of a review."""
        name = f"DS#{SOURCE_A}:sales.orders"
        self._asset(store, project, name, {"reviewStatus": "PENDING_REVIEW"})

        found = store.find_asset_by_name(project_id=project, name=name)
        assert found is not None
        assert form_content(store.get_asset_forms(asset_id=found.asset_id)["formsOutput"]) == {
            "reviewStatus": "PENDING_REVIEW"
        }
        store.create_asset_revision(asset_id=found.asset_id, name=name, forms_input=forms({"reviewStatus": "REJECTED"}))
        assert form_content(store.get_asset_forms(asset_id=found.asset_id)["formsOutput"]) == {
            "reviewStatus": "REJECTED"
        }
