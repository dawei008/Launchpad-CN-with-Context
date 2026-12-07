# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""OpenAICompatClient against the local fake server (no network, no model)."""

from __future__ import annotations

import threading
import time

import pytest
import structlog
from coa_common.llm import (
    ChatResult,
    LLMEmptyResponseError,
    LLMIdleTimeoutError,
    LLMIncompleteStreamError,
    LLMProviderError,
    OpenAICompatClient,
    secrets,
)
from coa_common.llm.openai_client import _ThinkFilter
from coa_common.llm.redact import redact
from coa_llm_testing import FAKE_API_KEY, FakeChat, FakeEmbeddings, FakeOpenAIServer, fake_vector

_MESSAGES = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hello"}]

pytestmark = pytest.mark.unit


@pytest.fixture
def server():
    with FakeOpenAIServer() as fake:
        yield fake


def _client(server: FakeOpenAIServer, **settings) -> OpenAICompatClient:
    client = OpenAICompatClient(server.settings(**settings), api_key_provider=lambda: FAKE_API_KEY)
    client._sleep = lambda _s: None
    return client


def _chat(client: OpenAICompatClient, **kwargs) -> ChatResult:
    kwargs.setdefault("model", "global.openai.gpt-6-sol")
    kwargs.setdefault("max_tokens", 100)
    return client.chat(messages=_MESSAGES, **kwargs)


# ── request shape ────────────────────────────────────────────────────


def test_chat_streams_and_accumulates(server):
    server.enqueue(FakeChat(content="The answer is forty-two.", usage=(12, 9, 0)))
    result = _chat(_client(server))
    assert result.text == "The answer is forty-two."
    assert result.finish_reason == "stop"
    assert (result.input_tokens, result.output_tokens) == (12, 9)
    assert result.converse_usage() == {"inputTokens": 12, "outputTokens": 9}
    assert not result.truncated

    request = server.chat_requests()[0]
    assert request.path == "/v1/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {FAKE_API_KEY}"
    body = request.body
    # Always streamed, so bytes keep flowing under the gateway's read timeout.
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["messages"] == _MESSAGES
    # The model name is passed through untouched, dots and "global." prefix included.
    assert body["model"] == "global.openai.gpt-6-sol"
    # Caller budget plus the reasoning headroom.
    assert body["max_tokens"] == 100 + 4096
    # Nothing provider-specific and nothing the caller did not ask for.
    assert set(body) == {"model", "messages", "max_tokens", "stream", "stream_options"}


@pytest.mark.parametrize("model", ["gpt-oss-120b", "global.openai.gpt-6-sol", "amazon.titan-embed-text-v2:0"])
def test_gateway_model_names_are_accepted_verbatim(server, model):
    _chat(_client(server), model=model)
    assert server.chat_requests()[0].body["model"] == model


def test_temperature_and_effort_are_sent_only_when_given(server):
    client = _client(server)
    _chat(client, temperature=0.0, reasoning_effort="low")
    body = server.chat_requests()[0].body
    assert body["temperature"] == 0.0
    assert body["reasoning_effort"] == "low"


def test_default_reasoning_effort_from_settings(server):
    _chat(_client(server, reasoning_effort="medium"))
    assert server.chat_requests()[0].body["reasoning_effort"] == "medium"


def test_max_output_cap(server):
    _chat(_client(server, max_output_tokens=1000), max_tokens=16384)
    assert server.chat_requests()[0].body["max_tokens"] == 1000


def test_json_reply_from_an_endpoint_that_ignores_stream(server):
    server.enqueue(FakeChat(content="plain json", ignore_stream=True, usage=(3, 2, 0)))
    result = _chat(_client(server))
    assert result.text == "plain json"
    assert result.output_tokens == 2


# ── finish reasons, reasoning models ─────────────────────────────────


def test_length_with_text_is_reported_as_truncation(server):
    server.enqueue(FakeChat(content="partial ans", finish_reason="length"))
    result = _chat(_client(server))
    assert result.truncated
    assert result.text == "partial ans"


def test_reasoning_text_is_kept_out_of_the_answer(server):
    server.enqueue(FakeChat(reasoning="let me think about this...", content="Paris", usage=(5, 40, 35)))
    result = _chat(_client(server))
    assert result.text == "Paris"
    assert result.reasoning_tokens == 35


def test_leading_think_block_is_removed(server):
    server.enqueue(FakeChat(content="<think>\nhidden chain\n</think>\n\nVisible answer", chunk_chars=3))
    assert _chat(_client(server)).text == "Visible answer"


