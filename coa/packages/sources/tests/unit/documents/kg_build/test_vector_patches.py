# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""kg-build vector-store patches reach every process that writes vectors.

The toolkit's build stage runs in spawn-started workers. These tests run the
toolkit's real ``run_pipeline`` with two workers and ask each worker how it would
sign and what index body it would send; and they check that a refused index
creation stops the task instead of silently dropping vectors.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit

_HERE = Path(__file__).parent

DOMAIN_BODY = {
    "settings": {"index": {"knn": True, "number_of_shards": 1, "auto_expand_replicas": "0-1"}},
    "mappings": {
        "properties": {
            "embedding": {
                "type": "knn_vector",
                "dimension": 1024,
                "method": {"name": "hnsw", "engine": "faiss", "space_type": "l2"},
            }
        }
    },
}

# The program a kg-build task effectively runs: the patch calls of _setup_graphrag,
# then the toolkit's own run_pipeline. Run in a fresh interpreter because the
# patches are process-global and the pool uses the spawn start method.
_PIPELINE_PROGRAM = textwrap.dedent(
    """
    import sys
    sys.path.insert(0, {probe_dir!r})
    if __name__ == "__main__":
        num_workers = int(sys.argv[1])
        from coa_sources.documents.kg_build import worker_patches, graph_build
        graph_build._patch_graphrag_vector_signing()
        from graphrag_toolkit.lexical_graph import GraphRAGConfig
        worker_patches._patch_graphrag_worker_init()
        GraphRAGConfig.aws_region = "cn-northwest-1"
        from graphrag_toolkit.lexical_graph.indexing.utils.pipeline_utils import run_pipeline
        from llama_index.core.ingestion import IngestionPipeline
        from llama_index.core.schema import TextNode
        from vector_worker_probe import VectorStoreProbe

        pipeline = IngestionPipeline(transformations=[VectorStoreProbe()], disable_cache=True)
        print("PARENT " + VectorStoreProbe()([])[0].text)
        for node in run_pipeline(pipeline, [[TextNode(text="a")], [TextNode(text="b")]], num_workers=num_workers):
            print("WORKER " + node.text)
    """
)


