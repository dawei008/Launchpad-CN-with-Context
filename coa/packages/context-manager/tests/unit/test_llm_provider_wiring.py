# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Serve start-up wiring: the gateway LLM client."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from coa_common.llm import llama_index_llm
from coa_llm_testing import FakeOpenAIServer, use_fake_provider
from coa_serve.clients.openai_compat import OpenAICompatLLMClient

pytestmark = pytest.mark.unit

_MODEL = "global.openai.gpt-6-sol"
_EMBED = "amazon.titan-embed-text-v2:0"


@pytest.fixture
def openai_provider(monkeypatch):
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server, BEDROCK_MODEL_ID=_MODEL, BEDROCK_EMBED_MODEL_ID=_EMBED)
        yield server
    llama_index_llm.set_call_wrapper(None)


def _config():
    return SimpleNamespace(bedrock_model_id=_MODEL, bedrock_region="cn-northwest-1")


# ── LLM client selection ─────────────────────────────────────────────


def test_main_builds_the_openai_compatible_client(openai_provider):
    from coa_serve.main import _build_llm_client

    client = _build_llm_client(_config())
    assert isinstance(client, OpenAICompatLLMClient)
    assert client.model_id == _MODEL
    client.prime()  # _ensure_initialized calls it on whatever it built


# ── model-name validation ────────────────────────────────────────────


@pytest.mark.parametrize("name", ["global.openai.gpt-6-sol", "gpt-oss-120b", "amazon.titan-embed-text-v2:0"])
def test_gateway_model_names_pass_the_per_request_override_validation(name):
    from coa_serve.model_validation import validate_model_id

    validate_model_id(name)  # raises ValueError if rejected
