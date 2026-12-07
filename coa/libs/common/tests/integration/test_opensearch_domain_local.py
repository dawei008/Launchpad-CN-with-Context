# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Every vector-store request COA issues, run against a real OpenSearch node.

Opt-in. Start the open-source image at the version the managed domain will run
and point the test at it::

    docker run -d --name coa-vector-os39 --network host \\
        -e discovery.type=single-node -e DISABLE_SECURITY_PLUGIN=true \\
        -e http.port=29231 -e transport.port=29331 -e network.host=127.0.0.1 \\
        opensearchproject/opensearch:3.9.0
    COA_LOCAL_OPENSEARCH_URL=http://127.0.0.1:29231 \\
        uv run pytest libs/common/tests/integration/test_opensearch_domain_local.py -m integ -v

What this proves: the request bodies, index settings, engine behaviour, sort and
refresh semantics of the ``opensearch`` backend on that OpenSearch version.

What it does not prove: SigV4 signing, IAM, the security group, or anything
Amazon OpenSearch Service changes on top of the open-source engine (managed
cluster settings, the 5-shard default). The node has no security plugin and the
client here is unsigned; those items are on the checklist in
``docs/cn/interfaces/vector-store.md``.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator

import pytest
from coa_common.opensearch import AossVectorClient, build_index_mapping
from coa_common.opensearch.client import _RetryingClient
from coa_common.vector_store import graphrag_index_body
from opensearchpy import OpenSearch
from opensearchpy.exceptions import RequestError

pytestmark = pytest.mark.integ

LOCAL_URL = os.environ.get("COA_LOCAL_OPENSEARCH_URL", "")
if not LOCAL_URL:
    pytest.skip("COA_LOCAL_OPENSEARCH_URL is not set", allow_module_level=True)

DIMS = 1024


def _unit(i: int) -> list[float]:
    """A 1024-dimension unit vector along axis ``i`` (Titan v2 vectors are unit length)."""
    vector = [0.0] * DIMS
    vector[i % DIMS] = 1.0
    return vector


@pytest.fixture(scope="module")
def raw() -> Iterator[OpenSearch]:
    client = OpenSearch(hosts=[LOCAL_URL], timeout=30)
    yield client
    client.close()


@pytest.fixture(scope="module")
def version(raw: OpenSearch) -> str:
    return raw.info()["version"]["number"]


@pytest.fixture
def index_name(raw: OpenSearch) -> Iterator[str]:
    name = f"it-{uuid.uuid4().hex[:12]}"
    yield name
    raw.indices.delete(index=name, ignore_unavailable=True)


@pytest.fixture
def client(raw: OpenSearch) -> AossVectorClient:
    """The shared client with the domain backend, its transport pointed at the local node."""
    vector_client = AossVectorClient(endpoint=LOCAL_URL, region="cn-northwest-1", dimensions=DIMS)
    vector_client._client = _RetryingClient(raw)
    return vector_client


def _wait_for_count(client: AossVectorClient, index: str, expected: int, timeout_s: float = 10.0) -> float:
    """Seconds until ``count`` reaches ``expected`` with no explicit refresh."""
    started = time.perf_counter()
    while time.perf_counter() - started < timeout_s:
        if client.count(index) == expected:
            return time.perf_counter() - started
        time.sleep(0.1)
    raise AssertionError(f"count never reached {expected}; last {client.count(index)}")


def _docs(n: int, ontology_id: str = "o1") -> list[dict]:
    return [
        {
            "entity_uri": f"urn:e{i:03d}",
            "ontology_id": ontology_id,
            "entity_type": "class" if i % 2 == 0 else "property",
            "text": f"customer order number {i}",
            "embedding": _unit(i),
            **({"data_source_id": "ds1"} if i % 5 == 0 else {}),
        }
        for i in range(n)
    ]


class TestTargetVersion:
    def test_node_is_opensearch_3(self, version):
        assert version.startswith("3."), version