def _run_pipeline(num_workers: int, stale_backend: str | None = None) -> tuple[dict, list[dict]]:
    env = {k: v for k, v in os.environ.items() if k != "VECTOR_STORE_BACKEND"}
    env.update(
        AWS_ACCESS_KEY_ID="TESTACCESSKEYID",
        AWS_SECRET_ACCESS_KEY="TESTSECRETACCESSKEY",
        AWS_SESSION_TOKEN="TESTSESSIONTOKEN",
        AWS_REGION="cn-northwest-1",
        AWS_EC2_METADATA_DISABLED="true",
        NEPTUNE_ENDPOINT="neptune.example.internal",
        OPENSEARCH_ENDPOINT="https://vpc-x.cn-northwest-1.es.amazonaws.com.cn",
    )
    if stale_backend is not None:
        # A variable nothing reads.
        env["VECTOR_STORE_BACKEND"] = stale_backend
    result = subprocess.run(
        [sys.executable, "-c", _PIPELINE_PROGRAM.format(probe_dir=str(_HERE)), str(num_workers)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    parent, workers = None, []
    for line in result.stdout.splitlines():
        if line.startswith("PARENT "):
            parent = json.loads(line[7:])
        elif line.startswith("WORKER "):
            workers.append(json.loads(line[7:]))
    assert parent is not None and len(workers) == 2, result.stdout
    return parent, workers


class TestSpawnedBuildWorkers:
    def test_workers_sign_for_es_and_send_the_domain_index_body(self):
        parent, workers = _run_pipeline(num_workers=2)

        assert {w["pid"] for w in workers}.isdisjoint({parent["pid"]}), "the transform must have run in workers"
        for process in (parent, *workers):
            assert process["signing_service"] == "es", process
            assert process["async_signing_service"] == "es", process
            assert process["index_exists_module"] == "coa_sources.documents.kg_build.vector_patches", process
            assert process["index_exists_result"] is True
            assert process["index_body"] == DOMAIN_BODY, process

    def test_a_left_over_backend_variable_changes_nothing(self):
        """``VECTOR_STORE_BACKEND=aoss`` is not read: the toolkit is patched whatever it says."""
        parent, workers = _run_pipeline(num_workers=2, stale_backend="aoss")

        for process in (parent, *workers):
            assert process["signing_service"] == "es", process
            assert process["index_exists_module"] == "coa_sources.documents.kg_build.vector_patches", process

    def test_single_worker_runs_in_process_and_is_patched(self):
        parent, workers = _run_pipeline(num_workers=1)
        assert {w["pid"] for w in workers} == {parent["pid"]}
        assert {w["signing_service"] for w in workers} == {"es"}


class TestWorkerInitializer:
    def test_the_initializer_always_applies_the_vector_store_patches(self, monkeypatch):
        from coa_sources.documents.kg_build import vector_patches, worker_patches

        applied: list[bool] = []
        monkeypatch.setattr(worker_patches, "_toolkit_init_worker", lambda _snapshot: None)
        monkeypatch.setattr(vector_patches, "apply_vector_store_patches", lambda: applied.append(True))

        worker_patches._worker_init({})

        assert applied == [True]


class TestDomainIndexExists:
    """The replacement for the toolkit's ``index_exists`` on a domain."""

    class _Rejected(Exception):
        def __init__(self, error: str):
            super().__init__(error)
            self.error = error

    def _index_exists(self, client, *, allow_create: bool = True):
        from coa_sources.documents.kg_build.vector_patches import _make_domain_index_exists

        ovi = MagicMock()
        ovi.create_os_client.return_value = client
        return _make_domain_index_exists(ovi, self._Rejected, allow_create)

    def test_existing_index_is_reported_without_a_create(self):
        client = MagicMock()
        client.indices.exists.return_value = True
        assert self._index_exists(client)("e", "chunk_t", 1024, True) is True
        client.indices.create.assert_not_called()
        client.close.assert_called_once()

    def test_missing_index_is_created_with_the_domain_body(self):
        client = MagicMock()
        client.indices.exists.return_value = False
        assert self._index_exists(client)("e", "chunk_t", 1024, True) is True
        client.indices.create.assert_called_once_with(index="chunk_t", body=DOMAIN_BODY)

    def test_rejected_creation_raises_instead_of_reporting_the_index_absent(self):
        """Returning False would make the toolkit drop every vector without an error."""
        client = MagicMock()
        client.indices.exists.return_value = False
        client.indices.create.side_effect = self._Rejected("mapper_parsing_exception")
        with pytest.raises(RuntimeError, match="refused to create the vector index 'chunk_t'"):
            self._index_exists(client)("e", "chunk_t", 1024, True)
        client.close.assert_called_once()

    def test_losing_a_creation_race_is_not_an_error(self):
        client = MagicMock()
        client.indices.exists.return_value = False
        client.indices.create.side_effect = self._Rejected("resource_already_exists_exception")
        assert self._index_exists(client)("e", "chunk_t", 1024, True) is True

    @pytest.mark.parametrize(("writeable", "allow_create"), [(False, True), (True, False)])
    def test_read_and_deletion_paths_never_create(self, writeable, allow_create):
        client = MagicMock()
        client.indices.exists.return_value = False
        assert self._index_exists(client, allow_create=allow_create)("e", "chunk_t", 1024, writeable) is False
        client.indices.create.assert_not_called()

    def test_access_denied_is_not_swallowed(self):
        client = MagicMock()
        client.indices.exists.side_effect = PermissionError("403")
        with pytest.raises(PermissionError):
            self._index_exists(client)("e", "chunk_t", 1024, True)


class TestApplyVectorStorePatches:
    def test_toolkit_dummy_client_cannot_be_reached_on_a_refused_create(self):
        """End to end with the real toolkit class: ``OpenSearchIndex.client`` raises, no dummy client.

        In a fresh interpreter: the patch is process-global, and other test modules
        in this directory register stub toolkit modules.
        """
        program = textwrap.dedent(
            """
            from unittest.mock import MagicMock
            import graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes as ovi
            from opensearchpy.exceptions import RequestError
            from coa_sources.documents.kg_build import vector_patches

            def new_index():
                return ovi.OpenSearchIndex.for_index("chunk", "https://d.invalid:443", embed_model="m", dimensions=1024)

            client = MagicMock()
            client.indices.exists.return_value = False
            client.indices.create.side_effect = RequestError(400, "mapper_parsing_exception", {})
            real_factory = ovi.create_os_client
            ovi.create_os_client = lambda *a, **k: client
            # The toolkit alone: logs the refusal and hands back a client that drops vectors.
            print("UNPATCHED", type(new_index().client).__name__)

            ovi.create_os_client = real_factory
            assert vector_patches.apply_vector_store_patches() is True
            ovi.create_os_client = lambda *a, **k: client
            patched = new_index()
            try:
                print("PATCHED", type(patched.client).__name__)
            except RuntimeError as exc:
                print("PATCHED raised:", exc)
            """
        )
        env = {**os.environ, "AWS_REGION": "cn-northwest-1"}
        env.update(AWS_ACCESS_KEY_ID="TESTACCESSKEYID", AWS_SECRET_ACCESS_KEY="TESTSECRETACCESSKEY")
        result = subprocess.run(
            [sys.executable, "-c", program], capture_output=True, text=True, timeout=300, check=False, env=env
        )
        assert result.returncode == 0, result.stderr[-3000:]
        lines = [line for line in result.stdout.splitlines() if line.startswith(("UNPATCHED", "PATCHED"))]
        assert lines[0] == "UNPATCHED DummyOpensearchVectorClient"
        assert lines[1].startswith("PATCHED raised: OpenSearch refused to create the vector index")
