# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Client for an OpenAI-compatible HTTP API (``/chat/completions``, ``/embeddings``).

Written for a LiteLLM gateway behind a CDN, which fixes three behaviours:

* **Chat is always streamed and accumulated here.** The gateway drops a response
  that sends no byte for 120 s; a streamed response keeps bytes flowing, so a call
  that legitimately runs for minutes still completes. Callers that want one
  string get the accumulated text.
* **Reasoning is never part of the answer.** Reasoning deltas are counted and
  discarded, a leading ``<think>`` block is removed, and a response with no
  visible answer raises :class:`LLMEmptyResponseError` instead of returning "".
* **Nothing provider-specific is sent.** Model names pass through untouched and a
  request carries only standard OpenAI fields.

Built on ``requests`` (already a dependency of this library) so no service gains a package.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from collections.abc import Callable, Generator, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Any

import requests
import structlog
from requests.adapters import HTTPAdapter

from coa_common.llm.errors import (
    LLMConfigurationError,
    LLMEmptyResponseError,
    LLMIdleTimeoutError,
    LLMIncompleteStreamError,
    LLMProviderError,
)
from coa_common.llm.redact import redact
from coa_common.llm.secrets import get_api_key, invalidate_api_key
from coa_common.llm.settings import OpenAICompatSettings

_NO_MODEL_NAME = (
    "no model name was given for this call, and there is no built-in one: the deployment names its "
    "models in its configuration (the models file stored by scripts/cn_deploy_config.py) and hands "
    "each service the names as variables (BEDROCK_MODEL_ID, BEDROCK_CHAT_MODEL_ID, "
    "BEDROCK_EMBED_MODEL_ID, LLM_MODEL_ID, GROUNDING_LLM_MODEL_ID, DESCRIPTION_LLM_MODEL_ID)"
)

logger = structlog.get_logger(__name__)

FINISH_STOP = "stop"
FINISH_LENGTH = "length"
FINISH_CONTENT_FILTER = "content_filter"

_RETRYABLE_STATUS = frozenset({408, 409, 425, 429})
_USER_AGENT = "coa-llm-client"
# Optional request fields a model may reject; dropped for that model after the first 400.
_OPTIONAL_FIELDS = ("temperature", "reasoning_effort")
_ERROR_DETAIL_CHARS = 300
# Statuses whose body is never quoted: an authentication failure is where a gateway echoes credentials.
_NO_DETAIL_STATUS = frozenset({401, 403})
_REQUEST_ID_HEADERS = ("x-request-id", "x-litellm-call-id", "request-id", "x-amzn-requestid")
# Bytes asked of the socket at a time; the deadline and the cancel flag are checked between reads.
_READ_CHUNK = 512
# How long to wait for the end of the body after ``[DONE]`` so the connection can be reused.
_DRAIN_TIMEOUT_S = 1.0

Message = dict[str, str]


@dataclass(frozen=True)
class ChatResult:
    """One completed chat call.

    Attributes:
        text: The visible answer. Reasoning text is never included.
        finish_reason: ``stop``, ``length``, ``content_filter``, … as sent by the provider.
        input_tokens: Prompt tokens, 0 when the provider reported no usage.
        output_tokens: Completion tokens, reasoning included.
        reasoning_tokens: The part of ``output_tokens`` spent on reasoning, when reported.
        usage_reported: Whether the provider sent a usage block.
        model: The model name that was requested.
        max_tokens: The ``max_tokens`` that was sent (caller budget plus headroom).
        latency_ms: Wall-clock time of the successful attempt.
    """

    text: str
    finish_reason: str
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    usage_reported: bool
    model: str
    max_tokens: int
    latency_ms: float

    @property
    def truncated(self) -> bool:
        """True when the model stopped at the output-token cap."""
        return self.finish_reason == FINISH_LENGTH

    def converse_usage(self) -> dict[str, int] | None:
        """Usage in the ``inputTokens``/``outputTokens`` shape the usage trackers read; None when unreported."""
        if not self.usage_reported:
            return None
        return {"inputTokens": self.input_tokens, "outputTokens": self.output_tokens}


