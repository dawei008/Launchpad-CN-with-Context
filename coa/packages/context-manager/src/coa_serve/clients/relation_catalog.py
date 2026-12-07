# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The relations a data domain registered and a steward approved, read from the metadata store.

The one reader behind ``tier2/registered_relations.py``. A scan writes one asset
per relation it found (``DS#<sourceId>:<schema>.<table>``), and a steward's review
sets its status. Serve reads, for the names one statement holds:

* the names of every asset of each SQL source of the data domain (the listing
  costs one query per 50 assets and is kept for a minute);
* the body of each asset whose table name the statement names, for its review
  status and its kind (kept for a minute as well).

Read-only. Fails closed: a source list that is not complete, a listing that does
not end, a body that cannot be read, a deployment without the metadata table all
answer :meth:`RegisteredRelations.unknown`, which refuses every reference of a
restricted caller. Nothing is read for a caller without a restriction.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from typing import Any

import boto3
import structlog
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from coa_common import resolve_namespace_id, resolve_region, sync_boto_config
from coa_common.constants import VIEW_FORMATS
from coa_common.domain_models import ReviewStatus
from coa_common.metadata_store.base import MetadataStoreClient
from coa_common.metadata_store.factory import build_metadata_store_client
from coa_common.table_forms import FORM_TYPE_NAME, deserialize_form

from ..tier2.registered_relations import RegisteredRelation, RegisteredRelations, _ascii_lower
from ..tier2.table_qualifier import catalog_for_source

logger = structlog.get_logger(__name__)

# How long a listing and an approval are believed. A relation approved or withdrawn
# in a review reaches a restricted caller's statements within this time.
_TTL_S = 60.0
# One statement's whole lookup. Past it the answer is "unknown".
_READ_TIMEOUT_S = 8.0
# 50 assets a page: a source of more than 50,000 relations is not listed in full.
_MAX_PAGES = 1000
_PAGE_SIZE = 50
_CACHE_MAX = 8192

# The root Glue catalog: every Glue database of it is reached by ``database.table``.
_ROOT_CATALOG = "awsdatacatalog"


def _source_id(item: dict[str, Any]) -> str:
    return str(item.get("sourceId") or str(item.get("SK", "")).removeprefix("SRC#")).removeprefix("DS#")


def _space(item: dict[str, Any], source_id: str, catalog: str) -> str:
    """Where a ``schema.table`` name resolves for a statement that runs on this source.

    Athena reads ``database.table`` in the root catalog as that Glue database,
    whichever source the statement was routed by. A directly connected database,
    and a source in a catalog of its own, resolve it inside themselves.
    """
    direct = str(item.get("queryEngine", "")).upper() == "JDBC"
    return f"catalog:{catalog}" if catalog == _ROOT_CATALOG and not direct else f"source:{source_id}"


# Stands for a database nobody can tell: no relation is registered under it.
_UNRESOLVED = "\x00unresolved"


def _search_path(item: dict[str, Any]) -> list[Any]:
    """Every schema in which the engine may look up a name written without one, for a statement run on this source.

    As the executors resolve it. Athena: the Glue database of a Glue source (its
    configured one when the record names none, and otherwise the executor's own
    default, which nothing here knows); for a source in a catalog of its own the
    schemas a scan discovered. The direct executor: the discovered schemas as its
    ``search_path``, which it sends unquoted, so PostgreSQL and Redshift read
    them in lower case; without any, the configured schema or ``public``. MySQL
    looks in the connection's database, SQL Server in the login's default schema,
    which is ``dbo`` unless the login says otherwise.
    """
    raw = item.get("configuration") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    config = raw if isinstance(raw, dict) else {}
    discovered = item.get("discoveredSchemas")
    discovered = list(discovered) if isinstance(discovered, (list, tuple, set)) else []
    names: list[Any] = [*discovered]
    direct = str(item.get("queryEngine", "")).upper() == "JDBC"
    own_catalog = bool(item.get("athenaDataCatalogName")) or catalog_for_source(item).lower() != _ROOT_CATALOG
    glue_database = item.get("athenaDatabase") or item.get("glueDatabaseName")
    if glue_database:
        names.append(glue_database)
    elif not direct and not own_catalog:
        names.append(config.get("databaseName") or _UNRESOLVED)
    if not direct:
        return names
    engine = str(config.get("engine", "")).upper()
    if engine in {"POSTGRESQL", "REDSHIFT", ""}:
        names.extend(_ascii_lower(str(name)) for name in discovered)
    if not discovered:
        fallback = config.get("schemaFilter") or config.get("schemaName")
        if isinstance(fallback, str):
            names.extend(part.strip() for part in fallback.split(","))
        elif engine in {"POSTGRESQL", "REDSHIFT", ""}:
            names.append("public")
    if engine == "MYSQL":
        names.append(config.get("databaseName"))
    if engine == "SQLSERVER":
        names.append("dbo")
    return names


class _NamespacesTable:
    """``get_item`` on the namespaces table through a client, which worker threads may share (a resource may not be)."""

    def __init__(self, table_name: str) -> None:
        self._table_name = table_name
        self._client = boto3.client("dynamodb", region_name=resolve_region(), config=sync_boto_config())

    def get_item(self, Key: dict[str, Any]) -> dict[str, Any]:  # noqa: N803 - boto3's keyword
        serializer, deserializer = TypeSerializer(), TypeDeserializer()
        response = self._client.get_item(
            TableName=self._table_name, Key={name: serializer.serialize(value) for name, value in Key.items()}
        )
        item = response.get("Item")
        return {"Item": {name: deserializer.deserialize(value) for name, value in item.items()}} if item else {}


class RelationCatalog:
    """Reads the registered, approved relations of a data domain for the SQL firewall."""

    def __init__(
        self,
        sources: Any,
        *,
        store_factory: Callable[[], MetadataStoreClient] | None = None,
        namespaces_table: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Bind the catalog to the sources registry and the metadata store.

        Args:
            sources: ``SourcesRegistry`` of the deployment (the SQL sources of a
                data domain).
            store_factory: Builds the metadata store client; by default the
                deployment's (``METADATA_STORE_TABLE_NAME``). Built on first use.
            namespaces_table: boto3 ``Table`` of the namespaces table, which names
                a data domain's metadata project; by default the one of ``NAMESPACES_TABLE``.
            clock: Monotonic clock, for the tests.
        """
        self._sources = sources
        self._store_factory = store_factory or (lambda: build_metadata_store_client(region_name=resolve_region()))
        self._store: MetadataStoreClient | None = None
        self._namespaces_table = namespaces_table
        self._clock = clock
        self._projects: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._listings: OrderedDict[tuple[str, str], tuple[list[tuple[str, str]], float]] = OrderedDict()
        self._assets: OrderedDict[str, tuple[tuple[str, str, bool] | None, float]] = OrderedDict()
        # The reads run in worker threads, several statements at a time.
        self._lock = threading.Lock()

    async def relations(self, namespace: str, names: Iterable[str]) -> RegisteredRelations:
        """The approved relations of ``namespace`` whose table name is one of ``names`` (lower-cased)."""
        wanted = frozenset(str(name).lower() for name in names if name)
        try:
            return await asyncio.wait_for(self._read(namespace, wanted), timeout=_READ_TIMEOUT_S)
        except Exception as exc:
            # The names of a statement's tables are schema; none is logged here.
            logger.warning("relation_catalog_unreadable", namespace=namespace, error=type(exc).__name__)
            return RegisteredRelations.unknown()

    async def _read(self, namespace: str, wanted: frozenset[str]) -> RegisteredRelations:
        items = await self._sources.database_sources(namespace)
        if items is None:
            logger.warning("relation_catalog_sources_uncertain", namespace=namespace)
            return RegisteredRelations.unknown()
        project_id = await asyncio.to_thread(self._project_id, namespace)
        if not project_id:
            # A data domain without a metadata project registered nothing.
            return RegisteredRelations()
        relations: set[RegisteredRelation] = set()
        schemas: dict[str, frozenset[str]] = {}
        spaces: dict[str, str] = {}
        for item in items:
            source_id = _source_id(item)
            if not source_id:
                return RegisteredRelations.unknown()
            if item.get("queryable") is False:
                # The executors run a statement for such a source in their default
                # database, where nothing is registered: none of its relations is
                # readable, and it is no source a statement can be said to run on.
                continue
            catalog = catalog_for_source(item).lower()
            space = _space(item, source_id, catalog)
            spaces[source_id] = space
            listing = await asyncio.to_thread(self._listing, project_id, source_id)
            held: set[str] = set()
            in_glue = not space.startswith("source:")
            for qualified, asset_id in listing:
                # ``schema.table``; a name with a second dot may be cut either way.
                for schema in (qualified.split(".", 1)[0], qualified.rsplit(".", 1)[0]):
                    held.add(schema.lower() if in_glue else schema)
                table = qualified.rsplit(".", 1)[-1].lower()
                if table not in wanted and qualified.split(".", 1)[-1].lower() not in wanted:
                    continue
                approved = await asyncio.to_thread(self._approved, asset_id, source_id, qualified)
                if approved is not None:
                    database, name, is_view = approved
                    direct = str(item.get("queryEngine", "")).upper() == "JDBC"
                    relations.add(RegisteredRelation(source_id, catalog, database, name, space, is_view, direct))
            searched = {str(name) for name in _search_path(item) if str(name or "").strip()}
            schemas[source_id] = frozenset(held | ({name.lower() for name in searched} if in_glue else searched))
        return RegisteredRelations(frozenset(relations), schemas, spaces)

    def _client(self) -> MetadataStoreClient:
        if self._store is None:
            self._store = self._store_factory()
        return self._store

    def _project_id(self, namespace: str) -> str:
        cached = self._recall(self._projects, namespace)
        if cached is not None:
            return cached[0]
        table = self._namespaces_table
        if table is None:
            table_name = os.environ.get("NAMESPACES_TABLE", "")
            if not table_name:
                raise RuntimeError("NAMESPACES_TABLE is not set")
            table = _NamespacesTable(table_name)
            self._namespaces_table = table
        namespace_id = resolve_namespace_id(namespace, table)
        item = table.get_item(Key={"PK": f"NS#{namespace_id}", "SK": "METADATA"}).get("Item") or {}
        project_id = str(item.get("dataZoneProjectId") or "")
        self._remember(self._projects, namespace, project_id)
        return project_id

    def _listing(self, project_id: str, source_id: str) -> list[tuple[str, str]]:
        """``(schema.table as scanned, asset id)`` of every asset of one source."""
        key = (project_id, source_id)
        cached = self._recall(self._listings, key)
        if cached is not None:
            return cached[0]
        prefix = f"DS#{source_id}:"
        client = self._client()
        listing: list[tuple[str, str]] = []
        token: str | None = None
        for _ in range(_MAX_PAGES):
            page = client.search_assets(
                project_id=project_id, search_text=prefix, max_results=_PAGE_SIZE, next_token=token
            )
            for asset in page.items:
                if asset.name.startswith(prefix) and len(asset.name) > len(prefix):
                    listing.append((asset.name[len(prefix) :], asset.asset_id))
            token = page.next_token
            if not token:
                break
        else:
            raise RuntimeError("the source's assets were not listed in full")
        self._remember(self._listings, key, listing)
        return listing

    def _approved(self, asset_id: str, source_id: str, qualified: str) -> tuple[str, str, bool] | None:
        """``(schema, table, is a view)`` of an approved asset, as its stored form names them; None otherwise."""
        cached = self._recall(self._assets, asset_id)
        if cached is not None:
            return cached[0]
        detail = self._client().get_asset_forms(asset_id=asset_id)
        answer: tuple[str, str, bool] | None = None
        for form in detail.get("formsOutput") or []:
            if form.get("formName") != FORM_TYPE_NAME:
                continue
            try:
                table = deserialize_form(json.loads(form["content"]), data_source_id=source_id)
            except Exception:
                # A form that cannot be read approves nothing.
                break
            # The form and the asset's name must name one relation, in one spelling.
            if (
                table.business_metadata.review_status == ReviewStatus.APPROVED
                and f"{table.database}.{table.name}" == qualified
            ):
                is_view = str(table.technical_metadata.format or "").strip().upper() in VIEW_FORMATS
                answer = (table.database, table.name, is_view)
            break
        self._remember(self._assets, asset_id, answer)
        return answer

    def _remember(self, cache: OrderedDict[Any, tuple[Any, float]], key: Any, value: Any) -> None:
        with self._lock:
            cache[key] = (value, self._clock())
            cache.move_to_end(key)
            while len(cache) > _CACHE_MAX:
                cache.popitem(last=False)

    def _recall(self, cache: OrderedDict[Any, tuple[Any, float]], key: Any) -> tuple[Any, float] | None:
        """What is remembered under ``key`` and still believed, or None."""
        with self._lock:
            cached = cache.get(key)
        return cached if cached is not None and self._clock() - cached[1] < _TTL_S else None
