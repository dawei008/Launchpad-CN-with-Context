# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The Tier-3 lexical retriever and the vector-store backend.

graphrag-toolkit opens its own OpenSearch clients for the retriever. On an
OpenSearch Service domain they must sign for ``es``; the retriever applies the
shared signer patch before it builds the vector store.
"""

from __future__ import annotations

import inspect

import pytest
from coa_serve.lexical.baseline_retriever import BaselineLexicalRetriever

pytestmark = pytest.mark.unit


def test_engine_builder_applies_the_signer_patch_before_the_vector_store_is_built():
    source = inspect.getsource(BaselineLexicalRetriever._get_engine)
    call = source.index("patch_graphrag_vector_signing()")
    assert source.index("from coa_common.opensearch.graphrag_signing import patch_graphrag_vector_signing") < call
    assert call < source.index("VectorStoreFactory.for_vector_store(")


def test_retriever_keeps_the_aoss_uri_scheme_for_a_domain_endpoint():
    """The toolkit selects its OpenSearch factory by the ``aoss://`` scheme and only strips it."""
    from coa_serve.clients import factory

    assert 'vector_store_uri = f"aoss://{config.opensearch_endpoint}"' in inspect.getsource(factory)
