# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The ontology vector index takes its dimension from the embedder's key.

The embedder is built from ``BEDROCK_EMBED_DIMENSIONS``; an index mapping that
read only ``OSS_DIMENSIONS`` could disagree with it. The module reads its
configuration at import, so each case imports it in a fresh interpreter.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit

_PROGRAM = (
    "from coa_ontology.stores import opensearch_vector as m\n"
    "print(m.OSS_DIMENSIONS, m.OpenSearchVectorStore().dimensions)\n"
)


def _dimensions(**env: str) -> str:
    environment = {k: v for k, v in os.environ.items() if k not in ("BEDROCK_EMBED_DIMENSIONS", "OSS_DIMENSIONS")}
    environment.update(env)
    result = subprocess.run(
        [sys.executable, "-c", _PROGRAM], capture_output=True, text=True, timeout=120, check=False, env=environment
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()[-1]


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "1024 1024"),
        ({"OSS_DIMENSIONS": "256"}, "256 256"),
        ({"BEDROCK_EMBED_DIMENSIONS": "512"}, "512 512"),
        ({"BEDROCK_EMBED_DIMENSIONS": "512", "OSS_DIMENSIONS": "256"}, "512 512"),
    ],
    ids=["default", "upstream-variable-alone", "embedder-key-alone", "embedder-key-wins"],
)
def test_index_dimension_follows_the_embedder_key(env, expected):
    assert _dimensions(**env) == expected