def test_empty_content_with_length_is_retried_with_a_doubled_budget(server):
    server.enqueue(
        FakeChat(content="", reasoning="thinking " * 5, finish_reason="length", usage=(10, 64, 64)),
        FakeChat(content="done", usage=(10, 80, 60)),
    )
    result = _chat(_client(server), max_tokens=64)
    assert result.text == "done"
    budgets = [r.body["max_tokens"] for r in server.chat_requests()]
    assert budgets == [64 + 4096, 2 * (64 + 4096)]


def test_empty_content_is_an_explicit_error_never_an_empty_success(server):
    server.enqueue(
        FakeChat(content="", reasoning="r", finish_reason="length", usage=(10, 64, 64)),
        FakeChat(content="  \n", reasoning="r", finish_reason="length", usage=(10, 128, 128)),
    )
    with pytest.raises(LLMEmptyResponseError) as excinfo:
        _chat(_client(server), max_tokens=64)
    error = excinfo.value
    assert isinstance(error, ValueError)
    assert error.retryable
    assert error.finish_reason == "length"
    assert error.output_tokens == 128
    assert len(server.chat_requests()) == 2


def test_empty_retries_can_be_disabled(server):
    server.enqueue(FakeChat(content="", finish_reason="length"))
    with pytest.raises(LLMEmptyResponseError):
        _chat(_client(server, empty_retries=0))
    assert len(server.chat_requests()) == 1


def test_content_filter_is_returned_for_the_caller_to_map(server):
    server.enqueue(FakeChat(content="", finish_reason="content_filter"))
    result = _chat(_client(server))
    assert result.finish_reason == "content_filter"
    assert result.text == ""
    assert len(server.chat_requests()) == 1


def test_missing_usage_is_flagged(server):
    server.enqueue(FakeChat(content="x", usage=None))
    result = _chat(_client(server))
    assert not result.usage_reported
    assert result.converse_usage() is None


# ── retries and failures ─────────────────────────────────────────────


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_transient_status_is_retried(server, status):
    server.enqueue(FakeChat(status=status), FakeChat(content="recovered"))
    with structlog.testing.capture_logs() as logs:
        assert _chat(_client(server)).text == "recovered"
    assert [log["event"] for log in logs] == ["llm_request_retry"]
    assert logs[0]["status"] == status


def test_retry_after_is_honoured(server):
    server.enqueue(FakeChat(status=429, retry_after="7"), FakeChat(content="ok"))
    client = _client(server)
    waits: list[float] = []
    client._sleep = waits.append
    _chat(client)
    assert waits and waits[0] >= 7


def test_retries_are_bounded(server):
    server.enqueue(*[FakeChat(status=503) for _ in range(10)])
    with pytest.raises(LLMProviderError) as excinfo:
        _chat(_client(server, max_retries=2))
    assert excinfo.value.status == 503
    assert len(server.chat_requests()) == 3


def test_client_error_is_not_retried(server):
    server.enqueue(FakeChat(status=404, error_message="model not found"))
    with pytest.raises(LLMProviderError, match="model not found") as excinfo:
        _chat(_client(server))
    assert not excinfo.value.retryable
    assert len(server.chat_requests()) == 1


def test_error_inside_the_stream_is_retried_and_partial_text_discarded(server):
    server.enqueue(FakeChat(content="partial text", stream_error="upstream reset"), FakeChat(content="whole"))
    assert _chat(_client(server)).text == "whole"


def test_slow_first_byte_within_the_idle_timeout_succeeds(server):
    server.enqueue(FakeChat(content="late", first_byte_delay_s=0.3))
    assert _chat(_client(server, stream_idle_timeout_s=2.0)).text == "late"


def test_idle_timeout_is_a_retryable_transport_failure(server):
    server.enqueue(FakeChat(content="never", first_byte_delay_s=1.5), FakeChat(content="second try"))
    assert _chat(_client(server, stream_idle_timeout_s=0.5)).text == "second try"


def test_a_long_call_outlives_the_idle_timeout_while_bytes_flow(server):
    # 12 chunks 0.1 s apart: 1.2 s in total with a 0.5 s idle timeout.
    server.enqueue(FakeChat(content="x" * 12, chunk_chars=1, chunk_delay_s=0.1))
    start = time.monotonic()
    result = _chat(_client(server, stream_idle_timeout_s=0.5), deadline_s=10)
    assert result.text == "x" * 12
    assert time.monotonic() - start > 1.0


