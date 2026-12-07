# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A local fake of the OpenAI-compatible API, for unit tests only.

Runs a real HTTP server on a loopback port, so the code under test exercises its
whole HTTP path (headers, streaming, timeouts, retries) without any network or
model call. This package is a development-only workspace member: no service
depends on it and no image or Lambda bundle installs it.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from coa_common.llm.settings import OpenAICompatSettings

FAKE_API_KEY = "test-key-not-a-secret"  # nosec B105 - a fixed test value


@dataclass
class FakeChat:
    """One scripted reply to ``POST /chat/completions``.

    Attributes:
        content: Visible answer text.
        reasoning: Reasoning text, streamed as ``delta.reasoning_content`` before the answer.
        finish_reason: ``stop``, ``length``, ``content_filter``, ``tool_calls``.
        tool_calls: ``[{"id", "name", "arguments"}]`` (``arguments`` a JSON string).
        usage: ``(prompt_tokens, completion_tokens, reasoning_tokens)`` or None for no usage block.
        status: HTTP status; a value >= 400 sends an error body instead of a completion.
        error_message: Message of the error body.
        retry_after: ``Retry-After`` header value for an error reply.
        first_byte_delay_s: Sleep before the status line.
        chunk_delay_s: Sleep between streamed chunks.
        chunk_chars: Characters per streamed content chunk.
        stream_error: Message of an ``error`` event sent after the first content chunk.
        ignore_stream: Reply with one JSON document even when ``stream`` was requested.
        omit_finish_reason: End the stream cleanly without a ``finish_reason`` and without ``[DONE]``
            (what a proxy cutting the stream looks like).
        silent_s: After the response headers, send nothing for this long, then close.
        drip: ``(count, delay_s)``: after the headers send ``count`` single bytes without a newline,
            ``delay_s`` apart, then close.
        echo_authorization: Put the request's ``Authorization`` header into the error body
            (and into ``stream_error``), as a careless gateway would.
    """

    content: str = "ok"
    reasoning: str = ""
    finish_reason: str = "stop"
    tool_calls: list[dict[str, str]] | None = None
    usage: tuple[int, int, int] | None = (11, 7, 0)
    status: int = 200
    error_message: str = "scripted failure"
    retry_after: str | None = None
    first_byte_delay_s: float = 0.0
    chunk_delay_s: float = 0.0
    chunk_chars: int = 6
    stream_error: str | None = None
    ignore_stream: bool = False
    omit_finish_reason: bool = False
    silent_s: float = 0.0
    drip: tuple[int, float] | None = None
    echo_authorization: bool = False


@dataclass
class FakeEmbeddings:
    """One scripted reply to ``POST /embeddings``.

    Attributes:
        status: HTTP status; >= 400 sends an error body.
        error_message: Message of the error body.
        normalize: Whether the returned vectors have unit length.
        honour_dimensions: Whether the ``dimensions`` request field sets the vector length.
        native_dimensions: Vector length when ``dimensions`` is not honoured.
        shuffle: Return ``data`` in reverse order (``index`` still correct).
        drop: Return this many vectors fewer than requested.
        prompt_tokens: ``usage.prompt_tokens``; None omits the usage block.
        delay_s: Sleep before replying.
        echo_authorization: Put the request's ``Authorization`` header into the error body.
    """

    status: int = 200
    error_message: str = "scripted failure"
    normalize: bool = True
    honour_dimensions: bool = True
    native_dimensions: int = 1536
    shuffle: bool = False
    drop: int = 0
    prompt_tokens: int | None = 5
    delay_s: float = 0.0
    echo_authorization: bool = False


@dataclass
class RecordedRequest:
    """A request the fake received."""

    path: str
    headers: dict[str, str]
    body: dict[str, Any]