class TestIndexCreation:
    def test_ensure_index_creates_explicit_faiss_with_domain_settings(self, client, raw, index_name):
        """Explicit method accepted, engine echoed, one shard, green on one node."""
        assert client.ensure_index(index_name) == index_name
        assert client._explicit_method_supported is True

        mapping = raw.indices.get_mapping(index=index_name)[index_name]["mappings"]["properties"]
        assert mapping["embedding"]["method"]["engine"] == "faiss"
        assert mapping["embedding"]["method"]["space_type"] == "l2"
        assert mapping["embedding"]["dimension"] == DIMS
        assert mapping["ontology_id"] == {"type": "keyword"}

        settings = raw.indices.get_settings(index=index_name)[index_name]["settings"]["index"]
        assert settings["number_of_shards"] == "1"
        assert settings["auto_expand_replicas"] == "0-1"
        assert settings["number_of_replicas"] == "0"

        health = raw.cluster.health(index=index_name, wait_for_status="green")
        assert health["status"] == "green"

    def test_method_less_fallback_is_faiss_and_filterable(self, client, raw, index_name):
        """A method-less ``knn_vector`` resolves to an engine that serves a filtered k-NN."""
        raw.indices.create(index=index_name, body=build_index_mapping(DIMS, method=False))
        embedding = raw.indices.get_mapping(index=index_name)[index_name]["mappings"]["properties"]["embedding"]
        assert "method" not in embedding  # the node does not echo its default engine

        # ensure_index on a pre-existing method-less index tolerates the unreported engine.
        assert client.ensure_index(index_name) == index_name
        client.bulk_index(index_name, _docs(6))
        _wait_for_count(client, index_name, 6)
        hits = client.knn_search(index_name, _unit(2), top_k=3, filters=[{"term": {"entity_type": "class"}}])
        assert hits[0]["entity_uri"] == "urn:e002"
        assert {h["entity_type"] for h in hits} == {"class"}

    def test_nmslib_cannot_be_used_for_a_new_index(self, raw, index_name):
        """graphrag-toolkit's Classic default (``OPENSEARCH_ENGINE=nmslib``) is unusable from 3.0."""
        body = {
            "settings": {"index": {"knn": True}},
            "mappings": {
                "properties": {
                    "embedding": {
                        "type": "knn_vector",
                        "dimension": 4,
                        "method": {"name": "hnsw", "engine": "nmslib", "space_type": "l2"},
                    }
                }
            },
        }
        with pytest.raises(RequestError, match="nmslib"):
            raw.indices.create(index=index_name, body=body)