def test_deadline_bounds_the_whole_call(server):
    server.enqueue(FakeChat(content="y" * 50, chunk_chars=1, chunk_delay_s=0.1))
    with pytest.raises(LLMProviderError, match="deadline"):
        _chat(_client(server), deadline_s=0.5)


def test_connection_refused_is_retryable(server):
    client = _client(server, max_retries=1)
    server.close()
    with pytest.raises(LLMProviderError) as excinfo:
        _chat(client)
    assert excinfo.value.retryable and excinfo.value.status is None


def test_rejected_optional_field_is_dropped_and_remembered(server):
    server.enqueue(
        FakeChat(status=400, error_message="Unsupported parameter: 'temperature' is not supported"),
        FakeChat(content="a"),
        FakeChat(content="b"),
    )
    client = _client(server)
    assert _chat(client, temperature=0.0).text == "a"
    assert _chat(client, temperature=0.0).text == "b"
    bodies = [r.body for r in server.chat_requests()]
    assert "temperature" in bodies[0]
    assert "temperature" not in bodies[1]
    assert "temperature" not in bodies[2]  # remembered for the model


def test_unrelated_400_is_raised(server):
    server.enqueue(FakeChat(status=400, error_message="context length exceeded"))
    with pytest.raises(LLMProviderError) as excinfo:
        _chat(_client(server), temperature=0.0)
    assert excinfo.value.status == 400


def test_rejected_key_is_reloaded_once(server, monkeypatch):
    secrets.clear_api_key_cache()
    keys = iter(["stale-key", FAKE_API_KEY])
    monkeypatch.setattr(secrets, "_fetch", lambda _id, _region: next(keys))
    client = OpenAICompatClient(server.settings())
    client._sleep = lambda _s: None
    assert _chat(client).text == "ok"
    sent = [r.headers["Authorization"] for r in server.chat_requests()]
    assert sent == ["Bearer stale-key", f"Bearer {FAKE_API_KEY}"]
    secrets.clear_api_key_cache()


def test_wrong_key_fails_after_one_reload(server):
    client = OpenAICompatClient(server.settings(), api_key_provider=lambda: "wrong")
    with pytest.raises(LLMProviderError) as excinfo:
        _chat(client)
    assert excinfo.value.status == 401
    assert len(server.chat_requests()) == 2


def test_key_never_appears_in_logs_or_errors(server):
    server.enqueue(FakeChat(status=500), FakeChat(status=400, error_message="bad"))
    with structlog.testing.capture_logs() as logs, pytest.raises(LLMProviderError) as excinfo:
        _chat(_client(server))
    assert FAKE_API_KEY not in repr(logs)
    assert FAKE_API_KEY not in str(excinfo.value)
    assert "hello" not in repr(logs)  # prompts are not logged either


# ── streaming to a consumer ──────────────────────────────────────────


def test_chat_stream_yields_pieces_then_the_result(server):
    server.enqueue(FakeChat(reasoning="hmm", content="streamed answer", chunk_chars=4, usage=(4, 6, 2)))
    items = list(_client(server).chat_stream(model="m", messages=_MESSAGES, max_tokens=10))
    *pieces, result = items
    assert len(pieces) > 1 and all(isinstance(p, str) for p in pieces)
    assert "".join(pieces) == "streamed answer"
    assert isinstance(result, ChatResult)
    assert result.text == "streamed answer"
    assert result.converse_usage() == {"inputTokens": 4, "outputTokens": 6}


def test_chat_stream_retries_before_the_first_piece_only(server):
    server.enqueue(FakeChat(status=503), FakeChat(content="fine"))
    items = list(_client(server).chat_stream(model="m", messages=_MESSAGES, max_tokens=10))
    assert items[-1].text == "fine"

    server.enqueue(FakeChat(content="partial text", stream_error="boom"), FakeChat(content="not used"))
    stream = _client(server).chat_stream(model="m", messages=_MESSAGES, max_tokens=10)
    assert next(stream) == "partia"
    with pytest.raises(LLMProviderError, match="boom"):
        list(stream)


def test_chat_stream_empty_answer_raises(server):
    server.enqueue(FakeChat(content="", finish_reason="length"), FakeChat(content="", finish_reason="length"))
    with pytest.raises(LLMEmptyResponseError):
        list(_client(server).chat_stream(model="m", messages=_MESSAGES, max_tokens=10))