@dataclass(frozen=True)
class EmbeddingsResult:
    """Vectors in input order, and the prompt tokens billed (None when not reported)."""

    vectors: list[list[float]]
    input_tokens: int | None


class _ThinkFilter:
    """Remove one leading ``<think>…</think>`` block from streamed content.

    Some models write their reasoning inline at the start of ``content`` instead
    of in a separate field. Only a block at the very start is treated as
    reasoning; the same tag later in an answer is the model's own text.
    """

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self) -> None:
        self._state = "start"
        self._buf = ""

    def feed(self, piece: str) -> str:
        """Return the visible part of ``piece`` (possibly empty)."""
        if self._state == "pass":
            return piece
        if self._state == "after":
            # Whitespace between the reasoning block and the answer is not part of the answer.
            piece = piece.lstrip()
            if piece:
                self._state = "pass"
            return piece
        self._buf += piece
        if self._state == "start":
            stripped = self._buf.lstrip()
            if not stripped or (len(stripped) < len(self._OPEN) and self._OPEN.startswith(stripped)):
                return ""  # nothing decisive yet
            if not stripped.startswith(self._OPEN):
                self._state = "pass"
                out, self._buf = self._buf, ""
                return out
            self._state = "think"
            self._buf = stripped[len(self._OPEN) :]
        idx = self._buf.find(self._CLOSE)
        if idx < 0:
            # Keep only a tail that could be the start of the closing tag.
            self._buf = self._buf[-(len(self._CLOSE) - 1) :]
            return ""
        out = self._buf[idx + len(self._CLOSE) :].lstrip()
        self._state = "pass" if out else "after"
        self._buf = ""
        return out

    def flush(self) -> str:
        """Text held back at end of stream: an undecided prefix is content, an unclosed block is not."""
        if self._state == "start":
            out, self._buf = self._buf, ""
            return out
        return ""


def _error_text(body: str) -> str:
    """The provider's error message from a response body (the body itself when it is not the usual JSON)."""
    try:
        data = json.loads(body)
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
        if isinstance(error, str):
            return error
    except (ValueError, TypeError):
        pass
    return body


def _excerpt(text: object, *secrets: str | None) -> str:
    """A bounded, single-line, credential-free excerpt of untrusted provider text."""
    return redact(" ".join(str(text).split()), *secrets)[:_ERROR_DETAIL_CHARS]


def _request_id(response: requests.Response) -> str:
    for name in _REQUEST_ID_HEADERS:
        value = response.headers.get(name, "").strip()
        if value:
            return redact(value)[:80]
    return ""


def _is_read_timeout(exc: BaseException) -> bool:
    """Whether a ``requests`` failure is a socket read time-out (silence), not a broken connection."""
    if isinstance(exc, requests.exceptions.ReadTimeout):
        return True
    # While a body is streamed, urllib3's ReadTimeoutError arrives wrapped in ConnectionError.
    return isinstance(exc, requests.exceptions.ConnectionError) and "Read timed out" in str(exc)


def _retry_after_s(response: requests.Response) -> float | None:
    raw = response.headers.get("Retry-After", "").strip()
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


