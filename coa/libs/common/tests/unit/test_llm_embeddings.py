# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""OpenAICompatEmbedder: request shape, batching, order, dimension, unit length, fallbacks."""

from __future__ import annotations

import math
import pickle

import pytest
import structlog
from coa_common.bedrock_metrics import CostTracker
from coa_common.embeddings import make_llama_index_embedding, resolve_embed_dimensions
from coa_common.llm import LLMConfigurationError, LLMProviderError, OpenAICompatClient
from coa_common.llm.embeddings import OpenAICompatEmbedder
from coa_llm_testing import FAKE_API_KEY, FakeEmbeddings, FakeOpenAIServer, fake_vector, use_fake_provider

_MODEL = "amazon.titan-embed-text-v2:0"

pytestmark = pytest.mark.unit


@pytest.fixture
def server():
    with FakeOpenAIServer() as fake:
        yield fake


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("BEDROCK_EMBED_MODEL_ID", "BEDROCK_EMBED_DIMENSIONS"):
        monkeypatch.delenv(name, raising=False)


def _embedder(server, **kwargs) -> OpenAICompatEmbedder:
    settings = kwargs.pop("settings", {})
    http = OpenAICompatClient(server.settings(**settings), api_key_provider=lambda: FAKE_API_KEY)
    http._sleep = lambda _s: None
    kwargs.setdefault("model_id", _MODEL)
    return OpenAICompatEmbedder(client=http, **kwargs)


def _norm(vector: list[float]) -> float:
    return math.sqrt(sum(v * v for v in vector))


def test_resolve_embed_dimensions(monkeypatch):
    # The full rule is tabulated in test_embed_dimension_rule.py.
    monkeypatch.delenv("OSS_DIMENSIONS", raising=False)
    assert resolve_embed_dimensions() == 1024
    monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", "512")
    assert resolve_embed_dimensions() == 512
    for bad in ("", "abc", "0", "-3"):
        monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", bad)
        with pytest.raises(ValueError, match="BEDROCK_EMBED_DIMENSIONS"):
            resolve_embed_dimensions()


def test_single_text_request_shape_and_default_dimension(server):
    embedder = _embedder(server)
    vector = embedder.embed_document("orders table")
    assert embedder.dimensions == 1024
    assert len(vector) == 1024
    assert _norm(vector) == pytest.approx(1.0, abs=1e-6)
    assert server.embedding_requests()[0].body == {
        "model": _MODEL,
        "input": ["orders table"],
        "dimensions": 1024,
        "encoding_format": "float",
    }


def test_query_and_document_are_embedded_the_same_way(server):
    embedder = _embedder(server, dimensions=16)
    assert embedder.embed_query("revenue") == embedder.embed_document("revenue")
    bodies = [r.body for r in server.embedding_requests()]
    assert bodies[0] == bodies[1]
    assert "input_type" not in bodies[0]


def test_documents_are_batched_and_order_is_preserved(server):
    texts = [f"text {i}" for i in range(37)] + ["text 3"]  # a duplicate keeps its own slot
    embedder = _embedder(server, dimensions=8, batch_size=16)
    vectors = embedder.embed_documents(texts)
    assert vectors == [fake_vector(t, 8) for t in texts]
    sizes = sorted(len(r.body["input"]) for r in server.embedding_requests())
    assert sizes == [6, 16, 16]


def test_batch_size_default_comes_from_settings(server):
    embedder = _embedder(server, dimensions=8, settings={"embed_batch_size": 4})
    embedder.embed_documents([f"t{i}" for i in range(9)])
    assert sorted(len(r.body["input"]) for r in server.embedding_requests()) == [1, 4, 4]


def test_empty_list_and_empty_text(server):
    embedder = _embedder(server, dimensions=8)
    assert embedder.embed_documents([]) == []
    embedder.embed_document("   ")
    assert server.embedding_requests()[0].body["input"] == [" "]


def test_long_text_is_capped_and_logged(server):
    embedder = _embedder(server, dimensions=8, settings={"embed_max_input_chars": 50})
    with structlog.testing.capture_logs() as logs:
        embedder.embed_document("x" * 200)
    assert len(server.embedding_requests()[0].body["input"][0]) == 50
    assert logs[0]["event"] == "embedding_input_truncated"


def test_wrong_dimension_is_an_error_not_a_silent_mismatch(server):
    server.enqueue_embeddings(FakeEmbeddings(honour_dimensions=False, native_dimensions=1536))
    with pytest.raises(ValueError, match="returned 1536 dimensions, expected 1024"):
        _embedder(server).embed_document("a")


def test_vectors_are_normalised_client_side(server):
    server.enqueue_embeddings(FakeEmbeddings(normalize=False))
    vector = _embedder(server, dimensions=32).embed_document("a")
    assert _norm(vector) == pytest.approx(1.0, abs=1e-9)
    assert vector == pytest.approx(fake_vector("a", 32))


def test_rejected_batch_is_halved_to_isolate_the_bad_text(server):
    # First request (4 texts) is rejected; the halves succeed.
    server.enqueue_embeddings(FakeEmbeddings(status=400, error_message="input too large"))
    embedder = _embedder(server, dimensions=8, batch_size=4)
    texts = ["a", "b", "c", "d"]
    assert embedder.embed_documents(texts) == [fake_vector(t, 8) for t in texts]
    # One text per request after the rejection: at most len(batch) more requests.
    assert [len(r.body["input"]) for r in server.embedding_requests()] == [4, 1, 1, 1, 1]


