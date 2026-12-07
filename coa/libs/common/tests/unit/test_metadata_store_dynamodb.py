# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What the DynamoDB metadata store guarantees beyond the shared contract.

The shared contract (``metadata_store_contract.py``) holds for DataZone too.
These tests cover what only this store promises: atomic name uniqueness,
strongly consistent reads, its page tokens, the 400 KB item limit, idempotent
deletes, and a namespace teardown that leaves nothing behind.
"""

from __future__ import annotations

import base64
import json
import os
import zlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from coa_common.metadata_store import (
    AssetNameConflictError,
    AssetTooLargeError,
    DynamoDBMetadataStore,
    InvalidPageTokenError,
    MetadataStoreError,
)
from coa_common.metadata_store import dynamodb as ddb
from coa_common.metadata_store.testing import DEFAULT_METADATA_TABLE, mock_metadata_store_table
from metadata_store_contract import (
    ASSET_TYPE,
    FORM_NAME,
    SOURCE_A,
    SOURCE_B,
    form_content,
    forms,
    is_search_validation_error,
    list_all,
)

REGION = "us-east-1"
DYNAMODB_ITEM_LIMIT_BYTES = 400 * 1024

pytestmark = pytest.mark.unit


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_metadata_store_table(region=REGION) as tbl:
        yield tbl


@pytest.fixture
def store(table: Any) -> DynamoDBMetadataStore:
    return DynamoDBMetadataStore(table_name=DEFAULT_METADATA_TABLE, region_name=REGION)


@pytest.fixture
def project(store: DynamoDBMetadataStore) -> str:
    return store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000001").project_id


def _asset(store: DynamoDBMetadataStore, project_id: str, name: str, payload: dict[str, Any] | None = None) -> Any:
    return store.create_asset(
        project_id=project_id,
        name=name,
        type_identifier=ASSET_TYPE,
        description="a table",
        forms_input=forms(payload if payload is not None else {"tableId": name}),
    )


def _scan(table: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"ConsistentRead": True}
    while True:
        page = table.scan(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _item_size(value: Any) -> int:
    """Size of an item as DynamoDB counts it (names and values in UTF-8 bytes)."""
    if isinstance(value, dict):
        return 3 + sum(len(k.encode()) + 1 + _item_size(v) for k, v in value.items())
    if isinstance(value, list):
        return 3 + sum(1 + _item_size(v) for v in value)
    if isinstance(value, str):
        return len(value.encode())
    if isinstance(value, (int, Decimal)):
        return 21
    if hasattr(value, "value"):
        return len(bytes(value.value))
    return len(bytes(value))


def _record_requests(store: DynamoDBMetadataStore) -> list[tuple[str, dict[str, Any]]]:
    """Record every DynamoDB request the store sends, as (operation, parameters)."""
    calls: list[tuple[str, dict[str, Any]]] = []

    def _record(params: dict[str, Any], model: Any, **_: Any) -> None:
        calls.append((model.name, params))

    store._client.meta.events.register("provide-client-params.dynamodb", _record)
    return calls


# ---------------------------------------------------------------------------
# Name uniqueness
# ---------------------------------------------------------------------------


class TestNameUniqueness:
    def test_second_asset_with_the_same_name_is_refused(self, store, project, table):
        name = f"DS#{SOURCE_A}:sales.orders"
        first = _asset(store, project, name, {"n": 1})

        with pytest.raises(AssetNameConflictError):
            _asset(store, project, name, {"n": 2})

        assert [i.asset_id for i in list_all(store, project, f"DS#{SOURCE_A}")] == [first.asset_id]
        assert form_content(store.get_asset_forms(asset_id=first.asset_id)["formsOutput"]) == {"n": 1}
        # The refused create wrote nothing: one head and one body, plus the project.
        assert sorted(i["entity"] for i in _scan(table)) == ["ASSET", "ASSET_BODY", "PROJECT"]

    def test_conflict_is_a_metadata_store_error(self, store, project):
        """Callers catch MetadataStoreError (or Exception); the subclass must stay inside that."""
        name = f"DS#{SOURCE_A}:sales.orders"
        _asset(store, project, name)
        with pytest.raises(MetadataStoreError):
            _asset(store, project, name)

    def test_uniqueness_is_one_conditional_transaction_not_read_then_write(self, store, project):
        """The name is claimed by a condition inside the write, so two racing creates cannot both win."""
        calls = _record_requests(store)

        _asset(store, project, f"DS#{SOURCE_A}:sales.orders")

        writes = [(op, params) for op, params in calls if op not in ("GetItem",)]
        assert [op for op, _ in writes] == ["TransactWriteItems"]
        puts = [action["Put"] for action in writes[0][1]["TransactItems"]]
        assert len(puts) == 2
        assert {p["Item"]["SK"]["S"] for p in puts} == {f"ASSET#DS#{SOURCE_A}:sales.orders", "#BODY"}
        assert all(p["ConditionExpression"] == "attribute_not_exists(PK)" for p in puts)
        # The only reads are of the project (before and after the write), never of the name.
        reads = [params["Key"] for op, params in calls if op == "GetItem"]
        assert reads == [{"PK": {"S": f"PROJECT#{project}"}, "SK": {"S": "#META"}}] * 2
        assert [op for op, _ in calls] == ["GetItem", "TransactWriteItems", "GetItem"]

    def test_the_same_name_is_allowed_in_another_project(self, store, project):
        other = store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000002").project_id
        name = f"DS#{SOURCE_A}:sales.orders"
        first = _asset(store, project, name)
        second = _asset(store, other, name)
        assert first.asset_id != second.asset_id

    @pytest.mark.parametrize("name", ["", "n" * 257, "\U0001f600" * 255])
    def test_name_must_fit_datazone_and_the_sort_key(self, store, project, name):
        """At most 256 characters (DataZone's limit) and 1018 UTF-8 bytes (the sort key)."""
        with pytest.raises(MetadataStoreError, match="name must be 1 to 256 characters and at most 1018 UTF-8 bytes"):
            _asset(store, project, name)

    @pytest.mark.parametrize("name", ["n" * 256, "表" * 256, "\U0001f600" * 254])
    def test_longest_names_are_accepted(self, store, project, name):
        asset = _asset(store, project, name)
        assert store.find_asset_by_name(project_id=project, name=name).asset_id == asset.asset_id
        assert [i.name for i in store.search_assets(project_id=project, search_text=name[:10]).items] == [name]


# ---------------------------------------------------------------------------
# Read-after-write consistency
# ---------------------------------------------------------------------------


class TestStrongConsistency:
    def test_every_read_asks_for_a_consistent_read(self, store, project):
        """No read goes through an index or an eventually consistent path."""
        name = f"DS#{SOURCE_A}:sales.orders"
        asset = _asset(store, project, name)
        calls = _record_requests(store)

        store.find_asset_by_name(project_id=project, name=name)
        store.get_asset_forms(asset_id=asset.asset_id)
        store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", include_forms=True)
        store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"n": 2}))
        store.delete_asset(asset_id=asset.asset_id)
        store.delete_project(project_id=project)

        reads = [(op, params) for op, params in calls if op in ("GetItem", "Query", "Scan", "BatchGetItem")]
        assert {op for op, _ in reads} == {"GetItem", "Query", "BatchGetItem"}
        for op, params in reads:
            if op == "BatchGetItem":
                assert all(req["ConsistentRead"] is True for req in params["RequestItems"].values())
            else:
                assert params["ConsistentRead"] is True, op
                assert "IndexName" not in params

    def test_one_store_can_be_shared_by_threads(self, store, project):
        """metadata_writer and the bulk-review loader call one client from a thread pool.

        boto3 resources are not thread-safe, so the store must hold a plain
        client. (Reads only here: moto's transactions are not thread-safe.)
        """
        assert type(store._client).__name__ == "DynamoDB"
        assert not hasattr(store, "_table")
        assets = [_asset(store, project, f"DS#{SOURCE_A}:db.t{i:02d}", {"n": i}) for i in range(20)]

        def _read(i: int) -> tuple[Any, ...]:
            detail = store.get_asset_forms(asset_id=assets[i].asset_id)
            found = store.find_asset_by_name(project_id=project, name=f"DS#{SOURCE_A}:db.t{i:02d}")
            listed = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", include_forms=True)
            return form_content(detail["formsOutput"]), found.asset_id, len(listed.items)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_read, list(range(20)) * 3))

        assert results == [({"n": i}, assets[i].asset_id, 20) for i in list(range(20)) * 3]

    def test_a_written_asset_is_visible_to_the_next_lookup_and_listing(self, store, project):
        """What metadata_writer relies on when it builds its create-or-revise map after a scan's writes."""
        for i in range(30):
            name = f"DS#{SOURCE_A}:db.t{i:02d}"
            created = _asset(store, project, name)
            assert store.find_asset_by_name(project_id=project, name=name).asset_id == created.asset_id
            assert len(list_all(store, project, f"DS#{SOURCE_A}")) == i + 1