class TestWritesAndReads:
    def test_single_and_bulk_writes_become_searchable_without_refresh(self, client, index_name):
        """Auto-assigned ``_id``, no refresh call, visible within the refresh interval."""
        client.ensure_index(index_name)
        client.index_document(index_name, _docs(1)[0])
        client.bulk_index(index_name, _docs(26)[1:])
        lag = _wait_for_count(client, index_name, 26)
        assert lag < 5.0, f"refresh lag {lag:.1f}s"

    def test_filtered_knn_returns_the_true_top_k_inside_the_filter(self, client, index_name):
        """The filter lives inside the knn clause; scores are 1/(1+d^2) for l2."""
        client.ensure_index(index_name)
        client.bulk_index(index_name, _docs(30))
        _wait_for_count(client, index_name, 30)

        hits = client.knn_search(
            index_name,
            _unit(10),
            top_k=5,
            filters=[{"term": {"ontology_id": "o1"}}, {"exists": {"field": "data_source_id"}}],
        )
        assert len(hits) == 5
        assert hits[0]["entity_uri"] == "urn:e010"
        assert hits[0]["_score"] == pytest.approx(1.0)
        assert all("data_source_id" in h for h in hits)
        # Every other unit vector is at squared distance 2: score 1/(1+2).
        assert hits[1]["_score"] == pytest.approx(1 / 3, rel=1e-3)

    def test_filter_search_count_and_keyword_paging(self, client, index_name):
        """bool.filter, size:0 count, search_after on a keyword sort."""
        client.ensure_index(index_name)
        client.bulk_index(index_name, _docs(25))
        _wait_for_count(client, index_name, 25)

        classes = client.filter_search(index_name, [{"term": {"entity_type": "class"}}], size=100)
        assert len(classes) == 13
        assert client.count(index_name, filters=[{"exists": {"field": "data_source_id"}}]) == 5

        uris = client.iter_source_field(index_name, [{"term": {"ontology_id": "o1"}}], "entity_uri", page=10)
        assert uris == [f"urn:e{i:03d}" for i in range(25)]

    def test_phrase_search_body_of_the_serve_client(self, client, index_name):
        """bool.should of named match_phrase clauses (coa_serve phrase_search)."""
        client.ensure_index(index_name)
        client.bulk_index(index_name, _docs(12))
        _wait_for_count(client, index_name, 12)
        body = {
            "size": 5,
            "query": {
                "bool": {
                    "should": [
                        {"match_phrase": {"text": {"query": "order number 7", "_name": "p0"}}},
                        {"match_phrase": {"text": {"query": "no such phrase", "_name": "p1"}}},
                    ],
                    "minimum_should_match": 1,
                }
            },
        }
        response = client.search_raw(index_name, body)
        (hit,) = response["hits"]["hits"]
        assert hit["_source"]["entity_uri"] == "urn:e007"
        assert hit["matched_queries"] == ["p0"]

    def test_search_on_a_missing_index_reads_as_empty(self, client):
        assert client.count("it-never-created") == 0
        assert client.knn_search("it-never-created", _unit(0)) == []


class TestDeletes:
    def test_delete_by_term_converges_to_zero(self, client, index_name):
        """Search ids, delete each, recount until zero; no _delete_by_query."""
        client.ensure_index(index_name)
        client.bulk_index(index_name, _docs(20, "o1") + _docs(7, "o2"))
        _wait_for_count(client, index_name, 27)

        started = time.perf_counter()
        assert client.delete_by_term(index_name, "ontology_id", "o1") == 20
        elapsed = time.perf_counter() - started
        assert client.count(index_name, filters=[{"term": {"ontology_id": "o1"}}]) == 0
        assert client.count(index_name) == 7
        assert elapsed < 30, f"delete loop took {elapsed:.1f}s"

    def test_delete_by_terms_with_extra_filter(self, client, index_name):
        client.ensure_index(index_name)
        client.bulk_index(index_name, _docs(6, "o1") + _docs(6, "o2"))
        _wait_for_count(client, index_name, 12)
        deleted = client.delete_by_term(
            index_name,
            "entity_uri",
            ["urn:e000", "urn:e001"],
            and_filters=[{"term": {"ontology_id": "o2"}}],
        )
        assert deleted == 2
        assert client.count(index_name) == 10

    def test_delete_index(self, client, raw, index_name):
        """Deleting an index removes it; deleting it again answers False."""
        client.ensure_index(index_name)
        assert client.delete_index(index_name) is True
        assert raw.indices.exists(index=index_name) is False
        assert client.delete_index(index_name) is False


class TestHealth:
    def test_health_check_ensures_the_index(self, client, raw, index_name):
        """The health check answers ok and creates the index it names."""
        assert client.health_check(index_name) == {"status": "ok", "index": index_name}
        assert raw.indices.exists(index=index_name)

    def test_root_returns_cluster_info(self, raw, version):
        """``GET /`` answers on a domain (it is a 404 on a serverless collection)."""
        assert raw.info()["version"]["number"] == version

    def test_cluster_health_reports_a_status(self, raw):
        """The system-health probe's request (``vector_store_status``)."""
        assert raw.cluster.health()["status"] in ("green", "yellow", "red")


