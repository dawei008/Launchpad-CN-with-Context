# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for the LlamaIndex adapter of the shared embedder.

The embedder itself (request shape, batching, dimension checks) is tested in
``test_llm_embeddings.py``.
"""

from __future__ import annotations

import multiprocessing
import pickle
import subprocess
import sys

import pytest
from coa_common import embeddings
from coa_common.embeddings import make_llama_index_embedding

pytestmark = pytest.mark.unit

_MODEL = "embed-model-on-the-gateway"


class TestLlamaIndexAdapter:
    """What graphrag needs of the adapter it is handed as ``embed_model``."""

    def test_adapter_is_picklable(self):
        # graphrag's build pipeline pickles embed_model across a
        # ProcessPoolExecutor; a closure/local class silently breaks ingestion.
        adapter = make_llama_index_embedding(model_id=_MODEL, dimensions=1024)
        restored = pickle.loads(pickle.dumps(adapter))
        assert restored.model_name == _MODEL
        assert restored.embed_dimensions == 1024

    def test_factory_returns_base_embedding_instance(self):
        # to_embedding_model returns BaseEmbedding instances unchanged, so the
        # factory must return an isinstance of it.
        from llama_index.core.base.embeddings.base import BaseEmbedding

        adapter = make_llama_index_embedding(model_id=_MODEL, dimensions=1024)
        assert isinstance(adapter, BaseEmbedding)
        assert adapter.model_name == _MODEL


class TestLlamaIndexAdapterAcrossProcesses:
    """graphrag's KG build unpickles the adapter in workers started with the
    ``spawn`` method. Those workers import ``coa_common.embeddings`` fresh and
    never call the factory, so the class must resolve by name on its own."""

    def test_module_getattr_fresh_interpreter_resolves_adapter_class(self):
        code = (
            "import coa_common.embeddings as m\n"
            "cls = m.BedrockEmbedderLlamaIndex\n"
            "assert cls.__module__ == 'coa_common.embeddings', cls.__module__\n"
            "print(cls.__qualname__)\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "BedrockEmbedderLlamaIndex"

    @pytest.mark.parametrize("start_method", ["spawn", "forkserver"])
    def test_adapter_unpickles_in_fresh_worker_process(self, start_method):
        if start_method not in multiprocessing.get_all_start_methods():
            pytest.skip(f"{start_method} start method not available on this platform")
        adapter = make_llama_index_embedding(model_id=_MODEL, dimensions=1024)
        payload = pickle.dumps(adapter)

        # The child runs pickle.loads on the payload (the same step a graphrag
        # worker runs) and sends the restored instance back.
        ctx = multiprocessing.get_context(start_method)
        with ctx.Pool(1) as pool:
            restored = pool.apply(pickle.loads, (payload,))

        assert type(restored).__qualname__ == "BedrockEmbedderLlamaIndex"
        assert restored.embed_model_id == _MODEL
        assert restored.embed_dimensions == 1024

    def test_module_getattr_returns_cached_class(self):
        adapter = make_llama_index_embedding(model_id=_MODEL, dimensions=1024)
        assert type(adapter) is embeddings.BedrockEmbedderLlamaIndex

    def test_module_getattr_unknown_name_raises_attribute_error(self):
        missing = "NoSuchThing"
        with pytest.raises(AttributeError, match="has no attribute 'NoSuchThing'"):
            getattr(embeddings, missing)
        assert not hasattr(embeddings, missing)