# ---------------------------------------------------------------------------
# Paging
# ---------------------------------------------------------------------------


class TestPaging:
    def test_results_are_exactly_the_name_prefix_in_name_order(self, store, project):
        for table_name in ("b", "a", "c"):
            _asset(store, project, f"DS#{SOURCE_A}:db.{table_name}")
        _asset(store, project, f"DS#{SOURCE_B}:db.a")

        result = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", search_in_attributes=["name"])

        assert [i.name for i in result.items] == [f"DS#{SOURCE_A}:db.{t}" for t in ("a", "b", "c")]
        assert result.next_token is None

    def test_empty_search_text_lists_the_whole_project(self, store, project):
        _asset(store, project, f"DS#{SOURCE_A}:db.a")
        _asset(store, project, f"DS#{SOURCE_B}:db.a")
        assert len(list_all(store, project, "")) == 2

    def test_a_token_is_returned_only_when_another_asset_follows(self, store, project):
        """An exactly full last page carries no token, so no caller fetches an empty page."""
        for i in range(50):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i:02d}")

        full = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=50)
        assert len(full.items) == 50
        assert full.next_token is None

        _asset(store, project, f"DS#{SOURCE_A}:db.t50")
        first = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=50)
        assert len(first.items) == 50
        assert first.next_token
        second = store.search_assets(
            project_id=project, search_text=f"DS#{SOURCE_A}", max_results=50, next_token=first.next_token
        )
        assert [i.name for i in second.items] == [f"DS#{SOURCE_A}:db.t50"]
        assert second.next_token is None

    def test_the_query_reads_one_row_past_the_page(self, store, project):
        """DynamoDB reports a continuation key whenever ``Limit`` is reached, even at the end.

        Reading one extra row is what tells an exactly full last page from a
        page with more behind it. (moto omits the key at the end, so this is
        asserted on the request.)
        """
        calls = _record_requests(store)
        store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=7)
        store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=50)
        assert [params["Limit"] for op, params in calls if op == "Query"] == [8, 51]

    def test_token_of_a_wider_listing_is_refused_for_a_narrower_one(self, store, project):
        token = self._token(store, project)
        with pytest.raises(InvalidPageTokenError):
            store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}:db", max_results=1, next_token=token)

    @pytest.mark.parametrize("max_results", [0, -1, 51, 1000])
    def test_page_size_outside_1_to_50_is_refused(self, store, project, max_results):
        """DataZone's ``maxResults`` range; every caller already stays inside it."""
        with pytest.raises(MetadataStoreError, match="max_results must be between 1 and 50") as excinfo:
            store.search_assets(project_id=project, search_text="DS#x", max_results=max_results)
        assert not is_search_validation_error(excinfo.value)

    def test_search_text_is_limited_like_datazone(self, store, project):
        store.search_assets(project_id=project, search_text="s" * 512)
        with pytest.raises(MetadataStoreError, match="at most 512 characters"):
            store.search_assets(project_id=project, search_text="s" * 513)

    def test_token_of_another_page_size_is_refused(self, store, project):
        token = self._token(store, project)
        with pytest.raises(InvalidPageTokenError):
            store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=2, next_token=token)

    def test_paging_while_deleting_skips_nothing_that_remains(self, store, project):
        """A cursor is a position in name order, so deleting already-read assets cannot hide later ones."""
        for i in range(20):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i:02d}")
        seen: list[str] = []
        token: str | None = None
        while True:
            page = store.search_assets(
                project_id=project, search_text=f"DS#{SOURCE_A}", max_results=5, next_token=token
            )
            for item in page.items:
                seen.append(item.name)
                store.delete_asset(asset_id=item.asset_id)
            token = page.next_token
            if not token:
                break
        assert len(seen) == 20
        assert list_all(store, project, f"DS#{SOURCE_A}") == []

    def _token(self, store: DynamoDBMetadataStore, project: str) -> str:
        for i in range(3):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i}")
        token = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=1).next_token
        assert token
        return token

    def test_invalid_token_error_has_the_shape_the_sources_api_expects(self, store, project):
        with pytest.raises(InvalidPageTokenError) as excinfo:
            store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", next_token="garbage")
        cause = excinfo.value.__cause__
        assert isinstance(cause, ClientError)
        assert cause.response["Error"]["Code"] == "ValidationException"
        assert cause.response["ResponseMetadata"]["HTTPStatusCode"] == 400
        assert is_search_validation_error(excinfo.value)

    def test_token_of_another_project_is_refused(self, store, project):
        token = self._token(store, project)
        other = store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000003").project_id
        with pytest.raises(InvalidPageTokenError):
            store.search_assets(project_id=other, search_text=f"DS#{SOURCE_A}", max_results=1, next_token=token)

    def test_token_of_another_listing_is_refused(self, store, project):
        token = self._token(store, project)
        with pytest.raises(InvalidPageTokenError):
            store.search_assets(project_id=project, search_text=f"DS#{SOURCE_B}", max_results=1, next_token=token)

    @pytest.mark.parametrize(
        "payload",
        [
            {"v": 1, "p": "PROJECT", "t": "TEXT", "n": 50, "k": "ASSET#other-prefix"},  # key outside the listing
            {"v": 1, "p": "PROJECT", "t": "TEXT", "n": 50, "k": "#META"},  # another item type
            {"v": 2, "p": "PROJECT", "t": "TEXT", "n": 50, "k": "ASSET#TEXT:x"},  # unknown version
            {"v": True, "p": "PROJECT", "t": "TEXT", "n": 50, "k": "ASSET#TEXT:x"},  # JSON true equals 1 in Python
            {"v": 1.0, "p": "PROJECT", "t": "TEXT", "n": 50, "k": "ASSET#TEXT:x"},  # so does 1.0
            {"v": 1, "p": "PROJECT", "t": "TEXT", "n": 50.0, "k": "ASSET#TEXT:x"},  # page size of the wrong type
            {"v": 1, "p": "PROJECT", "t": "TEXT", "n": 49, "k": "ASSET#TEXT:x"},  # another page size
            {"v": 1, "p": "PROJECT", "t": "TEXT", "n": 50, "k": 7},  # wrong type
            {"v": 1, "p": "PROJECT", "t": "TEXT", "n": 50, "k": "ASSET#TEXT:" + "x" * 3000},  # no sort key is this long
            {"v": 1, "p": "PROJECT", "t": "TEXT", "n": 50, "k": "ASSET#TEXT:x", "extra": 1},  # unexpected member
            {"v": 1, "p": "PROJECT", "t": "TEXT", "k": "ASSET#TEXT:x"},  # no page size
            {"v": 1, "p": "PROJECT", "t": "TEXT", "n": 50},  # missing member
        ],
    )
    def test_forged_tokens_are_refused(self, store, project, payload):
        search_text = f"DS#{SOURCE_A}"
        raw = json.dumps(payload).replace("PROJECT", project).replace("TEXT", search_text)
        token = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
        with patch.object(store._client, "query") as query, pytest.raises(InvalidPageTokenError) as excinfo:
            store.search_assets(project_id=project, search_text=search_text, next_token=token)
        query.assert_not_called()  # refused before DynamoDB sees it
        assert is_search_validation_error(excinfo.value)

    def test_a_well_formed_token_of_this_listing_is_the_only_shape_accepted(self, store, project):
        """The counterpart of the forged cases: the same payload with nothing wrong is accepted."""
        search_text = f"DS#{SOURCE_A}"
        _asset(store, project, f"{search_text}:db.a")
        _asset(store, project, f"{search_text}:db.b")
        raw = json.dumps({"v": 1, "p": project, "t": search_text, "n": 50, "k": f"ASSET#{search_text}:db.a"})
        token = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
        page = store.search_assets(project_id=project, search_text=search_text, next_token=token)
        assert [i.name for i in page.items] == [f"{search_text}:db.b"]

    def test_token_round_trips_with_and_without_padding(self, store, project):
        token = self._token(store, project)
        padded = token + "=" * (-len(token) % 4)
        for candidate in (token, padded):
            page = store.search_assets(
                project_id=project, search_text=f"DS#{SOURCE_A}", max_results=1, next_token=candidate
            )
            assert [i.name for i in page.items] == [f"DS#{SOURCE_A}:db.t1"]

    def test_dynamodb_refusing_the_start_key_is_also_an_invalid_token(self, store, project):
        token = self._token(store, project)
        refusal = ClientError(
            {"Error": {"Code": "ValidationException", "Message": "The provided starting key is invalid"}}, "Query"
        )
        with patch.object(store._client, "query", side_effect=refusal), pytest.raises(InvalidPageTokenError) as excinfo:
            store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=1, next_token=token)
        assert excinfo.value.__cause__ is refusal
        assert is_search_validation_error(excinfo.value)

    @pytest.mark.parametrize(
        ("error", "with_token"),
        [
            # Without a caller token a validation failure is the store's own bug: not a 400.
            ({"Error": {"Code": "ValidationException", "Message": "bad"}}, False),
            (
                {
                    "Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"},
                    "ResponseMetadata": {"HTTPStatusCode": 429},
                },
                True,
            ),
            (
                {
                    "Error": {"Code": "AccessDeniedException", "Message": "no"},
                    "ResponseMetadata": {"HTTPStatusCode": 403},
                },
                True,
            ),
        ],
    )
    def test_other_query_failures_are_not_invalid_tokens(self, store, project, error, with_token):
        token = self._token(store, project) if with_token else None
        failure = ClientError(error, "Query")
        with patch.object(store._client, "query", side_effect=failure), pytest.raises(MetadataStoreError) as excinfo:
            store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=1, next_token=token)
        assert not isinstance(excinfo.value, InvalidPageTokenError)
        assert excinfo.value.__cause__ is failure