def test_chat_stream_cancel_stops_reading(server):
    server.enqueue(FakeChat(content="z" * 40, chunk_chars=1, chunk_delay_s=0.05))
    cancel = threading.Event()
    stream = _client(server).chat_stream(model="m", messages=_MESSAGES, max_tokens=10, cancel=cancel)
    assert next(stream) == "z"
    cancel.set()
    with pytest.raises(LLMProviderError, match="abandoned"):
        list(stream)


# ── think filter ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("pieces", "expected"),
    [
        (["plain ", "text"], "plain text"),
        (["<think>a</think>", "answer"], "answer"),
        (["<th", "ink>reason", "ing</th", "ink>\n\nans", "wer"], "answer"),
        (["  <think>x</think>y"], "y"),
        (["<thin"], "<thin"),  # an undecided prefix at end of stream is content
        (["<think>never closed"], ""),
        (["a <think>kept</think> b"], "a <think>kept</think> b"),  # only a leading block is reasoning
    ],
)
def test_think_filter(pieces, expected):
    flt = _ThinkFilter()
    assert "".join(flt.feed(p) for p in pieces) + flt.flush() == expected


# ── embeddings ───────────────────────────────────────────────────────


def test_embeddings_request_and_order(server):
    server.enqueue_embeddings(FakeEmbeddings(shuffle=True, prompt_tokens=9))
    client = _client(server)
    result = client.embeddings(model="amazon.titan-embed-text-v2:0", texts=["a", "b", "c"], dimensions=1024)
    body = server.embedding_requests()[0].body
    assert body == {
        "model": "amazon.titan-embed-text-v2:0",
        "input": ["a", "b", "c"],
        "dimensions": 1024,
        "encoding_format": "float",
    }
    assert [len(v) for v in result.vectors] == [1024, 1024, 1024]
    # The fake answered in reverse order; the vectors come back in input order, by ``index``.
    assert result.vectors == [fake_vector(t, 1024) for t in ("a", "b", "c")]
    assert result.input_tokens == 9


def test_embeddings_count_mismatch_is_an_error(server):
    server.enqueue_embeddings(FakeEmbeddings(drop=1))
    with pytest.raises(LLMProviderError, match="1 vectors for 2 inputs"):
        _client(server).embeddings(model="m", texts=["a", "b"], dimensions=8)


def test_embeddings_retry_on_429(server):
    server.enqueue_embeddings(FakeEmbeddings(status=429), FakeEmbeddings())
    result = _client(server).embeddings(model="m", texts=["a"], dimensions=8)
    assert len(result.vectors[0]) == 8
    assert len(server.embedding_requests()) == 2


def test_embeddings_without_usage(server):
    server.enqueue_embeddings(FakeEmbeddings(prompt_tokens=None))
    assert _client(server).embeddings(model="m", texts=["a"], dimensions=8).input_tokens is None


# ── untrusted error bodies (the gateway may echo the request's credentials) ──

_SECRET = "sk-UNIT-FAKE-KEY-0123456789abcdef"  # nosec B105 - a fixed test value


def _leaks(*objects: object) -> list[str]:
    """Every place the key (or a recognisable part of it) shows up in the given objects."""
    found = []
    for obj in objects:
        texts = [str(obj), repr(obj)]
        if isinstance(obj, BaseException):
            texts += [repr(obj.args), repr(getattr(obj, "detail", "")), repr(obj.__cause__), repr(obj.__context__)]
            texts += [repr(vars(obj))]
        found += [t for t in texts if _SECRET in t or "FAKE-KEY-0123456789" in t]
    return found


def _echo_client(server: FakeOpenAIServer, **settings) -> OpenAICompatClient:
    server.api_key = _SECRET
    client = OpenAICompatClient(server.settings(**settings), api_key_provider=lambda: _SECRET)
    client._sleep = lambda _s: None
    return client


@pytest.mark.parametrize("status", [403, 429, 500, 503])
def test_echoed_authorization_header_never_reaches_exceptions_or_logs(server, status):
    server.enqueue(*[FakeChat(status=status, error_message="upstream said no.", echo_authorization=True)] * 6)
    with structlog.testing.capture_logs() as logs, pytest.raises(LLMProviderError) as excinfo:
        _chat(_echo_client(server, max_retries=1))
    assert excinfo.value.status == status
    assert _leaks(excinfo.value, logs) == []
    assert excinfo.value.__cause__ is None