class OpenAICompatClient:
    """Thread-safe client for one OpenAI-compatible endpoint.

    Args:
        settings: Endpoint and tuning settings; read from the environment when omitted.
        api_key_provider: Returns the bearer key. Defaults to the Secrets Manager
            loader for ``settings.api_key_secret_id``. Tests inject a constant.
        pool_connections: HTTP connection pool size; set it to the number of
            threads that call this client at once.
    """

    def __init__(
        self,
        settings: OpenAICompatSettings | None = None,
        *,
        api_key_provider: Callable[[], str] | None = None,
        pool_connections: int = 32,
    ) -> None:
        """Store settings; the HTTP session is created on first use (see class Args)."""
        self.settings = settings or OpenAICompatSettings.from_env()
        self._api_key_provider = api_key_provider
        self._pool_connections = max(1, pool_connections)
        self._session: requests.Session | None = None
        self._session_pid = 0
        self._session_lock = threading.Lock()
        # (model, field) pairs the endpoint rejected; the field is no longer sent for that model.
        self._rejected_fields: set[tuple[str, str]] = set()
        self._sleep: Callable[[float], None] = time.sleep

    # ── plumbing ─────────────────────────────────────────────────────

    def _get_session(self) -> requests.Session:
        # One session (connection pool) per client and per process. A forked child must not
        # share its parent's sockets, so it builds its own and leaves the inherited one alone.
        if self._session is None or self._session_pid != os.getpid():
            with self._session_lock:
                if self._session is None or self._session_pid != os.getpid():
                    session = requests.Session()
                    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=self._pool_connections, max_retries=0)
                    session.mount("https://", adapter)
                    session.mount("http://", adapter)
                    self._session = session
                    self._session_pid = os.getpid()
        return self._session

    def close(self) -> None:
        """Close the HTTP session and its pooled connections."""
        with self._session_lock:
            if self._session is not None:
                self._session.close()
                self._session = None

    def _api_key(self) -> str:
        if self._api_key_provider is not None:
            return self._api_key_provider()
        return get_api_key(self.settings.api_key_secret_id, self.settings.secret_region)

    def _forget_api_key(self) -> None:
        if self._api_key_provider is None:
            invalidate_api_key(self.settings.api_key_secret_id, self.settings.secret_region)

    def _headers(self, *, stream: bool) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key()}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            "User-Agent": _USER_AGENT,
        }

    def _backoff_s(self, attempt: int, retry_after: float | None) -> float:
        backoff = min(self.settings.max_backoff_s, 0.5 * (2**attempt))
        backoff += random.uniform(0, backoff / 4)  # nosec B311 - jitter, not security
        if retry_after is not None:
            backoff = max(backoff, min(retry_after, 60.0))
        return backoff

    def _known_key(self) -> str | None:
        """The key in use, for redaction only; never raises."""
        try:
            return self._api_key()
        except Exception:  # noqa: BLE001 - redaction must not fail the error path
            return None

    def _post(
        self, path: str, body: dict[str, Any], *, stream: bool, read_timeout_s: float, model: str
    ) -> requests.Response:
        """POST once; map transport failures and error statuses to :class:`LLMProviderError`."""
        if not model.strip():
            # No built-in model name exists to fall back to.
            raise LLMConfigurationError(_NO_MODEL_NAME)
        url = f"{self.settings.base_url}{path}"
        read_timeout_s = max(0.5, read_timeout_s)
        try:
            response = self._get_session().post(
                url,
                json=body,
                headers=self._headers(stream=stream),
                stream=stream,
                timeout=(self.settings.connect_timeout_s, read_timeout_s),
            )
        except requests.RequestException as exc:
            # ``from None``: the requests exception carries the prepared request, headers included.
            if _is_read_timeout(exc):
                raise LLMIdleTimeoutError(model=model, idle_s=read_timeout_s) from None
            raise LLMProviderError(f"request to {path} failed: {type(exc).__name__}", retryable=True) from None
        if response.status_code < 400:
            return response
        status = response.status_code
        request_id = _request_id(response)
        detail = ""
        if status not in _NO_DETAIL_STATUS:
            try:
                detail = _excerpt(_error_text(response.text), self._known_key())
            except Exception:  # noqa: BLE001 - the body is diagnostic only
                detail = ""
        retry_after = _retry_after_s(response)
        response.close()
        message = f"{path} returned HTTP {status}"
        if request_id:
            message += f" (request id {request_id})"
        if detail:
            message += f": {detail}"
        raise LLMProviderError(
            message,
            status=status,
            retryable=status >= 500 or status in _RETRYABLE_STATUS,
            detail=detail,
            request_id=request_id,
            retry_after=retry_after,
        )

    def _retry_wait(self, exc: LLMProviderError, state: dict[str, Any], deadline_at: float, model: str) -> float | None:
        """Decide whether to retry after ``exc``: seconds to wait first, or None to give up.

        ``state`` carries the per-call counters (``attempt``, ``refreshed_key``,
        ``idle_retried``, ``attempt_started``). No retry is started that the
        caller's deadline cannot hold: the wait must end before the deadline, and
        after an idle time-out the time left must cover an attempt as long as the
        one that just failed.
        """
        now = time.monotonic()
        if exc.status == 401 and not state.get("refreshed_key"):
            # The key may have been rotated since it was cached: read it again, once.
            state["refreshed_key"] = True
            self._forget_api_key()
            logger.warning("llm_api_key_rejected_reloading", model=model)
            return 0.0
        if not exc.retryable or state.get("attempt", 0) >= self.settings.max_retries:
            return None
        if isinstance(exc, LLMIdleTimeoutError):
            failed_attempt_s = now - state.get("attempt_started", now)
            if state.get("idle_retried") or deadline_at - now < failed_attempt_s:
                return None
            state["idle_retried"] = True
            wait = 0.0
        else:
            wait = self._backoff_s(state.get("attempt", 0), exc.retry_after)
            if now + wait >= deadline_at:
                return None
        state["attempt"] = state.get("attempt", 0) + 1
        logger.warning(
            "llm_request_retry",
            model=model,
            attempt=state["attempt"],
            status=exc.status,
            error=type(exc).__name__,
            wait_s=round(wait, 2),
        )
        return wait

    def _with_retries[T](self, model: str, deadline_at: float, attempt_fn: Callable[[], T]) -> T:
        """Run ``attempt_fn`` until it succeeds, retrying transient failures inside the deadline."""
        state: dict[str, Any] = {}
        while True:
            state["attempt_started"] = time.monotonic()
            try:
                return attempt_fn()
            except LLMProviderError as exc:
                wait = self._retry_wait(exc, state, deadline_at, model)
                if wait is None:
                    raise
                if wait:
                    self._sleep(wait)

    # ── chat ─────────────────────────────────────────────────────────

    def _chat_body(
        self,
        *,
        model: str,
        messages: Sequence[Message],
        max_tokens: int,
        temperature: float | None,
        reasoning_effort: str | None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if temperature is not None and (model, "temperature") not in self._rejected_fields:
            body["temperature"] = temperature
        effort = reasoning_effort or self.settings.reasoning_effort
        if effort and (model, "reasoning_effort") not in self._rejected_fields:
            body["reasoning_effort"] = effort
        return body

    def _open_stream(self, body: dict[str, Any], deadline_at: float) -> requests.Response:
        """Send the chat request; after a 400 naming an optional field, resend without it."""
        model = body["model"]
        while True:
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                raise LLMProviderError(f"deadline exceeded before calling model {model}", retryable=False)
            try:
                return self._post(
                    "/chat/completions",
                    body,
                    stream=True,
                    read_timeout_s=min(self.settings.stream_idle_timeout_s, remaining),
                    model=model,
                )
            except LLMProviderError as exc:
                dropped = self._drop_rejected_field(body, exc)
                if dropped is None:
                    raise
                logger.warning("llm_retry_without_field", model=model, field=dropped)

    def _stream_attempt(
        self, body: dict[str, Any], deadline_at: float, cancel: threading.Event | None
    ) -> Generator[str, None, ChatResult]:
        """One streamed request: yield visible text pieces, return the totals (``text`` left empty)."""
        model = body["model"]
        start = time.monotonic()
        response = self._open_stream(body, deadline_at)
        idle_s = min(self.settings.stream_idle_timeout_s, max(0.5, deadline_at - start))
        think = _ThinkFilter()
        finish_reason = ""
        usage: dict[str, Any] | None = None
        text_chars = 0
        event_stream = "text/event-stream" in response.headers.get("Content-Type", "")
        try:
            if not event_stream:
                # An endpoint that ignored ``stream``: one JSON document.
                content, finish_reason, usage = self._consume_json(response)
                piece = think.feed(content)
                if piece:
                    text_chars += len(piece)
                    yield piece
            else:
                buffer = b""
                done = False
                # Read in small pieces, not line by line: the deadline and the cancel flag are
                # checked after every read, so a trickle of bytes without a newline cannot
                # outlive the deadline.
                for data in response.iter_content(chunk_size=_READ_CHUNK):
                    if cancel is not None and cancel.is_set():
                        raise LLMProviderError("stream abandoned by the caller", retryable=False)
                    if done:
                        continue  # draining the end of the body so the connection can be reused
                    if time.monotonic() > deadline_at:
                        raise LLMProviderError(f"deadline exceeded while streaming from model {model}", retryable=False)
                    buffer += data
                    while b"\n" in buffer and not done:
                        raw, buffer = buffer.split(b"\n", 1)
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue  # blank lines, comments (": keep-alive") and other SSE fields
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            done = True
                            self._shorten_read_timeout(response)
                            break
                        try:
                            chunk = json.loads(payload)
                        except ValueError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        if chunk.get("error"):
                            raise self._stream_error(chunk["error"])
                        if isinstance(chunk.get("usage"), dict):
                            usage = chunk["usage"]
                        for choice in chunk.get("choices") or []:
                            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                                continue
                            # ``reasoning_content`` / ``reasoning`` deltas are deliberately not read.
                            delta_text = (choice.get("delta") or {}).get("content")
                            if isinstance(delta_text, str) and delta_text:
                                piece = think.feed(delta_text)
                                if piece:
                                    text_chars += len(piece)
                                    yield piece
                            if choice.get("finish_reason"):
                                finish_reason = str(choice["finish_reason"])
            tail = think.flush()
            if tail:
                text_chars += len(tail)
                yield tail
        except requests.RequestException as exc:
            if finish_reason and event_stream:
                # The answer was complete; only the end of the body (drained for connection
                # reuse) failed. The connection is dropped in ``finally``.
                pass
            elif _is_read_timeout(exc):
                raise LLMIdleTimeoutError(model=model, idle_s=idle_s) from None
            else:
                raise LLMProviderError(
                    f"stream from model {model} broke: {type(exc).__name__}", retryable=True
                ) from None
        finally:
            response.close()

        if event_stream and not finish_reason:
            # A clean end without a finish_reason is what a proxy cutting the stream looks like.
            raise LLMIncompleteStreamError(model=model, text_chars=text_chars)

        usage = usage or {}
        details = usage.get("completion_tokens_details")
        return ChatResult(
            text="",
            finish_reason=finish_reason,
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            reasoning_tokens=int(details.get("reasoning_tokens") or 0) if isinstance(details, dict) else 0,
            usage_reported=bool(usage),
            model=model,
            max_tokens=int(body["max_tokens"]),
            latency_ms=(time.monotonic() - start) * 1000,
        )

    @staticmethod
    def _consume_json(response: requests.Response) -> tuple[str, str, dict[str, Any] | None]:
        """Read a non-streamed chat response: ``(content, finish_reason, usage)``."""
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMProviderError("chat response was neither an event stream nor JSON", retryable=True) from exc
        choices = data.get("choices") if isinstance(data, dict) else None
        if not choices or not isinstance(choices[0], dict):
            raise LLMProviderError("chat response had no choices", retryable=True)
        content = (choices[0].get("message") or {}).get("content")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
        return (content if isinstance(content, str) else ""), str(choices[0].get("finish_reason") or ""), usage

    @staticmethod
    def _shorten_read_timeout(response: requests.Response) -> None:
        """After ``[DONE]``: wait only briefly for the end of the body.

        Reading the body to its end is what lets the connection go back to the
        pool; a server that never ends it must not hold the call for the idle
        time-out. Best effort: if the socket cannot be reached the read simply
        keeps its time-out.
        """
        try:
            connection = getattr(response.raw, "connection", None) or getattr(response.raw, "_connection", None)
            sock = getattr(connection, "sock", None)
            if sock is not None:
                sock.settimeout(_DRAIN_TIMEOUT_S)
        except Exception:  # noqa: BLE001, S110 - an optimisation only
            pass

    def _stream_error(self, error: object) -> LLMProviderError:
        """An ``error`` object delivered inside the stream, after HTTP 200."""
        message = error.get("message") if isinstance(error, dict) else error
        code = error.get("code") if isinstance(error, dict) else None
        try:
            status = int(code) if code is not None else None
        except (TypeError, ValueError):
            status = None
        retryable = status is None or status >= 500 or status in _RETRYABLE_STATUS
        detail = "" if status in _NO_DETAIL_STATUS else _excerpt(message, self._known_key())
        text = "error inside the stream" + (f" (status {status})" if status else "") + (f": {detail}" if detail else "")
        return LLMProviderError(text, status=status, retryable=retryable, detail=detail)

    def _drop_rejected_field(self, body: dict[str, Any], exc: LLMProviderError) -> str | None:
        """After a 400 that names an optional field, remove it from ``body`` and remember the rejection."""
        if exc.status != 400:
            return None
        message = exc.detail.lower()
        for field in _OPTIONAL_FIELDS:
            if field in body and field in message:
                del body[field]
                self._rejected_fields.add((body["model"], field))
                return field
        return None

    def _chat_events(
        self,
        *,
        model: str,
        messages: Sequence[Message],
        max_tokens: int,
        temperature: float | None,
        reasoning_effort: str | None,
        deadline_s: float,
        buffered: bool,
        cancel: threading.Event | None,
    ) -> Iterator[str | ChatResult]:
        """Yield visible text pieces (unless ``buffered``) and finally the :class:`ChatResult`.

        Transient failures are retried while nothing has been handed to the
        consumer: always when ``buffered``, otherwise until the first piece.
        """
        deadline_at = time.monotonic() + deadline_s
        empty_attempt = 0
        # One retry budget for the whole call, shared by the empty-answer attempts.
        retry_state: dict[str, Any] = {}
        while True:
            body = self._chat_body(
                model=model,
                messages=messages,
                max_tokens=self.settings.output_budget(max_tokens, attempt=empty_attempt),
                temperature=temperature,
                reasoning_effort=reasoning_effort,
            )
            pieces: list[str] = []
            while True:
                retry_state["attempt_started"] = time.monotonic()
                try:
                    stream = self._stream_attempt(body, deadline_at, cancel)
                    while True:
                        try:
                            piece = next(stream)
                        except StopIteration as stop:
                            result: ChatResult = stop.value
                            break
                        pieces.append(piece)
                        if not buffered:
                            yield piece
                    break
                except LLMProviderError as exc:
                    if pieces and not buffered:
                        raise  # text already delivered: a retry would repeat it
                    pieces.clear()
                    wait = self._retry_wait(exc, retry_state, deadline_at, model)
                    if wait is None:
                        raise
                    if wait:
                        self._sleep(wait)

            text = "".join(pieces)
            if text.strip() or result.finish_reason == FINISH_CONTENT_FILTER:
                if result.truncated:
                    logger.warning(
                        "llm_output_truncated", model=model, max_tokens=result.max_tokens, text_chars=len(text)
                    )
                yield replace(result, text=text)
                return
            # No visible answer. A reasoning model spent the budget thinking, or the
            # model produced nothing: retry with a larger budget, then fail loudly.
            # (Only whitespace can have been yielded, so a retry repeats nothing.)
            logger.warning(
                "llm_empty_answer",
                model=model,
                finish_reason=result.finish_reason,
                output_tokens=result.output_tokens,
                reasoning_tokens=result.reasoning_tokens,
                max_tokens=result.max_tokens,
                attempt=empty_attempt + 1,
            )
            if empty_attempt >= self.settings.empty_retries or time.monotonic() >= deadline_at:
                raise LLMEmptyResponseError(
                    model=model,
                    finish_reason=result.finish_reason,
                    output_tokens=result.output_tokens,
                    max_tokens=result.max_tokens,
                )
            empty_attempt += 1

    def chat(
        self,
        *,
        model: str,
        messages: Sequence[Message],
        max_tokens: int,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        deadline_s: float = 120.0,
    ) -> ChatResult:
        """Run one chat completion and return the accumulated answer.

        Args:
            model: Model name as the endpoint knows it; passed through untouched.
            messages: OpenAI ``messages`` (``role`` + ``content`` strings).
            max_tokens: The caller's output budget for the *answer*. The request
                adds the configured reasoning headroom.
            temperature: Sent only when given.
            reasoning_effort: Sent only when given (or configured as a default).
            deadline_s: Wall-clock budget for the whole call, retries included.

        Raises:
            LLMEmptyResponseError: The model returned no visible answer.
            LLMProviderError: The endpoint failed and retries were exhausted.
        """
        last: str | ChatResult = ""
        for item in self._chat_events(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            deadline_s=deadline_s,
            buffered=True,
            cancel=None,
        ):
            last = item
        if not isinstance(last, ChatResult):  # pragma: no cover - _chat_events always ends with one
            raise LLMProviderError("chat produced no result", retryable=False)
        return last

    def chat_stream(
        self,
        *,
        model: str,
        messages: Sequence[Message],
        max_tokens: int,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        deadline_s: float = 300.0,
        cancel: threading.Event | None = None,
    ) -> Iterator[str | ChatResult]:
        """Stream the visible answer piece by piece; the last item is the :class:`ChatResult`.

        Set ``cancel`` to stop reading; the generator then raises
        :class:`LLMProviderError`. Arguments as for :meth:`chat`.
        """
        return self._chat_events(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            deadline_s=deadline_s,
            buffered=False,
            cancel=cancel,
        )

    # ── embeddings ───────────────────────────────────────────────────

    def embeddings(self, *, model: str, texts: Sequence[str], dimensions: int) -> EmbeddingsResult:
        """Embed ``texts`` in one request and return the vectors in input order.

        Raises:
            LLMProviderError: The endpoint failed, or returned a different number of vectors.
        """
        body = {"model": model, "input": list(texts), "dimensions": dimensions, "encoding_format": "float"}
        deadline_at = time.monotonic() + self.settings.embed_timeout_s * (self.settings.max_retries + 1)

        def attempt() -> EmbeddingsResult:
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                raise LLMProviderError(f"deadline exceeded before calling model {model}", retryable=False)
            response = self._post(
                "/embeddings",
                body,
                stream=False,
                read_timeout_s=min(self.settings.embed_timeout_s, remaining),
                model=model,
            )
            try:
                data = response.json()
            except ValueError as exc:
                raise LLMProviderError("embeddings response was not JSON", retryable=True) from exc
            finally:
                response.close()
            items = data.get("data") if isinstance(data, dict) else None
            if not isinstance(items, list) or len(items) != len(texts):
                got = len(items) if isinstance(items, list) else "no"
                raise LLMProviderError(f"embeddings returned {got} vectors for {len(texts)} inputs", retryable=False)
            ordered = sorted(items, key=lambda item: item.get("index", 0))
            vectors = [item.get("embedding") for item in ordered]
            if not all(isinstance(v, list) and v for v in vectors):
                raise LLMProviderError("embeddings response carried an empty or non-float vector", retryable=False)
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            tokens = usage.get("prompt_tokens")
            return EmbeddingsResult(vectors=vectors, input_tokens=int(tokens) if isinstance(tokens, int) else None)

        return self._with_retries(model, deadline_at, attempt)


_default_clients: dict[OpenAICompatSettings, OpenAICompatClient] = {}
_default_lock = threading.Lock()


def default_client() -> OpenAICompatClient:
    """The process-wide client for the endpoint configured in the environment.

    One client per distinct settings value, so every call site in a process
    shares one connection pool and one record of rejected request fields.
    """
    settings = OpenAICompatSettings.from_env()
    client = _default_clients.get(settings)
    if client is None:
        with _default_lock:
            client = _default_clients.get(settings)
            if client is None:
                client = OpenAICompatClient(settings)
                _default_clients[settings] = client
    return client


def reset_default_clients() -> None:
    """Drop the cached clients. For tests."""
    with _default_lock:
        for client in _default_clients.values():
            client.close()
        _default_clients.clear()


def complete_text(
    *,
    model: str,
    prompt: str,
    system: str = "",
    max_tokens: int,
    deadline_s: float = 120.0,
    client: OpenAICompatClient | None = None,
) -> ChatResult:
    """Single-turn completion: an optional system message and one user message.

    Streams and accumulates like :meth:`OpenAICompatClient.chat`, and raises what
    it raises.
    """
    messages: list[Message] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return (client or default_client()).chat(
        model=model, messages=messages, max_tokens=max_tokens, deadline_s=deadline_s
    )