# ---------------------------------------------------------------------------
# Items near and over DynamoDB's 400 KB limit
# ---------------------------------------------------------------------------


def _random_text(n_bytes: int) -> str:
    """Text that zlib cannot shrink below about three quarters of its length."""
    return base64.b64encode(os.urandom(n_bytes)).decode()


class TestLargeForms:
    def _body(self, table: Any, asset_id: str) -> dict[str, Any]:
        return table.get_item(Key={"PK": f"ASSET#{asset_id}", "SK": "#BODY"}, ConsistentRead=True)["Item"]

    def test_small_forms_are_stored_readable(self, store, project, table):
        asset = _asset(store, project, f"DS#{SOURCE_A}:db.t", {"description": "订单表"})
        body = self._body(table, asset.asset_id)
        assert body["formsEncoding"] == "inline"
        assert body["forms"] == [
            {"formName": FORM_NAME, "typeName": FORM_NAME, "content": json.dumps({"description": "订单表"})}
        ]
        assert "formsZ" not in body

    def test_inline_boundary(self):
        """Exactly at the inline limit stays inline; one byte more is compressed."""
        overhead = len("formName") + len(FORM_NAME) + len("typeName") + len(FORM_NAME) + len("content")
        at_limit = [
            {"formName": FORM_NAME, "typeName": FORM_NAME, "content": "x" * (ddb.INLINE_FORMS_MAX_BYTES - overhead)}
        ]
        over = [{**at_limit[0], "content": at_limit[0]["content"] + "x"}]

        assert ddb.encode_forms(at_limit, "n")["formsEncoding"] == "inline"
        encoded = ddb.encode_forms(over, "n")
        assert encoded["formsEncoding"] == "zlib"
        assert ddb.decode_forms(encoded) == over

    def test_inline_limit_counts_bytes_not_characters(self):
        """A CJK character is three bytes; the 400 KB limit is in bytes."""
        content = "表" * (ddb.INLINE_FORMS_MAX_BYTES // 3)
        encoded = ddb.encode_forms([{"formName": FORM_NAME, "typeName": FORM_NAME, "content": content}], "n")
        assert encoded["formsEncoding"] == "zlib"

    def test_largest_form_datazone_accepts_is_stored_and_read_back(self, store, project, table):
        """DataZone caps form content at 300,000 characters; that must fit here."""
        columns = [
            {"name": f"column_{i}", "dataType": "varchar(255)", "description": f"Business meaning of column {i} " * 4}
            for i in range(5000)
        ]
        content = json.dumps({"tableId": "db.wide", "columns": json.dumps(columns)})[:299_990] + '"}'
        assert 299_000 < len(content) <= 300_000
        form = [{"formName": FORM_NAME, "typeIdentifier": FORM_NAME, "content": content}]

        asset = store.create_asset(
            project_id=project, name=f"DS#{SOURCE_A}:db.wide", type_identifier=ASSET_TYPE, forms_input=form
        )

        body = self._body(table, asset.asset_id)
        assert body["formsEncoding"] == "zlib"
        assert _item_size(body) < DYNAMODB_ITEM_LIMIT_BYTES // 4
        assert store.get_asset_forms(asset_id=asset.asset_id)["formsOutput"][0]["content"] == content
        listed = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", include_forms=True)
        assert listed.items[0].forms_output[0]["content"] == content

    def test_300000_cjk_characters_are_stored(self, store, project):
        """900 KB of UTF-8, more than twice the item limit before compression."""
        content = json.dumps({"description": "这是一张很宽的订单明细表，" * 23_000}, ensure_ascii=False)[:300_000]
        assert len(content.encode()) > 2 * DYNAMODB_ITEM_LIMIT_BYTES
        form = [{"formName": FORM_NAME, "typeIdentifier": FORM_NAME, "content": content}]
        asset = store.create_asset(
            project_id=project, name=f"DS#{SOURCE_A}:db.cjk", type_identifier=ASSET_TYPE, forms_input=form
        )
        assert store.get_asset_forms(asset_id=asset.asset_id)["formsOutput"][0]["content"] == content

    def test_guard_boundary_is_exact(self, monkeypatch):
        """A payload whose compressed size equals the limit is stored; one byte over is refused."""
        stored = [{"formName": FORM_NAME, "typeName": FORM_NAME, "content": _random_text(4000)}]
        raw = json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode()
        compressed = len(zlib.compress(raw, 9))
        monkeypatch.setattr(ddb, "INLINE_FORMS_MAX_BYTES", 100)

        monkeypatch.setattr(ddb, "STORED_FORMS_MAX_BYTES", compressed)
        assert ddb.decode_forms(ddb.encode_forms(stored, "n")) == stored

        monkeypatch.setattr(ddb, "STORED_FORMS_MAX_BYTES", compressed - 1)
        with pytest.raises(AssetTooLargeError, match=str(compressed)):
            ddb.encode_forms(stored, "n")

    def test_largest_stored_item_fits_in_a_dynamodb_item(self, store, project, table):
        """Worst case under the guard: incompressible forms, longest name, longest multi-byte description."""
        n_bytes = 352_000
        while True:
            content = _random_text(n_bytes)
            stored = [{"formName": FORM_NAME, "typeName": FORM_NAME, "content": content}]
            raw = json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode()
            compressed = len(zlib.compress(raw, 9))
            if compressed <= ddb.STORED_FORMS_MAX_BYTES:
                break
            n_bytes -= 1000
        assert compressed > ddb.STORED_FORMS_MAX_BYTES - 15_000, "test payload is not close to the guard"
        name = "\U0001f600" * 254  # 1016 bytes: the longest name in bytes the limits allow
        asset = store.create_asset(
            project_id=project,
            name=name,
            type_identifier="T" * 385,
            description="述" * 5000,
            forms_input=[{"formName": FORM_NAME, "typeIdentifier": FORM_NAME, "content": content}],
        )

        body = self._body(table, asset.asset_id)
        assert body["formsEncoding"] == "zlib"
        size = _item_size(body)
        assert ddb.STORED_FORMS_MAX_BYTES - 15_000 < size < DYNAMODB_ITEM_LIMIT_BYTES
        assert store.get_asset_forms(asset_id=asset.asset_id)["formsOutput"][0]["content"] == content

    def test_uncompressed_size_is_limited_too(self, monkeypatch):
        """Repetitive JSON compresses to almost nothing; the raw limit bounds what a reader must hold."""
        at_limit = [{"formName": FORM_NAME, "typeName": FORM_NAME, "content": "x" * 5000}]
        raw = len(json.dumps(at_limit, ensure_ascii=False, separators=(",", ":")).encode())
        monkeypatch.setattr(ddb, "INLINE_FORMS_MAX_BYTES", 100)

        monkeypatch.setattr(ddb, "RAW_FORMS_MAX_BYTES", raw)
        encoded = ddb.encode_forms(at_limit, "n")
        assert encoded["formsRawBytes"] == raw
        assert encoded["formsBytes"] < 100

        monkeypatch.setattr(ddb, "RAW_FORMS_MAX_BYTES", raw - 1)
        with pytest.raises(AssetTooLargeError, match="before compression") as excinfo:
            ddb.encode_forms(at_limit, "n")
        assert (excinfo.value.stored_bytes, excinfo.value.limit_bytes) == (raw, raw - 1)
        assert excinfo.value.measure == "before compression"

    def test_highly_compressible_form_over_the_raw_limit_is_refused(self, store, project, table):
        before = _scan(table)
        with pytest.raises(AssetTooLargeError, match="2500000 bytes before compression"):
            _asset(store, project, f"DS#{SOURCE_A}:db.repetitive", {"columns": "c" * 2_600_000})
        assert _scan(table) == before

    def test_page_with_forms_is_cut_at_the_memory_budget(self, store, project, monkeypatch):
        """Listing with forms returns short pages for wide tables instead of holding 50 of them at once."""
        for i in range(9):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i}", {"columns": "c" * 100_000})
        monkeypatch.setattr(ddb, "PAGE_FORMS_MAX_BYTES", 350_000)

        pages: list[list[str]] = []
        token: str | None = None
        while True:
            page = store.search_assets(
                project_id=project, search_text=f"DS#{SOURCE_A}", max_results=50, next_token=token, include_forms=True
            )
            assert all(len(form_content(i.forms_output)["columns"]) == 100_000 for i in page.items)
            pages.append([i.name for i in page.items])
            token = page.next_token
            if not token:
                break

        assert [len(p) for p in pages] == [3, 3, 3]
        assert [n for p in pages for n in p] == [f"DS#{SOURCE_A}:db.t{i}" for i in range(9)]
        # Without forms nothing is held, so the page is whole.
        assert len(store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}").items) == 9

    def test_a_single_asset_over_the_page_budget_is_still_returned(self, store, project, monkeypatch):
        for i in range(2):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i}", {"columns": "c" * 100_000})
        monkeypatch.setattr(ddb, "PAGE_FORMS_MAX_BYTES", 10)
        page = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", include_forms=True)
        assert [i.name for i in page.items] == [f"DS#{SOURCE_A}:db.t0"]
        assert page.next_token

    def test_page_budget_counts_the_size_before_compression(self, store, project, table, monkeypatch):
        """Three assets that are small when stored and large when decoded."""
        for i in range(3):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i}", {"columns": "c" * 1_000_000})
        heads = [i for i in _scan(table) if i["entity"] == "ASSET"]
        assert all(i["formsBytes"] < 5_000 and i["formsRawBytes"] > 1_000_000 for i in heads)
        monkeypatch.setattr(ddb, "PAGE_FORMS_MAX_BYTES", 2_500_000)
        page = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", include_forms=True)
        assert len(page.items) == 2
        assert page.next_token

    def test_a_head_without_a_recorded_raw_size_counts_as_the_largest(self, store, project, table, monkeypatch):
        for i in range(3):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i}")
            table.update_item(
                Key={"PK": f"PROJECT#{project}", "SK": f"ASSET#DS#{SOURCE_A}:db.t{i}"},
                UpdateExpression="REMOVE formsRawBytes",
            )
        monkeypatch.setattr(ddb, "PAGE_FORMS_MAX_BYTES", 2 * ddb.RAW_FORMS_MAX_BYTES)
        page = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", include_forms=True)
        assert len(page.items) == 2

    def test_revision_updates_the_recorded_raw_size(self, store, project, table):
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name, {"n": 1})
        store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"columns": "c" * 500_000}))
        head = table.get_item(Key={"PK": f"PROJECT#{project}", "SK": f"ASSET#{name}"}, ConsistentRead=True)["Item"]
        assert 500_000 < head["formsRawBytes"] < 501_000
        assert head["formsBytes"] < 5_000

    def test_form_over_the_guard_is_refused_and_nothing_is_written(self, store, project, table):
        before = _scan(table)
        with pytest.raises(AssetTooLargeError, match="too large to store") as excinfo:
            store.create_asset(
                project_id=project,
                name=f"DS#{SOURCE_A}:db.huge",
                type_identifier=ASSET_TYPE,
                forms_input=[{"formName": FORM_NAME, "typeIdentifier": FORM_NAME, "content": _random_text(600_000)}],
            )
        assert isinstance(excinfo.value, MetadataStoreError)
        assert "db.huge" in str(excinfo.value)
        # The sizes travel with the error so that a caller can report them.
        assert excinfo.value.limit_bytes == ddb.STORED_FORMS_MAX_BYTES
        assert excinfo.value.stored_bytes > ddb.STORED_FORMS_MAX_BYTES
        assert excinfo.value.raw_bytes > excinfo.value.stored_bytes
        assert str(excinfo.value.stored_bytes) in str(excinfo.value)
        assert _scan(table) == before
        assert store.find_asset_by_name(project_id=project, name=f"DS#{SOURCE_A}:db.huge") is None

    def test_refused_revision_keeps_the_previous_one(self, store, project):
        """An oversized update must not truncate or blank the stored table."""
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name, {"n": 1})
        with pytest.raises(AssetTooLargeError):
            store.create_asset_revision(
                asset_id=asset.asset_id,
                name=name,
                forms_input=[{"formName": FORM_NAME, "typeIdentifier": FORM_NAME, "content": _random_text(600_000)}],
            )
        detail = store.get_asset_forms(asset_id=asset.asset_id)
        assert form_content(detail["formsOutput"]) == {"n": 1}
        assert detail["revision"] == "1"

    def test_revision_can_move_between_encodings(self, store, project, table):
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name, {"n": 1})
        big = {"columns": "c" * 300_000}

        store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms(big))
        body = self._body(table, asset.asset_id)
        assert body["formsEncoding"] == "zlib"
        assert "forms" not in body
        assert form_content(store.get_asset_forms(asset_id=asset.asset_id)["formsOutput"]) == big

        store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"n": 3}))
        body = self._body(table, asset.asset_id)
        assert body["formsEncoding"] == "inline"
        assert "formsZ" not in body

    def test_a_page_of_large_assets_is_returned_whole(self, store, project):
        """Listing reads small heads, so large forms do not shrink the page."""
        for i in range(12):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i:02d}", {"columns": _random_text(150_000)})
        without = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", max_results=50)
        assert len(without.items) == 12
        assert without.next_token is None
        with_forms = store.search_assets(
            project_id=project, search_text=f"DS#{SOURCE_A}", max_results=50, include_forms=True
        )
        assert len(with_forms.items) == 12
        assert all(len(form_content(i.forms_output)["columns"]) == 200_000 for i in with_forms.items)