def test_rejected_key_echoed_in_a_401_body_is_not_disclosed(server):
    server.echo_rejected_key = True
    client = OpenAICompatClient(server.settings(), api_key_provider=lambda: _SECRET)
    with structlog.testing.capture_logs() as logs, pytest.raises(LLMProviderError) as excinfo:
        _chat(client)
    error = excinfo.value
    assert error.status == 401
    # An authentication failure quotes nothing from the body: the status says it all.
    assert str(error) == "/chat/completions returned HTTP 401"
    assert error.detail == ""
    assert _leaks(error, logs) == []


def test_echo_inside_a_streamed_error_event_is_redacted(server):
    server.enqueue(*[FakeChat(content="", stream_error="proxy failure.", echo_authorization=True)] * 6)
    with structlog.testing.capture_logs() as logs, pytest.raises(LLMProviderError) as excinfo:
        _chat(_echo_client(server, max_retries=1))
    assert "proxy failure." in str(excinfo.value)
    assert "[redacted]" in str(excinfo.value)
    assert _leaks(excinfo.value, logs) == []


def test_echo_in_an_embeddings_error_is_redacted(server):
    server.enqueue_embeddings(FakeEmbeddings(status=400, error_message="bad input.", echo_authorization=True))
    with pytest.raises(LLMProviderError) as excinfo:
        _echo_client(server).embeddings(model="m", texts=["a"], dimensions=8)
    assert "bad input." in excinfo.value.detail
    assert _leaks(excinfo.value) == []


def test_transport_failure_does_not_chain_the_request(server):
    client = _client(server, max_retries=0)
    server.close()
    with pytest.raises(LLMProviderError) as excinfo:
        _chat(client)
    # The requests exception holds the prepared request (headers included): it must not be chained.
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


def test_request_id_is_reported(server):
    class _Response:
        status_code = 502
        headers = {"x-request-id": "req-123"}
        text = "bad gateway"

        def close(self):
            pass

    class _Session:
        def post(self, *args, **kwargs):
            return _Response()

    client = _client(server)
    client._get_session = lambda: _Session()
    with pytest.raises(LLMProviderError) as excinfo:
        client._post("/chat/completions", {}, stream=False, read_timeout_s=1, model="m")
    assert excinfo.value.request_id == "req-123"
    assert str(excinfo.value) == "/chat/completions returned HTTP 502 (request id req-123): bad gateway"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Received API Key = Bearer sk-abc123456789", "Received API Key = [redacted] [redacted]"),
        (
            "headers: {'Authorization': 'Bearer abc.def.ghi', 'x': 1}",
            "headers: {'Authorization': '[redacted] [redacted]', 'x': 1}",
        ),
        ("x-api-key: 0123456789abcdef", "x-api-key: [redacted]"),
        ("key sk-proj-AbCdEf123456 rejected", "key [redacted] rejected"),
        ("model gpt-oss-120b not found", "model gpt-oss-120b not found"),
        ("max_tokens=20480 is too large", "max_tokens=20480 is too large"),
    ],
)
def test_redact(text, expected):
    assert redact(text) == expected


def test_redact_removes_the_exact_configured_value():
    assert redact("the gateway saw plain-custom-key-value here", "plain-custom-key-value") == (
        "the gateway saw [redacted] here"
    )


# ── silence, deadlines, incomplete streams ───────────────────────────


def test_idle_timeout_is_its_own_error_and_is_retried_once_only(server):
    # Headers arrive, then nothing: a model reasoning past the gateway's limit.
    server.enqueue(*[FakeChat(silent_s=3.0)] * 5)
    start = time.monotonic()
    with structlog.testing.capture_logs() as logs, pytest.raises(LLMIdleTimeoutError) as excinfo:
        _chat(_client(server, stream_idle_timeout_s=0.5, max_retries=4), deadline_s=30)
    error = excinfo.value
    assert "no byte from model" in str(error) and "idle time-out" in str(error)
    assert error.idle_s == 0.5
    assert len(server.chat_requests()) == 2  # the call and one retry, not five attempts
    assert time.monotonic() - start < 3
    assert [log["error"] for log in logs if log["event"] == "llm_request_retry"] == ["LLMIdleTimeoutError"]


def test_idle_timeout_is_not_retried_when_the_deadline_cannot_hold_another_attempt(server):
    server.enqueue(*[FakeChat(silent_s=3.0)] * 5)
    with pytest.raises(LLMIdleTimeoutError):
        # The failed attempt took ~1 s; 0.5 s are left of the 1.5 s deadline.
        _chat(_client(server, stream_idle_timeout_s=1.0), deadline_s=1.5)
    assert len(server.chat_requests()) == 1