class TestGraphragRequestShapes:
    """The bodies the graphrag path sends, without the toolkit."""

    def _create(self, raw: OpenSearch, index: str) -> None:
        raw.indices.create(index=index, body=graphrag_index_body(DIMS))

    def _ingest_in_aoss_mode(self, raw: OpenSearch, index: str, n: int) -> None:
        """The bulk actions of AOSS mode: an ``id`` source field, no ``_id``, no refresh."""
        from opensearchpy.helpers import bulk

        actions = [
            {
                "_op_type": "index",
                "_index": index,
                "embedding": _unit(i),
                "value": f"chunk {i}",
                "metadata": {"aws::graph::index": {"key": f"key{i:03d}"}, "source": {"sourceId": "s1"}},
                "id": f"node-{i:03d}",
            }
            for i in range(n)
        ]
        ok, errors = bulk(raw, actions, raise_on_error=False, raise_on_exception=False)
        assert (ok, errors) == (n, [])

    def _wait(self, raw: OpenSearch, index: str, n: int) -> None:
        deadline = time.time() + 10
        while time.time() < deadline:
            if raw.count(index=index)["count"] == n:
                return
            time.sleep(0.1)
        raise AssertionError("documents did not become searchable")

    def test_index_body_is_accepted_and_green(self, raw, index_name):
        """The index body on a domain: explicit faiss, one shard, no unplaceable replica."""
        self._create(raw, index_name)
        embedding = raw.indices.get_mapping(index=index_name)[index_name]["mappings"]["properties"]["embedding"]
        assert embedding["method"]["engine"] == "faiss"
        assert raw.cluster.health(index=index_name, wait_for_status="green")["status"] == "green"

    def test_availability_probe_sorts_on_id(self, raw, index_name):
        """Toolkit ``index_is_available`` — a terms query sorted on ``_id``."""
        self._create(raw, index_name)
        body = {
            "size": 1,
            "query": {"terms": {"metadata.aws::graph::index.key": ["xxxxxxx"]}},
            "sort": [{"_id": "asc"}],
            "_source": False,
        }
        assert raw.search(index=index_name, body=body)["hits"]["hits"] == []

    def test_paginated_search_on_id_with_fields_and_source_includes(self, raw, index_name):
        """``sort _id`` + ``search_after``; ``fields:["id"]`` and ``_source.includes`` projections."""
        self._create(raw, index_name)
        self._ingest_in_aoss_mode(raw, index_name, 25)
        self._wait(raw, index_name, 25)

        seen: list[str] = []
        search_after = None
        while True:
            body = {
                "size": 10,
                "query": {"terms": {"metadata.aws::graph::index.key.keyword": [f"key{i:03d}" for i in range(25)]}},
                "sort": [{"_id": "asc"}],
                "_source": False,
                "fields": ["id"],
            }
            if search_after:
                body["search_after"] = search_after
            hits = raw.search(index=index_name, body=body)["hits"]["hits"]
            if not hits:
                break
            seen.extend(h["fields"]["id"][0] for h in hits)
            search_after = hits[-1]["sort"]
        assert sorted(seen) == [f"node-{i:03d}" for i in range(25)]

        with_vector = raw.search(
            index=index_name,
            body={
                "size": 1,
                "query": {"match_all": {}},
                "sort": [{"_id": "asc"}],
                "_source": {"includes": ["id", "value", "embedding", "metadata"]},
            },
        )["hits"]["hits"][0]["_source"]
        assert len(with_vector["embedding"]) == DIMS

    def test_knn_without_and_with_filter_in_aoss_mode(self, raw, index_name):
        """Approximate knn; with a filter, script_score with the knn_score script."""
        self._create(raw, index_name)
        self._ingest_in_aoss_mode(raw, index_name, 12)
        self._wait(raw, index_name, 12)

        approximate = {"size": 3, "query": {"knn": {"embedding": {"vector": _unit(4), "k": 3}}}}
        assert raw.search(index=index_name, body=approximate)["hits"]["hits"][0]["_source"]["id"] == "node-004"

        scripted = {
            "size": 3,
            "query": {
                "script_score": {
                    "query": {"bool": {"filter": [{"term": {"metadata.source.sourceId.keyword": "s1"}}]}},
                    "script": {
                        "source": "knn_score",
                        "lang": "knn",
                        "params": {"field": "embedding", "query_value": _unit(4), "space_type": "l2"},
                    },
                }
            },
        }
        assert raw.search(index=index_name, body=scripted)["hits"]["hits"][0]["_source"]["id"] == "node-004"

    def test_bulk_delete_by_auto_assigned_id_and_cat_indices(self, raw, index_name):
        """Raw ``_bulk`` delete lines addressed by ``_id``; ``_cat/indices``."""
        self._create(raw, index_name)
        self._ingest_in_aoss_mode(raw, index_name, 4)
        self._wait(raw, index_name, 4)
        ids = [h["_id"] for h in raw.search(index=index_name, body={"size": 10, "_source": False})["hits"]["hits"]]
        body = "".join(f'{{ "delete" : {{"_id" : "{doc_id}", "_index" : "{index_name}" }} }}\n' for doc_id in ids)
        response = raw.bulk(body=body)
        assert response["errors"] is False
        self._wait(raw, index_name, 0)
        assert index_name in {row["index"] for row in raw.cat.indices(format="json")}