# ---------------------------------------------------------------------------
# Revisions
# ---------------------------------------------------------------------------


class TestRevisions:
    def test_revision_counter_increases(self, store, project):
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name)
        assert store.get_asset_forms(asset_id=asset.asset_id)["revision"] == "1"
        store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"n": 2}))
        store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"n": 3}))
        assert store.get_asset_forms(asset_id=asset.asset_id)["revision"] == "3"

    def test_rename_is_refused(self, store, project):
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name, {"n": 1})
        with pytest.raises(MetadataStoreError, match="renaming"):
            store.create_asset_revision(asset_id=asset.asset_id, name=f"{name}2", forms_input=forms({"n": 2}))
        assert form_content(store.get_asset_forms(asset_id=asset.asset_id)["formsOutput"]) == {"n": 1}

    def test_omitted_forms_and_description_keep_the_stored_values(self, store, project):
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name, {"n": 1})
        store.create_asset_revision(asset_id=asset.asset_id, name=name)
        detail = store.get_asset_forms(asset_id=asset.asset_id)
        assert form_content(detail["formsOutput"]) == {"n": 1}
        assert detail["description"] == "a table"
        assert detail["revision"] == "2"

    def test_omitted_forms_keep_compressed_forms_too(self, store, project, table):
        name = f"DS#{SOURCE_A}:db.t"
        big = {"columns": "c" * 300_000}
        asset = _asset(store, project, name, big)
        store.create_asset_revision(asset_id=asset.asset_id, name=name, description="only the description")
        detail = store.get_asset_forms(asset_id=asset.asset_id)
        assert form_content(detail["formsOutput"]) == big
        assert detail["description"] == "only the description"
        body = table.get_item(Key={"PK": f"ASSET#{asset.asset_id}", "SK": "#BODY"}, ConsistentRead=True)["Item"]
        assert body["formsEncoding"] == "zlib"

    def test_head_tracks_the_stored_size_of_the_forms(self, store, project, table):
        """Namespace teardown sizes its delete batches from the head, without reading bodies."""
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name, {"n": 1})
        head_key = {"PK": f"PROJECT#{project}", "SK": f"ASSET#{name}"}
        body_key = {"PK": f"ASSET#{asset.asset_id}", "SK": "#BODY"}

        small = table.get_item(Key=head_key, ConsistentRead=True)["Item"]["formsBytes"]
        assert 0 < small < 200
        assert table.get_item(Key=body_key, ConsistentRead=True)["Item"]["formsBytes"] == small

        store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"c": _random_text(300_000)}))
        large = table.get_item(Key=head_key, ConsistentRead=True)["Item"]["formsBytes"]
        body = table.get_item(Key=body_key, ConsistentRead=True)["Item"]
        assert large == body["formsBytes"] == len(bytes(body["formsZ"].value))
        assert 290_000 < large <= ddb.STORED_FORMS_MAX_BYTES

    def test_revision_description_is_cut_to_2048_characters(self, store, project):
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name)
        store.create_asset_revision(asset_id=asset.asset_id, name=name, description="d" * 3000, forms_input=forms({}))
        assert store.get_asset_forms(asset_id=asset.asset_id)["description"] == "d" * 2048

    def test_a_lost_race_is_retried_on_fresh_data(self, store, project):
        """Two writers revising one asset: the loser re-reads and applies on top, nothing is lost or duplicated."""
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name, {"n": 1})
        real_transact = store._transact
        outcomes: list[Any] = []

        def _racing(actions: list[dict[str, Any]]) -> list[str] | None:
            if not outcomes:
                # Another writer gets in between this writer's read and its write.
                other = DynamoDBMetadataStore(table_name=DEFAULT_METADATA_TABLE, region_name=REGION)
                other.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"n": "other"}))
            outcomes.append(real_transact(actions))
            return outcomes[-1]

        with patch.object(store, "_transact", side_effect=_racing), patch.object(store, "_backoff"):
            store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({"n": "mine"}))

        assert outcomes == [["None", "ConditionalCheckFailed"], None]
        detail = store.get_asset_forms(asset_id=asset.asset_id)
        assert form_content(detail["formsOutput"]) == {"n": "mine"}
        assert detail["revision"] == "3"

    def test_persistent_conflict_is_reported(self, store, project):
        name = f"DS#{SOURCE_A}:db.t"
        asset = _asset(store, project, name)
        with (
            patch.object(store, "_transact", return_value=["TransactionConflict", "None"]),
            patch.object(store, "_backoff"),
            pytest.raises(MetadataStoreError, match="concurrent modification"),
        ):
            store.create_asset_revision(asset_id=asset.asset_id, name=name, forms_input=forms({}))

    def test_revision_through_a_stale_id_does_not_touch_the_new_asset(self, store, project):
        """After delete and re-create of a name, the old id is dead."""
        name = f"DS#{SOURCE_A}:db.t"
        old = _asset(store, project, name, {"n": "old"})
        store.delete_asset(asset_id=old.asset_id)
        new = _asset(store, project, name, {"n": "new"})
        with pytest.raises(MetadataStoreError, match="not found"):
            store.create_asset_revision(asset_id=old.asset_id, name=name, forms_input=forms({"n": "stale"}))
        assert form_content(store.get_asset_forms(asset_id=new.asset_id)["formsOutput"]) == {"n": "new"}