def fake_vector(text: str, dimensions: int, *, normalize: bool = True) -> list[float]:
    """A deterministic vector for ``text`` (the same text always gives the same vector)."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    values = [((digest[i % len(digest)] + i) % 251) / 251.0 + 0.01 for i in range(dimensions)]
    if not normalize:
        return [v * 3.0 for v in values]
    norm = math.sqrt(sum(v * v for v in values))
    return [v / norm for v in values]


@dataclass
class FakeOpenAIServer:
    """Scriptable OpenAI-compatible server on ``127.0.0.1``.

    Chat replies come from ``chat_handler(body)`` when set, else from the queue
    filled with :meth:`enqueue`, else a default ``"ok"``. Use as a context manager.
    """

    api_key: str = FAKE_API_KEY
    chat_handler: Callable[[dict[str, Any]], FakeChat] | None = None
    requests: list[RecordedRequest] = field(default_factory=list)
    # TCP connections accepted, and responses the client hung up on before they were complete.
    # Echo a rejected key in the 401 body, as a careless gateway would.
    echo_rejected_key: bool = False
    connections: int = 0
    aborted: int = 0
    _chat_queue: deque[FakeChat] = field(default_factory=deque)
    _embed_queue: deque[FakeEmbeddings] = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _server: ThreadingHTTPServer | None = None
    _thread: threading.Thread | None = None

    def __enter__(self) -> FakeOpenAIServer:
        """Start serving on a free loopback port."""
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        """Stop the server."""
        self.close()

    def start(self) -> FakeOpenAIServer:
        """Start serving on a free loopback port."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            # HTTP/1.1 so connections are kept alive, as behind a real gateway.
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                with fake._lock:
                    fake.connections += 1

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
                return

            def do_GET(self) -> None:  # noqa: N802 - stdlib naming
                fake._handle_get(self)

            def do_POST(self) -> None:  # noqa: N802 - stdlib naming
                fake._handle_post(self)

        class Server(ThreadingHTTPServer):
            def handle_error(self, request: Any, client_address: Any) -> None:
                return  # a client that hangs up mid-request is part of what the tests do

        self._server = Server(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-openai", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        """Stop the server and release the port."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    @property
    def base_url(self) -> str:
        """The OpenAI base URL of this server, ending in ``/v1``."""
        if self._server is None:
            raise RuntimeError("FakeOpenAIServer is not started")
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def settings(self, **overrides: Any) -> OpenAICompatSettings:
        """Client settings pointing at this server, with fast retries."""
        values: dict[str, Any] = {
            "base_url": self.base_url,
            "api_key_secret_id": "fake-secret",
            "secret_region": "us-east-1",
            "connect_timeout_s": 2.0,
            "stream_idle_timeout_s": 5.0,
            "max_backoff_s": 0.01,
            "embed_timeout_s": 5.0,
        }
        values.update(overrides)
        return OpenAICompatSettings(**values)

    def enqueue(self, *replies: FakeChat) -> None:
        """Script the next chat replies, in order."""
        with self._lock:
            self._chat_queue.extend(replies)

    def enqueue_embeddings(self, *replies: FakeEmbeddings) -> None:
        """Script the next embeddings replies, in order."""
        with self._lock:
            self._embed_queue.extend(replies)

    def chat_requests(self) -> list[RecordedRequest]:
        """The recorded ``/chat/completions`` requests."""
        return [r for r in self.requests if r.path.endswith("/chat/completions")]

    def embedding_requests(self) -> list[RecordedRequest]:
        """The recorded ``/embeddings`` requests."""
        return [r for r in self.requests if r.path.endswith("/embeddings")]

    # ── handlers ─────────────────────────────────────────────────────

    def _send_json(self, handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any], **headers: str) -> None:
        data = json.dumps(payload).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.end_headers()
        handler.wfile.write(data)

    def _authorized(self, handler: BaseHTTPRequestHandler) -> bool:
        authorization = handler.headers.get("Authorization", "")
        if authorization == f"Bearer {self.api_key}":
            return True
        echo = f" Received API Key = {authorization}" if self.echo_rejected_key else ""
        self._send_json(
            handler, 401, {"error": {"message": "Authentication Error, invalid token." + echo, "code": "401"}}
        )
        return False

    def _handle_get(self, handler: BaseHTTPRequestHandler) -> None:
        if handler.path.endswith("/models") and self._authorized(handler):
            self._send_json(handler, 200, {"object": "list", "data": [{"id": "fake-model", "object": "model"}]})
        elif not handler.path.endswith("/models"):
            self._send_json(handler, 404, {"error": {"message": "not found"}})

    def _handle_post(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length", "0"))
        raw = handler.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        with self._lock:
            self.requests.append(RecordedRequest(handler.path, dict(handler.headers.items()), body))
        if not self._authorized(handler):
            return
        try:
            if handler.path.endswith("/chat/completions"):
                self._chat(handler, body)
            elif handler.path.endswith("/embeddings"):
                self._embeddings(handler, body)
            else:
                self._send_json(handler, 404, {"error": {"message": "not found"}})
        except (BrokenPipeError, ConnectionResetError):
            # The client hung up (timeout or cancel tests).
            with self._lock:
                self.aborted += 1
            handler.close_connection = True

    def _next_chat(self, body: dict[str, Any]) -> FakeChat:
        if self.chat_handler is not None:
            return self.chat_handler(body)
        with self._lock:
            return self._chat_queue.popleft() if self._chat_queue else FakeChat()

    @staticmethod
    def _usage(reply: FakeChat) -> dict[str, Any] | None:
        if reply.usage is None:
            return None
        prompt, completion, reasoning = reply.usage
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "completion_tokens_details": {"reasoning_tokens": reasoning},
        }

    def _chat(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        reply = self._next_chat(body)
        if reply.first_byte_delay_s:
            time.sleep(reply.first_byte_delay_s)
        authorization = handler.headers.get("Authorization", "")
        echo = f" Received API Key = {authorization}" if reply.echo_authorization else ""
        if reply.status >= 400:
            headers = {"Retry_After": reply.retry_after} if reply.retry_after else {}
            self._send_json(
                handler,
                reply.status,
                {"error": {"message": reply.error_message + echo, "code": str(reply.status)}},
                **headers,
            )
            return
        model = body.get("model", "")
        usage = self._usage(reply)
        tool_calls: list[dict[str, Any]] = [
            {"id": call["id"], "type": "function", "function": {"name": call["name"], "arguments": call["arguments"]}}
            for call in reply.tool_calls or []
        ]
        if not body.get("stream") or reply.ignore_stream:
            message: dict[str, Any] = {"role": "assistant", "content": reply.content or None}
            if reply.reasoning:
                message["reasoning_content"] = reply.reasoning
            if tool_calls:
                message["tool_calls"] = tool_calls
            payload: dict[str, Any] = {
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": reply.finish_reason}],
            }
            if usage is not None:
                payload["usage"] = usage
            self._send_json(handler, 200, payload)
            return

        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()

        def write(data: bytes) -> None:
            handler.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            handler.wfile.flush()

        def end() -> None:
            handler.wfile.write(b"0\r\n\r\n")
            handler.wfile.flush()

        def send(data: dict[str, Any] | str) -> None:
            text = data if isinstance(data, str) else json.dumps(data)
            write(f"data: {text}\n\n".encode())
            if reply.chunk_delay_s:
                time.sleep(reply.chunk_delay_s)

        def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        if reply.silent_s:
            time.sleep(reply.silent_s)
            handler.close_connection = True
            return
        if reply.drip:
            count, delay = reply.drip
            for _ in range(count):
                write(b"x")
                time.sleep(delay)
            handler.close_connection = True
            return

        stream_error = {"error": {"message": (reply.stream_error or "") + echo, "code": "500"}}
        size = max(1, reply.chunk_chars)
        send(chunk({"role": "assistant", "content": ""}))
        for i in range(0, len(reply.reasoning), size):
            send(chunk({"reasoning_content": reply.reasoning[i : i + size]}))
        for n, i in enumerate(range(0, len(reply.content), size)):
            send(chunk({"content": reply.content[i : i + size]}))
            if n == 0 and reply.stream_error:
                send(stream_error)
                end()
                return
        if not reply.content and reply.stream_error:
            send(stream_error)
            end()
            return
        for index, call in enumerate(tool_calls):
            send(
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": index,
                                "id": call["id"],
                                "type": "function",
                                "function": {"name": call["function"]["name"], "arguments": ""},
                            }
                        ]
                    }
                )
            )
            arguments = call["function"]["arguments"]
            for i in range(0, len(arguments), size):
                send(chunk({"tool_calls": [{"index": index, "function": {"arguments": arguments[i : i + size]}}]}))
        if reply.omit_finish_reason:
            end()
            return
        send(chunk({}, reply.finish_reason))
        include_usage = (body.get("stream_options") or {}).get("include_usage")
        if usage is not None and include_usage:
            send({**chunk({}), "choices": [], "usage": usage})
        send("[DONE]")
        end()

    def _embeddings(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        with self._lock:
            reply = self._embed_queue.popleft() if self._embed_queue else FakeEmbeddings()
        if reply.delay_s:
            time.sleep(reply.delay_s)
        if reply.status >= 400:
            echo = f" Received API Key = {handler.headers.get('Authorization', '')}" if reply.echo_authorization else ""
            self._send_json(
                handler, reply.status, {"error": {"message": reply.error_message + echo, "code": str(reply.status)}}
            )
            return
        raw_input = body.get("input", [])
        texts = [raw_input] if isinstance(raw_input, str) else list(raw_input)
        dimensions = int(body.get("dimensions") or reply.native_dimensions)
        if not reply.honour_dimensions:
            dimensions = reply.native_dimensions
        data = [
            {"object": "embedding", "index": i, "embedding": fake_vector(text, dimensions, normalize=reply.normalize)}
            for i, text in enumerate(texts)
        ]
        if reply.drop:
            data = data[: max(0, len(data) - reply.drop)]
        if reply.shuffle:
            data.reverse()
        payload: dict[str, Any] = {"object": "list", "data": data, "model": body.get("model", "")}
        if reply.prompt_tokens is not None:
            payload["usage"] = {"prompt_tokens": reply.prompt_tokens, "total_tokens": reply.prompt_tokens}
        self._send_json(handler, 200, payload)


def use_fake_provider(monkeypatch: Any, server: FakeOpenAIServer, **env: str) -> None:
    """Point this process at ``server`` as its model gateway, for one test.

    Sets the gateway variables through ``monkeypatch`` (a pytest fixture), makes
    the secret loader return the fake key without touching AWS, and drops cached
    clients and keys so earlier tests cannot leak in. Extra ``env`` pairs are set too.
    """
    from coa_common.llm import openai_client, secrets

    values = {
        "COA_LLM_BASE_URL": server.base_url,
        "COA_LLM_API_KEY_SECRET_ARN": "fake-secret",
        "COA_LLM_SECRET_REGION": "us-east-1",
        "COA_LLM_MAX_BACKOFF_S": "0",
        "COA_LLM_STREAM_IDLE_TIMEOUT_S": "5",
    }
    values.update(env)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(secrets, "_fetch", lambda _secret_id, _region: server.api_key)
    secrets.clear_api_key_cache()
    openai_client.reset_default_clients()


# ── the vector-dimension rule: one table for every package's test ──

DIMENSION_VARS = ("BEDROCK_EMBED_DIMENSIONS", "OSS_DIMENSIONS")
DIMENSION_INVALID = "raises"
_B, _O = DIMENSION_VARS
# (environment, expected): an integer, or DIMENSION_INVALID when resolving must raise ValueError.
DIMENSION_CASES: list[tuple[dict[str, str], int | str]] = [
    ({}, 1024),
    ({_B: "512"}, 512),
    ({_O: "256"}, 256),
    ({_B: "512", _O: "256"}, 512),
    ({_B: "1024", _O: "1024"}, 1024),  # what the stock ontology stack sets
    ({_B: " 768 "}, 768),
    ({_O: " 300\n"}, 300),
    ({_B: "512", _O: "abc"}, 512),  # the first variable that is set decides
    ({_B: ""}, DIMENSION_INVALID),
    ({_B: "   "}, DIMENSION_INVALID),
    ({_B: "", _O: "256"}, DIMENSION_INVALID),  # a valid next source does not rescue a blank key
    ({_B: "0"}, DIMENSION_INVALID),
    ({_B: "-5"}, DIMENSION_INVALID),
    ({_B: "abc"}, DIMENSION_INVALID),
    ({_B: "10.5"}, DIMENSION_INVALID),
    ({_B: "1024.0"}, DIMENSION_INVALID),
    ({_B: "abc", _O: "256"}, DIMENSION_INVALID),
    ({_O: ""}, DIMENSION_INVALID),
    ({_O: "  "}, DIMENSION_INVALID),
    ({_O: "0"}, DIMENSION_INVALID),
    ({_O: "-1"}, DIMENSION_INVALID),
    ({_O: "abc"}, DIMENSION_INVALID),
    ({_O: "1e3"}, DIMENSION_INVALID),
]
DIMENSION_CASE_IDS = [
    ",".join(f"{name.split('_')[0]}={value!r}" for name, value in env.items()) or "neither"
    for env, _ in DIMENSION_CASES
]


def set_dimension_env(monkeypatch: Any, env: dict[str, str]) -> None:
    """Set exactly the given dimension variables for one test (the other one is unset)."""
    for name in DIMENSION_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)


def check_dimension(resolve: Callable[[], int], expected: int | str) -> None:
    """Assert that ``resolve()`` gives ``expected``, or raises ``ValueError`` naming the variable."""
    import pytest

    if expected == DIMENSION_INVALID:
        with pytest.raises(ValueError, match="is not a vector dimension"):
            resolve()
    else:
        assert resolve() == expected