class TestGraphragToolkitEndToEnd:
    """graphrag-lexical-graph itself, in its AOSS mode, against the node.

    Shows, as far as a local node can, that with only the signature changed
    the toolkit's writes, k-NN, id-sorted paging and bulk deletes work on
    OpenSearch 3.x. The two client factories are replaced by
    unsigned clients for the local node; the index body is the one kg-build
    uses on a domain.
    """

    @pytest.fixture
    def chunk_index(self, raw, monkeypatch):
        ovi = pytest.importorskip("graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes")
        from graphrag_toolkit.lexical_graph.tenant_id import to_tenant_id
        from llama_index.core.embeddings import MockEmbedding
        from opensearchpy import AsyncOpenSearch

        tenant = f"it{uuid.uuid4().hex[:8]}"
        monkeypatch.setattr(ovi, "create_os_client", lambda _endpoint, **_kw: OpenSearch(hosts=[LOCAL_URL], timeout=30))
        monkeypatch.setattr(
            ovi, "create_os_async_client", lambda _endpoint, **_kw: AsyncOpenSearch(hosts=[LOCAL_URL], timeout=30)
        )

        def _index_exists(endpoint, index_name, dimensions, writeable):
            """graph_build._nextgen_index_exists with the domain body."""
            client = ovi.create_os_client(endpoint)
            try:
                if not client.indices.exists(index=index_name) and writeable:
                    client.indices.create(index=index_name, body=graphrag_index_body(dimensions))
                return client.indices.exists(index=index_name)
            finally:
                client.close()

        monkeypatch.setattr(ovi, "index_exists", _index_exists)
        index = ovi.OpenSearchIndex.for_index(
            "chunk", "https://domain.invalid:443", embed_model=MockEmbedding(embed_dim=DIMS), dimensions=DIMS
        )
        index.tenant_id = to_tenant_id(tenant)
        yield index
        raw.indices.delete(index=f"chunk_{tenant}", ignore_unavailable=True)

    def test_write_search_fetch_delete(self, chunk_index, raw):
        from graphrag_toolkit.lexical_graph.storage.constants import INDEX_KEY
        from llama_index.core.schema import QueryBundle, TextNode

        name = chunk_index.underlying_index_name()
        nodes = []
        for i in range(5):
            node = TextNode(text=f"chunk text {i}", id_=f"aws::chunk{i:02d}")
            node.metadata = {
                INDEX_KEY: {"index": "chunk", "key": chunk_index._clean_id(node.node_id)},
                "source": {"sourceId": "s1"},
                "chunk": {"chunkId": node.node_id},
            }
            nodes.append(node)

        chunk_index.add_embeddings(nodes)
        assert chunk_index.client.is_aoss is True
        self._wait(raw, name, 5)

        hit = raw.search(index=name, body={"size": 1})["hits"]["hits"][0]
        assert sorted(hit["_source"]) == ["embedding", "id", "metadata", "value"]
        assert hit["_source"]["id"].startswith("aws::chunk")
        assert hit["_id"] != hit["_source"]["id"]  # AOSS mode: the id is a field, _id is assigned by the node

        assert len(chunk_index.top_k(QueryBundle(query_str="chunk text 1"), top_k=3)) == 3
        assert len(chunk_index.get_embeddings([n.node_id for n in nodes[:2]])) == 2
        assert chunk_index.delete_embeddings([n.node_id for n in nodes[:2]]) == []
        self._wait(raw, name, 3)

        assert raw.cat.indices(index=name, format="json")[0]["health"] == "green"

    @staticmethod
    def _wait(raw: OpenSearch, index: str, n: int) -> None:
        deadline = time.time() + 10
        while time.time() < deadline:
            if raw.count(index=index)["count"] == n:
                return
            time.sleep(0.1)
        raise AssertionError(f"count of {index} never reached {n}")