# ---------------------------------------------------------------------------
# Deletes
# ---------------------------------------------------------------------------


class TestIdempotentDeletes:
    def test_deleting_an_asset_twice_is_success(self, store, project, table):
        asset = _asset(store, project, f"DS#{SOURCE_A}:db.t")
        store.delete_asset(asset_id=asset.asset_id)
        store.delete_asset(asset_id=asset.asset_id)
        assert [i["entity"] for i in _scan(table)] == ["PROJECT"]

    @pytest.mark.parametrize("asset_id", ["never-existed", ""])
    def test_deleting_an_unknown_asset_is_success(self, store, project, asset_id):
        store.delete_asset(asset_id=asset_id)

    def test_delete_removes_head_and_body_in_one_transaction(self, store, project):
        asset = _asset(store, project, f"DS#{SOURCE_A}:db.t")
        calls = _record_requests(store)
        store.delete_asset(asset_id=asset.asset_id)
        writes = [params for op, params in calls if op != "GetItem"]
        assert len(writes) == 1
        assert [next(iter(a)) for a in writes[0]["TransactItems"]] == ["Delete", "Delete"]

    def test_delete_through_a_stale_id_spares_a_newer_asset_of_the_same_name(self, store, project, table):
        """If a body ever outlives its head, deleting it must not take the name's new owner with it."""
        name = f"DS#{SOURCE_A}:db.t"
        old = _asset(store, project, name, {"n": "old"})
        table.delete_item(Key={"PK": f"PROJECT#{project}", "SK": f"ASSET#{name}"})  # simulate the orphaned body
        new = _asset(store, project, name, {"n": "new"})

        store.delete_asset(asset_id=old.asset_id)

        assert store.find_asset_by_name(project_id=project, name=name).asset_id == new.asset_id
        assert form_content(store.get_asset_forms(asset_id=new.asset_id)["formsOutput"]) == {"n": "new"}
        with pytest.raises(MetadataStoreError):
            store.get_asset_forms(asset_id=old.asset_id)

    def test_revision_through_a_stale_id_does_not_touch_a_newer_asset_of_the_same_name(self, store, project, table):
        """Same orphaned-body situation: the name's new owner must not be marked as revised."""
        name = f"DS#{SOURCE_A}:db.t"
        old = _asset(store, project, name, {"n": "old"})
        table.delete_item(Key={"PK": f"PROJECT#{project}", "SK": f"ASSET#{name}"})  # simulate the orphaned body
        new = _asset(store, project, name, {"n": "new"})

        with patch.object(store, "_backoff"), pytest.raises(MetadataStoreError, match="concurrent modification"):
            store.create_asset_revision(asset_id=old.asset_id, name=name, forms_input=forms({"n": "stale"}))

        head = table.get_item(Key={"PK": f"PROJECT#{project}", "SK": f"ASSET#{name}"}, ConsistentRead=True)["Item"]
        assert head["assetId"] == new.asset_id
        assert head["revision"] == 1
        assert form_content(store.get_asset_forms(asset_id=new.asset_id)["formsOutput"]) == {"n": "new"}
        assert form_content(store.get_asset_forms(asset_id=old.asset_id)["formsOutput"]) == {"n": "old"}

    def test_persistent_conflict_on_delete_is_reported(self, store, project):
        asset = _asset(store, project, f"DS#{SOURCE_A}:db.t")
        with (
            patch.object(store, "_transact", return_value=["TransactionConflict", "None"]),
            patch.object(store, "_backoff"),
            pytest.raises(MetadataStoreError, match="Failed to delete asset"),
        ):
            store.delete_asset(asset_id=asset.asset_id)

    def test_deleting_an_unknown_project_is_success(self, store):
        store.delete_project(project_id="never-existed")
        store.delete_project_cascade(project_id="never-existed")

    def test_refused_project_delete_leaves_the_project_usable(self, store, project):
        _asset(store, project, f"DS#{SOURCE_A}:db.t1")
        with pytest.raises(MetadataStoreError, match="still owns assets"):
            store.delete_project(project_id=project)
        _asset(store, project, f"DS#{SOURCE_A}:db.t2")
        assert len(list_all(store, project, f"DS#{SOURCE_A}")) == 2


