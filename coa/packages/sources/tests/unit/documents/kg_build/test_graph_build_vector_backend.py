# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""kg-build and the vector store.

The store is an OpenSearch Service domain: the toolkit's clients are told to
sign for ``es`` and a missing GraphRAG index is created with COA's body (that
body is checked in ``test_vector_patches``).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture()
def mod():
    from coa_sources.documents.kg_build import graph_build

    return graph_build


class TestSigning:
    def test_setup_graphrag_applies_the_patches_before_it_imports_the_toolkit(self, mod):
        """Read from the source: running _setup_graphrag needs the whole toolkit, which
        other test modules in this directory replace with stubs."""
        import inspect

        source = inspect.getsource(mod._setup_graphrag)
        call = source.index("_patch_graphrag_vector_signing()")
        assert call < source.index("from graphrag_toolkit.lexical_graph import GraphRAGConfig")

    def test_wrapper_delegates_to_the_process_wide_patches(self, mod):
        with patch("coa_sources.documents.kg_build.vector_patches.apply_vector_store_patches") as shared:
            mod._patch_graphrag_vector_signing()
            mod._patch_graphrag_vector_signing(allow_create=False)
        assert [c.kwargs for c in shared.call_args_list] == [{"allow_create": True}, {"allow_create": False}]


class TestGraphCleanup:
    def test_main_applies_the_signer_patch_before_it_imports_the_toolkit(self):
        """The deletion task opens the same toolkit clients as the build task."""
        import inspect

        from coa_sources.documents.kg_build import graph_cleanup

        assert "    _patch_graphrag_vector_signing,\n" in inspect.getsource(graph_cleanup)  # imported from graph_build
        source = inspect.getsource(graph_cleanup.main)
        call = source.index("_patch_graphrag_vector_signing(allow_create=False)")
        assert call < source.index("from graphrag_toolkit.lexical_graph import")