class TestCapacityCeiling:
    """What a full domain does: once the k-NN circuit breaker has tripped, vector writes are refused."""

    def test_tripped_breaker_refuses_vector_writes_with_a_clear_error(self, client, raw, index_name):
        from coa_common.opensearch import PartialIndexError, VectorCapacityError

        client.ensure_index(index_name)
        client.bulk_index(index_name, _docs(3))
        _wait_for_count(client, index_name, 3)
        raw.cluster.put_settings(body={"persistent": {"knn.circuit_breaker.triggered": True}})
        try:
            with pytest.raises(VectorCapacityError, match="out of k-NN memory") as single:
                client.index_document(index_name, _docs(1)[0])
            assert isinstance(single.value, PartialIndexError)
            with pytest.raises(VectorCapacityError) as bulk:
                client.bulk_index(index_name, _docs(4))
            assert (bulk.value.failed, bulk.value.submitted) == (4, 4)
            # Nothing was partially written, and non-vector reads keep working.
            assert client.count(index_name) == 3
        finally:
            raw.cluster.put_settings(body={"persistent": {"knn.circuit_breaker.triggered": None}})
            deadline = time.time() + 20
            while time.time() < deadline:
                if not raw.transport.perform_request("GET", "/_plugins/_knn/stats")["circuit_breaker_triggered"]:
                    break
                time.sleep(0.5)
            else:
                raise AssertionError("the k-NN circuit breaker did not reset; later tests would fail")


class TestIdSortDependsOnAClusterSetting:
    """The toolkit pages with ``sort: _id``; that needs ``indices.id_field_data.enabled`` (default true)."""

    def test_setting_is_on_by_default_and_the_keyword_copy_is_a_working_fallback(self, raw, index_name):
        defaults = raw.cluster.get_settings(include_defaults=True, flat_settings=True)
        merged = {**defaults["defaults"], **defaults["persistent"], **defaults["transient"]}
        assert merged["indices.id_field_data.enabled"] == "true"

        raw.indices.create(index=index_name, body=graphrag_index_body(DIMS))
        for i in range(3):
            raw.index(index=index_name, body={"id": f"node-{i}", "embedding": _unit(i)})
        raw.indices.refresh(index=index_name)
        # If a managed domain had the setting off, paging can sort on the keyword
        # copy of the ``id`` field that AOSS mode writes.
        body = {"size": 10, "query": {"match_all": {}}, "sort": [{"id.keyword": "asc"}], "_source": False}
        hits = raw.search(index=index_name, body=body)["hits"]["hits"]
        assert [h["sort"][0] for h in hits] == ["node-0", "node-1", "node-2"]