# ---------------------------------------------------------------------------
# Namespace teardown
# ---------------------------------------------------------------------------


class TestNamespaceTeardown:
    def _populate(self, store: DynamoDBMetadataStore, project: str, count: int) -> None:
        store.create_project_membership(project_id=project, user_identifier="arn:aws:iam::123456789012:role/a")
        store.create_project_membership(project_id=project, user_identifier="arn:aws:iam::123456789012:role/b")
        for i in range(count):
            payload = {"columns": "c" * 300_000} if i % 20 == 0 else {"n": i}
            _asset(store, project, f"DS#{SOURCE_A if i % 2 else SOURCE_B}:db.t{i:03d}", payload)

    def test_cascade_leaves_no_item_of_the_namespace(self, store, project, table):
        """Projects, members, heads and bodies (inline and compressed) are all gone; other namespaces are intact."""
        self._populate(store, project, 65)
        other = store.create_project(name="aaaaaaaa-0000-4000-8000-aaaa00000004").project_id
        self._populate(store, other, 3)
        other_items = [i for i in _scan(table) if i.get("projectId") == other]
        assert len(_scan(table)) == (1 + 2 + 65 * 2) + (1 + 2 + 3 * 2)

        store.delete_project_cascade(project_id=project)

        remaining = _scan(table)
        assert sorted(remaining, key=lambda i: (i["PK"], i["SK"])) == sorted(
            other_items, key=lambda i: (i["PK"], i["SK"])
        )
        assert all(i.get("projectId") == other for i in remaining)

    def test_delete_batches_stay_under_the_transaction_size_limit(self, store, project, table):
        """A transaction is limited to 4 MB; batches of large assets are cut by their stored size."""
        for i in range(12):
            _asset(store, project, f"DS#{SOURCE_A}:db.big{i:02d}", {"c": _random_text(300_000)})
        for i in range(30):
            _asset(store, project, f"DS#{SOURCE_A}:db.small{i:02d}")
        sizes = {i["assetId"]: int(i["formsBytes"]) for i in _scan(table) if i["entity"] == "ASSET_BODY"}
        batches: list[int] = []
        real_transact = store._transact

        def _measure(actions: list[dict[str, Any]]) -> list[str] | None:
            keys = [a["Delete"]["Key"] for a in actions]
            body_ids = [k["PK"]["S"].removeprefix("ASSET#") for k in keys if k["SK"]["S"] == "#BODY"]
            assert len(actions) == 2 * len(body_ids) <= 100
            batches.append(sum(sizes[i] for i in body_ids))
            return real_transact(actions)

        with patch.object(store, "_transact", side_effect=_measure):
            store.delete_project_cascade(project_id=project)

        assert _scan(table) == []
        assert len(batches) > 2
        assert max(batches) < 3_000_000

    def test_a_head_without_a_recorded_size_is_assumed_to_have_the_largest_body(self, store, project, table):
        for i in range(10):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i}")
            table.update_item(
                Key={"PK": f"PROJECT#{project}", "SK": f"ASSET#DS#{SOURCE_A}:db.t{i}"},
                UpdateExpression="REMOVE formsBytes",
            )
        counts: list[int] = []
        real_transact = store._transact

        def _count(actions: list[dict[str, Any]]) -> list[str] | None:
            counts.append(len(actions) // 2)
            return real_transact(actions)

        with patch.object(store, "_transact", side_effect=_count):
            store.delete_project_cascade(project_id=project)

        assert _scan(table) == []
        assert max(counts) == 3_000_000 // (ddb.STORED_FORMS_MAX_BYTES + 16_000)

    def test_rollback_delete_does_not_cancel_a_cascade_in_progress(self, store, project, table):
        """A plain delete that is refused must not clear the flag another delete set."""
        self._populate(store, project, 2)
        failure = ClientError({"Error": {"Code": "InternalServerError", "Message": "boom"}}, "TransactWriteItems")
        with patch.object(store, "_transact", side_effect=failure), pytest.raises(MetadataStoreError):
            store.delete_project_cascade(project_id=project)

        with pytest.raises(MetadataStoreError, match="still owns assets"):
            store.delete_project(project_id=project)

        meta = table.get_item(Key={"PK": f"PROJECT#{project}", "SK": "#META"}, ConsistentRead=True)["Item"]
        assert "deletingAt" in meta
        store.delete_project_cascade(project_id=project)
        assert _scan(table) == []

    def test_cascade_empties_the_table_when_it_is_the_only_namespace(self, store, project, table):
        self._populate(store, project, 30)
        store.delete_project_cascade(project_id=project)
        assert _scan(table) == []

    def test_interrupted_cascade_is_finished_by_a_retry(self, store, project, table):
        """Step Functions retries DeletePlatform; a failure half-way must not strand items."""
        self._populate(store, project, 60)
        real_transact = store._transact
        calls = {"n": 0}

        def _fail_second_batch(actions: list[dict[str, Any]]) -> list[str] | None:
            calls["n"] += 1
            if calls["n"] == 2:
                raise ClientError({"Error": {"Code": "InternalServerError", "Message": "boom"}}, "TransactWriteItems")
            return real_transact(actions)

        with patch.object(store, "_transact", side_effect=_fail_second_batch), pytest.raises(MetadataStoreError):
            store.delete_project_cascade(project_id=project)

        left = _scan(table)
        assert 0 < len([i for i in left if i["entity"] == "ASSET"]) < 60
        # While half-deleted, the project accepts nothing new.
        with pytest.raises(MetadataStoreError, match="being deleted"):
            _asset(store, project, f"DS#{SOURCE_A}:db.late")
        with pytest.raises(MetadataStoreError, match="being deleted"):
            store.create_project_membership(project_id=project, user_identifier="arn:aws:iam::123456789012:role/c")

        store.delete_project_cascade(project_id=project)
        assert _scan(table) == []

    def test_cascade_sweeps_assets_even_if_the_project_item_is_already_gone(self, store, project, table):
        """A retry after the project item was deleted still removes anything that is left."""
        self._populate(store, project, 4)
        table.delete_item(Key={"PK": f"PROJECT#{project}", "SK": "#META"})
        store.delete_project_cascade(project_id=project)
        assert _scan(table) == []

    def test_asset_created_during_the_first_sweep_is_caught_by_the_second(self, store, project, table):
        """A create that passed its project check just before the delete began must not survive it."""
        self._populate(store, project, 3)
        real_delete_members = store._delete_members

        def _late_create(project_id: str) -> None:
            # Lands after the first sweep: written straight to the table, as a
            # create whose project check preceded the deleting flag would be.
            table.put_item(
                Item={"PK": f"PROJECT#{project_id}", "SK": "ASSET#late", "entity": "ASSET", "assetId": "late"}
            )
            table.put_item(Item={"PK": "ASSET#late", "SK": "#BODY", "entity": "ASSET_BODY", "assetId": "late"})
            real_delete_members(project_id)

        with patch.object(store, "_delete_members", side_effect=_late_create):
            store.delete_project_cascade(project_id=project)

        assert _scan(table) == []

    def test_create_that_lands_after_a_whole_teardown_is_undone(self, store, project, table):
        """The create checked the project, then the namespace was deleted completely, then its write landed."""
        self._populate(store, project, 3)
        real_transact = store._transact
        state = {"raced": False}

        def _teardown_first(actions: list[dict[str, Any]]) -> list[str] | None:
            if not state["raced"]:
                state["raced"] = True
                DynamoDBMetadataStore(DEFAULT_METADATA_TABLE, REGION).delete_project_cascade(project_id=project)
            return real_transact(actions)

        with (
            patch.object(store, "_transact", side_effect=_teardown_first),
            pytest.raises(MetadataStoreError, match="was deleted while the asset was written"),
        ):
            _asset(store, project, f"DS#{SOURCE_A}:db.late")

        assert _scan(table) == []

    def test_create_that_lands_while_a_teardown_is_under_way_is_undone(self, store, project, table):
        """The flag was set between the create's project check and its write."""
        real_transact = store._transact
        state = {"raced": False}

        def _flag_first(actions: list[dict[str, Any]]) -> list[str] | None:
            if not state["raced"]:
                state["raced"] = True
                assert store._mark_deleting(project) == (True, True)
            return real_transact(actions)

        with (
            patch.object(store, "_transact", side_effect=_flag_first),
            pytest.raises(MetadataStoreError, match="was deleted while the asset was written"),
        ):
            _asset(store, project, f"DS#{SOURCE_A}:db.late")

        assert [i["entity"] for i in _scan(table)] == ["PROJECT"]

    def test_undo_spares_a_same_named_asset_it_did_not_write(self, store, project, table):
        """The undo deletes by asset id; a head that belongs to another asset is left to its owner."""
        name = f"DS#{SOURCE_A}:db.t"
        other = _asset(store, project, name, {"n": "other"})
        store._mark_deleting(project)

        with pytest.raises(MetadataStoreError, match="was deleted while"):
            store._undo_if_project_went_away(project, name, "an-id-that-wrote-nothing")

        head = table.get_item(Key={"PK": f"PROJECT#{project}", "SK": f"ASSET#{name}"}, ConsistentRead=True)["Item"]
        assert head["assetId"] == other.asset_id

    def test_persistent_conflict_during_cascade_is_reported(self, store, project):
        self._populate(store, project, 2)
        with (
            patch.object(store, "_transact", return_value=["TransactionConflict"]),
            patch.object(store, "_backoff"),
            pytest.raises(MetadataStoreError, match="Could not delete assets"),
        ):
            store.delete_project_cascade(project_id=project)

    def test_rollback_delete_removes_project_and_members(self, store, project, table):
        store.create_project_membership(project_id=project, user_identifier="arn:aws:iam::123456789012:role/a")
        store.delete_project(project_id=project)
        assert _scan(table) == []


# ---------------------------------------------------------------------------
# Membership, construction, error wrapping
# ---------------------------------------------------------------------------


class TestMembershipAndErrors:
    def test_membership_is_recorded_and_repeatable(self, store, project, table):
        for _ in range(2):
            store.create_project_membership(
                project_id=project, user_identifier="arn:aws:iam::123456789012:role/a", designation="PROJECT_OWNER"
            )
        members = [i for i in _scan(table) if i["entity"] == "MEMBER"]
        assert len(members) == 1
        assert members[0]["designation"] == "PROJECT_OWNER"

    def test_membership_of_a_missing_project_fails(self, store):
        with pytest.raises(MetadataStoreError, match="not found"):
            store.create_project_membership(project_id="missing", user_identifier="u")

    def test_table_name_is_required(self):
        with pytest.raises(MetadataStoreError, match="table name"):
            DynamoDBMetadataStore(table_name="")

    def test_project_ids_are_plain_identifiers(self, store):
        """The id is stored as ``dataZoneProjectId`` and used in keys; it carries no separator."""
        project_id = store.create_project(name="n").project_id
        assert project_id.isalnum()
        assert len(project_id) == 32

    @pytest.mark.parametrize(
        ("method", "kwargs", "patched", "message"),
        [
            ("create_project", {"name": "n"}, "put_item", "Failed to create project"),
            ("get_asset_forms", {"asset_id": "a"}, "get_item", "Failed to get asset forms"),
            ("find_asset_by_name", {"project_id": "p", "name": "n"}, "get_item", "Failed to find asset by name"),
            ("delete_asset", {"asset_id": "a"}, "get_item", "Failed to delete asset"),
            ("delete_project", {"project_id": "p"}, "update_item", "Failed to delete project"),
            ("delete_project_cascade", {"project_id": "p"}, "update_item", "Failed to delete project"),
            (
                "create_asset_revision",
                {"asset_id": "a", "name": "n"},
                "get_item",
                "Failed to create asset revision",
            ),
            (
                "create_project_membership",
                {"project_id": "p", "user_identifier": "u"},
                "get_item",
                "Failed to create project membership",
            ),
        ],
    )
    def test_service_failures_become_metadata_store_errors(self, store, method, kwargs, patched, message):
        failure = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Op")
        with patch.object(store._client, patched, side_effect=failure), pytest.raises(MetadataStoreError) as excinfo:
            getattr(store, method)(**kwargs)
        assert message in str(excinfo.value)
        assert excinfo.value.__cause__ is failure

    def test_unexpected_transaction_failure_is_reported(self, store, project):
        failure = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "TransactWriteItems")
        with (
            patch.object(store._client, "transact_write_items", side_effect=failure),
            pytest.raises(MetadataStoreError, match="Failed to create asset") as excinfo,
        ):
            _asset(store, project, f"DS#{SOURCE_A}:db.t")
        assert excinfo.value.__cause__ is failure

    def test_persistent_conflict_on_create_is_reported(self, store, project):
        with (
            patch.object(store, "_transact", return_value=["TransactionConflict", "None"]),
            patch.object(store, "_backoff"),
            pytest.raises(MetadataStoreError, match="transaction cancelled"),
        ):
            _asset(store, project, f"DS#{SOURCE_A}:db.t")

    def test_listing_skips_an_asset_deleted_between_the_two_reads(self, store, project):
        _asset(store, project, f"DS#{SOURCE_A}:db.keep")
        gone = _asset(store, project, f"DS#{SOURCE_A}:db.gone")
        real_bodies = store._bodies

        def _delete_then_read(asset_ids: list[str]) -> dict[str, dict[str, Any]]:
            store.delete_asset(asset_id=gone.asset_id)
            return real_bodies(asset_ids)

        with patch.object(store, "_bodies", side_effect=_delete_then_read):
            result = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", include_forms=True)

        assert [i.name for i in result.items] == [f"DS#{SOURCE_A}:db.keep"]

    def test_unprocessed_batch_keys_are_read_again(self, store, project):
        """A batch read is capped at 16 MB; what does not fit comes back as unprocessed and is fetched next."""
        for i in range(4):
            _asset(store, project, f"DS#{SOURCE_A}:db.t{i}", {"n": i})
        real_batch_get = store._client.batch_get_item

        def _half(**kwargs: Any) -> dict[str, Any]:
            request = kwargs["RequestItems"][DEFAULT_METADATA_TABLE]
            keys = request["Keys"]
            if len(keys) == 1:
                return real_batch_get(**kwargs)
            response = real_batch_get(RequestItems={DEFAULT_METADATA_TABLE: {**request, "Keys": keys[:1]}})
            response["UnprocessedKeys"] = {DEFAULT_METADATA_TABLE: {**request, "Keys": keys[1:]}}
            return response

        with patch.object(store._client, "batch_get_item", side_effect=_half):
            result = store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", include_forms=True)

        assert [form_content(i.forms_output) for i in result.items] == [{"n": i} for i in range(4)]

    def test_batch_read_that_makes_no_progress_is_reported(self, store, project):
        _asset(store, project, f"DS#{SOURCE_A}:db.t")

        def _nothing(**kwargs: Any) -> dict[str, Any]:
            return {"Responses": {}, "UnprocessedKeys": kwargs["RequestItems"]}

        with (
            patch.object(store._client, "batch_get_item", side_effect=_nothing),
            patch.object(store, "_backoff"),
            pytest.raises(MetadataStoreError, match="could not be read"),
        ):
            store.search_assets(project_id=project, search_text=f"DS#{SOURCE_A}", include_forms=True)