def test_silence_before_the_headers_is_an_idle_timeout_too(server):
    server.enqueue(FakeChat(first_byte_delay_s=2.0), FakeChat(content="second"))
    assert _chat(_client(server, stream_idle_timeout_s=0.5), deadline_s=30).text == "second"
    assert len(server.chat_requests()) == 2


def test_retries_stop_at_the_callers_deadline(server):
    server.enqueue(*[FakeChat(status=429, retry_after="1")] * 10)
    client = _client(server, max_retries=8)
    client._sleep = time.sleep
    start = time.monotonic()
    with pytest.raises(LLMProviderError) as excinfo:
        _chat(client, deadline_s=2.5)
    elapsed = time.monotonic() - start
    assert excinfo.value.status == 429
    # Each retry waits >= 1 s (Retry-After); only the attempts that fit in 2.5 s are made.
    assert 2 <= len(server.chat_requests()) <= 3
    assert elapsed < 2.5


def test_no_attempt_starts_after_the_deadline(server):
    server.enqueue(FakeChat(status=503), FakeChat(content="too late"))
    client = _client(server)
    client._sleep = lambda _s: time.sleep(0.4)
    client._backoff_s = lambda attempt, retry_after: 10.0  # a wait that cannot fit
    with pytest.raises(LLMProviderError):
        _chat(client, deadline_s=1.0)
    assert len(server.chat_requests()) == 1


def test_deadline_is_enforced_against_a_trickle_without_newlines(server):
    # 60 single bytes 0.1 s apart and never a complete line: bytes flow, so the idle time-out never fires.
    server.enqueue(FakeChat(drip=(60, 0.1)))
    start = time.monotonic()
    with pytest.raises(LLMProviderError, match="deadline exceeded"):
        _chat(_client(server, max_retries=0), deadline_s=1.0)
    assert time.monotonic() - start < 2.5


def test_stream_ending_without_finish_reason_is_incomplete_not_an_answer(server):
    server.enqueue(*[FakeChat(content='{"partial": "this JSON is cut', omit_finish_reason=True)] * 2)
    with pytest.raises(LLMIncompleteStreamError, match="ended without a finish_reason"):
        _chat(_client(server, max_retries=1))
    assert len(server.chat_requests()) == 2  # retried as transient while nothing was delivered


def test_cut_stream_is_retried_and_recovers(server):
    server.enqueue(FakeChat(content="cut he", omit_finish_reason=True), FakeChat(content="whole answer"))
    assert _chat(_client(server)).text == "whole answer"


def test_cut_stream_after_delivered_text_raises_to_the_consumer(server):
    server.enqueue(FakeChat(content="delivered then cut", omit_finish_reason=True), FakeChat(content="unused"))
    stream = _client(server).chat_stream(model="m", messages=_MESSAGES, max_tokens=10)
    with pytest.raises(LLMIncompleteStreamError):
        list(stream)
    assert len(server.chat_requests()) == 1


# ── connections ──────────────────────────────────────────────────────


def test_chat_connections_are_reused(server):
    client = _client(server)
    for _ in range(5):
        assert _chat(client).text == "ok"
    client.embeddings(model="m", texts=["a"], dimensions=8)
    assert server.connections == 1


def test_forked_child_gets_its_own_session(server, monkeypatch):
    client = _client(server)
    parent_session = client._get_session()
    monkeypatch.setattr("coa_common.llm.openai_client.os.getpid", lambda: 999_999)
    child_session = client._get_session()
    assert child_session is not parent_session
    assert client._get_session() is child_session


# ── no built-in model name ───────────────────────────────────────────


@pytest.mark.parametrize("model", ["", "   "])
def test_a_call_without_a_model_name_is_refused_and_nothing_is_sent(server, model):
    from coa_common.llm import LLMConfigurationError

    client = _client(server)
    with pytest.raises(LLMConfigurationError, match="no model name was given.*no built-in one") as refused:
        _chat(client, model=model)
    assert "cn_deploy_config.py" in str(refused.value)  # says where the names are set
    with pytest.raises(LLMConfigurationError, match="no model name was given"):
        client.embeddings(model=model, texts=["t"], dimensions=8)
    assert server.chat_requests() == [] and server.embedding_requests() == []
