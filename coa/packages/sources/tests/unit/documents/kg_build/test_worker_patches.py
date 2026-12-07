# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The toolkit's spawn-started workers are routed through COA's initializer.

``worker_patches`` rebinds ``pipeline_utils._init_worker`` so each worker runs
the toolkit's own initializer and then the vector-store patches (those are
covered in ``test_vector_patches``). Skipped where the toolkit is absent.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

pytest.importorskip(
    "graphrag_toolkit.lexical_graph.indexing.utils.pipeline_utils",
    reason="only the kg-build image installs graphrag",
)


@pytest.fixture
def restore_toolkit_bindings():
    """Save/restore the patched module globals so tests stay order-independent."""
    from coa_sources.documents.kg_build import worker_patches
    from graphrag_toolkit.lexical_graph.indexing.utils import pipeline_utils

    saved_init = pipeline_utils._init_worker
    saved_flag = worker_patches._graphrag_worker_init_patched
    saved_toolkit_init = worker_patches._toolkit_init_worker
    # Another test in this process may already have routed the initializer (and
    # left it so): start from the toolkit's own one.
    if saved_init is worker_patches._worker_init and saved_toolkit_init is not None:
        pipeline_utils._init_worker = saved_toolkit_init
    try:
        yield worker_patches
    finally:
        pipeline_utils._init_worker = saved_init
        worker_patches._graphrag_worker_init_patched = saved_flag
        worker_patches._toolkit_init_worker = saved_toolkit_init


class TestWorkerInit:
    def test_worker_init_patch_routes_pipeline_initializer(self, restore_toolkit_bindings):
        """run_pipeline's spawn initializer is rebound to our _worker_init so the
        patches travel into each worker."""
        from graphrag_toolkit.lexical_graph.indexing.utils import pipeline_utils

        worker_patches = restore_toolkit_bindings
        worker_patches._graphrag_worker_init_patched = False
        worker_patches._patch_graphrag_worker_init()
        assert pipeline_utils._init_worker is worker_patches._worker_init
        # The original toolkit initializer is captured so the worker init can
        # delegate to it rather than re-implementing it.
        assert worker_patches._toolkit_init_worker is not None
        assert worker_patches._toolkit_init_worker is not worker_patches._worker_init

    def test_worker_init_delegates_to_toolkit_init(self, restore_toolkit_bindings, monkeypatch):
        """_worker_init runs the captured toolkit initializer — it does not
        reimplement the config step."""
        worker_patches = restore_toolkit_bindings
        calls = []
        from coa_sources.documents.kg_build import vector_patches

        monkeypatch.setattr(vector_patches, "apply_vector_store_patches", lambda: None)
        worker_patches._graphrag_worker_init_patched = False
        worker_patches._patch_graphrag_worker_init()
        # Stand in for the toolkit initializer to prove delegation.
        worker_patches._toolkit_init_worker = lambda snapshot: calls.append(snapshot)

        worker_patches._worker_init({"sentinel": 1})

        assert calls == [{"sentinel": 1}], "did not delegate to the captured toolkit initializer"
