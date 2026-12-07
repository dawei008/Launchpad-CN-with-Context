# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A transform that reports, from inside a graphrag ``run_pipeline`` worker, how that
process would talk to the vector store. Imported by spawn-started workers, so it
lives in its own module and imports the toolkit only when called."""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock

from llama_index.core.schema import TextNode, TransformComponent

DOMAIN_ENDPOINT = "https://vpc-coa-dev-vectors-abcdefghijklmnopqrstuvwxyz.cn-northwest-1.es.amazonaws.com.cn:443"


class VectorStoreProbe(TransformComponent):
    """Returns one node whose text is a JSON report about the current process."""

    def __call__(self, nodes, **kwargs):
        import graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes as ovi

        client = ovi.create_os_client(DOMAIN_ENDPOINT, pool_maxsize=1)
        try:
            signing_service = client.transport.get_connection().http_auth.service
        finally:
            client.close()
        async_service = ovi.AWSV4SignerAsyncAuth(MagicMock(), "cn-northwest-1", "aoss").signer.service

        # What would this process send to create a missing index? Swap the
        # client factory for a recorder inside this process only.
        recorder = MagicMock()
        recorder.indices.exists.return_value = False
        real_factory = ovi.create_os_client
        ovi.create_os_client = lambda *_a, **_k: recorder
        try:
            created = ovi.index_exists(DOMAIN_ENDPOINT, "chunk_probe", 1024, True)
        finally:
            ovi.create_os_client = real_factory
        call = recorder.indices.create.call_args
        body = (call.kwargs.get("body") if call else None) or {}

        report = {
            "pid": os.getpid(),
            "signing_service": signing_service,
            "async_signing_service": async_service,
            "index_exists_module": ovi.index_exists.__module__,
            "index_exists_result": bool(created),
            "index_body": body,
        }
        return [TextNode(text=json.dumps(report, sort_keys=True))]