def test_single_rejected_text_is_retried_at_half_length(server):
    server.enqueue_embeddings(FakeEmbeddings(status=400, error_message="too many tokens"))
    embedder = _embedder(server, dimensions=8)
    with structlog.testing.capture_logs() as logs:
        vector = embedder.embed_document("y" * 100)
    assert vector == fake_vector("y" * 50, 8)
    assert [log["event"] for log in logs] == ["embedding_input_shrunk"]


def test_text_too_long_at_every_length_raises_without_quoting_it(server):
    server.enqueue_embeddings(*[FakeEmbeddings(status=400, error_message="input is too long") for _ in range(3)])
    with pytest.raises(LLMProviderError) as excinfo:
        _embedder(server, dimensions=8).embed_document("z" * 100)
    assert len(server.embedding_requests()) == 3  # the text, then half, then a quarter
    assert "zzzz" not in str(excinfo.value)


@pytest.mark.parametrize("message", ["Invalid model name passed in model=nope", "dimensions=3 is not supported"])
def test_a_400_that_is_not_about_size_is_raised_at_once(server, message):
    # A wrong model or dimension is not a bad input: no shrinking, no fan-out, and the cause stays readable.
    server.enqueue_embeddings(FakeEmbeddings(status=400, error_message=message))
    with pytest.raises(LLMProviderError, match=message.split()[0]):
        _embedder(server, dimensions=8, batch_size=16).embed_documents([f"t{i}" for i in range(16)])
    assert len(server.embedding_requests()) == 1


def test_an_outage_does_not_fan_out_into_sub_batches(server):
    server.enqueue_embeddings(*[FakeEmbeddings(status=503) for _ in range(40)])
    with pytest.raises(LLMProviderError) as excinfo:
        _embedder(server, dimensions=8, batch_size=16, settings={"max_retries": 2}).embed_documents(
            [f"t{i}" for i in range(16)]
        )
    assert excinfo.value.status == 503
    assert len(server.embedding_requests()) == 3  # the client's own retries only, no halving


def test_a_batch_that_times_out_is_split_once(server):
    # Two silent replies (the request and the client's single idle retry), then the halves succeed.
    server.enqueue_embeddings(FakeEmbeddings(delay_s=1.5), FakeEmbeddings(delay_s=1.5))
    embedder = _embedder(server, dimensions=8, batch_size=4, settings={"embed_timeout_s": 0.5})
    texts = ["a", "b", "c", "d"]
    assert embedder.embed_documents(texts) == [fake_vector(t, 8) for t in texts]
    assert [len(r.body["input"]) for r in server.embedding_requests()] == [4, 4, 2, 2]


def test_transient_failure_is_retried_by_the_client(server):
    server.enqueue_embeddings(FakeEmbeddings(status=503), FakeEmbeddings())
    assert len(_embedder(server, dimensions=8).embed_document("a")) == 8


def test_auth_failure_is_not_subdivided(server):
    http = OpenAICompatClient(server.settings(), api_key_provider=lambda: "wrong")
    embedder = OpenAICompatEmbedder(model_id=_MODEL, dimensions=8, client=http, batch_size=4)
    with pytest.raises(LLMProviderError) as excinfo:
        embedder.embed_documents(["a", "b", "c", "d"])
    assert excinfo.value.status == 401
    assert len(server.embedding_requests()) == 2  # the request and one key reload, no halving


def test_cost_tracker_uses_reported_tokens_else_an_estimate(server):
    tracker = CostTracker()
    embedder = _embedder(server, dimensions=8, cost_tracker=tracker)
    server.enqueue_embeddings(FakeEmbeddings(prompt_tokens=42), FakeEmbeddings(prompt_tokens=None))
    embedder.embed_document("abc")
    assert tracker.input_tokens_by_stage == {"embed": 42}
    embedder.set_cost_tracker(tracker)
    embedder.embed_document("12345678")  # 8 chars -> 2 estimated tokens
    assert tracker.input_tokens_by_stage == {"embed": 44}


def test_model_must_be_configured(server, monkeypatch):
    with pytest.raises(LLMConfigurationError, match="BEDROCK_EMBED_MODEL_ID"):
        _embedder(server, model_id=None)
    monkeypatch.setenv("BEDROCK_EMBED_MODEL_ID", _MODEL)
    assert _embedder(server, model_id=None).model_id == _MODEL


def test_llama_index_adapter_embeds_on_the_gateway_and_survives_pickling(server, monkeypatch):
    use_fake_provider(monkeypatch, server)
    adapter = make_llama_index_embedding(model_id=_MODEL, dimensions=16, region="cn-northwest-1")
    clone = pickle.loads(pickle.dumps(adapter))  # noqa: S301 - our own object, test only
    assert clone.get_text_embedding("chunk") == fake_vector("chunk", 16)
    assert clone.get_query_embedding("chunk") == fake_vector("chunk", 16)
    assert isinstance(clone._get_embedder(), OpenAICompatEmbedder)
    assert server.embedding_requests()[0].body["dimensions"] == 16
