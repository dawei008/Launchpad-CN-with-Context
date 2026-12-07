# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The four hand-rolled ontology LLM callers, on the model gateway.

Sites: ``LLMClient.generate`` (descriptions), ``GroundingService._llm_rerank``,
``BridgeLLM.generate`` and ``RigorOntologyStrategy._call_llm``. Each test drives
the real call path against the local fake server; no AWS model client may be built.
"""

from __future__ import annotations

import boto3
import pytest
from coa_common.bedrock_metrics import CostTracker
from coa_llm_testing import FakeChat, FakeOpenAIServer, use_fake_provider
from coa_ontology.inducer.bridge.service import BridgeLLM, BridgeLLMError
from coa_ontology.inducer.services.grounding import GroundingCandidate, GroundingRerankError, GroundingService
from coa_ontology.inducer.services.llm import LLMClient
from coa_ontology.inducer.strategies.rigor_ontology import RigorOntologyStrategy

pytestmark = pytest.mark.unit

_QUERY_MODEL = "global.openai.gpt-6-sol"
_RERANK_MODEL = "gpt-oss-120b"


@pytest.fixture
def server(monkeypatch):
    with FakeOpenAIServer() as fake:
        use_fake_provider(monkeypatch, fake)

        def _no_boto_client(service, *args, **kwargs):
            raise AssertionError(f"boto3.client({service!r}) must not be called for a model call")

        monkeypatch.setattr(boto3, "client", _no_boto_client)
        yield fake


def _candidates() -> list[GroundingCandidate]:
    return [
        GroundingCandidate(
            entity_uri="https://schema.org/Order",
            ontology_id="https://schema.org/",
            label="Order",
            definition="An order is a confirmation of a transaction.",
            lexical_sim=0.9,
        )
    ]


def _grounding(tracker: CostTracker | None = None) -> GroundingService:
    return GroundingService(
        ontology_catalog=None,
        embedding_generator=None,
        llm_region="cn-northwest-1",
        llm_model_id=_RERANK_MODEL,
        cost_tracker=tracker,
    )


# ── LLMClient ────────────────────────────────────────────────────────


def test_llm_client_generate(server):
    tracker = CostTracker()
    server.enqueue(FakeChat(content="A sales order placed by a customer.", usage=(50, 12, 4)))
    client = LLMClient(model_id=_QUERY_MODEL, region="cn-northwest-1", cost_tracker=tracker)
    assert client.generate("Describe class Order", system="You write definitions.", max_tokens=512) == (
        "A sales order placed by a customer."
    )
    body = server.chat_requests()[0].body
    assert body["model"] == _QUERY_MODEL
    assert body["messages"] == [
        {"role": "system", "content": "You write definitions."},
        {"role": "user", "content": "Describe class Order"},
    ]
    assert "temperature" not in body
    assert tracker.input_tokens_by_stage == {"generate": 50}
    assert tracker.output_tokens_by_stage == {"generate": 12}


def test_llm_client_readiness_probe_budget_survives_a_reasoning_model(server):
    # main.py probes with max_tokens=4; the headroom keeps a reasoning model from
    # spending the whole budget before it answers.
    server.enqueue(FakeChat(content="pong", reasoning="thinking", usage=(3, 30, 28)))
    assert LLMClient(model_id=_QUERY_MODEL).generate(prompt="ping", max_tokens=4) == "pong"
    assert server.chat_requests()[0].body["max_tokens"] == 4 + 4096
    assert server.chat_requests()[0].body["messages"] == [{"role": "user", "content": "ping"}]


def test_llm_client_failure_is_the_runtime_error_callers_expect(server):
    server.enqueue(FakeChat(status=400, error_message="unknown model"))
    with pytest.raises(RuntimeError, match="unknown model"):
        LLMClient(model_id="nope").generate("p")


def test_llm_client_empty_answer_is_an_error_not_an_empty_string(server):
    server.enqueue(FakeChat(content="", finish_reason="length"), FakeChat(content="", finish_reason="length"))
    with pytest.raises(RuntimeError, match="no visible answer"):
        LLMClient(model_id=_QUERY_MODEL).generate("p")


# ── grounding rerank ─────────────────────────────────────────────────


def test_grounding_rerank(server):
    tracker = CostTracker()
    server.enqueue(
        FakeChat(
            content='```json\n{"choice": "https://schema.org/Order", "confidence": 0.92, "reason": "same"}\n```',
            usage=(200, 40, 15),
        )
    )
    result = _grounding(tracker)._llm_rerank(
        "orders", "customer orders", [{"name": "id", "dataType": "int"}], _candidates()
    )
    assert result == {"choice": "https://schema.org/Order", "confidence": 0.92, "reason": "same"}
    assert server.chat_requests()[0].body["model"] == _RERANK_MODEL
    assert tracker.rerank_invocations == 1
    assert tracker.input_tokens_by_stage == {"rerank": 200}


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (FakeChat(content='{"choice": ', finish_reason="length"), "truncated"),
        (FakeChat(content="", finish_reason="content_filter"), "unusable"),
        (FakeChat(content="I think it is Order"), "non-JSON"),
        (FakeChat(status=400, error_message="bad"), "rerank failed"),
    ],
)
def test_grounding_rerank_failures_are_rerank_errors_never_abstentions(server, reply, message):
    server.enqueue(reply)
    with pytest.raises(GroundingRerankError, match=message):
        _grounding()._llm_rerank("orders", "", [], _candidates())


def test_grounding_rerank_budget_spent_on_reasoning_names_the_knob(server):
    server.enqueue(
        FakeChat(content="", reasoning="r", finish_reason="length"),
        FakeChat(content="", reasoning="r", finish_reason="length"),
    )
    with pytest.raises(GroundingRerankError, match="raise rerank_max_tokens"):
        _grounding()._llm_rerank("orders", "", [], _candidates(), max_tokens=1000)


# ── bridge definitions ───────────────────────────────────────────────


def test_bridge_llm_generate_streams_under_its_long_budget(server):
    server.enqueue(FakeChat(content="definition text", chunk_chars=3))
    llm = BridgeLLM(model_id=_QUERY_MODEL, region="cn-northwest-1", read_timeout=900)
    assert llm.generate("define these columns", system="sys", max_tokens=8000) == "definition text"
    assert llm._deadline_s == 900.0
    body = server.chat_requests()[0].body
    # Streamed: a 900 s budget cannot rely on a non-streaming call behind a 120 s gateway timeout.
    assert body["stream"] is True
    assert body["max_tokens"] == 8000 + 4096


@pytest.mark.parametrize(
    "replies",
    [
        [FakeChat(content="cut off he", finish_reason="length")],
        [FakeChat(content="", finish_reason="length"), FakeChat(content="", finish_reason="length")],
    ],
)
def test_bridge_llm_incomplete_answer_raises_bridge_error(server, replies):
    server.enqueue(*replies)
    with pytest.raises(BridgeLLMError, match="no complete answer: stopReason=length"):
        BridgeLLM(model_id=_QUERY_MODEL, region="cn-northwest-1").generate("p")


# ── RIGOR ────────────────────────────────────────────────────────────


def test_rigor_call_llm(server):
    strategy = RigorOntologyStrategy()
    strategy._cost_tracker = CostTracker()
    server.enqueue(FakeChat(reasoning="plan the classes", content="@prefix ex: <http://e/> .", usage=(900, 300, 120)))
    text = strategy._call_llm(_QUERY_MODEL, "tables...", "You are an ontology engineer.")
    assert text == "@prefix ex: <http://e/> ."
    assert server.chat_requests()[0].body["model"] == _QUERY_MODEL
    assert strategy._cost_tracker.output_tokens_by_stage == {"generate": 300}


def test_rigor_call_llm_failure_returns_none(server):
    server.enqueue(FakeChat(status=400, error_message="bad"))
    assert RigorOntologyStrategy()._call_llm(_QUERY_MODEL, "p", "s") is None


# ── configuration failures keep each site's error contract ───────────


@pytest.fixture
def unreadable_secret(server, monkeypatch):
    """The key secret cannot be read (AccessDenied): fails closed, before any request is sent."""
    from coa_common.llm import LLMConfigurationError, openai_client, secrets

    def _denied(_secret_id, _region):
        raise LLMConfigurationError("cannot read the API key secret 'fake-secret' in us-east-1: AccessDeniedException")

    monkeypatch.setattr(secrets, "_fetch", _denied)
    secrets.clear_api_key_cache()
    openai_client.reset_default_clients()
    yield server
    secrets.clear_api_key_cache()


def test_unreadable_secret_surfaces_as_each_sites_own_error(unreadable_secret):
    with pytest.raises(RuntimeError, match="LLM call failed.*AccessDeniedException"):
        LLMClient(model_id=_QUERY_MODEL).generate("p")
    with pytest.raises(GroundingRerankError, match="rerank failed.*AccessDeniedException"):
        _grounding()._llm_rerank("orders", "", [], _candidates())
    assert RigorOntologyStrategy()._call_llm(_QUERY_MODEL, "p", "s") is None
    assert unreadable_secret.chat_requests() == []  # nothing was sent without a key
