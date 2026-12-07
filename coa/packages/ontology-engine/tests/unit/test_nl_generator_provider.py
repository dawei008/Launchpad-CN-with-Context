# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""SHACL constraint inference on the OpenAI-compatible provider."""

from __future__ import annotations

import json

import pytest
from coa_llm_testing import FakeChat, FakeOpenAIServer, use_fake_provider
from coa_ontology.validation.shapes import nl_generator

pytestmark = pytest.mark.unit

_ANSWER = json.dumps(
    [
        {
            "class_name": "Order",
            "class_uri": "http://example.org/Order",
            "constraints": [
                {
                    "property_path": "http://example.org/total",
                    "property_name": "total",
                    "constraint_type": "positive",
                    "description": "total is a non-negative amount",
                    "min_inclusive": 0,
                    "message": "total must not be negative",
                }
            ],
        }
    ]
)


def test_infer_constraints_uses_the_openai_compatible_client(monkeypatch):
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server)
        server.enqueue(FakeChat(content=_ANSWER))
        config = nl_generator.infer_constraints_from_ontology(
            "@prefix ex: <http://example.org/> . ex:Order a ex:Class .", model_id="global.openai.gpt-6-sol"
        )
    assert server.chat_requests()[0].body["model"] == "global.openai.gpt-6-sol"
    assert [c.class_name for c in config.classes] == ["Order"]
    assert config.classes[0].constraints[0].property_name == "total"
